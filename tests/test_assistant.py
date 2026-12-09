import errno
import json
import os
import socket
import ssl
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymysql
import sqlglot

from sql_assistant import (
    MAX_CELL_CHARS,
    MAX_RESULT_CHARS,
    MAX_ROWS,
    AssistantError,
    QueryRejected,
    QueryResult,
    Settings,
    SQLAssistant,
    plain_answer,
    asks_for_source_selection,
    source_labels,
    validate_query,
)


SCHEMA = {
    "sales": {
        "orders": [{"name": "customer_id", "type": "int", "key": ""}],
        "customers": [{"name": "id", "type": "int", "key": "PRI"}],
    },
    "archive": {"orders": [{"name": "customer_id", "type": "int", "key": ""}]},
}
SETTINGS = Settings("https://example.openai.azure.com", "test", "2024-10-21", "test", "localhost", 3306, "test", "test")


class SettingsTests(unittest.TestCase):
    def test_database_only_settings_do_not_require_ai_configuration(self):
        with patch("sql_assistant.read_config", return_value={
            "DB_HOST": SETTINGS.host,
            "DB_PORT": str(SETTINGS.port),
            "DB_USER": SETTINGS.user,
            "DB_PASSWORD": SETTINGS.password,
        }):
            settings = Settings.from_env(require_ai=False)
        self.assertEqual(settings.host, SETTINGS.host)
        self.assertEqual(settings.password, SETTINGS.password)
        self.assertEqual(settings.endpoint, "")
        self.assertEqual(settings.deployment, "")

    def test_env_file_loader_ignores_non_assignment_lines_when_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "env.txt"
            env_file.write_text(
                "DB_HOST=db.example\n"
                "notes copied from setup guide\n"
                "DB_PORT=3306\nDB_USER=reader\nDB_PASSWORD=secret\n"
            )
            settings = Settings.from_env(
                require_ai=False, env_file=env_file, ignore_invalid_env_lines=True
            )
        self.assertEqual(settings.host, "db.example")
        self.assertEqual(settings.user, "reader")

    def test_env_file_updates_override_stale_environment_without_mutating_it(self):
        environment = {
            "AZURE_OPENAI_ENDPOINT": SETTINGS.endpoint,
            "AZURE_OPENAI_API_KEY": SETTINGS.api_key,
            "AZURE_OPENAI_API_VERSION": SETTINGS.api_version,
            "AZURE_OPENAI_DEPLOYMENT_MINI": SETTINGS.deployment,
            "DB_HOST": SETTINGS.host,
            "DB_PORT": str(SETTINGS.port),
            "DB_USER": SETTINGS.user,
            "DB_PASSWORD": "old-password",
        }
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            with patch.dict(os.environ, environment, clear=True), patch("sql_assistant.Path") as path:
                path.return_value.with_name.return_value = env_file
                env_file.write_text(
                    "DB_PASSWORD=updated-password\nDB_REQUIRE_TLS=true\nDB_SSL_CA=/tmp/mysql-ca.pem\n"
                )
                updated = Settings.from_env()
                self.assertEqual(updated.password, "updated-password")
                self.assertTrue(updated.require_tls)
                self.assertEqual(updated.ssl_ca, "/tmp/mysql-ca.pem")
                env_file.write_text("DB_PASSWORD=newer-password\nDB_UNIX_SOCKET=/tmp/test-mysql.sock\n")
                updated = Settings.from_env()
                self.assertEqual(updated.password, "newer-password")
                self.assertEqual(updated.unix_socket, "/tmp/test-mysql.sock")
                self.assertFalse(updated.require_tls)
                self.assertEqual(os.environ["DB_PASSWORD"], "old-password")
                env_file.write_text("DB_PASSWORD=\n")
                with self.assertRaises(AssistantError):
                    Settings.from_env()

    def test_invalid_database_tls_setting_is_rejected(self):
        with patch("sql_assistant.read_config", return_value={
            "AZURE_OPENAI_ENDPOINT": SETTINGS.endpoint,
            "AZURE_OPENAI_API_KEY": SETTINGS.api_key,
            "AZURE_OPENAI_API_VERSION": SETTINGS.api_version,
            "AZURE_OPENAI_DEPLOYMENT_MINI": SETTINGS.deployment,
            "DB_HOST": SETTINGS.host,
            "DB_PORT": str(SETTINGS.port),
            "DB_USER": SETTINGS.user,
            "DB_PASSWORD": SETTINGS.password,
            "DB_REQUIRE_TLS": "sometimes",
        }):
            with self.assertRaises(AssistantError):
                Settings.from_env()

    def test_settings_representation_does_not_include_secrets(self):
        settings = replace(SETTINGS, api_key="private-api-key", password="private-db-password")
        self.assertNotIn("private-api-key", repr(settings))
        self.assertNotIn("private-db-password", repr(settings))


