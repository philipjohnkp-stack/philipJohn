"""Secure, bounded data connectors for predictive datasets.

The registry stores connection metadata and names of environment variables only. Secrets are resolved
immediately before a connection is opened and are never included in a source's repr or serialization.
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from privacy import MASK, credential_column, protect_text
from sql_assistant import SAFE_FUNCTIONS, SYSTEM_DATABASES

DEFAULT_MAX_ROWS = 20_000
DEFAULT_MAX_CELLS = 1_000_000
DEFAULT_MAX_CELL_CHARS = 2_000
DEFAULT_MAX_DOWNLOAD_BYTES = 50_000_000
HARD_MAX_ROWS = 100_000
HARD_MAX_CELLS = 5_000_000
HARD_MAX_CELL_CHARS = 100_000
HARD_MAX_DOWNLOAD_BYTES = 100_000_000

_SOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_SECRET_KEY = re.compile(r"(?:^|_)(?:password|passwd|secret|token|api_key|access_key|credential)(?:_|$)", re.I)


class DataSourceError(ValueError):
    """A safe error suitable for showing when configuring or reading a source."""


class QueryConfigError(DataSourceError):
    """The configured query is not a single bounded SELECT."""


class OptionalDependencyError(DataSourceError):
    """A source's optional driver is not installed."""

    def __init__(self, adapter: str, package: str):
        super().__init__(
            f"The {adapter} connector requires the optional dependency '{package}'. "
            "Install it in the server environment before using this source."
        )
        self.adapter = adapter
        self.package = package


def _optional_import(module: str, adapter: str, package: str):
    try:
        return __import__(module, fromlist=["*"])
    except ImportError as error:
        raise OptionalDependencyError(adapter, package) from error


def _positive_limit(name: str, value: Any, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise DataSourceError(f"{name} must be an integer between 1 and {maximum:,}.")
    return value


def _contains_literal_secret(value: Any, key: str = "") -> bool:
    if _SECRET_KEY.search(key):
        return True
    if isinstance(value, Mapping):
        return any(_contains_literal_secret(item, str(item_key)) for item_key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_literal_secret(item, key) for item in value)
    return False


def _mapping_copy(value: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): item for key, item in value.items()}


@dataclass(frozen=True)
class DataSourceSpec:
    """Persistable source metadata. Credential values belong in the environment, not in this object."""

    name: str
    adapter: str
    options: Mapping[str, Any] = field(default_factory=dict)
    credential_env: Mapping[str, str] = field(default_factory=dict)
    max_rows: int = DEFAULT_MAX_ROWS
    max_cells: int = DEFAULT_MAX_CELLS
    max_cell_chars: int = DEFAULT_MAX_CELL_CHARS
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SOURCE_NAME.fullmatch(self.name):
            raise DataSourceError("Source names must be 1-64 letters, numbers, dots, underscores, or hyphens.")
        if not isinstance(self.adapter, str) or not self.adapter.strip():
            raise DataSourceError("A source must name an adapter.")
        if not isinstance(self.options, Mapping) or not isinstance(self.credential_env, Mapping):
            raise DataSourceError("Source options and credential_env must be mappings.")
        if _contains_literal_secret(self.options):
            raise DataSourceError("Do not persist secrets in source config; provide environment variable names.")
        credential_env: dict[str, str] = {}
        for logical_name, env_name in self.credential_env.items():
            if (
                not isinstance(logical_name, str)
                or not isinstance(env_name, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name)
            ):
                raise DataSourceError("credential_env must map names to valid environment variable names.")
            credential_env[logical_name] = env_name
        object.__setattr__(self, "adapter", self.adapter.lower())
        object.__setattr__(self, "options", _mapping_copy(self.options))
        object.__setattr__(self, "credential_env", credential_env)
        _positive_limit("max_rows", self.max_rows, HARD_MAX_ROWS)
        _positive_limit("max_cells", self.max_cells, HARD_MAX_CELLS)
        _positive_limit("max_cell_chars", self.max_cell_chars, HARD_MAX_CELL_CHARS)
        _positive_limit("max_download_bytes", self.max_download_bytes, HARD_MAX_DOWNLOAD_BYTES)

    @classmethod
    def from_mapping(cls, name: str, value: Mapping[str, Any]) -> "DataSourceSpec":
        if not isinstance(value, Mapping):
            raise DataSourceError(f"Configuration for {name!r} must be a mapping.")
        permitted = {
            "adapter", "options", "credential_env", "max_rows", "max_cells",
            "max_cell_chars", "max_download_bytes",
        }
        unknown = set(value) - permitted
        if unknown:
            raise DataSourceError(f"Unknown configuration field(s) for {name}: {', '.join(sorted(unknown))}.")
        return cls(name=name, **value)

    def environment_value(self, logical_name: str, environ: Mapping[str, str], *, required: bool = True) -> str:
        env_name = self.credential_env.get(logical_name)
        if not env_name:
            if required:
                raise DataSourceError(f"Source '{self.name}' needs credential_env['{logical_name}'].")
            return ""
        value = environ.get(env_name, "")
        if not value and required:
            raise DataSourceError(
                f"Source '{self.name}' cannot read required environment variable {env_name}."
            )
        return value


