import hashlib
import hmac
import json
import smtplib
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from pypdf import PdfReader

from analysis_reports import analyze, answer_document, build_pdf, chart_svg, hide_database_identifiers, pdf_document, profile_data
from app import create_app
from mailer import DeliveryUncertain, email_ready, send_report, validate_recipient
from privacy import MASK, redact_rows, redact_text, protect_text
from sql_assistant import AssistantError, QueryResult
from storage import ConversationDeletedError
from test_assistant import SCHEMA, SETTINGS


MODEL_REPORT = {
    "title": "Department review", "summary": "Sales have the larger returned total.",
    "findings": ["Sales total is 120."], "actions": ["Review department performance."],
    "limitations": ["No comparison period is available."],
}


def document():
    assistant = MagicMock()
    assistant.query.return_value = QueryResult(["department", "total"], [["Sales", 120], ["Support", 80]], False)
    assistant.complete.return_value = MODEL_REPORT
    return analyze(assistant, "Compare departments", [], SCHEMA)


class PrivacyTests(unittest.TestCase):
    def test_restored_table_values_keep_only_credentials_private(self):
        rows, _, _ = redact_rows(
            "SELECT name, email, api_key AS value FROM sales.customers",
            ["name", "email", "value"], [["Alice Example", "alice@example.com", "secret-value"]],
            credential_only=True,
        )
        self.assertEqual(rows, [["Alice Example", "alice@example.com", MASK]])
        self.assertEqual(protect_text("Find alice@example.com"), "Find alice@example.com")
        self.assertNotIn("secret-value", protect_text("api_key=secret-value"))

    def test_aliases_and_free_text_are_masked(self):
        rows, columns, count = redact_rows(
            "SELECT first_name AS label, email, notes, salary FROM sales.customers",
            ["label", "email", "notes", "salary"],
            [["Alice Example", "alice@example.com", "Call Alice Example at 212-555-0199", 100]],
        )
        self.assertEqual(rows[0][:2], [MASK, MASK])
        self.assertNotIn("Alice", rows[0][2])
        self.assertNotIn("212", rows[0][2])
        self.assertEqual(rows[0][3], 100)
        self.assertEqual(set(columns), {"label", "email"})
        self.assertEqual(count, 3)

    def test_cte_and_union_alias_lineage(self):
        for sql in (
            "WITH c AS (SELECT email AS value FROM sales.customers) SELECT value AS label FROM c",
            "SELECT department_name AS label FROM sales.customers UNION ALL SELECT first_name FROM sales.customers",
        ):
            rows, _, _ = redact_rows(sql, ["label"], [["Alice Example"]])
            self.assertEqual(rows, [[MASK]])

    def test_counts_and_business_dimensions_remain_usable(self):
        rows, _, _ = redact_rows(
            "SELECT department_name, COUNT(customer_id) AS total FROM sales.customers GROUP BY department_name",
            ["department_name", "total"], [["Sales", 12]],
        )
        self.assertEqual(rows, [["Sales", 12]])

    def test_json_identifier_extraction_is_masked(self):
        rows, _, _ = redact_rows(
            "SELECT JSON_EXTRACT(payload, '$.first_name') AS label FROM sales.customers",
            ["label"], [["Alice"]],
        )
        self.assertEqual(rows, [[MASK]])

    def test_recognized_text_identifiers_are_masked(self):
        text = redact_text("Email alice@example.com, phone 212-555-0199, card 4111-1111-1111-1111; salary for Alice Example")
        for value in ("alice@example.com", "212-555-0199", "4111", "Alice Example"):
            self.assertNotIn(value, text)


