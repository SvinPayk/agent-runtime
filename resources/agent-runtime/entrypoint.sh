#!/bin/sh
# Apply database migrations (unless another container already owns them), then serve HTTP.
set -eu

if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
  alembic upgrade head
fi
# Serve the loopback-published HTTP API (:8000) and internal-only A2A server (A2A_PORT).
exec python -m agent_runtime.server
