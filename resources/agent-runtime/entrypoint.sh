#!/bin/sh
# Apply database migrations (unless another container already owns them), then serve HTTP.
set -eu

if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
  alembic upgrade head
fi
exec uvicorn agent_runtime.composition:create_app --factory --host 0.0.0.0 --port 8000
