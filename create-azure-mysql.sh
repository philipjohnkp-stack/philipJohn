#!/usr/bin/env bash
# Creates a budget Azure Database for MySQL Flexible Server (Burstable B1ms, 20 GB)
# and writes .env.azure for deploy-azure-aca.sh. Run after `az login`.
set -euo pipefail
cd "$(dirname "$0")"

RG=${RG:-SageRG}
LOCATION=${LOCATION:-canadacentral}
ADMIN_USER=${ADMIN_USER:-sageadmin}
command -v az >/dev/null || { echo "Azure CLI (az) not found." >&2; exit 1; }
[ ! -e .env.azure ] || { echo ".env.azure already exists; remove it to recreate." >&2; exit 1; }

SUB_ID=$(az account show --query id -o tsv)
SERVER=${SERVER:-sage-mysql-$(printf '%s' "$SUB_ID" | tr -d '-' | cut -c1-8)}
ADMIN_PASSWORD="Sa1!$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')"
READER_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')"
MY_IP=$(curl -fsS https://api.ipify.org)

az provider register --namespace Microsoft.DBforMySQL --wait
az group create --name "$RG" --location "$LOCATION" -o none

echo "==> Creating MySQL Flexible Server $SERVER (B1ms, 20 GB, no HA)"
az mysql flexible-server create -g "$RG" -n "$SERVER" -l "$LOCATION" \
  --tier Burstable --sku-name Standard_B1ms --storage-size 20 --storage-auto-grow Disabled \
  --version 8.0.21 --high-availability Disabled --backup-retention 7 \
  --admin-user "$ADMIN_USER" --admin-password "$ADMIN_PASSWORD" \
  --public-access "$MY_IP" --yes -o none

echo "==> Allowing Azure services (Container Apps) to connect"
az mysql flexible-server firewall-rule create -g "$RG" -n "$SERVER" \
  --rule-name AllowAzureServices --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0 -o none

HOST="$SERVER.mysql.database.azure.com"
umask 077
python3 - "$HOST" "$READER_PASSWORD" <<'PY'
import sys
from pathlib import Path
host, reader = sys.argv[1:]
src = {}
for line in Path(".env").read_text().splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        src[k.strip()] = v.strip().strip('"').strip("'")
keys = ["AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_API_VERSION",
        "AZURE_OPENAI_DEPLOYMENT_MINI", "AZURE_OPENAI_DEPLOYMENT_LARGE", "OWNER_PASSWORD",
        "SMTP_USERNAME", "SMTP_APP_PASSWORD", "GMAIL_USERNAME", "GMAIL_APP_PASSWORD"]
lines = [f"{k}={src.get(k, '')}" for k in keys]
lines += [f"DB_HOST={host}", "DB_PORT=3306", "DB_USER=sage_reader", f"DB_PASSWORD={reader}",
          "DB_REQUIRE_TLS=true", "APP_DEBUG=false", "DEMO_MODE=false"]
Path(".env.azure").write_text("\n".join(lines) + "\n")
PY
cat > .azure-mysql-admin.local <<EOT
AZ_MYSQL_HOST=$HOST
AZ_MYSQL_ADMIN_USER=$ADMIN_USER
AZ_MYSQL_ADMIN_PASSWORD=$ADMIN_PASSWORD
AZ_MYSQL_READER_PASSWORD=$READER_PASSWORD
EOT
echo "Created $HOST. Admin credentials saved in .azure-mysql-admin.local (git-ignored)."
echo "Next: run ./migrate-to-azure-mysql.sh in your own terminal to copy your Workbench data."
