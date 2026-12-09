import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app import create_app
from powerbi import PowerBI, PowerBIConfig, status_answer
from sql_assistant import AssistantError

TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
OWNER = "33333333-3333-4333-8333-333333333333"
WORKSPACE = "44444444-4444-4444-8444-444444444444"
REPORT = "55555555-5555-4555-8555-555555555555"
DATASET = "66666666-6666-4666-8666-666666666666"
REPORT_2 = "77777777-7777-4777-8777-777777777777"
SECRET = "super-secret-client-value"
EMBED_URL = f"https://app.powerbi.com/reportEmbed?reportId={REPORT}&groupId={WORKSPACE}"


def settings(**extra):
    values = {
        "PBI_TENANT_ID": TENANT, "PBI_CLIENT_ID": CLIENT, "PBI_CLIENT_SECRET": SECRET, "PBI_WORKSPACE_ID": WORKSPACE,
        "PBI_DASHBOARDS": json.dumps([
            {"key": "financial", "report_id": REPORT, "dataset_id": DATASET, "rls_roles": ["RegionalUser"]},
            {"key": "executive", "title": "Board view", "report_id": REPORT_2, "dataset_id": DATASET},
        ]),
    }
    values.update(extra)
    return values


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.embed_url = EMBED_URL
        self.refresh_status = 202
        self.token_status = 200

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        if url.endswith("/oauth2/v2.0/token"):
            return self.token_status, {"access_token": "aad-token", "expires_in": 3600} if self.token_status == 200 else {}
        if method == "GET" and "/refreshes" in url:
            return 200, {"value": [{"status": "Completed", "refreshType": "ViaApi", "startTime": "a", "endTime": "b"}]}
        if method == "GET":
            return 200, {"embedUrl": self.embed_url}
        if url.endswith("/GenerateToken"):
            return 200, {"token": "embed-token", "expiration": "2030-01-01T00:00:00Z"}
        if url.endswith("/refreshes"):
            return self.refresh_status, {}
        return 404, {}


