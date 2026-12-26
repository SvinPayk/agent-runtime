#!/bin/sh
# Apply database migrations, then serve the HTTP API in the foreground.
set -eu

alembic upgrade head
exec uvicorn agent_runtime.composition:create_app --factory --host 0.0.0.0 --port 8000
