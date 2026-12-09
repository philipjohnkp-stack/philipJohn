# SAGE PILOT

Flask chat-based database assistant with the welcome message **Sage data pilot**.
The cream, brown, and terracotta interface contains a conversation area, charts,
business analysis, and downloadable reports. Database connections and schema
discovery are used internally; database objects are not displayed in the UI.
The sidebar and browser icon use the supplied decorative monogram in its
original gold colour, with a transparent background.

Use the **Appearance** selector at the top right: **Auto**, **Light**, or **Dark**.
A sun icon indicates the active light theme and a moon indicates the active dark
theme, including when Auto switches between them.
Auto is the new default (including for visitors who used the old toggle): light
from local sunrise until local sunset and dark otherwise, so it gets dark earlier
in the fall and later in summer. It uses the visitor's device clock and time zone
(including daylight saving time, so the switch moves correctly when clocks change),
with representative Canadian city coordinates and no location permission. Open pages switch at the next
boundary and recheck at least every minute while active, and when revisited.
Manual Light/Dark choices override the schedule until Auto is selected again.
The preference is saved in this browser for the current site address and shared
with the owner sign-in page and other open tabs. If browser storage is blocked,
the selector still works for the current page and displays a notice. Report previews
follow the theme; charts retain a light canvas for readable labels, and exported
PDFs and email attachments keep their original print-friendly colours.

The collapsible sidebar includes recent conversations, optional voice input,
and **Read responses aloud**, with the footer **Created by Philip John / All
rights reserved 2026**. A **Features** list at the top of the sidebar links to
every workspace area (Home, Analyze, Prepare, Story, Visualize, Predict,
AI Models, Explain AI, Optimize, Dashboard, Connectors, Scheduler, Admin).
Each entry shows an ON/OFF chip: always-available areas are ON, while gated
entries reflect the live configuration reported by
`/api/predict/capabilities` and the Power BI setup — AI Models and Optimize
need PyTorch installed, Explain AI needs `ML_SHAP_ENABLED=true` with the shap
library, Connectors needs `PREDICT_DATA_SOURCES`, and Dashboard needs the
Power BI settings. The Admin entry stays off for visitors and only becomes an
active shortcut once the owner has signed in; the page never links to the
owner sign-in form. Disabled entries are greyed out, keyboard-skipped, do not
navigate, and show a tooltip explaining how to enable the feature. The
Analyze entry switches the workspace to Analyze Data mode and focuses the
question box. Recent chats are limited to the last 20 known conversation
IDs in the same browser session; they are never listed across other visitors.
Conversations created before history tracking cannot be recovered automatically
unless they are still the active conversation in that browser.

**Delete history**, beneath Recent chats, opens a confirmation dialog. Confirming
permanently removes the conversations currently tracked by this browser session
(up to 20) and their saved reports from local storage, then starts an empty chat.
It does not affect other visitors, MySQL records, previously downloaded PDFs,
sent emails, application settings, or usage limits. Untracked older conversations
are not identifiable from this session and remain subject to normal retention.
Active answers or email sends must finish before deletion. Cancel leaves history
unchanged; simply asking the chatbot to delete history does not perform deletion.

The full-width header displays the original gold monogram with a clockwise
correction for its built-in tilt, alongside the Sage name. Rounded **Quick
answer** / **Analyze data** mode controls sit above the conversation; recent
chats and voice controls remain in the collapsible left sidebar.
Quick answer retains chat; Analyze Data displays the latest analysis as an
executive dashboard with the answer, supported numeric KPI cards, available
chart, findings, and PDF/email controls. The conversation trail remains visible
in both modes, including after switching modes or reloading the same conversation.
Metrics come only from returned values;
no example KPIs or inferred totals are added. The active tab is terracotta
(`#B54834`), the inactive Analyze Data tab is champagne gold (`#C7A46A`),
and the workspace background is warm ivory (`#F7F3EE`).

Voice input requires browser support and microphone permission. It only fills
the question box: review the transcript before selecting Run. Recognition may
use your browser vendor's online speech service; this server does not receive
or store audio. Read-aloud uses the browser's speech synthesis, is off by
default, and only reads new answers when enabled.
Both voice controls show **ON/OFF** indicators in light and dark mode. The
microphone highlights only while recording and returns to OFF when recording
ends or fails. The read-aloud switch and indicator show whether automatic
playback of new answers is enabled, not whether audio is currently playing.

Pasting copied text into the question box uses the original clipboard text,
even when the clipboard also contains an image. Image-only PNG snips are read
before Run can submit them. Local OCR composites transparency onto white and
retries an empty result at double size within the image pixel limit; it does
not silently switch to external AI when local recognition finds nothing.
If local OCR dependencies are absent, the existing Azure vision fallback is
used. An unreadable snip displays an error instead of submitting an empty
question. Remove it or paste the original text to continue. Failed requests
retain the draft and snip for retry; image previews are not saved workbook files.

When asked to create an Excel workbook, spreadsheet, or VBA macro/UserForm
project (typed directly or pasted from a screenshot snip), Sage generates a
downloadable `.xlsx` or macro-enabled `.xlsm` file containing the requested
worksheets, synthetic or seeded datasets, formulas, validations, charts,
clickable worksheet buttons, and embedded `vbaProject.bin` VBA modules, with a
direct download button on the chat reply and in the report dialog.

## Power BI dashboards

Private and local workspaces include a **Dashboards** page that embeds Power BI reports (Financial,
Operational, Customer, Executive, or your own) with view-only embed tokens and row-level security,
a **Refresh data** button, and automatic refresh after a large file is converted to Parquet.
Configure it with the `PBI_*` settings in `.env.example`; the setup guide, star schema, DAX measures
and RLS role are in `powerbi/`. Without `PBI_*` settings the page shows setup instructions and nothing
else changes.

## Predictive analytics

The **Predict** page (`/predict`) forecasts, predicts numbers and categories, finds groups, customer segments and
unusual records in uploaded or connected data. It includes SHAP explanations, bounded PyTorch MLP/LSTM/GRU/CNN/
Transformer models, autoencoder anomalies, GPU selection, hyperparameter search, cloud/database connectors, and
scheduled refresh/retraining. Runs are versioned, models are encrypted, every action is audited, and each run exports
to PowerPoint, PDF, Excel or CSV. Optional settings include `ML_MODEL_KEY`, `ML_ROLE_MAP`, `PREDICT_DATA_SOURCES`,
and `ML_SCHEDULER_ENABLED`. See [docs/predictive/USER_GUIDE.md](predictive/USER_GUIDE.md) and
[docs/predictive/DESIGN.md](predictive/DESIGN.md).

## VS Code MCP server

