from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time as datetime_time
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Iterator, Mapping, Sequence
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

import pandas as pd
import pymysql
import sqlglot
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.workbook.workbook import Workbook as WorkbookType
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openai.types.chat import ChatCompletionMessageParam

from data_story import REL_NS, STRICT_REL_NS, _column_index, _local, _part, fromstring as safe_fromstring, iterparse as safe_iterparse
from privacy import protect_text, redact_rows
from sql_assistant import (
    AssistantError, MAX_ROWS, QUERY_TIMEOUT_MS, QueryRejected, QueryResult,
    Schema, Settings, SQLAssistant, database_error, read_config, validate_query,
)

LOGGER = logging.getLogger(__name__)
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_CELLS = 1_000_000


ROW_TAG = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?row[\s/>]")
CELL_TAG = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?c[\s/>]")
ROW_REFERENCE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?row\s[^>]*?(?<![\w:.-])r=[\"'](\d{1,7})[\"']")
CELL_REFERENCE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?c\s[^>]*?(?<![\w:.-])r=[\"']([A-Z]{1,3})\d{1,7}[\"']")


def _reference_dimensions(source: Any) -> tuple[int, int] | None:
    """Fast byte scan of explicit row/cell references; None when any reference is implicit."""
    rows = columns = 0
    tail = b""
    while True:
        chunk = source.read(1 << 20)
        buffer = tail + chunk
        cut = len(buffer) if not chunk else buffer.rfind(b">") + 1
        part, tail = buffer[:cut], buffer[cut:]
        row_numbers = ROW_REFERENCE.findall(part)
        cell_columns = CELL_REFERENCE.findall(part)
        if len(row_numbers) != len(ROW_TAG.findall(part)) or len(cell_columns) != len(CELL_TAG.findall(part)):
            return None
        if row_numbers:
            rows = max(rows, max(map(int, row_numbers)))
        for letters in set(cell_columns):
            columns = max(columns, _column_index(letters.decode()) + 1)
        if columns > 128 or rows * max(columns, 1) > MAX_CELLS:
            raise AssistantError("This worksheet exceeds the supported limit of 128 columns or one million cells.")
        if not chunk:
            return rows, columns


DIMENSION = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?dimension\s+ref=[\"']([A-Z]{1,3})?\d*:?([A-Z]{1,3})(\d{1,7})[\"']")


class _Prefixed:
    """A stream that first replays bytes already read from it."""

    def __init__(self, head: bytes, rest: Any):
        self.head, self.rest = head, rest

    def read(self, size: int) -> bytes:
        if self.head:
            chunk, self.head = self.head, b""
            return chunk
        return self.rest.read(size)


def quick_sheet_sizes(path: Path) -> list[tuple[str, str, tuple[int, int] | None]]:
    """(name, state, (rows, columns)) per sheet from the raw XML, without loading the workbook.

    Sizes come from the stored dimension tag or a byte scan of cell references; None means the
    size could not be determined this way. A sheet past the cell limit reports (limit+1, columns).
    """
    sheets = []
    with ZipFile(path) as archive:
        book = safe_fromstring(_part(archive, "xl/workbook.xml") or b"<workbook/>")
        relations = {}
        rels = _part(archive, "xl/_rels/workbook.xml.rels")
        for node in safe_fromstring(rels).iter() if rels else []:
            if _local(node.tag) == "Relationship":
                target = node.get("Target", "")
                relations[node.get("Id")] = target.lstrip("/") if target.startswith("/") else "xl/" + target
        for node in book.iter():
            if _local(node.tag) != "sheet":
                continue
            part = relations.get(node.get(REL_NS) or node.get(STRICT_REL_NS))
            size = None
            if part and part in archive.namelist():
                with archive.open(part) as stream:
                    head = stream.read(65536)
                    match = DIMENSION.search(head)
                    if match and match[2]:
                        size = (int(match[3]), _column_index(match[2].decode()) + 1)
                    else:
                        try:
                            size = _reference_dimensions(_Prefixed(head, stream))
                        except AssistantError:
                            size = (MAX_CELLS + 1, 1)
            sheets.append((node.get("name", ""), node.get("state", "visible"), size))
    return sheets


