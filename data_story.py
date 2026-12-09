"""Data story: upload a CSV/Excel file, check and clean its quality, and build
an actual-vs-previous-year story with charts, summary, and recommendations."""
from __future__ import annotations

import contextvars
import csv
import gzip
import io
import itertools
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import pandas as pd

from parquet_store import frame_bytes, frame_from_bytes, is_parquet
from privacy import private_column, protect_text
from sql_assistant import AssistantError
from storage import Store

LOGGER = logging.getLogger(__name__)

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 400 * 1024 * 1024
MAX_CELLS = 3_000_000
MAX_ROWS = 300_000
MAX_COLUMNS = 128
MAX_FILES_PER_SESSION = 5
MAX_FILES_TOTAL = 60
LIFETIME_SECONDS = 7 * 86400
ALLOWED_SUFFIXES = (".csv", ".xlsx", ".xls")
PREVIEW_PAGE = 50
PROFILE_SAMPLE = 5000
TOP_GROUPS = 12
FLAG_COLUMN = "quality_flags"
MONTHS = ("January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")

# One heavy parse/clean/story calculation at a time keeps memory predictable on small containers.
_HEAVY_WORK = threading.BoundedSemaphore(1)


@contextmanager
def heavy_work(timeout: float = 25.0) -> Iterator[None]:
    if not _HEAVY_WORK.acquire(timeout=timeout):
        raise AssistantError("Sage is busy processing another file. Please try again in a moment.")
    try:
        yield
    finally:
        _HEAVY_WORK.release()


class UploadJobs:
    """Runs upload processing in a background thread so slow files outlive the HTTP request limit."""

    MAX_PENDING = 3
    KEEP_SECONDS = 3600

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start(self, owner: str, work: Callable[..., Any]) -> str:
        """Run work in the background; work may accept a report(stage) callback for progress messages."""
        with self._lock:
            cutoff = time.time() - self.KEEP_SECONDS
            for key in [key for key, job in self._jobs.items() if job["status"] != "processing" and job["updated"] < cutoff]:
                del self._jobs[key]
            if sum(job["status"] == "processing" for job in self._jobs.values()) >= self.MAX_PENDING:
                raise AssistantError("Sage is busy processing other files. Please try again in a few minutes.")
            identity = uuid4().hex
            job = {"owner": owner, "status": "processing", "story": None, "error": None, "stage": "Scanning file",
                   "updated": time.time(), "done": threading.Event()}
            self._jobs[identity] = job
        # Carry the request's log context into the worker thread.
        context = contextvars.copy_context()

        def runner() -> None:
            try:
                def report(stage: str) -> None:
                    with self._lock:
                        job["stage"] = stage

                try:
                    signature_takes_report = work.__code__.co_argcount > 0
                except AttributeError:
                    signature_takes_report = False
                value = context.run(work, report) if signature_takes_report else context.run(work)
                result = {"status": "done", "story": value}
            except AssistantError as error:
                LOGGER.warning("Data-story upload was rejected: %s", error)
                result = {"status": "failed", "error": str(error)}
            except Exception:
                LOGGER.exception("Data-story upload processing failed")
                result = {"status": "failed", "error": "Sage could not process this file. Please try again."}
            with self._lock:
                job.update(result, updated=time.time())
            job["done"].set()

        threading.Thread(target=runner, name="story-upload", daemon=True).start()
        return identity

    def wait(self, owner: str, identity: str, seconds: float) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(identity) if re.fullmatch(r"[0-9a-f]{32}", identity or "") else None
        if job is None or job["owner"] != owner:
            raise AssistantError("This upload is no longer being processed. Upload the file again.")
        job["done"].wait(seconds)
        with self._lock:
            return {key: job[key] for key in ("status", "story", "error", "stage")}


# --------------------------------------------------------------------------- storage

FILE_MARKER = b"parquet-file"
FILE_MARKER_PREFIX = FILE_MARKER + b":"


def pack(frame: pd.DataFrame) -> bytes:
    return frame_bytes(frame)


def unpack(blob: bytes) -> pd.DataFrame:
    if is_parquet(blob):
        return frame_from_bytes(blob)
    # Copies saved before Parquet storage were gzip-compressed CSV.
    return pd.read_csv(io.BytesIO(gzip.decompress(blob)), dtype=str, keep_default_na=False)