The project includes a local stdio MCP server for database tools. Open this
folder in VS Code with the MCP extension enabled; VS Code reads
`.vscode/mcp.json` and starts the server automatically. Install project
dependencies into `.venv` first with
`./.venv/bin/python -m pip install -r requirements.txt`.

The server reads its database connection settings from `.env VS CODE`, falling
back to `.env` if that file does not exist. It requires `DB_HOST`, `DB_PORT`,
`DB_USER`, and `DB_PASSWORD`; the Azure OpenAI settings are not needed. Use a
dedicated MySQL account granted read-only access to only the intended databases.
The MCP tools expose accessible schema metadata and one read-only query tool.
Queries are restricted to a single schema-qualified `SELECT`, capped at 200
rows, and private-looking result fields and values are redacted. The server
enforces read-only queries, but database permissions should also be read-only.

## Local Sage SQL workspace

MySQL Workbench is a client; it does not need to be installed into Sage. When
MySQL Server and Sage both run on this Mac, start the local-only Sage app with
`./.venv/bin/python local_app.py` and open `http://127.0.0.1:8502`. The app binds
to loopback and rejects nonlocal requests; it is not reachable from Azure or
other devices.

The local app uses the existing `.env` database credentials but connects only
to `127.0.0.1` on the configured MySQL port; it ignores the Unix-socket setting.
It only exposes `messy_employees` and `co-pilot employees`, checks MySQL grants
on each connection, and rejects accounts with privileges beyond the configured
read-only scope. The Azure private app remains unchanged and keeps requiring
verified TLS over a network connection. Local and Azure modes must not be
combined.

**Desktop files.** On first start the local app asks, "May I access and analyze
files stored on your Desktop?" Nothing on the Desktop is listed or read until you
allow it; the choice is remembered and can be revoked from **Browse all**. When
allowed, Sage lists (without opening) Excel, CSV, TSV, JSON, text, PDF, Access,
Parquet, and XML files under the Desktop and its subfolders, skipping hidden
folders and symbolic links, up to 3,000 files, 8 folder levels, and 15 seconds.
It suggests recent, data-like files. Loading a file reads it once: Excel workbooks
become a chat data source (or open in Data Story if over the chat limit); CSV,
TSV, XLS, and JSON record lists open in Data Story. PDF, Access, text, Parquet, and
XML files are listed only. Files whose names suggest sensitive content (passwords,
bank statements, tax, payroll, medical, and similar) need a second confirmation.
Set `LOCAL_DESKTOP_DIR` to scan a different folder.

**Database connection.** The local and private apps test the configured database
when the page opens and from **Test connection**: Sage connects, verifies the
read-only grants, counts the accessible tables, and retries once after a dropped
or refused connection. Credentials are read only from `.env`; when they are
missing, Sage names the variables to set and never asks for a password in chat.

**Combined analysis.** With a database enabled, each uploaded worksheet also
appears as **Combined: <worksheet> + databases**. Sage loads the worksheet and
read-only copies of the configured database tables into one temporary in-memory
workspace, so a single query can join them (for example a bonus sheet to the
staff table). Tables over 200,000 rows, or past 2,000,000 cells in total, are left
out and named in the limitations; tables are never loaded partially. As with
database questions, the generated SQL is shown for approval first, and the copies
are discarded when the answer is complete.

## Excel analysis

### Generic private workspace (separate deployment)

Set `PRIVATE_APP=true` only on a **separate** App Service, with its own
`STORE_PATH`, Microsoft application registration, and private storage. Do not
enable this on the public synthetic demo; `DEMO_MODE=true` and `PRIVATE_APP=true`
are mutually exclusive. The public app's default UI and sources are unchanged.

The private workspace accepts different `.xlsx` workbooks and lets you choose
their visible worksheets, including workbooks exported by the data-story
workflow. Worksheets without stored dimensions are scanned with the same column
and cell limits before analysis. It does not require a database or AI credentials for
supported local counts and aggregates. **General / SQL help** is the default
conversation source: it explains SQL, Excel formulas, and general topics without
executing queries or reading workbooks. Select a worksheet or configured database
for actual data analysis. Each source has a separate conversation history.
Azure OpenAI is enabled by default for questions that need AI; the checkbox
starts checked for each question and can be cleared to opt out. The UI identifies
Azure OpenAI and explains which context and results may be sent to the
deployment configured for this app. Pattern masking is not complete
anonymization; only use data approved for that service.

General help and pasted SQL review use one AI request without a classification
round trip. Local Excel counts and aggregates use zero AI requests. Private
database questions discover the schema once per answer; account privileges and
TLS are still checked on each connection. `answer.timing` logs record elapsed
milliseconds and AI call/time totals without recording questions or results.
Response times depend on workload, network, and the configured AI deployment.

**Microsoft authentication must be configured before this app can be used:**

1. Register a single-tenant Microsoft Entra application and configure Azure App
   Service Authentication (Easy Auth) to require authentication on every route.
   Use the v2 issuer for that tenant, enable the token store, and restrict access
   to the intended user. Configure its callback URL for the **private** app.
2. Set `PRIVATE_TENANT_ID`, `PRIVATE_CLIENT_ID`, and `PRIVATE_OWNER_ID` to the
   tenant UUID, application/client UUID, and that user's object UUID in the tenant
   (not an email address). Empty/invalid settings leave the workspace locked.
3. The app independently verifies the signature, issuer, audience, expiry,
   tenant, and owner of the Microsoft ID token provided by Easy Auth in
   `X-MS-TOKEN-AAD-ID-TOKEN`. A forged identity header or local owner password
   cannot bypass this check. Expired tokens require renewed Microsoft sign-in.
   No credentials should be submitted through the chat.

#### Private deployment verification

A running App Service or an unauthenticated HTTP 401 is not proof that sign-in
works. Complete Microsoft sign-in in a browser, verify the callback returns to
the workspace, and check authenticated uploads, calculations, and report exports.
If the callback returns 401, check the Entra application's client credential and
the Easy Auth secret-setting reference. `AADSTS7000215` means Microsoft rejected
the supplied client secret. When replacing a credential on a copied app, append
the new credential, update only that app's secret setting, allow propagation,
and restart it; do not remove credentials used by the original app.

The default App Service hostname and a custom domain are separate. A custom
domain must be registered, verified through DNS, bound to App Service with HTTPS,
and included in the Entra application's callback URLs. Preserve existing
callback URLs when adding another hostname. Do not advertise the custom address
as ready until HTTPS and browser sign-in have both been tested there.

Workbench is a MySQL client, not a synchronization service. A cloud deployment
does not copy local databases automatically. Verify the intended database
migration, read-only grants, TLS, and a real query from the deployed app before
enabling `PRIVATE_DATABASE_ENABLED` or declaring live SQL analysis ready.

