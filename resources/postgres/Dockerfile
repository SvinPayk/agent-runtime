# Postgres 18 (alpine) for the Agent Runtime stand.
# In postgres:18 images PGDATA is /var/lib/postgresql/18/docker, so the named
# volume is mounted at /var/lib/postgresql (see compose.yml).
FROM postgres:18-alpine

USER postgres

COPY --chown=postgres:postgres init/ /docker-entrypoint-initdb.d/
