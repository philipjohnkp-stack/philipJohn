# 🧭 Sage Pilot – AI Data Assistant
### MySQL + Excel + Azure OpenAI — End-to-End Self-Service Analytics Platform

## 📌 Overview

Sage Pilot is a chat-based data assistant that lets business users ask questions in plain English
and get answers straight from their databases and spreadsheets. It covers the entire analytics
workflow — from turning a question into a safe, validated SQL query, through data cleaning,
charting, and machine learning, to executive-ready dashboards and downloadable PDF, Excel, and
PowerPoint reports.

Built end to end between **October and November 2026**: **31 Python modules (~14,700 lines)**,
**13 workspace areas**, **7 data connectors**, **6 deep-learning architectures**, and
**300+ automated tests**. A companion AI agent, **PJDATAPLUS**, answers questions about the platform
from Azure AI Foundry.

---

## 🗂️ Project Structure

```
├── app.py                     # Flask web app: chat, Analyze mode, reports, owner area
├── sql_assistant.py           # Plain English → validated, read-only MySQL query
├── validation.py              # Confirmatory checks on every data answer before it is shown
├── privacy.py                 # Personal-data redaction in results
├── excel_assistant.py         # Chat over uploaded Excel/CSV workbooks
├── data_story.py              # Upload, check quality, clean, chart, and narrate a file
├── parquet_store.py           # Chunked Parquet conversion of large files
├── parquet_assistant.py       # Questions over Parquet with DuckDB (no full load into memory)
├── forecasting.py             # Deterministic trend and forecast for time-series results
├── workbook_builder.py        # Generates .xlsx / macro-enabled .xlsm workbooks on request
│
├── predictive.py              # Regression, classification, clustering, anomalies, forecasting
├── predictive_deep.py         # PyTorch models: MLP, LSTM, GRU, 1-D CNN, Transformer, autoencoder
├── predictive_insights.py     # Executive narrative: data quality, KPIs, drivers, actions
├── predictive_export.py       # PowerPoint, PDF, Excel, and CSV export of a run
├── predictive_connectors.py   # Secure connectors: MySQL, PostgreSQL, SQL Server, Snowflake, ...
├── predictive_scheduler.py    # Scheduled refresh and retraining (cron, UTC)
├── predictive_store.py        # Versioned, encrypted models; experiment tracking; audit log
├── predict_api.py             # /predict routes for the predictive workspace
│
├── powerbi.py                 # Power BI embedding with row-level security, dataset refresh
├── powerbi/                   # DAX measures and star-schema SQL
├── mcp_server.py              # MCP server: VS Code agents read the schema and run read-only SQL
├── telemetry.py               # Optional tracing to Azure Application Insights / AI Foundry
│
├── templates/, static/        # Web interface (HTML, CSS, JavaScript)
├── db/                        # Sample data and read-only database user setup
├── tests/                     # 22 test files, run automatically on GitHub Actions
├── PJDATAPLUS/                # AI advisor agent: instructions + knowledge files
├── docs/                      # Full documentation and predictive-studio guides
└── Dockerfile, docker-compose*.yml, deploy-azure-aca.sh   # Docker and Azure deployment
```

---

## 📊 Data Sources Supported

| Field | Detail |
|---|---|
| Databases | MySQL 8+ (local or Azure Database for MySQL) |
| Files | CSV, XLSX, XLS up to 50 MB; large files converted to Parquet |
| Connectors | MySQL, PostgreSQL, SQL Server, Snowflake, Databricks, SharePoint, Power BI datasets |
| Sample schemas | `department_practice`, `employee_reference`, `emplyee_list1`, `Copilot_employees`, ... |
| Access | Read-only (SELECT-only database user) |

**Example tables used:** `employees`, `employees_messy`, `orders`, `transactions`, `admissions`,
`monthly_spend`, `monthly_usage`

---

## 🔍 Key Features

### Workspace Areas

| Area | What it does |
|---|---|
| Quick Answer | Chat over MySQL databases and uploaded workbooks |
| Analyze | Executive dashboard: answer, KPI cards, chart, findings, PDF/email export |
| Prepare & Story | Fix formats, duplicates, and gaps; chart the file; write a data story |
| Predict | Regression, classification, clustering, segmentation, anomaly detection, forecasting |
| AI Models | PyTorch deep learning (MLP, LSTM, GRU, 1-D CNN, Transformer, autoencoder) |
| Explain AI | SHAP explanations, with permutation importance as fallback |
| Dashboard | Embedded Power BI with row-level security |
| Scheduler | Scheduled data refresh and model retraining |

