"""Permission-gated catalog of data files on the local Desktop (local Mac app only)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from sql_assistant import AssistantError

DATA_TYPES = {
    ".xlsx": "Excel workbook", ".xlsm": "Excel macro workbook", ".xls": "Excel 97-2003 workbook",
    ".csv": "CSV", ".tsv": "Tab-separated text", ".txt": "Text", ".json": "JSON", ".pdf": "PDF",
    ".accdb": "Access database", ".mdb": "Access database", ".parquet": "Parquet", ".xml": "XML",
}
# What each type can do today: chat (Excel questions), story (clean/chart), or catalog only.
LOADABLE = {".xlsx": "chat", ".xls": "story", ".csv": "story", ".tsv": "story", ".json": "story", ".parquet": "chat"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "Library", ".Trash", "Applications"}
SENSITIVE = re.compile(
    r"pass(word|wd)?|secret|credential|token|api[_ -]?key|private[_ -]?key|\.env\b|bank|statement|tax|"
    r"passport|\bssn\b|social[_ -]?security|medical|health|payroll|salary|salaries|confidential|\bid[_ -]?card",
    re.IGNORECASE,
)
MAX_FILES = 3000
MAX_DEPTH = 8
MAX_SECONDS = 15
MAX_LOAD_BYTES = 50 * 1024 * 1024
MAX_LARGE_BYTES = 10 * 1024 * 1024 * 1024


def default_root() -> Path:
    return Path.home() / "Desktop"


def scan(root: Path) -> dict[str, Any]:
    """Recursively list data files under root without opening them."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise AssistantError(f"The folder {root} was not found.")
    started, files, truncated = time.monotonic(), [], False
    for directory, folders, names in os.walk(root, followlinks=False):
        depth = len(Path(directory).relative_to(root).parts)
        folders[:] = [name for name in folders if not name.startswith(".") and name not in SKIP_DIRS and depth < MAX_DEPTH]
        for name in names:
            suffix = Path(name).suffix.lower()
            if name.startswith((".", "~$")) or suffix not in DATA_TYPES:
                continue
            path = Path(directory) / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            files.append({
                "id": hashlib.sha256(relative.encode()).hexdigest()[:20], "name": name, "path": relative,
                "folder": str(Path(relative).parent) if "/" in relative else "",
                "type": DATA_TYPES[suffix], "suffix": suffix, "bytes": info.st_size, "modified": info.st_mtime,
                "action": LOADABLE.get(suffix, "catalog"), "sensitive": bool(SENSITIVE.search(relative)),
            })
            if len(files) >= MAX_FILES or time.monotonic() - started > MAX_SECONDS:
                truncated = True
                break
        if truncated:
            break
    files.sort(key=lambda item: item["modified"], reverse=True)
    return {"root": str(root), "files": files, "truncated": truncated, "scanned_at": time.time(),
            "suggestions": suggest(files)}


def suggest(files: list[dict[str, Any]], limit: int = 6) -> list[str]:
    """Loadable, non-sensitive, non-empty files; recent and data-like names first."""
    def score(item: dict[str, Any]) -> float:
        bonus = 1.5 if re.search(r"data|sales|report|analysis|employee|customer|kpi|dataset|retention", item["name"], re.I) else 1
        age_days = max((time.time() - item["modified"]) / 86400, 0)
        return bonus / (1 + age_days / 30)
    usable = [item for item in files if item["action"] != "catalog" and not item["sensitive"] and 0 < item["bytes"] <= MAX_LARGE_BYTES]
    return [item["id"] for item in sorted(usable, key=score, reverse=True)[:limit]]


def resolve(root: Path, entry: dict[str, Any], max_bytes: int = MAX_LOAD_BYTES) -> Path:
    """Map a catalog entry back to a real file, refusing anything outside root."""
    root = root.expanduser().resolve()
    path = (root / entry["path"]).resolve()
    if root not in path.parents or path.is_symlink() or not path.is_file():
        raise AssistantError("That file is no longer available. Rescan the Desktop and try again.")
    if path.stat().st_size > max_bytes:
        raise AssistantError(f"Files can be at most {max_bytes // (1024 * 1024):,} MB.")
    return path


def json_as_csv(content: bytes) -> bytes:
    """Convert a JSON array of flat records into CSV for the data story pipeline."""
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as error:
        raise AssistantError("This JSON file could not be read as UTF-8 JSON.") from error
    if isinstance(data, dict):
        lists = [value for value in data.values() if isinstance(value, list)]
        data = lists[0] if len(lists) == 1 else data
    if not isinstance(data, list) or not data or not all(isinstance(item, dict) for item in data):
        raise AssistantError("Only JSON files containing a list of records (objects) can be analysed.")
    columns: list[str] = []
    for item in data:
        for key in item:
            if key not in columns:
                columns.append(str(key))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    for item in data:
        writer.writerow([
            json.dumps(value) if isinstance(value, (dict, list)) else ("" if value is None else value)
            for value in (item.get(column) for column in columns)
        ])
    return output.getvalue().encode("utf-8")


def tsv_as_csv(content: bytes) -> bytes:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise AssistantError("This text file is not UTF-8 encoded.") from error
    output = io.StringIO()
    csv.writer(output).writerows(csv.reader(io.StringIO(text), delimiter="\t"))
    return output.getvalue().encode("utf-8")
