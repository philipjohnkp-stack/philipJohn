from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

import pymysql

from privacy import redact_rows
from sql_assistant import (
    AssistantError,
    QueryRejected,
    SQLAssistant,
    Settings,
    database_error,
    validate_query,
)

LOGGER = logging.getLogger(__name__)
ENV_FILE = Path(__file__).with_name(".env VS CODE")
if not ENV_FILE.exists():
    ENV_FILE = Path(__file__).with_name(".env")

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
TOOLS = [
    {
        "name": "list_database_schema",
        "description": (
            "List accessible user databases, tables, columns, types, and declared relationships."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "run_read_only_query",
        "description": (
            "Run one schema-qualified MySQL SELECT query. Writes, unsafe queries, "
            "and queries against unlisted tables are rejected."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A MySQL SELECT query"}},
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
]

_assistant: SQLAssistant | None = None


def get_assistant() -> SQLAssistant:
    global _assistant
    if _assistant is None:
        _assistant = SQLAssistant(
            Settings.from_env(
                require_ai=False, env_file=ENV_FILE, ignore_invalid_env_lines=True
            )
        )
    return _assistant


def call_tool(name: str, arguments: Any) -> str:
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object.")

    if name == "list_database_schema":
        if arguments:
            raise ValueError("This tool does not accept arguments.")
        return json.dumps(get_assistant().discover_schema(), ensure_ascii=True)

    if name != "run_read_only_query":
        raise ValueError("Unknown MCP tool.")
    sql = arguments.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("Provide a non-empty SQL query.")

    assistant = get_assistant()
    schema = assistant.discover_schema()
    safe_sql = validate_query(sql, schema)
    try:
        result = assistant.execute(safe_sql, schema)
    except pymysql.MySQLError as error:
        raise database_error(error) from error

    rows, redacted_columns, redacted_cells = redact_rows(
        safe_sql, result.columns, result.rows
    )
    return json.dumps(
        {
            "columns": result.columns,
            "rows": rows,
            "truncated": result.truncated,
            "redacted_columns": sorted(set(result.redacted_columns + redacted_columns)),
            "redacted_cells": result.redacted_cells + redacted_cells,
        },
        ensure_ascii=True,
        default=str,
    )


def _response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_message(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid JSON-RPC request.")

    method = message.get("method")
    request_id = message.get("id")
    if not isinstance(method, str):
        return _error(request_id, -32600, "Invalid JSON-RPC request.") if "id" in message else None
    if "id" not in message:
        return None

    params = message.get("params", {})
    if not isinstance(params, dict):
        return _error(request_id, -32602, "Invalid request parameters.")

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        version = (
            requested_version
            if requested_version in PROTOCOL_VERSIONS
            else PROTOCOL_VERSIONS[0]
        )
        return _response(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "Sage SQL Assistant", "version": "1.0.0"},
            },
        )
    if method == "ping":
        return _response(request_id, {})
    if method == "tools/list":
        return _response(request_id, {"tools": TOOLS})
    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str):
            return _error(request_id, -32602, "A tool name is required.")
        try:
            text = call_tool(tool_name, params.get("arguments", {}))
        except (AssistantError, QueryRejected, ValueError) as error:
            return _response(
                request_id,
                {"content": [{"type": "text", "text": str(error)}], "isError": True},
            )
        return _response(
            request_id,
            {"content": [{"type": "text", "text": text}], "isError": False},
        )
    return _error(request_id, -32601, "Method not found.")


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = _error(None, -32700, "Parse error.")
        else:
            response = handle_message(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
