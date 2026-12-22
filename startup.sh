#!/usr/bin/env bash
# Startup command (Render / Docker / Azure App Service): bash startup.sh
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"
exec gunicorn -w 1 -k uvicorn.workers.UvicornWorker --bind="0.0.0.0:${PORT}" --timeout 120 asgi:app