def worksheet_dimensions(sheet: ReadOnlyWorksheet) -> tuple[int, int]:
    too_large = "This worksheet exceeds the supported limit of 128 columns or one million cells."
    rows, columns = sheet.max_row, sheet.max_column
    if rows is None or columns is None:
        # Streaming writers can omit dimensions; openpyxl's cell parser is far too slow to count them.
        with sheet._get_source() as source:
            counted = _reference_dimensions(source)
        if counted is not None:
            rows, columns = counted
        else:
            rows, columns = _parsed_dimensions(sheet)
    if columns > 128 or rows * columns > MAX_CELLS:
        raise AssistantError(too_large)
    return rows, columns


def _parsed_dimensions(sheet: ReadOnlyWorksheet) -> tuple[int, int]:
    too_large = "This worksheet exceeds the supported limit of 128 columns or one million cells."
    rows = columns = position = 0
    sheet_data = None
    with sheet._get_source() as source:
        for event, node in safe_iterparse(source, ("start", "end")):
            tag = _local(node.tag)
            if event == "start":
                if tag == "sheetData" and sheet_data is None:
                    sheet_data = node
                continue
            if tag == "c":
                reference = node.get("r")
                position = _column_index(reference) + 1 if reference else position + 1
                columns = max(columns, position)
            elif tag == "row":
                number = node.get("r")
                rows = int(number) if number and number.isdigit() else rows + 1
                position = 0
                if sheet_data is not None:
                    sheet_data.clear()
            if columns > 128 or rows * max(columns, 1) > MAX_CELLS:
                raise AssistantError(too_large)
    return rows, columns


def excel_folder() -> Path | None:
    value = read_config().get("EXCEL_DATA_DIR", "")
    return Path(value).expanduser().resolve() if value else None


@contextmanager
def workbook(path: Path, *, data_only: bool) -> Iterator[WorkbookType]:
    book = None
    try:
        if path.is_symlink() or path.suffix.lower() != ".xlsx":
            raise AssistantError("Only approved .xlsx workbooks can be read.")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise AssistantError("This Excel workbook exceeds the 20 MB size limit.")
        with ZipFile(path) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise AssistantError("This Excel workbook is too large when expanded.")
        book = load_workbook(path, read_only=True, data_only=data_only, keep_links=False)
        yield book
    except FileNotFoundError as error:
        LOGGER.error("Excel workbook is missing")
        raise AssistantError(
            "The Excel workbook was not found. Ask the owner to check the configured folder, "
            "then refresh the source list and select the worksheet again."
        ) from error
    except PermissionError as error:
        LOGGER.error("Excel workbook access was denied")
        raise AssistantError(
            "The Excel workbook cannot be accessed. It may be locked or access may be denied. "
            "Close it in Excel if necessary, then ask the owner to check read access and retry."
        ) from error
    except (OSError, BadZipFile, InvalidFileException, ParseError, ValueError, KeyError) as error:
        LOGGER.error("Excel workbook could not be read (%s)", type(error).__name__)
        raise AssistantError(
            "The Excel workbook could not be read. Check the configured folder, file permissions, "
            "and that the file is a valid, unencrypted .xlsx workbook."
        ) from error
    finally:
        if book is not None:
            book.close()