@dataclass(frozen=True)
class QuerySpec:
    datasource: str
    sql: str
    max_rows: int = DEFAULT_MAX_ROWS
    max_cells: int = DEFAULT_MAX_CELLS
    max_cell_chars: int = DEFAULT_MAX_CELL_CHARS

    def __post_init__(self) -> None:
        if not isinstance(self.datasource, str) or not _SOURCE_NAME.fullmatch(self.datasource):
            raise QueryConfigError("Query config must identify a valid datasource.")
        if not isinstance(self.sql, str) or not self.sql.strip() or "\x00" in self.sql:
            raise QueryConfigError("Query config must contain a non-empty SQL SELECT.")
        _positive_limit("max_rows", self.max_rows, HARD_MAX_ROWS)
        _positive_limit("max_cells", self.max_cells, HARD_MAX_CELLS)
        _positive_limit("max_cell_chars", self.max_cell_chars, HARD_MAX_CELL_CHARS)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "QuerySpec":
        if not isinstance(value, Mapping):
            raise QueryConfigError("Predictive query config must be a mapping.")
        permitted = {"datasource", "sql", "max_rows", "max_cells", "max_cell_chars"}
        unknown = set(value) - permitted
        if unknown:
            raise QueryConfigError(f"Unknown query configuration field(s): {', '.join(sorted(unknown))}.")
        return cls(**value)


@dataclass(frozen=True)
class DatasetResult:
    frame: pd.DataFrame
    truncated: bool = False
    redacted_columns: tuple[str, ...] = ()
    redacted_cells: int = 0

    @property
    def rows(self) -> int:
        return len(self.frame)

    @property
    def cells(self) -> int:
        return int(self.frame.shape[0] * self.frame.shape[1])


def _dialect_name(adapter_dialect: str) -> str:
    return adapter_dialect if adapter_dialect in {"mysql", "postgres", "tsql", "snowflake", "spark"} else "mysql"


def validate_select_query(
    sql: str,
    *,
    dialect: str = "mysql",
    max_rows: int = DEFAULT_MAX_ROWS,
    allowed_tables: Optional[Sequence[str]] = None,
    allowed_schemas: Optional[Sequence[str]] = None,
) -> str:
    """Validate one SELECT and return comment-free SQL with an enforced upper row limit."""
    _positive_limit("max_rows", max_rows, HARD_MAX_ROWS)
    dialect = _dialect_name(dialect)
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.SqlglotError as error:
        raise QueryConfigError("The query contains invalid SQL for this source.") from error
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
        raise QueryConfigError("Only one read-only SELECT query is allowed.")
    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Lock, exp.Command, exp.Placeholder,
                             exp.SessionParameter, exp.Parameter)):
            raise QueryConfigError("Writes, commands, locks, variables, and file access are not allowed.")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise QueryConfigError("Recursive queries are not allowed.")
        if isinstance(node, exp.Func) and not isinstance(node, (exp.And, exp.Or)):
            function = node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name()
            if function not in SAFE_FUNCTIONS:
                raise QueryConfigError(f"Function {function} is not allowed in predictive source queries.")
        if isinstance(node, exp.Dot) and any(isinstance(child, exp.Func) for child in node.walk()):
            raise QueryConfigError("Stored or external functions are not allowed.")
        node.pop_comments()

    table_allowlist = {str(item).lower() for item in allowed_tables or ()}
    schema_allowlist = {str(item).lower() for item in allowed_schemas or ()}
    for scope in traverse_scope(tree):
        for source in scope.sources.values():
            if not isinstance(source, exp.Table):
                continue
            if source.catalog or source.db.lower() in SYSTEM_DATABASES:
                raise QueryConfigError("Catalog and system-schema access are not allowed.")
            if table_allowlist:
                candidate = source.sql(dialect=dialect, identify=False).lower()
                short = source.name.lower()
                if candidate not in table_allowlist and short not in table_allowlist:
                    raise QueryConfigError(f"Table '{source.name}' is not allowed for this source.")
            if schema_allowlist and source.db and source.db.lower() not in schema_allowlist:
                raise QueryConfigError(f"Schema '{source.db}' is not allowed for this source.")

    limit = tree.args.get("limit")
    if limit is not None:
        expression = limit.expression
        if not isinstance(expression, exp.Literal) or not expression.is_int or int(expression.this) < 0:
            raise QueryConfigError("Use a non-negative integer row limit.")
        if int(expression.this) > max_rows:
            tree = tree.limit(max_rows)
    else:
        tree = tree.limit(max_rows)
    return tree.sql(dialect=dialect)


