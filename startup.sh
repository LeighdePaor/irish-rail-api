#!/usr/bin/env bash
# Azure App Service (Linux, F1) startup command: bash startup.sh
set -e
cd "$(dirname "$0")"
exec gunicorn -w 1 -k uvicorn.workers.UvicornWorker --bind=0.0.0.0:${PORT:-8000} --timeout 120 asgi:app