class StoryStore:
    """Story metadata in SQLite; the data itself as compressed Parquet files in <store>/parquet/stories/<id>."""

    def __init__(self, store: Store):
        self.store = store
        self.folder = Path(store.path).parent / "parquet" / "stories"
        self._lock_guard = threading.Lock()
        self._story_locks: dict[str, threading.Lock] = {}
        with store.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS stories ("
                "id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL, "
                "raw BLOB NOT NULL, cleaned BLOB, meta TEXT NOT NULL, "
                "created REAL NOT NULL, expires REAL NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS stories_owner ON stories(owner)")
        self.cleanup()

    def _story_lock(self, identity: str) -> threading.Lock:
        with self._lock_guard:
            return self._story_locks.setdefault(identity, threading.Lock())

    def _write(self, identity: str, kind: str, data: bytes, *, generation: bool = False) -> bytes:
        folder = self.folder / identity
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        filename = f"{kind}.{uuid4().hex}.parquet" if generation else f"{kind}.parquet"
        target = folder / filename
        temporary = folder / f".{kind}.{uuid4().hex}.tmp"
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return FILE_MARKER_PREFIX + filename.encode() if generation else FILE_MARKER

    def _read(self, identity: str, kind: str, value: Optional[bytes]) -> Optional[bytes]:
        if value != FILE_MARKER and not (value or b"").startswith(FILE_MARKER_PREFIX):
            return value
        if value == FILE_MARKER:
            filename = f"{kind}.parquet"
        else:
            filename = bytes(value or b"")[len(FILE_MARKER_PREFIX):].decode("ascii")
            if not re.fullmatch(rf"{kind}\.[0-9a-f]{{32}}\.parquet", filename):
                raise AssistantError("This file's stored reference is invalid.")
        path = self.folder / identity / filename
        if not path.is_file():
            raise AssistantError("This file's stored data is missing. Upload it again to continue.")
        return path.read_bytes()

    def _discard_generations(self, identity: str, keep: Iterable[bytes]) -> None:
        kept = set()
        for marker in keep:
            if marker == FILE_MARKER:
                continue
            if marker.startswith(FILE_MARKER_PREFIX):
                kept.add(marker[len(FILE_MARKER_PREFIX):].decode("ascii"))
        folder = self.folder / identity
        for path in folder.glob("*.????????????????????????????????.parquet"):
            if path.name not in kept:
                path.unlink(missing_ok=True)

    def _remove(self, identities: Iterable[str]) -> None:
        for identity in identities:
            with self._story_lock(identity):
                shutil.rmtree(self.folder / identity, ignore_errors=True)

    def cleanup(self) -> None:
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            expired = [row["id"] for row in db.execute("SELECT id FROM stories WHERE expires<=?", (time.time(),))]
            db.execute("DELETE FROM stories WHERE expires<=?", (time.time(),))
        self._remove(expired)
        if expired:
            LOGGER.info("Expired data-story uploads removed (count=%s)", len(expired))

    def add(self, owner: str, filename: str, raw: pd.DataFrame, meta: dict[str, Any]) -> str:
        self.cleanup()
        identity = uuid4().hex
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM stories WHERE owner=?", (owner,)).fetchone()[0] >= MAX_FILES_PER_SESSION:
                raise AssistantError(
                    f"You already have {MAX_FILES_PER_SESSION} uploaded files. Delete one before uploading another."
                )
            if db.execute("SELECT COUNT(*) FROM stories").fetchone()[0] >= MAX_FILES_TOTAL:
                raise AssistantError("Sage has reached its upload capacity. Please try again later.")
            marker = self._write(identity, "raw", pack(raw))
            db.execute(
                "INSERT INTO stories VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                (identity, owner, filename, marker, json.dumps(meta), now, now + LIFETIME_SECONDS),
            )
        return identity

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT id, filename, meta, cleaned IS NOT NULL AS cleaned, created FROM stories "
                "WHERE owner=? AND expires>? ORDER BY created DESC",
                (owner, time.time()),
            ).fetchall()
        result = []
        for row in rows:
            meta = json.loads(row["meta"])
            result.append({
                "id": row["id"], "filename": row["filename"], "cleaned": bool(row["cleaned"]),
                "rows": meta.get("rows"), "columns": meta.get("columns"), "created": row["created"],
                "source": meta.get("source"),
            })
        return result

    def get(self, owner: str, identity: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{32}", identity or ""):
            raise AssistantError("File not found.")
        with self._story_lock(identity):
            with self.store.connect() as db:
                row = db.execute(
                    "SELECT * FROM stories WHERE id=? AND owner=? AND expires>?", (identity, owner, time.time())
                ).fetchone()
            if row is None:
                raise AssistantError("This file was deleted or has expired. Upload it again to continue.")
            return {"id": row["id"], "filename": row["filename"], "raw": self._read(identity, "raw", row["raw"]),
                    "cleaned": self._read(identity, "cleaned", row["cleaned"]), "meta": json.loads(row["meta"])}

    def save(self, owner: str, identity: str, meta: dict[str, Any], cleaned: Optional[bytes] = None) -> None:
        with self._story_lock(identity):
            with self.store.connect() as db:
                if cleaned is None:
                    db.execute("UPDATE stories SET meta=? WHERE id=? AND owner=?", (json.dumps(meta), identity, owner))
                else:
                    if db.execute("SELECT 1 FROM stories WHERE id=? AND owner=?", (identity, owner)).fetchone() is None:
                        return
                    db.execute(
                        "UPDATE stories SET meta=?, cleaned=? WHERE id=? AND owner=?",
                        (json.dumps(meta), self._write(identity, "cleaned", cleaned), identity, owner),
                    )

    def replace(self, owner: str, identity: str, meta: dict[str, Any], raw: pd.DataFrame, cleaned: bytes) -> bool:
        """Replace a scheduled source in place while preserving its stable story identity."""
        now = time.time()
        with self._story_lock(identity):
            with self.store.connect() as db:
                old = db.execute(
                    "SELECT raw, cleaned FROM stories WHERE id=? AND owner=? AND expires>?",
                    (identity, owner, now),
                ).fetchone()
                if old is None:
                    return False
            raw_marker = self._write(identity, "raw", pack(raw), generation=True)
            clean_marker = self._write(identity, "cleaned", cleaned, generation=True)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                updated = db.execute(
                    "UPDATE stories SET filename=?, raw=?, cleaned=?, meta=?, expires=? "
                    "WHERE id=? AND owner=? AND expires>?",
                    (meta["filename"], raw_marker, clean_marker, json.dumps(meta), now + LIFETIME_SECONDS,
                     identity, owner, now),
                ).rowcount
            if updated == 1:
                self._discard_generations(
                    identity, [raw_marker, clean_marker, bytes(old["raw"]), bytes(old["cleaned"] or b"")],
                )
            return updated == 1

    def delete(self, owner: str, identity: str) -> bool:
        with self._story_lock(identity):
            with self.store.connect() as db:
                db.execute("PRAGMA secure_delete=ON")
                removed = db.execute("DELETE FROM stories WHERE id=? AND owner=?", (identity, owner)).rowcount > 0
            if removed:
                shutil.rmtree(self.folder / identity, ignore_errors=True)
            return removed

    def delete_owner(self, owner: str) -> int:
        with self.store.connect() as db:
            identities = [row["id"] for row in db.execute("SELECT id FROM stories WHERE owner=?", (owner,))]
        removed = 0
        for identity in identities:
            with self._story_lock(identity):
                with self.store.connect() as db:
                    db.execute("PRAGMA secure_delete=ON")
                    removed += db.execute("DELETE FROM stories WHERE id=? AND owner=?", (identity, owner)).rowcount
                shutil.rmtree(self.folder / identity, ignore_errors=True)
        return removed


# --------------------------------------------------------------------------- reading files

def validate_filename(filename: str) -> str:
    name = (filename or "").strip()
    if (
        not name or len(name) > 160 or name.startswith(".")
        or any(char in name for char in "/\\\x00")
        or Path(name).suffix.lower() not in ALLOWED_SUFFIXES
    ):
        raise AssistantError("Upload a .csv, .xlsx, or .xls file with a plain filename.")
    return name


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    return str(value)


HEADER_PROBE_ROWS = 25
NUMERIC_CELL = re.compile(r"^[-+]?[\d.,\s]+%?$")


def header_row_index(candidates: Sequence[Sequence[str]]) -> int:
    """Index of the header among the first non-empty rows, skipping report titles and metadata above it.

    Title rows are narrow (a name, a "Generated: ..." line); the header is the first row that is nearly as
    wide as the widest probe row and mostly text. A file whose first row is already wide keeps index 0.
    """
    filled = [[value.strip() for value in row if value.strip()] for row in candidates]
    widest = max((len(row) for row in filled), default=0)
    if widest < 4 or len(filled[0]) * 2 >= widest:
        return 0
    for index, row in enumerate(filled):
        numeric = sum(bool(NUMERIC_CELL.match(value)) for value in row)
        if len(row) >= max(3, 0.8 * widest) and numeric <= 0.3 * len(row):
            return index
    return 0


def frame_from_rows(rows: Iterable[Sequence[Any]]) -> pd.DataFrame:
    def trimmed(raw_row: Sequence[Any]) -> list[str]:
        row = [value if type(value) is str else cell_text(value) for value in raw_row]
        while row and not row[-1].strip():
            row.pop()
        return row

    source = iter(rows)
    probe: list[list[str]] = []
    for raw_row in source:
        row = trimmed(raw_row)
        if not probe and not any(value.strip() for value in row):
            continue  # leading blank rows
        probe.append(row)
        if len(probe) >= HEADER_PROBE_ROWS:
            break
    if not probe:
        raise AssistantError("The file has no header row or data.")
    filled = [position for position, row in enumerate(probe) if any(value.strip() for value in row)]
    if len(probe[0]) > MAX_COLUMNS:
        raise AssistantError(f"The file has more than {MAX_COLUMNS} columns.")
    position = filled[header_row_index([probe[item] for item in filled])]
    skipped = filled.index(position)
    header = probe[position]
    if len(header) > MAX_COLUMNS:
        raise AssistantError(f"The file has more than {MAX_COLUMNS} columns.")
    marker = [value.strip().lower() for value in header]
    body: list[list[str]] = []
    cells = 0
    for row in itertools.chain(probe[position + 1:], (trimmed(item) for item in source)):
        if len(row) > MAX_COLUMNS:
            raise AssistantError(f"The file has more than {MAX_COLUMNS} columns.")
        if [value.strip().lower() for value in row] == marker:
            continue  # a header repeated inside the data (for example at each page break)
        body.append(row)
        cells += len(row)
        if len(body) > MAX_ROWS or cells > MAX_CELLS:
            raise AssistantError(
                f"The file is too large to analyse (limit {MAX_ROWS:,} rows and {MAX_CELLS:,} cells)."
            )
    width = max([len(header), *(len(row) for row in body)]) if body else len(header)
    names: list[str] = []
    seen: dict[str, int] = {}
    for index in range(width):
        name = re.sub(r"\s+", " ", header[index].strip()) if index < len(header) else ""
        name = name[:80] or f"Column {index + 1}"
        key = name.lower()
        if key in seen:
            seen[key] += 1
            name = f"{name}_{seen[key]}"
        else:
            seen[key] = 1
        names.append(name)
    data = [row + [""] * (width - len(row)) for row in body]
    frame = pd.DataFrame(data, columns=names, dtype=str)
    frame.attrs["skipped_title_rows"] = skipped
    return frame


def read_csv_rows(content: bytes) -> Iterator[list[str]]:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if "\x00" in text[:4096]:
        raise AssistantError("This does not look like a text CSV file.")
    sample = text[:65536]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    try:
        yield from csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    except csv.Error as error:
        raise AssistantError(
            "The CSV could not be read: a cell is too large or a quote is not closed. Check the file and try again."
        ) from error


BUILTIN_DATE_FORMATS = set(range(14, 23)) | {45, 46, 47}
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
STRICT_REL_NS = "{http://purl.oclc.org/ooxml/officeDocument/relationships}id"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _column_index(reference: str) -> int:
    index = 0
    for char in reference:
        if "A" <= char <= "Z":
            index = index * 26 + ord(char) - 64
        else:
            break
    return index - 1


def _part(archive: ZipFile, name: str) -> Optional[bytes]:
    try:
        if archive.getinfo(name).file_size > MAX_XML_PART:
            raise AssistantError("This workbook is too complex to read.")
        return archive.read(name)
    except KeyError:
        return None


DTD_MARKERS = re.compile(rb"<!(DOCTYPE|ENTITY)|\x00", re.IGNORECASE)
XML_DECLARATION = re.compile(rb"^(?:\xef\xbb\xbf)?\s*<\?xml[^>]*?encoding\s*=\s*[\"']([A-Za-z0-9._-]+)[\"']")
SAFE_ENCODINGS = {b"utf-8", b"utf8"}
MAX_XML_PART = 10 * 1024 * 1024
MAX_SHARED_CHARS = 60_000_000


def _blocked() -> AssistantError:
    return AssistantError("This workbook contains XML features that are not allowed.")


def _no_dtd(data: bytes) -> bytes:
    if DTD_MARKERS.search(data):
        raise _blocked()
    return data


def _check_head(data: bytes) -> None:
    """Accept only UTF-8 parts (byte scanning for DTDs is reliable only in an ASCII-compatible encoding)."""
    if data[:2] in (b"\xfe\xff", b"\xff\xfe") or data[:1] == b"\x00":
        raise _blocked()
    declared = XML_DECLARATION.match(data)
    if declared and declared.group(1).lower() not in SAFE_ENCODINGS:
        raise _blocked()


def fromstring(data: bytes) -> Any:
    from xml.etree.ElementTree import fromstring as parse

    _check_head(data)
    return parse(_no_dtd(data))


def iterparse(stream: Any, events: tuple[str, ...] = ("end",)) -> Iterator[tuple[str, Any]]:
    """C-accelerated streaming parse. DTDs and entity declarations (which can only appear before the root element) are rejected."""
    from xml.etree.ElementTree import XMLPullParser

    parser = XMLPullParser(events=events)
    tail = b""
    chunk = stream.read(1 << 20)
    _check_head(chunk)
    while chunk:
        _no_dtd(tail + chunk)
        tail = chunk[-16:]
        parser.feed(chunk)
        yield from parser.read_events()
        chunk = stream.read(1 << 20)
    parser.close()
    yield from parser.read_events()


def fast_xlsx_rows(content: bytes, preferred: Optional[str] = None) -> tuple[Iterator[Sequence[Any]], str, list[str]]:
    """Stream cell values from an .xlsx much faster than openpyxl for large sheets."""
    archive = ZipFile(io.BytesIO(content))
    workbook_xml = fromstring(_part(archive, "xl/workbook.xml") or b"")
    date1904 = any(_local(node.tag) == "workbookPr" and node.get("date1904") in ("1", "true") for node in workbook_xml.iter())
    relationships = {}
    rels = _part(archive, "xl/_rels/workbook.xml.rels")
    for node in fromstring(rels).iter() if rels else []:
        if _local(node.tag) == "Relationship":
            target = node.get("Target", "")
            relationships[node.get("Id")] = target.lstrip("/") if target.startswith("/") else "xl/" + target
    sheets = [
        (node.get("name"), relationships.get(node.get(REL_NS) or node.get(STRICT_REL_NS)))
        for node in workbook_xml.iter()
        if _local(node.tag) == "sheet" and node.get("state", "visible") == "visible"
    ]
    sheets = [(name, path) for name, path in sheets if path]
    if not sheets:
        raise AssistantError("The workbook has no visible worksheet.")
    shared: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        total = 0
        root = None
        stream = archive.open("xl/sharedStrings.xml")
        for event, node in iterparse(stream, ("start", "end")):
            if event == "start":
                if root is None:
                    root = node
                continue
            if _local(node.tag) == "si":
                parts = []
                for child in node:
                    tag = _local(child.tag)
                    if tag == "t":
                        parts.append(child.text or "")
                    elif tag == "r":
                        parts.extend(grand.text or "" for grand in child if _local(grand.tag) == "t")
                value = "".join(parts)
                total += len(value)
                if len(shared) >= MAX_CELLS or total > MAX_SHARED_CHARS:
                    raise AssistantError("This workbook has too much text to analyse.")
                shared.append(value)
                root.clear()
        stream.close()
    date_styles: set[int] = set()
    styles = _part(archive, "xl/styles.xml")
    if styles:
        root = fromstring(styles)
        custom = {}
        for node in root.iter():
            if _local(node.tag) == "numFmt":
                code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", node.get("formatCode", "")).lower()
                custom[int(node.get("numFmtId", "0"))] = bool(re.search(r"[dmyh]", code)) and "general" not in code
        for parent in root.iter():
            if _local(parent.tag) == "cellXfs":
                for index, xf in enumerate(child for child in parent if _local(child.tag) == "xf"):
                    number_format = int(xf.get("numFmtId", "0"))
                    if number_format in BUILTIN_DATE_FORMATS or custom.get(number_format):
                        date_styles.add(index)
    name, path = next((item for item in sheets if item[0] == preferred), sheets[0])
    origin = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)

    def rows() -> Iterator[Sequence[Any]]:
        try:
            with archive.open(path) as stream:
                current: list[Any] = []
                ns = None
                sheet_data = None
                for event, node in iterparse(stream, ("start", "end")):
                    tag = node.tag
                    if event == "start":
                        if sheet_data is None and tag.endswith("sheetData"):
                            sheet_data = node
                        continue
                    if ns is None:
                        ns = tag[:tag.index("}") + 1] if tag.startswith("{") else ""
                        c_tag, row_tag, v_tag, is_tag, t_tag = (ns + name for name in ("c", "row", "v", "is", "t"))
                    if tag == c_tag:
                        reference = node.get("r")
                        if reference:
                            position = _column_index(reference)
                            if position >= MAX_COLUMNS:
                                raise AssistantError(f"The file has more than {MAX_COLUMNS} columns.")
                            if position > len(current):
                                current.extend([None] * (position - len(current)))
                        if len(current) >= MAX_COLUMNS:
                            raise AssistantError(f"The file has more than {MAX_COLUMNS} columns.")
                        kind = node.get("t")
                        if kind == "inlineStr":
                            inline = node.find(is_tag)
                            current.append(None if inline is None else "".join(item.text or "" for item in inline.iter(t_tag)))
                        else:
                            v = node.find(v_tag)
                            raw = None if v is None else v.text
                            if raw is None:
                                current.append(None)
                            elif kind == "s":
                                current.append(shared[int(raw)] if raw.isdigit() and int(raw) < len(shared) else "")
                            elif kind == "str":
                                current.append(raw)
                            elif kind == "b":
                                current.append(raw == "1")
                            elif kind == "e":
                                current.append(None)
                            else:
                                try:
                                    number = float(raw)
                                except ValueError:
                                    current.append(raw)
                                    continue
                                if date_styles and int(node.get("s", "0")) in date_styles and 0 <= number < 2958466:
                                    current.append(origin + timedelta(milliseconds=round(number * 86_400_000)))
                                else:
                                    current.append(number)
                        node.clear()
                    elif tag == row_tag:
                        yield current
                        current = []
                        if sheet_data is not None:
                            sheet_data.clear()
        finally:
            archive.close()

    return rows(), name, [item[0] for item in sheets]