def excel_sources() -> list[dict[str, str]]:
    folder = excel_folder()
    if folder is None:
        return []
    if not folder.is_dir():
        LOGGER.error("Configured Excel folder is unavailable")
        raise AssistantError("The Excel folder is unavailable. Ask the owner to check its location and permissions.")
    sources = []
    try:
        paths = sorted(folder.iterdir())
    except OSError as error:
        LOGGER.error("Excel folder could not be listed (%s)", type(error).__name__)
        raise AssistantError("The Excel folder cannot be accessed. Check its permissions.") from error
    paths = [path for path in paths if path.suffix.lower() == ".xlsx" and not path.name.startswith(("~$", "."))]
    if len(paths) > 30:
        raise AssistantError("The Excel folder exceeds the limit of 30 workbooks.")
    for path in paths:
        with workbook(path, data_only=True) as book:
            for sheet in book:
                if sheet.sheet_state != "visible":
                    continue
                key = hashlib.sha256(f"{path.name}\0{sheet.title}".encode()).hexdigest()
                sources.append({
                    "id": "excel:" + key,
                    "label": protect_text(f"{path.stem.strip()} / {sheet.title}"),
                    "filename": path.name, "sheet": sheet.title,
                })
    if not sources:
        raise AssistantError("No visible worksheets were found in the configured Excel folder.")
    return sources


def selected_source(identity: str) -> dict[str, str]:
    for source in excel_sources():
        if source["id"] == identity:
            return source
    raise AssistantError("This Excel worksheet is no longer available. Select an available worksheet.")


