# Sage Pilot: Predictive Analytics and Deep Learning module

Status: **The predictive roadmap features are implemented behind bounded optional dependencies and deployment
settings. Distributed worker services, GPU quota and external service credentials remain operational requirements.**

Contents: [Gap analysis](#1-gap-analysis) · [Architecture](#2-architecture) · [Implementation plan](#3-technical-implementation-plan) ·
[Database changes](#4-database-changes) · [API specification](#5-api-specification) · [UI/UX](#6-uiux-changes) ·
[Security and governance](#7-security-and-governance) · [Deployment](#8-deployment-plan) · [Testing](#9-testing-strategy) ·
[Rollback](#10-rollback-strategy) · [Roadmap](#11-phased-roadmap) · [User guide](USER_GUIDE.md)

---

## 1. Gap analysis

What Sage Pilot had before this work: chat over MySQL and Excel, Data Story (upload, clean, chart, narrative), simple
forecasting in `forecasting.py` used by Data Story, Parquet conversion for large files, PDF reports, Power BI embedding,
Microsoft sign-in for the private app, session-scoped storage in SQLite, and Azure OpenAI.

| Requirement | Before | After Phase 1 | Remaining gap (phase) |
|---|---|---|---|
| Regression | None | Ridge, random forest and gradient boosting, chosen by 3-fold cross-validation, scored on a 20% holdout | None for tabular data |
| Classification | None | Logistic regression, random forest and gradient boosting, up to 20 classes, class probabilities | None for tabular data |
| Clustering | None | K-means with automatic k (silhouette) and plain-language traits per group | DBSCAN/hierarchical options (2) |
| Forecasting with trend and seasonality | Linear trend in Data Story charts | Seasonal naive, exponential smoothing (level and damped trend) and trend+seasonal regression, back-tested; trend and seasonality strength; ~95% range | Prophet/SARIMAX, holidays, exogenous drivers (2) |
| Anomaly detection | None | Isolation forest or PyTorch autoencoder with a reason or score for each flagged row | None |
| Customer segmentation | None | RFM scoring with named segments (Champions, Loyal, At risk, Lost…) | CLV and churn models (2) |
| Automated feature engineering and selection | None | Date parts, one-hot categories, missing-value indicators; drops IDs, constants, mostly empty and personal columns; mutual-information selection to 40 features; leakage warnings | Lag/rolling features, target encoding (2) |
| Metrics: RMSE, MAE, MAPE, R², Accuracy, Precision, Recall, F1, ROC-AUC, confusion matrix | None | All of them | None |
| Explainability | None | SHAP global and per-row explanations when installed, with permutation importance fallback | None |
| Deep learning | None | PyTorch MLP, LSTM, GRU, 1-D CNN, Transformer and autoencoder | TensorFlow/Keras is not required |
| Training, validation, tuning, inference | None | Cross-validation, holdout validation and bounded classic/PyTorch hyperparameter search | None |
| GPU acceleration | None | Automatic CUDA/MPS selection with explicit CPU fallback | External GPU quota and worker pools are deployment concerns |
| Model versioning and experiment tracking | None | Every run saved with name + version, parameters, metrics and an encrypted model; history and side-by-side comparison | MLflow registry and promotion stages (3) |
| CSV and Excel sources | Yes (Data Story) | Used directly | None |
| SQL Server, PostgreSQL, MySQL, Azure SQL, Synapse, Snowflake, Databricks, SharePoint, Power BI datasets | MySQL in chat only | Configured, bounded connectors with environment-only credentials | None |
| Automated cleansing and preprocessing | Data Story rules and AI cleaning | Training uses the cleaned copy; preprocessing is part of each model | None |
| Scheduled and incremental refresh | Power BI refresh only | Persisted UTC cron schedules, retries, connector refresh and retraining; watermark logic is supplied in the bounded SELECT query | Distributed job queue remains deployment-specific |
| Executive dashboard with KPIs, forecasts, trends, insights | Data Story charts | `/predict` results view: KPIs, narrative, forecast chart, drivers, metrics | Saved dashboards, Power BI write-back (2) |
| Export to PPTX, PDF, Excel, CSV | PDF (chat), CSV (Data Story) | All four for every run | None |
| Generated PowerPoint (summary, data quality, KPI, forecast, performance, recommendations) | None | All six slide types, with native charts and tables | Company template support (2) |
| Narrative summaries, drivers, recommended actions | Data Story summary | Rule-based narrative always; Azure OpenAI narrative on request from summary figures only | None |
| Role-based access control | Owner/anonymous only | viewer / analyst / admin, set per identity with `ML_ROLE_MAP` | Entra ID groups (2) |
| Audit of training and prediction | App logs | Hash-chained audit table for train, predict, export, delete and denied requests; integrity check | Export to Log Analytics/Sentinel (2) |
| Encryption and credential management | Key Vault for secrets; HTTPS | Models sealed with Fernet (AES + HMAC); key from `ML_MODEL_KEY` | Key Vault-managed key rotation (2) |

## 2. Architecture

```mermaid
flowchart LR
  U[Browser: /predict page] -->|JSON + CSRF| API[predict_api.py<br/>Flask routes, RBAC, rate limits]
  DS[(Data Story store<br/>cleaned Parquet)] --> API
  API -->|one job at a time| ENG[predictive.py<br/>features, models, metrics, forecasts]
  ENG --> INS[predictive_insights.py<br/>KPIs, data quality, narrative]
  INS -.->|summary figures only, opt-in| AOAI[Azure OpenAI]
  API --> ST[predictive_store.py]
  ST -->|runs, versions, metrics| DB[(SQLite: ml_runs)]
  ST -->|Fernet-sealed model| DB
  ST -->|hash-chained events| AUD[(SQLite: ml_audit)]
  API --> EXP[predictive_export.py<br/>PPTX, PDF, XLSX, CSV]
  CON[ predictive_connectors.py<br/>SQL, cloud, SharePoint, Power BI ] --> DS
  DL[predictive_deep.py<br/>PyTorch CPU/GPU] --> ENG
  SCH[predictive_scheduler.py<br/>refresh and retrain] --> API
```

Request flow for a training run: the page posts the dataset id and task → the API checks the role, validates every
column name and number → loads the session's cleaned file → runs the engine inside the shared one-slot work lock (so a
large job cannot starve the app) → builds KPIs, data quality and the narrative → stores the run and the sealed model
→ writes an audit record → returns the full report.

## 3. Technical implementation plan

| Component | File | Responsibility |
|---|---|---|
| Engine | `predictive.py` | Feature specification, feature selection, the six tasks, metrics, permutation importance, forecasting and back-testing, scoring new rows |
| Store | `predictive_store.py` | `ml_runs` and `ml_audit` tables, versioning, retention, Fernet vault, roles (`PERMISSIONS`, `resolve_role`) |
| Insights | `predictive_insights.py` | Data-quality summary, KPI cards, rule-based narrative, optional Azure OpenAI narrative |
| Export | `predictive_export.py` | PowerPoint (python-pptx), PDF (reportlab), Excel with charts (openpyxl), CSV |
| API | `predict_api.py` | Routes, validation, RBAC, audit, rate limits; registered from `create_app` in `app.py` |
| UI | `templates/predict.html`, `static/predict.js`, `static/predict.css` | Set-up form, results, history and comparison, scoring, audit view |

Limits that keep the shared app responsive: 20,000 training rows (larger files are sampled and say so), 40 features,
20 classes, 1,000 rows per scoring request, 60 saved runs per session, 6 training runs per minute per address.

## 4. Database changes

Predictive runs, audit events and schedules are created automatically in the existing SQLite store (`STORE_PATH`).
No migration step is needed and existing tables are unchanged.

```sql
CREATE TABLE ml_runs (
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, story_id TEXT, filename TEXT, name TEXT NOT NULL,
  version INTEGER NOT NULL, task TEXT NOT NULL, params TEXT NOT NULL, metrics TEXT NOT NULL,
  result TEXT NOT NULL, model BLOB, created REAL NOT NULL, expires REAL NOT NULL);
CREATE INDEX ml_runs_owner ON ml_runs(owner, created);
CREATE UNIQUE INDEX ml_runs_version ON ml_runs(owner, name, version);

CREATE TABLE ml_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
  action TEXT NOT NULL, status TEXT NOT NULL, run_id TEXT, story_id TEXT, detail TEXT NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
```

- `model` holds the Fernet-encrypted joblib bundle; it is never unpickled unless the signature verifies.
- Runs expire after 30 days and are deleted with the session's history. Audit records are kept for 365 days.
- Each audit record stores the SHA-256 of the previous record, so an edited, removed or re-ordered record is detected.
- Phase 2 (multi-user) moves both tables to Azure SQL/PostgreSQL with the same columns plus `tenant_id`.

## 5. API specification

All routes are under the existing app, use the existing session, and return JSON errors as `{"error": "..."}`. POST
requests need `Content-Type: application/json` and the `X-CSRF-Token` header (the page sends both).

| Method and path | Role permission | Body / query | Response |
|---|---|---|---|
| `GET /predict` | – | – | The page |
| `GET /api/predict/capabilities` | – | – | `tasks`, `role`, `permissions`, `exports`, `gpu`, `libraries`, `deferred`, `ai_available`, `limits` |
| `GET /api/predict/datasets` | view | – | `datasets`: the session's Data Story files |
| `GET /api/predict/datasets/{id}/columns` | view | – | `columns` (name, type, distinct, missing_pct), `rows`, `suggested` |
| `POST /api/predict/runs` | train | `story_id`, `task`, optional `name`, `target`, `exclude[]`, `k` (2–12), `customer_column`, `date_column`, `value_column`, `horizon` (1–36), `aggregate` (sum/mean/count), `frequency` (D/W/M/Q), `contamination` (0.005–0.2), `ai` (bool) | 201 with the run: `id, name, version, task, params, metrics, result, narrative, kpis, data_quality, can_predict` |
| `GET /api/predict/runs?story_id=` | view | – | `runs`: id, name, version, task, metrics, created, can_predict |
| `GET /api/predict/runs/{id}` | view | – | The run, as above |
| `POST /api/predict/runs/{id}/predict` | predict | `rows`: 1–1,000 objects of column → plain value | `predictions`, plus `probabilities`/`confidence` (classification) or `scores` (anomaly) |
| `GET /api/predict/runs/{id}/export?format=pptx\|pdf\|xlsx\|csv` | export | – | File download `<name>_v<version>.<format>` |
| `POST /api/predict/runs/{id}/delete` | delete | `{"confirm": true}` | `{"ok": true}` |
| `GET /api/predict/audit` | audit | – | `events` (latest 200), `integrity`: `{ok, checked, broken_at}` |

Status codes: 400 invalid input, 403 role not allowed or bad CSRF, 409 file not cleaned yet, 415 not JSON,
422 run or file not found / not usable, 429 rate limit.

## 6. UI/UX changes

- New **Predict** pill in the chat's module bar and a **Predictive analytics** item in the profile menu.
- `/predict` page, in the same style and light/dark themes as Data Story:
  1. **Set up a run**: dataset (cleaned files only), task, and only the fields that task needs; columns to leave out;
     upload/import controls, model engine, device, trials and optional AI narrative.
  2. **Results**: KPI cards, narrative (summary, drivers, recommended actions, caveats), warnings (for example a likely
     leak), forecast chart with range, model metrics and the models compared, driver bars, confusion matrix, detail
     table, export buttons, and a scoring box for new rows.
  3. **Experiment history**: every run with its version and key metrics; open, delete (admin) and compare.
  4. **Audit log** (admin only) with the integrity result.
  5. **Schedules**: persisted retraining and connector-refresh jobs with pause/delete controls and retry status.
  6. **Advanced capabilities**: SHAP, PyTorch architectures, GPU selection, connectors and scheduling are shown
     with their current dependency status.
- All text from data is inserted with `textContent`; the chart is built with SVG elements, so no data is ever
  interpreted as HTML.

## 7. Security and governance

- **Roles**: `viewer` (view, predict, export), `analyst` (+ train), `admin` (+ delete, audit). The private and local
  apps default to `admin` (single owner); the public app defaults to `analyst`. Set `ML_ROLE_MAP` to a JSON object of
  `"tenant:oid": "role"`, with `"*"` for everyone else, and `ML_DEFAULT_ROLE` to change the default.
- **Isolation**: datasets and runs belong to the browser session (private app: the signed-in Microsoft account's
  session). Another session gets "not found".
- **Audit**: train, predict, export, delete and every denied request. Details hold parameters and counts only, never
  row values.
- **Encryption**: models are sealed with Fernet. Set `ML_MODEL_KEY` (generate with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) and keep it in Key Vault.
  Without it, the key is derived from the app secret.
- **Privacy**: personal columns (names, emails, phones and similar) are excluded from features; the AI narrative
  receives summary figures only.
- **Abuse limits**: rate limits per address, row and feature caps, and one heavy job at a time.

## 8. Deployment plan

1. Predictive dependencies are in `requirements.txt` (scikit-learn, statsmodels, SHAP, PyTorch and connector
   drivers). Use a GPU-capable base image only for a deployment that actually has GPU quota.
2. Optional settings: `ML_MODEL_KEY`, `ML_ROLE_MAP`, `ML_DEFAULT_ROLE`, `PREDICT_DATA_SOURCES` and
   `ML_SCHEDULER_ENABLED`. No setting is required for classic CSV/Excel analysis.
3. Public demo (Container Apps): `PATH=$PWD/.local-tools/azure-cli/bin:$PATH ./deploy-azure-aca.sh`.
4. Private app (App Service): build a tagged image with `az acr build --registry <acr> --image sage-private:<tag> .`,
   then `az webapp config container set ... --container-image-name <acr>.azurecr.io/sage-private:<tag>` and restart.
5. Smoke test: `/predict` loads; `/api/predict/capabilities` returns the role; train a forecast on a cleaned file and
   download the PPTX.

## 9. Testing strategy

| Layer | Tests | Where |
|---|---|---|
| Engine | Every task, every metric, forecast range ordering, scoring new rows, bad input | `tests/test_predictive.py` (`EngineTests`) |
| Insights and export | AI narrative fallback, no row data in the AI prompt, all six slide types, charts present, PDF/XLSX/CSV open | `InsightAndExportTests` |
| API | Page, capabilities, train, versioning, scoring, all exports, session isolation, history delete, validation, roles, audit integrity, no row values in audit | `PredictApiTests` |
| Store | Versions, owner scoping, tamper detection, roles | `tests/test_predictive_store.py` |
| Real data | Run on the 130,229-row IHH healthcare file: all six tasks finish (classification ~25 s) | Manual, recorded below |
| UI | JavaScript syntax check; manual check of the page | `node --check static/predict.js` |

Run everything with `.venv/bin/python -m unittest discover -s tests` (move a local `.env` with `LOCAL_APP=true` aside
first). Real-data result on IHH (synthetic data, so weak signal is expected and reported honestly): bill amount R²
~0.01–0.05, payment status F1 ~0.30, daily forecast MAPE ~5–8%.

## 10. Rollback strategy

- **Code**: the module is additive. Re-deploy the previous image tag; the previous private tag is recorded in the
  deployment log (currently `sage-private:powerbi-datastory-202611171618`, and before it
  `sage-private:handsfree-ai-202611021115`).
- **Data**: the predictive tables are ignored by older versions, so no database rollback is needed. To remove them:
  `DROP TABLE ml_runs; DROP TABLE ml_audit; DROP TABLE ml_schedules;` (this deletes saved runs, audit history and
  schedules; export the audit first).
- **Feature switch**: removing the `predict_api.register(...)` call in `app.py` hides the page and API without touching
  anything else.

## 11. Phased roadmap

Effort is for one full-stack engineer; weeks assume testing and documentation are included.

| Phase | Scope | Effort | Depends on |
|---|---|---|---|
| **1 (done)** | Six tasks, automatic features and selection, all required metrics, permutation importance, forecasting with trend/seasonality, versioned and encrypted runs, comparison, roles, hash-chained audit, PPTX/PDF/XLSX/CSV, rule and AI narratives | Done | Data Story |
| **2a (done)** | SHAP global/per-row explanations and bounded classic hyperparameter search | Done | Optional `shap` dependency |
| **2b (done)** | SQL Server, Azure SQL, Synapse, PostgreSQL, MySQL, Snowflake, Databricks SQL, SharePoint and Power BI connectors with environment-only credentials | Done | Connector packages and external credentials |
| **2c (done)** | Persistent UTC scheduler for refresh and retraining, retries, due-job leases and watermark queries | Done | `ML_SCHEDULER_ENABLED` worker process |
| **2d** | Multi-user: move `ml_runs`/`ml_audit` to Azure SQL; Entra ID group roles; audit export to Log Analytics | 2–3 weeks | Azure SQL instance |
| **3a (done)** | PyTorch MLP, LSTM, GRU, 1-D CNN, Transformer and autoencoder, bounded model search and progress in the page | Done | Optional `torch` dependency |
| **3b (done in-process)** | Automatic CUDA/MPS selection with CPU fallback | Done | GPU hardware/quota and a GPU-capable worker image |
| **3c** | MLflow tracking and model registry with staging/production promotion | 2 weeks | 3a |
| **4** | Saved executive dashboards, Power BI write-back of forecasts, company PowerPoint templates | 3–4 weeks | 2b, Power BI workspace on Fabric or Embedded capacity |

Remaining enterprise work is multi-user Azure SQL storage, MLflow registry, executive dashboards and external
service provisioning. The main blockers are Power BI capacity/app registration, GPU quota and Azure SQL.