class PowerBIClientTests(unittest.TestCase):
    def client(self, **extra):
        transport = FakeTransport()
        clock = SimpleNamespace(now=1000.0)
        service = PowerBI(PowerBIConfig.from_config(settings(**extra)), transport, lambda: clock.now)
        return service, transport, clock

    def test_configuration_is_optional_but_never_half_configured(self):
        self.assertFalse(PowerBIConfig.from_config({}).configured)
        with self.assertLogs("powerbi", level="WARNING") as logs:
            self.assertFalse(PowerBIConfig.from_config({"PBI_TENANT_ID": TENANT}).configured)  # mid-setup never blocks startup
        self.assertIn("PBI_CLIENT_ID", logs.output[0])
        for bad in (
            settings(PBI_TENANT_ID="not-a-guid"),
            settings(PBI_DASHBOARDS="not json"),
            settings(PBI_DASHBOARDS="[]"),
            settings(PBI_DASHBOARDS=json.dumps([{"key": "A b", "report_id": REPORT, "dataset_id": DATASET}])),
            settings(PBI_DASHBOARDS=json.dumps([{"key": "x", "report_id": REPORT, "dataset_id": DATASET}] * 2)),
        ):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ValueError):
                PowerBIConfig.from_config(bad)
        config = PowerBIConfig.from_config(settings())
        self.assertTrue(config.configured)
        self.assertEqual([d.title for d in config.dashboards], ["Financial Dashboard", "Board view"])
        self.assertNotIn(SECRET, repr(config))

    def test_user_env_template_names_placeholders_default_report_rls_toggle_and_key_vault(self):
        template = {
            "PBI_TENANT_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx", "PBI_CLIENT_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
            "PBI_CLIENT_SECRET": "REPLACE_WITH_KEYVAULT_SECRET", "PBI_WORKSPACE_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
            "PBI_REPORT_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx", "PBI_DATASET_ID": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
            "KEYVAULT_NAME": "sagepilot-kv", "KEYVAULT_SECRET_NAME": "powerbi-client-secret",
            "AUTO_REFRESH": "true", "ENABLE_RLS": "true",
        }
        self.assertFalse(PowerBIConfig.from_config(template).configured)  # unfilled template never blocks startup
        filled = {**template, "PBI_TENANT_ID": TENANT, "PBI_CLIENT_ID": CLIENT, "PBI_WORKSPACE_ID": WORKSPACE,
                  "PBI_REPORT_ID": REPORT, "PBI_DATASET_ID": DATASET}
        config = PowerBIConfig.from_config(filled)
        self.assertTrue(config.configured)
        self.assertEqual([(d.key, d.report_id, d.dataset_id) for d in config.dashboards], [("default", REPORT, DATASET)])
        self.assertEqual((config.secret, config.vault, config.vault_secret), ("", "sagepilot-kv", "powerbi-client-secret"))
        self.assertFalse(PowerBIConfig.from_config({**filled, "AUTO_REFRESH": "false"}).auto_refresh)
        with self.assertLogs("powerbi", level="WARNING"):
            self.assertFalse(PowerBIConfig.from_config({**filled, "KEYVAULT_NAME": ""}).configured)
        with self.assertRaisesRegex(ValueError, "Key Vault names"):
            PowerBIConfig.from_config({**filled, "KEYVAULT_NAME": "bad name!"})

    def test_key_vault_secret_is_read_lazily_once_and_used_for_sign_in(self):
        fetched = []
        transport = FakeTransport()
        config = PowerBIConfig.from_config(settings(PBI_CLIENT_SECRET="REPLACE_WITH_KEYVAULT_SECRET", KEYVAULT_NAME="sagepilot-kv",
                                                    KEYVAULT_SECRET_NAME="powerbi-client-secret"))
        service = PowerBI(config, transport, secret_fetcher=lambda vault, name: fetched.append((vault, name)) or "vault-secret")
        self.assertEqual(fetched, [])  # nothing is read at startup
        service.refresh_status("financial")
        service._token = ("", 0.0)
        service.refresh_status("financial")
        self.assertEqual(fetched, [("sagepilot-kv", "powerbi-client-secret")])
        token_call = next(call for call in transport.calls if call[1].endswith("/token"))
        self.assertIn(b"client_secret=vault-secret", token_call[3])

        def broken(vault, name):
            raise AssistantError("The Power BI client secret could not be read from Key Vault. Check the vault access policy.")
        failing = PowerBI(config, FakeTransport(), secret_fetcher=broken)
        with self.assertRaisesRegex(AssistantError, "Key Vault"):
            failing.embed("financial", "a@example.com")
        direct = PowerBI(PowerBIConfig.from_config(settings(KEYVAULT_NAME="sagepilot-kv", KEYVAULT_SECRET_NAME="x")), FakeTransport(),
                         secret_fetcher=broken)
        direct.refresh_status("financial")  # an explicit PBI_CLIENT_SECRET wins; the vault is never contacted

    def test_enable_rls_false_issues_unrestricted_tokens(self):
        service, transport, _ = self.client(ENABLE_RLS="false")
        service.embed("financial", "")
        sent = json.loads(next(body for _, url, _, body in transport.calls if url.endswith("/GenerateToken")))
        self.assertNotIn("identities", sent)
        self.assertFalse(service.public_dashboards()[0]["rls"])

    def test_sign_in_token_is_cached_and_failures_do_not_leak_secrets(self):
        service, transport, clock = self.client()
        service.refresh_status("financial")
        service.refresh_status("financial")
        self.assertEqual(sum(url.endswith("/token") for _, url, _, _ in transport.calls), 1)
        clock.now += 4000
        service.refresh_status("financial")
        self.assertEqual(sum(url.endswith("/token") for _, url, _, _ in transport.calls), 2)
        service, transport, _ = self.client()
        transport.token_status = 401
        with self.assertRaises(AssistantError) as failure:
            service.embed("financial", "user@example.com")
        self.assertNotIn(SECRET, str(failure.exception))

    def test_embed_is_view_only_and_applies_row_level_security_only_when_roles_exist(self):
        service, transport, _ = self.client()
        result = service.embed("financial", "analyst@example.com")
        self.assertEqual(result["token"], "embed-token")
        sent = json.loads(next(body for _, url, _, body in transport.calls if url.endswith("/GenerateToken")))
        self.assertEqual(sent["accessLevel"], "View")
        self.assertEqual(sent["identities"], [{"username": "analyst@example.com", "roles": ["RegionalUser"], "datasets": [DATASET]}])
        service.embed("executive", "analyst@example.com")
        sent = json.loads([body for _, url, _, body in transport.calls if url.endswith("/GenerateToken")][-1])
        self.assertNotIn("identities", sent)
        with self.assertRaisesRegex(AssistantError, "signed-in user"):
            service.embed("financial", "")
        with self.assertRaisesRegex(AssistantError, "not configured"):
            service.embed("unknown", "a@example.com")

    def test_embed_rejects_report_urls_outside_power_bi(self):
        service, transport, _ = self.client()
        for url in ("https://evil.example/reportEmbed", "http://app.powerbi.com/reportEmbed", None):
            transport.embed_url = url
            with self.subTest(url=url), self.assertRaises(AssistantError):
                service.embed("financial", "a@example.com")
        self.assertFalse(any(call[1].endswith("/GenerateToken") for call in transport.calls))

    def test_refresh_dedupes_datasets_skips_rapid_repeats_and_reports_failures(self):
        service, transport, clock = self.client()
        first = service.refresh()
        self.assertEqual([(r["status"]) for r in first], ["queued"])  # both dashboards share one dataset
        self.assertEqual(sum(url.endswith("/refreshes") and method == "POST" for method, url, _, _ in transport.calls), 1)
        self.assertEqual(service.refresh("financial")[0]["status"], "skipped")
        clock.now += 200
        self.assertEqual(service.refresh("financial")[0]["status"], "queued")
        clock.now += 200
        transport.refresh_status = 429
        failed = service.refresh("financial")[0]
        self.assertEqual(failed["status"], "failed")
        self.assertIn("daily limit", failed["detail"])
        transport.refresh_status = 202
        self.assertEqual(service.refresh("financial")[0]["status"], "queued")  # failure did not start the cooldown

    def test_refresh_status_returns_latest_history(self):
        service, _, _ = self.client()
        self.assertEqual(service.refresh_status("financial")["latest"]["status"], "Completed")

    def test_parquet_is_published_with_catalog_and_upload_automation_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, zone = Path(tmp) / "src", Path(tmp) / "zone"
            (source / "sheet-00").mkdir(parents=True)
            (source / "sheet-00" / "part-00000.parquet").write_bytes(b"PAR1")
            (source / "dataset.json").write_text("{}")
            service, transport, _ = self.client(PBI_ANALYTICS_DIR=str(zone))
            outcome = service.on_dataset_ready(source, "Big Sales!", {"source_bytes": 9, "parquet_bytes": 4, "sheets": [{"name": "S"}]})
            self.assertEqual(outcome["published"], 1)
            self.assertEqual(outcome["refresh"][0]["status"], "queued")
            self.assertEqual((zone / "Big_Sales" / "sheet-00" / "part-00000.parquet").read_bytes(), b"PAR1")
            catalog = json.loads((zone / "catalog.json").read_text())
            self.assertEqual(catalog["Big_Sales"]["sheets"], ["S"])
            transport.token_status = 500
            service._token = ("", 0.0)
            service._refreshed.clear()
            self.assertIn("refresh_error", service.on_dataset_ready(source, "Again", {}))
            unconfigured = PowerBI(PowerBIConfig.from_config({}), transport)
            self.assertEqual(unconfigured.on_dataset_ready(source, "x"), {"published": 0, "refresh": []})


