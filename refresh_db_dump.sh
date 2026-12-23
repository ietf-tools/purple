#!/bin/bash
set -e
export AZURE_STORAGE_ACCOUNT=ietfbackupca
az login
LATEST=$(az storage blob list \
  --account-name=${AZURE_STORAGE_ACCOUNT} \
  -c purple-db \
  --prefix "$(date +%Y-%m)" \
  --query "[-1:].name | [0]" \
  --out tsv \
  --auth-mode key)
LATEST=$(echo "$LATEST" | tr -d '\r' | tr -d '\n' | xargs)

echo "Fetching latest database dump ${LATEST}..."
az storage blob download \
  --account-name=${AZURE_STORAGE_ACCOUNT} \
  -c purple-db \
  -n ${LATEST} \
  -f purple.dump \
  -o none \
  --auth-mode key

./rebuild_db_container.sh
