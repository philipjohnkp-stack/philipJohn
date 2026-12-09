import json
import tempfile
import time
import unittest
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from openpyxl import Workbook

import desktop_files as desktop
from analysis_reports import analyze
from app import create_app
from excel_assistant import CombinedAssistant
from forecasting import forecast_check, trend_forecast, trend_sentence
from sql_assistant import AssistantError, QueryRejected, QueryResult, Settings, SQLAssistant

SETTINGS = Settings("", "", "", "", "", 3306, "", "")


class TrendTests(unittest.TestCase):
    def chart(self, labels, values, kind="line"):
        return {"kind": kind, "title": "Trend", "labels": labels, "values": values, "note": ""}

    def test_monthly_trend_projects_next_months(self):
        trend = trend_forecast(self.chart(["2024-10", "2024-11", "2024-12", "2025-01", "2025-02", "2025-03"],
                                          [100, 110, 120, 130, 140, 150]))
        self.assertEqual(trend["direction"], "rising")
        self.assertEqual(trend["slope_per_period"], 10)
        self.assertEqual(trend["r_squared"], 1.0)
        self.assertEqual(trend["change_percent"], 50.0)
        self.assertEqual(trend["forecast"], [
            {"label": "2025-04", "value": 160}, {"label": "2025-05", "value": 170}, {"label": "2025-06", "value": 180},
        ])
        self.assertEqual(forecast_check(trend)["status"], "pass")
        self.assertIn("not a guarantee", trend_sentence(trend))

    def test_year_quarter_date_and_unknown_labels(self):
        cases = {
            ("2021", "2022", "2023", "2024"): "2025",
            ("2024-Q2", "2024-Q3", "2024-Q4", "2025-Q1"): "2025-Q2",
            ("2025-01-01", "2025-01-08", "2025-01-15", "2025-01-22"): "2025-01-29",
            ("A", "B", "C", "D"): "Next period 1",
        }
        for labels, expected in cases.items():
            with self.subTest(labels=labels):
                self.assertEqual(trend_forecast(self.chart(list(labels), [5, 3, 6, 4]))["forecast"][0]["label"], expected)

    def test_unusable_series_have_no_forecast_and_noisy_fits_warn(self):
        self.assertIsNone(trend_forecast(None))
        self.assertIsNone(trend_forecast(self.chart(["2024", "2025"], [1, 2])))
        self.assertIsNone(trend_forecast(self.chart(["2024", "2025", "2026", "2027"], [1, 2, 3, 4], kind="bar")))
        self.assertIsNone(trend_forecast(self.chart(["2027", "2026", "2025", "2024"], [1, 2, 3, 4])))
        noisy = trend_forecast(self.chart(["2021", "2022", "2023", "2024"], [10, 2, 9, 3]))
        self.assertEqual(forecast_check(noisy)["status"], "warn")

    def test_analyze_adds_trend_after_accuracy_check(self):
        assistant = MagicMock(spec=SQLAssistant)
        assistant.query.return_value = QueryResult(
            ["month", "revenue"], [["2025-01", 100], ["2025-02", 120], ["2025-03", 140], ["2025-04", 160],
                                   ["2025-05", 180], ["2025-06", 200]], False, sql="SELECT 1", elapsed_ms=3,
        )
        assistant.complete.return_value = {"title": "Revenue", "summary": "Revenue rose from 100 to 200.",
                                           "findings": [], "actions": [], "limitations": []}
        report = analyze(assistant, "Monthly revenue trend", [], {"sales": {"orders": []}})
        tests = {test["key"]: test for test in report["validation"]["tests"]}
        self.assertEqual(tests["summary"]["status"], "pass")
        self.assertEqual(tests["forecast"]["status"], "pass")
        self.assertEqual(report["trend"]["forecast"][0], {"label": "2025-07", "value": 220})
        self.assertTrue(report["findings"][-1].startswith("Trend: rising"))


class FakeCursor:
    def __init__(self, tables):
        self.tables, self.rows, self.statements = tables, [], []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql):
        self.statements.append(sql)
        self.rows = next((rows for (db, table), rows in self.tables.items() if f"`{db}`.`{table}`" in sql), [])

    def fetchall(self):
        return self.rows


class FakeDatabase(SQLAssistant):
    def __init__(self, tables, schema):
        self.tables, self.schema_value, self.cursor = tables, schema, FakeCursor(tables)

    def discover_schema(self):
        return self.schema_value

    def connect(self):
        database = self

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def cursor(self):
                return database.cursor

            def rollback(self):
                pass

        return Connection()

    def close(self):
        pass


class CombinedTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        book = Workbook()
        sheet = book.active
        sheet.title = "Bonus"
        sheet.append(["emp_id", "bonus"])
        sheet.append([1, 300])
        sheet.append([2, 150])
        book.save(self.folder / "bonus.xlsx")
        self.database = FakeDatabase(
            {("co-pilot employees", "staff"): [(1, "Ana", Decimal("5000.50")), (2, "Ben", Decimal("4000"))]},
            {"co-pilot employees": {"staff": [
                {"name": "emp_id", "type": "int", "key": "PRI"}, {"name": "name", "type": "varchar", "key": ""},
                {"name": "salary", "type": "decimal", "key": ""},
            ]}},
        )
        self.assistant = CombinedAssistant(SETTINGS, {"filename": "bonus.xlsx", "sheet": "Bonus"}, self.database, folder=self.folder)
        self.addCleanup(self.assistant.close)

    def test_one_query_joins_worksheet_and_database_copy(self):
        schema = self.assistant.discover_schema()
        self.assertEqual(sorted(schema), ["co-pilot employees", "excel"])
        self.assertIn("START TRANSACTION READ ONLY", self.database.cursor.statements)
        result = self.assistant.timed_execute(
            "SELECT s.`name`, s.`salary` + b.`bonus` AS total FROM `co-pilot employees`.`staff` s "
            "JOIN `excel`.`records` b ON b.`emp_id` = s.`emp_id` ORDER BY total DESC", schema,
        )
        self.assertEqual(result.rows, [["Ana", 5300.5], ["Ben", 4150.0]])
        self.assertIsNone(self.assistant.local_query("How many records?", [], schema))
        for unsafe in ("DELETE FROM `excel`.`records`", "SELECT * FROM `co-pilot employees`.`sqlite_master`"):
            with self.assertRaises(QueryRejected):
                self.assistant.timed_execute(unsafe, schema)

    def test_oversized_tables_are_skipped_never_partially_loaded(self):
        with patch("excel_assistant.COMBINED_MAX_ROWS", 1):
            schema = self.assistant.discover_schema()
        self.assertEqual(sorted(schema), ["excel"])
        self.assertTrue(any("Not loaded" in warning and "staff" in warning for warning in self.assistant.warnings))


def workbook_bytes():
    book = Workbook()
    book.active.title = "Sales"
    book.active.append(["Region", "Amount"])
    book.active.append(["North", 25])
    data = BytesIO()
    book.save(data)
    return data.getvalue()


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "Reports" / "deep").mkdir(parents=True)
        (self.root / ".hidden").mkdir()
        (self.root / "Reports" / "sales.xlsx").write_bytes(workbook_bytes())
        (self.root / "Reports" / "deep" / "orders.csv").write_text("id,amount\n1,10\n2,20\n")
        (self.root / "records.json").write_text(json.dumps([{"id": 1, "city": "Pune"}, {"id": 2, "city": "Goa"}]))
        (self.root / "bank statement.csv").write_text("date,amount\n2024-01-01,5\n")
        (self.root / "notes.pdf").write_bytes(b"%PDF-1.4")
        (self.root / "photo.png").write_bytes(b"png")
        (self.root / ".hidden" / "secret.csv").write_text("a\n1\n")
        (self.root / "link.csv").symlink_to(self.root / "Reports" / "deep" / "orders.csv")
        self.store = Path(tempfile.mkdtemp())
        for module in ("app", "sql_assistant"):
            config = patch(f"{module}.read_config", return_value={})
            config.start()
            self.addCleanup(config.stop)
        self.app = create_app({
            "TESTING": True, "PRIVATE_APP": False, "LOCAL_APP": True, "ENABLE_EXCEL": True,
            "STORE_PATH": self.store / "s.sqlite3", "LOG_DIR": self.store / "logs",
            "LOCAL_DESKTOP_DIR": str(self.root), "STORY_UPLOAD_WAIT": 30,
        })
        self.client = self.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as session:
            self.headers = {"X-CSRF-Token": session["csrf"]}

    def post(self, path, body):
        return self.client.post(path, json=body, headers=self.headers)

    def test_scan_lists_data_files_only_and_flags_sensitive_names(self):
        result = desktop.scan(self.root)
        names = {item["name"]: item for item in result["files"]}
        self.assertEqual(set(names), {"sales.xlsx", "orders.csv", "records.json", "bank statement.csv", "notes.pdf"})
        self.assertTrue(names["bank statement.csv"]["sensitive"])
        self.assertEqual(names["notes.pdf"]["action"], "catalog")
        self.assertEqual(names["sales.xlsx"]["action"], "chat")
        self.assertEqual(names["orders.csv"]["path"], "Reports/deep/orders.csv")
        suggested = {item["id"] for item in result["files"] if item["name"] in {"bank statement.csv", "notes.pdf"}}
        self.assertFalse(suggested & set(result["suggestions"]))

    def test_nothing_is_read_before_permission_and_denial_is_remembered(self):
        state = self.client.get("/api/desktop").json
        self.assertIsNone(state["permission"])
        self.assertEqual(state["files"], [])
        self.assertEqual(self.post("/api/desktop/scan", {}).status_code, 403)
        self.assertEqual(self.post("/api/desktop/load", {"id": "x"}).status_code, 403)
        denied = self.post("/api/desktop/permission", {"allow": False}).json
        self.assertEqual((denied["permission"], denied["files"]), ("denied", []))
        self.assertEqual(self.client.get("/api/desktop").json["permission"], "denied")

    def test_load_workbook_csv_json_and_sensitive_confirmation(self):
        state = self.post("/api/desktop/permission", {"allow": True}).json
        files = {item["name"]: item for item in state["files"]}
        workbook = self.post("/api/desktop/load", {"id": files["sales.xlsx"]["id"]})
        self.assertEqual(workbook.status_code, 201, workbook.json)
        self.assertEqual(workbook.json["sources"][0]["label"], "sales / Sales")
        csv_file = self.post("/api/desktop/load", {"id": files["orders.csv"]["id"]})
        self.assertEqual(csv_file.status_code, 201, csv_file.json)
        self.assertEqual(csv_file.json["rows"], 2)
        records = self.post("/api/desktop/load", {"id": files["records.json"]["id"]})
        self.assertEqual(records.status_code, 201, records.json)
        self.assertEqual(records.json["columns"], 2)
        sensitive = files["bank statement.csv"]["id"]
        self.assertEqual(self.post("/api/desktop/load", {"id": sensitive}).status_code, 409)
        self.assertEqual(self.post("/api/desktop/load", {"id": sensitive, "confirm_sensitive": True}).status_code, 201)
        self.assertEqual(self.post("/api/desktop/load", {"id": files["notes.pdf"]["id"]}).status_code, 422)
        self.assertEqual(self.post("/api/desktop/load", {"id": "../../etc/passwd"}).status_code, 404)

    def test_desktop_endpoints_do_not_exist_outside_local_app(self):
        public = create_app({"TESTING": True, "STORE_PATH": self.store / "p.sqlite3", "LOG_DIR": self.store / "plogs"})
        self.assertEqual(public.test_client().get("/api/desktop").status_code, 404)


