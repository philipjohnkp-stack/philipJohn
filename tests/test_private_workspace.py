import tempfile
import time
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from openpyxl import Workbook

from app import create_app
from private_workspace import GeneralAssistant, ScopedSQLAssistant
from sql_assistant import AssistantError, QueryPlan, QueryRejected, QueryResult, Settings, validate_query


TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
OWNER = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
GENERAL_SOURCE = {"id": "general", "label": "General / SQL help (no data access)"}


def workbook_bytes():
    book = Workbook()
    sheet = book.active
    sheet.title = "Sales"
    sheet.append(["Region", "Amount"])
    sheet.append(["North", 25])
    sheet.append(["South", 50])
    book.create_sheet("Private").sheet_state = "hidden"
    data = BytesIO()
    book.save(data)
    book.close()
    return data.getvalue()


class PrivateWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        for module in ("app", "sql_assistant"):
            config = patch(f"{module}.read_config", return_value={})
            config.start()
            self.addCleanup(config.stop)
        self.keys = patch.object(
            jwt.PyJWKClient, "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=self.key.public_key()),
        )
        self.keys.start()
        self.addCleanup(self.keys.stop)
        self.config = {
            "TESTING": True, "PRIVATE_APP": True,
            "PRIVATE_TENANT_ID": TENANT, "PRIVATE_CLIENT_ID": CLIENT,
            "PRIVATE_OWNER_ID": OWNER,
            "STORE_PATH": self.folder / "private.sqlite3",
            "LOG_DIR": self.folder / "logs",
        }
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.headers = {"X-MS-TOKEN-AAD-ID-TOKEN": self.token()}
        response = self.client.get("/", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        with self.client.session_transaction() as session:
            self.headers["X-CSRF-Token"] = session["csrf"]

    def token(self, **overrides):
        now = int(time.time())
        claims = {
            "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
            "aud": CLIENT, "tid": TENANT, "oid": OWNER, "sub": "owner-subject",
            "iat": now, "nbf": now, "exp": now + 3600,
        }
        claims.update(overrides)
        return jwt.encode(claims, self.key, algorithm="RS256")

    def post(self, url, body):
        return self.client.post(url, json=body, headers=self.headers)

    def upload(self, content=None, filename="Sales.xlsx", headers=None):
        response = self.client.post(
            "/api/uploads", data={"file": (BytesIO(content or workbook_bytes()), filename)},
            headers=self.headers if headers is None else headers,
        )
        response.request.input_stream.close()
        return response

    def select_upload(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.json)
        source = response.json["sources"][0]["id"]
        response = self.post("/api/new", {"source": source})
        self.assertEqual(response.status_code, 200, response.json)
        return source

    def test_auth_required_for_every_surface_and_wrong_user_denied(self):
        for path in ("/api/state", "/api/sources", "/static/app.js", "/owner", "/api/reports/unknown/pdf"):
            with self.subTest(path=path):
                result = self.client.get(path)
                self.assertEqual(result.status_code, 401, result.json)
        forged_headers = {"X-MS-CLIENT-PRINCIPAL-ID": OWNER}
        self.assertEqual(self.client.get("/api/state", headers=forged_headers).status_code, 401)
        self.assertEqual(self.upload(headers={}).status_code, 401)
        self.assertEqual(
            self.client.get("/api/state", headers={"X-MS-TOKEN-AAD-ID-TOKEN": self.token(oid=OTHER)}).status_code,
            403,
        )
        self.assertEqual(self.post("/api/owner/login", {"password": "anything"}).status_code, 404)

    def test_private_landing_page_starts_microsoft_sign_in(self):
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                response = self.client.open("/", method=method)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], "/.auth/login/aad?post_login_redirect_uri=/")
                self.assertNotIn(b"Private workspace", response.data)
        self.assertEqual(self.client.post("/").status_code, 401)
        self.assertEqual(
            self.client.get("/", headers={"X-MS-TOKEN-AAD-ID-TOKEN": "broken"}).status_code, 401,
        )

    def test_signature_issuer_audience_expiry_and_tenant_are_verified(self):
        for override in (
            {"iss": "https://example.invalid"}, {"aud": OTHER},
            {"exp": int(time.time()) - 1}, {"nbf": int(time.time()) + 500},
            {"tid": OTHER},
        ):
            with self.subTest(override=override):
                response = self.client.get(
                    "/api/state", headers={"X-MS-TOKEN-AAD-ID-TOKEN": self.token(**override)}
                )
                self.assertIn(response.status_code, (401, 403))
        token = self.token()
        claims = jwt.decode(token, options={"verify_signature": False})
        forged = jwt.encode(claims, "not-a-microsoft-key-" * 4, algorithm="HS256")
        self.assertEqual(
            self.client.get("/api/state", headers={"X-MS-TOKEN-AAD-ID-TOKEN": forged}).status_code, 401,
        )
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = jwt.encode(claims, wrong_key, algorithm="RS256")
        self.assertEqual(
            self.client.get("/api/state", headers={"X-MS-TOKEN-AAD-ID-TOKEN": forged}).status_code, 401,
        )
        self.assertEqual(
            self.client.get("/api/state", headers={"X-MS-TOKEN-AAD-ID-TOKEN": "broken"}).status_code, 401,
        )

    def test_missing_auth_settings_stays_locked_and_demo_is_separate(self):
        locked = create_app({**self.config, "PRIVATE_CLIENT_ID": ""})
        self.assertEqual(locked.test_client().get("/", headers=self.headers).status_code, 503)
        with self.assertRaisesRegex(ValueError, "separate apps"):
            create_app({**self.config, "DEMO_MODE": True})
        with self.assertRaisesRegex(ValueError, "PRIVATE_DB_NAME"):
            create_app({**self.config, "PRIVATE_DATABASE_ENABLED": True})
        with patch.object(jwt.PyJWKClient, "get_signing_key_from_jwt", side_effect=jwt.PyJWKClientConnectionError()):
            self.assertEqual(self.client.get("/", headers=self.headers).status_code, 503)

    def test_starts_empty_and_never_uses_local_database_or_folder(self):
        with patch("sql_assistant.SQLAssistant.connect") as mysql, patch("app.excel_sources") as local:
            self.assertEqual(self.client.get("/api/sources", headers=self.headers).json["sources"], [GENERAL_SOURCE])
            self.assertEqual(self.client.get("/api/state", headers=self.headers).json["source"], "general")
            self.assertEqual(self.post("/api/new", {"source": "mysql"}).status_code, 409)
            self.assertEqual(self.post("/api/new", {"source": "excel:local"}).status_code, 422)
            self.assertEqual(self.post("/api/chat", {"question": "Count records"}).status_code, 422)
            mysql.assert_not_called()
            local.assert_not_called()

    def test_private_database_scope_configuration_rejects_invalid_lists(self):
        for value in ('[]', 'null', '"sales"', '{}', '[""]', '["sales","sales"]',
                      '["mysql"]', '["sales",1]', '[{}]', '["sales "]', 'broken'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "PRIVATE_DB_NAMES"):
                    create_app({
                        **self.config, "PRIVATE_DATABASE_ENABLED": True,
                        "PRIVATE_DB_NAMES": value,
                    })
        with self.assertRaisesRegex(ValueError, "not both"):
            create_app({
                **self.config, "PRIVATE_DATABASE_ENABLED": True,
                "PRIVATE_DB_NAME": "sales", "PRIVATE_DB_NAMES": '["quality"]',
            })

    def test_local_mode_is_loopback_only_and_lists_scoped_sources(self):
        local = create_app({
            **self.config,
            "PRIVATE_APP": False,
            "LOCAL_APP": True,
            "LOCAL_DATABASE_ENABLED": True,
            "LOCAL_DB_NAMES": '["messy_employees","co-pilot employees"]',
            "ENABLE_EXCEL": True,
        })
        client = local.test_client()
        workbook_source = {"id": "excel:local", "label": "Staff"}
        with patch("app.excel_sources", return_value=[workbook_source]):
            response = client.get("/api/sources")
            state = client.get("/api/state")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["database_enabled"])
        self.assertTrue(state.json["local_mode"])
        self.assertEqual(
            [source["id"] for source in response.json["sources"]],
            ["general", "mysql", "excel:local"],
        )
        self.assertEqual(
            client.get("/", environ_overrides={"REMOTE_ADDR": "192.168.1.8"}).status_code,
            403,
        )

    def test_local_mode_cannot_be_combined_with_azure_or_demo(self):
        with self.assertRaisesRegex(ValueError, "must run separately"):
            create_app({**self.config, "LOCAL_APP": True})
        with self.assertRaisesRegex(ValueError, "separate apps"):
            create_app({
                **self.config,
                "PRIVATE_APP": False,
                "LOCAL_APP": True,
                "DEMO_MODE": True,
            })

    def test_private_database_list_reaches_connector_without_widening_scope(self):
        private = create_app({
            **self.config, "PRIVATE_DATABASE_ENABLED": True,
            "PRIVATE_DB_NAMES": '["messy_employees","co-pilot employees"]',
        })
        client = private.test_client()
        client.get("/", headers=self.headers)
        with client.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        sources = client.get("/api/sources", headers=headers).json["sources"]
        self.assertIn({"id": "mysql", "label": "Configured databases"}, sources)
        self.assertEqual(client.post("/api/new", json={"source": "mysql"}, headers=headers).status_code, 200)
        with patch("app.Settings.from_env") as settings, patch("app.ScopedSQLAssistant") as factory, \
                patch("app.analyze", return_value="There are two records.") as analyze:
            assistant = factory.return_value
            assistant.ai_calls, assistant.ai_ms = 1, 0.0
            assistant.general_answer.return_value = None
            schema = {"messy_employees": {"staff": []}, "co-pilot employees": {"staff": []}}
            assistant.discover_schema.return_value = schema
            response = client.post(
                "/api/chat", json={"question": "Count records", "allow_external_ai": True}, headers=headers,
            )
            self.assertEqual(response.status_code, 200, response.json)
            factory.assert_called_once_with(settings.return_value, ("messy_employees", "co-pilot employees"))
            assistant.discover_schema.assert_called_once()
            self.assertEqual(analyze.call_args.args[3], schema)
            assistant.close.assert_called_once()

    def test_database_sql_is_reviewed_before_running_and_report_is_validated(self):
        private = create_app({
            **self.config, "PRIVATE_DATABASE_ENABLED": True, "PRIVATE_DB_NAMES": '["sales"]',
        })
        client = private.test_client()
        client.get("/", headers=self.headers)
        with client.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        self.assertEqual(client.post("/api/new", json={"source": "mysql"}, headers=headers).status_code, 200)
        planned = "SELECT `region`, SUM(`amount`) AS total FROM `sales`.`orders` GROUP BY `region` LIMIT 201"
        with patch("app.Settings.from_env"), patch("app.ScopedSQLAssistant") as factory:
            assistant = factory.return_value
            assistant.ai_calls, assistant.ai_ms = 1, 0.0
            assistant.general_answer.return_value = None
            assistant.discover_schema.return_value = {"sales": {"orders": []}}
            assistant.query.return_value = QueryPlan(planned)
            asked = client.post("/api/chat", json={"question": "Sales by region", "allow_external_ai": True}, headers=headers)
            self.assertEqual(asked.status_code, 200, asked.json)
            pending = asked.json["pending"]
            self.assertEqual((pending["sql"], pending["sources"]), (planned, ["sales"]))
            self.assertTrue(assistant.query.call_args.kwargs["plan_only"])
            assistant.run_approved.assert_not_called()
            self.assertEqual(client.get("/api/state", headers=headers).json["messages"], [])

            other = private.test_client()
            other.get("/", headers=self.headers)
            with other.session_transaction() as session:
                other_headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
            stolen = other.post("/api/chat/run", json={"pending_id": pending["id"], "sql": planned}, headers=other_headers)
            self.assertEqual(stolen.status_code, 404)

            assistant.run_approved.side_effect = AssistantError("The SQL was not run: Writes are not allowed.")
            rejected = client.post("/api/chat/run", json={"pending_id": pending["id"], "sql": "DELETE FROM sales.orders"}, headers=headers)
            self.assertEqual(rejected.status_code, 422)
            self.assertIn("not run", rejected.json["error"])

            assistant.run_approved.side_effect = None
            assistant.run_approved.return_value = QueryResult(
                ["region", "total"], [["North", 25], ["South", 50]], False, sql=planned, elapsed_ms=8.5,
            )
            assistant.complete.return_value = {
                "title": "Sales by region", "summary": "South leads with 50; North has 25.",
                "findings": [], "actions": [], "limitations": [],
            }
            edited = planned.replace("LIMIT 201", "ORDER BY total DESC LIMIT 201")
            ran = client.post("/api/chat/run", json={"pending_id": pending["id"], "sql": edited}, headers=headers)
            self.assertEqual(ran.status_code, 200, ran.json)
            self.assertEqual(assistant.run_approved.call_args.args[0], edited)
            report = client.get(f"/api/reports/{ran.json['message']['report_id']}", headers=headers).json["document"]
            self.assertEqual(report["sql"], planned)
            self.assertEqual(report["sources"], ["sales"])
            self.assertEqual(report["performance"]["query_ms"], 8.5)
            tests = {test["key"]: test for test in report["validation"]["tests"]}
            self.assertEqual(tests["performance"]["detail"], "Query took 8 ms.")
            self.assertIn("edited by you", tests["approval"]["detail"])
            self.assertEqual(tests["summary"]["status"], "pass")
            self.assertEqual(report["validation"]["label"], "High")
            again = client.post("/api/chat/run", json={"pending_id": pending["id"], "sql": planned}, headers=headers)
            self.assertEqual(again.status_code, 404)

            cancelled = client.post("/api/chat", json={"question": "Sales by region", "allow_external_ai": True}, headers=headers).json["pending"]
            self.assertEqual(client.post("/api/chat/cancel", json={"pending_id": cancelled["id"]}, headers=headers).status_code, 200)
            self.assertEqual(client.post("/api/chat/run", json={"pending_id": cancelled["id"], "sql": planned}, headers=headers).status_code, 404)

    def test_combined_source_lists_reviews_and_expires_with_workbook(self):
        private = create_app({**self.config, "PRIVATE_DATABASE_ENABLED": True, "PRIVATE_DB_NAMES": '["sales"]'})
        client = private.test_client()
        client.get("/", headers=self.headers)
        with client.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        upload = client.post("/api/uploads", data={"file": (BytesIO(workbook_bytes()), "Sales.xlsx")}, headers=headers)
        self.assertEqual(upload.status_code, 201, upload.json)
        sheet = upload.json["sources"][0]["id"]
        sources = client.get("/api/sources", headers=headers).json["sources"]
        self.assertIn({"id": "combined:" + sheet, "label": "Combined: Sales / Sales + databases"}, sources)
        self.assertEqual(client.post("/api/new", json={"source": "combined:" + sheet}, headers=headers).status_code, 200)
        with patch("app.Settings.from_env"), patch("app.ScopedSQLAssistant"), patch("app.CombinedAssistant") as factory:
            assistant = factory.return_value
            assistant.ai_calls, assistant.ai_ms = 1, 0.0
            assistant.general_answer.return_value = None
            assistant.discover_schema.return_value = {"excel": {"records": []}, "sales": {"orders": []}}
            assistant.query.return_value = QueryPlan("SELECT 1 FROM `excel`.`records`")
            denied = client.post("/api/chat", json={"question": "Join bonus to salary"}, headers=headers)
            self.assertEqual(denied.status_code, 422)
            asked = client.post("/api/chat", json={"question": "Join bonus to salary", "allow_external_ai": True}, headers=headers)
        self.assertEqual(asked.status_code, 200, asked.json)
        self.assertEqual(asked.json["pending"]["sources"], ["Sales.xlsx · Sales", "sales"])
        with private.extensions["store"].connect() as db:
            db.execute("UPDATE uploads SET expires=?", (time.time() - 1,))
        private.extensions["uploads"].cleanup()
        with private.extensions["store"].connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats WHERE source LIKE 'combined:%'").fetchone()[0], 0)

    def chunked(self, content, name, target="auto", client=None, headers=None):
        client, headers = client or self.client, headers or self.headers
        start = client.post("/api/upload-chunks", json={"name": name, "size": len(content), "target": target}, headers=headers)
        self.assertEqual(start.status_code, 201, start.json)
        size = start.json["chunk_bytes"]
        for index in range(start.json["pieces"]):
            piece = client.post(f"/api/upload-chunks/{start.json['upload_id']}/{index}",
                                data=content[index * size:(index + 1) * size],
                                headers={**headers, "Content-Type": "application/octet-stream"})
            self.assertEqual(piece.status_code, 200, piece.json)
        return start.json["upload_id"], client.post(f"/api/upload-chunks/{start.json['upload_id']}/finish", json={}, headers=headers)

    def test_chunked_upload_routes_like_single_uploads(self):
        with patch("app.CHUNK_BYTES", 1000):
            _, workbook = self.chunked(workbook_bytes(), "Sales.xlsx")
            self.assertEqual(workbook.status_code, 201, workbook.json)
            self.assertEqual(workbook.json["sources"][0]["label"], "Sales / Sales")
            _, story_file = self.chunked(workbook_bytes(), "Sales.xlsx", target="story")
            self.assertEqual((story_file.status_code, story_file.json["rows"]), (201, 2), story_file.json)
            csv_data = b"Region,Amount\n" + b"".join(b"North,%d\n" % index for index in range(400))
            _, csv_file = self.chunked(csv_data, "big.csv")
            self.assertEqual((csv_file.status_code, csv_file.json["rows"]), (201, 400), csv_file.json)
            with patch("private_workspace.MAX_CELLS", 2):
                _, rerouted = self.chunked(workbook_bytes(), "Sales.xlsx")
            self.assertEqual(rerouted.status_code, 201, rerouted.json)
            self.assertEqual(rerouted.json["sources"][0]["label"], "Sales / Sales (Parquet)")

    def test_chunked_upload_rejects_bad_pieces_other_sessions_and_reuse(self):
        content = workbook_bytes()
        with patch("app.CHUNK_BYTES", 1000):
            start = self.post("/api/upload-chunks", {"name": "Sales.xlsx", "size": len(content)}).json
            upload = start["upload_id"]
            piece = lambda index, data, headers=None: self.client.post(
                f"/api/upload-chunks/{upload}/{index}", data=data,
                headers={**(headers or self.headers), "Content-Type": "application/octet-stream"})
            self.assertEqual(piece(0, b"short").status_code, 400)
            self.assertEqual(piece(start["pieces"], content[:1000]).status_code, 400)
            self.assertEqual(self.client.post(f"/api/upload-chunks/{upload}/0", data=content[:1000],
                                              headers={**self.headers, "Content-Type": "text/plain"}).status_code, 415)
            no_csrf = {"X-MS-TOKEN-AAD-ID-TOKEN": self.headers["X-MS-TOKEN-AAD-ID-TOKEN"]}
            self.assertEqual(piece(0, content[:1000], no_csrf).status_code, 403)
            self.assertEqual(piece(0, content[:1000]).status_code, 200)
            self.assertEqual(self.post(f"/api/upload-chunks/{upload}/finish", {}).status_code, 409)
            other = self.app.test_client()
            other.get("/", headers=self.headers)
            with other.session_transaction() as session:
                session["story_owner"] = "someone-else"
                other_headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
            self.assertEqual(other.post(f"/api/upload-chunks/{upload}/finish", json={}, headers=other_headers).status_code, 404)
        self.assertEqual(self.post("/api/upload-chunks", {"name": "x.xlsx", "size": 60 * 1024 * 1024}).status_code, 413)
        self.assertEqual(self.post("/api/upload-chunks", {"name": "../x.xlsx", "size": 10}).status_code, 422)
        self.assertEqual(self.post(f"/api/upload-chunks/{'0' * 32}/finish", {}).status_code, 404)

    def test_active_workbook_opens_hands_free_without_reupload(self):
        self.assertEqual(self.post("/api/datasets/story", {"source": "general"}).status_code, 409)
        uploaded = self.upload()
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        source = uploaded.json["sources"][0]["id"]
        self.assertEqual(self.post("/api/new", {"source": source}).status_code, 200)
        opened = self.post("/api/datasets/story", {"source": source})
        self.assertEqual(opened.status_code, 201, opened.json)
        self.assertEqual((opened.json["filename"], opened.json["sheet"], opened.json["rows"]), ("Sales.xlsx", "Sales", 2))
        self.assertFalse(any("other worksheets" in reason for reason in opened.json["automation_review"]))
        again = self.post("/api/datasets/story", {"source": source})
        self.assertEqual((again.status_code, again.json["id"]), (200, opened.json["id"]))
        files = self.client.get("/api/story/files", headers=self.headers).json["files"]
        self.assertEqual([(item["id"], item["source"]) for item in files], [(opened.json["id"], source)])
        cleaned = self.post(f"/api/story/{opened.json['id']}/clean", {"mode": "rules"})
        self.assertEqual(cleaned.status_code, 200, cleaned.json)
        combined = self.post("/api/datasets/story", {"source": "combined:" + source})
        self.assertEqual(combined.json["id"], opened.json["id"])

    def test_data_story_csv_can_be_used_for_chat_questions(self):
        data = b"Region,Amount\nNorth,25\nSouth,50\nNorth,10\n"
        uploaded = self.client.post("/api/story/upload", data={"file": (BytesIO(data), "employee_list1.csv")}, headers=self.headers)
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        converted = self.post(f"/api/story/{uploaded.json['id']}/to-chat", {})
        self.assertEqual(converted.status_code, 201, converted.json)
        self.assertFalse(converted.json["cleaned"])
        source = converted.json["sources"][0]
        self.assertEqual(source["label"], "employee_list1 / Data")
        self.assertEqual(self.post("/api/new", {"source": source["id"]}).status_code, 200)
        answer = self.post("/api/chat", {"question": "Total Amount by Region"})
        self.assertEqual(answer.status_code, 200, answer.json)
        report = self.client.get(f"/api/reports/{answer.json['message']['report_id']}", headers=self.headers).json["document"]
        self.assertIn("North: 35", report["summary"])
        self.assertIn("South: 50", report["summary"])
        with patch("app.MAX_CELLS", 3):
            self.assertEqual(self.post(f"/api/story/{uploaded.json['id']}/to-chat", {}).status_code, 422)

    def test_workbook_answers_include_validation_sources_sql_and_performance(self):
        self.select_upload()
        answer = self.post("/api/chat", {"question": "How many records?"})
        self.assertEqual(answer.status_code, 200, answer.json)
        report = self.client.get(f"/api/reports/{answer.json['message']['report_id']}", headers=self.headers).json["document"]
        self.assertEqual(report["sources"], ["Sales.xlsx · Sales"])
        self.assertIn("COUNT(*)", report["sql"])
        self.assertIn("query_ms", report["performance"])
        self.assertEqual(report["performance"]["ai_calls"], 0)
        self.assertEqual(report["validation"]["label"], "High")
        self.assertIn("worksheet", report["validation"]["tests"][0]["detail"])
        pdf = self.client.get(f"/api/reports/{answer.json['message']['report_id']}/pdf", headers=self.headers)
        self.assertEqual(pdf.status_code, 200)
        self.assertGreater(len(pdf.data), 1000)

    def test_public_reports_never_show_sql(self):
        public = create_app({**self.config, "PRIVATE_APP": False, "STORE_PATH": self.folder / "public.sqlite3"})
        client = public.test_client()
        client.get("/")
        with client.session_transaction() as session:
            csrf = session["csrf"]
        with patch("app.Settings.from_env"), patch("app.SQLAssistant") as factory:
            assistant = factory.return_value
            assistant.ai_calls, assistant.ai_ms = 1, 0.0
            assistant.general_answer.return_value = None
            assistant.discover_schema.return_value = {"sales": {"orders": []}}
            assistant.query.return_value = QueryResult(["total"], [[75]], False, sql="SELECT SUM(amount) FROM sales.orders")
            assistant.complete.return_value = {"title": "Total", "summary": "The total is 75.", "findings": [], "actions": [], "limitations": []}
            response = client.post("/api/chat", json={"question": "Total sales"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(response.status_code, 200, response.json)
        report = client.get(f"/api/reports/{response.json['message']['report_id']}").json["document"]
        self.assertNotIn("sql", report)
        self.assertEqual(report["sources"], ["Configured database"])
        self.assertEqual(report["validation"]["label"], "High")

    def test_upload_select_analyze_export_without_database_or_ai_credentials(self):
        with patch("sql_assistant.SQLAssistant.connect") as mysql, patch("sql_assistant.AzureOpenAI") as ai:
            source = self.select_upload()
            sources = self.client.get("/api/sources", headers=self.headers).json["sources"]
            self.assertEqual(sources, [GENERAL_SOURCE, {"id": source, "label": "Sales / Sales"}])
            result = self.post("/api/chat", {"question": "Total Amount by Region", "mode": "analysis"})
            self.assertEqual(result.status_code, 200, result.json)
            report_id = result.json["message"]["report_id"]
            report = self.client.get(f"/api/reports/{report_id}", headers=self.headers).json["document"]
            self.assertIn("North: 25", report["summary"])
            self.assertIn("South: 50", report["summary"])
            self.assertIn("no AI request", report["processing"])
            export = self.client.get(f"/api/reports/{report_id}/xlsx", headers=self.headers)
            self.assertEqual(export.status_code, 200)
            denied = self.post("/api/chat", {"question": "Compare these results with last year"})
            self.assertEqual(denied.status_code, 422)
            mysql.assert_not_called()
            ai.assert_not_called()
            self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)
            self.assertEqual(self.client.get("/api/state", headers=self.headers).json["source"], "general")

    def test_retention_and_manual_deletion_remove_derived_data(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                source = self.select_upload()
                answer = self.post("/api/chat", {"question": "How many records?"})
                self.assertEqual(answer.status_code, 200, answer.json)
                report_id = answer.json["message"]["report_id"]
                if manual:
                    self.assertEqual(
                        self.post("/api/uploads/delete", {"source": source, "confirm": True}).status_code, 200,
                    )
                else:
                    with self.app.extensions["store"].connect() as db:
                        db.execute("UPDATE uploads SET expires=?", (time.time() - 1,))
                    self.app.extensions["uploads"].cleanup()
                self.assertEqual(self.client.get(f"/api/reports/{report_id}", headers=self.headers).status_code, 404)
                with self.client.session_transaction() as session:
                    self.headers["X-CSRF-Token"] = session["csrf"]
                self.assertEqual(self.post("/api/new", {"source": source}).status_code, 422)
                self.assertEqual(self.client.get("/api/sources", headers=self.headers).json["sources"], [GENERAL_SOURCE])
                with self.app.extensions["store"].connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 0)

    def test_rejects_bad_uploads_and_requires_csrf(self):
        self.assertEqual(self.upload(headers={"X-MS-TOKEN-AAD-ID-TOKEN": self.token()}).status_code, 403)
        for filename, content in (
            ("../private.xlsx", b"no"), ("macro.xlsm", b"no"), ("bad.xlsx", b"not a zip"),
            ("huge.xlsx", b"x" * (20 * 1024 * 1024 + 1)),
        ):
            with self.subTest(filename=filename):
                self.assertIn(self.upload(content, filename).status_code, (413, 422))
        for name in ("xl/vbaProject.bin", "xl/externalLinks/externalLink1.xml"):
            data = BytesIO(workbook_bytes())
            with ZipFile(data, "a") as archive:
                archive.writestr(name, "untrusted")
            self.assertEqual(self.upload(data.getvalue()).status_code, 422)
        with patch("private_workspace.MAX_UPLOADS", 1):
            self.assertEqual(self.upload().status_code, 201)
            self.assertEqual(self.upload().status_code, 422)

    def test_private_ui_discloses_processing_and_public_remains_unchanged(self):
        response = self.client.get("/", headers=self.headers)
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        page = response.get_data(as_text=True)
        for text in (
            'id="private-source"', 'id="attach-button"', 'id="bar-upload"', "24 hours",
            'id="allow-external-ai" type="checkbox" checked',
            "Azure OpenAI, using the deployment configured for this app",
            "Microsoft sign-in protects your data", 'href="/.auth/logout"',
            "Hands-free cleaning, charts, and summaries", "Open data story", 'id="insights"',
        ):
            self.assertIn(text, page)
        self.assertNotIn('id="workbook-upload"', page)
        public = create_app({**self.config, "PRIVATE_APP": False, "STORE_PATH": self.folder / "public.sqlite3"})
        client = public.test_client()
        response = client.get("/")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        public_page = response.get_data(as_text=True)
        self.assertNotIn('id="private-source"', public_page)
        self.assertNotIn('href="/.auth/logout"', public_page)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        self.assertEqual(client.post("/api/uploads", json={}, headers={"X-CSRF-Token": csrf}).status_code, 404)

    def test_workspace_summary_reports_selected_workbook(self):
        empty = self.client.get("/api/workspace", headers=self.headers).json
        self.assertIsNone(empty["workbook"])
        self.assertEqual(empty["stats"]["files"], 0)
        self.select_upload()
        summary = self.client.get("/api/workspace", headers=self.headers).json
        self.assertEqual(summary["workbook"]["filename"], "Sales.xlsx")
        self.assertEqual(summary["workbook"]["sheet"], "Sales")
        self.assertEqual(summary["workbook"]["rows"], 2)
        self.assertEqual(summary["workbook"]["columns"], 2)
        self.assertEqual(summary["workbook"]["sheets"], 1)
        self.assertEqual(summary["stats"]["files"], 1)
        answer = self.post("/api/chat", {"question": "How many records?"})
        self.assertEqual(answer.status_code, 200, answer.json)
        summary = self.client.get("/api/workspace", headers=self.headers).json
        self.assertEqual(summary["stats"]["reports"], 1)
        self.assertIsNotNone(summary["last_analysis"])
        with self.app.extensions["store"].connect() as db:
            db.execute("DELETE FROM upload_info")
        legacy = self.client.get("/api/workspace", headers=self.headers).json["workbook"]
        self.assertEqual((legacy["filename"], legacy["sheet"], legacy["sheets"], legacy["rows"]), ("Sales", "Sales", 1, None))

    def test_oversized_workbook_becomes_a_parquet_chat_source_with_every_sheet(self):
        book = Workbook()
        book.active.title = "README"
        book.active.append(["About", "Notes"])
        book.active.append(["Demo", "Small"])
        big = book.create_sheet("subscribers")
        big.append(["Region", "Amount"])
        for index in range(6):
            big.append(["North" if index % 2 else "South", index])
        content = BytesIO()
        book.save(content)
        book.close()
        with patch("private_workspace.MAX_CELLS", 10):
            response = self.upload(content.getvalue())
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual([item["label"] for item in response.json["sources"]],
                         ["Sales / README (Parquet)", "Sales / subscribers (Parquet)"])
        self.assertEqual([sheet["rows"] for sheet in response.json["parquet"]["sheets"]], [1, 6])
        listed = self.client.get("/api/sources", headers=self.headers).json["sources"]
        self.assertEqual(listed[1:], response.json["sources"])
        self.assertEqual(self.client.get("/api/story/files", headers=self.headers).json["files"], [])

    def test_expiry_is_exactly_24_hours_from_upload(self):
        uploads = self.app.extensions["uploads"]
        content = workbook_bytes()
        with patch("private_workspace.time.time", return_value=1000):
            source = uploads.add("Sales.xlsx", content)[0]["id"]
        with patch("private_workspace.time.time", return_value=1000 + 24 * 3600 - 0.01):
            self.assertEqual(uploads.check(source)[1], "Sales")
        with patch("private_workspace.time.time", return_value=1000 + 24 * 3600):
            with self.assertRaisesRegex(AssistantError, "expired"):
                uploads.check(source)
            self.assertEqual(uploads.sources(), [])

    def test_story_export_can_be_uploaded_analyzed_and_exported_again(self):
        data = b"Region,Amount,Date\nNorth,25,2024-01-15\nSouth,50,2024-02-15\n"
        uploaded = self.client.post(
            "/api/story/upload", data={"file": (BytesIO(data), "Sales.csv")},
            headers=self.headers,
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        identity = uploaded.json["id"]
        cleaned = self.post(f"/api/story/{identity}/clean", {"mode": "rules"})
        self.assertEqual(cleaned.status_code, 200, cleaned.json)
        exported = self.client.get(
            f"/api/story/{identity}/download?format=xlsx", headers=self.headers,
        )
        self.assertEqual(exported.status_code, 200)
        uploaded = self.upload(exported.data)
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        selected = self.post("/api/new", {"source": uploaded.json["sources"][0]["id"]})
        self.assertEqual(selected.status_code, 200, selected.json)
        answer = self.post("/api/chat", {"question": "How many records?"})
        self.assertEqual(answer.status_code, 200, answer.json)
        report_id = answer.json["message"]["report_id"]
        report = self.client.get(f"/api/reports/{report_id}", headers=self.headers)
        self.assertEqual(report.json["document"]["summary"], "Count: 2.")
        for extension, signature in (("xlsx", b"PK"), ("pdf", b"%PDF")):
            exported = self.client.get(f"/api/reports/{report_id}/{extension}", headers=self.headers)
            self.assertEqual(exported.status_code, 200)
            self.assertTrue(exported.data.startswith(signature))

    def test_streaming_workbook_without_dimensions_is_rerouted_before_full_load(self):
        book = Workbook(write_only=True)
        sheet = book.create_sheet("subscribers")
        sheet.append(["Region", "Amount"])
        for index in range(12):
            sheet.append(["North" if index % 2 else "South", index])
        content = BytesIO()
        book.save(content)
        book.close()
        with patch("private_workspace.MAX_CELLS", 10), patch("private_workspace.workbook", side_effect=AssertionError("slow full load")):
            response = self.upload(content.getvalue(), "Jio_Retention_Subscribers.xlsx")
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json["sources"][0]["label"], "Jio_Retention_Subscribers / subscribers (Parquet)")
        self.assertEqual(response.json["parquet"]["sheets"][0]["rows"], 12)

    def test_streaming_upload_enforces_total_cells_across_sheets(self):
        book = Workbook(write_only=True)
        for name in ("First", "Second"):
            sheet = book.create_sheet(name)
            sheet.append(["Region", "Amount"])
            sheet.append(["North", 25])
        content = BytesIO()
        book.save(content)
        book.close()
        with patch("private_workspace.MAX_CELLS", 8):
            self.assertEqual(self.upload(content.getvalue()).status_code, 201)
        with patch("private_workspace.MAX_CELLS", 7):
            rerouted = self.upload(content.getvalue())
        # Over the chat limit, the same bytes become a Parquet dataset instead of being rejected.
        self.assertEqual(rerouted.status_code, 201, rerouted.json)
        self.assertEqual([sheet["name"] for sheet in rerouted.json["parquet"]["sheets"]], ["First", "Second"])

    def test_workbook_structure_limits(self):
        for reason in ("worksheets", "columns", "cells"):
            with self.subTest(reason=reason):
                book = Workbook()
                if reason == "worksheets":
                    for index in range(20):
                        book.create_sheet(f"Sheet{index}")
                elif reason == "columns":
                    book.active.cell(row=1, column=129, value="Too wide")
                else:
                    book.active.append(["Region", "Amount"])
                    for index in range(10):
                        book.active.append(["North", index])
                data = BytesIO()
                book.save(data)
                book.close()
                with patch("private_workspace.MAX_CELLS", 5 if reason == "cells" else 1_000_000):
                    response = self.upload(data.getvalue())
                if reason == "cells":
                    # Too many cells for chat: converted to Parquet, which has no chat cell limit.
                    self.assertEqual(response.status_code, 201, response.json)
                    self.assertEqual(response.json["parquet"]["sheets"][0]["rows"], 10)
                    continue
                self.assertEqual(response.status_code, 422, response.json)
                expected = "worksheets" if reason == "worksheets" else "no readable table"
                self.assertIn(expected, response.json["error"])
        data = BytesIO(workbook_bytes())
        with ZipFile(data, "a") as archive:
            for index in range(2001):
                archive.writestr(f"extra/{index}", "")
        self.assertEqual(self.upload(data.getvalue()).status_code, 422)

    def test_database_requires_consent_before_connecting(self):
        private = create_app({
            **self.config, "PRIVATE_DATABASE_ENABLED": True, "PRIVATE_DB_NAME": "sales",
        })
        client = private.test_client()
        client.get("/", headers=self.headers)
        with client.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        self.assertEqual(client.post("/api/new", json={"source": "mysql"}, headers=headers).status_code, 200)
        with patch("app.ScopedSQLAssistant") as assistant, patch("app.Settings.from_env") as settings:
            response = client.post("/api/chat", json={"question": "Count records"}, headers=headers)
            self.assertEqual(response.status_code, 422, response.json)
            self.assertIn("allow Azure OpenAI", response.json["error"])
            assistant.assert_not_called()
            settings.assert_not_called()

    def test_general_requires_consent_and_uses_one_ai_call_without_data_access(self):
        with patch("app.Settings.from_env") as settings, patch.object(GeneralAssistant, "complete") as complete:
            denied = self.post("/api/chat", {"question": "Explain GMP"})
            self.assertEqual(denied.status_code, 422)
            settings.assert_not_called()
            complete.assert_not_called()
        settings = Settings("", "", "", "", "", 3306, "", "")
        with patch("app.Settings.from_env", return_value=settings), \
                patch.object(GeneralAssistant, "complete", return_value={"answer": "GMP means good manufacturing practice."}) as complete, \
                patch("sql_assistant.SQLAssistant.connect") as database, \
                patch("app.ExcelAssistant.__init__", return_value=None) as excel:
            response = self.post("/api/chat", {"question": "Explain GMP", "allow_external_ai": True})
            self.assertEqual(response.status_code, 200, response.json)
            complete.assert_called_once()
            self.assertIn("no database or workbook", complete.call_args.args[0][0]["content"])
            database.assert_not_called()
            excel.assert_not_called()
            denied = self.post("/api/chat", {"question": "Continue"})
            self.assertEqual(denied.status_code, 422)
            complete.assert_called_once()

    def test_general_history_is_separate_from_uploaded_data(self):
        self.select_upload()
        self.assertEqual(self.post("/api/chat", {"question": "Total Amount by Region"}).status_code, 200)
        self.assertEqual(self.post("/api/new", {"source": "general"}).status_code, 200)
        settings = Settings("", "", "", "", "", 3306, "", "")
        with patch("app.Settings.from_env", return_value=settings), \
                patch.object(GeneralAssistant, "complete", return_value={"answer": "An aggregate summarizes values."}) as complete:
            response = self.post("/api/chat", {"question": "Explain aggregates", "allow_external_ai": True})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertNotIn("North", str(complete.call_args))
            self.assertNotIn("Total Amount", str(complete.call_args))
            response = self.post("/api/chat", {"question": "Give an example", "allow_external_ai": True})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertIn("Explain aggregates", str(complete.call_args))

    def test_private_database_discovers_schema_once_per_answer(self):
        private = create_app({
            **self.config, "PRIVATE_DATABASE_ENABLED": True, "PRIVATE_DB_NAME": "sales",
        })
        client = private.test_client()
        client.get("/", headers=self.headers)
        with client.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        client.post("/api/new", json={"source": "mysql"}, headers=headers)
        with patch("app.Settings.from_env"), patch("app.ScopedSQLAssistant") as factory, \
                patch("app.analyze", return_value="There are two records.") as analyze:
            assistant = factory.return_value
            assistant.ai_calls, assistant.ai_ms = 1, 0.0
            assistant.general_answer.return_value = None
            assistant.discover_schema.return_value = {"sales": {"orders": ["amount"]}}
            response = client.post(
                "/api/chat", json={"question": "Count records", "allow_external_ai": True}, headers=headers,
            )
            self.assertEqual(response.status_code, 200, response.json)
            assistant.discover_schema.assert_called_once()
            self.assertEqual(analyze.call_args.args[3], {"sales": {"orders": ["amount"]}})
            assistant.close.assert_called_once()

    def test_temporary_files_removed_even_on_analysis_failure(self):
        source = self.select_upload()
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            with self.app.extensions["uploads"].open(source) as (selected, folder):
                path = folder / selected["filename"]
                self.assertTrue(path.is_file())
                raise RuntimeError("test failure")
        self.assertFalse(folder.exists())

    def test_conversations_and_reports_are_browser_session_scoped(self):
        self.select_upload()
        answer = self.post("/api/chat", {"question": "How many records?"})
        self.assertEqual(answer.status_code, 200, answer.json)
        report_id = answer.json["message"]["report_id"]
        with self.client.session_transaction() as session:
            chat_id = session["chat_id"]
        other = self.app.test_client()
        other.get("/", headers=self.headers)
        with other.session_transaction() as session:
            headers = {**self.headers, "X-CSRF-Token": session["csrf"]}
        self.assertEqual(other.get(f"/api/reports/{report_id}", headers=headers).status_code, 404)
        self.assertEqual(
            other.post("/api/chat/switch", json={"chat_id": chat_id}, headers=headers).status_code, 404,
        )


class PrivateDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings("", "", "", "", "test.invalid", 3306, "reader", "", require_tls=True)

    def test_scoped_read_only_grants_required_on_each_connection(self):
        for grants, allowed in (
            (["GRANT USAGE ON *.* TO `reader`@`%`", "GRANT SELECT, SHOW VIEW ON `sales`.* TO `reader`@`%`"], True),
            (["GRANT SELECT ON `sales`.`orders` TO `reader`@`%`"], True),
            (["GRANT ALL PRIVILEGES ON `sales`.* TO `reader`@`%`"], False),
            (["GRANT SELECT ON *.* TO `reader`@`%`"], False),
            (["GRANT SELECT ON `other`.* TO `reader`@`%`"], False),
            (["GRANT SELECT ON `sales`.* TO `reader`@`%` WITH GRANT OPTION"], False),
            (["GRANT `role` TO `reader`@`%`"], False),
            (["GRANT USAGE ON *.* TO `reader`@`%`"], False),
            (["GRANT USAGE ON *.* TO `reader`@`%` WITH GRANT OPTION",
              "GRANT SELECT ON `sales`.* TO `reader`@`%`"], False),
        ):
            with self.subTest(grants=grants):
                connection = MagicMock()
                connection.cursor.return_value.__enter__.return_value.fetchall.return_value = [(value,) for value in grants]
                with patch("sql_assistant.SQLAssistant.connect", return_value=connection):
                    assistant = ScopedSQLAssistant(self.settings, "sales")
                    if allowed:
                        self.assertIs(assistant.connect(), connection)
                        connection.close.assert_not_called()
                    else:
                        with self.assertRaises(AssistantError):
                            assistant.connect()
                        connection.close.assert_called_once()

    def test_schema_is_scoped_to_the_configured_database(self):
        assistant = ScopedSQLAssistant(self.settings, "sales")
        with patch("sql_assistant.SQLAssistant.discover_schema", return_value={"sales": {}, "other": {}}):
            self.assertEqual(assistant.discover_schema(), {"sales": {}})
        with patch("sql_assistant.SQLAssistant.discover_schema", return_value={"other": {}}):
            with self.assertRaisesRegex(AssistantError, "configured database"):
                assistant.discover_schema()

    def test_multiple_database_grants_are_exact_and_complete(self):
        expected = [
            r"GRANT SELECT ON `messy\_employees`.* TO `reader`@`%`",
            "GRANT SELECT, SHOW VIEW ON `co-pilot employees`.* TO `reader`@`%`",
        ]
        for grants, allowed in (
            (expected, True),
            (["GRANT SELECT ON `messy_employees`.`staff` TO `reader`@`%`", expected[1]], True),
            ([expected[0]], False),
            ([expected[0], "GRANT SHOW VIEW ON `co-pilot employees`.* TO `reader`@`%`"], False),
            (expected + ["GRANT SELECT ON `other`.* TO `reader`@`%`"], False),
            (expected + ["GRANT SELECT ON *.* TO `reader`@`%`"], False),
            (expected + ["GRANT UPDATE ON `co-pilot employees`.* TO `reader`@`%`"], False),
            ([expected[0], expected[1] + " WITH GRANT OPTION"], False),
            (expected + ["GRANT `role` TO `reader`@`%`"], False),
            (["GRANT SELECT ON `messy_employees`.* TO `reader`@`%`", expected[1]], False),
            (["GRANT SELECT ON `messyXemployees`.* TO `reader`@`%`", expected[1]], False),
        ):
            with self.subTest(grants=grants):
                connection = MagicMock()
                connection.cursor.return_value.__enter__.return_value.fetchall.return_value = [(g,) for g in grants]
                with patch("sql_assistant.SQLAssistant.connect", return_value=connection):
                    assistant = ScopedSQLAssistant(self.settings, ("messy_employees", "co-pilot employees"))
                    if allowed:
                        self.assertIs(assistant.connect(), connection)
                        connection.close.assert_not_called()
                    else:
                        with self.assertRaises(AssistantError):
                            assistant.connect()
                        connection.close.assert_called_once()

    def test_multiple_database_schema_is_complete_and_allowlisted(self):
        assistant = ScopedSQLAssistant(self.settings, ("messy_employees", "co-pilot employees"))
        schema = {"messy_employees": {"staff": []}, "co-pilot employees": {"staff": []}}
        with patch("sql_assistant.SQLAssistant.discover_schema", return_value={**schema, "other": {"secrets": []}}):
            self.assertEqual(assistant.discover_schema(), schema)
        with patch("sql_assistant.SQLAssistant.discover_schema", return_value={"messy_employees": {}}):
            with self.assertRaisesRegex(AssistantError, "configured database"):
                assistant.discover_schema()

    def test_quoted_database_names_are_not_patterns(self):
        assistant = ScopedSQLAssistant(self.settings, ("sales`archive", "quality+records"))
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [
            ("GRANT SELECT ON `sales``archive`.* TO `reader`@`%`",),
            ("GRANT SELECT ON `quality+records`.* TO `reader`@`%`",),
        ]
        with patch("sql_assistant.SQLAssistant.connect", return_value=connection):
            self.assertIs(assistant.connect(), connection)

    def test_cross_database_select_is_limited_to_the_allowlist(self):
        schema = {
            name: {"staff": [{"name": "id", "type": "int", "key": "PRI"}]}
            for name in ("messy_employees", "co-pilot employees")
        }
        query = validate_query(
            "SELECT a.id FROM `messy_employees`.staff a "
            "JOIN `co-pilot employees`.staff b ON a.id = b.id",
            schema,
        )
        self.assertIn("LIMIT", query)
        for query in (
            "SELECT * FROM other.staff",
            "SELECT a.id FROM `messy_employees`.staff a JOIN other.staff b ON a.id = b.id",
            "DELETE FROM `co-pilot employees`.staff",
        ):
            with self.subTest(query=query), self.assertRaises(QueryRejected):
                validate_query(query, schema)

    def test_tls_and_database_name_required(self):
        for settings, name in (
            (replace(self.settings, require_tls=False), "sales"),
            (replace(self.settings, unix_socket="/local/mysql.sock"), "sales"),
            (self.settings, ""),
            (self.settings, []),
            (self.settings, ["sales", "sales"]),
            (self.settings, ["sales", "mysql"]),
            (self.settings, ["sales", None]),
            (self.settings, ["sales/other"]),
            (self.settings, ["sales\x00"]),
        ):
            with self.assertRaises(AssistantError):
                ScopedSQLAssistant(settings, name)

    def test_local_tcp_mode_is_explicit_and_requires_loopback(self):
        local_settings = replace(
            self.settings, host="127.0.0.1", require_tls=False, unix_socket=""
        )
        with self.assertRaises(AssistantError):
            ScopedSQLAssistant(local_settings, "sales")
        self.assertEqual(
            ScopedSQLAssistant(local_settings, "sales", local_tcp=True).database_names,
            ("sales",),
        )
        for settings in (
            replace(local_settings, host="localhost"),
            replace(local_settings, host="127.0.0.1", unix_socket="/tmp/mysql.sock"),
            replace(local_settings, host="127.0.0.1", require_tls=True),
        ):
            with self.subTest(settings=settings):
                with self.assertRaises(AssistantError):
                    ScopedSQLAssistant(settings, "sales", local_tcp=True)

    def test_general_sql_review_is_not_executed_or_speculatively_transformed(self):
        assistant = GeneralAssistant(self.settings)
        with patch.object(assistant, "complete", return_value={"answer": "The aliases rename the output columns."}) as complete, \
                patch("sql_assistant.SQLAssistant.connect") as database:
            answer = assistant.general_answer(
                "SELECT name AS employee_name, salary AS monthly_salary FROM employees_messy;", [],
            )
            self.assertIn("aliases", answer)
            complete.assert_called_once()
            prompt = complete.call_args.args[0][0]["content"]
            self.assertIn("Do not recommend TRIM, CAST, REPLACE, or division by 12 without evidence", prompt)
            database.assert_not_called()
            with self.assertRaisesRegex(AssistantError, "does not execute"):
                assistant.connect()
            database.assert_not_called()
