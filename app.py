from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import logging
import json
import pandas as pd
import pymysql
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any
from tempfile import TemporaryDirectory
from uuid import uuid4

from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_file, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException

from analysis_reports import analyze, answer_document, build_pdf, chart_svg, hide_database_identifiers, pdf_document
import data_story as story
import desktop_files as desktop
from app_logging import LOG_CONTEXT, configure_logging, configured_secrets
from mailer import DeliveryUncertain, email_ready, send_report, validate_recipient
from ocr import extract_text
import parquet_store
import predict_api
from parquet_assistant import ParquetAssistant
from powerbi import PowerBI, PowerBIConfig, status_answer
from excel_assistant import CombinedAssistant, ExcelAssistant, excel_folder, excel_sources, export_excel, selected_source
from privacy import protect_text
from private_workspace import GeneralAssistant, MicrosoftIdentity, ScopedSQLAssistant, Uploads, WorkbookTooLarge, validate_database_scope
from excel_assistant import MAX_CELLS, MAX_FILE_BYTES
from sql_assistant import AssistantError, DemoSQLAssistant, QueryPlan, Settings, SQLAssistant, read_config
from storage import ConversationDeletedError, Store
from telemetry import configure_telemetry, traced_agent

LOGGER = logging.getLogger(__name__)
CHUNK_BYTES = 2 * 1024 * 1024
CHUNK_LIFETIME = 3600
MAX_EXPANDED_UPLOAD = 200 * 1024 * 1024
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.ERROR)