class ConnectionTestTests(unittest.TestCase):
    def setUp(self):
        self.store = Path(tempfile.mkdtemp())
        self.config = {"DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "sage_reader", "DB_PASSWORD": "not-shown"}
        for module in ("app", "sql_assistant"):
            config = patch(f"{module}.read_config", return_value=self.config)
            config.start()
            self.addCleanup(config.stop)
        self.app = create_app({
            "TESTING": True, "PRIVATE_APP": False, "LOCAL_APP": True, "LOCAL_DATABASE_ENABLED": True,
            "LOCAL_DB_NAMES": '["messy_employees"]', "STORE_PATH": self.store / "s.sqlite3", "LOG_DIR": self.store / "logs",
        })
        self.client = self.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as session:
            self.headers = {"X-CSRF-Token": session["csrf"]}

    def test_success_failure_retry_and_missing_credentials_never_expose_secrets(self):
        with patch("app.ScopedSQLAssistant") as factory:
            factory.return_value.discover_schema.return_value = {"messy_employees": {"a": [], "b": []}}
            ok = self.client.post("/api/database/test", json={}, headers=self.headers).json
        self.assertEqual((ok["ok"], ok["tables"], ok["read_only"]), (True, 2, True))
        import pymysql
        transient = AssistantError("MySQL is not accepting connections.")
        transient.__cause__ = pymysql.OperationalError(2003, "refused")
        with patch("app.ScopedSQLAssistant") as factory, patch("app.time.sleep"):
            factory.return_value.discover_schema.side_effect = [transient, {"messy_employees": {"a": []}}]
            retried = self.client.post("/api/database/test", json={}, headers=self.headers).json
        self.assertEqual((retried["ok"], retried["attempts"]), (True, 2))
        with patch("app.ScopedSQLAssistant") as factory, patch("app.time.sleep"):
            factory.return_value.discover_schema.side_effect = transient
            failed = self.client.post("/api/database/test", json={}, headers=self.headers).json
        self.assertFalse(failed["ok"])
        self.assertIn("Start MySQL", failed["fix"])
        self.assertEqual(self.client.get("/api/workspace").json["database"]["ok"], False)
        self.config.pop("DB_PASSWORD")
        missing = self.client.post("/api/database/test", json={}, headers=self.headers).json
        self.assertFalse(missing["ok"])
        self.assertIn("DB_PASSWORD", missing["fix"])
        self.assertNotIn("not-shown", json.dumps([ok, retried, failed, missing]))


if __name__ == "__main__":
    unittest.main()
