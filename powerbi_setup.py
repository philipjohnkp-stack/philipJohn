"""Connect Sage Pilot to Power BI: verify access, find the IDs, test embedding and refresh, write a log.

Usage:  .venv/bin/python powerbi_setup.py [--workspace NAME] [--report NAME] [--write-env]

Uses PBI_TENANT_ID, PBI_CLIENT_ID and PBI_CLIENT_SECRET from .env (never printed or logged).
Stops at the first failing stage and says exactly what to fix. Exit code 0 only if every stage passes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values

from powerbi import API_ROOT, EMBED_HOST, GUID, SCOPE, _urllib_transport
from sql_assistant import AssistantError

ROOT = Path(__file__).parent
FABRIC_SKUS = ("F", "A", "EM", "P")  # Fabric F, Embedded A/EM, Premium P


class Log:
    def __init__(self):
        self.lines: list[str] = []
        self.errors: list[str] = []
        self.facts: dict[str, str] = {}

    def stage(self, number: int, title: str, ok: bool, detail: str) -> bool:
        mark = "PASS" if ok else "FAIL"
        self.lines.append(f"[{mark}] {number:>2}. {title}: {detail}")
        if not ok:
            self.errors.append(f"{title}: {detail}")
        print(self.lines[-1])
        return ok


def call(method, url, token, body=None):
    headers = {"Authorization": f"Bearer {token}"}
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode()
    return _urllib_transport(method, url, headers, payload)


def api_error(data: dict) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or error.get("message") or "error")[:120]
    return "no detail"


def run(args) -> int:
    log = Log()
    env = dotenv_values(ROOT / ".env")
    tenant, client, secret = (str(env.get(k) or "").strip() for k in ("PBI_TENANT_ID", "PBI_CLIENT_ID", "PBI_CLIENT_SECRET"))
    placeholder = lambda v: not v or re.search(r"x{6,}|^REPLACE_", v, re.I)
    if any(placeholder(v) for v in (tenant, client, secret)) or not GUID.fullmatch(tenant) or not GUID.fullmatch(client):
        log.stage(1, "Service principal settings", False, "PBI_TENANT_ID, PBI_CLIENT_ID and PBI_CLIENT_SECRET must be real values in .env")
        return finish(log, args)

    # 1/3. Sign in as the service principal. A tenant that has not enabled "Service principals can use
    # Fabric/Power BI APIs" signs in fine but every Power BI API call then returns 401/403.
    status, data = _urllib_transport(
        "POST", f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        {"Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client, "client_secret": secret, "scope": SCOPE}).encode(),
    )
    token = data.get("access_token")
    if not log.stage(1, "Service principal sign-in (Entra ID)", status == 200 and bool(token),
                     "token issued" if token else f"HTTP {status}; check the client ID, secret and expiry"):
        return finish(log, args)

    status, data = call("GET", f"{API_ROOT}/groups?$top=100", token)
    if status in {401, 403}:
        log.stage(3, "Tenant setting 'Service principals can use Fabric/Power BI APIs'", False,
                  f"HTTP {status} {api_error(data)}. A Power BI admin must enable it (Admin portal > Tenant settings > "
                  "Developer settings) for a security group containing this app")
        return finish(log, args)
    log.stage(3, "Tenant setting 'Service principals can use Fabric/Power BI APIs'", status == 200,
              "enabled for this app (API calls accepted)" if status == 200 else f"HTTP {status} {api_error(data)}")
    if status != 200:
        return finish(log, args)

    # 2. Workspace access (the principal only sees workspaces it was added to)
    visible = [w for w in data.get("value", []) if isinstance(w, dict)]
    if args.workspace:
        visible = [w for w in visible if str(w.get("name", "")).lower() == args.workspace.lower()]
    if not log.stage(2, "Service principal has workspace access", bool(visible),
                     f"{len(visible)} workspace(s): " + ", ".join(str(w.get("name")) for w in visible[:5]) if visible else
                     "none. Add 'SagePilot-PowerBI' to the workspace as Member (Workspace > Manage access)"):
        return finish(log, args)
    workspace = visible[0]
    if len(visible) > 1 and not args.workspace:
        log.lines.append(f"      note: {len(visible)} workspaces visible; using '{workspace.get('name')}'. Use --workspace NAME to choose.")
    wid = str(workspace.get("id"))
    log.facts.update(workspace_name=str(workspace.get("name")), PBI_WORKSPACE_ID=wid)

    # 2b. Capacity
    capacity = str(workspace.get("capacityId") or "")
    if workspace.get("isOnDedicatedCapacity") and capacity:
        _, caps = call("GET", f"{API_ROOT}/capacities", token)
        match = next((c for c in caps.get("value", []) if str(c.get("id", "")).lower() == capacity.lower()), {})
        sku = str(match.get("sku") or "unknown")
        kind = "Fabric capacity" if sku.startswith("F") else "Power BI Embedded capacity" if sku[:1] in "A" or sku.startswith("EM") \
            else "Premium capacity" if sku.startswith("P") else "dedicated capacity"
        log.stage(4, "Workspace capacity", True, f"{kind} (SKU {sku})")
        log.facts["capacity"] = f"{kind} ({sku})"
    else:
        log.stage(4, "Workspace capacity", False,
                  "shared capacity (Pro/free). Embedding for service principals needs a Fabric (F), Embedded (A/EM) or Premium (P) capacity assigned to this workspace")
        return finish(log, args)

    # 4. IDs
    _, reports = call("GET", f"{API_ROOT}/groups/{wid}/reports", token)
    _, datasets = call("GET", f"{API_ROOT}/groups/{wid}/datasets", token)
    report_list = [r for r in reports.get("value", []) if isinstance(r, dict) and str(r.get("embedUrl", "")).startswith("https://")]
    if args.report:
        report_list = [r for r in report_list if str(r.get("name", "")).lower() == args.report.lower()]
    if not log.stage(5, "Report found in workspace", bool(report_list),
                     "; ".join(str(r.get("name")) for r in report_list[:5]) if report_list else "no reports. Publish a report to this workspace"):
        return finish(log, args)
    report = report_list[0]
    dataset_id = str(report.get("datasetId") or "")
    dataset = next((d for d in datasets.get("value", []) if isinstance(d, dict) and str(d.get("id")) == dataset_id), {})
    log.facts.update(report_name=str(report.get("name")), dataset_name=str(dataset.get("name") or "unknown"),
                     PBI_REPORT_ID=str(report.get("id")), PBI_DATASET_ID=dataset_id)
    log.stage(6, "IDs retrieved", GUID.fullmatch(log.facts["PBI_REPORT_ID"]) is not None and GUID.fullmatch(dataset_id) is not None,
              f"workspace '{log.facts['workspace_name']}', report '{log.facts['report_name']}', dataset '{log.facts['dataset_name']}'")
    if log.errors:
        return finish(log, args)

    # 6/8. Embed token (view-only) and rendering preconditions
    parsed = urllib.parse.urlparse(str(report.get("embedUrl")))
    status, data = call("POST", f"{API_ROOT}/groups/{wid}/reports/{report['id']}/GenerateToken", token, {"accessLevel": "View"})
    embed_ok = status == 200 and bool(data.get("token")) and parsed.hostname == EMBED_HOST
    log.stage(7, "Embed token (view-only) and embed URL", embed_ok,
              "issued; embed URL is on app.powerbi.com" if embed_ok else f"HTTP {status} {api_error(data)}. Check capacity is running and the principal has Build permission on the dataset")

    # 8. Refresh capability (history read; does not start a refresh)
    status, data = call("GET", f"{API_ROOT}/groups/{wid}/datasets/{dataset_id}/refreshes?$top=1", token)
    refreshable = bool(dataset.get("isRefreshable"))
    log.stage(8, "Dataset refresh capability", status == 200 and refreshable,
              f"refreshable; last refresh: {(data.get('value') or [{}])[0].get('status', 'none yet')}" if status == 200 and refreshable
              else f"HTTP {status} {api_error(data)}; refreshable={refreshable}")
    return finish(log, args)


def write_env(facts: dict[str, str]) -> None:
    path = ROOT / ".env"
    text = path.read_text()
    for key in ("PBI_WORKSPACE_ID", "PBI_REPORT_ID", "PBI_DATASET_ID"):
        text, count = re.subn(rf"^{key}=.*$", lambda m: f"{key}={facts[key]}", text, flags=re.M)
        if count == 0:
            text += f"\n{key}={facts[key]}\n"
    path.write_text(text)


def finish(log: Log, args) -> int:
    passed = not log.errors
    stamp = datetime.now(timezone.utc)
    if passed and args.write_env:
        write_env(log.facts)
        log.lines.append("      wrote PBI_WORKSPACE_ID, PBI_REPORT_ID and PBI_DATASET_ID to .env")
    report = [
        "Sage Pilot - Power BI deployment log", f"Time (UTC):      {stamp.isoformat(timespec='seconds')}",
        f"Workspace Name:  {log.facts.get('workspace_name', 'not determined')}",
        f"Report Name:     {log.facts.get('report_name', 'not determined')}",
        f"Dataset Name:    {log.facts.get('dataset_name', 'not determined')}",
        f"Capacity:        {log.facts.get('capacity', 'not determined')}",
        f"Connection:      {'CONNECTED' if passed else 'NOT CONNECTED'}",
        f"Errors detected: {len(log.errors)}", *[f"  - {e}" for e in log.errors], "", "Stages:", *log.lines,
    ]
    target = ROOT / "logs" / f"powerbi_deployment_{stamp.strftime('%Y%m%d_%H%M%S')}.log"
    target.parent.mkdir(exist_ok=True)
    target.write_text("\n".join(report) + "\n")
    print("\n".join(report[:9]))
    print(f"\nLog written to {target.relative_to(ROOT)}")
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", help="workspace name to use when several are visible")
    parser.add_argument("--report", help="report name to use when the workspace has several")
    parser.add_argument("--write-env", action="store_true", help="write the discovered IDs to .env")
    try:
        sys.exit(run(parser.parse_args()))
    except AssistantError as error:
        print(f"Power BI could not be reached: {error}")
        sys.exit(2)
