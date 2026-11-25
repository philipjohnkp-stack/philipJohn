from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from sql_assistant import QueryRejected, QueryResult

from mcp_server import call_tool, handle_message


class MCPProtocolTests(unittest.TestCase):
    def test_initialize_and_tool_listing(self):
        initialized = handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        })
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", initialized["result"]["capabilities"])

        tools = handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(
            [tool["name"] for tool in tools["result"]["tools"]],
            ["list_database_schema", "run_read_only_query"],
        )

    def test_notifications_receive_no_response(self):
        self.assertIsNone(handle_message({
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }))

    def test_query_tool_redacts_private_fields(self):
        assistant = MagicMock()
        assistant.discover_schema.return_value = {
            "sales": {"orders": [{"name": "email", "type": "varchar", "key": ""}]}
        }
        assistant.execute.return_value = QueryResult(
            columns=["email"], rows=[["alice@example.com"]], truncated=False
        )
        with patch("mcp_server.get_assistant", return_value=assistant):
            response = json.loads(call_tool(
                "run_read_only_query",
                {"sql": "SELECT email FROM sales.orders"},
            ))
        self.assertEqual(response["rows"], [["[private]"]])
        self.assertNotIn("alice@example.com", json.dumps(response))
        self.assertEqual(response["redacted_columns"], ["email"])

    def test_query_tool_rejects_writes_before_execution(self):
        assistant = MagicMock()
        assistant.discover_schema.return_value = {
            "sales": {"orders": [{"name": "id", "type": "int", "key": ""}]}
        }
        with patch("mcp_server.get_assistant", return_value=assistant):
            with self.assertRaises(QueryRejected):
                call_tool("run_read_only_query", {"sql": "DELETE FROM sales.orders"})
        assistant.execute.assert_not_called()

    def test_unknown_method_returns_json_rpc_error(self):
        response = handle_message({"jsonrpc": "2.0", "id": 3, "method": "prompts/list"})
        self.assertEqual(response["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