class ExcelAssistant(SQLAssistant):
    def __init__(self, settings: Settings, source: dict[str, str], *, folder: Path | None = None):
        super().__init__(settings)
        self.source = source
        self.folder = folder.resolve() if folder is not None else None
        self.database: sqlite3.Connection | None = None
        self.schema: Schema = {}
        self.warnings: list[str] = []
        self.allow_external_ai = False

    def close(self) -> None:
        if self.database is not None:
            self.database.close()
        super().close()

    def general_answer(self, question: str, history: Sequence[Mapping[str, str]]) -> str | dict[str, Any] | None:
        from workbook_builder import generate_workbook_report, is_vba_workbook_request
        if is_vba_workbook_request(question):
            if not self.allow_external_ai:
                self.complete([])
            schema = self.schema or self.discover_schema()
            sampled = self.execute("SELECT * FROM excel.records LIMIT 200", schema)
            seed = {
                "name": self.source.get("sheet") or "Data",
                "columns": sampled.columns,
                "rows": sampled.rows,
            }
            return generate_workbook_report(self, question, history, seed_sheet=seed)
        return None

    def complete(self, messages: list[ChatCompletionMessageParam]) -> dict[str, Any]:
        if not self.allow_external_ai:
            LOGGER.warning("Excel request requires external AI consent")
            raise AssistantError(
                "This question is outside the supported local Excel calculations. "
                "For a local answer, try 'Calculate total sales by region' or 'How many records?'. "
                "For more complex analysis, review the data-sharing notice and enable "
                "'Allow external AI for this question' before submitting again."
            )
        return super().complete(messages)

    def query(
        self, question: str, history: Sequence[Mapping[str, str]], schema: Schema,
    ) -> QueryResult | str:
        local = self.local_query(question, history, schema)
        if local is not None:
            return local
        return super().query(question, history, schema)

    def local_query(
        self, question: str, history: Sequence[Mapping[str, str]], schema: Schema,
    ) -> QueryResult | None:
        # Full matches keep filters, comparisons, and contextual follow-ups out of this fast path.
        if history:
            return None
        text = question.strip().rstrip(".?!").strip()
        text = re.sub(
            r"\s+and\s+(?:save|export|download)(?:\s+the)?(?:\s+results?)?\s+(?:to|as)\s+excel$",
            "", text, flags=re.I,
        )
        if re.fullmatch(r"(?:how many (?:records|rows)|count(?: all)? (?:records|rows))", text, re.I):
            result = self.timed_execute("SELECT COUNT(*) AS record_count FROM excel.records", schema)
            return replace(result, local_summary=f"Count: {result.rows[0][0]:,}.")
        match = re.fullmatch(
            r"(?:(?:calculate|show|what is|what are)\s+)?(?:the\s+)?"
            r"(?P<operation>total|sum|average|minimum|maximum)(?:\s+of)?\s+"
            r"(?P<metric>[a-z][a-z0-9_ ]*?)(?:\s+by\s+(?P<group>[a-z][a-z0-9_ ]*))?",
            text, re.I,
        )
        if match is None:
            return None
        columns = schema["excel"]["records"]

        def resolve(label: str) -> dict[str, str] | None:
            normalized = label.strip().lower().replace(" ", "_")
            candidates = [column for column in columns if column["name"].lower() == normalized]
            if not candidates and normalized == "sales":
                candidates = [
                    column for column in columns
                    if column["name"].lower() in {"amount", "sales_amount", "total_sales"}
                ]
            return candidates[0] if len(candidates) == 1 else None

        metric = resolve(match["metric"])
        group = resolve(match["group"]) if match["group"] else None
        if metric is None or metric["type"] != "real" or (match["group"] and group is None):
            return None
        operation = match["operation"].lower()
        function = {"total": "SUM", "sum": "SUM", "average": "AVG", "minimum": "MIN", "maximum": "MAX"}[operation]
        expression = f'{function}(`{metric["name"]}`) AS value'
        sql = f"SELECT {expression} FROM excel.records"
        if group is not None:
            name = group["name"]
            sql = f"SELECT `{name}`, {expression} FROM excel.records GROUP BY `{name}` ORDER BY `{name}`"
        result = self.timed_execute(sql, schema)
        title = f'{operation.capitalize()} {match["metric"].strip()}'
        if group is not None:
            title += f' by {match["group"].strip()}'
        lines = []
        shortened_labels = False
        for row in result.rows[:10]:
            value = row[-1]
            formatted = f"{value:,}" if isinstance(value, (int, float)) else "No numeric values"
            if formatted.endswith(".0"):
                formatted = formatted[:-2]
            label = str(row[0]) if row[0] is not None else "(blank)"
            if group and len(label) > 120:
                label = label[:120] + "..."
                shortened_labels = True
            lines.append(f"{label}: {formatted}" if group else formatted)
        summary = title + ":\n" + "\n".join(lines) if lines else "No matching records were found."
        if len(result.rows) > 10 or result.truncated:
            summary += "\nShowing the first 10 groups; download the available results for more."
        if shortened_labels:
            summary += "\nSome group labels are shortened; see the downloaded results."
        return replace(result, local_summary=summary)

    def query_context(self) -> str:
        return (
            "The selected source is ONE Excel worksheet, loaded into excel.records. "
            "It was validated and read as a pandas DataFrame with pandas.read_excel and the openpyxl engine. "
            "Do not access MySQL or other workbooks. Use only these records for factual answers. "
            "The worksheet is already selected. If Region and Amount are present, 'total sales by region' "
            "means SUM(Amount) grouped by Region. Do not ask for a different source, a region mapping, "
            "or a date range when these are not needed. Use all available dates unless the user asks "
            "for a filter. Answer the main calculation before discussing an export. "
            "Plan in MySQL SELECT syntax; it will be translated to SQLite. Prefer portable "
            "SUM, COUNT, AVG, CASE, comparisons, grouping, and basic arithmetic. "
            "Excel SUMIF/COUNTIF/AVERAGEIF are filtered aggregates; IF/AND/OR and nested IF "
            "are CASE expressions. Explain Excel formulas when requested, but never claim to "
            "edit a workbook. The user can download results as a new Excel file. "
            "Dates are ISO text; percentages are stored fractions, not whole percentages. "
            "Blank cells and invalid or uncached formula results are NULL, not zero. "
            "Use conversation to resolve follow-ups. No automatic source joins, deduplication, "
            "or formula recalculation. Warnings about this data: " + " ".join(self.warnings)
        )

    def discover_schema(self) -> Schema:
        folder = self.folder if self.folder is not None else excel_folder()
        if folder is None:
            raise AssistantError("Excel analysis is not configured.")
        path = folder / self.source["filename"]
        if path.parent.resolve() != folder or path.is_symlink():
            raise AssistantError("The selected workbook is outside the approved Excel folder.")
        with workbook(path, data_only=False) as formulas, workbook(path, data_only=True) as values:
            if self.source["sheet"] not in formulas.sheetnames:
                raise AssistantError("The selected worksheet was removed or renamed. Refresh the source list and select it again.")
            sheet = formulas[self.source["sheet"]]
            if sheet.sheet_state != "visible":
                raise AssistantError("The selected worksheet is now hidden. Select an available visible worksheet.")
            cached = values[self.source["sheet"]]
            row_count, column_count = worksheet_dimensions(sheet)
            if not row_count or not column_count:
                raise AssistantError("This worksheet has no readable table header. Select a data sheet with column headings.")
            rows = list(sheet.iter_rows(max_row=row_count, max_col=column_count))
            header = None
            columns: list[str] = []
            start = end = 0
            for row_index, row in enumerate(rows[:25]):
                populated = [i for i, cell in enumerate(row) if cell.value is not None]
                if not populated:
                    continue
                first = populated[0]
                last = first
                while last < len(row) and row[last].value is not None:
                    last += 1
                labels = [cell.value for cell in row[first:last]]
                for index in range(1, len(labels)):
                    if str(labels[index]).strip().lower() == str(labels[0]).strip().lower():
                        labels = labels[:index]
                        last = first + index
                        break
                if len(labels) >= 2 and sum(isinstance(value, str) for value in labels) >= len(labels) - 1:
                    header, start, end = row_index, first, last
                    used: set[str] = set()
                    for index, value in enumerate(labels):
                        name = re.sub(r"\W+", "_", str(value).strip()).strip("_") or f"column_{index + 1}"
                        name = name[:80]
                        candidate, suffix = name, 2
                        while candidate.lower() in used:
                            candidate = f"{name}_{suffix}"
                            suffix += 1
                        used.add(candidate.lower())
                        columns.append(candidate)
                    break
            if header is None:
                raise AssistantError("This worksheet has no readable table header. Select a data sheet with column headings.")
            cached_rows = list(cached.iter_rows(max_row=row_count, max_col=column_count))
            data_row_indices: list[int] = []
            missing_formulas = invalid_cells = 0
            footer = False
            for row_index in range(header + 1, len(rows)):
                row = rows[row_index][start:end]
                if all(cell.value is None for cell in row):
                    break
                labels = [
                    str(cell.value).strip().lower() for cell in row
                    if cell.data_type != "f" and isinstance(cell.value, str)
                ]
                vertical_total = any(
                    cell.data_type == "f" and isinstance(cell.value, str)
                    and re.search(r"\b(?:SUM|AVERAGE|COUNT|COUNTA|SUBTOTAL)\s*\(", cell.value, re.I)
                    and any(int(first) < row_index + 1 for first in re.findall(
                        r"\$?[A-Z]+\$?(\d+):\$?[A-Z]+\$?\d+", cell.value, re.I
                    ))
                    for cell in row
                )
                if (
                    (row[0].value is None and vertical_total)
                    or (labels and labels[0] in {"total", "grand total", "subtotal", "average", "avarage"}
                        and (row[0].value is None or row[0].value == next(
                            cell.value for cell in row if isinstance(cell.value, str) and cell.data_type != "f"
                        )))
                ):
                    footer = True
                    break
                data_row_indices.append(row_index)
                for column_index, cell in enumerate(row, start):
                    saved = cached_rows[row_index][column_index]
                    value = saved.value
                    if cell.data_type == "f" and value is None:
                        missing_formulas += 1
                    if saved.data_type == "e":
                        invalid_cells += 1
                    if isinstance(value, float) and not math.isfinite(value):
                        invalid_cells += 1
            if not data_row_indices:
                raise AssistantError("This worksheet's first table has no data rows.")
            self.warnings = [
                f"Excel analysis covers the first contiguous table: "
                f"{get_column_letter(start + 1)}{header + 1}:"
                f"{get_column_letter(end)}{header + 1 + len(data_row_indices)}. "
                "Separate tables, notes, and blocks after a blank row are not included.",
                "Excel formulas use their last saved values and are not recalculated. "
                "Recalculate and save in Excel before analysis if inputs changed.",
            ]
            if missing_formulas or invalid_cells:
                self.warnings.append(
                    f"{missing_formulas} uncached formulas and {invalid_cells} error cells were read as blanks, "
                    "not zero. Calculations using those fields may be incomplete."
                )
            if footer:
                self.warnings.append("A total/average footer and following rows were excluded to prevent double-counting.")
        try:
            frame = pd.read_excel(
                path, sheet_name=self.source["sheet"],
                usecols=f"{get_column_letter(start + 1)}:{get_column_letter(end)}",
                skiprows=header + 1, nrows=len(data_row_indices), header=None,
                dtype=object, engine="openpyxl",
            )
        except (OSError, ValueError, ImportError) as error:
            LOGGER.error("Excel data could not be loaded into pandas (%s)", type(error).__name__)
            raise AssistantError(
                "The selected Excel worksheet could not be loaded for analysis. "
                "Check that the workbook remains readable and the worksheet is unchanged."
            ) from error
        if len(frame.index) != len(data_row_indices) or len(frame.columns) != len(columns):
            raise AssistantError("The worksheet changed while it was being read. Please select it again and retry.")
        frame.columns = columns
        for frame_index, row_index in enumerate(data_row_indices):
            for column_offset, column_index in enumerate(range(start, end)):
                cached_cell = cached_rows[row_index][column_index]
                if cached_cell.data_type == "e" or (rows[row_index][column_index].data_type == "f" and cached_cell.value is None):
                    frame.iat[frame_index, column_offset] = None
        records = []
        for row in frame.itertuples(index=False, name=None):
            record = []
            for value in row:
                if pd.isna(value):
                    value = None
                elif isinstance(value, (datetime, date, datetime_time)):
                    value = value.isoformat()
                elif hasattr(value, "item") and callable(value.item):
                    value = value.item()
                if isinstance(value, float) and not math.isfinite(value):
                    invalid_cells += 1
                    value = None
                record.append(value)
            records.append(record)
        if invalid_cells and not any("error cells" in warning for warning in self.warnings):
            self.warnings.append(f"{invalid_cells} invalid numeric cells were read as blanks, not zero.")
        self.database = sqlite3.connect(":memory:")
        self.database.execute("ATTACH DATABASE ':memory:' AS excel")
        types = []
        for index in range(len(columns)):
            present = [row[index] for row in records if row[index] is not None]
            numeric = present and all(isinstance(value, (int, float)) for value in present)
            types.append("REAL" if numeric else "TEXT")
        definitions = ", ".join(f'"{name}" {kind}' for name, kind in zip(columns, types))
        self.database.execute(f"CREATE TABLE excel.records ({definitions})")
        self.database.executemany(
            f"INSERT INTO excel.records VALUES ({','.join('?' for _ in columns)})", records
        )
        self.database.commit()
        self.database.execute("PRAGMA query_only = ON")
        self.database.set_authorizer(self._authorize)
        self.schema = {"excel": {"records": [
            {"name": name, "type": kind.lower(), "key": ""} for name, kind in zip(columns, types)
        ]}}
        return self.schema

    @staticmethod
    def _authorize(action, first, second, database, trigger):
        if action == sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_OK if database == "excel" and first == "records" else sqlite3.SQLITE_DENY
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def execute(self, sql: str, schema: Schema) -> QueryResult:
        if self.database is None:
            raise AssistantError("Select an Excel worksheet before querying it.")
        safe_sql = validate_query(sql, schema)
        try:
            tree = sqlglot.parse_one(safe_sql, read="mysql")
            for kind, pattern in ((sqlglot.exp.Year, "%Y"), (sqlglot.exp.Month, "%m"), (sqlglot.exp.Day, "%d")):
                for node in list(tree.find_all(kind)):
                    node.replace(sqlglot.exp.Cast(
                        this=sqlglot.exp.Anonymous(this="STRFTIME", expressions=[
                            sqlglot.exp.Literal.string(pattern), node.this.copy(),
                        ]),
                        to=sqlglot.exp.DataType.build("INT"),
                    ))
            translated = tree.sql(dialect="sqlite", unsupported_level=sqlglot.ErrorLevel.RAISE)
            deadline = time.monotonic() + QUERY_TIMEOUT_MS / 1000
            self.database.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            cursor = self.database.execute(translated)
            rows = cursor.fetchmany(MAX_ROWS + 1)
            columns = [column[0] for column in cursor.description]
            cleaned, private_columns, count = redact_rows(
                safe_sql, columns, [list(row) for row in rows[:MAX_ROWS]], credential_only=True
            )
            return QueryResult(
                [protect_text(name) for name in columns], cleaned, len(rows) > MAX_ROWS,
                [protect_text(name) for name in private_columns], count,
            )
        except (sqlite3.Error, sqlglot.errors.SqlglotError) as error:
            LOGGER.warning("Excel query rejected (%s)", type(error).__name__)
            raise QueryRejected("Use portable read-only functions and the selected worksheet's columns.") from error
        finally:
            self.database.set_progress_handler(None, 0)