def _execution_sql(sql: str, dialect: str, output_rows: int) -> str:
    """Keep one extra row only so the adapter can report truncation without returning it."""
    tree = sqlglot.parse_one(sql, read=_dialect_name(dialect))
    return tree.limit(min(output_rows + 1, HARD_MAX_ROWS + 1)).sql(dialect=_dialect_name(dialect))


def _clean_rows(
    columns: Sequence[Any],
    raw_rows: Sequence[Sequence[Any]],
    *,
    max_cell_chars: int,
) -> tuple[list[str], list[list[Any]], tuple[str, ...], int, bool]:
    names = [protect_text(str(column)) for column in columns]
    secret_indexes = [index for index, name in enumerate(names) if credential_column(name)]
    rows: list[list[Any]] = []
    redacted = 0
    shortened = False
    for raw in raw_rows:
        row: list[Any] = []
        for index, value in enumerate(raw):
            if index in secret_indexes and value is not None:
                row.append(MASK)
                redacted += 1
            elif isinstance(value, (bytes, bytearray, memoryview)):
                row.append(MASK)
                redacted += 1
            elif isinstance(value, str) and len(value) > max_cell_chars:
                row.append(value[:max_cell_chars])
                shortened = True
            elif isinstance(value, str):
                cleaned = protect_text(value)
                redacted += int(cleaned != value)
                row.append(cleaned)
            else:
                row.append(value)
        rows.append(row)
    return (
        names,
        rows,
        tuple(name for index, name in enumerate(names) if index in secret_indexes),
        redacted,
        shortened,
    )


def _frame_from_rows(
    columns: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    query: QuerySpec,
    truncated: bool = False,
) -> DatasetResult:
    names, cleaned, redacted_columns, redacted, shortened = _clean_rows(
        columns, rows, max_cell_chars=query.max_cell_chars
    )
    return DatasetResult(
        pd.DataFrame(cleaned, columns=names), truncated or shortened, redacted_columns, redacted
    )


class DataSourceAdapter:
    """Adapter extension point. Subclasses implement `read_rows` and may override `dialect`."""

    dialect = "mysql"

    def read_rows(
        self,
        source: DataSourceSpec,
        query: QuerySpec,
        sql: str,
        environ: Mapping[str, str],
    ) -> DatasetResult:
        raise NotImplementedError


