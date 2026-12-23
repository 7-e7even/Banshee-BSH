#!/usr/bin/env sh
set -eu

if [ "${BNS_AUTO_MIGRATE:-false}" = "true" ]; then
    alembic upgrade head
fi

exec "$@"
