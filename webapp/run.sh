#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
HOST="${HOST:-127.0.0.1}"; PORT="${PORT:-8787}"
exec .venv/bin/python -m uvicorn server:app --app-dir webapp --host "$HOST" --port "$PORT"
