"""Power BI integration: embed tokens (with row-level security), dataset refresh, and Parquet publishing.

Secrets (PBI_CLIENT_SECRET) come from the environment or an Azure Key Vault reference and are never
returned to the browser or logged. The browser only receives a short-lived, view-only embed token.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from sql_assistant import AssistantError

LOGGER = logging.getLogger(__name__)

API_ROOT = "https://api.powerbi.com/v1.0/myorg"
SCOPE = "https://analysis.windows.net/powerbi/api/.default"
EMBED_HOST = "app.powerbi.com"
LINK_HOSTS = ("app.powerbi.com", "app.fabric.microsoft.com")
GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
DEFAULT_TITLES = {
    "financial": "Financial Dashboard", "operational": "Operational Dashboard",
    "customer": "Customer Dashboard", "executive": "Executive Dashboard",
}

# (method, url, headers, body) -> (HTTP status, parsed JSON object)
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes]], "tuple[int, dict[str, Any]]"]


@dataclass(frozen=True)
class Dashboard:
    key: str
    title: str
    report_id: str
    dataset_id: str
    rls_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class PowerBIConfig:
    tenant: str = ""
    client: str = ""
    secret: str = field(default="", repr=False)
    vault: str = ""
    vault_secret: str = ""
    enable_rls: bool = True
    workspace: str = ""
    dashboards: tuple[Dashboard, ...] = ()
    analytics_dir: str = ""
    rls_username: str = ""
    auto_refresh: bool = True
    refresh_min_seconds: int = 120
    report_url: str = ""
    report_title: str = "Power BI"

    @property
    def configured(self) -> bool:
        has_secret = bool(self.secret or (self.vault and self.vault_secret))
        return bool(self.tenant and self.client and has_secret and self.workspace and self.dashboards)

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "PowerBIConfig":
        def value(name: str) -> str:
            text = str(config.get(name) or "").strip()
            # Template placeholders (xxxxxxxx-..., REPLACE_WITH_...) mean "not filled in yet".
            return "" if re.search(r"x{6,}|^REPLACE_", text, re.IGNORECASE) else text

        analytics_dir = value("PBI_ANALYTICS_DIR")
        report_url = value("PBI_REPORT_URL")
        if report_url:
            parsed = urllib.parse.urlparse(report_url)
            if parsed.scheme != "https" or parsed.hostname not in LINK_HOSTS or parsed.username or parsed.password:
                raise ValueError("PBI_REPORT_URL must be an https link on app.powerbi.com or app.fabric.microsoft.com.")
        report_title = value("PBI_REPORT_TITLE")[:60] or "Power BI"
        link = {"report_url": report_url, "report_title": report_title}
        vault, vault_secret = value("KEYVAULT_NAME"), value("KEYVAULT_SECRET_NAME")
        secret = value("PBI_CLIENT_SECRET")
        dashboards_json = value("PBI_DASHBOARDS")
        if not dashboards_json and value("PBI_REPORT_ID") and value("PBI_DATASET_ID"):
            dashboards_json = json.dumps([{
                "key": "default", "title": "Power BI Report",
                "report_id": value("PBI_REPORT_ID"), "dataset_id": value("PBI_DATASET_ID"),
            }])
        values = {
            "PBI_TENANT_ID": value("PBI_TENANT_ID"), "PBI_CLIENT_ID": value("PBI_CLIENT_ID"),
            "PBI_WORKSPACE_ID": value("PBI_WORKSPACE_ID"), "PBI_DASHBOARDS": dashboards_json,
        }
        if not any(values.values()) and not secret:
            return cls(analytics_dir=analytics_dir, **link)
        missing = [name for name, text in values.items() if not text]
        if not secret and not (vault and vault_secret):
            missing.append("PBI_CLIENT_SECRET (or KEYVAULT_NAME and KEYVAULT_SECRET_NAME)")
        if missing:
            # Setup in progress: stay disabled instead of stopping the whole app from starting.
            LOGGER.warning("Power BI is not configured yet; still missing: %s", ", ".join(missing))
            return cls(analytics_dir=analytics_dir, **link)
        if vault and not re.fullmatch(r"[A-Za-z0-9-]{3,24}", vault) or vault_secret and not re.fullmatch(r"[A-Za-z0-9-]{1,127}", vault_secret):
            raise ValueError("KEYVAULT_NAME and KEYVAULT_SECRET_NAME must be valid Key Vault names.")
        for name in ("PBI_TENANT_ID", "PBI_CLIENT_ID", "PBI_WORKSPACE_ID"):
            if not GUID.fullmatch(values[name]):
                raise ValueError(f"{name} must be a GUID.")
        try:
            entries = json.loads(values["PBI_DASHBOARDS"])
            if not isinstance(entries, list) or not entries or len(entries) > 12:
                raise ValueError
        except ValueError as error:
            raise ValueError("PBI_DASHBOARDS must be a JSON array of 1 to 12 dashboards.") from error
        dashboards, seen = [], set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Each PBI_DASHBOARDS entry must be an object.")
            key = str(entry.get("key", "")).strip().lower()
            report_id, dataset_id = str(entry.get("report_id", "")), str(entry.get("dataset_id", ""))
            roles = entry.get("rls_roles") or []
            if (
                not KEY.fullmatch(key) or key in seen or not GUID.fullmatch(report_id)
                or not GUID.fullmatch(dataset_id) or not isinstance(roles, list)
                or not all(isinstance(role, str) and 0 < len(role) <= 80 for role in roles)
            ):
                raise ValueError("Each dashboard needs a unique key, report_id, dataset_id and optional rls_roles list.")
            seen.add(key)
            title = str(entry.get("title") or DEFAULT_TITLES.get(key) or key.title())[:60]
            dashboards.append(Dashboard(key, title, report_id, dataset_id, tuple(roles)))
        try:
            minimum = int(value("PBI_REFRESH_MIN_SECONDS") or 120)
        except ValueError as error:
            raise ValueError("PBI_REFRESH_MIN_SECONDS must be a whole number.") from error
        flag = lambda *names: next((value(n).lower() for n in names if value(n)), "true") not in {"false", "0", "no"}
        return cls(
            values["PBI_TENANT_ID"], values["PBI_CLIENT_ID"], secret, vault, vault_secret,
            flag("PBI_ENABLE_RLS", "ENABLE_RLS"), values["PBI_WORKSPACE_ID"], tuple(dashboards), analytics_dir,
            value("PBI_RLS_USERNAME"), flag("PBI_AUTO_REFRESH", "AUTO_REFRESH"), max(30, minimum), **link,
        )


def _keyvault_secret(vault: str, name: str) -> str:
    """Read the client secret from Azure Key Vault with the app's managed identity (or az login locally)."""
    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError as error:
        raise AssistantError("Key Vault access needs the azure-identity and azure-keyvault-secrets packages.") from error
    try:
        client = SecretClient(vault_url=f"https://{vault}.vault.azure.net", credential=DefaultAzureCredential())
        return str(client.get_secret(name).value or "")
    except Exception as error:  # the Azure SDK raises many unrelated types; never echo their details
        LOGGER.error("Key Vault secret could not be read (%s)", type(error).__name__)
        raise AssistantError("The Power BI client secret could not be read from Key Vault. Check the vault access policy.") from error