### Capability Status (audited 26 November 2026)

| Capability | Status |
|---|---|
| SHAP explainability | ✅ Fully implemented (enable with `ML_SHAP_ENABLED=true`) |
| PyTorch training, LSTM, GRU, Transformer, autoencoders | ✅ Fully implemented |
| Scheduled retraining | ✅ Fully implemented |
| PowerPoint report export | ✅ Fully implemented |
| CNN models | 🟡 Partial — 1-D (time series) only |
| GPU acceleration | 🟡 Partial — CUDA/Apple MPS supported; current deployments run on CPU |
| Hyperparameter optimization | 🟡 Partial — bounded search over candidate settings |
| Snowflake / Databricks / SQL Server | 🟡 Code complete; driver install needed |
| TensorFlow / Keras | ❌ Not available (PyTorch only) |
| Automated drift monitoring | ❌ Not available |

---

## 🛠️ SQL Pipeline

### `sql_assistant.py`
- Discovers the database schema and gives Azure OpenAI only the tables and columns that exist
- Generates **one** MySQL query per question, which must pass `validate_query` before it runs:
  - Parsed with **sqlglot**; must be a single `SELECT` (or `UNION`)
  - Rejects writes, locks, variables, file access, recursive CTEs, and stored functions
  - Allows only safe aggregation, date, and string functions
  - Requires fully qualified `database.table` names from the known schema; system databases blocked
  - Applies a row limit automatically; strips comments so MySQL executable comments cannot run
- In SQL review mode the query is shown for **approval** (and optional editing) before it runs

### `validation.py` and `privacy.py`
- Confirmatory checks on every answer before display; KPIs use only returned values
- Personal data is redacted in results where detected

---

## 🤖 Machine Learning Pipeline

| Task | Models |
|---|---|
| Regression / classification | scikit-learn candidates + PyTorch MLP / deep MLP |
| Time-series forecasting | LSTM, GRU, 1-D CNN, Transformer encoder |
| Anomaly detection | Autoencoder reconstruction scores |
| Clustering / segmentation | scikit-learn clustering |
| Explainability | SHAP, permutation importance |

Runs are versioned and encrypted, tracked as experiments, and exported as an executive PowerPoint
deck (summary, data quality, KPIs, forecast, model performance, recommendations).

---

## 📈 Roadmap

| Initiative | Why |
|---|---|
| HTTPS API / hosted MCP server with Entra ID | Let cloud agents (e.g. Azure AI Foundry) use Sage |
| Model drift monitoring and alerts | Only job-failure tracking exists today |
| GPU compute option | Deep-learning training is limited to small CPU runs |
| CI/CD to Azure Container Apps | Deployment is a manual script today |
| Secrets in Azure Key Vault | Move all credentials to managed identity |

---

## ⚙️ Setup & Usage

### Prerequisites
```
Python 3.9+
MySQL 8.0+
Azure OpenAI deployment
```

### Run locally
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # fill in database and Azure OpenAI settings
python app.py               # open http://localhost:8502
```

### Run with Docker
```bash
cp .env.docker.example .env.docker
docker compose up -d --build   # open http://localhost:8000
```

### Tests
```bash
python -m unittest discover -s tests -v
```

Full configuration and deployment guides: [docs/DOCUMENTATION.md](docs/DOCUMENTATION.md) ·
[Predictive user guide](docs/predictive/USER_GUIDE.md) · [PJDATAPLUS agent](PJDATAPLUS/README.md)

---

## 📁 Tech Stack

- **Backend:** Python, Flask, gunicorn
- **Data:** MySQL, pandas, Parquet, DuckDB, sqlglot
- **AI & ML:** Azure OpenAI, scikit-learn, PyTorch, SHAP
- **BI & reports:** Power BI Embedded (DAX, star schema), ReportLab, openpyxl, PowerPoint export
- **DevOps:** Docker, Azure Container Apps, Azure App Service, GitHub Actions

---

## 👤 Author

**Philip John**
Data Analyst — Portfolio Project

---

*All sample databases contain practice or synthetic data. No credentials are stored in this repository.*
