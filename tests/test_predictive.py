import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import load_workbook
from pptx import Presentation

import predictive
import predictive_export
import predictive_insights as insights
from app import create_app
from sql_assistant import AssistantError


def sales_frame(rows=420, seed=1):
    rng = np.random.default_rng(seed)
    days = pd.date_range("2024-01-01", periods=rows, freq="D")
    region = rng.choice(["North", "South", "East"], rows)
    units = rng.integers(1, 40, rows)
    price = rng.uniform(5, 50, rows).round(2)
    revenue = (units * price * np.where(region == "North", 1.3, 1.0) + rng.normal(0, 5, rows)).round(2)
    return pd.DataFrame({"order_date": days, "region": region, "customer": [f"C{i % 45}" for i in range(rows)],
                         "units": units, "price": price, "revenue": revenue,
                         "segment": np.where(revenue > np.median(revenue), "high", "low")})


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frame = sales_frame()

    def test_regression_reports_all_metrics_and_finds_the_driver(self):
        out = predictive.run_task(self.frame, {"task": "regression", "target": "revenue", "exclude": ["segment"]})
        metrics = out["result"]["metrics"]
        self.assertEqual(set(metrics), {"rmse", "mae", "mape", "r2"})
        self.assertGreater(metrics["r2"], 0.7)
        self.assertIn(out["result"]["importance"][0]["feature"], {"units", "price"})
        scored = predictive.predict_rows(out["bundle"], self.frame.head(3).drop(columns=["revenue"]))
        self.assertEqual(len(scored["predictions"]), 3)

    def test_classification_metrics_and_confusion_matrix(self):
        out = predictive.run_task(self.frame, {"task": "classification", "target": "segment", "exclude": ["revenue"]})
        result = out["result"]
        self.assertTrue({"accuracy", "precision", "recall", "f1", "roc_auc"} <= set(result["metrics"]))
        self.assertEqual(len(result["confusion_matrix"]["matrix"]), 2)
        self.assertIn("probabilities", predictive.predict_rows(out["bundle"], self.frame.head(2)))

    def test_three_model_workflow_holds_out_test_rows_and_reports_all_models(self):
        frame = self.frame.copy()
        frame.loc[0, "segment"] = ""
        seen = []
        original_fit = predictive.FeatureSpec.fit

        def capture_fit(spec, data, *args, **kwargs):
            seen.append(set(data.index))
            return original_fit(spec, data, *args, **kwargs)

        with mock.patch.object(predictive.FeatureSpec, "fit", capture_fit):
            result = predictive.run_task(frame, {"task": "classification", "target": "segment",
                                                  "exclude": ["revenue"], "three_model_workflow": True})["result"]
        self.assertEqual(result["rows_used"], len(frame) - 1)
        self.assertEqual(result["test_rows"], int(np.ceil((len(frame) - 1) * 0.2)))
        self.assertEqual({c["model"] for c in result["candidates"]},
                         {"Logistic regression", "Decision tree", "Random forest"})
        self.assertTrue(all({"accuracy", "precision", "recall", "f1", "roc_auc", "confusion_matrix"} <= set(c)
                            for c in result["candidates"]))
        self.assertTrue(all(sum(map(sum, c["confusion_matrix"]["matrix"])) == result["test_rows"]
                            for c in result["candidates"]))
        self.assertEqual(next(c for c in result["candidates"] if c["model"] == result["model"])["cv_score"],
                         max(c["cv_score"] for c in result["candidates"]))
        self.assertTrue(all(indices <= seen[0] for indices in seen[1:]))
        self.assertEqual(len(seen[0]), result["train_rows"])
        self.assertTrue(any(c.startswith("probability: ") for c in result["table"]["columns"]))
        self.assertAlmostEqual(sum(result["table"]["rows"][0][3:]), 1.0, places=3)
        self.assertTrue(result["eda"]["statistics"]["rows"])
        self.assertTrue(result["eda"]["correlation"]["matrix"])

    def test_three_model_multiclass_auc(self):
        frame = self.frame.copy()
        frame["segment"] = pd.cut(frame["units"], [0, 13, 26, 40], labels=["low", "medium", "high"]).astype(str)
        result = predictive.run_task(frame, {"task": "classification", "target": "segment",
                                              "exclude": ["revenue"], "three_model_workflow": True})["result"]
        self.assertEqual(len(result["classes"]), 3)
        self.assertTrue(all(c["roc_auc"] is not None and c["averaging"] == "weighted across classes"
                            for c in result["candidates"]))

    def test_optional_shap_explanations_are_bounded_and_do_not_break_scoring(self):
        class Explanation:
            def __init__(self, rows, value=0.0):
                self.values = np.full((len(rows), len(rows.columns)), value)
                self.base_values = np.full(len(rows), value)

        class FakeExplainer:
            def __init__(self, predict, masker, algorithm):
                self.predict = predict

            def __call__(self, rows, max_evals=None):
                return Explanation(rows, 1.25)

        fake = type("FakeShap", (), {"Explainer": FakeExplainer})()
        with mock.patch.object(predictive, "_load_shap", return_value=fake):
            out = predictive.run_task(self.frame, {"task": "regression", "target": "revenue", "exclude": ["segment"]})
        self.assertEqual(out["result"]["explanation"]["status"], "available")
        self.assertTrue(out["result"]["shap_importance"])
        self.assertGreater(out["result"]["explanation"]["rows_explained"], 0)

        rows = self.frame.head(105).drop(columns=["revenue"])
        with mock.patch.object(predictive, "_load_shap", return_value=fake):
            scored = predictive.predict_rows(out["bundle"], rows)
        self.assertEqual(len(scored["predictions"]), 105)
        self.assertEqual(len(scored["explanations"]), predictive.SHAP_SCORE_ROWS)
        self.assertTrue(scored["explanation"]["limited"])
        self.assertTrue(all(item["features"] for item in scored["explanations"]))

    def test_shap_unavailable_and_unsupported_are_safe_fallbacks(self):
        with mock.patch.object(predictive, "_load_shap", return_value=None):
            out = predictive.run_task(self.frame, {"task": "regression", "target": "revenue", "exclude": ["segment"]})
        self.assertEqual(out["result"]["explanation"]["status"], "unavailable")
        scored = predictive.predict_rows(out["bundle"], self.frame.head(2).drop(columns=["revenue"]))
        self.assertEqual(len(scored["predictions"]), 2)
        self.assertEqual(scored["explanations"], [])

        broken = type("BrokenShap", (), {"Explainer": mock.Mock(side_effect=RuntimeError("unsupported"))})()
        with mock.patch.object(predictive, "_load_shap", return_value=broken):
            out = predictive.run_task(self.frame, {"task": "regression", "target": "revenue", "exclude": ["segment"]})
        self.assertEqual(out["result"]["explanation"]["status"], "unsupported")
        self.assertIn("Permutation feature importance", out["result"]["explanation"]["fallback"])

    def test_forecast_backtests_candidates_and_returns_a_band(self):
        result = predictive.run_task(self.frame, {"task": "forecast", "date_column": "order_date", "value_column": "revenue",
                                                  "horizon": 4, "frequency": "W"})["result"]
        forecast = result["forecast"]
        self.assertEqual(len(forecast["values"]), 4)
        self.assertTrue(all(lo <= v <= hi for lo, v, hi in zip(forecast["lower"], forecast["values"], forecast["upper"])))
        self.assertGreaterEqual(len(result["candidates"]), 2)

    def test_expected_change_compares_equal_windows(self):
        days = pd.date_range("2022-01-01", "2024-12-31", freq="D")
        flat = pd.DataFrame({"day": days, "value": 10.0})
        result = predictive.run_task(flat, {"task": "forecast", "date_column": "day", "value_column": "value",
                                            "horizon": 6, "frequency": "M"})["result"]
        self.assertEqual(result["period_name"], "month")
        self.assertLess(abs(result["expected_change_pct"]), 5)  # summing 6 forecasts against 12 months gave about -50%
        self.assertIn("next month", insights.narrate(result)["summary"])

    def test_unsupervised_tasks(self):
        clusters = predictive.run_task(self.frame, {"task": "clustering", "k": 3})
        self.assertEqual(clusters["result"]["metrics"]["clusters"], 3)
        anomaly = predictive.run_task(self.frame, {"task": "anomaly", "contamination": 0.05})
        self.assertGreater(anomaly["result"]["metrics"]["anomalies"], 0)
        self.assertEqual(len(predictive.score_unsupervised(anomaly["bundle"], self.frame.head(5))["predictions"]), 5)
        segments = predictive.run_task(self.frame, {"task": "segmentation", "customer_column": "customer",
                                                    "date_column": "order_date", "value_column": "revenue"})
        self.assertEqual(segments["result"]["metrics"]["customers"], 45)

    def test_bad_requests_are_explained(self):
        with self.assertRaises(AssistantError):
            predictive.run_task(self.frame, {"task": "magic"})
        with self.assertRaises(AssistantError):
            predictive.run_task(self.frame, {"task": "regression", "target": "region"})


class InsightAndExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frame = sales_frame()
        result = predictive.run_task(frame, {"task": "forecast", "date_column": "order_date", "value_column": "revenue"})["result"]
        cls.run_record = {"name": "Sales forecast", "version": 2, "created": 1.7e9, "filename": "sales.csv", "result": result,
                          "narrative": insights.narrate(result), "kpis": insights.kpis(result, frame),
                          "data_quality": insights.data_quality(frame, {"cleaned": True})}

    def test_ai_narrative_falls_back_to_rules_and_sees_no_rows(self):
        prompts = []

        def broken(prompt):
            prompts.append(prompt)
            raise RuntimeError("offline")

        narrative = insights.narrate(self.run_record["result"], broken)
        self.assertIn("fixed rules", narrative["ai_note"])
        self.assertTrue(narrative["summary"])
        self.assertNotIn("C1", prompts[0])  # customer ids never reach the model
        good = insights.narrate(self.run_record["result"], lambda _: json.dumps({"summary": "Up.", "drivers": ["Trend"], "recommendations": ["Stock up"]}))
        self.assertEqual((good["summary"], good["source"]), ("Up.", "ai"))

    def test_every_export_format_opens(self):
        pptx, _, name = predictive_export.export_run(self.run_record, "pptx")
        self.assertEqual(name, "Sales_forecast_v2.pptx")
        deck = Presentation(io.BytesIO(pptx))
        titles = [next((s.text_frame.text for s in slide.shapes if s.has_text_frame and s.text_frame.text), "") for slide in deck.slides]
        for title in ("Executive summary", "Data quality", "Key performance indicators", "Forecast", "Model performance", "Recommendations"):
            self.assertIn(title, titles)
        self.assertTrue(any(shape.has_chart for slide in deck.slides for shape in slide.shapes))
        self.assertTrue(predictive_export.export_run(self.run_record, "pdf")[0].startswith(b"%PDF"))
        book = load_workbook(io.BytesIO(predictive_export.export_run(self.run_record, "xlsx")[0]))
        self.assertIn("Forecast", book.sheetnames)
        rows = list(csv.reader(io.StringIO(predictive_export.export_run(self.run_record, "csv")[0].decode("utf-8-sig"))))
        self.assertGreater(len(rows), 5)
        with self.assertRaises(ValueError):
            predictive_export.export_run(self.run_record, "docx")


class PredictApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.client, self.csrf = self.make_client()

    def tearDown(self):
        self.directory.cleanup()

    def make_client(self, **config):
        app = create_app({"TESTING": True, "STORE_PATH": self.root / "test.sqlite3", "LOG_DIR": self.root / "logs", **config})
        client = app.test_client()
        client.get("/")
        with client.session_transaction() as session:
            return client, session["csrf"]

    def post(self, path, data, client=None, csrf=None):
        return (client or self.client).post(path, json=data, headers={"X-CSRF-Token": csrf or self.csrf})

    def cleaned_story(self, client=None, csrf=None):
        frame = sales_frame()
        frame["order_date"] = frame["order_date"].dt.strftime("%Y-%m-%d")
        response = (client or self.client).post(
            "/api/story/upload", data={"file": (io.BytesIO(frame.to_csv(index=False).encode()), "sales.csv")},
            headers={"X-CSRF-Token": csrf or self.csrf}, content_type="multipart/form-data")
        identity = response.get_json()["id"]
        self.assertTrue(self.post(f"/api/story/{identity}/clean", {"mode": "rules"}, client, csrf).get_json()["cleaned"])
        return identity

    def test_page_and_capabilities(self):
        page = self.client.get("/predict")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"predict.js", page.data)
        self.assertIn(b'id="predict-file"', page.data)
        self.assertIn(b'id="model-engine"', page.data)
        self.assertIn(b'id="schedule-cron"', page.data)
        self.assertIn(b"Upload and clean", page.data)
        caps = self.client.get("/api/predict/capabilities").get_json()
        self.assertEqual(caps["role"], "analyst")
        self.assertIn("train", caps["permissions"])
        self.assertIn("forecast", caps["tasks"])
        self.assertTrue(caps["scheduling"])
        self.assertIn("explanations", caps)
        self.assertIn("torch", caps["libraries"])

    def test_schedules_are_scoped_and_controllable(self):
        identity = self.cleaned_story()
        created = self.post("/api/predict/schedules", {
            "operation": "retrain", "schedule": "@daily",
            "source_ref": {"kind": "story", "id": identity},
            "payload": {"training": {"task": "anomaly", "name": "Scheduled anomaly"}},
            "enabled": True, "max_retries": 2,
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        job_id = created.get_json()["id"]
        self.assertEqual(len(self.client.get("/api/predict/schedules").get_json()["schedules"]), 1)
        paused = self.post(f"/api/predict/schedules/{job_id}", {"enabled": False})
        self.assertEqual(paused.status_code, 200)
        self.assertFalse(paused.get_json()["enabled"])
        deleted = self.post(f"/api/predict/schedules/{job_id}/delete", {"confirm": True})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get("/api/predict/schedules").get_json()["schedules"], [])

    def test_train_version_score_export_and_history(self):
        identity = self.cleaned_story()
        columns = self.client.get(f"/api/predict/datasets/{identity}/columns").get_json()
        self.assertIn("revenue", [c["name"] for c in columns["columns"]])
        body = {"story_id": identity, "task": "regression", "target": "revenue", "exclude": ["segment"], "name": "Revenue model"}
        first = self.post("/api/predict/runs", body)
        self.assertEqual(first.status_code, 201, first.get_json())
        run = first.get_json()
        self.assertEqual((run["version"], run["task"]), (1, "regression"))
        self.assertIn("r2", run["metrics"])
        self.assertTrue(run["narrative"]["summary"])
        self.assertEqual(self.post("/api/predict/runs", body).get_json()["version"], 2)

        scored = self.post(f"/api/predict/runs/{run['id']}/predict", {"rows": [{"units": 10, "price": 20, "region": "North"}]})
        self.assertEqual(scored.status_code, 200, scored.get_json())
        self.assertEqual(len(scored.get_json()["predictions"]), 1)
        self.assertEqual(self.post(f"/api/predict/runs/{run['id']}/predict", {"rows": [{"x": [1]}]}).status_code, 400)

        for kind, magic in (("pptx", b"PK"), ("pdf", b"%PDF"), ("xlsx", b"PK"), ("csv", b"")):
            response = self.client.get(f"/api/predict/runs/{run['id']}/export?format={kind}")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(magic))
            self.assertIn(f"Revenue_model_v1.{kind}", response.headers["Content-Disposition"])
        self.assertEqual(len(self.client.get("/api/predict/runs").get_json()["runs"]), 2)

        forecast = self.post("/api/predict/runs", {"story_id": identity, "task": "forecast", "date_column": "order_date",
                                                   "value_column": "revenue", "horizon": 3, "frequency": "W"})
        self.assertEqual(forecast.status_code, 201, forecast.get_json())
        self.assertEqual(len(forecast.get_json()["result"]["forecast"]["values"]), 3)
        self.assertFalse(forecast.get_json()["can_predict"])
        self.assertEqual(self.post(f"/api/predict/runs/{forecast.get_json()['id']}/predict", {"rows": [{}]}).status_code, 409)

        other, other_csrf = self.make_client()
        self.assertEqual(other.get(f"/api/predict/runs/{run['id']}").status_code, 422)  # another session cannot see it

        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)
        self.assertEqual(self.client.get("/api/predict/runs").get_json()["runs"], [])

    def test_validation(self):
        identity = self.cleaned_story()
        for body in ({"story_id": identity, "task": "nope"}, {"story_id": identity, "task": "regression", "target": "missing"},
                     {"story_id": identity, "task": "forecast", "date_column": "order_date", "value_column": "revenue", "horizon": 500},
                     {"story_id": identity, "task": "regression"}, {"story_id": 5, "task": "regression"}):
            self.assertEqual(self.post("/api/predict/runs", body).status_code, 400, body)
        self.assertEqual(self.client.get("/api/predict/runs/abc/export?format=exe").status_code, 400)

    def test_three_model_run_exports_and_replay_script(self):
        identity = self.cleaned_story()
        response = self.post("/api/predict/runs", {
            "story_id": identity, "task": "classification", "target": "segment",
            "exclude": ["revenue"], "three_model_workflow": True, "name": "Comparison"
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        run = response.get_json()
        self.assertEqual(len(run["result"]["candidates"]), 3)
        for kind in ("csv", "xlsx", "pptx", "pdf", "py"):
            export = self.client.get(f"/api/predict/runs/{run['id']}/export?format={kind}")
            self.assertEqual(export.status_code, 200, kind)
            if kind == "xlsx":
                book = load_workbook(io.BytesIO(export.data))
                self.assertIn("Model comparison", book.sheetnames)
                self.assertIn("Correlation", book.sheetnames)
                self.assertIn("Model 3 matrix", book.sheetnames)
            elif kind == "pptx":
                deck = Presentation(io.BytesIO(export.data))
                titles = [shape.text_frame.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame]
                self.assertIn("Model comparison", titles)
            elif kind == "csv":
                rows = list(csv.reader(io.StringIO(export.data.decode("utf-8-sig"))))
                self.assertIn(["Model comparison"], rows)
                self.assertIn(["Confusion matrix"], rows)
                self.assertIn(["Numeric correlation matrix"], rows)
            elif kind == "py":
                script = self.root / "analysis.py"
                script.write_bytes(export.data)
                cleaned = self.client.get(f"/api/story/{identity}/download?format=csv")
                self.assertEqual(cleaned.status_code, 200)
                dataset = self.root / "cleaned.csv"
                dataset.write_bytes(cleaned.data)
                directory = self.root / "outputs"
                project = Path(predictive.__file__).parent
                env = {**os.environ, "PYTHONPATH": str(project)}
                replay = subprocess.run([sys.executable, str(script), str(dataset), str(directory)],
                                        cwd=project, env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(replay.returncode, 0, replay.stderr)
                self.assertEqual({p.suffix for p in directory.iterdir()}, {".csv", ".xlsx", ".pptx", ".pdf"})

    def test_roles_and_audit_chain(self):
        viewer, viewer_csrf = self.make_client(ML_DEFAULT_ROLE="viewer")
        denied = self.post("/api/predict/runs", {"story_id": "x", "task": "anomaly"}, viewer, viewer_csrf)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(viewer.get("/api/predict/audit").status_code, 403)

        admin, admin_csrf = self.make_client(ML_DEFAULT_ROLE="admin")
        identity = self.cleaned_story(admin, admin_csrf)
        run = self.post("/api/predict/runs", {"story_id": identity, "task": "anomaly"}, admin, admin_csrf).get_json()
        self.assertEqual(self.post(f"/api/predict/runs/{run['id']}/delete", {}, admin, admin_csrf).status_code, 400)
        self.assertEqual(self.post(f"/api/predict/runs/{run['id']}/delete", {"confirm": True}, admin, admin_csrf).status_code, 200)
        audit = admin.get("/api/predict/audit").get_json()
        actions = [(e["action"], e["status"]) for e in audit["events"]]
        self.assertIn(("train", "ok"), actions)
        self.assertIn(("delete", "ok"), actions)
        self.assertIn(("train", "denied"), actions)
        self.assertTrue(audit["integrity"]["ok"])
        self.assertNotIn("North", json.dumps(audit))  # parameters and counts only, never row values


if __name__ == "__main__":
    unittest.main()