def export_excel(document: dict[str, Any]) -> bytes:
    book = Workbook()
    summary = book.active
    summary.title = "Analysis"
    for value in [document["title"], document["question"], document["summary"],
                  *document["findings"], *document["actions"], *document["limitations"]]:
        summary.append([str(value)])
        summary.cell(summary.max_row, 1).data_type = "s"
    data = book.create_sheet("Results")
    data.append(document["data"]["columns"])
    for row in document["data"]["rows"]:
        data.append(row)
    for row in data:
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def import_workbooks(source: Path, target: Path, *, replace: bool = False) -> int:
    source = source.expanduser().resolve()
    target = target.expanduser().resolve()
    if source == target:
        raise AssistantError("Choose a separate import folder; original workbooks are never overwritten.")
    paths = sorted(
        path for path in source.iterdir()
        if path.suffix.lower() == ".xlsx" and not path.name.startswith(("~$", "."))
    )
    if not paths or len(paths) > 30:
        raise AssistantError("Select a folder containing between 1 and 30 .xlsx workbooks.")
    for path in paths:
        if (target / path.name).exists() and not replace:
            raise AssistantError("An imported workbook already exists. Use --replace to refresh imported copies.")
        with workbook(path, data_only=True):
            pass
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target, 0o700)
    for path in paths:
        temporary = None
        try:
            with NamedTemporaryFile(dir=target, prefix=".import-", delete=False) as output:
                temporary = Path(output.name)
                output.write(path.read_bytes())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target / path.name)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return len(paths)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Import approved Excel workbooks into private Sage storage.")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--replace", action="store_true", help="Refresh imported copies; never changes originals.")
    args = parser.parse_args()
    try:
        count = import_workbooks(args.folder, Path(__file__).parent / "instance" / "excel", replace=args.replace)
    except (AssistantError, OSError) as error:
        LOGGER.error("Excel import failed (%s)", type(error).__name__)
        parser.exit(1, "Excel import failed. Check the source folder, access permissions and existing copies.\n")
    print(f"Imported {count} workbooks into private Sage storage. Original files were not changed.")


