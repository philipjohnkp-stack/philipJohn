# Sage Pilot — Platform Overview

Sage Pilot is a chat-based data assistant built by Philip John (Flask web application, Python). Its welcome message is "Sage data pilot". Users ask questions in plain English and Sage answers from connected databases and uploaded files, with charts, business analysis, and downloadable reports.

## Main workspace areas
| Area | What it does |
|---|---|
| Home / Quick Answer | Chat over MySQL databases and uploaded workbooks. |
| Analyze | Analyze Data mode: an executive dashboard with the answer, numeric KPI cards, a chart, findings, and PDF/email export. KPIs come only from returned values; nothing is invented. |
| Prepare | Data cleaning in the Data Story workspace: fixes formats, duplicates, and gaps. |
| Story | Data Story: upload, clean, chart, and generate a written narrative. |
| Visualize | Hands-free charts from a file, in the Data Story workspace. |
| Predict | Predictive analytics: regression, classification, clustering, segmentation, anomaly detection, and forecasting. |
| AI Models | PyTorch deep-learning models (MLP, LSTM, GRU, 1-D CNN, Transformer, autoencoder). |
| Explain AI | SHAP explanations of model predictions, with permutation importance as a fallback. |
| Optimize | Bounded hyperparameter search over candidate models. |
| Dashboard | Embedded Power BI dashboards with row-level security. |
| Connectors | Load data from MySQL, PostgreSQL, SQL Server, Snowflake, Databricks, SharePoint, and Power BI datasets. |
| Scheduler | Scheduled data refresh and model retraining using cron expressions (UTC). |
| Admin | Owner-only area, available after the owner signs in. |

The sidebar shows each area with an ON/OFF indicator that reflects the live configuration. For example, Explain AI is OFF until SHAP is enabled.

## Supported files
- Chat sources: CSV, XLSX, XLS up to 50 MB. Excel files up to one million cells become chat data sources (kept 24 hours); larger files open in Data Story (kept 7 days). Large files are converted to Parquet.
- The local Mac version can also list and load Desktop data files after the user grants permission.

## Exports
- Analyze mode: PDF report (optional bar or line chart), Excel results, and email delivery of the PDF.
- Predict: PPTX deck (executive summary, data quality, KPIs, forecast, model performance, recommendations, with native charts), PDF, XLSX, and CSV.

## Safety and privacy
- Database access is read-only: only SELECT queries run, and queries against unlisted tables are rejected.
- Personal data is redacted in results where detected.
- AI processing uses Azure OpenAI. In some modes users must allow Azure OpenAI per question; simple Excel calculations run locally and original files are not sent.
- Session history is limited to the last 20 conversations per browser session and can be deleted by the user.

## Interface
- Cream, brown, and terracotta theme with Auto (sunrise/sunset), Light, and Dark appearance modes.
- Optional voice input (browser speech recognition) and read-aloud of answers.

## VS Code integration
Sage includes an MCP (Model Context Protocol) server for VS Code with two read-only tools: `list_database_schema` and `run_read_only_query`. It runs locally on the developer's machine (stdio transport). It is not yet reachable from cloud services such as Azure AI Foundry; that would require hosting it over HTTPS with authentication.