class PowerBIRouteTests(unittest.TestCase):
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
        keys = patch.object(jwt.PyJWKClient, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=self.key.public_key()))
        keys.start()
        self.addCleanup(keys.stop)

    def private(self, **extra):
        app = create_app({
            "TESTING": True, "PRIVATE_APP": True, "PRIVATE_TENANT_ID": TENANT, "PRIVATE_CLIENT_ID": CLIENT,
            "PRIVATE_OWNER_ID": OWNER, "STORE_PATH": self.folder / "p.sqlite3", "LOG_DIR": self.folder / "logs", **extra,
        })
        client = app.test_client()
        now = int(time.time())
        token = jwt.encode({
            "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": CLIENT, "tid": TENANT, "oid": OWNER,
            "sub": "owner", "iat": now, "nbf": now, "exp": now + 3600,
        }, self.key, algorithm="RS256")
        headers = {"X-MS-TOKEN-AAD-ID-TOKEN": token}
        self.assertEqual(client.get("/", headers=headers).status_code, 200)
        with client.session_transaction() as session:
            headers["X-CSRF-Token"] = session["csrf"]
        return app, client, headers

    def test_unconfigured_page_explains_setup_and_api_is_blocked(self):
        app, client, headers = self.private()
        page = client.get("/dashboards", headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn("https://app.powerbi.com", page.headers["Content-Security-Policy"])
        self.assertIn("vendor/powerbi.min.js", page.get_data(as_text=True))
        sdk = client.get("/static/vendor/powerbi.min.js", headers=headers)
        self.assertEqual(sdk.status_code, 200)
        self.assertIn(b"powerbi-client", sdk.data[:200])
        self.assertIn("frame-src 'self';", client.get("/", headers=headers).headers["Content-Security-Policy"])
        home = client.get("/", headers=headers).get_data(as_text=True)
        self.assertIn('id="powerbi-badge" class="pbi-badge pbi-off"', home)
        self.assertIn("Power BI not connected", home)
        status = client.get("/api/powerbi/status", headers=headers).json
        self.assertFalse(status["enabled"])
        self.assertEqual(client.get("/api/powerbi/embed/financial", headers=headers).status_code, 409)
        self.assertEqual(client.post("/api/powerbi/refresh", json={}, headers=headers).status_code, 409)

    def test_configured_routes_embed_refresh_and_never_expose_the_client_secret(self):
        app, client, headers = self.private(**settings(PBI_RLS_USERNAME="rls.user@example.com"))
        transport = FakeTransport()
        app.extensions["powerbi"].transport = transport
        status = client.get("/api/powerbi/status", headers=headers).json
        self.assertTrue(status["enabled"])
        self.assertEqual([d["key"] for d in status["dashboards"]], ["financial", "executive"])
        home = client.get("/", headers=headers).get_data(as_text=True)
        self.assertIn('class="pbi-badge pbi-on"', home)
        self.assertIn('aria-label="Power BI enabled"', home)
        embed = client.get("/api/powerbi/embed/financial", headers=headers)
        self.assertEqual(embed.status_code, 200, embed.json)
        self.assertEqual(embed.json["token"], "embed-token")
        sent = json.loads(next(body for _, url, _, body in transport.calls if url.endswith("/GenerateToken")))
        self.assertEqual(sent["identities"][0]["username"], "rls.user@example.com")
        self.assertEqual(client.get("/api/powerbi/embed/unknown", headers=headers).status_code, 422)
        refresh = client.post("/api/powerbi/refresh", json={"dashboard": "financial"}, headers=headers)
        self.assertEqual(refresh.json["results"][0]["status"], "queued")
        self.assertEqual(client.post("/api/powerbi/refresh", json={"dashboard": 5}, headers=headers).status_code, 400)
        self.assertEqual(client.get("/api/powerbi/refresh/financial", headers=headers).json["latest"]["status"], "Completed")
        everything = " ".join(
            response.get_data(as_text=True)
            for response in (client.get("/dashboards", headers=headers), client.get("/api/powerbi/status", headers=headers), embed)
        )
        self.assertNotIn(SECRET, everything)
        self.assertNotIn("aad-token", everything)

    def test_chat_answers_power_bi_connection_questions_from_real_settings(self):
        from private_workspace import GeneralAssistant
        from sql_assistant import Settings
        blank = Settings("", "", "", "", "", 3306, "", "")
        for extra, expected in (({}, "Not yet"), (settings(), "Yes. Power BI is set up")):
            app, client, headers = self.private(**extra)
            with patch("app.Settings.from_env", return_value=blank), \
                    patch.object(GeneralAssistant, "complete", side_effect=AssertionError("must not call the model")):
                reply = client.post("/api/chat", json={"question": "are you connected to pbi", "allow_external_ai": True}, headers=headers)
            self.assertEqual(reply.status_code, 200, reply.json)
            self.assertIn(expected, reply.json["message"]["content"])
        self.assertIn("Board view", reply.json["message"]["content"])
        for other in ("How do I connect Power BI Desktop to SQL?", "What is a DAX measure in Power BI?", "Is my sales total correct?"):
            self.assertIsNone(status_answer(other, app.extensions["powerbi"]), other)
        self.assertIn("private workspace", status_answer("are you connected to powerbi", None))
        self.assertIsNone(status_answer("What is 2 + 2?", None))

    def test_public_site_answers_power_bi_questions_without_database_or_ai(self):
        public = create_app({"TESTING": True, "PRIVATE_APP": False, "STORE_PATH": self.folder / "pub2.sqlite3", "LOG_DIR": self.folder / "p2logs"})
        client = public.test_client()
        client.get("/")
        with client.session_transaction() as session:
            csrf = session["csrf"]
        with patch("app.Settings.from_env"), patch("app.SQLAssistant") as factory:
            reply = client.post("/api/chat", json={"question": "are you connected to powerbi"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(reply.status_code, 200, reply.json)
        self.assertIn("not turned on for this site", reply.json["message"]["content"])
        factory.return_value.discover_schema.assert_not_called()
        factory.return_value.complete.assert_not_called()

    def test_link_out_mode_shows_a_link_badge_and_status_without_embedding(self):
        url = "https://app.powerbi.com/groups/me/reports/abc"
        app, client, headers = self.private(PBI_REPORT_URL=url, PBI_REPORT_TITLE="Sales report")
        status = client.get("/api/powerbi/status", headers=headers).json
        self.assertEqual((status["enabled"], status["mode"], status["link"]), (False, "link", {"url": url, "title": "Sales report"}))
        home = client.get("/", headers=headers).get_data(as_text=True)
        self.assertIn('class="pbi-badge pbi-link"', home)
        self.assertIn('aria-label="Power BI linked"', home)
        page = client.get("/dashboards", headers=headers).get_data(as_text=True)
        self.assertIn('id="dashboard-link-open"', page)
        self.assertIn('rel="noopener noreferrer"', page)
        self.assertEqual(client.get("/api/powerbi/embed/financial", headers=headers).status_code, 409)
        self.assertIn("Partly", status_answer("are you connected to pbi", app.extensions["powerbi"]))
        full = PowerBIConfig.from_config(settings(PBI_REPORT_URL=url))
        self.assertTrue(full.configured)  # embedding wins when fully configured
        self.assertFalse(PowerBI(full, FakeTransport()).link_mode)

    def test_link_url_must_be_an_https_power_bi_address(self):
        for bad in ("http://app.powerbi.com/x", "https://evil.example/x", "https://user:pw@app.powerbi.com/x", "javascript:alert(1)"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                PowerBIConfig.from_config({"PBI_REPORT_URL": bad})
        self.assertEqual(PowerBIConfig.from_config({"PBI_REPORT_URL": "https://app.fabric.microsoft.com/x"}).report_url,
                         "https://app.fabric.microsoft.com/x")

    def test_requires_sign_in_and_csrf_and_is_absent_from_the_public_app(self):
        app, client, headers = self.private(**settings())
        for path in ("/dashboards", "/api/powerbi/status", "/api/powerbi/embed/financial"):
            self.assertEqual(client.get(path).status_code, 401, path)
        no_csrf = {key: value for key, value in headers.items() if key != "X-CSRF-Token"}
        self.assertEqual(client.post("/api/powerbi/refresh", json={}, headers=no_csrf).status_code, 403)
        public = create_app({"TESTING": True, "PRIVATE_APP": False, "STORE_PATH": self.folder / "pub.sqlite3", "LOG_DIR": self.folder / "plogs", **settings()})
        pub = public.test_client()
        pub.get("/")
        for path in ("/dashboards", "/api/powerbi/status"):
            self.assertEqual(pub.get(path).status_code, 404, path)
        self.assertNotIn("Dashboards", pub.get("/").get_data(as_text=True))
        self.assertNotIn("powerbi-badge", pub.get("/").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