class DatabaseAdapter(DataSourceAdapter):
    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        raise NotImplementedError

    def read_rows(self, source: DataSourceSpec, query: QuerySpec, sql: str, environ: Mapping[str, str]) -> DatasetResult:
        connection = self.connection(source, environ)
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(sql)
            description = cursor.description
            if not description:
                raise DataSourceError("The predictive source query did not return a table.")
            columns = [item[0] for item in description]
            output_rows = min(query.max_rows, query.max_cells // max(1, len(columns)))
            if output_rows < 1:
                raise DataSourceError("max_cells is too small for the query's number of columns.")
            fetch_count = min(output_rows + 1, HARD_MAX_ROWS + 1)
            fetched = cursor.fetchmany(fetch_count) if hasattr(cursor, "fetchmany") else [
                row for _, row in zip(range(fetch_count), cursor)
            ]
            rows = fetched[:output_rows]
            return _frame_from_rows(columns, rows, query, len(fetched) > output_rows)
        except DataSourceError:
            raise
        except Exception as error:
            raise DataSourceError(
                f"The '{source.name}' source could not execute the validated SELECT."
            ) from error
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            try:
                connection.close()
            except Exception:
                pass


def _required_option(source: DataSourceSpec, name: str) -> Any:
    value = source.options.get(name)
    if value in (None, ""):
        raise DataSourceError(f"Source '{source.name}' needs option '{name}'.")
    return value


def _bool_option(source: DataSourceSpec, name: str, default: bool) -> bool:
    value = source.options.get(name, default)
    if not isinstance(value, bool):
        raise DataSourceError(f"Source '{source.name}' option '{name}' must be true or false.")
    return value


def _port(source: DataSourceSpec, default: int) -> int:
    value = source.options.get("port", default)
    if isinstance(value, bool):
        raise DataSourceError("port must be an integer.")
    try:
        port = int(value)
    except (TypeError, ValueError) as error:
        raise DataSourceError("port must be an integer.") from error
    if not 1 <= port <= 65535:
        raise DataSourceError("port must be between 1 and 65535.")
    return port


class MySQLAdapter(DatabaseAdapter):
    dialect = "mysql"

    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        pymysql = _optional_import("pymysql", "MySQL", "PyMySQL[rsa]>=1.1.1,<2")
        host = str(_required_option(source, "host"))
        local_only = host in {"127.0.0.1", "localhost", "::1"}
        require_tls = _bool_option(source, "require_tls", not local_only)
        tls = None
        if require_tls:
            ca_file = source.options.get("ssl_ca")
            if ca_file is not None and (not isinstance(ca_file, str) or not Path(ca_file).is_file()):
                raise DataSourceError(f"Source '{source.name}' ssl_ca does not name a readable CA file.")
            tls = ssl.create_default_context(cafile=ca_file)
        return pymysql.connect(
            host=host,
            port=_port(source, 3306),
            user=source.environment_value("username", environ),
            password=source.environment_value("password", environ),
            database=_required_option(source, "database"),
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=20,
            write_timeout=10,
            autocommit=True,
            ssl=tls,
        )


class PostgreSQLAdapter(DatabaseAdapter):
    dialect = "postgres"

    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        try:
            psycopg = __import__("psycopg", fromlist=["*"])
        except ImportError:
            try:
                psycopg = __import__("psycopg2", fromlist=["*"])
            except ImportError as error:
                raise OptionalDependencyError("PostgreSQL", "psycopg[binary]>=3.2,<4") from error
        host = str(_required_option(source, "host"))
        require_tls = _bool_option(
            source, "require_tls", host not in {"127.0.0.1", "localhost", "::1"}
        )
        return psycopg.connect(
            host=host,
            port=_port(source, 5432),
            user=source.environment_value("username", environ),
            password=source.environment_value("password", environ),
            dbname=_required_option(source, "database"),
            connect_timeout=10,
            sslmode="require" if require_tls else "prefer",
        )


class SQLServerAdapter(DatabaseAdapter):
    dialect = "tsql"

    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        pyodbc = _optional_import("pyodbc", "SQL Server", "pyodbc>=5.1,<6")
        server = str(_required_option(source, "host"))
        require_tls = _bool_option(
            source, "require_tls", server not in {"127.0.0.1", "localhost", "::1"}
        )
        driver = source.options.get("driver", "ODBC Driver 18 for SQL Server")
        values = (
            ("DRIVER", driver),
            ("SERVER", f"{server},{_port(source, 1433)}"),
            ("DATABASE", _required_option(source, "database")),
            ("UID", source.environment_value("username", environ)),
            ("PWD", source.environment_value("password", environ)),
            ("Encrypt", "yes" if require_tls else "no"),
            ("TrustServerCertificate", "yes" if _bool_option(source, "trust_server_certificate", False) else "no"),
            ("Connection Timeout", "10"),
        )
        return pyodbc.connect(";".join(f"{key}={{{str(value)}}}" for key, value in values))


class SnowflakeAdapter(DatabaseAdapter):
    dialect = "snowflake"

    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        connector = _optional_import(
            "snowflake.connector", "Snowflake", "snowflake-connector-python[pandas]>=3.12,<4"
        )
        return connector.connect(
            account=_required_option(source, "account"),
            host=source.options.get("host"),
            user=source.environment_value("username", environ),
            password=source.environment_value("password", environ),
            warehouse=source.options.get("warehouse"),
            database=_required_option(source, "database"),
            schema=source.options.get("schema"),
            role=source.options.get("role"),
            login_timeout=10,
            network_timeout=20,
        )


class DatabricksAdapter(DatabaseAdapter):
    dialect = "spark"

    def connection(self, source: DataSourceSpec, environ: Mapping[str, str]):
        databricks_sql = _optional_import(
            "databricks.sql", "Databricks", "databricks-sql-connector>=3.7,<4"
        )
        return databricks_sql.connect(
            server_hostname=_required_option(source, "server_hostname"),
            http_path=_required_option(source, "http_path"),
            access_token=source.environment_value("access_token", environ),
            schema=source.options.get("schema"),
            catalog=source.options.get("catalog"),
        )


def _limited_urlopen(request: urllib.request.Request, maximum: int, timeout: int = 20) -> bytes:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        chunks = []
        remaining = maximum
        while remaining:
            chunk = response.read(min(65_536, remaining))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            remaining -= len(chunk)
        if response.read(1):
            raise DataSourceError(f"The source response exceeded the {maximum:,}-byte download limit.")
        return b"".join(chunks)


def _local_sql_frame(frame: pd.DataFrame, sql: str, source: DataSourceSpec, query: QuerySpec) -> DatasetResult:
    table = str(source.options.get("table_name", "records"))
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise DataSourceError("Remote source table_name must be a simple SQL identifier.")
    local_sql = validate_select_query(
        sql, dialect="mysql", max_rows=query.max_rows, allowed_tables=(table,)
    )
    connection = sqlite3.connect(":memory:")
    try:
        frame.to_sql(table, connection, index=False)
        translated = sqlglot.transpile(local_sql, read="mysql", write="sqlite")[0]
        cursor = connection.execute(translated)
        columns = [item[0] for item in cursor.description or ()]
        output_rows = min(query.max_rows, query.max_cells // max(1, len(columns)))
        if output_rows < 1:
            raise DataSourceError("max_cells is too small for the query's number of columns.")
        rows = cursor.fetchmany(output_rows + 1)
        return _frame_from_rows(columns, rows[:output_rows], query, len(rows) > output_rows)
    except DataSourceError:
        raise
    except (sqlite3.Error, pd.errors.PandasError) as error:
        raise DataSourceError(
            f"The '{source.name}' source could not apply the validated SELECT."
        ) from error
    finally:
        connection.close()


def _bounded_remote_frame(frame: pd.DataFrame, source: DataSourceSpec) -> pd.DataFrame:
    if int(frame.shape[0] * frame.shape[1]) > HARD_MAX_CELLS:
        raise DataSourceError(
            f"The '{source.name}' source contains too many cells to apply a query safely."
        )
    return frame


class SharePointAdapter(DataSourceAdapter):
    dialect = "mysql"

    def read_rows(self, source: DataSourceSpec, query: QuerySpec, sql: str, environ: Mapping[str, str]) -> DatasetResult:
        site = urllib.parse.quote(str(_required_option(source, "site_id")), safe=":")
        drive = urllib.parse.quote(str(_required_option(source, "drive_id")), safe="")
        path = urllib.parse.quote(str(_required_option(source, "file_path")), safe="/")
        url = f"https://graph.microsoft.com/v1.0/sites/{site}/drives/{drive}/root:/{path}:/content"
        request = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + source.environment_value("access_token", environ)}
        )
        try:
            data = _limited_urlopen(request, source.max_download_bytes)
        except urllib.error.URLError as error:
            raise DataSourceError(f"The '{source.name}' SharePoint file could not be downloaded.") from error
        file_type = str(source.options.get("format", Path(path).suffix.lstrip("."))).lower()
        try:
            if file_type == "csv":
                frame = pd.read_csv(io.BytesIO(data))
            elif file_type in {"xlsx", "xls", "xlsm"}:
                frame = pd.read_excel(io.BytesIO(data))
            elif file_type in {"json", "jsonl"}:
                frame = pd.read_json(io.BytesIO(data), lines=file_type == "jsonl")
            else:
                raise DataSourceError("SharePoint source format must be csv, xlsx, xls, xlsm, json, or jsonl.")
        except DataSourceError:
            raise
        except (ValueError, OSError, ImportError) as error:
            raise DataSourceError(f"The '{source.name}' SharePoint file is not a readable table.") from error
        result = _local_sql_frame(_bounded_remote_frame(frame, source), sql, source, query)
        return DatasetResult(result.frame, result.truncated, result.redacted_columns, result.redacted_cells)


