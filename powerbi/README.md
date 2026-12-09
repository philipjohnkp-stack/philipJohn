# Power BI integration for Sage Pilot

Sage Pilot embeds Power BI reports (page **Dashboards**, private and local workspaces only), issues
short-lived view-only embed tokens with row-level security, triggers dataset refreshes, and publishes
large-file Parquet output to an analytics zone for Power BI.

## What is implemented in the app

| Capability | Where |
|---|---|
| Embedded reports with a tab per dashboard (Financial, Operational, Customer, Executive) | `/dashboards`, `static/dashboards.js` |
| Embed token per report, view-only, RLS identity per user, automatic token renewal | `powerbi.py` `embed()` |
| Manual **Refresh data** button with status polling | `/api/powerbi/refresh` |
| Upload automation: files over the Parquet threshold (default 50 MB) are converted to Parquet, copied to the analytics zone with a `catalog.json` metadata catalog, then every configured dataset refresh is queued | `powerbi.py` `on_dataset_ready()` |
| Secrets never reach the browser or logs | `PBI_CLIENT_SECRET` is redacted by `app_logging` |
| Strict CSP: only `/dashboards` may frame `https://app.powerbi.com`; the official `powerbi-client` SDK (MIT) is self-hosted in `static/vendor/` | `app.py` |

Not in the app (done in Azure or Power BI): Azure Data Factory pipelines, the semantic model and report
authoring, Azure Monitor alerts, and Microsoft Copilot for Power BI. See the notes below.

## 1. Entra ID service principal
1. Entra ID > App registrations > New registration (single tenant). Create a client secret.
2. Power BI admin portal > Tenant settings > enable **Service principals can use Fabric/Power BI APIs**
   and **Embed content in apps**, limited to a security group that contains this app.
3. Add that service principal to the Power BI workspace as **Member** (needs Build on the datasets).
4. The workspace must be on a Fabric/Power BI Embedded capacity (F/A/P SKU) for embedding.

## 2. Settings (App Service settings or `.env`)
```
PBI_TENANT_ID=<tenant guid>
PBI_CLIENT_ID=<app registration guid>
PBI_CLIENT_SECRET=            # or leave as REPLACE_WITH_KEYVAULT_SECRET and use KEYVAULT_* below
PBI_WORKSPACE_ID=<workspace guid>
PBI_REPORT_ID=<report guid>   # one default report ...
PBI_DATASET_ID=<dataset guid>
KEYVAULT_NAME=sagepilot-kv
KEYVAULT_SECRET_NAME=powerbi-client-secret
AUTO_REFRESH=true             # refresh after large-file Parquet conversion
ENABLE_RLS=true               # false = unrestricted tokens (testing only)
```
Several reports instead of one default: `PBI_DASHBOARDS=[{"key":"financial","title":"Financial Dashboard","report_id":"<guid>","dataset_id":"<guid>","rls_roles":["RegionalUser"]},{"key":"executive","report_id":"<guid>","dataset_id":"<guid>"}]`
(keys are lower-case: `financial`, `operational`, `customer`, `executive`, or your own).

**No capacity yet? Link-out mode.** Set only `PBI_REPORT_URL` (an https link on `app.powerbi.com` or `app.fabric.microsoft.com`, optionally `PBI_REPORT_TITLE`). The header badge shows **Link** and Dashboards offers an **Open in Power BI** button; nothing is embedded. When the full embedding settings are filled in, embedding takes over.

Optional: `PBI_RLS_USERNAME` (must match `SecurityMapping[UserPrincipalName]`; defaults to the signed-in identity),
`PBI_ANALYTICS_DIR` (a mounted Data Lake folder for Parquet output), `PBI_REFRESH_MIN_SECONDS` (default 120).
`PBI_AUTO_REFRESH` and `PBI_ENABLE_RLS` are accepted as aliases of `AUTO_REFRESH` and `ENABLE_RLS`.

**Secret handling.** Preferred: set `PBI_CLIENT_SECRET=@Microsoft.KeyVault(SecretUri=https://<vault>.vault.azure.net/secrets/<name>/)`
in App Service. Alternatively leave it empty and set `KEYVAULT_NAME`/`KEYVAULT_SECRET_NAME`; Sage then reads the
secret with its managed identity (grant it **Get** on secrets; locally `az login` works) the first time it is needed.
Values such as `xxxxxxxx-...` or `REPLACE_WITH_...` count as "not filled in", so the template never breaks startup.

Not used by Sage (ignored if present): `APP_ENV`, `APP_URL`, `AZURE_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`,
`LOG_LEVEL`, `ENABLE_SSO` (sign-in already uses Entra ID), and `REFRESH_INTERVAL_MINUTES`. For scheduled refresh,
use the dataset's schedule in the Power BI service (Pro allows 8 per day), or an Azure Data Factory trigger.

## 3. Build the semantic model
1. Create the tables with `star_schema.sql` (Azure SQL) and load them (ADF or the Parquet analytics zone).
2. In Power BI Desktop connect, relate facts to dimensions on the `*Key` columns, mark `DimDate[Date]` as the date table.
3. Add the measures from `dax_measures.dax` and the `RegionalUser` role. Publish to the workspace.
4. Use Incremental Refresh on large facts, aggregation tables for the biggest ones, and Parquet sources for query folding.

## 4. Data flow
Upload > validate > Parquet (Sage) > analytics zone + `catalog.json` > Power BI refresh > embedded dashboard.
Azure Data Factory handles the scheduled/incremental loads from CRM, banking feeds and APIs into the same zones.

## 5. Monitoring and alerts
Sage logs `powerbi.embed`, `powerbi.refresh` and failures as structured events. Route the App Service logs to a
Log Analytics workspace and create Azure Monitor alert rules for refresh failures, 5xx API responses and slow
requests. Power BI refreshes started by Sage use `MailOnFailure` so dataset owners get failure e-mail.

## 6. Copilot (future)
Copilot for Power BI works on the published semantic model in the Power BI service and needs a paid Fabric
capacity (F64+/P1+). Add clear descriptions and synonyms to the model so natural-language questions resolve well.
Sage's own chat assistant is separate and keeps using its governed read-only data access.

## Verify after setup
Open **Dashboards**: the first report should load, **Refresh data** should show "Last refresh". Browsers need
access to `https://app.powerbi.com` (and Power BI's CDN) from the user's network.
