#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Carrega variáveis do .env
set -a
source .env
set +a

LOG_FILE="$SCRIPT_DIR/sync.log"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Iniciando sincronização..." >> "$LOG_FILE"

if .venv/bin/python extract_azure_devops.py >> "$LOG_FILE" 2>&1; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Sincronização concluída com sucesso." >> "$LOG_FILE"
else
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERRO na sincronização (código: $?)." >> "$LOG_FILE"
fi