class PowerBIAdapter(DataSourceAdapter):
    dialect = "mysql"

    def read_rows(self, source: DataSourceSpec, query: QuerySpec, sql: str, environ: Mapping[str, str]) -> DatasetResult:
        workspace = urllib.parse.quote(str(_required_option(source, "workspace_id")), safe="")
        dataset = urllib.parse.quote(str(_required_option(source, "dataset_id")), safe="")
        dax = str(_required_option(source, "dax_query"))
        if not re.match(r"^\s*(?:DEFINE[\s\S]+)?EVALUATE\b", dax, re.I) or len(dax) > 20_000:
            raise DataSourceError("Power BI dax_query must contain one EVALUATE query.")
        if "\x00" in dax or dax.count(";") > 1:
            raise DataSourceError("Power BI dax_query is invalid.")
        url = f"https://api.powerbi.com/v1.0/myorg/groups/{workspace}/datasets/{dataset}/executeQueries"
        payload = json.dumps({"queries": [{"query": dax}], "serializerSettings": {"includeNulls": True}}).encode()
        request = urllib.request.Request(
            url, data=payload, method="POST",
            headers={
                "Authorization": "Bearer " + source.environment_value("access_token", environ),
                "Content-Type": "application/json",
            },
        )
        try:
            raw = _limited_urlopen(request, source.max_download_bytes)
            response = json.loads(raw)
            table = response["results"][0]["tables"][0]
            rows = table["rows"]
        except (urllib.error.URLError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
            raise DataSourceError(f"The '{source.name}' Power BI dataset could not be read.") from error
        columns = [str(item) for item in rows[0]] if rows else []
        values = [[row.get(column) for column in columns] for row in rows]
        frame = _bounded_remote_frame(pd.DataFrame(values, columns=columns), source)
        result = _local_sql_frame(frame, sql, source, query)
        return DatasetResult(result.frame, result.truncated, result.redacted_columns, result.redacted_cells)


AdapterFactory = Union[DataSourceAdapter, type[DataSourceAdapter], Callable[[], DataSourceAdapter]]


class DataSourceRegistry:
    """Registry of configured sources and pluggable adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, AdapterFactory] = {}
        self._sources: dict[str, DataSourceSpec] = {}
        for name, adapter in {
            "mysql": MySQLAdapter,
            "postgresql": PostgreSQLAdapter,
            "postgres": PostgreSQLAdapter,
            "sqlserver": SQLServerAdapter,
            "sql_server": SQLServerAdapter,
            "mssql": SQLServerAdapter,
            "snowflake": SnowflakeAdapter,
            "databricks": DatabricksAdapter,
            "sharepoint": SharePointAdapter,
            "powerbi": PowerBIAdapter,
            "power_bi": PowerBIAdapter,
        }.items():
            self.register_adapter(name, adapter)

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "DataSourceRegistry":
        if isinstance(config, Mapping) and set(config) == {"sources"}:
            config = config["sources"]
        if not isinstance(config, Mapping):
            raise DataSourceError("Datasource configuration must be a mapping of source names.")
        registry = cls()
        for name, value in config.items():
            registry.add_source(DataSourceSpec.from_mapping(str(name), value))
        return registry

    @classmethod
    def from_env(cls, variable: str = "PREDICT_DATA_SOURCES", environ: Optional[Mapping[str, str]] = None) -> "DataSourceRegistry":
        values = os.environ if environ is None else environ
        raw = values.get(variable, "")
        if not raw:
            return cls()
        try:
            config = json.loads(raw)
        except json.JSONDecodeError as error:
            raise DataSourceError(f"{variable} must contain valid JSON.") from error
        return cls.from_config(config)

    @classmethod
    def from_json(cls, text: str) -> "DataSourceRegistry":
        try:
            config = json.loads(text)
        except json.JSONDecodeError as error:
            raise DataSourceError("Datasource configuration must contain valid JSON.") from error
        return cls.from_config(config)

    def register_adapter(self, name: str, factory: AdapterFactory) -> None:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
            raise DataSourceError("Adapter names must be simple identifiers.")
        if not callable(factory) and not isinstance(factory, DataSourceAdapter):
            raise DataSourceError("Adapter registrations must be adapter classes, instances, or factories.")
        self._adapters[name.lower()] = factory

    def add_source(self, spec: DataSourceSpec) -> None:
        if spec.adapter not in self._adapters:
            raise DataSourceError(f"Adapter '{spec.adapter}' is not registered.")
        self._sources[spec.name] = spec

    def remove_source(self, name: str) -> None:
        self._sources.pop(name, None)

    def source_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._sources))

    def get_source(self, name: str) -> DataSourceSpec:
        try:
            return self._sources[name]
        except KeyError as error:
            raise DataSourceError(f"Datasource '{name}' is not configured.") from error

    def adapter_for(self, name: str) -> DataSourceAdapter:
        source = self.get_source(name)
        factory = self._adapters[source.adapter]
        if isinstance(factory, DataSourceAdapter):
            adapter = factory
        else:
            adapter = factory()
        if not isinstance(adapter, DataSourceAdapter):
            raise DataSourceError(f"Adapter '{source.adapter}' did not create a DataSourceAdapter.")
        return adapter

    def load(
        self,
        query: Union[QuerySpec, Mapping[str, Any]],
        environ: Optional[Mapping[str, str]] = None,
    ) -> DatasetResult:
        query_spec = query if isinstance(query, QuerySpec) else QuerySpec.from_mapping(query)
        source = self.get_source(query_spec.datasource)
        limits = QuerySpec(
            datasource=query_spec.datasource,
            sql=query_spec.sql,
            max_rows=min(query_spec.max_rows, source.max_rows),
            max_cells=min(query_spec.max_cells, source.max_cells),
            max_cell_chars=min(query_spec.max_cell_chars, source.max_cell_chars),
        )
        adapter = self.adapter_for(source.name)
        allowed_tables = source.options.get("allowed_tables")
        if allowed_tables is not None and (
            isinstance(allowed_tables, (str, bytes)) or not isinstance(allowed_tables, Sequence)
            or any(not isinstance(item, str) for item in allowed_tables)
        ):
            raise DataSourceError("allowed_tables must be a list of table names.")
        allowed_schemas = source.options.get("allowed_schemas")
        if allowed_schemas is not None and (
            isinstance(allowed_schemas, (str, bytes)) or not isinstance(allowed_schemas, Sequence)
            or any(not isinstance(item, str) for item in allowed_schemas)
        ):
            raise DataSourceError("allowed_schemas must be a list of schema names.")
        if allowed_schemas == []:
            raise DataSourceError("allowed_schemas cannot be empty for a configured database.")
        if allowed_schemas is None and source.adapter == "mysql":
            allowed_schemas = [str(_required_option(source, "database"))]
        elif allowed_schemas is None and source.adapter in {"postgresql", "postgres"}:
            allowed_schemas = [str(source.options.get("schema", "public"))]
        elif allowed_schemas is None and source.adapter in {"sqlserver", "sql_server", "mssql"}:
            allowed_schemas = [str(source.options.get("schema", "dbo"))]
        elif allowed_schemas is None and source.adapter in {"snowflake", "databricks"}:
            configured_schema = source.options.get("schema")
            if configured_schema:
                allowed_schemas = [str(configured_schema)]
        sql = validate_select_query(
            limits.sql,
            dialect=adapter.dialect,
            max_rows=limits.max_rows,
            allowed_tables=allowed_tables,
            allowed_schemas=allowed_schemas,
        )
        return adapter.read_rows(
            source, limits, _execution_sql(sql, adapter.dialect, limits.max_rows),
            os.environ if environ is None else environ,
        )


def load_dataset(
    registry: DataSourceRegistry,
    query: Union[QuerySpec, Mapping[str, Any]],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> DatasetResult:
    """Convenience public integration entry point for predictive API or background jobs."""
    return registry.load(query, environ=environ)
