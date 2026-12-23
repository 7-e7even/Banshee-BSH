#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f ".env" ]; then
    cp .env.example .env
fi

export BNS_RUN_WORKER_IN_API="${BNS_RUN_WORKER_IN_API:-true}"
export BNS_LOG_JSON="${BNS_LOG_JSON:-false}"

.venv/bin/alembic upgrade head
exec .venv/bin/uvicorn app.main:app --host "${BNS_HOST:-0.0.0.0}" --port "${BNS_PORT:-8000}"
