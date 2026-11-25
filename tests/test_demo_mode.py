import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app import create_app
from analysis_reports import analyze
from sql_assistant import (
    AssistantError,
    DemoSQLAssistant,
    QueryRejected,
    Settings,
)


SETTINGS = Settings(
    "https://example.openai.azure.com",
    "test-key",
    "2024-10-21",
    "test-deployment",
    "",
    3306,
    "",
    "",
)


class DemoSQLAssistantTests(unittest.TestCase):
    def test_seeded_demo_schema_and_aggregates_are_synthetic_and_queryable(self):
        with tempfile.TemporaryDirectory() as directory:
            assistant = DemoSQLAssistant(SETTINGS, Path(directory) / "demo.sqlite3")
            schema = assistant.discover_schema()

            self.assertEqual(
                set(schema["demo"]),
                {
                    "batch_releases",
                    "quality_deviations",
                    "regulatory_submissions",
                },
            )
            result = assistant.execute(
                "SELECT product, COUNT(*) AS deviation_count "
                "FROM demo.quality_deviations GROUP BY product ORDER BY deviation_count DESC",
                schema,
            )
            self.assertEqual(sum(row[1] for row in result.rows), 10)
            self.assertEqual(len(result.rows), 3)

    def test_public_demo_has_no_employee_table_or_real_employee_data_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            assistant = DemoSQLAssistant(SETTINGS, Path(directory) / "demo.sqlite3")
            schema = assistant.discover_schema()
            assistant.complete = MagicMock()

            general_answer = assistant.general_answer(
                "How many employees are in employees_messy?", []
            )
            query_answer = assistant.query(
                "How many employees are in employees_messy?", [], schema
            )
            report_answer = analyze(
                assistant, "How many employees are in employees_messy?", [], schema
            )

        self.assertNotIn("employees_messy", schema["demo"])
        self.assertIn("not connected to your Workbench", general_answer)
        self.assertIn("not connected to your Workbench", query_answer)
        self.assertIn("not connected to your Workbench", report_answer)
        self.assertNotIn("8", report_answer)
        assistant.complete.assert_not_called()

    def test_existing_synthetic_demo_removes_previous_employee_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "demo.sqlite3"
            DemoSQLAssistant(SETTINGS, database)
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "CREATE TABLE employees_messy (employee_id TEXT PRIMARY KEY)"
                )
                connection.execute(
                    "INSERT INTO employees_messy VALUES ('DEMO-EMP-001')"
                )

            assistant = DemoSQLAssistant(SETTINGS, database)
            schema = assistant.discover_schema()

            self.assertNotIn("employees_messy", schema["demo"])
            with sqlite3.connect(database) as connection:
                self.assertIsNone(connection.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'employees_messy'"
                ).fetchone())

    def test_queries_are_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            assistant = DemoSQLAssistant(SETTINGS, Path(directory) / "demo.sqlite3")
            with self.assertRaises(QueryRejected):
                assistant.execute("DELETE FROM demo.quality_deviations", assistant.discover_schema())

    def test_existing_unmarked_database_is_never_used_as_demo_data(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "existing.sqlite3"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE real_records (value TEXT)")
                connection.execute("INSERT INTO real_records VALUES ('private')")

            with self.assertRaises(AssistantError):
                DemoSQLAssistant(SETTINGS, database)

    def test_public_demo_scrubs_personal_data_before_azure_openai(self):
        with tempfile.TemporaryDirectory() as directory:
            assistant = DemoSQLAssistant(SETTINGS, Path(directory) / "demo.sqlite3")
            client = MagicMock()
            client.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
            )
            assistant._client = client
            assistant.complete([{
                "role": "user",
                "content": "Contact alice@example.com and api_key=secret-value",
            }])

        sent = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        self.assertNotIn("alice@example.com", sent)
        self.assertNotIn("secret-value", sent)
        self.assertIn("[private]", sent)

    def test_demo_settings_do_not_require_mysql_credentials(self):
        with patch("sql_assistant.read_config", return_value={
            "AZURE_OPENAI_ENDPOINT": SETTINGS.endpoint,
            "AZURE_OPENAI_API_KEY": SETTINGS.api_key,
            "AZURE_OPENAI_API_VERSION": SETTINGS.api_version,
            "AZURE_OPENAI_DEPLOYMENT_MINI": SETTINGS.deployment,
        }):
            settings = Settings.from_env(require_database=False)

        self.assertEqual(settings.host, "")
        self.assertEqual(settings.user, "")
        self.assertEqual(settings.password, "")


class DemoPageTests(unittest.TestCase):
    def test_public_demo_has_visible_synthetic_data_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({
                "TESTING": True,
                "DEMO_MODE": True,
                "STORE_PATH": str(Path(directory) / "sessions.sqlite3"),
            })

            response = app.test_client().get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Public demo", response.data)
        self.assertIn(b"synthetic pharmaceutical data only", response.data)
        self.assertIn(b"not connected to your Workbench", response.data)
        self.assertNotIn(b"Credential masking is not full anonymization", response.data)
        self.assertNotIn(b"may be sent for processing", response.data)


if __name__ == "__main__":
    unittest.main()