Private pages use `Referrer-Policy: same-origin` so Easy Auth can validate
cookie-authenticated uploads and other POST requests. Cross-origin requests
still receive no referrer. Do not override this with `no-referrer` at a proxy:
Azure can reject valid same-site POSTs with an empty HTTP 403 response.
Application CSRF tokens and Microsoft identity checks remain required.

See Microsoft's [token header and token-store documentation](https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-oauth-tokens).
For Azure, store application secrets using Key Vault references and managed
identity; do not package `.env` or put secrets in source control. Microsoft
authentication, Key Vault, and networking are deployment prerequisites, not
resources automatically created by setting `PRIVATE_APP`.

**Uploads:** one `.xlsx` file at a time, max 20 MB compressed, 100 MB expanded,
20 worksheets, 128 columns, and one million declared cells per workbook.
A sheet that is too large is named in the error. For one large sheet (up to
3 million cells), use **Hands-free cleaning, charts, and summaries**, or upload
a workbook containing only the needed sheets. Large uploads can take a few
minutes on slow connections; the browser waits up to 225 seconds, just under
App Service's request limit.
Macros, embedded binary objects, and linked workbooks are rejected. At most ten
active workbooks are retained. The workbook is stored inside the private
instance's session SQLite database, never in the static/public directory.
Use encrypted persistent Azure storage for `STORE_PATH` and restrict platform
backup/access permissions. The app itself does not encrypt that database file.
Temporary analysis copies are removed when the request finishes.

Workbooks and their associated saved chats/reports expire after **24 hours from
upload**. They cannot be selected or analyzed after expiry. Secure SQLite
deletion runs on each authenticated request, at startup, and every minute while
the app runs; an offline app removes overdue files when it next starts. Platform
backups/snapshots require a matching retention policy separately. Manual deletion
removes the workbook and all associated worksheets/chats/reports. Already
downloaded exports and sent emails cannot be recalled.

**Optional database:** leave `PRIVATE_DATABASE_ENABLED=false` until the server
is ready. Enabling it requires either `PRIVATE_DB_NAME` for one database or
`PRIVATE_DB_NAMES` containing a JSON array of database names, and existing `DB_*` settings
with `DB_REQUIRE_TLS=true` and no local socket. Configure them server-side;
there is no public connection-string input. Different deployments can target
different MySQL/MariaDB databases without code changes. Other database engines
and automatic cross-workbook joins are not supported.

For example, `PRIVATE_DB_NAMES='["sales","quality records"]'` allows only those
two databases, including cross-database SELECT queries. Leave `PRIVATE_DB_NAME`
empty when using this setting. Empty, duplicate, invalid, and system database
names are rejected. Every configured database must be accessible; a missing
database fails explicitly rather than silently returning a partial scope.

