# Predictive analytics: user guide

## Before you start

Predictive analytics works on a **cleaned** Data Story file.

1. Open **Predict** (in the chat's module bar, the profile menu, or `/predict`).
2. Choose a CSV or Excel file with **Upload a dataset**. Sage cleans it with local rules and selects it automatically.
   Existing cleaned Data Story files also remain available in the dataset list.
   Configured SQL, Snowflake, Databricks, SharePoint and Power BI sources can also be loaded with a bounded
   SELECT query; credentials remain in server environment variables.

## Run an analysis

1. Choose the **dataset** and the **task**:

   | Task | Use it to | You choose |
   |---|---|---|
   | Forecast | Project a value forward (sales, admissions, revenue) | Date column, value column, periods ahead, sum/average/count, frequency |
   | Predict a number | Estimate an amount from other columns (bill amount, price) | Target column |
   | Predict a category | Estimate a label (paid/unpaid, churn yes/no) | Target column |
   | Find natural groups | Discover similar records | Number of groups (or Auto) |
   | Customer segments | Group customers by recency, frequency and spend | Customer, date and value columns |
   | Find unusual records | Flag records that look out of place | Share to flag |

2. Choose the **Model engine**. The default uses scikit-learn/statistics. The PyTorch engine supports MLP
   prediction, LSTM/GRU/1-D CNN/Transformer forecasting, and autoencoder anomaly detection, with automatic
   GPU selection and CPU fallback.
3. Optionally enable additional hyperparameter trials, leave out columns (for example a column only known after
   the outcome), and give the run a name.
   Using the same name again creates a new **version**.
4. Click **Run analysis**. Large files may take longer; when a training limit is reached Sage samples and reports it.

### Complete classification comparison

For the requested healthcare-style workflow, upload and clean the dataset, choose **Predict a category**,
select the actual outcome column, and leave **Compare logistic regression, decision tree and random forest**
checked. Choose the correct outcome deliberately: Sage cannot infer a medically meaningful target from the file.
Leave out identifiers and columns unavailable at prediction time. The comparison uses the statistical engine
and runs automatically when **Run analysis** is selected; it does not send rows to Azure OpenAI.

Sage reports original missing-value and duplicate counts, the cleaning log, numeric descriptive statistics,
IQR outlier counts and a correlation matrix (up to 12 numeric columns). Outliers are reported, not automatically
removed. It reserves 20% of eligible rows for a stratified test set. Preprocessing, feature selection and scaling
are fitted on training data and separately within each cross-validation fold. The selected model has the highest
training cross-validation weighted F1; all three models have test metrics and confusion matrices. For binary
classification the less frequent class is treated as positive; verify that this is the outcome of interest.
For multiclass problems precision, recall and F1 are weighted; ROC-AUC is macro one-vs-rest when defined.
Results include up to 500 held-out predictions with class probabilities and held-out permutation importance.
Rare classes with fewer than 10 records are excluded with a warning; datasets above 20,000 rows are sampled.
The upload cleaning rules, including category standardisation, are applied before the split. The split is by row,
not patient or time, so repeat visits from one patient may be in both sets. Use an independent patient-level or
temporal validation set before relying on results. Correlations and importances show associations, not causes or validated clinical
risk factors. Do not use the results for clinical decisions without independent validation and qualified review.

## Read the results

- **KPI cards** and a **narrative**: what was found, what drives it, recommended actions and caveats.
- **Warnings**: for example, a column that predicts the target almost perfectly (likely a leak), or a rare class.
- **Model performance**: RMSE, MAE, MAPE and R² for numbers; accuracy, precision, recall, F1 and ROC-AUC for
  categories, with a confusion matrix; the models that were compared.
- **What drives the result**: SHAP global contributions when installed, otherwise permutation importance on
  held-out rows.
- **Forecast chart**: history, forecast and a ~95% range from back-testing.

## Export

Use **PPTX**, **PDF**, **XLSX** or **CSV** above the results. The PowerPoint has a cover, executive summary, data quality,
KPIs, forecast (or results) with charts, model performance and recommendations.
For classic classification, **PY** downloads a replay script that calls the existing Sage Python modules rather
than embedding their source. It needs the Sage project and dependencies, and a previously cleaned CSV or Excel
dataset downloaded from Data Story. From the project directory run:

```bash
PYTHONPATH=. .venv/bin/python /path/to/downloaded_script.py /path/to/cleaned.csv /path/to/output_directory
```

The script executes the model workflow and writes CSV, XLSX, PPTX and PDF files. It does not re-run the original
upload cleaning or reproduce its cleaning log; rerun with the same cleaned dataset and project versions for
comparable results. CSV contains held-out sample predictions; XLSX contains the comparison, matrices, correlation,
cleaning log and other tables. Keep downloaded reports and predictions protected as they can contain sensitive
outcome labels and derived healthcare information.

## Score new rows

For prediction, grouping and anomaly runs, open **Score new rows**, paste JSON such as
`[{"age": 54, "department": "Cardiology"}]` (up to 1,000 rows) and click **Score rows**.

## History, comparison and audit

- **Experiment history** lists every run for 30 days. Tick two or more and click **Compare selected**.
- **Scheduled refresh and retraining** stores UTC cron schedules, retries and status. With
  `ML_SCHEDULER_ENABLED=true`, an in-process worker runs due jobs. A connector refresh is incremental only when
  its bounded SELECT query uses an appropriate watermark or recent-data filter.
- Admins can delete runs and see the **Audit log**, which shows who trained, scored, exported or deleted what, and
  whether the log is intact.
- Deleting your chat history also deletes your files and runs.

## Good to know

- Check the warnings before acting on a model. A high score can come from a leaking column.
- The IHH sample data is synthetic, so most models find weak patterns. That is the correct result, not a fault.
- SHAP and PyTorch require their server dependencies. Missing optional libraries are reported explicitly rather
  than silently falling back to another model.
