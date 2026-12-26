#!/bin/sh
# Runs once on first database initialization as the postgres superuser.
# The official entrypoint has already created POSTGRES_USER and POSTGRES_DB;
# tables are owned and created by Alembic migrations run by agent-runtime.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -c "ALTER DATABASE \"$POSTGRES_DB\" SET timezone TO 'UTC';"