Use a dedicated account with direct `SELECT` and optional `SHOW VIEW` grants on
only the chosen databases/tables (plus MySQL's `USAGE`). Each configured database
must have a SELECT grant. Global reads, write/admin
privileges, role grants, and grant options are refused; this intentionally rejects
unclear grants rather than assuming they are safe. The connector checks grants
before querying and restricts SQL to the configured schemas. An administrator must
create the least-privilege account. For database-level grants, escape `_` and `%`
in the database name because MySQL can treat them as wildcards; for example,
``GRANT SELECT ON `sales\_records`.* TO ...``. Exact table-level grants are also
accepted. Ambiguous unescaped database-level wildcard grants are rejected, even
on servers whose `partial_revokes` setting would make them literal.
Configure App Service VNet integration and
the database's private endpoint/private DNS, disable public database access, and
test connectivity before enabling it. An app setting alone does not establish a
private network or migrate a Workbench database.

For a database kept on a local computer, use an approved private VPN with routing
from the App Service integration subnet to that computer. Keep the computer and
VPN online, restrict MySQL TCP access to the approved private route, and verify
the server's TLS certificate using `DB_SSL_CA` when a private CA is needed.
Do not forward public port 3306 or transfer a local Unix socket path to Azure.
Workbench remains a separate client; keep its administration account separate
from Sage's read-only account. A database export is a snapshot, not a live VPN connection.

The standard web application is now database-only. The "Analyze from" selector
and workbook discovery are removed from the UI. New conversations use MySQL;
old Excel conversations are not restored or listed, but their stored data is
not deleted. The Excel connector below remains available for internal use and
tests with the application-factory configuration `ENABLE_EXCEL=True`; it is
disabled by default and has no source selector in the standard UI.

### Validation, result sections, and SQL approval

Every data answer runs confirmatory checks before it is shown: query safety,
schema integrity, completeness (empty or capped results), blank values, exact
duplicate rows, numeric outliers (1.5 × IQR, 8+ values), summary accuracy (every
figure in the written answer must be traceable to the query result), credential
masking, and query time. Each check reports pass, warning, or failure with a
recommendation, and the answer gets a confidence score (High 85+, Medium 60+,
otherwise Low). Unverified figures are also listed under Limitations. General help
answers show that data checks do not apply.

When a result is a time series (dates, months, quarters, or years in order, at
least four periods), Sage adds a trend and a three-period forecast computed
directly from the result with a linear least-squares fit, no AI involved. It shows
the direction, change per period, percentage change, and fit (R²), and adds a
Forecast reliability check that warns when there are fewer than six periods or
R² is below 0.6. Projections are labelled as indicative and are not counted as
source figures in the summary-accuracy check.

Answers show Summary, Findings, Recommendations, Validation results, SQL used
(signed-in owner of the private or local workspace only; never the public apps),
Data sources, and Performance (query time, rows, total time, AI calls). The PDF
includes the same sections.

In the private and local workspaces, a database question first returns the
generated SQL for review. Nothing runs until **Run query** is selected; the SQL
can be edited first. Edited SQL is checked by the same read-only validator and
run in a read-only transaction under the least-privilege account, so INSERT,
UPDATE, DELETE, and DDL are refused. Pending queries expire after 30 minutes or
when cancelled, and a failed run keeps the query so it can be corrected. Logs
record the review, approval, and whether the SQL was edited, but not the SQL text
or results.

### Direct answers, privacy, and response time

Sage answers the requested calculation first, without generic business advice.
On a new Excel conversation, these standalone questions are calculated locally:
`How many records?`, `Sum Amount`, `Average Amount by Region`, and
`Calculate total sales by region and save the results to Excel.`
`minimum`, `maximum`, and exact column names (spaces become underscores) are also
supported. For `sales`, the local path uses an exact `Sales` column or a single
unambiguous `Amount`, `Sales_Amount`, or `Total_Sales` column. Numeric aggregates
require numeric data. These requests use all rows/dates in the imported table,
respect existing footer exclusion, and make **zero external AI requests**.
Results remain available through the existing PDF/Excel download controls;
Sage does not save a file onto the visitor's device automatically.

Filters, comparisons, ambiguous metrics, and contextual follow-ups are not
guessed by the local fast path. Azure OpenAI is enabled by default for questions
that need AI; the per-question checkbox starts checked and can be cleared to opt
out. Follow-up questions retain the selected checkbox state rather than
silently switching AI off after each answer. Supported local calculations still use zero AI requests. Without AI
permission, unsupported requests produce an actionable message instead of
silently switching to MySQL.

The source selector discovers workbook and visible sheet names in the configured
Excel folder; this metadata discovery is not limited to the selected workbook.
Worksheet records used for analysis come only from the selected sheet.
When AI is enabled, Azure OpenAI may receive the question, recent chat context,
selected sheet's column names, warnings, and bounded query results. The original
workbook is not uploaded. Excel still masks credential fields before results
are shown or sent onward; other worksheet values can remain. The same checked
by-default Azure OpenAI option is available for private database questions,
with the relevant data-sharing details shown in the UI. The public demo uses fictional records only and removes
credentials and personal identifiers from text before an Azure OpenAI request.
Voice recognition has its separate browser service notice. These changes do not
constitute a private-cloud deployment, an enterprise security certification, or
an AI-provider retention guarantee.

Excel responses state whether they were calculated locally or used external AI.
Application logs include `answer.timing` with elapsed milliseconds, AI-call count,
and total AI-call time, without question text or returned business values in that
timing event. Measure representative workloads before setting latency targets:
network, workbook size, AI inference, and concurrency vary; 300 ms is not a
guarantee. Missing files, denied access (which may be a lock), and renamed or
hidden sheets report specific next steps. An open Excel workbook is not assumed
to be locked if it can still be read.

Set `EXCEL_DATA_DIR` privately in `.env` to the approved Excel folder. On this Mac,
the background service cannot access Desktop under macOS privacy restrictions.
The local installation therefore uses imported copies in `instance/excel`, with
private folder/file permissions, rather than changing OS permissions. The originals
are in Desktop **DATA FILES / DATA ANALYSIS / EXCEL DATA ANALYSIS**
(the DATA ANALYSIS folder name has a trailing space).
Only direct `.xlsx` files are read;
Office lock files, hidden sheets, symlinks, macros and external links are not used.
Paths are never accepted from public requests or exposed to the AI or browser.

Select a workbook/worksheet under **Analyze from**. Changing the source starts a
separate conversation; recent chats restore their original source. Database
analysis stays available and does not silently mix with Excel. Excel queries do
not connect to MySQL, although the existing application's configuration is still
required. Files in the configured folder are reread on the next question.
**Desktop changes are not automatically synchronized.** After saving changes in
Excel, explicitly refresh the imported copies using:

```bash
.venv/bin/python excel_assistant.py "/Users/philipjohn/Desktop/DATA FILES/DATA ANALYSIS /EXCEL DATA ANALYSIS" --replace
```

For a first import, omit `--replace`. Only imported copies are replaced.
Workbooks removed from Desktop are not automatically removed from the import
folder; remove their imported copies separately if they should no longer be available.

The connector inspects workbook structure with openpyxl, then reads the selected
sheet/range into a **pandas DataFrame using `read_excel(..., engine="openpyxl")`**,
cleans blanks, dates, cached formulas and Excel errors, and uses a temporary
in-memory SQLite table (no changes to the workbook or MySQL). It reads the first
contiguous header/data block, scanning
the first 25 rows for a header. A repetition of the first heading starts a
side-by-side table and ends the first block; other duplicate headings get numbered suffixes.
Dates become ISO dates; blanks remain NULL; percentages remain fractions.
The report states the exact imported range. Recognized total/average footers are
excluded with a notice to prevent double-counting. Separate blocks after blank rows,
side-by-side exercises, and decorative dashboard areas are not combined.
Select a raw-data sheet rather than a presentation/pivot sheet for full analysis.
Limits: 30 workbooks, 20 MB per file, 100 MB expanded, 128 columns and one million
cells per sheet. Oversized, missing, encrypted or invalid files produce an error.

Saved Excel formula results are used, not recalculated. Missing formula caches
and Excel error cells become NULL with an explicit report warning. Recalculate
and save in Excel before asking about changed formula results. Conditional
totals/counts/averages, grouping, rankings and CASE-based conditions run on the
full imported table; results sent to AI/reports keep the existing 200-row and
serialization limits.

Open PDF options and choose **Download Excel results** to explicitly export a
new workbook containing Analysis and Results sheets. No source file is overwritten
or edited, and cell text is exported as text, never an executable formula.
PDFs, charts, email preview/send controls and session-history deletion still work.
Exports reflect bounded returned results, not a copy of the whole workbook.

Example: select **Intermediate_Practice.xlsx.1 / Sales**, then ask
“What are total sales, number of sales, and average sale amount for North?”
The supplied workbook's saved data gives **4,000**, **3**, and **1,333.33**.
An all-region grouped total is **13,100**.

The supplied “Excel Conditional Functions and Chatbot” procedure informs the
read/validate/analyze/export workflow. Original workbook write-back and automatic
Excel/MySQL joins are intentionally not enabled: they require an explicit
mapping and separate write authorization. The other course documents are not
imported as data or instructions.

**Public exposure:** anyone able to access Sage can select these approved Excel
sheets and request their data. Only place approved data in this folder. Bounded,
credential-protected results go to the configured Azure AI service; do not put
private workbooks here for a public deployment.

## Starting the app

```bash
.venv/bin/python -m pip install --only-binary=:all: -r requirements.txt
.venv/bin/python app.py
```

Open http://localhost:8502. MySQL 8+ and Python 3.9+ are required.
Configuration comes from [.env](../.env), which overrides shell variables and is
reread on requests. The local installation uses `/tmp/mysql.sock`; Workbench
does not need to remain open. Port 8501 belongs to a different application.

## Mac-hosted public access

This Mac's fixed ngrok address is https://doorman-showplace-unedited.ngrok-free.dev.
The authenticated ngrok Dev Domain replaces temporary anonymous Cloudflare links.
The free plan may show a browser warning page and applies account usage limits.

User LaunchAgents in `~/Library/LaunchAgents/com.sagepilot.app.plist` and
`~/Library/LaunchAgents/com.sagepilot.ngrok.plist` start Sage and the fixed
tunnel at login and restart either process if it exits. These are local machine
settings, not repository files. Logs are in `~/Library/Logs/SagePilot/`.
Ngrok credentials are stored privately in
`~/Library/Application Support/ngrok/ngrok.yml`, not in the service definitions.
HTTP request inspection is disabled to avoid retaining database payloads there.

The Mac must remain awake, online, and logged in; MySQL must also be running.
These services do not provide hosted 24/7 availability or bypass ngrok limits.
No system sleep settings are changed. To stop public access for the current
login session, run:

```bash
launchctl bootout "gui/$(id -u)/com.sagepilot.ngrok"
```

To restore it, run:

```bash
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.sagepilot.ngrok.plist"
```

## Database access

- Simple general questions are answered directly from model knowledge without
  accessing MySQL. Questions about your records use the connected databases.
  Live web search is not connected; current facts cannot be verified.
  Follow-up questions reuse details already supplied in the conversation;
  clarification is only needed for essential information still missing.
- Named-person and identifier lookups automatically search relevant tables in
  the connected databases, without asking users to select a database or table.
  Answers keep differing records separate; a name alone does not establish
  that records refer to the same person. Aggregate results from matching datasets
  remain separate rather than being added together.
  Person, location, and measure columns are resolved internally from the schema;
  column-mapping questions are blocked and replanned once. Short follow-ups
  retain the original request and answered choices. Saying "amount" does not
  authorize assuming `amount > 0`; truly unresolved sales definitions still
  require a business-language clarification rather than an invented condition.
  Repeated table names are resolved internally across matching databases, including
  when a follow-up names a table. Sage does not ask visitors to choose hidden
  database/schema names. It uses neutral source labels to distinguish returned
  records and counts, respects explicit source restrictions, and asks only for
  essential missing business details (such as a date range or metric definition).
- Database access is internal to answering questions. The UI does not expose
  database selectors, schema/table navigation, column details, or raw result
  tables. Returned values may be used in natural-language answers, dashboards,
  charts, and reports. Generated answer/report text and chart labels omit
  recognized physical database and table names; chart titles are generic.
- Credentials, password/token columns, application secrets, generated SQL,
  prompts, and raw connection errors remain private. Credential aliases and
  derived expressions are checked as well.
- AI analysis still uses bounded results: up to 200 rows, 2,000 characters per
  cell and about 40,000 characters of row data. Charts show up to 20 rows.
  Raw returned rows and database structure are not included in public report
  responses or PDFs.

**Public access exposes the actual table values, including personal and business
data.** Questions and bounded results are sent to your configured Azure endpoint.
Only publish databases approved for this use. Keeping configuration hidden does
not make a website unhackable.

Read-only transactions, SELECT parsing, a query timeout, and request limits
remain enforced. Use a dedicated **SELECT-only MySQL account** rather than an
administrator account for public deployment. No delete/update/write operation
is exposed by the application.

## Optional PDFs and email

**Quick answer** is the default. **Analyze data** shows additional findings.
Both offer a PDF document icon beside the answer. PDFs are only generated
when requested, not automatically during chat. Downloads and email attachments
are named `Sage Analyse Report.pdf`. Open the icon to preview the
answer, choose **No chart**, **Bar chart**, or **Line chart**, and download.
Chart options are available only when the result has comparable numeric values.
The preview works without a browser PDF plugin.
Report titles are uppercase. PDF titles and section headings use champagne gold
(`#C7A46A`), matching the preview and the inactive Analyze Data tab. Dashboard
report titles use the same styling. PDFs include report prose and an optional
chart, not a table of raw returned rows.
Statistics describe the returned query result. AI business suggestions should
be independently checked before important decisions.

Simple count answers omit repetitive findings, generic business actions, and
technical scope warnings. Counts from separate sources are not added together.
They are formatted directly from the query result, avoiding an extra AI report
call. Explicit analysis requests still use the model, and truncated results
retain their warning.

The envelope icon beside each answer (and in the executive dashboard) opens
the PDF options and focuses the recipient field. Enter your email address and
select **Send PDF by email**. Sage sends the PDF attachment directly from the
configured Gmail account with the selected chart. No owner sign-in, recipient
verification, email app, or manual attachment is required.

Public direct sending is limited to three attempts per hour per browser session
and client address, three per recipient per day, and site-wide totals of 20 per
hour and 50 per day. Limits use fixed time buckets, so they reset at bucket
boundaries. Recipients are hashed for rate limiting, not stored as plain text.
These limits reduce abuse but do not authenticate visitors or prove that they
own the entered email address; the configured sender can receive complaints or
provider restrictions. Do not enter an address without permission.

The site owner must configure Gmail delivery once:

Set these privately in [.env](../.env):

| Setting | Value |
| --- | --- |
| `OWNER_PASSWORD` | Unique password of at least 16 characters |
| `SMTP_USERNAME` | Your Gmail address |
| `SMTP_APP_PASSWORD` | Google-generated 16-character app password, not your normal account password |

`GMAIL_USERNAME` and `GMAIL_APP_PASSWORD` are also accepted. Non-empty `SMTP_`
settings take precedence over the corresponding `GMAIL_` aliases. No credential
values need to be copied into chat.

Enable Google 2-Step Verification and obtain an
[app password](https://support.google.com/accounts/answer/185833).
Set `SMTP_USERNAME` to the same Gmail account that generated the app password.
Google displays the app password with spaces; Sage removes spaces automatically.
Gmail delivery uses `smtp.gmail.com:587` with STARTTLS and verified certificates,
and retries on `smtp.gmail.com:465` with verified implicit TLS if Gmail disconnects
during authentication. The app validates app-password length before connecting
and logs the failed SMTP stage and response code without logging credential values
or raw server response text.
`OWNER_PASSWORD` is only needed for the separate owner sign-in, not public email
delivery. Ask a question, open its PDF or email icon, enter one recipient,
select the chart option, and click **Send PDF by email**. Delivery uses verified
STARTTLS to `smtp.gmail.com:587`, with Gmail's hostname supplied for certificate
verification.
The PDF is generated with the selected chart and attached automatically; no
email app or manual attachment is needed. Duplicate sends are blocked per report,
even if the recipient or chart is changed;
an uncertain SMTP acknowledgement requires checking Gmail before another attempt.

## Application logs

The application writes structured logs to `logs/app.log` and rotates the file
at 10 MB, retaining up to five backups. Entries include timestamps, an owner or
anonymous user label, a pseudonymous session ID, action, status, and error
details. Report generation, PDF/chart exports, email requests, SMTP outcomes,
and application exceptions are logged. Configured passwords, API keys, tokens,
and other credential values are redacted; recipient addresses and question
contents are not logged.

Set `APP_DEBUG=true` in `.env` for additional request and process/thread detail.
This enables detailed application logging only; it does not enable Flask's
interactive debugger. Keep the `logs/` directory private and do not serve it
from a public static path.

### Azure AI Foundry monitoring (optional)

Sage can send OpenTelemetry traces to Azure Application Insights so its
activity appears in Azure AI Foundry under a registered external agent. In
Foundry, register the external agent with the OpenTelemetry Agent ID
`SAGEPILOT` and connect an Application Insights resource, then set
`APPLICATIONINSIGHTS_CONNECTION_STRING` (from that resource's Overview page)
in `.env` or the app settings and restart Sage. Use `FOUNDRY_AGENT_ID` if the
agent was registered under a different ID.

Each question (`/api/chat`) and approved SQL run (`/api/chat/run`) becomes an
`invoke_agent` trace tagged with the agent ID, containing the web request and
any Azure OpenAI calls with model, duration, and token counts. Question,
prompt, and answer text are not recorded. Tracing is off when the connection
string is empty, and a tracing failure never stops the app.

## Deploy to Azure App Service (Canada Central)

For a custom Docker image on an existing App Service, use the container workflow
below. ZIP deployment applies to the built-in Python runtime, not a custom image.

Use a Linux App Service with Python 3.12 in **Canada Central (Toronto)**,
one Basic B1 instance, and startup command `sh startup.sh`. Do not fall back to
another region if subscription quota or capacity prevents creation.
The existing GitHub Actions workflow runs the test suite but does not deploy.
No Render service is needed; the legacy Blueprint below is an alternative only.

Create a clean ZIP locally using the explicit deployment-file allowlist:

```bash
sh package-azure.sh "$TMPDIR/sage-pilot-deployment.zip"
```

The output must not already exist. This includes current local application
changes, not just committed files, and excludes environment files, Git metadata,
local tooling, logs, databases, reports, and workbooks. Review and test local
changes before deployment. Do not upload the entire workspace.

### Public synthetic-data demo

For the agreed public demo, set `DEMO_MODE=true` and
`DEMO_SQLITE_PATH=/home/sage-pilot/demo.sqlite3` in App Service. The app creates
a small, fictional pharmaceutical quality/regulatory/batch dataset on first
use and queries it through read-only SQLite. The public demo is not connected
to the owner's Workbench and contains no employee data. Existing marked demo
databases remove the temporary synthetic employee fixture from the earlier
deployment on startup. The app refuses to use an existing unmarked SQLite
database. Do not configure MySQL or copy local records for this mode; no
managed MySQL server is needed. The UI labels the data as synthetic.
Set the Azure OpenAI endpoint, key, API version, and deployment privately in
App Service settings; the deployment ZIP contains no `.env` file. Do not enter
confidential information into the public demo.

The demo has no managed database, but the Basic B1 App Service plan is billed
while running. Keep the plan to one instance; its SQLite conversation storage
is not validated for scale-out.

Configure these settings privately in App Service before ZIP deployment:

- `SCM_DO_BUILD_DURING_DEPLOYMENT=true` to install `requirements.txt`.
- `STORE_PATH=/home/sage-pilot/studio.sqlite3` for persistent chat/report storage.
- `EXCEL_DATA_DIR=/home/sage-pilot/excel` for separately approved workbook copies.
- `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`,
  `AZURE_OPENAI_API_VERSION`, and `AZURE_OPENAI_DEPLOYMENT_MINI`.
- `DB_HOST`, `DB_PORT=3306`, `DB_USER`, `DB_PASSWORD`,
  `DB_UNIX_SOCKET=` (empty), and `DB_REQUIRE_TLS=true`.
- A strong `OWNER_PASSWORD` of at least 16 characters; optional
  `SMTP_USERNAME` and `SMTP_APP_PASSWORD` for email.

Use HTTPS Only, minimum TLS 1.2, and Always On. Keep the plan at one instance:
SQLite storage and application locking have not been validated for scale-out.
The startup script uses `/home` for persistence; do not move chat storage to
the temporary deployment directory. Back up persistent data separately.

For a non-demo deployment with real MySQL sources, the Mac's MySQL Unix socket
is not accessible from Azure. Provision a Canada Central MySQL Flexible Server
or use an existing approved server there. Use a dedicated SELECT-only
application account, verified TLS, and network rules that limit database access
to the app. Do not enable unrestricted public database access. Confirm database
names and workbook names before copying data; do not migrate MySQL system
schemas, local session history, or secrets. App Service hosting and managed
MySQL have separate ongoing charges.

Upload the ZIP using App Service ZIP deployment (for example,
`az webapp deploy --resource-group GROUP --name APP --src-path ARCHIVE --type zip`
after Azure CLI sign-in). Inspect deployment/build logs, then verify HTTPS,
static assets, database answers, Excel answers, and persistence after restart
before treating deployment as complete. A working landing page alone is not
proof of a working database migration.

**The app is publicly accessible unless a separate access restriction or
App Service Authentication policy is enabled.** Owner sign-in protects owner
actions, not all database/Excel analysis. Before transferring private data,
restrict access to approved users. App Service location does not relocate the
existing Azure OpenAI endpoint; verify its region and processing terms before
claiming Canada-only processing.

### Docker image on the existing private App Service

The private target is `sage-pilot-philip-john-private` in
`rg-sage-pilot-private-ca`. Its existing Canada Central registry is
`sage9881c9c523e0.azurecr.io`. Do not run `deploy-azure-aca.sh` to update this
site: that script targets the separate Container Apps service.

Azure CLI may be installed at `.local-tools/azure-cli/bin/az` even when `az`
is not on `PATH`. Azure Container Registry can build and run the Docker image
remotely; local Docker Desktop is not required for this workflow:

1. Use `package-azure.sh` to create the allowlisted application archive, extract
   it into a new build directory, and add `Dockerfile` and `.dockerignore`.
   Do not include `.env` files, local databases, uploaded workbooks, or CLI
   credentials in the build context.
2. Run `az acr build --registry sage9881c9c523e0 --image sage-private:TAG
   --file Dockerfile --platform linux/amd64 BUILD_DIRECTORY`. Use a new tag for
   each release. Test the resulting image with `az acr run` before switching
   the site.
3. Give the app's system-assigned managed identity `AcrPull` on that registry
   only, and enable `acrUseManagedIdentityCreds` in the app configuration.
   Registry admin credentials are not required.
4. Preserve existing authentication, AI settings, and
   `STORE_PATH=/home/sage-private/studio.sqlite3`. Set `PORT=8000`,
   `WEBSITES_PORT=8000`, and `WEBSITES_ENABLE_APP_SERVICE_STORAGE=true`;
   disable `SCM_DO_BUILD_DURING_DEPLOYMENT` because dependencies are in the image.
5. Switch the existing site with `az webapp config container set`, using
   `--container-image-name sage9881c9c523e0.azurecr.io/sage-private:TAG` and
   `--container-registry-url https://sage9881c9c523e0.azurecr.io`.
6. Inspect container startup logs and verify Microsoft sign-in, the updated
   UI, uploads, AI answers, and persistence. A `Running` management status or
   an authentication redirect alone is not proof of a healthy container.

The Docker health check expects HTTP 401 from a private app's `/api/state`
without a Microsoft token and HTTP 200 from a public app's landing page. It does
not disable authentication or send user data to AI. The private landing page
redirects anonymous visitors to Microsoft sign-in; API requests still require
a valid token.

## Data story: upload, clean, and chart a file

The main page uses a three-column workspace: the left sidebar (new conversation,
recent chats, history, uploaded files, voice assistant, settings), the center
chat with module tabs (Quick Answer, Analyze Data, Data Story, SQL Assistant),
a compact workbook status bar and a sticky prompt bar, and a right insights panel
(row/workbook/last-analysis widgets, workbook details, statistics, recent charts,
recommendations, and shortcuts) fed by `GET /api/workspace`. The insights panel
collapses on tablets and the sidebar becomes a menu on phones.

There is one upload path: 📎, **Upload Workbook**, or dragging a file onto the
prompt bar. In the private workspace an `.xlsx` within the chat limits becomes a
data source for questions; a larger workbook is handed to the data story using
the same upload, opening the sheet that exceeded the limit.

Use the 📎 button in the chat box, or open **Data story** (`/story`), to upload a
**.csv, .xlsx, or .xls** file of up to **50 MB**. The limits are 300,000 rows,
3,000,000 cells, and 128 columns.

**Active dataset in Data Story.** In the private and local workspaces, the Data
Story tab, the **Hands-free cleaning, charts, and summaries** link, and the Clean
Data, Create Charts, and Generate Insights cards open the dataset chat is using
(uploaded worksheet, Parquet dataset, local worksheet, or the worksheet of a
combined source) straight into hands-free analysis, without another upload. The
Data Story page also shows an **Active dataset** panel when no file is open. Each
dataset gets one Data Story copy, which is reopened on later visits.

**Parquet for large data.** A workbook over the chat limit, or any CSV, TSV, TXT,
JSON, JSONL, or Excel file over `PARQUET_THRESHOLD_MB` (default 50), is converted in
the background to compressed (zstd), partitioned Apache Parquet in
`<store folder>/parquet/datasets/<id>/` (one folder per sheet, 100,000-row parts),
and becomes a chat data source labelled "(Parquet)". Questions run directly on the
Parquet files with DuckDB, in read-only mode with file and network access disabled,
so the full dataset is analysed without loading it into memory and the file is
never uploaded or parsed again. Progress shows Scanning file, Converting to
Parquet, Optimizing storage, and Analysis ready, followed by the size saving.
Numeric columns are detected from the first chunk; later non-numeric values in
those columns become blanks and are counted. **Open in Data Story** reuses the
Parquet copy (up to 300,000 rows). Datasets are kept for `PARQUET_RETENTION_DAYS`
(default 7) and can be deleted from the source bar. In the local app, Desktop
files over the threshold (up to 10 GB) are converted straight from disk. Data
Story copies are also stored as Parquet files in `<store folder>/parquet/stories/`.
In the browser, CSV, TSV, TXT, and JSON files are gzip-compressed before upload
(Excel files are already compressed); the server limits decompressed size to 200 MB.
On your sample workbook (`Jio_Retention_Subscribers.xlsx`, 64,738 × 43), Parquet
storage was 2.4 MB versus 12.5 MB, and reopening took 0.14 s instead of about 120 s.

Files over 2 MB are sent in 2 MB pieces (`/api/upload-chunks`), each retried up to
four times, so slow or unreliable connections never hit App Service's 230-second
request limit; the server reassembles the file and then routes it exactly like a
single upload. Unfinished pieces are deleted after an hour. Oversized workbooks are
detected from the raw sheet XML before the full Excel load, so a sheet over the chat
limit is handed to Data Story within seconds. Data Story files can also be made a
chat source with **Ask questions about it** (up to one million cells).

Large files are read in the background. If reading takes longer than 20 seconds,
the upload request returns a job ID and the page polls `/api/story/jobs/<id>`
until the file is ready, so processing is not cut off by App Service's
230-second request limit. Up to three files are processed or queued at once, one
at a time. Jobs are tied to the browser session, and the transfer itself must still
finish within that limit, so very large files on slow connections can still fail.
A restart while a file is being read cancels that job; upload it again.

**Hands-free analysis is on by default.** For unambiguous files, uploading starts
cleaning a copy, analysis, charts, a summary, and download preparation without
additional clicks. Files with multiple candidate measures, dates, group-by
columns, or additional worksheets pause for you to confirm the choices once.
Files without numeric measures cannot be analysed. Original files are unchanged;
downloads, email, deletion, and database writes are not triggered automatically.
Chat attachments continue into this same workflow. The private 24-hour workbook
uploader remains the source-selection route for worksheet questions and links
to hands-free analysis separately; it does not silently create a seven-day copy.

Clear **Hands-free analysis** to use the guided four-step workflow:

1. **Upload.** Sage reads the first visible worksheet.
2. **Domain.** Sage detects the type of data (HR, Sales, Finance, Inventory,
   Projects, or Education) and suggests a date column, a measure, a group-by
   column, and a second measure. You can change any of these.
3. **Data quality.** Sage lists what it will change under "N issues found - See
   what will change". In guided mode, **Auto-clean** starts after 3 seconds unless you select
   **Stop**, using Azure OpenAI when configured or local rules when AI is
   unavailable. The countdown identifies the mode before it starts. You can
   also choose local **Auto-clean**, **Clean with AI**, or **Upload a different
   file**. Both cleaning modes:
   - Removes empty rows and columns, and exact duplicate rows.
   - Trims extra spaces.
   - Converts formatted numbers such as `$55,000`.
   - Standardises dates to `YYYY-MM-DD`.
   - Merges label spellings that differ only by case.
   - Flags invalid values, such as a rating of 99 or -1 or a salary of 0 or less,
     in a `quality_flags` column. Flagged values are excluded from totals but
     kept in the file.

   Clean with AI also merges abbreviations such as Fin → Finance and
   A → Active. It sends only the distinct category labels to your Azure OpenAI
   deployment, never rows. Name, email, ID, and similar columns are excluded.
4. **Data volume.** Sage checks the row count and the years covered, and warns
   when the latest year is incomplete.

Hands-free mode performs these stages automatically and uses Azure OpenAI when
configured. If AI is unconfigured, it explicitly uses local rules. An AI failure
stops with an error; Sage does not silently substitute local cleaning.
AI cleaning shares the chat's JSON request helper, including GPT-5-mini
compatibility, response validation, and explicit service errors.
**Review analysis choices** and **Review cleaning details** remain available
after the story is built.

Seven running dots remain animated throughout chat processing, uploads, OCR,
cleaning, preview loading, and chart generation, then stop on completion or a
visible error. Reduced-motion preferences use static dots instead.

The private workbook uploader and data-story file picker use compact,
upper-right panels on desktop, with stacked layouts on smaller screens.
The chat's attachment shortcut remains available. Azure OpenAI is checked by
default for questions, with a non-blocking data-flow disclosure and an opt-out;
Microsoft authentication for the private workspace is unchanged.

The story page then shows:

- **The cleaned data:** a preview with `Year()`, `Semester()`, `Quarter()`, and
  `Month()` columns added from the date column. You can download it as CSV or
  Excel; text is written so it can never run as a formula.
- **Comparison charts:** actual vs previous year (ΔPY, ΔPY%) by year, a
  second-measure trend, and a breakdown by group (top 12 plus Others). Filter by
  Year, Month, and MTD/YTD. YTD compares the same months of each year, so a
  partial year is compared fairly.
- **An insights panel:** Thought process, Summary, and Recommendations.

Uploaded files are private to the browser session. Each session can hold 5 files,
and the server holds at most 60 in total. **Delete history** removes the
session's uploaded files along with its chats. Each file can also be deleted from
the sidebar, and every file expires after 7 days. Large files take longer:
200,000 CSV rows take roughly 10–15 seconds to upload and clean.

## Run with Docker (using your MySQL Workbench server)

By default the Sage container uses the MySQL server on this Mac, the same one
MySQL Workbench connects to. It reaches that server at `host.docker.internal:3306`.

1. In Workbench, connected as root, run [db/workbench-sage-user.sql](../db/workbench-sage-user.sql).
   This creates the SELECT-only account `sage_reader`. Replace `CHANGE_ME` first, and
   adjust the `GRANT` lines to the databases Sage should see. If a git-ignored
   `db/workbench-sage-user.local.sql` exists, it already contains the password
   from `.env.docker`, so you can run it as-is.
2. Create the env file and start the container:

   ```bash
   cp .env.docker.example .env.docker   # Azure OpenAI keys; DB_PASSWORD = sage_reader's password
   docker compose up -d --build
   ```

3. Open http://localhost:8000.

Keep the MySQL server running. Workbench itself does not need to stay open.
Root is not used from Docker: `root@localhost` rejects container connections,
and Sage only needs read access. Logs go to `./logs`, and chat storage goes to
a named volume. `.env` files are excluded from the image by
[.dockerignore](../.dockerignore). This matters because `.env` overrides container
environment variables.

Useful commands: `docker compose logs -f sage` and `docker compose down`.

### Optional: bundled MySQL container instead

```bash
cp .env.mysql.example .env.mysql
docker compose -f docker-compose.yml -f docker-compose.mysql.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.mysql.yml exec db sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"'
```

This runs MySQL 8.4 on host port **3307**, so you can open it in Workbench at
`127.0.0.1:3307`. [db/init](../db/init) seeds a sample `employees` table and a
read-only account. `SAGE_READER_PASSWORD` in `.env.mysql` must match
`DB_PASSWORD` in `.env.docker`.

## Deploy to Azure Container Apps (budget)

```bash
cp .env.azure.example .env.azure   # cloud MySQL host + Azure OpenAI; becomes Container App secrets
az login
BUDGET_EMAIL=you@example.com BUDGET_AMOUNT=50 ./deploy-azure-aca.sh
```

[deploy-azure-aca.sh](../deploy-azure-aca.sh) does the following:

- Creates `SageRG` in Canada Central and an ACR **Basic** registry.
- Builds the image in ACR with `az acr build`, so local Docker isn't needed.
- Creates a Consumption Container Apps environment with 30-day log retention.
- Deploys the app with 0.5 vCPU / 1 GiB (enough for 50 MB uploads) and **0 to 1 replicas**. It scales
  to zero when idle and is served over HTTPS by default.
- Pulls the image with a managed identity, so no registry password is stored.
- Stores every setting as a Container App secret.
- Adds a monthly resource-group budget that emails you at 80% of actual spend
  and 100% of forecast spend.

Run the script again to deploy a new image tag. Override names with `RG`, `ACR`,
`APP`, and `LOCATION`.

Cost notes:
- Azure cannot reach the MySQL on your Mac (the Workbench server) or the local
  MySQL container. In Azure, point `DB_HOST` at a MySQL server reachable from the
  internet, for example Azure Database for MySQL Flexible Server B1ms. You can
  then connect Workbench to that server as well.
- Scale-to-zero means the first request after an idle period takes a few
  seconds while the app cold-starts.
- Container storage is ephemeral: chat history and sessions reset when the
  replica restarts. Persisting them requires an Azure Files mount, which costs extra.

## Alternative: deploy to Render

The repository includes a Render Blueprint and GitHub Actions test workflow.
Connect this repository to Render as a Blueprint. Render waits for the test
workflow to pass before deploying and attaches a paid persistent disk for
session/report storage. Render generates the public URL after the service starts.

Set the Blueprint's `sync: false` values in Render's private environment settings;
do not commit `.env` or paste credentials into GitHub or chat. Provide the Azure
endpoint/key/deployment, the cloud MySQL host and dedicated SELECT-only user,
`OWNER_PASSWORD`, `SMTP_USERNAME`, and `SMTP_APP_PASSWORD`. The database must be
reachable from Render over TCP; local MySQL sockets are not available there.
TLS certificate verification is enabled for the database connection. If the
provider uses a private CA, set `DB_SSL_CA` to its certificate path in Render.

**Anyone who can access the public app can browse and query the connected
database.** Use only data approved for public access and a SELECT-only MySQL
account. The configured Gmail address remains the recipient; only the signed-in
owner sees the PDF email action.

## Temporary public access

```bash
cloudflared tunnel --url http://127.0.0.1:8502 --no-autoupdate
```

The resulting HTTPS URL is public and temporary. The Mac, MySQL, Flask, and
tunnel must remain running. Cloudflare proxies the traffic. This setup is for
demonstration, not permanent production hosting. Keep the Flask listener on
loopback because proxy headers are trusted for this local-tunnel arrangement.

Conversations and reports are scoped to individual browser sessions. Private
SQLite storage under `instance/` is excluded from source control. Records older
than seven days are removed when an analysis completes. New chat starts a
separate conversation. Analysis limits are 5/minute per client, 30/minute shared,
and 200/day shared. Owner login and email have additional limits.

## Tests

```bash
.venv/bin/python -m pip install --only-binary=:all: -r requirements-dev.txt
SAGE_ENV_FILE=/dev/null .venv/bin/python -m unittest discover -s tests -v
node --test tests/test_frontend.js
```

`SAGE_ENV_FILE` points Sage at a different settings file than `.env`. Setting it
to `/dev/null` keeps your local `.env` (owner password, AI consent, database
settings) out of the tests, which expect default settings. CI has no `.env`, so
it does not need this.

The frontend tests use Node.js 22's built-in runner without npm dependencies.