def check_xlsx_archive(content: bytes) -> None:
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
    except (BadZipFile, OSError) as error:
        raise AssistantError("The workbook could not be read. Check it is a valid, unencrypted .xlsx file.") from error
    if len(infos) > 5000 or sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
        raise AssistantError("This workbook is too large when expanded.")
    if any(info.filename.lower().endswith(".bin") or "externallinks/" in info.filename.lower() for info in infos):
        raise AssistantError("Macros, embedded objects, and linked workbooks are not supported.")


def read_xlsx_rows(content: bytes, preferred: Optional[str] = None) -> tuple[Iterator[Sequence[Any]], str, list[str]]:
    from openpyxl import load_workbook

    try:
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    except AssistantError:
        raise
    except (BadZipFile, OSError, ValueError, KeyError) as error:
        raise AssistantError("The workbook could not be read. Check it is a valid, unencrypted .xlsx file.") from error
    sheets = [sheet.title for sheet in book.worksheets if sheet.sheet_state == "visible"]
    if not sheets:
        book.close()
        raise AssistantError("The workbook has no visible worksheet.")
    chosen = preferred if preferred in sheets else sheets[0]
    sheet = book[chosen]

    def rows() -> Iterator[Sequence[Any]]:
        try:
            yield from sheet.iter_rows(values_only=True)
        finally:
            book.close()

    return rows(), chosen, sheets


def read_xls_rows(content: bytes) -> tuple[Iterator[Sequence[Any]], str, list[str]]:
    try:
        import xlrd
    except ImportError as error:  # pragma: no cover - dependency is in requirements.txt
        raise AssistantError(".xls support is not installed on this server.") from error
    try:
        book = xlrd.open_workbook(file_contents=content, on_demand=True)
    except Exception as error:  # xlrd raises several unrelated error types
        raise AssistantError("The .xls workbook could not be read. Check it is a valid, unencrypted file.") from error
    names = book.sheet_names()
    visible = [name for index, name in enumerate(names) if not book.sheet_by_index(index).visibility] or names
    sheet = book.sheet_by_name(visible[0])
    if sheet.nrows * max(sheet.ncols, 1) > MAX_CELLS + MAX_COLUMNS:
        raise AssistantError(f"The file is too large to analyse (limit {MAX_CELLS:,} cells).")

    def value(cell: Any) -> Any:
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                return xlrd.xldate_as_datetime(cell.value, book.datemode)
            except (ValueError, OverflowError):
                return cell.value
        if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
            return None
        if cell.ctype == xlrd.XL_CELL_BOOLEAN:
            return bool(cell.value)
        return cell.value

    def rows() -> Iterator[Sequence[Any]]:
        try:
            for index in range(sheet.nrows):
                yield [value(cell) for cell in sheet.row(index)]
        finally:
            book.release_resources()

    return rows(), visible[0], visible


