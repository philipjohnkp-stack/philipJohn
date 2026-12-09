"""Flask routes for the predictive analytics workspace (/predict).

Runs train on a cleaned Data Story file owned by the current session, are stored as versioned experiments with an
encrypted model, and every training, scoring, export and deletion is written to a hash-chained audit log.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import os
import platform
import threading
import time
from io import BytesIO
from typing import Any, Callable, Mapping

import pandas as pd
from flask import Flask, abort, g, jsonify, render_template, request, send_file, session

import data_story as story
import predictive
import predictive_connectors
import predictive_export
import predictive_insights as insights
from predictive_scheduler import PredictiveScheduleStore, ScheduleError
from predictive_store import PERMISSIONS, ModelStore, Vault, resolve_role
from sql_assistant import AssistantError

MAX_SCORE_ROWS = 1000
MAX_NAME = 80
SUPERVISED = {"regression", "classification"}
DEFERRED = []


def _library_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for name in ("sklearn", "statsmodels", "shap", "torch", "pptx", "pandas"):
        try:
            package = {"sklearn": "scikit-learn", "pptx": "python-pptx"}.get(name, name)
            versions[name] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "missing"
    return versions


def _role_map(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except ValueError as error:
        raise ValueError("ML_ROLE_MAP must be a JSON object such as {\"tenant:oid\": \"admin\", \"*\": \"viewer\"}.") from error
    if not isinstance(data, dict) or any(v not in PERMISSIONS for v in data.values()):
        raise ValueError("ML_ROLE_MAP roles must be viewer, analyst or admin.")
    return {str(k): str(v) for k, v in data.items()}


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def register(
    app: Flask, *, store: Any, stories: story.StoryStore, story_owner: Callable[[], str], story_ai: Callable[[str], str],
    rate_limit: Callable[..., None], set_action: Callable[..., None], private_mode: bool, config: Mapping[str, Any],
) -> ModelStore:
    def setting(name: str, default: str = "") -> Any:
        return app.config.get(name, config.get(name, default))

    models = ModelStore(store, Vault(app.secret_key, str(setting("ML_MODEL_KEY") or "")))
    schedules = PredictiveScheduleStore(store)
    datasource_config = setting("PREDICT_DATA_SOURCES")
    if isinstance(datasource_config, Mapping):
        connectors = predictive_connectors.DataSourceRegistry.from_config(datasource_config)
    elif datasource_config:
        connectors = predictive_connectors.DataSourceRegistry.from_json(str(datasource_config))
    else:
        connectors = predictive_connectors.DataSourceRegistry.from_env(environ=config)
    role_map = _role_map(setting("ML_ROLE_MAP"))
    # The private and local apps belong to one owner; public sessions may train but not read the shared audit log.
    default_role = str(setting("ML_DEFAULT_ROLE") or ("admin" if private_mode else "analyst"))
    app.extensions["models"] = models
    app.extensions["predictive_schedules"] = schedules
    app.extensions["predictive_connectors"] = connectors
    shap_enabled = str(setting("ML_SHAP_ENABLED", "false")).lower() in {"1", "true", "yes", "on"}
    os.environ["ML_SHAP_ENABLED"] = "true" if shap_enabled else "false"

    def actor() -> str:
        identity = getattr(g, "private_identity", "")
        if identity:
            return identity
        return "session:" + hashlib.sha256(story_owner().encode()).hexdigest()[:16]

    def role() -> str:
        identity = getattr(g, "private_identity", "")
        return resolve_role(identity, role_map, default_role) if identity else default_role

    def require(permission: str) -> str:
        current = role()
        if permission not in PERMISSIONS[current]:
            models.audit(actor(), current, permission, "denied", detail={"path": request.path})
            abort(403, description=f"Your role ({current}) cannot {permission}. Ask the owner to change ML_ROLE_MAP.")
        return current

    def body() -> dict[str, Any]:
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400, description="Invalid request.")
        return data

    def load_frame(story_id: str, owner: str | None = None) -> tuple[dict[str, Any], pd.DataFrame]:
        record = stories.get(owner or story_owner(), story_id)
        if record["cleaned"] is None:
            abort(409, description="Clean this file in Data Story first, then train on the cleaned copy.")
        frame = story.typed_frame(story.unpack(record["cleaned"]), record["meta"].get("types", {}))
        return record, frame.drop(columns=[story.FLAG_COLUMN], errors="ignore")

    def column(params: dict[str, Any], key: str, frame: pd.DataFrame, required: bool) -> None:
        value = params.get(key)
        if value in (None, ""):
            if required:
                abort(400, description=f"Choose the {key.replace('_', ' ')}.")
            params.pop(key, None)
            return
        if not isinstance(value, str) or value not in frame.columns:
            abort(400, description=f"The {key.replace('_', ' ')} is not a column in this file.")

    def number(params: dict[str, Any], key: str, low: float, high: float, integer: bool = True) -> None:
        if params.get(key) in (None, ""):
            params.pop(key, None)
            return
        value = params[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            abort(400, description=f"{key.title()} must be between {low:g} and {high:g}.")
        params[key] = int(value) if integer else float(value)

    def validated(data: dict[str, Any], frame: pd.DataFrame) -> dict[str, Any]:
        task = data.get("task")
        if task not in predictive.TASKS:
            abort(400, description="Choose a task: " + ", ".join(predictive.TASKS) + ".")
        allowed = {"task", "target", "exclude", "k", "customer_column", "date_column", "value_column", "contamination",
                   "horizon", "aggregate", "frequency", "engine", "tune", "device", "trials", "epochs", "model_types",
                   "three_model_workflow"}
        params = {key: data[key] for key in allowed if key in data}
        exclude = params.get("exclude", [])
        if not isinstance(exclude, list) or len(exclude) > 500 or not all(isinstance(c, str) for c in exclude):
            abort(400, description="Excluded columns must be a list of column names.")
        params["exclude"] = [c for c in exclude if c in frame.columns]
        column(params, "target", frame, task in SUPERVISED)
        column(params, "customer_column", frame, task == "segmentation")
        column(params, "date_column", frame, task in {"segmentation", "forecast"})
        column(params, "value_column", frame, task in {"segmentation", "forecast"})
        number(params, "k", 2, 12)
        number(params, "horizon", 1, 36)
        number(params, "contamination", 0.005, 0.2, integer=False)
        number(params, "trials", 1, 16)
        number(params, "epochs", 1, 100)
        if params.get("aggregate", "sum") not in {"sum", "mean", "count"}:
            abort(400, description="Aggregate must be sum, mean or count.")
        if params.get("frequency") not in (None, "", "D", "W", "M", "Q"):
            abort(400, description="Frequency must be daily (D), weekly (W), monthly (M) or quarterly (Q).")
        if params.get("engine", "classic") not in {"classic", "deep"}:
            abort(400, description="Engine must be classic or deep.")
        if "tune" in params and not isinstance(params["tune"], bool):
            abort(400, description="Tuning must be true or false.")
        if "three_model_workflow" in params and not isinstance(params["three_model_workflow"], bool):
            abort(400, description="Three-model workflow must be true or false.")
        if params.get("three_model_workflow") and (task != "classification" or params.get("engine", "classic") != "classic"):
            abort(400, description="The three-model workflow requires classic classification.")
        if params.get("device", "auto") not in {"auto", "cpu", "cuda", "mps"}:
            abort(400, description="Device must be auto, cpu, cuda or mps.")
        model_types = params.get("model_types")
        if model_types is not None and (
            not isinstance(model_types, list) or not 1 <= len(model_types) <= 5
            or any(item not in {"mlp", "lstm", "gru", "cnn", "transformer"} for item in model_types)
        ):
            abort(400, description="Choose up to five supported deep architectures.")
        if params.get("engine") == "deep" and task in {"clustering", "segmentation"}:
            abort(400, description="The deep engine is available for prediction, forecasting and anomaly detection.")
        return params

    def report_run(run: dict[str, Any]) -> dict[str, Any]:
        stored = run["result"]
        return {**{k: run[k] for k in ("id", "name", "version", "created", "filename", "task", "params", "metrics", "can_predict", "story_id")},
                "result": stored["result"], "narrative": stored["narrative"], "kpis": stored["kpis"],
                "data_quality": stored["data_quality"]}

    def add_cleaned_frame(
        owner: str, filename: str, frame: pd.DataFrame, source: dict[str, Any],
        identity: str | None = None,
    ) -> dict[str, Any]:
        profile = story.column_profile(frame)
        domain, hits = story.detect_domain(list(frame.columns))
        fields = story.suggest_fields(frame, profile)
        settings = {"domain": domain, **{key: fields[key] for key in ("date_column", "measure", "dimension", "second_measure")}}
        checks = story.quality_issues(frame, profile, fields["date_column"])
        cleaned, types, log = story.apply_cleaning(frame, profile, checks["issues"], None, fields["date_column"])
        meta = {
            "filename": filename, "suffix": ".connector", "bytes": 0, "sheet": "", "other_sheets": [],
            "rows": len(frame), "columns": len(frame.columns), "profile": profile, "fields": fields,
            "settings": settings, "domain_hits": hits, **checks, "source": source, "types": types,
            "clean_log": log, "cleaned_rows": len(cleaned), "cleaned_columns": len(cleaned.columns),
        }
        meta["volume"] = story.volume_check(cleaned, meta)
        meta["cleaned_bytes"] = len(story.export_csv(cleaned, types))
        packed = story.pack(cleaned)
        if identity:
            if not stories.replace(owner, identity, meta, frame, packed):
                raise AssistantError("The scheduled source was deleted or expired.")
        else:
            identity = stories.add(owner, filename, frame, meta)
            stories.save(owner, identity, meta, packed)
        return {"id": identity, "filename": filename, "rows": len(cleaned), "columns": len(cleaned.columns), "cleaned": True}

    def connector_query(data: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {"datasource", "sql", "max_rows", "max_cells", "max_cell_chars"}
        query = {key: data[key] for key in allowed if key in data}
        if set(data) - allowed:
            abort(400, description="Connector query contains unsupported fields.")
        if not isinstance(query.get("datasource"), str) or not isinstance(query.get("sql"), str):
            abort(400, description="Choose a datasource and enter one SELECT query.")
        return query

    def perform_train(owner: str, data: dict[str, Any], audit_actor: str, audit_role: str) -> dict[str, Any]:
        story_id, name = data.get("story_id"), data.get("name", "")
        if not isinstance(story_id, str) or not isinstance(name, str) or len(name) > MAX_NAME:
            raise AssistantError("Choose a cleaned dataset and a name of up to 80 characters.")
        started = time.perf_counter()
        with story.heavy_work(timeout=60):
            record, frame = load_frame(story_id, owner)
            params = validated(data, frame)
            output = predictive.run_task(frame, params)
            result = output["result"]
            quality = insights.data_quality(frame, {**record["meta"], "cleaned": True})
            kpi = insights.kpis(result, frame)
        use_ai = data.get("ai") is True and bool(config.get("AZURE_OPENAI_API_KEY"))
        narrative = insights.narrate(result, story_ai if use_ai else None)
        types = {c: t for c, t in record["meta"].get("types", {}).items() if t in {"number", "date"} and c in frame.columns}
        stored = {"result": result, "narrative": narrative, "kpis": kpi, "data_quality": quality,
                  "metrics": result.get("metrics", {}), "types": types}
        saved = models.add_run(owner, story_id, record["filename"], params, stored, output.get("bundle"), name)
        models.audit(audit_actor, audit_role, "train", "ok", run_id=saved["id"], story_id=story_id,
                     detail={**params, "rows_used": result.get("rows_used"), "model": result.get("model"),
                             "seconds": round(time.perf_counter() - started, 1), "version": saved["version"],
                             "ai_narrative": use_ai})
        return report_run(models.get_run(owner, saved["id"]))

    @app.get("/predict")
    def predict_page():
        return render_template("predict.html", csrf=session["csrf"])

    @app.get("/api/predict/capabilities")
    def predict_capabilities():
        current = role()
        return jsonify(
            tasks=list(predictive.TASKS), role=current, permissions=sorted(PERMISSIONS[current]),
            exports=["pptx", "pdf", "xlsx", "csv"], gpu=_library_versions().get("torch", "missing") != "missing",
            libraries=_library_versions(), deferred=DEFERRED, connectors=list(connectors.source_names()),
            scheduling=True,
            explanations=shap_enabled and _library_versions().get("shap", "missing") != "missing",
            ai_available=bool(config.get("AZURE_OPENAI_API_KEY")),
            limits={"train_rows": predictive.MAX_TRAIN_ROWS, "features": predictive.MAX_FEATURES, "score_rows": MAX_SCORE_ROWS},
        )

    @app.get("/api/predict/datasets")
    def predict_datasets():
        require("view")
        return jsonify(datasets=[item for item in stories.list(story_owner())])

    @app.get("/api/predict/connectors")
    def predict_connectors():
        require("view")
        return jsonify(connectors=list(connectors.source_names()))

    @app.post("/api/predict/connectors/load")
    def predict_connector_load():
        current = require("train")
        data = body()
        query = connector_query(data)
        set_action("predict.connector", datasource=query["datasource"])
        rate_limit("predict-connector", 6)
        try:
            result = predictive_connectors.load_dataset(connectors, query, environ=config)
            name = f"{query['datasource']}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            with story.heavy_work(timeout=60):
                loaded = add_cleaned_frame(
                    story_owner(), name, result.frame,
                    {"connector": query["datasource"], "query": query, "truncated": result.truncated},
                )
        except (predictive_connectors.DataSourceError, AssistantError) as error:
            models.audit(actor(), current, "connector", "failed", detail={"source": query["datasource"], "error": str(error)[:300]})
            abort(422, description=str(error))
        models.audit(actor(), current, "connector", "ok", detail={
            "source": query["datasource"], "rows": result.rows, "truncated": result.truncated,
            "redacted_columns": len(result.redacted_columns),
        })
        return jsonify({**loaded, "truncated": result.truncated, "redacted_columns": list(result.redacted_columns)}), 201

    @app.get("/api/predict/datasets/<story_id>/columns")
    def predict_columns(story_id: str):
        require("view")
        with story.heavy_work(timeout=30):
            record, frame = load_frame(story_id)
        types = record["meta"].get("types", {})
        columns = [{"name": str(c), "type": types.get(c) or ("number" if pd.api.types.is_numeric_dtype(frame[c]) else "text"),
                    "distinct": int(frame[c].nunique(dropna=True)), "missing_pct": round(float(frame[c].isna().mean() * 100), 1)}
                   for c in frame.columns]
        fields = record["meta"].get("fields", {})
        return jsonify(id=record["id"], filename=record["filename"], rows=len(frame), columns=columns,
                       suggested={key: fields.get(key) for key in ("date_column", "measure", "dimension")})

    @app.post("/api/predict/runs")
    def predict_train():
        current = require("train")
        data = body()
        if not isinstance(data.get("story_id"), str) or not isinstance(data.get("name", ""), str) or len(data.get("name", "")) > MAX_NAME:
            abort(400, description="Choose a cleaned dataset and a name of up to 80 characters.")
        set_action("predict.train", task=data.get("task"))
        rate_limit("predict-train", 6)
        try:
            run = perform_train(story_owner(), data, actor(), current)
        except AssistantError as error:
            models.audit(actor(), current, "train", "failed", story_id=str(data.get("story_id") or ""),
                         detail={"task": str(data.get("task") or ""), "error": str(error)[:300]})
            raise
        return jsonify(run), 201

    @app.get("/api/predict/runs")
    def predict_runs():
        require("view")
        story_id = request.args.get("story_id", "")
        return jsonify(runs=models.list_runs(story_owner(), story_id))

    @app.get("/api/predict/runs/<run_id>")
    def predict_run(run_id: str):
        require("view")
        return jsonify(report_run(models.get_run(story_owner(), run_id)))

    @app.post("/api/predict/runs/<run_id>/predict")
    def predict_score(run_id: str):
        current = require("predict")
        rows = body().get("rows")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_SCORE_ROWS or not all(
                isinstance(row, dict) and len(row) <= 500 and all(isinstance(k, str) and _scalar(v) for k, v in row.items()) for row in rows):
            abort(400, description=f"Send 1 to {MAX_SCORE_ROWS} rows as objects of column names to plain values.")
        set_action("predict.score", rows=len(rows))
        rate_limit("predict-score", 30)
        run = models.get_run(story_owner(), run_id)
        if not run["can_predict"]:
            abort(409, description="This run has no row-scoring model. Forecasts and segments are re-run, not scored row by row.")
        bundle = models.load_bundle(story_owner(), run_id)
        frame = pd.DataFrame(rows)
        types = {c: t for c, t in run["result"].get("types", {}).items() if c in frame.columns}
        frame = story.typed_frame(frame, types) if types else frame
        scored = predictive.predict_rows(bundle, frame) if run["task"] in SUPERVISED else predictive.score_unsupervised(bundle, frame)
        models.audit(actor(), current, "predict", "ok", run_id=run_id, story_id=run["story_id"], detail={"rows": len(rows)})
        return jsonify(scored)

    @app.get("/api/predict/schedules")
    def predict_schedules():
        require("view")
        return jsonify(schedules=schedules.list(story_owner(), story_owner()))

    @app.post("/api/predict/schedules")
    def predict_schedule_create():
        current = require("train")
        data = body()
        operation = data.get("operation")
        source_ref = data.get("source_ref")
        if not isinstance(source_ref, dict):
            abort(400, description="Choose the run or dataset to schedule.")
        payload = data.get("payload") or {}
        if not isinstance(payload, dict):
            abort(400, description="Schedule payload must be an object.")
        payload = dict(payload)
        connector = payload.get("connector_query")
        connector_story_id = payload.get("connector_story_id")
        if connector is not None:
            payload["connector_query"] = connector_query(connector)
            if connector_story_id != source_ref.get("id"):
                abort(400, description="The connector refresh must target the dataset created by that query.")
        if source_ref.get("kind") == "story":
            stories.get(story_owner(), str(source_ref.get("id") or ""))
            training = payload.get("training") or {}
            if not isinstance(training, dict):
                abort(400, description="Training settings must be an object.")
            training = {**training, "story_id": source_ref["id"]}
            _, frame = load_frame(source_ref["id"])
            validated(training, frame)
            payload["training"] = training
        elif source_ref.get("kind") == "run":
            run = models.get_run(story_owner(), str(source_ref.get("id") or ""))
            payload["training"] = {**run["params"], "story_id": run["story_id"], "name": run["name"]}
        else:
            abort(400, description="Schedule a stored story or run.")
        if operation not in {"refresh", "retrain"}:
            abort(400, description="Operation must be refresh or retrain.")
        if operation == "refresh" and connector is None and source_ref.get("kind") != "story":
            abort(400, description="Refresh schedules need a story or configured connector query.")
        try:
            scheduled = schedules.create(
                story_owner(), story_owner(), operation, str(data.get("schedule") or ""), source_ref,
                payload=payload, enabled=data.get("enabled", True) is not False,
                max_retries=data.get("max_retries", 3),
            )
        except ScheduleError as error:
            abort(400, description=str(error))
        models.audit(actor(), current, "schedule", "ok", story_id=str(source_ref.get("id") or ""),
                     detail={"schedule_id": scheduled["id"], "operation": operation})
        return jsonify(scheduled), 201

    @app.post("/api/predict/schedules/<job_id>")
    def predict_schedule_update(job_id: str):
        current = require("train")
        data = body()
        allowed = {"schedule", "enabled", "max_retries"}
        if set(data) - allowed:
            abort(400, description="Only schedule, enabled and max_retries can be updated.")
        try:
            scheduled = schedules.update(story_owner(), story_owner(), job_id, **data)
        except ScheduleError as error:
            abort(400, description=str(error))
        models.audit(actor(), current, "schedule", "ok", detail={"schedule_id": job_id, "updated": sorted(data)})
        return jsonify(scheduled)

    @app.post("/api/predict/schedules/<job_id>/delete")
    def predict_schedule_delete(job_id: str):
        current = require("train")
        if body().get("confirm") is not True:
            abort(400, description="Confirm deletion of this schedule.")
        if not schedules.delete(story_owner(), story_owner(), job_id):
            abort(404, description="Scheduled job not found.")
        models.audit(actor(), current, "schedule", "deleted", detail={"schedule_id": job_id})
        return jsonify(ok=True)

    def execute_schedule(job: dict[str, Any]) -> dict[str, Any]:
        owner = str(job["owner"])
        payload = job.get("payload") or {}
        training = dict(payload.get("training") or {})
        query = payload.get("connector_query")
        if query:
            result = predictive_connectors.load_dataset(connectors, query, environ=config)
            filename = f"{query['datasource']}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            loaded = add_cleaned_frame(
                owner, filename, result.frame,
                {"connector": query["datasource"], "query": query, "truncated": result.truncated},
                str((job.get("source_ref") or {}).get("id") or "") or None,
            )
            training["story_id"] = loaded["id"]
        if not training.get("story_id"):
            training["story_id"] = (job.get("source_ref") or {}).get("id")
        if not training.get("story_id"):
            raise ScheduleError("The scheduled job has no retraining dataset.")
        training["name"] = training.get("name") or f"Scheduled {job['operation']}"
        return perform_train(owner, training, "scheduled:" + job["id"][:16], "scheduler")

    @app.post("/api/predict/schedules/run-due")
    def predict_run_due_schedules():
        current = require("train")
        completed = schedules.run_due(
            execute_schedule, owner=story_owner(), session_id=story_owner(), limit=10,
        )
        models.audit(actor(), current, "schedule", "ok", detail={"jobs_run": len(completed)})
        return jsonify(jobs=[{"schedule": state, "run_id": result.get("id") if result else None} for state, result in completed])

    @app.get("/api/predict/runs/<run_id>/export")
    def predict_export(run_id: str):
        current = require("export")
        kind = request.args.get("format", "pptx")
        if kind not in {"pptx", "pdf", "xlsx", "csv", "py"}:
            abort(400, description="Choose pptx, pdf, xlsx, csv or py.")
        set_action("predict.export", format=kind)
        rate_limit("predict-export", 20)
        stored_run = models.get_run(story_owner(), run_id)
        run = report_run(stored_run)
        if kind == "py":
            if run["task"] != "classification" or run["params"].get("engine") == "deep":
                abort(400, description="Python export is available for classic classification runs.")
            run["types"] = stored_run["result"].get("types", {})
        content, mime, filename = predictive_export.export_run(run, kind)
        models.audit(actor(), current, "export", "ok", run_id=run_id, story_id=run["story_id"], detail={"format": kind})
        return send_file(BytesIO(content), mimetype=mime, as_attachment=True, download_name=filename)

    @app.post("/api/predict/runs/<run_id>/delete")
    def predict_delete(run_id: str):
        current = require("delete")
        if body().get("confirm") is not True:
            abort(400, description="Confirm deletion of this run.")
        set_action("predict.delete")
        removed = models.delete_run(story_owner(), run_id)
        models.audit(actor(), current, "delete", "ok" if removed else "missing", run_id=run_id)
        if not removed:
            abort(404, description="This run was not found.")
        return jsonify(ok=True)

    @app.get("/api/predict/audit")
    def predict_audit():
        require("audit")
        set_action("predict.audit")
        return jsonify(events=models.audit_events(200), integrity=models.verify_audit())

    scheduler_stop = threading.Event()
    app.extensions["predictive_scheduler_stop"] = scheduler_stop

    def scheduler_worker() -> None:
        interval = max(15, min(int(setting("ML_SCHEDULER_INTERVAL_SECONDS", "60")), 3600))
        while not scheduler_stop.wait(interval):
            try:
                schedules.run_due(execute_schedule, limit=10)
            except Exception as error:
                app.logger.exception("Predictive scheduler cycle failed: %s", error)

    if not app.config.get("TESTING") and str(setting("ML_SCHEDULER_ENABLED", "false")).lower() in {"1", "true"}:
        threading.Thread(target=scheduler_worker, name="predictive-scheduler", daemon=True).start()

    return models