POWERBI_NAME = re.compile(r"\b(?:pbi|power\s*bi)\b", re.IGNORECASE)
CONNECTION_QUESTION = re.compile(
    r"^\s*(?:are|is|do|does|have|has|can|did)\b[^?]{0,80}\b(?:connect(?:ed|ion)?|integrat\w*|link(?:ed)?|"
    r"configur\w*|set\s*up|work(?:ing)?|available|enabled|use|embed\w*)\b",
    re.IGNORECASE,
)
OTHER_TOPIC = re.compile(r"\b(?:desktop|gateway|excel|sql|mysql|how|why|what|which|steps?)\b", re.IGNORECASE)


def status_answer(question: str, service: "PowerBI | None") -> str | None:
    """A factual reply to "are you connected to Power BI?"; None for any other question."""
    text = question.strip()
    if (
        len(text) > 160 or not POWERBI_NAME.search(text)
        or not CONNECTION_QUESTION.search(text) or OTHER_TOPIC.search(text)
    ):
        return None
    if service is None:
        return (
            "No. Power BI dashboards are part of Sage Pilot's private workspace (Microsoft sign-in), which is not "
            "turned on for this site, so nothing here is connected to Power BI. This site cannot show or refresh "
            "Power BI reports. The owner can enable the private workspace and add the Power BI settings."
        )
    if service.link_mode:
        return (
            f"Partly. Sage Pilot links to your Power BI report ({service.config.report_title}); open Dashboards and "
            "choose Open in Power BI. It is not embedded here yet, because embedding needs a Power BI workspace on "
            "Fabric or Embedded capacity and the service principal settings (see powerbi/README.md)."
        )
    if service.configured:
        titles = ", ".join(d.title for d in service.config.dashboards)
        return (
            f"Yes. Power BI is set up in Sage Pilot with {len(service.config.dashboards)} embedded "
            f"dashboard(s): {titles}. Open Dashboards from the header or profile menu to view them and use "
            "Refresh data. Sage shows your reports and refreshes them; it does not read your Power BI data "
            "into this chat. If a report fails to load there, check the service principal and workspace access."
        )
    return (
        "Not yet. The Power BI integration is built into Sage Pilot, but its settings (PBI_TENANT_ID, "
        "PBI_CLIENT_ID, PBI_WORKSPACE_ID, the report and dataset IDs, and the client secret or Key Vault name) "
        "are still empty or placeholders. Once they are filled in and Sage is restarted, the Dashboards page "
        "will show your reports. The steps are in powerbi/README.md."
    )