class QueryValidationTests(unittest.TestCase):
    def test_cross_database_join(self):
        query = validate_query(
            "SELECT COUNT(*) FROM sales.orders a JOIN archive.orders b "
            "ON a.customer_id = b.customer_id",
            SCHEMA,
        )
        self.assertIn("sales.orders", query)
        self.assertIn("archive.orders", query)
        self.assertTrue(query.endswith(f"LIMIT {MAX_ROWS + 1}"))

    def test_cte_subquery_and_union(self):
        for query in (
            "WITH recent AS (SELECT customer_id FROM sales.orders) SELECT COUNT(*) FROM recent",
            "SELECT * FROM (SELECT customer_id FROM sales.orders) AS recent",
            "SELECT customer_id FROM sales.orders UNION ALL SELECT customer_id FROM archive.orders",
            "WITH orders AS (SELECT customer_id FROM sales.orders) SELECT * FROM orders",
            "SELECT 'sales' AS database_name UNION ALL SELECT 'archive'",
        ):
            with self.subTest(query=query):
                self.assertIn("LIMIT", validate_query(query, SCHEMA))

    def test_common_analytics_functions(self):
        for expression in (
            "COUNT(*)",
            "SUM(CASE WHEN customer_id > 1 THEN 1 ELSE 0 END)",
            "COALESCE(customer_id, 0)",
            "ROW_NUMBER() OVER (ORDER BY customer_id)",
            "DATE_FORMAT(CURRENT_DATE(), '%Y-%m')",
            "DATE_SUB(CURDATE(), INTERVAL 30 DAY)",
            "ROUND(AVG(customer_id), 2)",
        ):
            with self.subTest(expression=expression):
                validate_query(f"SELECT {expression} FROM sales.orders", SCHEMA)

    def test_explicit_small_limit_preserved_and_large_limit_capped(self):
        for requested, expected in ((0, 0), (5, 5), (200, 200), (9999, 201)):
            with self.subTest(requested=requested):
                query = validate_query(f"SELECT * FROM sales.orders LIMIT {requested}", SCHEMA)
                tree = sqlglot.parse_one(query, read="mysql")
                self.assertEqual(int(tree.args["limit"].expression.this), expected)

    def test_writes_system_access_functions_and_multiple_statements_rejected(self):
        rejected = (
            "DELETE FROM sales.orders",
            "UPDATE sales.orders SET customer_id = 1",
            "DROP DATABASE sales",
            "INSERT INTO sales.orders SELECT * FROM archive.orders",
            "SELECT 1; DELETE FROM sales.orders",
            "SELECT * FROM mysql.user",
            "SELECT * FROM information_schema.tables",
            "SELECT * FROM orders",
            "SELECT * FROM missing.orders",
            "SELECT * FROM sales.missing",
            "SELECT * FROM sales.orders FOR UPDATE",
            "SELECT * FROM sales.orders INTO OUTFILE '/tmp/export'",
            "SELECT * FROM sales.orders INTO DUMPFILE '/tmp/export'",
            "SELECT SLEEP(10)",
            "SELECT BENCHMARK(10000000, 1)",
            "SELECT LOAD_FILE('/etc/passwd')",
            "SELECT GET_LOCK('example', 10)",
            "SELECT my_custom_function(1)",
            "SELECT sales.my_custom_function(1)",
            "SELECT @@version",
            "SELECT @secret",
            "SELECT @x := 1",
            "SELECT /*+ MAX_EXECUTION_TIME(0) */ * FROM sales.orders",
            "WITH RECURSIVE n AS (SELECT 1 UNION ALL SELECT 1 FROM n) SELECT * FROM n",
            "SELECT * FROM sales.orders LIMIT @n",
            "WITH hidden AS (SELECT * FROM mysql.user) SELECT * FROM hidden",
            "SELECT * FROM sales.orders WHERE customer_id IN (SELECT User FROM mysql.user)",
            "",
        )
        for query in rejected:
            with self.subTest(query=query):
                with self.assertRaises(QueryRejected):
                    validate_query(query, SCHEMA)

    def test_executable_comments_do_not_reach_mysql(self):
        query = validate_query("SELECT customer_id FROM sales.orders /*!50000 FOR UPDATE */", SCHEMA)
        self.assertNotIn("/*", query)
        self.assertNotIn("FOR UPDATE", query)


