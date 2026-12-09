"""Questions over a Parquet dataset, executed by DuckDB without loading it into memory."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb
import sqlglot

from excel_assistant import ExcelAssistant
from parquet_store import dataset
from privacy import protect_text, redact_rows
from sql_assistant import (
    MAX_ROWS, QUERY_TIMEOUT_MS, AssistantError, QueryRejected, QueryResult, Schema, Settings, validate_query,
)

LOGGER = logging.getLogger(__name__)
TYPE_NAMES = {"double": "real", "float": "real", "int64": "real", "string": "text", "large_string": "text"}


class ParquetAssistant(ExcelAssistant):
    """Reuses the worksheet prompts and safeguards; the table is excel.records backed by Parquet."""

    def __init__(self, settings: Settings, folder: Path, label: str):
        super().__init__(settings, {"filename": label, "sheet": label})
        self.parquet_folder = folder
        self.connection: duckdb.DuckDBPyConnection | None = None

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        super().close()

    def local_query(self, question: str, history: Sequence[Mapping[str, str]], schema: Schema) -> QueryResult | None:
        return None

    def discover_schema(self) -> Schema:
        source = dataset(self.parquet_folder)
        self.connection = duckdb.connect(":memory:")
        self.connection.register("records", source)
        # No file, network, or extension access once the dataset is registered.
        self.connection.execute("SET enable_external_access = false")
        self.connection.execute("SET lock_configuration = true")
        self.schema = {"excel": {"records": [
            {"name": field.name, "type": TYPE_NAMES.get(str(field.type), "text"), "key": ""} for field in source.schema
        ]}}
        rows = source.count_rows()
        self.warnings = [f"Large-file analysis runs directly on an optimized Parquet copy ({rows:,} rows)."]
        return self.schema

    def query_context(self) -> str:
        return (
            "The selected source is ONE large dataset stored as Parquet and exposed as excel.records. "
            "Use only these records. Aggregate in SQL (SUM, COUNT, AVG, GROUP BY) rather than listing rows. "
            "Plan in MySQL SELECT syntax; it will be translated for the analytics engine. "
            "Blank cells are NULL, not zero. Warnings: " + " ".join(self.warnings)
        )

    def execute(self, sql: str, schema: Schema) -> QueryResult:
        if self.connection is None:
            raise AssistantError("Open the dataset before querying it.")
        safe_sql = validate_query(sql, schema)
        try:
            tree = sqlglot.parse_one(safe_sql, read="mysql")
            for table in tree.find_all(sqlglot.exp.Table):
                table.set("db", None)
                table.set("catalog", None)
            translated = tree.sql(dialect="duckdb", unsupported_level=sqlglot.ErrorLevel.RAISE)
        except sqlglot.errors.SqlglotError as error:
            raise QueryRejected("Use portable read-only SQL on the dataset's columns.") from error
        connection = self.connection
        timer = threading.Timer(QUERY_TIMEOUT_MS / 1000, connection.interrupt)
        timer.start()
        try:
            cursor = connection.execute(translated)
            columns = [column[0] for column in cursor.description or ()]
            rows = cursor.fetchmany(MAX_ROWS + 1)
        except duckdb.Error as error:
            LOGGER.warning("Parquet query rejected (%s)", type(error).__name__)
            raise QueryRejected("Use portable read-only SQL on the dataset's columns.") from error
        finally:
            timer.cancel()
        cleaned, private_columns, count = redact_rows(
            safe_sql, columns, [list(row) for row in rows[:MAX_ROWS]], credential_only=True
        )
        return QueryResult(
            [protect_text(name) for name in columns], cleaned, len(rows) > MAX_ROWS,
            [protect_text(name) for name in private_columns], count,
        )
