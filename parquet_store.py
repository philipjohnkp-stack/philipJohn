"""Parquet storage for datasets: chunked conversion of large files and fast reloads."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as pads
import pyarrow.parquet as pq

from sql_assistant import AssistantError

CHUNK_ROWS = 100_000
COMPRESSION = "zstd"
MAGIC = b"PAR1"
CONVERTIBLE = {".csv", ".tsv", ".txt", ".json", ".jsonl", ".xlsx", ".parquet"}


def threshold_bytes(config: dict[str, str] | None = None) -> int:
    """Files above this size are converted to Parquet (PARQUET_THRESHOLD_MB, default 50)."""
    value = (config or os.environ).get("PARQUET_THRESHOLD_MB", "50")
    try:
        return max(1, int(float(value) * 1024 * 1024))
    except ValueError:
        return 50 * 1024 * 1024


def frame_bytes(frame: pd.DataFrame) -> bytes:
    """A whole frame as compressed Parquet bytes (used for Data Story copies)."""
    output = io.BytesIO()
    table = pa.Table.from_pandas(frame.astype(str), preserve_index=False)
    pq.write_table(table, output, compression=COMPRESSION)
    return output.getvalue()


def frame_from_bytes(data: bytes) -> pd.DataFrame:
    frame = pq.read_table(io.BytesIO(data)).to_pandas()
    return frame.astype(str) if len(frame.columns) else frame


def is_parquet(data: bytes) -> bool:
    return data[:4] == MAGIC and data[-4:] == MAGIC


def _clean_name(value: Any, index: int, used: set[str]) -> str:
    name = re.sub(r"\s+", " ", str(value if value is not None else "").strip())[:80] or f"Column {index + 1}"
    candidate, suffix = name, 2
    while candidate.lower() in used:
        candidate = f"{name}_{suffix}"
        suffix += 1
    used.add(candidate.lower())
    return candidate


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


class _Writer:
    """Writes chunks of rows as partitioned Parquet with a numeric/text schema fixed by the first chunk."""

    def __init__(self, folder: Path, columns: list[str]):
        self.folder, self.columns, self.part, self.rows = folder, columns, 0, 0
        self.numeric: set[str] | None = None
        self.coerced = 0
        folder.mkdir(parents=True, exist_ok=True)

    def write(self, rows: Sequence[Sequence[Any]]) -> None:
        if not rows:
            return
        width = len(self.columns)
        frame = pd.DataFrame([[_cell(value) for value in list(row)[:width]] + [""] * (width - len(row)) for row in rows],
                             columns=self.columns, dtype=str)
        if self.numeric is None:
            self.numeric = set()
            for column in self.columns:
                present = frame[column][frame[column].str.strip() != ""]
                if len(present) and pd.to_numeric(present, errors="coerce").notna().all():
                    self.numeric.add(column)
        arrays = []
        for column in self.columns:
            if column in self.numeric:
                text = frame[column].str.strip()
                numbers = pd.to_numeric(text.where(text != ""), errors="coerce")
                self.coerced += int((numbers.isna() & (text != "")).sum())
                arrays.append(pa.array(numbers, type=pa.float64()))
            else:
                arrays.append(pa.array(frame[column], type=pa.string()))
        table = pa.Table.from_arrays(arrays, names=self.columns)
        pq.write_table(table, self.folder / f"part-{self.part:05d}.parquet", compression=COMPRESSION)
        self.part += 1
        self.rows += len(frame)


def _batched(rows: Iterator[Sequence[Any]], size: int) -> Iterator[list[Sequence[Any]]]:
    batch: list[Sequence[Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _write_table(rows: Iterator[Sequence[Any]], folder: Path) -> _Writer | None:
    header = None
    for row in rows:
        if any(_cell(value).strip() for value in row):
            header = list(row)
            break
    if header is None:
        return None
    while header and not _cell(header[-1]).strip():
        header.pop()
    used: set[str] = set()
    writer = _Writer(folder, [_clean_name(value, index, used) for index, value in enumerate(header)])
    for batch in _batched((row for row in rows if any(_cell(value).strip() for value in row)), CHUNK_ROWS):
        writer.write(batch)
    if writer.rows == 0:
        shutil.rmtree(folder, ignore_errors=True)
        return None
    return writer


def _text_rows(path: Path, delimiter: str) -> Iterator[list[str]]:
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as handle:
        yield from csv.reader(handle, delimiter=delimiter)


def _json_records(path: Path) -> Iterator[Any]:
    if path.suffix.lower() != ".jsonl":
        try:
            with open(path, encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except json.JSONDecodeError:
            data = None  # Fall back to JSON lines below.
        if data is not None:
            if isinstance(data, dict):
                lists = [value for value in data.values() if isinstance(value, list)]
                data = lists[0] if len(lists) == 1 else [data]
            yield from (data if isinstance(data, list) else [])
            return
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def _json_rows(path: Path) -> Iterator[list[Any]]:
    records = _json_records(path)
    columns: list[str] = []
    buffered = []
    for record in records:
        if not isinstance(record, dict):
            raise AssistantError("Only JSON records (objects) can be converted to a table.")
        for key in record:
            if key not in columns:
                columns.append(str(key))
        buffered.append(record)
        if len(buffered) >= 1000:
            break
    yield columns
    for record in buffered:
        yield [record.get(column) for column in columns]
    for record in records:
        if isinstance(record, dict):
            yield [record.get(column) for column in columns]


def convert(path: Path, out_dir: Path, on_stage: Callable[[str], None] = lambda stage: None) -> dict[str, Any]:
    """Convert a CSV/TSV/TXT/JSON/XLSX/Parquet file to a partitioned Parquet dataset (one folder per sheet)."""
    suffix = path.suffix.lower()
    if suffix not in CONVERTIBLE:
        raise AssistantError(f"{suffix or 'This'} files cannot be converted to Parquet.")
    on_stage("Scanning file")
    out_dir.mkdir(parents=True, exist_ok=True)
    tables: dict[str, _Writer] = {}
    on_stage("Converting to Parquet")
    if suffix == ".parquet":
        target = out_dir / "data"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target / "part-00000.parquet")
        meta = pq.ParquetFile(target / "part-00000.parquet").metadata
        writer = _Writer.__new__(_Writer)
        writer.rows, writer.columns, writer.coerced = meta.num_rows, pq.read_schema(target / "part-00000.parquet").names, 0
        tables["data"] = writer
    elif suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for index, sheet in enumerate(book.worksheets):
                if sheet.sheet_state != "visible":
                    continue
                written = _write_table(sheet.iter_rows(values_only=True), out_dir / f"sheet-{index:02d}")
                if written:
                    written.sheet = sheet.title
                    tables[sheet.title] = written
        finally:
            book.close()
    else:
        rows = _json_rows(path) if suffix in {".json", ".jsonl"} else _text_rows(path, "\t" if suffix == ".tsv" else ",")
        written = _write_table(iter(rows), out_dir / "data")
        if written:
            tables["data"] = written
    if not tables:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise AssistantError("The file has no readable table with a header row and data.")
    on_stage("Optimizing storage")
    size_out = sum(part.stat().st_size for part in out_dir.rglob("*.parquet"))
    sheets = [{
        "name": name, "folder": str(next(iter(writer.folder.parts[-1:]))) if hasattr(writer, "folder") else "data",
        "rows": writer.rows, "columns": len(writer.columns), "coerced": writer.coerced,
    } for name, writer in tables.items()]
    info = {"source_bytes": path.stat().st_size, "parquet_bytes": size_out, "sheets": sheets}
    (out_dir / "dataset.json").write_text(json.dumps(info))
    on_stage("Analysis ready")
    return info


def dataset(folder: Path) -> pads.Dataset:
    """Lazily scanned (chunked) view of a partitioned Parquet folder."""
    return pads.dataset(str(folder), format="parquet")


SOURCE = re.compile(r"parquet:([0-9a-f]{32}):(\d{1,2})\Z")


class ParquetDatasets:
    """Registered Parquet datasets in <store>/parquet/datasets/<id>, usable as chat sources parquet:<id>:<sheet>."""

    def __init__(self, store: Any, retention_days: float = 7):
        self.store = store
        self.folder = Path(store.path).parent / "parquet" / "datasets"
        self.lifetime = retention_days * 86400
        with store.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS parquet_datasets ("
                "id TEXT PRIMARY KEY, label TEXT NOT NULL, info TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL)"
            )
        self.cleanup()

    def cleanup(self) -> None:
        import time
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            expired = [row["id"] for row in db.execute("SELECT id FROM parquet_datasets WHERE expires<=?", (time.time(),))]
            for identity in expired:
                pattern = f"parquet:{identity}:%"
                db.execute("DELETE FROM reports WHERE chat_id IN (SELECT id FROM chats WHERE source LIKE ?)", (pattern,))
                db.execute("DELETE FROM chats WHERE source LIKE ?", (pattern,))
                db.execute("DELETE FROM parquet_datasets WHERE id=?", (identity,))
        for identity in expired:
            shutil.rmtree(self.folder / identity, ignore_errors=True)

    def new_folder(self) -> tuple[str, Path]:
        from uuid import uuid4
        identity = uuid4().hex
        return identity, self.folder / identity

    def register(self, identity: str, label: str, info: dict[str, Any]) -> list[dict[str, str]]:
        import time
        now = time.time()
        with self.store.connect() as db:
            db.execute("INSERT INTO parquet_datasets VALUES (?, ?, ?, ?, ?)",
                       (identity, label, json.dumps({**info, "uploaded": now}), now, now + self.lifetime))
        return self.sources(identity)

    def sources(self, identity: str | None = None) -> list[dict[str, str]]:
        import time
        with self.store.connect() as db:
            rows = db.execute("SELECT id, label, info FROM parquet_datasets WHERE expires>? ORDER BY created",
                              (time.time(),)).fetchall()
        return [
            {"id": f"parquet:{row['id']}:{index}",
             "label": f"{row['label']} / {sheet['name'] if sheet['name'] != 'data' else 'data'} (Parquet)"}
            for row in rows if identity is None or row["id"] == identity
            for index, sheet in enumerate(json.loads(row["info"])["sheets"])
        ]

    def resolve(self, source: str) -> tuple[Path, str, dict[str, Any]]:
        import time
        match = SOURCE.fullmatch(source)
        if match is None:
            raise AssistantError("Select an available dataset.")
        with self.store.connect() as db:
            row = db.execute("SELECT label, info FROM parquet_datasets WHERE id=? AND expires>?",
                             (match[1], time.time())).fetchone()
        if row is None:
            raise AssistantError("This dataset expired or was deleted. Load the file again to continue.")
        info = json.loads(row["info"])
        if int(match[2]) >= len(info["sheets"]):
            raise AssistantError("Select an available sheet.")
        sheet = info["sheets"][int(match[2])]
        folder = self.folder / match[1] / sheet["folder"]
        if not folder.is_dir():
            raise AssistantError("This dataset's Parquet files are missing. Load the file again to continue.")
        return folder, f"{row['label']} · {sheet['name']}", {**sheet, "sheets": len(info["sheets"]), "uploaded": info["uploaded"],
                                                            "filename": row["label"], "source_bytes": info["source_bytes"],
                                                            "parquet_bytes": info["parquet_bytes"]}

    def delete(self, source: str) -> None:
        match = SOURCE.fullmatch(source)
        if match is None:
            raise AssistantError("Select an available dataset.")
        with self.store.connect() as db:
            db.execute("UPDATE parquet_datasets SET expires=0 WHERE id=?", (match[1],))
        self.cleanup()
