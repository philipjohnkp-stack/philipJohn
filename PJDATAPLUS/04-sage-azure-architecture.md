# Sage Pilot — Azure Deployment and Architecture

## Current deployment options
1. **Local Mac:** runs at `http://127.0.0.1:8502`, kept running automatically by a macOS LaunchAgent. It can be shared temporarily through an ngrok tunnel.
2. **Docker:** a container image with docker-compose files, including a MySQL setup.
3. **Azure Container Apps (budget configuration):** deployed by the `deploy-azure-aca.sh` script.

## Azure Container Apps setup
| Component | Setting |
|---|---|
| Region | Canada Central (default) |
| Container registry | Azure Container Registry, Basic tier, admin account disabled |
| Container app | 0.5 vCPU, 1 GiB memory |
| Scaling | Scales to zero when idle (0 to 1 replica) to keep costs low |
| Logging | Log Analytics workspace with 30-day retention |
| Web server | gunicorn, 1 worker with 8 threads, 300-second timeout |
| Budget | An Azure budget alert is created, sent to an email address |

Because the app scales to zero, the first request after an idle period is slower while it starts up.

## Azure services used
- **Azure OpenAI:** powers chat answers and narratives (gpt-5-mini deployment).
- **Azure Database for MySQL:** scripts exist to create it and migrate local data (`create-azure-mysql.sh`, `migrate-to-azure-mysql.sh`).
- **Azure Key Vault:** planned home for secrets such as the Power BI client secret.
- **Power BI Embedded:** dashboards with row-level security, configured with `PBI_*` settings.
- **Microsoft Entra ID (Easy Auth):** sign-in for the private workspace.

## Recommended target architecture for enterprise clients
For clients who want to use Sage Pilot services from their own tools:
1. **Source control:** GitHub, with automated build and deploy to Container Apps on every merge to main. Today deployment is a manual script.
2. **API layer:** add a versioned REST API, or host the MCP server over HTTPS. Protect it with Entra ID or per-client API tokens rather than the current owner password.
3. **Data:** Azure Database for MySQL instead of the local Mac database.
4. **Secrets:** all secrets in Key Vault, accessed by managed identity. No secrets in files.
5. **Monitoring:** Application Insights and Log Analytics alerts. Add model drift monitoring, which is not built yet.
6. **Compute for deep learning:** a GPU-enabled option (for example Azure Machine Learning compute) if larger models are needed; today all training runs on CPU.

## Known limitations
- No GPU in the current deployments.
- Single replica: not designed for heavy concurrent use yet.
- Connections from cloud agents (such as Azure AI Foundry) to Sage need the HTTPS API layer described above.
