#!/usr/bin/env bash
# Copies databases from the Mac's MySQL (Workbench server) to Azure MySQL and
# creates the read-only sage_reader account. Run in your own terminal.
# Usage: ./migrate-to-azure-mysql.sh ["db one" "db two" ...]
set -euo pipefail
cd "$(dirname "$0")"
MYSQL_BIN=${MYSQL_BIN:-/usr/local/mysql/bin}
[ -f .azure-mysql-admin.local ] || { echo "Run ./create-azure-mysql.sh first." >&2; exit 1; }
# shellcheck disable=SC1091
. ./.azure-mysql-admin.local

if [ "$#" -gt 0 ]; then DATABASES=("$@"); else DATABASES=("messy_employees" "co-pilot employees"); fi

echo "Local MySQL root password (the one you use in Workbench):"
read -rs LOCAL_PW; echo
export MYSQL_PWD="$LOCAL_PW"
DUMP=$(mktemp "${TMPDIR:-/tmp}/sage-dump.XXXXXX.sql")
trap 'rm -f "$DUMP"' EXIT
"$MYSQL_BIN/mysqldump" -uroot --socket="${MYSQL_SOCKET:-/tmp/mysql.sock}" --single-transaction --routines --triggers \
  --set-gtid-purged=OFF --no-tablespaces --databases "${DATABASES[@]}" | sed -E 's/DEFINER=`[^`]+`@`[^`]+`//g' > "$DUMP"
echo "Exported ${#DATABASES[@]} database(s) ($(du -h "$DUMP" | cut -f1))."

export MYSQL_PWD="$AZ_MYSQL_ADMIN_PASSWORD"
AZ=("$MYSQL_BIN/mysql" -h "$AZ_MYSQL_HOST" -u "$AZ_MYSQL_ADMIN_USER" --ssl-mode=REQUIRED)
"${AZ[@]}" < "$DUMP"
{
  echo "CREATE USER IF NOT EXISTS 'sage_reader'@'%' IDENTIFIED BY '$AZ_MYSQL_READER_PASSWORD';"
  for db in "${DATABASES[@]}"; do echo "GRANT SELECT, SHOW VIEW ON \`$db\`.* TO 'sage_reader'@'%';"; done
  echo "FLUSH PRIVILEGES;"
} | "${AZ[@]}"
unset MYSQL_PWD
echo "Done. In Workbench, connect to $AZ_MYSQL_HOST:3306 as $AZ_MYSQL_ADMIN_USER (SSL required)."