class ReportTests(unittest.TestCase):
    def test_hidden_sources_remain_distinct_without_exposing_physical_names(self):
        schema = {"archive": {"employees_messy": []}, "current": {"employees_messy": []}}
        labels = hide_database_identifiers(
            ["archive.employees_messy", "`current`.`employees_messy`"], schema
        )
        self.assertEqual(labels, ["Source 1", "Source 2"])
        self.assertEqual(hide_database_identifiers(labels, schema), labels)

    def test_database_and_table_identifiers_are_hidden_from_report_content(self):
        schema = {
            "district": {"employees": [], "employee_list1": []},
            "school": {"admissions": [], "categories": []},
        }
        content = {
            "summary": "Employees in district review admissions and categories.",
            "chart": {"title": "admissions by employee_list1", "labels": ["district"]},
            "data": {"columns": ["employees"], "rows": [["school.admissions"]]},
        }
        hidden = json.dumps(hide_database_identifiers(content, schema)).lower()
        for name in ("district", "school", "employees", "employee_list1", "admissions", "categories"):
            self.assertNotIn(name, hidden)

    def test_simple_counts_omit_repetitive_sections_without_summing_sources(self):
        for values, expected in (
            ([895, 895], "Count: 895 in each matching source (not added together)."),
            ([895, 900], "a.employees: 895\nb.employees: 900"),
        ):
            with self.subTest(values=values):
                assistant = MagicMock()
                assistant.query.return_value = QueryResult(
                    ["source_table", "employee_count"],
                    [["source_a.employees", values[0]], ["source_b.employees", values[1]]], False,
                )
                assistant.complete.return_value = MODEL_REPORT
                schema = {"source_a": {"employees": []}, "source_b": {"employees": []}}
                report = analyze(assistant, "How many employees?", [], schema)
                if values[0] == values[1]:
                    self.assertEqual(report["summary"], expected)
                else:
                    self.assertNotIn("source_a", report["summary"])
                    self.assertNotIn("source_b", report["summary"])
                    self.assertNotIn("employees", report["summary"])
                for key in ("findings", "actions", "limitations"):
                    self.assertEqual(report[key], [])
                assistant.complete.assert_not_called()

    def test_count_fast_path_keeps_truncation_warning_and_pdf_data(self):
        assistant = MagicMock()
        assistant.query.return_value = QueryResult(["employee_count"], [[895]], True)
        report = analyze(assistant, "Count employees", [], SCHEMA)
        assistant.complete.assert_not_called()
        self.assertEqual(report["summary"], "Count: 895.")
        self.assertEqual(report["data"]["rows"], [[895]])
        self.assertTrue(report["limitations"])
        self.assertTrue(build_pdf(report).startswith(b"%PDF"))

    def test_detailed_count_analysis_still_uses_model(self):
        assistant = MagicMock()
        assistant.query.return_value = QueryResult(["employee_count"], [[895]], False)
        assistant.complete.return_value = MODEL_REPORT
        report = analyze(assistant, "Analyze the employee count", [], SCHEMA)
        assistant.complete.assert_called_once()
        self.assertEqual(report["summary"], "the data source have the larger returned total.")
        self.assertNotIn("sales", report["summary"].lower())

    def test_pdf_uppercase_title_and_section_headings_use_champagne_gold(self):
        pdf = PdfReader(BytesIO(build_pdf(document())))
        headings = []
        def collect(text, cm, tm, font, size):
            if text.strip() in {"DEPARTMENT REVIEW", "Findings", "Suggested business actions", "Limitations"}:
                headings.append(text.strip())
        for page in pdf.pages:
            page.extract_text(visitor_text=collect)
        self.assertIn("DEPARTMENT REVIEW", headings)
        self.assertNotIn("Returned data", headings)
        self.assertEqual(pdf.metadata.title, "DEPARTMENT REVIEW")
        self.assertIn("Findings", headings)
        content = b"".join(page.get_contents().get_data() for page in pdf.pages)
        self.assertIn(b".780392 .643137 .415686 rg", content)

    def test_pdf_hides_table_names_in_titles(self):
        report = document()
        title = "Count of names appearing in multiple departments (employees_messy)"
        schema = {"archive": {"employees_messy": []}}
        report["title"] = hide_database_identifiers(title, schema)
        pdf = PdfReader(BytesIO(build_pdf(report)))
        text = " ".join(page.extract_text() for page in pdf.pages)
        self.assertIn("COUNT OF NAMES", text)
        self.assertNotIn("EMPLOYEES_MESSY", text)
        self.assertNotIn("employees_messy", report["title"])

    def test_pdf_chart_choices_do_not_mutate_saved_report(self):
        report = document()
        self.assertIsNone(pdf_document(report, "none")["chart"])
        self.assertEqual(pdf_document(report, "line")["chart"]["kind"], "line")
        self.assertEqual(report["chart"]["kind"], "bar")
        with self.assertRaises(AssistantError):
            pdf_document(report, "pie")
        with self.assertRaises(AssistantError):
            pdf_document(answer_document("Hello", "Hi!"), "bar")

    def test_general_answer_pdf_has_no_empty_business_sections(self):
        pdf = build_pdf(answer_document("What is 2 + 2?", "2 + 2 = 4."))
        text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        self.assertIn("2 + 2 = 4.", text)
        self.assertNotIn("Suggested business actions", text)
        self.assertNotIn("No matching records", text)

    def test_numeric_profile_and_chart_and_pdf(self):
        profile = profile_data(QueryResult(["amount"], [[Decimal("0.0000001")], [Decimal("0.0000003")]], False))
        self.assertEqual(profile["columns"][0]["mean"], "0.0000002")
        report = document()
        self.assertIn(b"<svg", chart_svg(report))
        pdf = build_pdf(report)
        self.assertTrue(pdf.startswith(b"%PDF"))
        extracted = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        self.assertIn("DEPARTMENT REVIEW", extracted)
        self.assertIn("120", extracted)

    def test_personal_values_do_not_enter_model_or_pdf(self):
        rows, private, count = redact_rows(
            "SELECT first_name AS label, salary FROM sales.customers", ["label", "salary"],
            [["Alice Example", 100], ["Bob Example", 200]],
        )
        assistant = MagicMock()
        assistant.query.return_value = QueryResult(["label", "salary"], rows, False, private, count)
        assistant.complete.return_value = MODEL_REPORT
        report = analyze(assistant, "Review compensation", [], SCHEMA)
        self.assertNotIn("Alice Example", str(assistant.complete.call_args))
        self.assertNotIn("Bob Example", json.dumps(report))
        text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(build_pdf(report))).pages)
        self.assertNotIn("Alice Example", text)
        self.assertNotIn("salary", text.lower())

    def test_clarification_and_invalid_response(self):
        assistant = MagicMock()
        assistant.query.return_value = "Which department?"
        self.assertEqual(analyze(assistant, "Review data", [], SCHEMA), "Which department?")
        assistant.complete.assert_not_called()
        assistant.query.return_value = QueryResult(["count"], [[0]], False)
        assistant.complete.return_value = {}
        with self.assertRaises(AssistantError):
            analyze(assistant, "Analyze the count", [], SCHEMA)


class FlaskTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = create_app({"TESTING": True, "STORE_PATH": Path(self.directory.name) / "test.sqlite3"})
        self.client = self.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as state:
            self.csrf = state["csrf"]
        self.config = patch("app.read_config", return_value={"OWNER_PASSWORD": "a-long-owner-password"})
        self.config.start()
        self.addCleanup(self.config.stop)

    def test_store_path_can_use_persistent_deployment_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "persistent" / "studio.sqlite3"
            with patch.dict("os.environ", {"STORE_PATH": str(store_path)}):
                app = create_app({"TESTING": True})
            self.assertEqual(app.extensions["store"].path, store_path)

    def post(self, path, data=None):
        return self.client.post(path, json=data or {}, headers={"X-CSRF-Token": self.csrf})

    def test_database_only_ui_and_source_catalog(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('id="data-source"', html)
        self.assertNotIn("Analyze from", html)
        with patch("app.excel_sources") as catalog:
            self.assertEqual(
                self.client.get("/api/sources").get_json(),
                {"sources": [{"id": "mysql", "label": "Database"}]},
            )
            catalog.assert_not_called()
        self.assertEqual(self.post("/api/new", {"source": "excel:old"}).status_code, 400)
        self.assertEqual(self.post("/api/new").status_code, 200)
        self.assertEqual(self.client.get("/api/state").get_json()["source"], "mysql")

    def test_old_excel_conversation_is_preserved_but_not_restored(self):
        store = self.app.extensions["store"]
        store.create_chat("old-excel", "excel:old")
        with self.client.session_transaction() as state:
            state["chat_id"] = "old-excel"
            state["chat_ids"].append("old-excel")
        result = self.client.get("/api/state").get_json()
        self.assertEqual(result["source"], "mysql")
        self.assertNotEqual(result["chat_id"], "old-excel")
        self.assertFalse(any(chat["id"] == "old-excel" for chat in result["recent_chats"]))
        self.assertEqual(store.chat_source("old-excel"), "excel:old")
        with self.client.session_transaction() as state:
            self.csrf = state["csrf"]
        self.assertEqual(self.post("/api/chat/switch", {"chat_id": "old-excel"}).status_code, 409)

    def make_report(self):
        with patch("app.Settings.from_env", return_value=SETTINGS), patch("app.SQLAssistant") as assistant, patch("app.analyze", return_value=document()):
            assistant.return_value.discover_schema.return_value = SCHEMA
            assistant.return_value.general_answer.return_value = None
            result = self.post("/api/chat", {"question": "Compare departments", "mode": "analysis"})
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()["message"]["report_id"]

    def test_ui_has_no_private_settings_and_csrf_is_required(self):
        html = self.client.get("/").get_data(as_text=True)
        for private in ("DB_PASSWORD", "SMTP", "root@", "sql_assistant", "Send to my Gmail"):
            self.assertNotIn(private, html)
        self.assertIn('id="report-preview"', html)
        self.assertNotIn("<iframe", html)
        self.assertIn("Created by Philip John", html)
        self.assertIn("All rights reserved 2026", html)
        self.assertIn('id="voice-input"', html)
        self.assertIn('aria-label="Start voice input" aria-pressed="false"', html)
        self.assertIn('id="voice-state" class="voice-state" aria-hidden="true">OFF</span>', html)
        self.assertIn('id="read-aloud-state" class="speech-state" aria-hidden="true">OFF</span>', html)
        self.assertIn('id="recent-chats"', html)
        self.assertIn('/static/monogram.png', html)
        with self.client.get("/static/monogram.png") as icon:
            self.assertEqual(icon.mimetype, "image/png")
            self.assertTrue(icon.data.startswith(b"\x89PNG"))
        self.assertEqual(self.client.post("/api/chat", json={"question": "Count"}).status_code, 403)
        self.assertEqual(self.post("/api/chat", {"question": "Count", "mode": []}).status_code, 400)

    def test_recent_chats_can_be_reopened_only_by_the_same_browser(self):
        self.make_report()
        first = self.client.get("/api/state").json
        original_id = first["chat_id"]
        self.assertEqual(first["recent_chats"][0]["title"], "Compare departments")
        self.post("/api/new")
        second = self.client.get("/api/state").json
        self.assertNotEqual(second["chat_id"], original_id)
        self.assertEqual(second["messages"], [])
        self.assertEqual(second["recent_chats"][0]["id"], original_id)
        self.assertEqual(self.post("/api/chat/switch", {"chat_id": original_id}).status_code, 200)
        restored = self.client.get("/api/state").json
        self.assertEqual(restored["messages"], first["messages"])
        outsider = self.app.test_client()
        outsider.get("/")
        with outsider.session_transaction() as state:
            token = state["csrf"]
        self.assertEqual(outsider.get("/api/state").json["recent_chats"], [])
        self.assertEqual(outsider.post(
            "/api/chat/switch", json={"chat_id": original_id}, headers={"X-CSRF-Token": token}
        ).status_code, 404)

    def test_theme_control_and_early_script_are_available_on_both_pages(self):
        for path in ("/", "/owner"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertEqual(html.count('id="theme-mode"'), 1)
                self.assertIn('aria-label="Appearance"', html)
                for value in ("auto", "light", "dark"):
                    self.assertIn(f'value="{value}"', html)
                self.assertIn('value="auto" selected', html)
                self.assertEqual(html.count('class="theme-icon theme-sun"'), 1)
                self.assertEqual(html.count('class="theme-icon theme-moon"'), 1)
                self.assertIn('id="theme-status"', html)
                self.assertIn('<script src="/static/theme.js"></script>', html)
                self.assertLess(html.index("/static/theme.js"), html.index("/static/app.css"))
        with self.client.get("/static/theme.js") as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("sage-pilot-theme", response.get_data(as_text=True))

    def test_history_clear_requires_confirmation_and_csrf(self):
        report_id = self.make_report()
        with self.client.session_transaction() as state:
            identity = state["chat_id"]
        self.assertEqual(self.client.post("/api/history/clear", json={"confirm": True}).status_code, 403)
        for body in ({}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}, []):
            self.assertEqual(self.post("/api/history/clear", body).status_code, 400)
        self.assertIsNotNone(self.app.extensions["store"].report(report_id, identity))
        html = self.client.get("/").get_data(as_text=True)
        for element in ("clear-history", "history-modal", "cancel-clear-history", "confirm-clear-history"):
            self.assertIn(f'id="{element}"', html)

    def test_history_clear_deletes_only_tracked_chats_and_reports(self):
        report_ids = [self.make_report()]
        self.post("/api/new")
        report_ids.append(self.make_report())
        store = self.app.extensions["store"]
        with self.client.session_transaction() as state:
            own_ids = list(state["chat_ids"])
        outsider = self.app.test_client()
        outside_id = outsider.get("/api/state").json["chat_id"]
        store.save_report("outside-report", outside_id, document(), b"pdf")
        store.save_turn(outside_id, "Outside question", "Outside answer", "outside-report")
        secret = store.secret()
        store.allow("preserved-limit", 1, 86400)
        with patch("app.SQLAssistant") as database:
            response = self.post("/api/history/clear", {"confirm": True, "chat_ids": [outside_id]})
        self.assertEqual(response.status_code, 200)
        database.assert_not_called()
        state = self.client.get("/api/state").json
        self.assertEqual(state["messages"], [])
        self.assertEqual(state["recent_chats"], [])
        self.assertNotIn(state["chat_id"], own_ids)
        with store.connect() as db:
            for identity in own_ids:
                self.assertIsNone(db.execute("SELECT id FROM chats WHERE id=?", (identity,)).fetchone())
            for report_id in report_ids:
                self.assertIsNone(db.execute("SELECT id FROM reports WHERE id=?", (report_id,)).fetchone())
        for report_id in report_ids:
            self.assertEqual(self.client.get(f"/api/reports/{report_id}").status_code, 404)
        self.assertEqual(self.post("/api/chat/switch", {"chat_id": own_ids[0]}).status_code, 404)
        self.assertIsNotNone(store.report("outside-report", outside_id))
        self.assertEqual(outsider.get("/api/state").json["messages"][0]["content"], "Outside question")
        self.assertEqual(store.secret(), secret)
        self.assertFalse(store.allow("preserved-limit", 1, 86400))
        with self.client.session_transaction() as session:
            self.assertEqual(session["csrf"], self.csrf)
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)

    def test_history_clear_waits_for_active_chat_or_email_without_partial_deletion(self):
        report_id = self.make_report()
        store = self.app.extensions["store"]
        with self.client.session_transaction() as state:
            identity = state["chat_id"]
        self.post("/api/new")
        second_report = self.make_report()
        with self.client.session_transaction() as state:
            second_id = state["chat_id"]
        self.assertTrue(store.claim_chat(identity))
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 409)
        store.release_chat(identity)
        store.email_status(report_id, identity, "sending")
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 409)
        self.assertIsNotNone(store.report(report_id, identity))
        self.assertIsNotNone(store.report(second_report, second_id))
        store.email_status(report_id, identity, "sent")
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)

    def test_history_clear_storage_failure_keeps_session_history(self):
        self.make_report()
        before = self.client.get("/api/state").json
        with patch.object(self.app.extensions["store"], "delete_history", side_effect=sqlite3.OperationalError("test failure")):
            self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 503)
        self.assertEqual(self.client.get("/api/state").json, before)

    def test_late_answer_cannot_restore_a_deleted_conversation(self):
        self.make_report()
        with self.client.session_transaction() as state:
            identity = state["chat_id"]
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)
        store = self.app.extensions["store"]
        with self.assertRaises(ConversationDeletedError):
            store.save_report("late-report", identity, document(), b"")
        with self.assertRaises(ConversationDeletedError):
            store.save_turn(identity, "Late question", "Late answer", "late-report")
        self.assertIsNone(store.report("late-report", identity))

    def test_recent_history_is_bounded(self):
        for _ in range(25):
            self.post("/api/new")
        with self.client.session_transaction() as state:
            self.assertLessEqual(len(state["chat_ids"]), 20)

    def test_reports_are_session_scoped_and_pdf_is_previewable(self):
        report_id = self.make_report()
        pdf = self.client.get(f"/api/reports/{report_id}/pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertIn("frame-ancestors 'self'", pdf.headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", self.client.get("/").headers["Content-Security-Policy"])
        outsider = self.app.test_client()
        self.assertEqual(outsider.get(f"/api/reports/{report_id}/pdf").status_code, 404)
        self.assertEqual(self.client.get(f"/api/reports/{report_id}/chart.svg").mimetype, "image/svg+xml")

    def test_report_pdf_and_email_actions_are_logged_with_session_context(self):
        report_id = self.make_report()
        self.assertEqual(self.client.get(f"/api/reports/{report_id}/pdf?download=1").status_code, 200)
        self.assertEqual(self.post(f"/api/reports/{report_id}/preview").status_code, 200)
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            response = self.post(
                f"/api/reports/{report_id}/email",
                {"recipient": "reader@example.com"},
            )
        self.assertEqual(response.status_code, 200)
        send.assert_called_once()
        content = (Path(self.app.root_path) / "logs" / "app.log").read_text()
        self.assertRegex(content, r"user=anonymous session_id=[0-9a-f]{16}")
        self.assertIn("action=report.generate status=success", content)
        self.assertIn("action=pdf.export status=success", content)
        self.assertIn("action=report.preview status=success", content)
        self.assertIn("action=email.request status=success", content)
        self.assertIn("action=email.delivery status=success", content)

    def test_unexpected_application_errors_are_logged_but_not_exposed(self):
        report_id = self.make_report()
        with patch("app.build_pdf", side_effect=RuntimeError("API_KEY=private-api-key-value")):
            response = self.client.get(f"/api/reports/{report_id}/pdf")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["error"], "An unexpected error occurred. Please try again.")
        content = (Path(self.app.root_path) / "logs" / "app.log").read_text()
        self.assertIn("action=application.error status=failed", content)
        self.assertIn("action=pdf.export status=failed", content)
        self.assertIn("Traceback (most recent call last)", content)
        self.assertIn("[REDACTED]", content)
        self.assertNotIn("private-api-key-value", content)

    def test_pdf_is_generated_only_on_request_and_supports_chart_choices(self):
        with patch("app.build_pdf", wraps=build_pdf) as build:
            report_id = self.make_report()
            build.assert_not_called()
            with self.app.extensions["store"].connect() as db:
                self.assertEqual(db.execute("SELECT length(pdf) FROM reports WHERE id=?", (report_id,)).fetchone()[0], 0)
            route = f"/api/reports/{report_id}"
            with self.app.extensions["store"].connect() as db:
                db.execute("UPDATE reports SET pdf=? WHERE id=?", (b"%PDF-old-style", report_id))
            for suffix in ("/pdf", "/pdf?download=1&chart=none"):
                response = self.client.get(route + suffix)
                self.assertEqual(response.status_code, 200)
                self.assertIn('filename="Sage Analyse Report.pdf"', response.headers["Content-Disposition"])
                self.assertEqual(PdfReader(BytesIO(response.data)).metadata.title, "DEPARTMENT REVIEW")
            self.assertEqual(self.client.get(route + "/pdf?chart=none").status_code, 200)
            self.assertIsNone(build.call_args.args[0]["chart"])
            self.assertEqual(self.client.get(route + "/pdf?chart=line").status_code, 200)
            self.assertEqual(build.call_args.args[0]["chart"]["kind"], "line")
            self.assertEqual(self.client.get(route + "/pdf?chart=pie").status_code, 422)
            self.assertEqual(self.client.get(route).json["document"]["chart"]["kind"], "bar")

    def test_general_question_does_not_require_database_access(self):
        with patch("app.Settings.from_env", return_value=SETTINGS), patch("app.SQLAssistant") as factory:
            assistant = factory.return_value
            assistant.general_answer.return_value = "2 + 2 = 4."
            assistant.discover_schema.side_effect = AssertionError("Database must not be accessed")
            response = self.post("/api/chat", {"question": "What is 2 + 2?", "database": "unavailable"})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["message"]["content"], "2 + 2 = 4.")
            report_id = response.json["message"]["report_id"]
            self.assertEqual(self.client.get(f"/api/reports/{report_id}/pdf?chart=none").status_code, 200)
            self.assertEqual(self.client.get(f"/api/reports/{report_id}/pdf?chart=bar").status_code, 422)
            assistant.discover_schema.assert_not_called()
            assistant.execute.assert_not_called()

    def test_public_email_ui_has_direct_send_without_owner_login(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="recipient-email" type="email"', html)
        self.assertIn("Send PDF by email", html)
        self.assertIn("no sign-in or email app needed", html)
        self.assertIn('class="email-send"', html)
        self.assertNotIn('href="/owner"', html)
        self.assertIn('value="chat" form="question-form" checked', html)
        self.assertIn('class="sage-header"', html)
        self.assertIn('class="mode-nav"', html)
        for module in ("Quick Answer", "Analyze Data", "Data Story", "SQL Assistant"):
            self.assertIn(module, html)
        self.assertIn('id="executive-dashboard"', html)
        for database_ui in ("database-select", "header-database", "TABLES", "table-list", "table-modal", "Column details"):
            self.assertNotIn(database_ui, html)
        with patch("app.email_ready", return_value=True):
            state = self.client.get("/api/state").json
            self.assertFalse(state["owner"])
            self.assertTrue(state["email_ready"])

    def test_public_email_requires_recipient_preview_and_no_duplicate_send(self):
        report_id = self.make_report()
        route = f"/api/reports/{report_id}"
        payload = {"recipient": "reader@example.com"}
        self.assertEqual(self.post(route + "/email").status_code, 422)
        self.assertEqual(self.post(route + "/email", payload).status_code, 409)
        self.post(route + "/preview")
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", payload).status_code, 200)
            self.assertEqual(self.post(route + "/email", payload).status_code, 409)
            send.assert_called_once()
            self.assertTrue(send.call_args.args[1].startswith(b"%PDF"))

    def test_unknown_delivery_is_not_retried(self):
        report_id = self.make_report()
        route = f"/api/reports/{report_id}"
        self.post(route + "/preview")
        with patch("app.email_ready", return_value=True), patch("app.send_report", side_effect=DeliveryUncertain("Unconfirmed")) as send:
            payload = {"recipient": "reader@example.com"}
            self.assertEqual(self.post(route + "/email", payload).status_code, 422)
            self.assertEqual(self.post(route + "/email", payload).status_code, 409)
            send.assert_called_once()

    def test_public_direct_send_uses_recipient_and_selected_chart(self):
        report_id = self.make_report()
        route = f"/api/reports/{report_id}"
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Send PDF by email", html)
        self.assertNotIn("attach it manually", html)
        self.post(route + "/preview")
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send, patch("app.build_pdf", wraps=build_pdf) as build:
            for recipient in ("", "one@example.com,two@example.com", "one@example.com\r\nBcc:two@example.com"):
                self.assertEqual(self.post(route + "/email", {"recipient": recipient}).status_code, 422)
            self.assertEqual(self.post(route + "/email", {"recipient": "reader@example.com", "chart": "pie"}).status_code, 422)
            send.assert_not_called()
            response = self.post(route + "/email", {"recipient": "reader@example.com", "chart": "line"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(send.call_args.args[2], "reader@example.com")
            self.assertEqual(build.call_args.args[0]["chart"]["kind"], "line")
            self.assertTrue(send.call_args.args[1].startswith(b"%PDF"))
            self.assertEqual(self.post(route + "/email", {"recipient": "other@example.com"}).status_code, 409)
            send.assert_called_once()

    def test_public_email_is_session_scoped_and_requires_csrf(self):
        report_id = self.make_report()
        route = f"/api/reports/{report_id}/email"
        payload = {"recipient": "reader@example.com"}
        self.post(f"/api/reports/{report_id}/preview")
        outsider = self.app.test_client()
        outsider.get("/")
        with outsider.session_transaction() as state:
            token = state["csrf"]
        with patch("app.send_report") as send:
            self.assertEqual(self.client.post(route, json=payload).status_code, 403)
            self.assertEqual(outsider.post(route, json=payload, headers={"X-CSRF-Token": token}).status_code, 404)
            send.assert_not_called()

    def test_public_email_limits_enforce_exact_thresholds(self):
        store = self.app.extensions["store"]
        identity = hmac.new(self.app.secret_key.encode(), self.csrf.encode(), hashlib.sha256).hexdigest()
        recipient_key = hmac.new(self.app.secret_key.encode(), b"reader@example.com", hashlib.sha256).hexdigest()
        for key, maximum, seconds in (
            ("email-session-" + identity, 3, 3600),
            ("email-recipient-" + recipient_key, 3, 86400),
            ("email-global-hour", 20, 3600),
            ("email-global-day", 50, 86400),
        ):
            with self.subTest(key=key):
                with store.connect() as db:
                    db.execute("DELETE FROM limits")
                for _ in range(maximum - 1):
                    self.assertTrue(store.allow(key, maximum, seconds))
                routes = [f"/api/reports/{self.make_report()}" for _ in range(2)]
                for route in routes:
                    self.post(route + "/preview")
                with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
                    self.assertEqual(self.post(routes[0] + "/email", {"recipient": "Reader@EXAMPLE.com"}).status_code, 200)
                    self.assertEqual(self.post(routes[1] + "/email", {"recipient": "reader@example.com"}).status_code, 429)
                    send.assert_called_once()
                with store.connect() as db:
                    self.assertNotIn("reader@example.com", str([dict(row) for row in db.execute("SELECT * FROM limits")]))

    def test_public_email_browser_limit_survives_new_conversation(self):
        store = self.app.extensions["store"]
        identity = hmac.new(self.app.secret_key.encode(), self.csrf.encode(), hashlib.sha256).hexdigest()
        for _ in range(3):
            store.allow("email-session-" + identity, 3, 3600)
        self.post("/api/new")
        route = f"/api/reports/{self.make_report()}"
        self.post(route + "/preview")
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", {"recipient": "reader@example.com"}).status_code, 429)
            send.assert_not_called()

    def test_public_email_client_address_limit_is_enforced(self):
        store = self.app.extensions["store"]
        identity = hmac.new(self.app.secret_key.encode(), b"127.0.0.1", hashlib.sha256).hexdigest()
        for _ in range(3):
            store.allow("email" + identity, 3, 3600)
        route = f"/api/reports/{self.make_report()}"
        self.post(route + "/preview")
        self.app.config["TESTING"] = False
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", {"recipient": "reader@example.com"}).status_code, 429)
            send.assert_not_called()

    def test_public_email_limits_apply_across_browser_sessions(self):
        store = self.app.extensions["store"]
        recipient_key = hmac.new(self.app.secret_key.encode(), b"reader@example.com", hashlib.sha256).hexdigest()
        for key, maximum, seconds in (
            ("email-recipient-" + recipient_key, 3, 86400),
            ("email-global-hour", 20, 3600),
            ("email-global-day", 50, 86400),
        ):
            for _ in range(maximum):
                store.allow(key, maximum, seconds)
        self.client = self.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as state:
            self.csrf = state["csrf"]
        route = f"/api/reports/{self.make_report()}"
        self.post(route + "/preview")
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", {"recipient": "reader@example.com"}).status_code, 429)
            send.assert_not_called()

    def test_public_email_unavailable_and_failed_sends_are_explicit(self):
        route = f"/api/reports/{self.make_report()}"
        self.post(route + "/preview")
        payload = {"recipient": "reader@example.com"}
        with patch("app.email_ready", return_value=False), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", payload).status_code, 422)
            send.assert_not_called()
        with patch("app.email_ready", return_value=True), patch("app.send_report", side_effect=AssistantError("Rejected")):
            self.assertEqual(self.post(route + "/email", payload).status_code, 422)
        self.assertEqual(self.client.get(route).json["mail_status"], "failed")
        with patch("app.email_ready", return_value=True), patch("app.send_report") as send:
            self.assertEqual(self.post(route + "/email", payload).status_code, 200)
            send.assert_called_once()

    def test_personal_table_context_is_available_to_queries(self):
        with patch("app.Settings.from_env", return_value=SETTINGS), patch("app.SQLAssistant") as assistant, patch("app.analyze", return_value="No matching records.") as analysis:
            assistant.return_value.general_answer.return_value = None
            result = self.post("/api/chat", {"question": "Find alice@example.com", "mode": "chat"})
            self.assertEqual(result.status_code, 200)
            self.assertIn("alice@example.com", str(analysis.call_args))
        self.assertIn("alice@example.com", self.client.get("/api/state").get_data(as_text=True))

    def test_database_browser_is_removed_but_chat_queries_schema_internally(self):
        self.assertEqual(self.client.get("/api/catalog").status_code, 404)
        self.assertEqual(self.client.get("/api/table?database=sales&table=customers").status_code, 404)
        with patch("app.Settings.from_env", return_value=SETTINGS), \
                patch("app.SQLAssistant") as factory, \
                patch("app.analyze", return_value="The customers table in sales has 7 records.") as analysis:
            assistant = factory.return_value
            assistant.general_answer.return_value = None
            assistant.discover_schema.return_value = SCHEMA
            result = self.post("/api/chat", {"question": "Summarize customer activity", "database": "sales"})
            self.assertEqual(result.status_code, 200, result.json)
            assistant.discover_schema.assert_called_once()
            self.assertEqual(analysis.call_args.args[3], SCHEMA)
            self.assertNotIn("customers", result.get_data(as_text=True).lower())
            self.assertNotIn("sales", result.get_data(as_text=True).lower())
            report_id = result.json["message"]["report_id"]
            visible_report = self.client.get(f"/api/reports/{report_id}").json["document"]
            self.assertNotIn("data", visible_report)
            self.assertNotIn("profile", visible_report)


class MailTests(unittest.TestCase):
    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    def test_successful_delivery_is_logged_without_credentials(self, smtp, config):
        smtp.return_value.send_message.return_value = {}
        with self.assertLogs("mailer", level="INFO") as logs:
            send_report("Report", b"%PDF-test", "reader@example.com")
        output = "\n".join(logs.output)
        self.assertTrue(any(record.action == "email.smtp" and record.status == "started" for record in logs.records))
        self.assertTrue(any(record.action == "email.smtp" and record.status == "success" for record in logs.records))
        self.assertNotIn("abcdefghijklmnop", output)

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    def test_authentication_error_logs_smtp_code_without_credentials(self, smtp, config):
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"credentials rejected")
        with self.assertLogs("mailer", level="ERROR") as logs:
            with self.assertRaises(AssistantError):
                send_report("Report", b"%PDF-test", "reader@example.com")
        output = "\n".join(logs.output)
        self.assertTrue(any(record.action == "email.smtp" and record.status == "failed" for record in logs.records))
        self.assertIn("smtp_code=535", output)
        self.assertNotIn("abcdefghijklmnop", output)
        self.assertNotIn("credentials rejected", output)

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    def test_starttls_receives_gmail_hostname_using_real_smtp_class(self, config):
        context = MagicMock()
        with patch.object(smtplib.SMTP, "connect", return_value=(220, b"ready")), \
                patch.object(smtplib.SMTP, "ehlo", return_value=(250, b"ready")), \
                patch.object(smtplib.SMTP, "has_extn", return_value=True), \
                patch.object(smtplib.SMTP, "docmd", return_value=(220, b"start TLS")), \
                patch.object(smtplib.SMTP, "login"), \
                patch.object(smtplib.SMTP, "send_message", return_value={}), \
                patch.object(smtplib.SMTP, "close"), \
                patch("mailer.ssl.create_default_context", return_value=context):
            send_report("Report", b"%PDF-test", "reader@example.com")
        self.assertEqual(context.wrap_socket.call_args.kwargs["server_hostname"], "smtp.gmail.com")

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    def test_connection_failure_is_reported_without_raw_exception(self, config):
        with patch.object(smtplib.SMTP, "connect", side_effect=OSError("private connection details")):
            with self.assertRaises(AssistantError) as caught:
                send_report("Report", b"%PDF-test", "reader@example.com")
        self.assertNotIn("private", str(caught.exception))

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    @patch("mailer.smtplib.SMTP_SSL")
    def test_authentication_disconnect_retries_with_verified_implicit_tls(self, smtp_ssl, smtp, config):
        smtp.return_value.login.side_effect = smtplib.SMTPServerDisconnected("private server details")
        smtp_ssl.return_value.send_message.return_value = {}
        send_report("Report", b"%PDF-test", "reader@example.com")
        smtp.return_value.send_message.assert_not_called()
        smtp.return_value.close.assert_called_once()
        smtp_ssl.assert_called_once()
        self.assertEqual(smtp_ssl.call_args.args[:2], ("smtp.gmail.com", 465))
        self.assertTrue(smtp_ssl.call_args.kwargs["context"].check_hostname)
        smtp_ssl.return_value.login.assert_called_once_with("owner@gmail.com", "abcdefghijklmnop")
        message = smtp_ssl.return_value.send_message.call_args.args[0]
        self.assertEqual(message["To"], "reader@example.com")
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), b"%PDF-test")
        smtp_ssl.return_value.close.assert_called_once()

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    @patch("mailer.smtplib.SMTP_SSL")
    def test_both_secure_authentication_methods_disconnecting_sends_nothing(self, smtp_ssl, smtp, config):
        smtp.return_value.login.side_effect = smtplib.SMTPServerDisconnected("private STARTTLS details")
        smtp_ssl.return_value.login.side_effect = smtplib.SMTPServerDisconnected("private TLS details")
        with self.assertRaises(AssistantError) as caught:
            send_report("Report", b"%PDF-test", "reader@example.com")
        self.assertNotIsInstance(caught.exception, DeliveryUncertain)
        self.assertIn("app password", str(caught.exception))
        self.assertIn("No email was sent", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))
        smtp.return_value.send_message.assert_not_called()
        smtp_ssl.return_value.send_message.assert_not_called()
        smtp_ssl.return_value.close.assert_called_once()

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijkl"})
    @patch("mailer.smtplib.SMTP")
    def test_invalid_gmail_app_password_length_is_rejected_before_connecting(self, smtp, config):
        with self.assertRaisesRegex(AssistantError, "16-character app password"):
            send_report("Report", b"%PDF-test", "reader@example.com")
        smtp.assert_not_called()

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    @patch("mailer.smtplib.SMTP_SSL")
    def test_invalid_gmail_app_password_is_not_retried(self, smtp_ssl, smtp, config):
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Invalid credentials")
        with self.assertLogs("mailer", level="ERROR") as logs:
            with self.assertRaisesRegex(AssistantError, "Use a Gmail app password"):
                send_report("Report", b"%PDF-test", "reader@example.com")
        smtp_ssl.assert_not_called()
        smtp.return_value.send_message.assert_not_called()
        smtp.return_value.close.assert_called_once()
        self.assertIn("smtp_code=535", "\n".join(logs.output))
        self.assertNotIn("abcdefghijklmnop", "\n".join(logs.output))

    def test_recipient_rejects_header_injection_and_multiple_addresses(self):
        self.assertEqual(validate_recipient(" reader@example.com "), "reader@example.com")
        for value in (None, "", "a@example.com,b@example.com", "a@example.com\n", "a@example.com\r\nBcc:b@example.com"):
            with self.subTest(value=value), self.assertRaises(AssistantError):
                validate_recipient(value)

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    def test_direct_delivery_attaches_pdf_to_entered_recipient(self, smtp, config):
        smtp.return_value.send_message.return_value = {}
        send_report("Report", b"%PDF-selected", "reader@example.com")
        message = smtp.return_value.send_message.call_args.args[0]
        self.assertEqual(message["To"], "reader@example.com")
        self.assertEqual(message["From"], "owner@gmail.com")
        self.assertEqual(next(message.iter_attachments()).get_filename(), "Sage Analyse Report.pdf")
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), b"%PDF-selected")

    @patch("mailer.read_config", return_value={
        "SMTP_USERNAME": "", "SMTP_APP_PASSWORD": "",
        "GMAIL_USERNAME": "owner@gmail.com", "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
    })
    @patch("mailer.smtplib.SMTP")
    def test_gmail_aliases_are_recognized_and_used_for_sending(self, smtp, config):
        smtp.return_value.send_message.return_value = {}
        self.assertTrue(email_ready())
        send_report("Report", b"%PDF-test")
        smtp.return_value.login.assert_called_once_with("owner@gmail.com", "abcdefghijklmnop")

    @patch("mailer.read_config", return_value={
        "SMTP_USERNAME": "primary@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop",
        "GMAIL_USERNAME": "alias@gmail.com", "GMAIL_APP_PASSWORD": "alias-password",
    })
    @patch("mailer.smtplib.SMTP")
    def test_explicit_smtp_settings_take_precedence(self, smtp, config):
        smtp.return_value.send_message.return_value = {}
        send_report("Report", b"%PDF-test")
        smtp.return_value.login.assert_called_once_with("primary@gmail.com", "abcdefghijklmnop")

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    def test_verified_starttls_and_reviewed_pdf_attachment(self, smtp, config):
        smtp.return_value.send_message.return_value = {}
        send_report("Business report", b"%PDF-test")
        smtp.return_value.starttls.assert_called_once()
        context = smtp.return_value.starttls.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        message = smtp.return_value.send_message.call_args.args[0]
        self.assertEqual(message["To"], "owner@gmail.com")
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), b"%PDF-test")

    @patch("mailer.read_config", return_value={"SMTP_USERNAME": "owner@gmail.com", "SMTP_APP_PASSWORD": "abcdefghijklmnop"})
    @patch("mailer.smtplib.SMTP")
    def test_ambiguous_smtp_delivery_is_explicit(self, smtp, config):
        smtp.return_value.send_message.side_effect = smtplib.SMTPServerDisconnected("private server info")
        with self.assertRaises(DeliveryUncertain) as caught:
            send_report("Report", b"%PDF-test")
        self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
