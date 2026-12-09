# Sage Pilot — Capability Status (audited 26 November 2026)

Each capability was checked against the code, installed libraries, and live test runs.

Status meanings:
- **Fully implemented:** built, tested, and proven in a live run.
- **Partial:** built with limits, or needs configuration or extra installs to work.
- **Not available:** not built.

| Capability | Status | Notes |
|---|---|---|
| SHAP explainability | Fully implemented | Off by default. Enable with the setting `ML_SHAP_ENABLED=true`. When off, permutation importance is used instead. |
| PyTorch training | Fully implemented | Tabular regression and classification with MLP and deep MLP models. |
| TensorFlow training | Not available | The deep-learning stack is PyTorch only. |
| Keras models | Not available | PyTorch only. |
| LSTM forecasting | Fully implemented | Time-series forecasting. |
| GRU forecasting | Fully implemented | Time-series forecasting. |
| CNN models | Partial | 1-D convolutional forecasting only. No image (2-D) CNNs. |
| Transformer models | Fully implemented | Transformer encoder for time-series forecasting. |
| Autoencoders | Fully implemented | Used for anomaly detection scores. |
| GPU acceleration | Partial | Code supports NVIDIA CUDA and Apple MPS with automatic CPU fallback. The current Mac and the Azure deployment run on CPU only. |
| Hyperparameter optimization | Partial | Bounded search over a small set of candidate settings. No Optuna or Bayesian optimization. |
| Power BI dataset connector | Implemented, needs configuration | Reads Power BI datasets with DAX queries through the Power BI REST API. |
| SharePoint connector | Implemented, needs configuration | |
| Snowflake connector | Partial | Code complete; the Snowflake driver package must be installed. |
| Databricks connector | Partial | Code complete; the Databricks SQL driver package must be installed. |
| SQL Server connector | Partial | Code complete; the pyodbc driver must be installed. |
| Incremental refresh | Partial | Scheduled refresh works, but the "only new rows" (watermark) logic must be written into the SELECT query. |
| Scheduled retraining | Fully implemented | Cron schedules in UTC, with retries and error tracking. The hosting app triggers due jobs. |
| Automated model monitoring | Not available | No drift detection or performance alerts. Only job failure tracking exists. |
| PPTX report export | Fully implemented | Native PowerPoint decks with charts. PDF, XLSX, and CSV also available. |

## Connectors are configured with
The setting `PREDICT_DATA_SOURCES`, which contains a JSON list of data sources. Credentials are referenced by environment variable name; they are never stored in the configuration itself.

## Common gaps to mention when advising clients
1. No automated model monitoring or drift detection.
2. No GPU in the current deployments, so deep-learning training is limited to small, bounded runs.
3. TensorFlow and Keras are not supported.
4. Enterprise connectors (Snowflake, Databricks, SQL Server) need driver installation and credentials before use.