def read_upload(filename: str, content: bytes, sheet_name: Optional[str] = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    name = validate_filename(filename)
    if not content:
        raise AssistantError("The file is empty.")
    if len(content) > MAX_FILE_BYTES:
        raise AssistantError("Files can be at most 50 MB.")
    suffix = Path(name).suffix.lower()
    sheet, sheets = "", []
    if suffix == ".csv":
        frame = frame_from_rows(read_csv_rows(content))
    elif suffix == ".xlsx":
        check_xlsx_archive(content)
        try:
            rows, sheet, sheets = fast_xlsx_rows(content, sheet_name)
            frame = frame_from_rows(rows)
        except AssistantError:
            raise
        except Exception:
            LOGGER.info("Fast workbook reader failed; falling back to openpyxl", exc_info=True)
            rows, sheet, sheets = read_xlsx_rows(content, sheet_name)
            frame = frame_from_rows(rows)
    else:
        rows, sheet, sheets = read_xls_rows(content)
        frame = frame_from_rows(rows)
    if frame.empty:
        raise AssistantError("The file has a header row but no data rows.")
    return frame, {
        "filename": name, "suffix": suffix, "bytes": len(content), "sheet": sheet,
        "other_sheets": [item for item in sheets if item != sheet],
        "skipped_title_rows": int(frame.attrs.get("skipped_title_rows", 0)),
    }


# --------------------------------------------------------------------------- profiling

NUMBER_CLEAN = re.compile(r"[\s,$€£₹¥%]|^(?:USD|CAD|INR|EUR|GBP)\s*", re.IGNORECASE)
DATE_NAME = re.compile(r"(date|time|day|joined|hired|created|updated|period|dob|_at$|_on$)", re.IGNORECASE)
ID_NAME = re.compile(r"(^id$|_id$|^id_|\bid\b|code$|number$|_no$|zip|postal|phone|year$)", re.IGNORECASE)
RATING_NAME = re.compile(r"(rating|score|grade|satisfaction|rank|nps|stars?)", re.IGNORECASE)
AVERAGE_NAME = re.compile(r"(rating|score|grade|rate|ratio|pct|percent|percentage|age|margin|avg|average|mean|tenure|price)", re.IGNORECASE)
COST_NAME = re.compile(r"(salary|wage|pay|cost|expense|spend|debt|loss|overtime|absence|churn|attrition|defect)", re.IGNORECASE)
DIMENSION_PRIORITY = ("department|dept", "region|country|city", "category|segment", "product|item", "team|division", "channel|type|class", "status|stage")
POSITIVE_NAME = re.compile(r"(salary|wage|pay|income|revenue|sales|amount|price|cost|quantity|qty|units|budget|stock)", re.IGNORECASE)

DOMAINS: dict[str, dict[str, Any]] = {
    "hr": {"label": "HR / People", "keywords": ("employee", "emp", "salary", "department", "dept", "hire",
                                                 "join", "rating", "status", "manager", "gender", "attrition", "designation"),
           "event": "joiners"},
    "sales": {"label": "Sales", "keywords": ("sales", "revenue", "customer", "product", "region", "order",
                                             "quantity", "qty", "price", "discount", "profit", "channel"),
              "event": "orders"},
    "finance": {"label": "Finance", "keywords": ("amount", "account", "expense", "cost", "budget", "invoice",
                                                 "ledger", "debit", "credit", "balance", "payment"),
                "event": "transactions"},
    "inventory": {"label": "Inventory", "keywords": ("stock", "sku", "warehouse", "inventory", "reorder",
                                                     "supplier", "item", "units", "on_hand"),
                  "event": "items"},
    "projects": {"label": "Projects", "keywords": ("project", "task", "milestone", "due", "owner", "priority",
                                                   "progress", "phase", "deadline"),
                 "event": "projects"},
    "education": {"label": "Education", "keywords": ("student", "score", "grade", "class", "subject", "exam",
                                                     "marks", "attendance", "school", "course"),
                  "event": "records"},
    "healthcare": {"label": "Healthcare", "keywords": ("patient", "admit", "admission", "discharge", "diagnosis", "hospital",
                                                       "insurance", "claim", "attending", "clinic", "icd", "ward", "treatment", "bill"),
                   "event": "admissions"},
    "general": {"label": "General", "keywords": (), "event": "records"},
}


def squash(series: pd.Series) -> pd.Series:
    """Trim and collapse whitespace, computing each distinct value once."""
    text = series.astype(str)
    mapping = {}
    for value in text.unique():
        mapping[value] = value if value == value.strip() and "  " not in value and "\t" not in value \
            and "\n" not in value and "\r" not in value else re.sub(r"\s+", " ", value).strip()
    return text.map(mapping)


def parse_numbers(series: pd.Series) -> pd.Series:
    text = series.astype(str)
    unique = pd.Series(text.unique())
    parsed = _parse_numbers(unique)
    return pd.Series(text.map(dict(zip(unique, parsed))).values, index=series.index, dtype="float64")


CURRENCY_WORDS = re.compile(
    r"(?<![A-Za-z])(?:USD|CAD|AUD|INR|EUR|GBP|SGD|HKD|MYR|TRY|AED|CNY|JPY|CHF|RS|RM|TL|S\$|HK\$|SG\$|US\$|C\$|A\$)(?![A-Za-z])\.?"
    r"|[$€£₹¥₺%]", re.IGNORECASE)
PLAIN_NUMBER = re.compile(r"^[-+]?\d[\d.,]*$")


def decimal_text(digits: str) -> str:
    """Normalise US (1,234.56), Indian lakh (1,23,456) and European (1.234,56) separators to a plain decimal string."""
    if "," in digits and "." in digits:
        decimal = "," if digits.rfind(",") > digits.rfind(".") else "."
        return digits.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    if "," in digits:
        return digits.replace(",", "") if re.fullmatch(r"[-+]?\d{1,3}(,\d{2,3})+", digits) else digits.replace(",", ".")
    if re.fullmatch(r"[-+]?\d{1,3}(\.\d{3}){2,}", digits):
        return digits.replace(".", "")
    return digits


def parse_number_text(value: str) -> float:
    """One amount such as '$ 921.52', 'Rs. 1,23,456', '10.726,04 TL', '(500)' or '5,000/-'; NaN when it is not a number."""
    text = value.strip()
    if not text:
        return math.nan
    negative = bool(re.fullmatch(r"\(.*\)", text)) or text.startswith("-")
    text = re.sub(r"\s*/-?\s*$", "", text.strip("()"))
    text = re.sub(r"\s+", "", CURRENCY_WORDS.sub("", text)).lstrip("-")
    if not PLAIN_NUMBER.fullmatch(text):
        return math.nan
    try:
        number = float(decimal_text(text.strip(".,")))
    except ValueError:
        return math.nan
    return -number if negative else number


def _parse_numbers(series: pd.Series) -> pd.Series:
    return pd.Series([parse_number_text(value) for value in series.astype(str)], index=series.index, dtype="float64")


def parse_dates(series: pd.Series) -> pd.Series:
    text = series.astype(str).str.strip()
    unique = pd.Series(text.unique())
    parsed = _parse_dates(unique)
    return pd.Series(text.map(dict(zip(unique, parsed))).values, index=series.index, dtype="datetime64[ns]")


def _parse_dates(series: pd.Series) -> pd.Series:
    text = series.astype(str).str.strip()
    text = text.where(text != "")
    sample = text.dropna().head(2000)
    first_parts = sample.str.extract(r"^(\d{1,2})[/.-](\d{1,2})[/.-]\d{2,4}")
    dayfirst = bool(first_parts.notna().all(axis=1).any() and (pd.to_numeric(first_parts[0], errors="coerce") > 12).any())
    numeric = pd.to_numeric(text, errors="coerce")
    serial = numeric.between(20000, 60000) & ~text.str.contains(r"[-/.:]", na=False)
    result = pd.to_datetime(text.where(~serial), errors="coerce", format="mixed", dayfirst=dayfirst)
    if serial.any():
        result = result.where(~serial, pd.to_datetime(numeric.where(serial), unit="D", origin="1899-12-30", errors="coerce"))
    plausible = result.dt.year.between(1900, 2100)
    return result.where(plausible)


def column_profile(frame: pd.DataFrame) -> dict[str, dict[str, Any]]:
    profile: dict[str, dict[str, Any]] = {}
    for column in frame.columns:
        if column == FLAG_COLUMN:
            continue
        series = squash(frame[column])
        present = series[series != ""]
        count = len(present)
        info: dict[str, Any] = {"missing": int(len(series) - count), "unique": int(present.nunique())}
        if count == 0:
            info["type"] = "empty"
        else:
            if count > PROFILE_SAMPLE:
                present = present.sample(PROFILE_SAMPLE, random_state=0)
            numbers = parse_numbers(present)
            number_share = numbers.notna().mean()
            dates = parse_dates(present) if (DATE_NAME.search(column) or number_share < 0.8) else None
            date_share = dates.notna().mean() if dates is not None else 0.0
            if date_share >= 0.8 and (DATE_NAME.search(column) or number_share < 0.5):
                info["type"] = "date"
            elif number_share >= 0.8:
                info["type"] = "number"
            else:
                info["type"] = "text"
        info["private"] = private_column(column)
        info["id_like"] = bool(ID_NAME.search(column)) or (
            info["type"] in ("text", "number") and count > 20 and info["unique"] >= 0.95 * count and info["type"] != "number"
        )
        profile[column] = info
    return profile


def detect_domain(columns: Sequence[str]) -> tuple[str, list[str]]:
    lowered = [re.sub(r"[^a-z0-9]+", "_", column.lower()) for column in columns]
    best, best_hits = "general", []
    for key, spec in DOMAINS.items():
        hits = [column for column, low in zip(columns, lowered) if any(word in low for word in spec["keywords"])]
        if len(hits) > len(best_hits):
            best, best_hits = key, hits
    return (best, best_hits) if len(best_hits) >= 2 else ("general", best_hits)


def suggest_fields(frame: pd.DataFrame, profile: dict[str, dict[str, Any]]) -> dict[str, Any]:
    dates = [column for column, info in profile.items() if info["type"] == "date"]
    preferred = [column for column in dates if re.search(r"(join|hire|order|invoice|created|start|date)", column, re.I)]
    measures = [
        column for column, info in profile.items()
        if info["type"] == "number" and not info["id_like"] and not info["private"]
    ]
    measures.sort(key=lambda column: (0 if POSITIVE_NAME.search(column) else 1 if not AVERAGE_NAME.search(column) else 2))
    dimensions = [
        column for column, info in profile.items()
        if info["type"] == "text" and not info["private"] and not info["id_like"] and 2 <= info["unique"] <= 200
    ]
    dimensions.sort(key=lambda column: profile[column]["unique"])
    second = [column for column in measures if AVERAGE_NAME.search(column)]
    measure = measures[0] if measures else None
    return {
        "date_columns": dates, "measures": measures, "dimensions": dimensions,
        "date_column": (preferred or dates or [None])[0],
        "measure": measure,
        "dimension": next((column for pattern in DIMENSION_PRIORITY for column in dimensions
                           if re.search(pattern, column, re.I)), dimensions[0] if dimensions else None),
        "second_measure": next((column for column in second if column != measure), None),
    }


def aggregation_for(column: Optional[str]) -> str:
    return "mean" if column and AVERAGE_NAME.search(column) and not POSITIVE_NAME.search(column.replace("price", "")) else "sum"


def automation_review(fields: dict[str, Any], other_sheets: Sequence[str]) -> list[str]:
    reasons = []
    if not fields["measures"]:
        reasons.append("This file has no numeric measure to analyse. Upload a file with numeric data.")
    elif len(fields["measures"]) > 1:
        reasons.append("Choose the main numeric measure before Sage builds the analysis.")
    if len(fields["date_columns"]) > 1:
        reasons.append("Choose which date column should drive the comparisons.")
    if len(fields["dimensions"]) > 1:
        reasons.append("Choose how the results should be grouped.")
    if other_sheets:
        reasons.append("This workbook has other worksheets. Confirm the displayed worksheet, or upload the intended sheet separately.")
    return reasons


# --------------------------------------------------------------------------- quality checks

def normalize_label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def canonical_variants(series: pd.Series) -> dict[str, str]:
    counts = series[series != ""].value_counts()
    groups: dict[str, list[tuple[str, int]]] = {}
    for value, count in counts.items():
        key = normalize_label(str(value))
        if key:
            groups.setdefault(key, []).append((str(value), int(count)))
    mapping: dict[str, str] = {}
    for variants in groups.values():
        if len(variants) < 2:
            continue
        def score(item: tuple[str, int]) -> tuple[int, int, int]:
            text = item[0]
            casing = 2 if text[:1].isupper() and not text.isupper() else 1 if text.isupper() else 0
            return (casing, item[1], -len(text))
        canonical = max(variants, key=score)[0]
        for value, _ in variants:
            if value != canonical:
                mapping[value] = canonical
    return mapping


def valid_range(column: str, numbers: pd.Series) -> Optional[tuple[float, float]]:
    values = numbers.dropna()
    if len(values) < 5:
        return None
    if RATING_NAME.search(column):
        for low, high in ((1, 5), (0, 5), (1, 10), (0, 10), (0, 100)):
            if values.between(low, high).mean() >= 0.9:
                return float(low), float(high)
        return None
    if POSITIVE_NAME.search(column) and (values > 0).mean() >= 0.9:
        return 1e-9, math.inf
    if (values >= 0).mean() >= 0.97:
        return 0.0, math.inf
    return None


def similar_label_hints(series: pd.Series, limit: int = 3) -> list[str]:
    values = sorted({str(value) for value in series if str(value).strip()}, key=len)
    hints = []
    for index, short in enumerate(values):
        low = normalize_label(short)
        if not low or len(values) > 200:
            break
        for longer in values[index + 1:]:
            long_low = normalize_label(longer)
            if low != long_low and len(low) >= 1 and long_low.startswith(low) and len(low) < len(long_low):
                hints.append(f"{short}/{longer}")
                break
        if len(hints) >= limit:
            break
    return hints


def quality_issues(frame: pd.DataFrame, profile: dict[str, dict[str, Any]], date_column: Optional[str]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    squashed = {column: squash(frame[column]) for column in frame.columns}
    empty_rows = int(pd.concat([values == "" for values in squashed.values()], axis=1).all(axis=1).sum())
    if empty_rows:
        issues.append({"key": "empty_rows", "title": "Remove empty rows", "column": None, "count": empty_rows,
                       "examples": [], "change": f"{empty_rows:,} blank rows will be removed."})
    empty_columns = [column for column, info in profile.items() if info["type"] == "empty"]
    if empty_columns:
        issues.append({"key": "empty_columns", "title": "Remove empty columns", "column": None, "count": len(empty_columns),
                       "examples": [[column, "(removed)"] for column in empty_columns[:5]],
                       "change": "Columns with no values will be removed."})
    duplicates = int(frame.duplicated().sum())
    if duplicates:
        issues.append({"key": "duplicate_rows", "title": "Remove duplicate rows", "column": None, "count": duplicates,
                       "examples": [], "change": f"{duplicates:,} exact duplicate rows will be removed (first copy kept)."})

    for column, info in profile.items():
        series = frame[column].astype(str)
        tidy = squashed[column]
        keep = tidy != ""
        present, tidy = series[keep], tidy[keep]
        if info["type"] == "empty" or present.empty:
            continue
        spaced = present[present != tidy]
        if len(spaced):
            issues.append({"key": "whitespace", "title": "Trim extra spaces", "column": column, "count": int(len(spaced)),
                           "examples": [[repr(value), repr(re.sub(r"\s+", " ", value).strip())] for value in spaced.unique()[:3]],
                           "change": "Leading, trailing, and repeated spaces will be removed."})
        if info["type"] == "number":
            numbers = parse_numbers(present)
            plain = pd.to_numeric(tidy, errors="coerce")
            formatted = present[numbers.notna() & plain.isna()]
            bad = present[numbers.isna()]
            if len(formatted):
                issues.append({"key": "number_text", "title": "Convert formatted numbers", "column": column,
                               "count": int(len(formatted)),
                               "examples": [[value, cell_text(float(parse_numbers(pd.Series([value]))[0]))] for value in formatted.unique()[:3]],
                               "change": "Currency symbols, thousands separators, and % signs will be removed."})
            if len(bad):
                issues.append({"key": "number_invalid", "title": "Blank non-numeric values", "column": column,
                               "count": int(len(bad)), "examples": [[value, "(blank)"] for value in bad.unique()[:3]],
                               "change": "Text that is not a number will be cleared in this numeric column."})
            limits = valid_range(column, numbers)
            if limits:
                low, high = limits
                outside = present[(numbers < low) | (numbers > high)]
                if len(outside):
                    describe = f"outside {cell_text(low)}–{cell_text(high)}" if math.isfinite(high) else (
                        "zero or negative" if low > 0 else "negative")
                    issues.append({"key": "invalid_values", "title": "Flag invalid values", "column": column,
                                   "count": int(len(outside)),
                                   "examples": [[value, "flagged"] for value in outside.unique()[:4]],
                                   "change": f"Values {describe} will be flagged in '{FLAG_COLUMN}' and excluded from totals.",
                                   "range": [low, high if math.isfinite(high) else None]})
        elif info["type"] == "date":
            dates = parse_dates(present)
            iso = dates.dt.strftime("%Y-%m-%d")
            changed = present[(dates.notna()) & (iso != tidy)]
            bad = present[dates.isna()]
            if len(changed):
                issues.append({"key": "date_format", "title": "Standardise date format", "column": column,
                               "count": int(len(changed)),
                               "examples": [[value, iso[changed.index[i]]] for i, value in enumerate(changed.head(3))],
                               "change": "Dates will be written as YYYY-MM-DD."})
            if len(bad):
                issues.append({"key": "date_invalid", "title": "Blank unreadable dates", "column": column,
                               "count": int(len(bad)), "examples": [[value, "(blank)"] for value in bad.unique()[:3]],
                               "change": "Values that are not valid dates will be cleared."})
        elif info["type"] == "text" and not info["private"] and not info["id_like"] and info["unique"] <= 500:
            mapping = canonical_variants(tidy)
            if mapping:
                affected = int(tidy.isin(mapping.keys()).sum())
                issues.append({"key": "label_case", "title": "Merge label spellings", "column": column, "count": affected,
                               "examples": [[before, after] for before, after in list(mapping.items())[:4]],
                               "change": "Labels that differ only by case or punctuation will use the most common spelling."})
            hints = similar_label_hints(tidy)
            if hints:
                warnings.append({"key": "label_abbreviations", "column": column, "examples": hints,
                                 "text": f"'{column}' has labels that look like the same thing ({', '.join(hints)}). "
                                         "Use Clean with AI to merge abbreviations."})
        if ID_NAME.search(column) and not info["private"] or re.search(r"(^|_)(emp|employee|customer|order|student)?_?id$", column, re.I):
            duplicate_ids = int(present.duplicated().sum())
            if duplicate_ids and info["unique"] > 0.5 * len(present):
                warnings.append({"key": "duplicate_ids", "column": column, "count": duplicate_ids,
                                 "text": f"{duplicate_ids:,} repeated values in ID column '{column}'. Check whether records were duplicated."})
        if info["missing"] and info["missing"] >= 0.2 * len(frame):
            warnings.append({"key": "missing", "column": column, "count": info["missing"],
                             "text": f"'{column}' is empty in {info['missing']:,} rows ({info['missing'] / len(frame):.0%})."})
    if not date_column:
        warnings.append({"key": "no_date", "text": "No date column was found, so year-over-year comparisons are unavailable."})
    return {"issues": issues, "warnings": warnings}


# --------------------------------------------------------------------------- cleaning

def apply_cleaning(frame: pd.DataFrame, profile: dict[str, dict[str, Any]], issues: list[dict[str, Any]],
                   ai_mappings: Optional[dict[str, dict[str, str]]] = None,
                   date_column: Optional[str] = None) -> tuple[pd.DataFrame, dict[str, str], list[str]]:
    data = frame.copy()
    log: list[str] = []
    for column in data.columns:
        cleaned_text = squash(data[column])
        changed = int((data[column].fillna("").astype(str) != cleaned_text).sum())
        if changed:
            log.append(f"Trimmed or normalised whitespace in {changed:,} '{column}' values")
        data[column] = cleaned_text
    blank = (data == "").all(axis=1)
    if blank.any():
        data = data[~blank]
        log.append(f"Removed {int(blank.sum()):,} empty rows")
    empty = [column for column, info in profile.items() if info["type"] == "empty" and column in data.columns]
    if empty:
        data = data.drop(columns=empty)
        log.append(f"Removed {len(empty)} empty column(s)")
    before = len(data)
    data = data.drop_duplicates()
    if len(data) < before:
        log.append(f"Removed {before - len(data):,} duplicate rows")
    types: dict[str, str] = {}
    flags = pd.Series("", index=data.index)
    ranges = {issue["column"]: issue["range"] for issue in issues if issue["key"] == "invalid_values"}
    for column in list(data.columns):
        if column == FLAG_COLUMN:
            continue
        kind = profile.get(column, {}).get("type", "text")
        types[column] = kind
        if kind == "number":
            numbers = parse_numbers(data[column])
            if column in ranges:
                low, high = ranges[column]
                high = math.inf if high is None else high
                bad = (numbers < low) | (numbers > high)
                flags = flags.where(~bad, flags + (flags.ne("").map({True: "; ", False: ""})) + column + " invalid")
                if bad.any():
                    log.append(f"Flagged {int(bad.sum()):,} invalid '{column}' values (excluded from totals)")
            formatted = format_numbers(numbers)
            changed = int((data[column] != formatted).sum())
            if changed:
                log.append(f"Standardised or cleared {changed:,} '{column}' numeric values")
            data[column] = formatted
        elif kind == "date":
            dates = parse_dates(data[column])
            formatted = dates.dt.strftime("%Y-%m-%d").fillna("")
            changed = int((data[column] != formatted).sum())
            if changed:
                log.append(f"Standardised or cleared {changed:,} '{column}' dates")
            data[column] = formatted
        elif kind == "text" and not profile[column]["private"] and not profile[column]["id_like"]:
            mapping = canonical_variants(data[column])
            if ai_mappings and column in ai_mappings:
                mapping = {**mapping, **ai_mappings[column]}
                mapping = {key: mapping.get(value, value) for key, value in mapping.items()}
            if mapping:
                changed = int(data[column].isin(mapping.keys()).sum())
                data[column] = data[column].replace(mapping)
                if changed:
                    log.append(f"Standardised {changed:,} '{column}' labels")
    if flags.ne("").any() or FLAG_COLUMN in data.columns:
        existing = data[FLAG_COLUMN] if FLAG_COLUMN in data.columns else ""
        data[FLAG_COLUMN] = flags if isinstance(existing, str) else existing.where(flags == "", flags)
        types[FLAG_COLUMN] = "text"
    if date_column and date_column in data.columns and types.get(date_column) == "date":
        data, added = add_date_parts(data, date_column)
        for name in added:
            types[name] = "number" if name.startswith("Year(") else "text"
        log.append(f"Added {', '.join(added)} from '{date_column}'")
    return data.reset_index(drop=True), types, log


def format_numbers(numbers: pd.Series) -> pd.Series:
    result = pd.Series("", index=numbers.index, dtype=object)
    whole = numbers.notna() & (numbers % 1 == 0) & (numbers.abs() < 1e15)
    result[whole] = numbers[whole].astype("int64").astype(str)
    other = numbers.notna() & ~whole
    result[other] = numbers[other].map(repr)
    return result


def add_date_parts(data: pd.DataFrame, column: str) -> tuple[pd.DataFrame, list[str]]:
    dates = pd.to_datetime(data[column], errors="coerce", format="%Y-%m-%d")
    parts = {
        f"Year({column})": dates.dt.year.map(lambda value: "" if pd.isna(value) else str(int(value))),
        f"Semester({column})": dates.dt.month.map(lambda value: "" if pd.isna(value) else ("H1" if value <= 6 else "H2")),
        f"Quarter({column})": dates.dt.quarter.map(lambda value: "" if pd.isna(value) else f"Q{int(value)}"),
        f"Month({column})": dates.dt.month.map(lambda value: "" if pd.isna(value) else MONTHS[int(value) - 1]),
    }
    position = list(data.columns).index(column) + 1
    for offset, (name, values) in enumerate(parts.items()):
        if name in data.columns:
            data = data.drop(columns=[name])
        data.insert(position + offset, name, values)
    return data, list(parts)


def ai_label_mappings(frame: pd.DataFrame, profile: dict[str, dict[str, Any]], complete) -> dict[str, dict[str, str]]:
    """Ask Azure OpenAI to group label variants. Only distinct category labels are sent, never rows."""
    columns = {}
    for column, info in profile.items():
        if info["type"] != "text" or info["private"] or info["id_like"] or not 2 <= info["unique"] <= 60:
            continue
        values = squash(frame[column])
        counts = values[values != ""].value_counts().head(60)
        columns[column] = {protect_text(str(value)): int(count) for value, count in counts.items()}
        if len(columns) >= 10:
            break
    if not columns:
        return {}
    prompt = (
        "You standardise category labels in a business dataset. For each column, group labels that mean the same "
        "thing (case, spelling, abbreviations such as Fin=Finance, HR=Human Resources, Ops=Operations, "
        "Prob=Probation, A=Active, I=Inactive when the column context supports it). Choose the clearest full label, "
        "preferring an existing label. Only include labels that should change. Do not merge labels with different "
        "meanings. Reply with JSON only: {\"column name\": {\"old label\": \"new label\"}}.\n\n"
        + json.dumps(columns, ensure_ascii=False)
    )
    reply = complete(prompt)
    try:
        parsed = json.loads(reply)
    except (TypeError, ValueError) as error:
        raise AssistantError("The AI returned an unreadable answer. Try again or use rule-based cleaning.") from error
    result: dict[str, dict[str, str]] = {}
    if not isinstance(parsed, dict):
        return result
    for column, mapping in parsed.items():
        if column not in columns or not isinstance(mapping, dict):
            continue
        clean = {
            old: new.strip() for old, new in mapping.items()
            if isinstance(old, str) and isinstance(new, str) and old in columns[column]
            and new.strip() and len(new) <= 80 and old != new.strip() and "█" not in new
        }
        if clean:
            result[column] = clean
    return result


# --------------------------------------------------------------------------- story

def typed_frame(cleaned: pd.DataFrame, types: dict[str, str]) -> pd.DataFrame:
    data = cleaned.copy()
    for column, kind in types.items():
        if column not in data.columns:
            continue
        if kind == "number":
            data[column] = pd.to_numeric(data[column], errors="coerce")
        elif kind == "date":
            data[column] = pd.to_datetime(data[column], errors="coerce", format="%Y-%m-%d")
    if FLAG_COLUMN in data.columns:
        for column in types:
            if types[column] == "number":
                flagged = data[FLAG_COLUMN].astype(str).str.contains(
                    "(?:^|; )" + re.escape(column) + " invalid(?:;|$)", regex=True)
                data.loc[flagged, column] = math.nan
    return data


def compact(value: Optional[float]) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "–"
    magnitude = abs(value)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if magnitude >= limit:
            return f"{value / limit:.1f}{suffix}"
    return f"{value:.1f}" if magnitude < 100 and not float(value).is_integer() else f"{value:,.0f}"


def pct(ac: Optional[float], py: Optional[float]) -> Optional[float]:
    if ac is None or py is None or math.isnan(ac) or math.isnan(py) or py == 0:
        return None
    return (ac - py) / abs(py) * 100


def aggregate(series: pd.Series, how: str) -> Optional[float]:
    values = series.dropna()
    if values.empty:
        return None
    return float(values.mean() if how == "mean" else values.sum())


def window(data: pd.DataFrame, date_column: str, year: int, month: int, period: str) -> pd.Series:
    dates = data[date_column]
    if period == "MTD":
        return (dates.dt.year == year) & (dates.dt.month == month)
    return (dates.dt.year == year) & (dates.dt.month <= month)


def build_story(cleaned: pd.DataFrame, meta: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    types = meta["types"]
    settings = meta["settings"]
    date_column = settings.get("date_column")
    measure = options.get("measure") or settings.get("measure")
    dimension = options.get("dimension") or settings.get("dimension")
    second = options.get("second_measure", settings.get("second_measure")) or None
    period = "MTD" if options.get("period") == "MTD" else "YTD"
    for name, column, kind in (("measure", measure, "number"), ("second measure", second, "number"),
                               ("dimension", dimension, None), ("date", date_column, "date")):
        if column and (column not in types or (kind and types[column] != kind)):
            raise AssistantError(f"Choose a valid {name} column.")
    if not measure:
        raise AssistantError("This file has no numeric column to analyse.")
    data = typed_frame(cleaned, types)
    how = aggregation_for(measure)
    how2 = aggregation_for(second) if second else None
    domain = DOMAINS.get(settings.get("domain", "general"), DOMAINS["general"])
    agg_word = "average" if how == "mean" else "total"
    thought = [
        f"Read {meta['rows']:,} rows × {meta['columns']} columns from {meta['filename']}"
        + (f" (sheet '{meta['sheet']}')" if meta.get("sheet") else "") + ".",
        f"Treated the data as {domain['label']}.",
        f"Measured '{measure}' as the {agg_word}" + (f" and '{second}' as the {'average' if how2 == 'mean' else 'total'}" if second else "") + ".",
    ]
    flagged = int(data[FLAG_COLUMN].astype(str).ne("").sum()) if FLAG_COLUMN in data.columns else 0
    if flagged:
        thought.append(f"Excluded flagged invalid values in {flagged:,} rows from the calculations.")
    result: dict[str, Any] = {"positive_is_good": not COST_NAME.search(measure),
                              "measure": measure, "dimension": dimension, "second_measure": second,
                              "aggregation": how, "period": period, "charts": [], "thought_process": thought}

    if not date_column or data[date_column].notna().sum() == 0:
        total = aggregate(data[measure], how)
        result["title"] = f"{measure} {agg_word} is {compact(total)}"
        if dimension:
            result["charts"].append(dimension_chart(data, None, None, measure, how, dimension, second, how2, None))
        result.update(summary=[f"{measure} {agg_word}: {compact(total)} across {len(data):,} rows."],
                      recommendations=recommendations(meta, None, False), years=[], year=None, month=None)
        return result

    dates = data[date_column]
    years = sorted(int(year) for year in dates.dt.year.dropna().unique())
    year = int(options.get("year") or years[-1])
    if year not in years:
        raise AssistantError("Choose a year that exists in the data.")
    months_in_year = sorted(int(m) for m in dates[dates.dt.year == year].dt.month.dropna().unique())
    month = int(options.get("month") or (months_in_year[-1] if months_in_year else 12))
    if not 1 <= month <= 12:
        raise AssistantError("Choose a valid month.")
    partial = bool(months_in_year) and months_in_year[-1] < 12 and not options.get("month")
    window_text = MONTHS[month - 1] if period == "MTD" else ("Jan–" + MONTHS[month - 1][:3] if month < 12 else "full year")
    thought.append(
        f"Used '{date_column}' as the time axis and compared {period} {year} ({window_text}) "
        f"with the same months of {year - 1}."
    )
    if partial:
        thought.append(f"{year} only has data up to {MONTHS[months_in_year[-1] - 1]}, so earlier years are cut to the same months for a fair comparison.")

    trend = []
    for item in years:
        mask = window(data, date_column, item, month, period)
        prior = window(data, date_column, item - 1, month, period)
        ac = aggregate(data.loc[mask, measure], how)
        py = aggregate(data.loc[prior, measure], how) if item - 1 in years else None
        point = {"label": str(item), "ac": ac, "py": py,
                 "delta": None if ac is None or py is None else ac - py, "delta_pct": pct(ac, py)}
        if second:
            point["ac2"] = aggregate(data.loc[mask, second], how2)
            point["py2"] = aggregate(data.loc[prior, second], how2) if item - 1 in years else None
        trend.append(point)
    current = next(point for point in trend if point["label"] == str(year))
    event = domain["event"]
    change = current["delta_pct"]
    trend_title = (
        f"{year} {measure} {agg_word} {'falls' if (change or 0) < 0 else 'rises'} {abs(change):.1f}% to "
        f"{compact(current['ac'])} vs {compact(current['py'])} in {year - 1}"
        if change is not None else f"{year} {measure} {agg_word} is {compact(current['ac'])}"
    )
    with_delta = [point for point in trend if point["delta_pct"] is not None]
    swing = ""
    if len(with_delta) >= 2:
        worst = min(with_delta, key=lambda point: point["delta_pct"])
        best = max(with_delta, key=lambda point: point["delta_pct"])
        swing = f"; sharpest drop {worst['label']} ({worst['delta_pct']:+.1f}%), biggest rise {best['label']} ({best['delta_pct']:+.1f}%)"
    result["charts"].append({
        "type": "trend", "title": trend_title + swing,
        "subtitle": f"AC: {measure}, PY: PY({measure}) by Year({date_column})", "points": trend,
    })
    if second:
        peak = max((point for point in trend if point.get("ac2") is not None), key=lambda point: point["ac2"], default=None)
        result["charts"].append({
            "type": "line",
            "title": (f"Average {second} peaks at {compact(peak['ac2'])} for {peak['label']}, "
                      f"{compact(current.get('ac2'))} in {year}") if peak else f"{second} by year",
            "subtitle": f"AC: {second}, PY: PY({second}) by Year({date_column})",
            "points": [{"label": point["label"], "ac": point.get("ac2"), "py": point.get("py2")} for point in trend],
        })
    if dimension:
        mask = window(data, date_column, year, month, period)
        prior = window(data, date_column, year - 1, month, period)
        result["charts"].append(dimension_chart(data, mask, prior, measure, how, dimension, second, how2, f"{year} {event}"))
        thought.append(f"Grouped by '{dimension}', showing the top {TOP_GROUPS} and combining the rest into Others.")

    summary = [trend_title + "."]
    if swing:
        summary.append(f"Across years, {swing[2:]}.")
    if dimension and result["charts"][-1]["rows"]:
        rows = [row for row in result["charts"][-1]["rows"] if row["label"] != "Others"]
        if rows:
            summary.append(f"In {year}, {rows[0]['label']} leads {measure} at {compact(rows[0]['ac'])}.")
            movers = [row for row in rows if row["delta_pct"] is not None]
            if movers:
                mover = max(movers, key=lambda row: abs(row["delta_pct"]))
                summary.append(f"{mover['label']} moved most vs {year - 1} ({mover['delta_pct']:+.1f}%).")
    if second and current.get("ac2") is not None:
        summary.append(f"Average {second} in {year}: {compact(current['ac2'])}"
                       + (f" vs {compact(current['py2'])} in {year - 1}." if current.get("py2") is not None else "."))
    label_hint = next((warning for warning in meta.get("warnings", []) if warning["key"] == "label_abbreviations"), None)
    title = trend_title
    if label_hint and not meta.get("ai_cleaned"):
        title += f" as inconsistent {label_hint['column']} labels blur the picture"
        summary.append(f"'{label_hint['column']}' labels are inconsistent ({', '.join(label_hint['examples'])}), so totals are split across spellings.")
    result.update(title=title, summary=summary, recommendations=recommendations(meta, year if partial else None, True),
                  years=years, year=year, month=month, months_in_year=months_in_year)
    return result


def dimension_chart(data, mask, prior, measure, how, dimension, second, how2, scope) -> dict[str, Any]:
    current = data if mask is None else data[mask]
    previous = None if prior is None else data[prior]
    ac = current.groupby(dimension, dropna=False)[measure].agg(how if how == "mean" else "sum")
    if how == "sum":
        ac = ac.where(current.groupby(dimension)[measure].count() > 0)
    py = previous.groupby(dimension)[measure].agg(how) if previous is not None else pd.Series(dtype=float)
    second_values = current.groupby(dimension)[second].agg(how2) if second else pd.Series(dtype=float)
    order = ac.sort_values(ascending=False, na_position="last").index.tolist()
    shown, rest = order[:TOP_GROUPS], order[TOP_GROUPS:]
    rows = []
    for label in shown:
        value, prior_value = ac.get(label), py.get(label) if not py.empty else None
        value = None if value is None or pd.isna(value) else float(value)
        prior_value = None if prior_value is None or pd.isna(prior_value) else float(prior_value)
        rows.append({"label": str(label) or "(blank)", "ac": value, "py": prior_value,
                     "delta": None if value is None or prior_value is None else value - prior_value,
                     "delta_pct": pct(value, prior_value),
                     "second": None if not second or pd.isna(second_values.get(label, math.nan)) else float(second_values[label])})
    if rest:
        rest_current = current[current[dimension].isin(rest)]
        rest_previous = previous[previous[dimension].isin(rest)] if previous is not None else None
        value = aggregate(rest_current[measure], how)
        prior_value = aggregate(rest_previous[measure], how) if rest_previous is not None else None
        rows.append({"label": "Others", "ac": value, "py": prior_value,
                     "delta": None if value is None or prior_value is None else value - prior_value,
                     "delta_pct": pct(value, prior_value),
                     "second": aggregate(rest_current[second], how2) if second else None})
    lead = next((row for row in rows if row["label"] != "Others" and row["ac"] is not None), None)
    if lead:
        title = f"{'Among ' + scope + ', ' if scope else ''}{lead['label']} leads {measure} at {compact(lead['ac'])}"
        if lead["delta_pct"] is not None:
            title += f", {'up' if lead['delta_pct'] >= 0 else 'down'} {abs(lead['delta_pct']):.1f}%"
    else:
        title = f"{measure} by {dimension}"
    return {"type": "bars", "title": title, "rows": rows, "second_label": second,
            "subtitle": f"AC: {measure}" + (f", PY: PY({measure})" if previous is not None else "")
                        + (f" + combo: {second}" if second else "") + f" by {dimension}"}


def recommendations(meta: dict[str, Any], partial_year: Optional[int], has_dates: bool) -> list[str]:
    tips = []
    warnings = meta.get("warnings", [])
    labels = [warning for warning in warnings if warning["key"] == "label_abbreviations"]
    if labels and not meta.get("ai_cleaned"):
        examples = "; ".join(f"{warning['column']}: {', '.join(warning['examples'][:2])}" for warning in labels[:2])
        tips.append(f"Standardise category labels ({examples}) with Clean with AI before reporting.")
    invalid = [issue for issue in meta.get("issues", []) if issue["key"] == "invalid_values"]
    if invalid:
        tips.append("Review flagged invalid values (" + ", ".join(
            f"{issue['column']}: {issue['count']:,}" for issue in invalid) + f") in the '{FLAG_COLUMN}' column.")
    for warning in warnings:
        if warning["key"] == "duplicate_ids":
            tips.append(warning["text"])
    if partial_year:
        tips.append(f"Treat {partial_year} with caution until the full year is loaded.")
    if not has_dates:
        tips.append("Add a date column to unlock year-over-year (ΔPY) comparisons.")
    if labels and not meta.get("ai_cleaned"):
        tips.append("Re-run the comparisons after cleaning to get one total per category.")
    return tips or ["No data-quality concerns remain. The story is ready to share."]


def volume_check(frame: pd.DataFrame, meta: dict[str, Any]) -> dict[str, Any]:
    date_column = meta["settings"].get("date_column")
    checks = [{"ok": len(frame) >= 20, "text": f"{len(frame):,} rows"
               + ("" if len(frame) >= 20 else ". At least 20 rows are recommended for a reliable story.")}]
    years: list[int] = []
    if date_column and date_column in frame.columns:
        dates = pd.to_datetime(frame[date_column], errors="coerce", format="%Y-%m-%d")
        years = sorted(int(year) for year in dates.dt.year.dropna().unique())
        checks.append({"ok": len(years) >= 2, "text": (
            f"{len(years)} years of data ({years[0]}–{years[-1]})" if years else "No readable dates")
            + ("" if len(years) >= 2 else ". Previous-year comparisons need at least two years.")})
        if years:
            months = sorted(dates[dates.dt.year == years[-1]].dt.month.dropna().unique())
            if months and months[-1] < 12:
                checks.append({"ok": True, "warn": True,
                               "text": f"{years[-1]} runs only to {MONTHS[int(months[-1]) - 1]}. YTD comparisons will use the same months."})
    return {"rows": len(frame), "columns": len(frame.columns), "years": years, "checks": checks}


# --------------------------------------------------------------------------- exports

def safe_text(value: str) -> str:
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def export_csv(cleaned: pd.DataFrame, types: dict[str, str]) -> bytes:
    data = cleaned.copy()
    for column in data.columns:
        if types.get(column) != "number":
            data[column] = data[column].astype(str).map(safe_text)
    return data.to_csv(index=False).encode("utf-8-sig")


XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
XLSX_PARTS = {
    "[Content_Types].xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    ),
    "_rels/.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    ),
    "xl/workbook.xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Cleaned data" sheetId="1" r:id="rId1"/></sheets></workbook>'
    ),
    "xl/_rels/workbook.xml.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    ),
}


def export_xlsx(cleaned: pd.DataFrame, types: dict[str, str], sheet_name: str = "Cleaned data") -> bytes:
    """Stream a minimal .xlsx. Text is always written as an inline string, so it can never become a formula."""
    from xml.sax.saxutils import escape

    def text_cell(value: str) -> str:
        if not value:
            return "<c/>"
        value = XML_INVALID.sub("", value)
        space = ' xml:space="preserve"' if value != value.strip() else ""
        return f'<c t="inlineStr"><is><t{space}>{escape(value)}</t></is></c>'

    columns = []
    for column in cleaned.columns:
        values = cleaned[column]
        if types.get(column) == "number":
            numbers = pd.to_numeric(values, errors="coerce")
            text = format_numbers(numbers)
            columns.append([f"<c><v>{value}</v></c>" if value else "<c/>" for value in text.tolist()])
        else:
            unique = {value: text_cell(value) for value in values.unique()}
            columns.append(values.map(unique).tolist())
    output = io.BytesIO()
    with ZipFile(output, "w", compression=8) as archive:
        for name, content in XLSX_PARTS.items():
            if name == "xl/workbook.xml":
                content = content.replace('name="Cleaned data"', f'name="{escape(sheet_name)}"')
            archive.writestr(name, content)
        with archive.open("xl/worksheets/sheet1.xml", "w") as sheet:
            sheet.write(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')
            sheet.write(("<row>" + "".join(text_cell(str(column)) for column in cleaned.columns) + "</row>").encode())
            batch = []
            for row in zip(*columns):
                batch.append("<row>" + "".join(row) + "</row>")
                if len(batch) >= 2000:
                    sheet.write("".join(batch).encode("utf-8"))
                    batch = []
            sheet.write("".join(batch).encode("utf-8"))
            sheet.write(b"</sheetData></worksheet>")
    return output.getvalue()