COMBINED_MAX_ROWS = 200_000
COMBINED_MAX_CELLS = 2_000_000


class CombinedAssistant(ExcelAssistant):
    """One worksheet plus read-only copies of the configured database tables in one query workspace."""

    def __init__(self, settings: Settings, source: dict[str, str], database: SQLAssistant, *, folder: Path | None = None):
        super().__init__(settings, source, folder=folder)
        self.database_source = database
        self.loaded: set[tuple[str, str]] = {("excel", "records")}

    def close(self) -> None:
        self.database_source.close()
        super().close()

    def local_query(self, question: str, history: Sequence[Mapping[str, str]], schema: Schema) -> QueryResult | None:
        return None

    def discover_schema(self) -> Schema:
        schema = dict(super().discover_schema())
        assert self.database is not None
        remote = self.database_source.discover_schema()
        cells = sum(1 for _ in self.database.execute("SELECT 1 FROM excel.records")) * len(schema["excel"]["records"])
        skipped: list[str] = []
        self.database.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        self.database.execute("PRAGMA query_only = OFF")
        try:
            with self.database_source.connect() as connection, connection.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
                for database, tables in remote.items():
                    if database == "excel":
                        skipped.append(f"{database} (name reserved for the worksheet)")
                        continue
                    self.database.execute("ATTACH DATABASE ':memory:' AS " + _quote(database))
                    for table, columns in tables.items():
                        names = [column["name"] for column in columns]
                        cursor.execute(
                            "SELECT " + ", ".join("`" + name.replace("`", "``") + "`" for name in names)
                            + " FROM `" + database.replace("`", "``") + "`.`" + table.replace("`", "``")
                            + f"` LIMIT {COMBINED_MAX_ROWS + 1}"
                        )
                        rows = cursor.fetchall()
                        if len(rows) > COMBINED_MAX_ROWS or cells + len(rows) * len(names) > COMBINED_MAX_CELLS:
                            skipped.append(f"{database}.{table}")
                            continue
                        cells += len(rows) * len(names)
                        target = _quote(database) + "." + _quote(table)
                        self.database.execute(f"CREATE TABLE {target} ({', '.join(_quote(name) for name in names)})")
                        self.database.executemany(
                            f"INSERT INTO {target} VALUES ({','.join('?' for _ in names)})",
                            [[_sqlite_value(value) for value in row] for row in rows],
                        )
                        schema.setdefault(database, {})[table] = columns
                        self.loaded.add((database, table))
                connection.rollback()
        except pymysql.MySQLError as error:
            raise database_error(error) from error
        finally:
            self.database.commit()
            self.database.execute("PRAGMA query_only = ON")
            self.database.set_authorizer(self._authorize_combined)
        if skipped:
            self.warnings.append(
                "Not loaded because they exceed the combined-analysis limit "
                f"({COMBINED_MAX_ROWS:,} rows per table, {COMBINED_MAX_CELLS:,} cells in total): "
                + ", ".join(skipped[:5]) + ". Results never include partial tables."
            )
        self.schema = schema
        return schema

    def _authorize_combined(self, action, first, second, database, trigger):
        if action == sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_OK if (database, first) in self.loaded else sqlite3.SQLITE_DENY
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def query_context(self) -> str:
        return (
            "Combined analysis: excel.records is ONE uploaded worksheet; the other databases are read-only "
            "copies of the configured MySQL tables, loaded together so a single query can join them. "
            "Always qualify tables as `database`.`table` (the worksheet is `excel`.`records`). Join only on "
            "columns whose meaning clearly matches (for example an ID or email in both); if no join key is "
            "evident, query sources separately with UNION ALL and a source label rather than inventing a join. "
            "Plan in MySQL SELECT syntax; it will be translated to SQLite. Warnings: " + " ".join(self.warnings)
        )


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, datetime_time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return None
    return value