class AnswerTests(unittest.TestCase):
    @patch("sql_assistant.AzureOpenAI")
    def test_general_question_routing_validates_response_and_keeps_database_questions(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(side_effect=[
            {"kind": "general", "answer": "2 + 2 = 4."},
            {"kind": "database", "answer": ""},
            {"kind": "invalid"},
        ])
        self.assertEqual(assistant.general_answer("What is 2 + 2?", []), "2 + 2 = 4.")
        self.assertIsNone(assistant.general_answer("Count employees", []))
        with self.assertRaises(AssistantError):
            assistant.general_answer("Hello", [])

    @patch("sql_assistant.AzureOpenAI")
    def test_no_connection_reply_is_routed_to_the_connected_database(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={
            "kind": "general",
            "answer": "No — I don't have a live connection to your workbench and cannot run queries there.",
        })
        self.assertIsNone(assistant.general_answer("Run the sales query", []))

    @patch("sql_assistant.AzureOpenAI")
    def test_sql_review_does_not_infer_salary_period_or_data_quality(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={
            "answer": (
                "The query is syntactically valid. `monthly_salary` is only an alias; "
                "the query does not show whether the stored salary is monthly or annual."
            ),
        })

        answer = assistant.review_sql(
            "SELECT name AS employee_name, salary AS monthly_salary "
            "FROM employees_messy;"
        )

        self.assertIn("syntactically valid", answer)
        prompt = assistant.complete.call_args.args[0][0]["content"]
        self.assertIn("identify a concrete issue only when the SQL", prompt)
        self.assertIn("An alias only renames an output", prompt)
        self.assertIn("Do not infer whitespace, storage type", prompt)
        self.assertIn("Do not recommend TRIM, CAST, REPLACE", prompt)

    @patch("sql_assistant.fetch_quotes")
    @patch("sql_assistant.AzureOpenAI")
    def test_live_market_question_uses_fetched_quotes(self, client, fetch_quotes):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(side_effect=[
            {"kind": "general", "answer": "", "live_symbols": ["gc=f", "bad symbol"]},
            {"answer": "Gold is $4,056 (as of 04:01 UTC)."},
        ])
        fetch_quotes.return_value = [{"symbol": "GC=F", "price": 4056.4}]
        self.assertIn("4,056", assistant.general_answer("Gold price now?", []))
        fetch_quotes.assert_called_once_with(["GC=F"])
        fetch_quotes.return_value = []
        assistant.complete = MagicMock(return_value={"kind": "general", "answer": "", "live_symbols": ["GC=F"]})
        self.assertIn("couldn't retrieve live market data", assistant.general_answer("Gold price now?", []))

    def test_plain_answer_and_sql_leak_filter(self):
        self.assertEqual(plain_answer("There are 12 customers."), "There are 12 customers.")
        for value in (
            None,
            "",
            "SELECT * FROM sales.orders",
            "SELECT 1",
            "Here is the query: SELECT COUNT(*)",
            "```sql\nSELECT 1\n```",
        ):
            with self.subTest(value=value):
                with self.assertRaises(AssistantError):
                    plain_answer(value)

    @patch("sql_assistant.AzureOpenAI")
    def test_history_deletion_guidance_points_to_confirmation_control(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={
            "kind": "general", "answer": "Use Delete history under Recent chats, then confirm.",
        })
        self.assertIn("Delete history", assistant.general_answer("Can you delete analysis history?", []))
        prompt = assistant.complete.call_args.args[0][0]["content"]
        self.assertIn("Delete history button", prompt)
        self.assertIn("not database records", prompt)

    def test_result_preserves_numbers_dates_null_and_marks_truncation(self):
        payload = json.loads(
            QueryResult(["a", "b", "c", "d"], [[Decimal("1.20"), date(2025, 1, 1), None, 12]], False).for_model()
        )
        self.assertEqual(payload["rows"], [["1.20", "2025-01-01", None, 12]])
        self.assertFalse(payload["truncated"])
        payload = json.loads(QueryResult(["a"], [["x" * (MAX_CELL_CHARS + 1)]], False).for_model())
        self.assertEqual(len(payload["rows"][0][0]), MAX_CELL_CHARS)
        self.assertTrue(payload["truncated"])
        payload = json.loads(QueryResult(["a"], [["x" * 1000]] * MAX_ROWS, False).for_model())
        self.assertLessEqual(len(json.dumps(payload["rows"])), MAX_RESULT_CHARS)
        self.assertTrue(payload["truncated"])

    def test_binary_and_row_truncation_are_explicit(self):
        payload = json.loads(QueryResult(["blob"], [[b"private"]], False).for_model())
        self.assertEqual(payload["rows"], [["[binary value omitted]"]])
        self.assertTrue(payload["truncated"])
        self.assertTrue(json.loads(QueryResult(["a"], [[1]], True).for_model())["truncated"])

    @patch("sql_assistant.AzureOpenAI")
    def test_question_executes_backend_and_only_returns_answer(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(side_effect=[
            {"sql": "SELECT COUNT(*) FROM sales.orders", "message": ""},
            {"answer": "There are 12 orders."},
        ])
        assistant.execute = MagicMock(return_value=QueryResult(["count"], [[12]], False))
        history = [{"role": "user", "content": "Use the sales database."}]
        answer = assistant.answer("How many orders?", history, SCHEMA)
        self.assertEqual(answer, "There are 12 orders.")
        assistant.execute.assert_called_once_with("SELECT COUNT(*) FROM sales.orders", SCHEMA)
        planning_messages = assistant.complete.call_args_list[0].args[0]
        self.assertIn(history[0], planning_messages)
        summary_input = assistant.complete.call_args_list[1].args[0][-1]["content"]
        self.assertNotIn("SELECT", summary_input)

    @patch("sql_assistant.AzureOpenAI")
    def test_clarification_does_not_execute(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={"sql": None, "message": "Which date range should I use?"})
        assistant.execute = MagicMock()
        self.assertEqual(assistant.answer("Count recent orders", [], SCHEMA), "Which date range should I use?")
        assistant.execute.assert_not_called()

    def test_source_selection_questions_are_distinguished_from_business_details(self):
        for message in (
            "Which schema should I query for employees_messy?",
            "Which database should I query: sales or archive?",
            "Select a table to continue.",
            "Reply with one of those schema names or say both.",
            "Which of the data sources should I use?",
            "I don't find the table. Should I search all sources for employee records?",
            'Which column contains the person name "asha", and which column contains "maount"?',
            "Which field stores the salesperson?",
            "Tell me the column name for the location.",
        ):
            with self.subTest(message=message):
                self.assertTrue(asks_for_source_selection(message))
        for message in ("Which date range should I use?", "What counts as an active employee?", "No matching records were found."):
            self.assertFalse(asks_for_source_selection(message))

    @patch("sql_assistant.AzureOpenAI")
    def test_column_mapping_question_replans_using_schema_and_existing_answer(self, client):
        assistant = SQLAssistant(SETTINGS)
        sql = "SELECT COUNT(*) FROM sales.orders"
        result = QueryResult(["count"], [[12]], False)
        assistant.complete = MagicMock(side_effect=[
            {"sql": None, "message": 'Which column contains "asha" and which column contains "maount"?'},
            {"sql": sql},
        ])
        assistant.execute = MagicMock(return_value=result)
        history = [
            {"role": "user", "content": "How many sales did asha make in maount?"},
            {"role": "assistant", "content": "Should a sale be identified by type or amount?"},
        ]
        answer = assistant.query('"amount"', history, SCHEMA)
        self.assertEqual((answer.columns, answer.rows), (result.columns, result.rows))
        self.assertIn("COUNT(*)", answer.sql)
        assistant.execute.assert_called_once_with(sql, SCHEMA)
        retry = assistant.complete.call_args.args[0]
        self.assertIn({"role": "user", "content": '"amount"'}, retry)
        self.assertIn("column", retry[-1]["content"])
        self.assertIn("Do not treat a column name alone", retry[0]["content"])

    @patch("sql_assistant.AzureOpenAI")
    def test_repeated_column_question_fails_without_executing_guessed_query(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={
            "sql": None, "message": "Which column contains the person name?",
        })
        assistant.execute = MagicMock()
        with self.assertRaisesRegex(AssistantError, "couldn't resolve"):
            assistant.query("Sales for asha in maount", [], SCHEMA)
        self.assertEqual(assistant.complete.call_count, 2)
        assistant.execute.assert_not_called()

    @patch("sql_assistant.AzureOpenAI")
    def test_source_selection_is_replanned_without_asking_the_user(self, client):
        assistant = SQLAssistant(SETTINGS)
        sql = (
            "SELECT 'Source 1' AS source_table, COUNT(*) AS record_count FROM archive.orders "
            "UNION ALL SELECT 'Source 3', COUNT(*) FROM sales.orders ORDER BY source_table"
        )
        result = QueryResult(["source_table", "record_count"], [["Source 1", 12], ["Source 3", 15]], False)
        assistant.complete = MagicMock(side_effect=[
            {"sql": None, "message": "Which database should I query: archive or sales?"},
            {"sql": sql},
        ])
        assistant.execute = MagicMock(return_value=result)
        history = [{"role": "assistant", "content": "Choose the data source or the data source."}]
        answer = assistant.query("Count records in orders", history, SCHEMA)
        self.assertEqual((answer.columns, answer.rows), (result.columns, result.rows))
        self.assertTrue(answer.sql.startswith("SELECT"))
        assistant.execute.assert_called_once_with(sql, SCHEMA)
        self.assertEqual(assistant.complete.call_count, 2)
        prompt = assistant.complete.call_args.args[0][0]["content"]
        self.assertIn("query every matching instance", prompt)
        self.assertIn("never sum across sources", prompt)
        self.assertIn("Earlier assistant requests", prompt)
        self.assertEqual(source_labels(SCHEMA)[("sales", "orders")], "Source 3")

    @patch("sql_assistant.AzureOpenAI")
    def test_repeated_source_selection_is_a_safe_error_not_an_unusable_answer(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={"sql": None, "message": "Which schema should I query?"})
        assistant.execute = MagicMock()
        with self.assertRaisesRegex(AssistantError, "couldn't resolve"):
            assistant.query("Count orders", [], SCHEMA)
        self.assertEqual(assistant.complete.call_count, 2)
        assistant.execute.assert_not_called()

    @patch("sql_assistant.AzureOpenAI")
    def test_current_facts_prompt_discloses_no_web_access(self, client):
        assistant = SQLAssistant(SETTINGS)
        message = "I cannot verify current facts because live web search is not connected."
        assistant.complete = MagicMock(return_value={"sql": None, "message": message})
        assistant.execute = MagicMock()
        self.assertEqual(assistant.answer("Who is Canada's current prime minister?", [], SCHEMA), message)
        prompt = assistant.complete.call_args.args[0][0]["content"]
        self.assertIn("no web search, browser, or live external-data tools", prompt)
        self.assertIn("even if the user asks for general knowledge", prompt)
        self.assertIn("Never invent a knowledge cutoff", prompt)
        assistant.execute.assert_not_called()

    @patch("sql_assistant.AzureOpenAI")
    def test_clarification_follow_up_preserves_answered_choice(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={"sql": "SELECT COUNT(*) FROM sales.orders"})
        assistant.execute = MagicMock(return_value=QueryResult(["count"], [[12]], False))
        history = [
            {"role": "user", "content": "Count the orders"},
            {"role": "assistant", "content": "Which database do you mean?"},
            {"role": "user", "content": "Use sales."},
        ]
        self.assertIsInstance(assistant.query("Yes, sales please.", history, SCHEMA), QueryResult)
        messages = assistant.complete.call_args.args[0]
        for turn in history:
            self.assertIn(turn, messages)
        self.assertIn("Do not repeat an answered question", messages[0]["content"])
        self.assertIn("Do not ask the user to confirm an unavailable capability", messages[0]["content"])
        assistant.complete.assert_called_once()
        assistant.execute.assert_called_once_with("SELECT COUNT(*) FROM sales.orders", SCHEMA)

    @patch("sql_assistant.AzureOpenAI")
    def test_person_lookup_prompt_searches_sources_without_table_confirmation(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={
            "sql": "SELECT 'sales.customers' AS source_table, first_name FROM sales.customers ORDER BY first_name",
        })
        assistant.execute = MagicMock(return_value=QueryResult(
            ["source_table", "first_name"], [["sales.customers", "Aditya"]], False,
        ))
        result = assistant.query('Find full details for " Aditya Choudhury "', [], SCHEMA)
        self.assertIsInstance(result, QueryResult)
        prompt = assistant.complete.call_args.args[0][0]["content"]
        self.assertIn("do not ask which table", prompt)
        self.assertIn("Do not add physical database, schema, table, or column names to selected result labels", prompt)
        self.assertIn("never merge people by name alone", prompt)
        assistant.execute.assert_called_once()

    def test_boolean_name_filters_pass_without_allowing_unsafe_functions(self):
        sql = (
            "SELECT first_name FROM sales.customers "
            "WHERE (LOWER(TRIM(first_name)) = 'aditya' AND 1 = 1) OR first_name = 'Aditya Choudhury' "
            "ORDER BY first_name"
        )
        validate_query(sql, SCHEMA)
        with self.assertRaises(QueryRejected):
            validate_query(
                "SELECT first_name FROM sales.customers WHERE first_name = 'Aditya' OR SLEEP(1) = 0",
                SCHEMA,
            )

    @patch("sql_assistant.AzureOpenAI")
    def test_invalid_query_is_repaired_once(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(side_effect=[
            {"sql": "SELECT * FROM orders"},
            {"sql": "SELECT * FROM sales.orders"},
            {"answer": "No matching records were found."},
        ])
        assistant.execute = MagicMock(side_effect=[
            QueryRejected("Use qualified names"),
            QueryResult(["id"], [], False),
        ])
        self.assertEqual(assistant.answer("Find orders", [], SCHEMA), "No matching records were found.")
        self.assertEqual(assistant.execute.call_count, 2)

    @patch("sql_assistant.AzureOpenAI")
    def test_database_errors_are_not_exposed(self, client):
        assistant = SQLAssistant(SETTINGS)
        assistant.complete = MagicMock(return_value={"sql": "SELECT * FROM sales.orders"})
        assistant.execute = MagicMock(side_effect=pymysql.OperationalError(1045, "secret hostname/password"))
        with self.assertRaises(AssistantError) as caught:
            assistant.answer("Find orders", [], SCHEMA)
        self.assertNotIn("secret", str(caught.exception))
        self.assertNotIn("secret hostname/password", str(assistant.complete.call_args_list))
        self.assertIn("rejected the login", str(caught.exception))

    @patch("sql_assistant.AzureOpenAI")
    def test_discovery_reports_safe_actionable_database_errors(self, client):
        cases = (
            (1045, None, "rejected the login"),
            (1142, None, "denied access"),
            (2003, PermissionError(errno.EPERM, "secret network details"), "access to MySQL was blocked"),
            (2003, FileNotFoundError(errno.ENOENT, "secret socket path"), "socket was not found"),
            (2003, ConnectionRefusedError(errno.ECONNREFUSED, "secret host"), "not accepting connections"),
            (2003, TimeoutError("secret host"), "timed out"),
            (2003, socket.gaierror(socket.EAI_NONAME, "secret host"), "hostname could not be resolved"),
            (2003, ssl.SSLCertVerificationError(1, "secret certificate details"), "certificate could not be verified"),
            (2003, ssl.SSLError(1, "secret TLS details"), "secure MySQL connection failed"),
            (2003, None, "couldn't reach MySQL"),
            (2013, None, "connection was interrupted"),
            (2026, None, "secure MySQL connection failed"),
            (9999, None, "could not complete the request"),
        )
        for code, cause, expected in cases:
            with self.subTest(code=code, expected=expected):
                assistant = SQLAssistant(SETTINGS)
                error = pymysql.OperationalError(code, "secret host/user/password")
                error.__cause__ = cause
                assistant.connect = MagicMock(side_effect=error)
                with self.assertLogs("sql_assistant", level="ERROR") as logs:
                    with self.assertRaises(AssistantError) as caught:
                        assistant.discover_schema()
                self.assertIn(expected, str(caught.exception))
                self.assertIn(f"code={code}", logs.output[0])
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("secret", "\n".join(logs.output))
                self.assertIs(caught.exception.__cause__, error)

    @patch("sql_assistant.AzureOpenAI")
    def test_discovery_preserves_implicit_network_exception_diagnostics(self, client):
        assistant = SQLAssistant(SETTINGS)
        error = pymysql.OperationalError(2003, "secret details")
        error.__context__ = PermissionError(errno.EPERM, "secret details")
        assistant.connect = MagicMock(side_effect=error)
        with self.assertLogs("sql_assistant", level="ERROR") as logs:
            with self.assertRaisesRegex(AssistantError, "access to MySQL was blocked"):
                assistant.discover_schema()
        self.assertIn(f"network_errno={errno.EPERM}", logs.output[0])
        self.assertNotIn("secret", "\n".join(logs.output))

    @patch("sql_assistant.AzureOpenAI")
    @patch("sql_assistant.pymysql.connect")
    def test_connect_uses_configured_socket_and_preserves_tcp_default(self, connect, client):
        for socket_path in ("", "/tmp/test-mysql.sock"):
            with self.subTest(socket_path=socket_path):
                assistant = SQLAssistant(replace(SETTINGS, unix_socket=socket_path))
                assistant.connect()
                self.assertEqual(connect.call_args.kwargs["unix_socket"], socket_path or None)
                self.assertIsNone(connect.call_args.kwargs["ssl"])
                self.assertEqual(connect.call_args.kwargs["user"], SETTINGS.user)
                self.assertEqual(connect.call_args.kwargs["password"], SETTINGS.password)
                self.assertEqual(connect.call_args.kwargs["host"], SETTINGS.host)
                self.assertEqual(connect.call_args.kwargs["port"], SETTINGS.port)

    @patch("sql_assistant.AzureOpenAI")
    @patch("sql_assistant.pymysql.connect")
    @patch("sql_assistant.ssl.create_default_context")
    def test_connect_enforces_verified_tls_when_configured(self, create_context, connect, client):
        context = object()
        create_context.return_value = context
        assistant = SQLAssistant(replace(SETTINGS, require_tls=True, ssl_ca="/tmp/mysql-ca.pem"))
        assistant.connect()
        create_context.assert_called_once_with(cafile="/tmp/mysql-ca.pem")
        self.assertIs(connect.call_args.kwargs["ssl"], context)

    @patch("sql_assistant.AzureOpenAI")
    @patch("sql_assistant.pymysql.connect")
    def test_unavailable_socket_does_not_silently_fall_back_to_tcp(self, connect, client):
        error = pymysql.OperationalError(2003, "secret connection details")
        error.__cause__ = FileNotFoundError(errno.ENOENT, "secret socket path")
        connect.side_effect = error
        assistant = SQLAssistant(replace(SETTINGS, unix_socket="/tmp/missing-mysql.sock"))
        with self.assertLogs("sql_assistant", level="ERROR"):
            with self.assertRaisesRegex(AssistantError, "socket was not found"):
                assistant.discover_schema()
        connect.assert_called_once()

    @patch("sql_assistant.AzureOpenAI")
    def test_execute_starts_read_only_transaction_and_rolls_back(self, client):
        assistant = SQLAssistant(SETTINGS)
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.description = [("count",)]
        cursor.fetchmany.return_value = [(1,)] * (MAX_ROWS + 1)
        assistant.connect = MagicMock(return_value=connection)
        result = assistant.execute("SELECT COUNT(*) FROM sales.orders", SCHEMA)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertEqual(statements[0], "SET SESSION MAX_EXECUTION_TIME = 10000")
        self.assertEqual(statements[1], "START TRANSACTION READ ONLY")
        self.assertEqual(len(result.rows), MAX_ROWS)
        self.assertTrue(result.truncated)
        connection.rollback.assert_called_once()

    @patch("sql_assistant.AzureOpenAI")
    def test_failed_execution_also_rolls_back(self, client):
        assistant = SQLAssistant(SETTINGS)
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, None, pymysql.OperationalError("failure")]
        assistant.connect = MagicMock(return_value=connection)
        with self.assertRaises(pymysql.OperationalError):
            assistant.execute("SELECT * FROM sales.orders", SCHEMA)
        connection.rollback.assert_called_once()

    @patch("sql_assistant.AzureOpenAI")
    def test_discovers_every_accessible_database(self, client):
        assistant = SQLAssistant(SETTINGS)
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [
            [
                ("sales", "orders", "customer_id", "int", ""),
                ("sales", "customers", "id", "int", "PRI"),
                ("archive", "orders", "customer_id", "int", ""),
            ],
            [("sales", "orders", "customer_id", "sales", "customers", "id")],
        ]
        assistant.connect = MagicMock(return_value=connection)
        schema = assistant.discover_schema()
        self.assertEqual(set(schema), {"sales", "archive"})
        self.assertEqual(schema["sales"]["orders"][0]["references"], "sales.customers.id")


if __name__ == "__main__":
    unittest.main()