class SessionCookies(SecureCookieSessionInterface):
    def get_cookie_secure(self, app: Flask) -> bool:
        return request.is_secure


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(MAX_CONTENT_LENGTH=16384, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", ENABLE_EXCEL=False)
    if test_config:
        app.config.update(test_config)
    runtime_config = read_config()
    def private_flag(name: str) -> bool:
        value = str(app.config.get(name, runtime_config.get(name, "false"))).lower()
        if value not in {"true", "false", "1", "0"}:
            raise ValueError(f"{name} must be true or false.")
        return value in {"true", "1"}

    azure_private_mode = private_flag("PRIVATE_APP")
    local_mode = private_flag("LOCAL_APP")
    if azure_private_mode and local_mode:
        raise ValueError("Azure private and local modes must run separately.")
    private_mode = azure_private_mode or local_mode
    database_enabled = (
        (azure_private_mode and private_flag("PRIVATE_DATABASE_ENABLED"))
        or (local_mode and private_flag("LOCAL_DATABASE_ENABLED"))
    )
    database_name = str(app.config.get("PRIVATE_DB_NAME", runtime_config.get("PRIVATE_DB_NAME", "")))
    database_names: tuple[str, ...] = ()
    demo_setting = app.config.get("DEMO_MODE", runtime_config.get("DEMO_MODE", "false"))
    demo_mode = demo_setting is True or str(demo_setting).strip().lower() in {"1", "true", "yes", "on"}
    if private_mode and demo_mode:
        raise ValueError("Private and public demo modes must run in separate apps.")
    if database_enabled:
        if local_mode:
            scope_json = app.config.get("LOCAL_DB_NAMES", runtime_config.get("LOCAL_DB_NAMES", ""))
            try:
                scope = json.loads(scope_json) if isinstance(scope_json, str) else scope_json
                if not isinstance(scope, list):
                    raise ValueError("LOCAL_DB_NAMES must be a JSON array of database names.")
            except (ValueError, TypeError) as error:
                LOGGER.error("Invalid LOCAL_DB_NAMES configuration")
                raise ValueError("Configure LOCAL_DB_NAMES as a JSON array of database names.") from error
        else:
            scope_json = app.config.get("PRIVATE_DB_NAMES", runtime_config.get("PRIVATE_DB_NAMES", ""))
            try:
                if scope_json:
                    if database_name:
                        raise ValueError("Set only one of PRIVATE_DB_NAME or PRIVATE_DB_NAMES.")
                    scope = json.loads(scope_json)
                    if not isinstance(scope, list):
                        raise ValueError("PRIVATE_DB_NAMES must be a JSON array of database names.")
                else:
                    scope = database_name
            except (AssistantError, ValueError, TypeError) as error:
                LOGGER.error("Invalid PRIVATE_DB_NAME / PRIVATE_DB_NAMES configuration")
                raise ValueError("Configure PRIVATE_DB_NAME or a valid PRIVATE_DB_NAMES JSON array, not both.") from error
        try:
            database_names = validate_database_scope(scope)
        except AssistantError as error:
            LOGGER.error("Invalid configured database scope")
            if local_mode:
                raise ValueError("Configure a nonempty LOCAL_DB_NAMES list of distinct, non-system databases.") from error
            raise ValueError(
                "Configure PRIVATE_DB_NAME or a valid PRIVATE_DB_NAMES JSON array, not both."
            ) from error
    microsoft = MicrosoftIdentity(*[
        str(app.config.get(key, runtime_config.get(key, "")))
        for key in ("PRIVATE_TENANT_ID", "PRIVATE_CLIENT_ID", "PRIVATE_OWNER_ID")
    ]) if azure_private_mode else None
    if private_mode:
        app.config["ENABLE_EXCEL"] = True
    demo_database_path = Path(
        app.config.get("DEMO_SQLITE_PATH")
        or runtime_config.get("DEMO_SQLITE_PATH")
        or "/home/sage-pilot/demo.sqlite3"
    )
    debug_setting = app.config.get("DEBUG_LOGGING", runtime_config.get("APP_DEBUG", "false"))
    debug_logging = debug_setting is True or str(debug_setting).strip().lower() in {"1", "true", "yes", "on"}
    log_directory = Path(app.config.get("LOG_DIR") or Path(app.root_path) / "logs")
    configure_logging(log_directory, debug=debug_logging, secrets=configured_secrets(runtime_config))
    LOGGER.info(
        "Application logging initialized",
        extra={"action": "application.start", "status": "ready"},
    )
    configure_telemetry(app, runtime_config)
    store_path = app.config.get("STORE_PATH") or os.environ.get("STORE_PATH") or Path(app.instance_path) / "studio.sqlite3"
    store = Store(Path(store_path))
    app.config["SECRET_KEY"] = app.config.get("SECRET_KEY") or store.secret()
    app.extensions["store"] = store
    stories = story.StoryStore(store)
    story_jobs = story.UploadJobs()
    app.extensions["stories"] = stories
    uploads = Uploads(store) if private_mode else None
    parquet_sets = parquet_store.ParquetDatasets(
        store, float(runtime_config.get("PARQUET_RETENTION_DAYS") or 7)
    ) if private_mode else None
    parquet_threshold = int(app.config.get("PARQUET_THRESHOLD_BYTES") or parquet_store.threshold_bytes(runtime_config))
    if parquet_sets:
        app.extensions["parquet"] = parquet_sets
    powerbi = PowerBI(PowerBIConfig.from_config({
        **runtime_config, **{key: value for key, value in app.config.items() if str(key).startswith("PBI_")},
    })) if private_mode else None
    app.extensions["powerbi"] = powerbi

    @app.context_processor
    def powerbi_flags():
        return {"powerbi_available": powerbi is not None, "powerbi_state": powerbi.state if powerbi else "off"}
    if uploads:
        app.extensions["uploads"] = uploads
        if not app.config.get("TESTING"):
            uploads.start_cleanup()
    app.session_interface = SessionCookies()
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

    def chat_id() -> str:
        if private_mode and "chat_id" in session and not store.chat_exists(session["chat_id"]):
            session.pop("chat_id")
        if (
            not app.config["ENABLE_EXCEL"]
            and "chat_id" in session
            and store.chat_source(session["chat_id"]) != "mysql"
        ):
            LOGGER.info("Starting database conversation instead of disabled Excel conversation")
            session.pop("chat_id")
        if "chat_id" not in session:
            session["chat_id"] = uuid4().hex
            session.setdefault("csrf", secrets.token_urlsafe(32))
            if private_mode:
                store.create_chat(session["chat_id"], "general")
        known = session.get("chat_ids", [])
        if session["chat_id"] not in known:
            session["chat_ids"] = (known + [session["chat_id"]])[-20:]
        return session["chat_id"]

    def log_event(
        action: str,
        status: str,
        *,
        level: int = logging.INFO,
        **details: object,
    ) -> None:
        fields = " ".join(f"{key}={value}" for key, value in details.items())
        LOGGER.log(
            level,
            fields or "-",
            extra={"action": action, "status": status},
        )

    def set_action(action: str, **details: object) -> None:
        g.log_action = action
        g.log_details = details
        LOG_CONTEXT.set({**LOG_CONTEXT.get(), "action": action, "status": "started"})

    def owner() -> bool:
        if private_mode:
            return bool(getattr(g, "private_identity", None))
        password = read_config().get("OWNER_PASSWORD", "")
        if len(password) < 16:
            return False
        expected = hmac.new(app.secret_key.encode(), password.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(session.get("owner", ""), expected)

    def rate_limit(action: str, maximum: int, seconds: int = 60) -> None:
        if app.config.get("TESTING"):
            return
        address = request.remote_addr or ""
        if address in {"127.0.0.1", "::1"}:
            address = request.headers.get("CF-Connecting-IP", address)
        key = hmac.new(app.secret_key.encode(), address.encode(), hashlib.sha256).hexdigest()
        if not store.allow(action + key, maximum, seconds):
            LOGGER.warning("Request rate limit reached")
            abort(429, description="Too many requests. Please wait and try again.")

    def workbook_source(source: str) -> str | None:
        """The uploaded-worksheet part of a source, including combined analyses."""
        part = source[len("combined:"):] if source.startswith("combined:") else source
        return part if uploads and part.startswith("upload:") else None

    def get_report(report_id: str) -> dict[str, Any]:
        if uploads:
            workbook = workbook_source(store.chat_source(chat_id()))
            if workbook:
                uploads.check(workbook)
        report = store.report(report_id, chat_id())
        if report is None:
            abort(404, description="Report not found in this conversation.")
        return report

    @app.before_request
    def protect_requests():
        if local_mode:
            host = request.host.partition(":")[0].lower()
            if request.remote_addr not in {"127.0.0.1", "::1"} or host not in {"localhost", "127.0.0.1", "::1"}:
                abort(403, description="This local Sage workspace is available only on this computer.")
        if microsoft:
            token = request.headers.get("X-MS-TOKEN-AAD-ID-TOKEN", "")
            if not token and request.path == "/" and request.method in {"GET", "HEAD"}:
                return redirect("/.auth/login/aad?post_login_redirect_uri=/")
            identity = microsoft.verify(token)
            if session.get("private_identity") != identity:
                session.clear()
                session["private_identity"] = identity
            g.private_identity = identity
            if uploads:
                uploads.cleanup()
        identity = chat_id()
        session_log_id = hmac.new(
            app.secret_key.encode(), identity.encode(), hashlib.sha256
        ).hexdigest()[:16]
        context_token = LOG_CONTEXT.set({
            "user": "owner" if owner() else "anonymous",
            "session_id": session_log_id,
            "action": "http.request",
            "status": "received",
        })
        g.log_context_token = context_token
        if debug_logging:
            LOGGER.debug(
                "method=%s path=%s",
                request.method,
                request.path,
                extra={"action": "http.request", "status": "received"},
            )
        if not app.config.get("TESTING") and not store.allow("http-global", 180, 60):
            abort(429, description="The service is busy. Please try again shortly.")
        if request.host.split(":")[0] not in {"localhost", "127.0.0.1", "[::1]"} and not request.is_secure:
            abort(400, description="Please use the HTTPS address.")
        if request.path == "/api/ocr":
            request.max_content_length = 3 * 1024 * 1024
        uploading = bool(uploads) and request.path == "/api/uploads" and request.method == "POST"
        if uploading:
            request.max_content_length = MAX_FILE_BYTES + 65536
            request.max_form_parts = 3
        if request.path == "/api/story/upload" and request.method == "POST":
            uploading = True
            request.max_content_length = story.MAX_FILE_BYTES + 65536
            request.max_form_parts = 3
        chunk = request.method == "POST" and re.fullmatch(r"/api/upload-chunks/[0-9a-f]{32}/\d{1,3}", request.path)
        if chunk:
            request.max_content_length = CHUNK_BYTES + 1024
        if request.method == "POST":
            if chunk:
                if request.mimetype != "application/octet-stream":
                    abort(415, description="Upload pieces must be sent as binary data.")
            elif uploading and request.mimetype != "multipart/form-data":
                abort(415, description="A multipart workbook upload is required.")
            elif not uploading and not request.is_json:
                abort(415, description="A JSON request is required.")
            if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), session["csrf"]):
                abort(403, description="Refresh the page and try again.")

    @app.after_request
    def response_headers(response):
        ancestors = "'self'" if response.mimetype == "application/pdf" else "'none'"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Easy Auth checks same-site referrers on cookie-authenticated POSTs.
        response.headers["Referrer-Policy"] = "same-origin" if private_mode else "no-referrer"
        # Only the dashboards page may frame Power BI, and only its own host.
        frames = "'self' https://app.powerbi.com" if request.path == "/dashboards" else "'self'"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            f"frame-src {frames}; frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'"
        )
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=86400"
        action = getattr(g, "log_action", None)
        if action:
            status = "success" if response.status_code < 400 else "failed"
            log_event(
                action,
                status,
                level=logging.INFO if status == "success" else logging.WARNING,
                http_status=response.status_code,
                **getattr(g, "log_details", {}),
            )
        elif response.status_code >= 400:
            log_event(
                "http.error",
                "failed",
                level=logging.WARNING,
                http_status=response.status_code,
            )
        return response

    @app.teardown_request
    def clear_log_context(error):
        token = getattr(g, "log_context_token", None)
        if token is not None:
            LOG_CONTEXT.reset(token)

    @app.errorhandler(AssistantError)
    def assistant_failure(error):
        LOGGER.warning(
            "error_type=%s detail=%s",
            type(error).__name__,
            str(error),
            extra={"action": "request.error", "status": "failed"},
            exc_info=(type(error), error, error.__traceback__),
        )
        return jsonify(error=str(error)), 422

    @app.errorhandler(sqlite3.Error)
    def storage_failure(error):
        LOGGER.error(
            "error_type=%s detail=%s",
            type(error).__name__,
            str(error),
            extra={"action": "storage.error", "status": "failed"},
            exc_info=(type(error), error, error.__traceback__),
        )
        return jsonify(error="Local storage is unavailable. Please try again shortly."), 503

    @app.errorhandler(ConversationDeletedError)
    def conversation_deleted(error):
        LOGGER.warning("A request finished after its conversation was deleted")
        return jsonify(error="This conversation was deleted. Refresh the page to start a new one."), 409

    @app.errorhandler(Exception)
    def unexpected_failure(error):
        if isinstance(error, HTTPException):
            return jsonify(error=error.description), error.code
        LOGGER.error(
            "error_type=%s",
            type(error).__name__,
            extra={"action": "application.error", "status": "failed"},
            exc_info=(type(error), error, error.__traceback__),
        )
        return jsonify(error="An unexpected error occurred. Please try again."), 500

    for code in (400, 401, 403, 404, 409, 413, 415, 429, 503):
        app.register_error_handler(code, lambda error: (jsonify(error=error.description), error.code))

    @app.get("/")
    def index():
        return render_template(
            "index.html", csrf=session["csrf"], owner=owner(), demo_mode=demo_mode,
            private_mode=private_mode, local_mode=local_mode, database_enabled=database_enabled,
        )

    @app.get("/owner")
    def owner_page():
        if private_mode:
            abort(404)
        return render_template("owner.html", csrf=session["csrf"])

    @app.post("/api/owner/login")
    def owner_login():
        if private_mode:
            abort(404)
        rate_limit("login", 5)
        config = read_config()
        configured = config.get("OWNER_PASSWORD", "")
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, description="Invalid sign-in request.")
        supplied = body.get("password", "")
        if len(configured) < 16:
            abort(503, description="Owner access has not been configured.")
        if not isinstance(supplied, str) or not secrets.compare_digest(supplied.encode(), configured.encode()):
            abort(403, description="The sign-in was not accepted.")
        session["owner"] = hmac.new(app.secret_key.encode(), configured.encode(), hashlib.sha256).hexdigest()
        return jsonify(ok=True)

    @app.get("/api/state")
    def state():
        identity = chat_id()
        return jsonify(
            messages=[
                {key: value for key, value in message.items() if key != "context"}
                for message in store.messages(identity)
            ],
            owner=owner(), email_ready=email_ready(),
            recent_chats=[
                chat for chat in store.recent_chats(session["chat_ids"])
                if app.config["ENABLE_EXCEL"] or store.chat_source(chat["id"]) == "mysql"
            ], chat_id=identity,
            source=store.chat_source(identity),
            private_mode=private_mode,
            local_mode=local_mode,
            database_enabled=database_enabled,
        )

    def dataset_info(source: str) -> dict[str, Any] | None:
        if source.startswith("parquet:") and parquet_sets:
            try:
                _, _, info = parquet_sets.resolve(source)
            except AssistantError:
                return None
            return {"filename": protect_text(info["filename"]), "sheet": protect_text(info["name"]), "sheets": info["sheets"],
                    "rows": info["rows"], "columns": info["columns"], "uploaded": info["uploaded"], "format": "parquet",
                    "source_bytes": info["source_bytes"], "parquet_bytes": info["parquet_bytes"]}
        return uploads.info(workbook_source(source)) if workbook_source(source) else None

    @app.get("/api/workspace")
    def workspace_summary():
        identity = chat_id()
        source = store.chat_source(identity)
        known = session.get("chat_ids", [])
        reports, last_report = store.report_activity(known)
        files = stories.list(story_owner())
        return jsonify(
            source=source,
            workbook=dataset_info(source),
            files=files[:5],
            stats={
                "conversations": len(store.recent_chats(known)),
                "reports": reports,
                "files": len(files) + (uploads.count() if uploads else 0),
            },
            last_analysis=last_report,
            database_enabled=database_enabled,
            database=dict(connection_status) or None,
            local_mode=local_mode,
            desktop_permission=store.setting("desktop_access") if local_mode else None,
        )

    @app.get("/api/sources")
    def sources():
        if uploads:
            return jsonify(sources=[
                {"id": "general", "label": "General / SQL help (no data access)"},
                *([{"id": "mysql", "label": "Configured database" if len(database_names) == 1
                    else "Configured databases"}] if database_enabled else []),
                *(excel_sources() if local_mode else []),
                *uploads.sources(),
                *(parquet_sets.sources() if parquet_sets else []),
                *([{"id": "combined:" + item["id"], "label": "Combined: " + item["label"] + " + databases"}
                   for item in uploads.sources()] if database_enabled else []),
            ], database_enabled=database_enabled)
        return jsonify(sources=[
            {"id": "mysql", "label": "Database"},
            *([{"id": item["id"], "label": item["label"]} for item in excel_sources()]
              if app.config["ENABLE_EXCEL"] else []),
        ])

    connection_status: dict[str, Any] = {}

    @app.post("/api/database/test")
    def test_database():
        if not (private_mode and database_enabled):
            abort(404)
        set_action("database.test")
        rate_limit("database-test", 10)
        config = read_config()
        missing = [name for name in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD") if not config.get(name)]
        if missing:
            connection_status.update(ok=False, checked_at=time.time())
            return jsonify(ok=False, error="Database credentials are not configured.",
                           fix="Set " + ", ".join(missing) + " in the .env file (never in chat), then restart Sage."), 200
        started = time.perf_counter()
        last_error: AssistantError | None = None
        for attempt in range(2):
            assistant = None
            try:
                assistant = database_assistant(require_ai=False)
                schema = assistant.discover_schema()
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                tables = sum(len(items) for items in schema.values())
                connection_status.update(ok=True, ms=elapsed, tables=tables, checked_at=time.time())
                log_event("database.test", "success", tables=tables, attempts=attempt + 1)
                return jsonify(ok=True, ms=elapsed, databases=list(database_names), tables=tables,
                               read_only=True, attempts=attempt + 1)
            except AssistantError as error:
                last_error = error
                transient = isinstance(error.__cause__, pymysql.OperationalError) and (
                    error.__cause__.args[:1] in [(2003,), (2006,), (2013,)]
                )
                if not transient or attempt:
                    break
                time.sleep(1)
            finally:
                if assistant is not None:
                    assistant.close()
        connection_status.update(ok=False, checked_at=time.time())
        log_event("database.test", "failed", level=logging.WARNING)
        message = str(last_error) if last_error else "The database could not be reached."
        fix = ("Start MySQL (for example from MySQL Workbench or System Settings) and check DB_PORT."
               if "not accepting" in message or "reach" in message or "timed out" in message
               else "Run Sage from your own terminal; this environment is not allowed to open the database connection."
               if "blocked" in message
               else "Check the read-only account's username, password, and grants in .env.")
        return jsonify(ok=False, error=message, fix=fix), 200

    desktop_root = Path(str(app.config.get("LOCAL_DESKTOP_DIR") or runtime_config.get("LOCAL_DESKTOP_DIR") or desktop.default_root()))
    desktop_catalog: dict[str, Any] = {}

    def require_desktop(granted: bool = True) -> None:
        if not local_mode:
            abort(404)
        if granted and store.setting("desktop_access") != "granted":
            abort(403, description="Allow Desktop access first. Sage only reads files after you agree.")

    def desktop_state() -> dict[str, Any]:
        files = list(desktop_catalog.get("files", {}).values())
        return {
            "permission": store.setting("desktop_access"), "root": str(desktop_root),
            "files": files, "suggestions": desktop_catalog.get("suggestions", []),
            "truncated": desktop_catalog.get("truncated", False), "scanned_at": desktop_catalog.get("scanned_at"),
        }

    def scan_desktop() -> None:
        result = desktop.scan(desktop_root)
        desktop_catalog.clear()
        desktop_catalog.update(result, files={item["id"]: item for item in result["files"]})
        log_event("desktop.scan", "success", files=len(result["files"]), truncated=result["truncated"])

    @app.get("/api/desktop")
    def desktop_files():
        require_desktop(granted=False)
        if store.setting("desktop_access") == "granted" and not desktop_catalog:
            scan_desktop()
        return jsonify(desktop_state())

    @app.post("/api/desktop/permission")
    def desktop_permission():
        require_desktop(granted=False)
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("allow"), bool):
            abort(400, description="Choose whether Sage may read your Desktop files.")
        set_action("desktop.permission")
        store.set_setting("desktop_access", "granted" if body["allow"] else "denied")
        desktop_catalog.clear()
        log_event("desktop.permission", "granted" if body["allow"] else "denied")
        if body["allow"]:
            scan_desktop()
        return jsonify(desktop_state())

    @app.post("/api/desktop/scan")
    def desktop_rescan():
        require_desktop()
        set_action("desktop.scan")
        scan_desktop()
        return jsonify(desktop_state())

    @app.post("/api/desktop/load")
    def desktop_load():
        require_desktop()
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("id"), str):
            abort(400, description="Choose a Desktop file to load.")
        entry = desktop_catalog.get("files", {}).get(body["id"])
        if entry is None:
            abort(404, description="That file is not in the current Desktop catalog. Rescan and try again.")
        if entry["sensitive"] and body.get("confirm_sensitive") is not True:
            abort(409, description=f"“{entry['name']}” may contain sensitive information. Confirm before Sage opens it.")
        if entry["action"] == "catalog":
            abort(422, description=f"{entry['type']} files are listed for reference but cannot be analysed yet. "
                                   "Export the data to Excel or CSV to analyse it.")
        set_action("desktop.load", suffix=entry["suffix"])
        started = time.perf_counter()
        if large_file(entry["name"], entry["bytes"]):
            # Large local files are converted straight from disk; nothing is uploaded or held in memory.
            path = desktop.resolve(desktop_root, entry, max_bytes=desktop.MAX_LARGE_BYTES)
            return story_job_response(start_parquet_job(entry["name"], path=path), upload_wait(started), 201)
        content = desktop.resolve(desktop_root, entry).read_bytes()
        name = entry["name"]
        if entry["suffix"] == ".json":
            content, name = desktop.json_as_csv(content), Path(name).stem + ".csv"
        elif entry["suffix"] == ".tsv":
            content, name = desktop.tsv_as_csv(content), Path(name).stem + ".csv"
        return route_upload(name, content, started)

    @app.post("/api/uploads")
    def upload_workbook():
        if uploads is None:
            abort(404)
        started = time.perf_counter()
        set_action("workbook.upload")
        rate_limit("upload", 5)
        files = request.files.getlist("file")
        if len(files) != 1 or len(request.files) != 1 or request.form:
            abort(400, description="Choose one .xlsx workbook.")
        file = files[0]
        filename = file.filename or ""
        content = file.stream.read(MAX_FILE_BYTES + 1)
        if not filename.lower().endswith(".xlsx"):
            uploads.add(filename, content)  # Raises the plain-filename / .xlsx error.
        return route_upload(story.validate_filename(filename), content, started)

    def route_upload(name: str, content: bytes, started: float, target: str = "auto"):
        """One routing rule for every upload: Parquet for large or oversized files, chat for workbooks, else Data Story."""
        if target != "story":
            if large_file(name, len(content)):
                return story_job_response(start_parquet_job(name, content), upload_wait(started), 201)
            if uploads and name.lower().endswith(".xlsx") and len(content) <= MAX_FILE_BYTES:
                try:
                    return jsonify(sources=uploads.add(name, content), retention_hours=24), 201
                except WorkbookTooLarge as error:
                    log_event("workbook.upload", "rerouted", reason=type(error).__name__)
                    job = (start_parquet_job(name, content) if parquet_sets
                           else start_story_job(name, content, error.sheet))
                    return story_job_response(job, upload_wait(started), 201)
        return story_job_response(start_story_job(name, content), upload_wait(started), 201)

    def upload_wait(started: float) -> float:
        """Seconds to wait for background processing while staying well inside App Service's 230 s limit."""
        spent = time.perf_counter() - started
        return max(0.0, min(float(app.config.get("STORY_UPLOAD_WAIT", 20)), 180 - spent))

    chunk_root = Path(app.config.get("CHUNK_DIR") or Path(store_path).parent / "upload-chunks")

    def chunk_folder(identity: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", identity):
            abort(404, description="Upload not found. Start the upload again.")
        folder = chunk_root / identity
        meta = folder / "meta.json"
        if not meta.is_file():
            abort(404, description="This upload expired. Start it again.")
        info = json.loads(meta.read_text())
        if info["owner"] != story_owner() or time.time() - info["created"] > CHUNK_LIFETIME:
            abort(404, description="This upload expired. Start it again.")
        return folder

    def sweep_chunks() -> None:
        if not chunk_root.is_dir():
            return
        for folder in chunk_root.iterdir():
            meta = folder / "meta.json"
            try:
                expired = not meta.is_file() or time.time() - json.loads(meta.read_text())["created"] > CHUNK_LIFETIME
            except (OSError, ValueError, KeyError):
                expired = True
            if expired:
                shutil.rmtree(folder, ignore_errors=True)

    def gunzip_limited(data: bytes, limit: int) -> bytes:
        """Decompress a browser-compressed upload without allowing a decompression bomb."""
        stream = gzip.GzipFile(fileobj=BytesIO(data))
        try:
            content = stream.read(limit + 1)
        except (OSError, EOFError) as error:
            raise AssistantError("The compressed upload could not be read. Please upload it again.") from error
        if len(content) > limit:
            raise AssistantError(f"Files can be at most {limit // (1024 * 1024)} MB once decompressed.")
        return content

    @app.post("/api/upload-chunks")
    def start_chunked_upload():
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("name"), str) or not isinstance(body.get("size"), int):
            abort(400, description="Choose a file to upload.")
        name = story.validate_filename(body["name"])
        target = body.get("target", "auto")
        encoding = body.get("encoding", "identity")
        if target not in {"auto", "story"} or encoding not in {"identity", "gzip"}:
            abort(400, description="Choose where the upload should go.")
        if not 0 < body["size"] <= story.MAX_FILE_BYTES:
            abort(413, description="Files can be at most 50 MB.")
        set_action("upload.start")
        rate_limit("upload", 5)
        sweep_chunks()
        identity = uuid4().hex
        folder = chunk_root / identity
        folder.mkdir(parents=True, mode=0o700)
        pieces = -(-body["size"] // CHUNK_BYTES)
        (folder / "meta.json").write_text(json.dumps({
            "owner": story_owner(), "name": name, "size": body["size"], "pieces": pieces, "created": time.time(),
            "target": target, "encoding": encoding,
        }))
        return jsonify(upload_id=identity, chunk_bytes=CHUNK_BYTES, pieces=pieces), 201

    @app.post("/api/upload-chunks/<identity>/<int:index>")
    def receive_chunk(identity: str, index: int):
        folder = chunk_folder(identity)
        info = json.loads((folder / "meta.json").read_text())
        data = request.get_data(cache=False)
        expected = min(CHUNK_BYTES, info["size"] - index * CHUNK_BYTES)
        if not 0 <= index < info["pieces"] or len(data) != expected:
            abort(400, description="An upload piece was incomplete. Sage will retry it.")
        (folder / f"{index:04d}.part").write_bytes(data)
        return jsonify(received=index)

    @app.post("/api/upload-chunks/<identity>/finish")
    def finish_chunked_upload(identity: str):
        started = time.perf_counter()
        folder = chunk_folder(identity)
        info = json.loads((folder / "meta.json").read_text())
        parts = [folder / f"{index:04d}.part" for index in range(info["pieces"])]
        missing = [index for index, part in enumerate(parts) if not part.is_file()]
        if missing:
            abort(409, description=f"{len(missing)} upload piece(s) are missing. Sage will resend them.")
        content = b"".join(part.read_bytes() for part in parts)
        shutil.rmtree(folder, ignore_errors=True)
        if len(content) != info["size"]:
            abort(400, description="The uploaded file was incomplete. Please upload it again.")
        if info.get("encoding") == "gzip":
            content = gunzip_limited(content, MAX_EXPANDED_UPLOAD)
        set_action("upload.finish", suffix=Path(info["name"]).suffix.lower())
        return route_upload(info["name"], content, started, info.get("target", "auto"))

    @app.post("/api/uploads/delete")
    def delete_workbook():
        if uploads is None:
            abort(404)
        body = request.get_json()
        if not isinstance(body, dict) or body.get("confirm") is not True or not isinstance(body.get("source"), str):
            abort(400, description="Confirm deletion of the selected workbook.")
        set_action("workbook.delete")
        if body["source"].startswith("parquet:") and parquet_sets:
            parquet_sets.delete(body["source"])
        else:
            uploads.delete(body["source"])
        return jsonify(ok=True)

    def story_owner() -> str:
        if "story_owner" not in session:
            session["story_owner"] = secrets.token_hex(16)
        return session["story_owner"]

    def story_ai(prompt: str) -> str:
        assistant = SQLAssistant(Settings.from_env(require_database=False))
        try:
            return json.dumps(assistant.complete([{"role": "user", "content": prompt}]))
        finally:
            assistant.close()

    def story_wizard(record: dict[str, Any]) -> dict[str, Any]:
        meta = record["meta"]
        return {
            "id": record["id"], "filename": meta["filename"], "sheet": meta.get("sheet"),
            "other_sheets": meta.get("other_sheets", []), "rows": meta["rows"], "columns": meta["columns"],
            "bytes": meta["bytes"], "domain": meta["settings"]["domain"], "domain_hits": meta.get("domain_hits", []),
            "domains": {key: value["label"] for key, value in story.DOMAINS.items()},
            "fields": meta["fields"], "settings": meta["settings"], "issues": meta["issues"],
            "warnings": meta["warnings"], "cleaned": bool(record["cleaned"]), "ai_cleaned": meta.get("ai_cleaned", False),
            "clean_log": meta.get("clean_log", []), "volume": meta.get("volume"),
            "ai_available": bool(read_config().get("AZURE_OPENAI_API_KEY")),
            # A sheet chosen from the active chat dataset was already selected deliberately.
            "automation_review": story.automation_review(meta["fields"], [] if meta.get("source") else meta.get("other_sheets", [])),
        }

    def story_body() -> dict[str, Any]:
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, description="Invalid request.")
        return body

    models = predict_api.register(
        app, store=store, stories=stories, story_owner=story_owner, story_ai=story_ai, rate_limit=rate_limit,
        set_action=set_action, private_mode=private_mode, config=runtime_config,
    )

    @app.get("/story")
    def story_page():
        return render_template("story.html", csrf=session["csrf"])

    @app.get("/dashboards")
    def dashboards_page():
        if powerbi is None:
            abort(404)
        return render_template("dashboards.html", csrf=session["csrf"])

    @app.get("/api/powerbi/status")
    def powerbi_status():
        if powerbi is None:
            abort(404)
        return jsonify(
            enabled=powerbi.configured, mode=powerbi.state, link=powerbi.link(), dashboards=powerbi.public_dashboards(),
            auto_refresh=powerbi.config.auto_refresh, analytics_zone=bool(powerbi.config.analytics_dir),
        )

    def require_powerbi() -> PowerBI:
        if powerbi is None:
            abort(404)
        if not powerbi.configured:
            abort(409, description="Power BI is not configured yet. Ask the owner to complete the PBI_* settings.")
        return powerbi

    @app.get("/api/powerbi/embed/<key>")
    def powerbi_embed(key: str):
        client = require_powerbi()
        set_action("powerbi.embed", dashboard=key)
        rate_limit("pbi-embed", 30)
        username = client.config.rls_username or getattr(g, "private_identity", "") or "local-owner"
        return jsonify(client.embed(key, username))

    @app.post("/api/powerbi/refresh")
    def powerbi_refresh():
        client = require_powerbi()
        body = request.get_json(silent=True)
        key = body.get("dashboard") if isinstance(body, dict) else None
        if key is not None and not isinstance(key, str):
            abort(400, description="Choose a valid dashboard.")
        set_action("powerbi.refresh", dashboard=key or "all")
        rate_limit("pbi-refresh", 5)
        return jsonify(results=client.refresh(key))

    @app.get("/api/powerbi/refresh/<key>")
    def powerbi_refresh_status(key: str):
        client = require_powerbi()
        set_action("powerbi.refresh_status", dashboard=key)
        rate_limit("pbi-refresh-status", 30)
        return jsonify(client.refresh_status(key))

    @app.get("/api/story/files")
    def story_files():
        return jsonify(files=stories.list(story_owner()))

    @app.post("/api/story/upload")
    def story_upload():
        started = time.perf_counter()
        set_action("story.upload")
        rate_limit("story-upload", 5)
        files = request.files.getlist("file")
        if len(files) != 1 or len(request.files) != 1 or request.form:
            abort(400, description="Choose one .csv, .xlsx, or .xls file.")
        file = files[0]
        filename = story.validate_filename(file.filename or "")
        content = file.stream.read(story.MAX_FILE_BYTES + 1)
        job = start_story_job(filename, content)
        return story_job_response(job, upload_wait(started), 201)

    def start_story_job(filename: str, content: bytes, sheet: str | None = None, frame: Any = None,
                        source_key: str | None = None) -> str:
        owner_id = story_owner()

        def process() -> str:
            # Runs on a worker thread: use captured values only, never the request or session.
            with story.heavy_work(timeout=900):
                if frame is not None:
                    data, info = frame, {"filename": filename, "suffix": ".parquet", "bytes": 0,
                                         "sheet": sheet or "", "other_sheets": []}
                else:
                    data, info = story.read_upload(filename, content, sheet)
                profile = story.column_profile(data)
                domain, hits = story.detect_domain(list(data.columns))
                fields = story.suggest_fields(data, profile)
                checks = story.quality_issues(data, profile, fields["date_column"])
            settings = {"domain": domain, **{key: fields[key] for key in ("date_column", "measure", "dimension", "second_measure")}}
            meta = {**info, "rows": len(data), "columns": len(data.columns), "profile": profile, "fields": fields,
                    "settings": settings, "domain_hits": hits, **checks}
            if source_key:
                meta["source"] = source_key
            identity = stories.add(owner_id, info["filename"], data, meta)
            log_event("story.file", "success", rows=len(data), columns=len(data.columns), suffix=info["suffix"])
            return identity

        return story_jobs.start(owner_id, process)

    def start_parquet_job(name: str, content: bytes | None = None, path: Path | None = None) -> str:
        """Convert a large or oversized file to a Parquet dataset and register it as a chat source."""
        if parquet_sets is None:
            raise AssistantError("Large-file analysis is available in the private and local workspaces.")
        owner_id = story_owner()
        identity, folder = parquet_sets.new_folder()

        def process(report) -> dict[str, Any]:
            with story.heavy_work(timeout=900), ExitStack() as cleanup:
                source = path
                if source is None:
                    temporary = cleanup.enter_context(TemporaryDirectory(prefix="sage-parquet-"))
                    source = Path(temporary) / ("upload" + Path(name).suffix.lower())
                    source.write_bytes(content or b"")
                info = parquet_store.convert(source, folder, report)
            sources = parquet_sets.register(identity, Path(name).stem, info)
            log_event("parquet.convert", "success", sheets=len(info["sheets"]),
                      source_kb=info["source_bytes"] // 1024, parquet_kb=info["parquet_bytes"] // 1024)
            if powerbi is not None and not app.config.get("TESTING"):
                # Publish to the analytics zone and refresh Power BI without delaying the upload result.
                threading.Thread(
                    target=powerbi.on_dataset_ready, args=(folder, Path(name).stem, info), daemon=True,
                ).start()
            return {"sources": sources, "parquet": {"source_bytes": info["source_bytes"], "parquet_bytes": info["parquet_bytes"],
                                                    "sheets": info["sheets"]}}

        return story_jobs.start(owner_id, process)

    def large_file(name: str, size: int) -> bool:
        suffix = Path(name).suffix.lower()
        return parquet_sets is not None and suffix in parquet_store.CONVERTIBLE and (size > parquet_threshold or suffix == ".parquet")

    @app.post("/api/datasets/story")
    def dataset_to_story():
        """Open the active chat dataset in Data Story (hands-free analysis) without uploading it again."""
        if not private_mode:
            abort(404)
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("source"), str):
            abort(400, description="Select a dataset.")
        source = body["source"]
        if source.startswith("combined:"):
            source = source[len("combined:"):]
        set_action("dataset.story")
        owner_id = story_owner()
        # One Data Story copy per dataset: reopen it instead of creating duplicates.
        existing = next((item for item in stories.list(owner_id) if item.get("source") == source), None)
        if existing:
            return jsonify(story_wizard(stories.get(owner_id, existing["id"]))), 200
        if source.startswith("parquet:") and parquet_sets:
            folder, label, info = parquet_sets.resolve(source)
            if info["rows"] > story.MAX_ROWS or info["rows"] * info["columns"] > story.MAX_CELLS:
                raise AssistantError(
                    f"This dataset has {info['rows']:,} rows; charts and summaries handle up to {story.MAX_ROWS:,} rows "
                    f"and {story.MAX_CELLS:,} cells. Ask questions in chat instead; they run on the full Parquet data."
                )
            frame = parquet_store.dataset(folder).to_table().to_pandas()
            frame = frame.astype(object).where(frame.notna(), "").astype(str)
            job = start_story_job(protect_text(info["filename"]) + ".parquet", b"", frame=frame,
                                  sheet=info["name"], source_key=source)
        elif uploads and source.startswith("upload:"):
            info = uploads.info(source) or {}
            name = re.sub(r"[^\w .()-]+", "_", str(info.get("filename") or "workbook"))[:150].strip() or "workbook"
            if not name.lower().endswith(".xlsx"):
                name += ".xlsx"
            with uploads.open(source) as (selected, folder):
                content = (folder / selected["filename"]).read_bytes()
                sheet = selected["sheet"]
            job = start_story_job(name, content, sheet, source_key=source)
        elif local_mode and source.startswith("excel:"):
            selected = selected_source(source)
            folder = excel_folder()
            content = (folder / selected["filename"]).read_bytes() if folder else b""
            job = start_story_job(selected["filename"], content, selected["sheet"], source_key=source)
        else:
            abort(409, description="Choose an uploaded workbook or dataset as the source first.")
        return story_job_response(job, 20, 201)

    @app.get("/api/story/jobs/<job>")
    def story_job(job: str):
        return story_job_response(job, 10, 200)

    def story_job_response(job: str, wait: float, done_status: int):
        state = story_jobs.wait(story_owner(), job, wait)
        if state["status"] == "done":
            if isinstance(state["story"], dict):
                return jsonify(state["story"]), done_status
            return jsonify(story_wizard(stories.get(story_owner(), state["story"]))), done_status
        if state["status"] == "failed":
            return jsonify(error=state["error"]), 422
        return jsonify(job=job, status="processing", stage=state.get("stage")), 202

    @app.get("/api/story/<identity>")
    def story_get(identity: str):
        return jsonify(story_wizard(stories.get(story_owner(), identity)))

    @app.post("/api/story/<identity>/settings")
    def story_settings(identity: str):
        body = story_body()
        record = stories.get(story_owner(), identity)
        meta = record["meta"]
        fields = meta["fields"]
        allowed = {
            "domain": list(story.DOMAINS), "date_column": fields["date_columns"], "measure": fields["measures"],
            "dimension": fields["dimensions"], "second_measure": fields["measures"],
        }
        settings = dict(meta["settings"])
        for key, choices in allowed.items():
            if key in body:
                value = body[key] or None
                if value is not None and value not in choices:
                    abort(400, description=f"Choose a valid {key.replace('_', ' ')}.")
                settings[key] = value or ("general" if key == "domain" else None)
        changed_date = settings["date_column"] != meta["settings"].get("date_column")
        meta["settings"] = settings
        if changed_date:
            with story.heavy_work():
                frame = story.unpack(record["raw"])
                meta.update(story.quality_issues(frame, meta["profile"], settings["date_column"]))
        stories.save(story_owner(), identity, meta)
        return jsonify(story_wizard(stories.get(story_owner(), identity)))

    @app.post("/api/story/<identity>/clean")
    def story_clean(identity: str):
        body = story_body()
        use_ai = body.get("mode") == "ai"
        set_action("story.clean", mode="ai" if use_ai else "rules")
        rate_limit("story-clean-ai" if use_ai else "story-clean", 5 if use_ai else 20)
        record = stories.get(story_owner(), identity)
        meta = record["meta"]
        with story.heavy_work(timeout=60 if use_ai else 25):
            frame = story.unpack(record["raw"])
            mappings = story.ai_label_mappings(frame, meta["profile"], story_ai) if use_ai else None
            cleaned, types, log = story.apply_cleaning(
                frame, meta["profile"], meta["issues"], mappings, meta["settings"].get("date_column")
            )
            del frame
            if use_ai:
                merged = sum(len(mapping) for mapping in (mappings or {}).values())
                log.append(f"AI grouped {merged} label variant(s)" if merged else "AI found no further labels to merge")
            meta.update(types=types, clean_log=log, ai_cleaned=use_ai, ai_mappings=mappings or {},
                        cleaned_rows=len(cleaned), cleaned_columns=len(cleaned.columns))
            meta["volume"] = story.volume_check(cleaned, meta)
            blob = story.pack(cleaned)
            meta["cleaned_bytes"] = len(story.export_csv(cleaned, types))
        stories.save(story_owner(), identity, meta, blob)
        return jsonify(story_wizard(stories.get(story_owner(), identity)))

    def cleaned_record(identity: str) -> tuple[dict[str, Any], Any]:
        record = stories.get(story_owner(), identity)
        if record["cleaned"] is None:
            abort(409, description="Clean the file first.")
        return record, story.unpack(record["cleaned"])

    @app.get("/api/story/<identity>/preview")
    def story_preview(identity: str):
        try:
            offset = max(0, int(request.args.get("offset", "0")))
        except ValueError:
            abort(400, description="Invalid offset.")
        with story.heavy_work():
            record, cleaned = cleaned_record(identity)
        meta = record["meta"]
        page = cleaned.iloc[offset:offset + story.PREVIEW_PAGE]
        stem = Path(meta["filename"]).stem
        return jsonify(
            filename=f"{stem}_cleaned.csv", columns=list(cleaned.columns), types=meta["types"],
            rows=page.values.tolist(), offset=offset, total=len(cleaned), bytes=meta.get("cleaned_bytes"),
            derived=[column for column in cleaned.columns if re.match(r"^(Year|Semester|Quarter|Month)\(", column)],
        )

    @app.post("/api/story/<identity>/view")
    def story_view(identity: str):
        body = story_body()
        rate_limit("story-view", 60)
        set_action("story.view")
        with story.heavy_work():
            record, cleaned = cleaned_record(identity)
            result = story.build_story(cleaned, record["meta"], body)
        result["fields"] = record["meta"]["fields"]
        return jsonify(result)

    @app.get("/api/story/<identity>/download")
    def story_download(identity: str):
        set_action("story.download")
        kind = request.args.get("format", "csv")
        if kind not in {"csv", "xlsx"}:
            abort(400, description="Choose CSV or Excel.")
        with story.heavy_work():
            record, cleaned = cleaned_record(identity)
            types = record["meta"]["types"]
            stem = re.sub(r"[^\w.-]+", "_", Path(record["meta"]["filename"]).stem)[:80] or "data"
            data = story.export_csv(cleaned, types) if kind == "csv" else story.export_xlsx(cleaned, types)
        mimetype = "text/csv" if kind == "csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return send_file(BytesIO(data), mimetype=mimetype, as_attachment=True, download_name=f"{stem}_cleaned.{kind}")

    @app.post("/api/story/<identity>/to-chat")
    def story_to_chat(identity: str):
        """Make a Data Story file (for example a CSV) available to chat questions as a worksheet."""
        if uploads is None:
            abort(404)
        set_action("story.to_chat")
        with story.heavy_work():
            record = stories.get(story_owner(), identity)
            cleaned = record["cleaned"] is not None
            frame = story.unpack(record["cleaned"] if cleaned else record["raw"])
            if len(frame.index) * max(len(frame.columns), 1) > MAX_CELLS:
                raise AssistantError(
                    "This file is larger than the chat limit of one million cells. "
                    "Keep using charts and summaries for it, or filter it down first."
                )
            types = record["meta"].get("types") if cleaned else None
            if not types:
                types = {
                    column: "number" if (
                        values.str.strip().ne("").any()
                        and pd.to_numeric(values[values.str.strip().ne("")], errors="coerce").notna().all()
                    ) else "text"
                    for column, values in ((name, frame[name].astype(str)) for name in frame.columns)
                }
            content = story.export_xlsx(frame, types, "Cleaned data" if cleaned else "Data")
        name = re.sub(r"[^\w.-]+", "_", Path(record["meta"]["filename"]).stem)[:80] or "data"
        sources = uploads.add(name + (" (cleaned)" if cleaned else "") + ".xlsx", content)
        return jsonify(sources=sources, retention_hours=24, cleaned=cleaned), 201

    @app.post("/api/story/<identity>/delete")
    def story_delete(identity: str):
        set_action("story.delete")
        if not stories.delete(story_owner(), identity):
            abort(404, description="File not found.")
        return jsonify(ok=True)

    def check_private_source(source: str) -> None:
        if source in {"none", "general"}:
            return
        if source == "mysql" or source.startswith("combined:"):
            if not database_enabled:
                abort(409, description="Database access is not enabled. Use General / SQL help or upload a workbook.")
            if source.startswith("combined:"):
                if not uploads:
                    abort(409, description="Combined analysis needs an uploaded workbook.")
                uploads.check(source[len("combined:"):])
        elif local_mode and source.startswith("excel:"):
            selected_source(source)
        elif source.startswith("parquet:") and parquet_sets:
            parquet_sets.resolve(source)
        elif uploads:
            uploads.check(source)

    @app.post("/api/new")
    def new_chat():
        body = request.get_json()
        source = body.get("source", store.chat_source(chat_id())) if isinstance(body, dict) else None
        if not isinstance(source, str):
            abort(400, description="Select a data source.")
        if private_mode:
            check_private_source(source)
        elif source != "mysql":
            if not app.config["ENABLE_EXCEL"]:
                abort(400, description="Only database conversations are available.")
            selected_source(source)
        identity = uuid4().hex
        store.create_chat(identity, source)
        session["chat_id"] = identity
        chat_id()
        return jsonify(ok=True)

    @app.post("/api/chat/switch")
    def switch_chat():
        body = request.get_json()
        identity = body.get("chat_id") if isinstance(body, dict) else None
        if not isinstance(identity, str) or identity not in session.get("chat_ids", []):
            abort(404, description="Conversation not found in this browser session.")
        if private_mode:
            if not store.chat_exists(identity):
                abort(404, description="This conversation expired or was deleted.")
            check_private_source(store.chat_source(identity))
        if not app.config["ENABLE_EXCEL"] and store.chat_source(identity) != "mysql":
            abort(409, description="Excel conversations are no longer available. Start a new database conversation.")
        session["chat_id"] = identity
        return jsonify(ok=True)

    @app.post("/api/history/clear")
    def clear_history():
        set_action("history.delete")
        body = request.get_json()
        if not isinstance(body, dict) or body.get("confirm") is not True:
            abort(400, description="Confirm that you want to delete this session's history.")
        rate_limit("history-delete", 5)
        if not store.delete_history(session["chat_ids"]):
            abort(409, description="Wait for ongoing answers or email sends to finish, then delete history.")
        if "story_owner" in session:
            app.extensions["predictive_schedules"].delete_owner(session["story_owner"])
            models.delete_owner(session["story_owner"])
            stories.delete_owner(session.pop("story_owner"))
        session["chat_ids"] = []
        session.pop("chat_id", None)
        chat_id()
        return jsonify(ok=True)

    @app.post("/api/ocr")
    def ocr():
        body = request.get_json()
        image = body.get("image") if isinstance(body, dict) else None
        prefix = "data:image/png;base64,"
        if not isinstance(image, str) or not image.startswith(prefix):
            abort(400, description="Paste a PNG snip.")
        rate_limit("ocr", 10)
        try:
            data = base64.b64decode(image[len(prefix):], validate=True)
        except ValueError:
            abort(400, description="The snip could not be read.")
        text = extract_text(data)
        if not text.strip():
            LOGGER.warning("Snip recognition returned no readable text")
            abort(422, description="No readable text found. Paste the original text or try a larger, clearer image.")
        return jsonify(text=text[:3000])

    def database_assistant(require_ai: bool = True) -> ScopedSQLAssistant:
        settings = Settings.from_env(require_ai=require_ai)
        if local_mode:
            settings = replace(settings, host="127.0.0.1", unix_socket="", require_tls=False, ssl_ca="")
            return ScopedSQLAssistant(settings, database_names, local_tcp=True)
        return ScopedSQLAssistant(settings, database_names)

    def build_assistant(source: str, allow_external_ai: bool, workspace_files: ExitStack):
        """Create the assistant for this conversation's source; returns (assistant, private_schema)."""
        private_schema = None
        assistant = None
        if private_mode:
            check_private_source(source)
            # Database, combined, and Parquet questions always need Azure OpenAI to plan the SQL.
            if source in {"none", "general", "mysql"} or source.startswith(("combined:", "parquet:")):
                if not allow_external_ai:
                    raise AssistantError("Review the data-sharing notice and allow Azure OpenAI for this question.")
            if source in {"none", "general"}:
                assistant = GeneralAssistant(Settings.from_env(require_database=False))
            elif source == "mysql":
                assistant = database_assistant()
                private_schema = assistant.discover_schema()
            elif source.startswith("combined:") and uploads:
                selected, folder = workspace_files.enter_context(uploads.open(source[len("combined:"):]))
                assistant = CombinedAssistant(
                    Settings.from_env(require_database=False), selected, database_assistant(), folder=folder,
                )
                assistant.allow_external_ai = True
                private_schema = assistant.discover_schema()
            elif source.startswith("parquet:") and parquet_sets:
                folder, label, _ = parquet_sets.resolve(source)
                assistant = ParquetAssistant(
                    Settings.from_env(require_database=False, require_ai=allow_external_ai), folder, label,
                )
            elif uploads and source.startswith("upload:"):
                selected, folder = workspace_files.enter_context(uploads.open(source))
                assistant = ExcelAssistant(
                    Settings.from_env(require_database=False, require_ai=allow_external_ai),
                    selected, folder=folder,
                )
            elif local_mode:
                assistant = ExcelAssistant(
                    Settings.from_env(require_database=False, require_ai=allow_external_ai),
                    selected_source(source),
                )
        elif source != "mysql":
            assistant = ExcelAssistant(
                Settings.from_env(require_database=False, require_ai=allow_external_ai),
                selected_source(source),
            )
        elif demo_mode:
            assistant = DemoSQLAssistant(
                Settings.from_env(require_database=False), demo_database_path
            )
        else:
            assistant = SQLAssistant(Settings.from_env())
        if assistant is None:
            abort(409, description="Select an available data source.")
        if isinstance(assistant, ExcelAssistant):
            assistant.allow_external_ai = allow_external_ai
        return assistant, private_schema

    def data_sources(source: str) -> list[str]:
        if source in {"none", "general"}:
            return []
        if source == "mysql":
            if private_mode:
                return list(database_names)
            return ["Synthetic demo dataset"] if demo_mode else ["Configured database"]
        if source.startswith("combined:"):
            return [*data_sources(source[len("combined:"):]), *database_names]
        if source.startswith("parquet:") and parquet_sets:
            return [parquet_sets.resolve(source)[1] + " (Parquet)"]
        if uploads and source.startswith("upload:"):
            info = uploads.info(source)
            return [f"{info['filename']} · {info['sheet']}"] if info else ["Uploaded workbook"]
        try:
            return [selected_source(source)["label"]]
        except AssistantError:
            return ["Excel worksheet"]

    def chat_history(identity: str) -> list[dict[str, Any]]:
        return [
            {**message, "content": message.get("context", message["content"])}
            for message in store.messages(identity)[-10:]
        ]

    def finish_answer(identity, source, assistant, question, schema, document, mode, started):
        """Store and return an answer document with sources and performance details."""
        workbook_blob = None
        if isinstance(document, str):
            answer = hide_database_identifiers(document, schema)
            document = answer_document(hide_database_identifiers(question, schema), answer)
        else:
            workbook_blob = document.pop("_workbook_bytes", None)
            sql = document.pop("sql", "")
            document = hide_database_identifiers(document, schema)
            answer = document["summary"]
            # Only the signed-in owner of a private or local workspace sees the SQL that ran.
            if private_mode and sql:
                document["sql"] = sql
        answer = protect_text(answer)
        if isinstance(assistant, ExcelAssistant):
            document["limitations"].extend(assistant.warnings)
            document["excel"] = True
            document["processing"] = (
                "Calculated locally; no AI request was sent."
                if assistant.ai_calls == 0 else "Processed with external Azure OpenAI."
            )
        elif document.get("data", {}).get("columns") and re.search(
            r"\b(?:excel|xlsx|spreadsheet|workbook)\b", question, re.IGNORECASE,
        ):
            document["excel"] = True
        document["sources"] = data_sources(source)
        document["performance"] = {
            **document.get("performance", {}),
            "total_ms": round((time.perf_counter() - started) * 1000, 1),
            "ai_calls": int(assistant.ai_calls), "ai_ms": round(float(assistant.ai_ms), 1),
        }
        display_question = hide_database_identifiers(question, schema)
        if workbook_source(source):
            uploads.check(workbook_source(source))
        document["display_mode"] = mode
        report_id = uuid4().hex
        g.log_details["report_id"] = report_id
        store.save_report(report_id, identity, document, b"", workbook=workbook_blob)
        store.save_turn(identity, display_question, answer, report_id, context_question=question)
        store.cleanup()
        return jsonify(question=display_question, message={"role": "assistant", "content": answer, "report_id": report_id})

    def log_timing(started, assistant):
        log_event(
            "answer.timing", "finished",
            elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
            ai_calls=assistant.ai_calls if assistant is not None else 0,
            ai_ms=round(assistant.ai_ms, 1) if assistant is not None else 0,
        )

    @app.post("/api/chat")
    @traced_agent("chat")
    def chat():
        started = time.perf_counter()
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, description="Please enter a question.")
        question = body.get("question")
        mode = body.get("mode", "chat")
        allow_external_ai = body.get("allow_external_ai", False)
        if not isinstance(allow_external_ai, bool):
            abort(400, description="External AI permission must be true or false.")
        if not isinstance(question, str) or not question.strip() or len(question) > 4000 or not isinstance(mode, str) or mode not in {"chat", "analysis"}:
            abort(400, description="Enter a question of up to 4,000 characters.")
        question = protect_text(question.strip())
        rate_limit("analysis", 5)
        if not app.config.get("TESTING") and (
            not store.allow("all-analysis-minute", 30, 60) or not store.allow("all-analysis-day", 200, 86400)
        ):
            abort(429, description="The shared analysis allowance has been reached. Please try later.")
        identity = chat_id()
        if not store.claim_chat(identity):
            abort(409, description="Your previous question is still being processed.")
        set_action("report.generate")
        assistant = None
        workspace_files = ExitStack()
        try:
            source = store.chat_source(identity)
            assistant, private_schema = build_assistant(source, allow_external_ai, workspace_files)
            history = chat_history(identity)
            answer = status_answer(question, powerbi)
            if answer is None:
                answer = assistant.general_answer(question, history)
            schema = {}
            if answer is not None:
                return finish_answer(identity, source, assistant, question, schema, answer, mode, started)
            schema = private_schema if private_schema is not None else assistant.discover_schema()
            # Database questions in an owner workspace are shown for approval before anything runs.
            review = private_mode and (source == "mysql" or source.startswith("combined:"))
            document = analyze(assistant, question, history, schema, plan_only=review)
            if isinstance(document, QueryPlan):
                pending_id = store.save_pending(identity, {
                    "question": question, "sql": document.sql, "mode": mode,
                    "source": source, "allow_external_ai": allow_external_ai,
                })
                log_event("sql.review", "pending", ai_calls=assistant.ai_calls)
                return jsonify(
                    question=hide_database_identifiers(question, schema),
                    pending={"id": pending_id, "sql": document.sql, "sources": data_sources(source)},
                )
            return finish_answer(identity, source, assistant, question, schema, document, mode, started)
        finally:
            log_timing(started, assistant)
            if assistant is not None:
                assistant.close()
            workspace_files.close()
            store.release_chat(identity)

    def pending_body() -> dict[str, Any]:
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("pending_id"), str):
            abort(400, description="Select a query to run or cancel.")
        return body

    @app.post("/api/chat/run")
    @traced_agent("sql_run")
    def run_pending():
        started = time.perf_counter()
        body = pending_body()
        sql = body.get("sql")
        if not isinstance(sql, str) or not sql.strip() or len(sql) > 20000:
            abort(400, description="Enter the SQL to run (up to 20,000 characters).")
        rate_limit("analysis", 5)
        identity = chat_id()
        pending = store.pending(body["pending_id"], identity)
        if pending is None:
            abort(404, description="This query expired or was already run. Ask the question again.")
        if not store.claim_chat(identity):
            abort(409, description="Your previous question is still being processed.")
        set_action("sql.run")
        assistant = None
        workspace_files = ExitStack()
        try:
            source = store.chat_source(identity)
            if source != pending["source"]:
                raise AssistantError("The data source changed. Ask the question again for this source.")
            assistant, private_schema = build_assistant(source, pending["allow_external_ai"], workspace_files)
            schema = private_schema if private_schema is not None else assistant.discover_schema()
            edited = sql.strip() != pending["sql"].strip()
            document = analyze(assistant, pending["question"], chat_history(identity), schema, approved_sql=sql)
            if isinstance(document, dict):
                checks = document.setdefault("validation", {"tests": [], "passed": 0, "total": 0})
                checks["tests"].insert(0, {
                    "key": "approval", "name": "User approval", "status": "pass",
                    "detail": "You reviewed and approved this SQL before it ran" + (" (edited by you)." if edited else "."),
                    "recommendation": "",
                })
                checks["passed"] = checks.get("passed", 0) + 1
                checks["total"] = checks.get("total", 0) + 1
            log_event("sql.run", "approved", edited=edited)
            response = finish_answer(identity, source, assistant, pending["question"], schema, document, pending["mode"], started)
            store.delete_pending(body["pending_id"], identity)
            return response
        finally:
            log_timing(started, assistant)
            if assistant is not None:
                assistant.close()
            workspace_files.close()
            store.release_chat(identity)

    @app.post("/api/chat/cancel")
    def cancel_pending():
        body = pending_body()
        set_action("sql.cancel")
        store.delete_pending(body["pending_id"], chat_id())
        return jsonify(ok=True)

    @app.get("/api/reports/<report_id>")
    def report_data(report_id):
        report = get_report(report_id)
        document = {
            key: value for key, value in report["document"].items()
            if key not in {"data", "profile"}
        }
        return jsonify(document=document, mail_status=report["mail_status"])

    @app.get("/api/reports/<report_id>/chart.svg")
    def report_chart(report_id):
        set_action("chart.export", report_id=report_id)
        document = pdf_document(get_report(report_id)["document"], request.args.get("chart"))
        return app.response_class(chart_svg(document), mimetype="image/svg+xml")

    @app.get("/api/reports/<report_id>/pdf")
    def report_pdf(report_id):
        set_action("pdf.export", report_id=report_id, download=request.args.get("download") == "1")
        report = get_report(report_id)
        chart_kind = request.args.get("chart")
        document = pdf_document(report["document"], chart_kind)
        pdf = build_pdf(document)
        return send_file(
            BytesIO(pdf), mimetype="application/pdf",
            as_attachment=request.args.get("download") == "1", download_name="Sage Analyse Report.pdf",
        )

    @app.get("/api/reports/<report_id>/xlsx")
    def report_excel(report_id):
        set_action("excel.export", report_id=report_id)
        report = get_report(report_id)
        doc = report["document"]
        if not doc.get("excel"):
            abort(400, description="Excel results downloads are available for Excel analyses.")
        blob = report.get("workbook")
        raw_name = re.sub(r"[^\w .()-]+", "_", str(doc.get("excel_filename") or "Sage Analysis.xlsx")).strip() or "Sage Analysis.xlsx"
        macro = raw_name.lower().endswith(".xlsm") or bool(doc.get("excel_macro_enabled"))
        if macro and not raw_name.lower().endswith(".xlsm"):
            raw_name = re.sub(r"\.xlsx$", "", raw_name, flags=re.IGNORECASE) + ".xlsm"
        elif not macro and not raw_name.lower().endswith(".xlsx"):
            raw_name += ".xlsx"
        mimetype = (
            "application/vnd.ms-excel.sheet.macroEnabled.12"
            if macro else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        payload = bytes(blob) if blob else export_excel(doc)
        return send_file(
            BytesIO(payload),
            mimetype=mimetype,
            as_attachment=True,
            download_name=raw_name,
        )

    @app.post("/api/reports/<report_id>/preview")
    def preview_report(report_id):
        set_action("report.preview", report_id=report_id)
        get_report(report_id)
        store.review(report_id, chat_id())
        return jsonify(ok=True)

    @app.post("/api/reports/<report_id>/email")
    def email_report(report_id):
        set_action("email.request", report_id=report_id)
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, description="A recipient and PDF options are required.")
        recipient = validate_recipient(body.get("recipient"))
        chart_kind = body.get("chart")
        if chart_kind is not None and not isinstance(chart_kind, str):
            abort(400, description="Select a valid chart option.")
        report = get_report(report_id)
        if not report["reviewed"]:
            abort(409, description="Preview the PDF before sending it.")
        if report["mail_status"] in {"sent", "sending", "unknown"}:
            abort(409, description="This report was already sent, is being sent, or has unconfirmed delivery.")
        if not email_ready():
            raise AssistantError("Email delivery is unavailable. Please contact the site owner.")
        document = pdf_document(report["document"], chart_kind)
        rate_limit("email", 3, 3600)
        session_key = hmac.new(app.secret_key.encode(), session["csrf"].encode(), hashlib.sha256).hexdigest()
        recipient_key = hmac.new(app.secret_key.encode(), recipient.lower().encode(), hashlib.sha256).hexdigest()
        for key, maximum, seconds in (
            ("email-session-" + session_key, 3, 3600),
            ("email-recipient-" + recipient_key, 3, 86400),
            ("email-global-hour", 20, 3600),
            ("email-global-day", 50, 86400),
        ):
            if not store.allow(key, maximum, seconds):
                LOGGER.warning("Email sending limit reached")
                abort(429, description="The email sending limit has been reached. Please try again later or download the PDF.")
        pdf = build_pdf(document)
        if not store.claim_email(report_id, chat_id()):
            abort(409, description="This report was already sent, is being sent, or has unconfirmed delivery.")
        try:
            send_report(document["title"], pdf, recipient)
        except DeliveryUncertain as error:
            store.email_status(report_id, chat_id(), "unknown")
            log_event(
                "email.delivery", "unknown", level=logging.ERROR,
                report_id=report_id, error_type=type(error).__name__, detail=str(error),
            )
            raise
        except AssistantError as error:
            store.email_status(report_id, chat_id(), "failed")
            log_event(
                "email.delivery", "failed", level=logging.ERROR,
                report_id=report_id, error_type=type(error).__name__, detail=str(error),
            )
            raise
        store.email_status(report_id, chat_id(), "sent")
        log_event("email.delivery", "success", report_id=report_id, detail="smtp_accepted")
        return jsonify(message="Gmail accepted the PDF for delivery. Check the recipient's inbox and spam folder.")

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=8502, debug=False, threaded=True)