def _urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as error:
        raw, status = error.read(), error.code
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        LOGGER.error("Power BI request could not connect (%s)", type(error).__name__)
        raise AssistantError("Power BI could not be reached. Please try again shortly.") from error
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


class PowerBI:
    def __init__(self, config: PowerBIConfig, transport: Transport | None = None, clock: Callable[[], float] = time.time,
                 secret_fetcher: Callable[[str, str], str] = _keyvault_secret):
        self.config = config
        self.transport = transport or _urllib_transport
        self.clock = clock
        self.secret_fetcher = secret_fetcher
        self._secret = config.secret
        self._token = ("", 0.0)
        self._refreshed: dict[str, float] = {}
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return self.config.configured

    @property
    def link_mode(self) -> bool:
        """No embedding settings, but a report link: Dashboards offers an Open in Power BI button."""
        return bool(self.config.report_url) and not self.config.configured

    @property
    def state(self) -> str:
        return "on" if self.configured else "link" if self.link_mode else "off"

    def link(self) -> dict[str, str] | None:
        return {"url": self.config.report_url, "title": self.config.report_title} if self.config.report_url else None

    def _dashboard(self, key: str) -> Dashboard:
        for dashboard in self.config.dashboards:
            if dashboard.key == key:
                return dashboard
        raise AssistantError("That dashboard is not configured.")

    def _access_token(self) -> str:
        with self._lock:
            token, expires = self._token
            if token and self.clock() < expires - 120:
                return token
            if not self._secret:
                self._secret = self.secret_fetcher(self.config.vault, self.config.vault_secret)
                if not self._secret:
                    raise AssistantError("The Power BI client secret in Key Vault is empty.")
            body = urllib.parse.urlencode({
                "grant_type": "client_credentials", "client_id": self.config.client,
                "client_secret": self._secret, "scope": SCOPE,
            }).encode()
            status, data = self.transport(
                "POST", f"https://login.microsoftonline.com/{self.config.tenant}/oauth2/v2.0/token",
                {"Content-Type": "application/x-www-form-urlencoded"}, body,
            )
            token = data.get("access_token")
            if status != 200 or not isinstance(token, str):
                self._secret = self.config.secret  # a rotated Key Vault secret is re-read on the next attempt
                LOGGER.error("Power BI sign-in failed (http=%s)", status)
                raise AssistantError("Power BI sign-in failed. Ask the owner to check the Power BI service principal settings.")
            self._token = (token, self.clock() + float(data.get("expires_in") or 3000))
            return token

    def _api(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode()
        return self.transport(method, f"{API_ROOT}/groups/{self.config.workspace}{path}", headers, payload)

    def public_dashboards(self) -> list[dict[str, Any]]:
        return [
            {"key": d.key, "title": d.title, "rls": bool(d.rls_roles and self.config.enable_rls)}
            for d in self.config.dashboards
        ]

    def embed(self, key: str, username: str) -> dict[str, Any]:
        """A view-only embed token, scoped to one report and (when roles are set) to the caller's data."""
        dashboard = self._dashboard(key)
        status, report = self._api("GET", f"/reports/{dashboard.report_id}")
        embed_url = report.get("embedUrl")
        parsed = urllib.parse.urlparse(embed_url) if isinstance(embed_url, str) else None
        if status != 200 or parsed is None or parsed.scheme != "https" or parsed.hostname != EMBED_HOST:
            LOGGER.error("Power BI report lookup failed (http=%s)", status)
            raise AssistantError("The Power BI report could not be loaded. Check the report ID and workspace access.")
        request: dict[str, Any] = {"accessLevel": "View"}
        if dashboard.rls_roles and self.config.enable_rls:
            if not username:
                raise AssistantError("Row-level security needs a signed-in user.")
            request["identities"] = [{
                "username": username, "roles": list(dashboard.rls_roles), "datasets": [dashboard.dataset_id],
            }]
        status, token = self._api("POST", f"/reports/{dashboard.report_id}/GenerateToken", request)
        if status != 200 or not isinstance(token.get("token"), str):
            LOGGER.error("Power BI embed token failed (http=%s)", status)
            raise AssistantError("Power BI could not issue an embed token. Check workspace capacity and permissions.")
        return {
            "key": dashboard.key, "title": dashboard.title, "report_id": dashboard.report_id,
            "embed_url": embed_url, "token": token["token"], "expiration": token.get("expiration", ""),
        }

    def refresh(self, key: str | None = None) -> list[dict[str, str]]:
        """Queue refreshes for one dashboard's dataset, or every distinct dataset. Rapid repeats are skipped."""
        targets = [self._dashboard(key)] if key else list(self.config.dashboards)
        results, done = [], set()
        for dashboard in targets:
            if dashboard.dataset_id in done:
                continue
            done.add(dashboard.dataset_id)
            now = self.clock()
            with self._lock:
                recent = now - self._refreshed.get(dashboard.dataset_id, -1e9) < self.config.refresh_min_seconds
                if not recent:
                    self._refreshed[dashboard.dataset_id] = now
            if recent:
                results.append({"dashboard": dashboard.key, "status": "skipped",
                                "detail": "A refresh was requested moments ago."})
                continue
            status, data = self._api("POST", f"/datasets/{dashboard.dataset_id}/refreshes", {"notifyOption": "MailOnFailure"})
            if status in {200, 202}:
                results.append({"dashboard": dashboard.key, "status": "queued", "detail": "Refresh started."})
            else:
                with self._lock:
                    self._refreshed.pop(dashboard.dataset_id, None)
                LOGGER.error("Power BI refresh request failed (http=%s)", status)
                detail = "Power BI refused the refresh (daily limit or a refresh is already running)." if status == 429 \
                    else "Power BI could not start the refresh. Check dataset permissions."
                results.append({"dashboard": dashboard.key, "status": "failed", "detail": detail})
        return results

    def refresh_status(self, key: str) -> dict[str, Any]:
        dashboard = self._dashboard(key)
        status, data = self._api("GET", f"/datasets/{dashboard.dataset_id}/refreshes?$top=5")
        if status != 200:
            raise AssistantError("Power BI refresh history is unavailable right now.")
        history = [
            {"status": item.get("status", "Unknown"), "type": item.get("refreshType", ""),
             "start": item.get("startTime", ""), "end": item.get("endTime", "")}
            for item in data.get("value", [])[:5] if isinstance(item, dict)
        ]
        return {"dashboard": key, "latest": history[0] if history else None, "history": history}

    def publish_parquet(self, folder: Path, name: str, info: Mapping[str, Any] | None = None) -> int:
        """Copy converted Parquet files into the analytics zone and record them in its metadata catalog."""
        if not self.config.analytics_dir:
            return 0
        slug = re.sub(r"[^\w.-]+", "_", name).strip("._")[:80] or "dataset"
        zone = Path(self.config.analytics_dir).expanduser()
        target = zone / slug
        files = sorted(Path(folder).rglob("*.parquet"))
        for source in files:
            destination = target / source.relative_to(folder)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        catalog_path = zone / "catalog.json"
        try:
            catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else {}
        except ValueError:
            catalog = {}
        catalog[slug] = {
            "published": datetime.now(timezone.utc).isoformat(), "files": len(files),
            "source_bytes": int((info or {}).get("source_bytes") or 0),
            "parquet_bytes": int((info or {}).get("parquet_bytes") or 0),
            "sheets": [str(sheet.get("name", "")) for sheet in (info or {}).get("sheets", []) if isinstance(sheet, dict)],
        }
        temporary = catalog_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(catalog, indent=2))
        os.replace(temporary, catalog_path)
        return len(files)

    def on_dataset_ready(self, folder: Path, name: str, info: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Upload automation: publish Parquet, then refresh Power BI. Never raises, so uploads cannot fail here."""
        outcome: dict[str, Any] = {"published": 0, "refresh": []}
        try:
            outcome["published"] = self.publish_parquet(folder, name, info)
        except OSError as error:
            LOGGER.error("Publishing Parquet to the analytics zone failed (%s)", type(error).__name__)
            outcome["publish_error"] = True
        if self.configured and self.config.auto_refresh:
            try:
                outcome["refresh"] = self.refresh()
            except AssistantError as error:
                LOGGER.error("Automatic Power BI refresh failed: %s", error)
                outcome["refresh_error"] = True
        return outcome
