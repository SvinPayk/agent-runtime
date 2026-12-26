# syntax=docker/dockerfile:1
# Agent Runtime image: Python 3.12 slim + uv, runs as non-root "runtime".
FROM python:3.12-slim

# Only the pinned uv binary is copied from the official image.
COPY --from=ghcr.io/astral-sh/uv:0.11.13 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYDANTIC_AI_NO_BANNER=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Build context is the repository root: application code lives there.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY config ./config
COPY alembic.ini ./
COPY migrations ./migrations
COPY resources/agent-runtime/entrypoint.sh ./entrypoint.sh

RUN uv sync --frozen --no-dev --no-cache \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin runtime \
    && chown -R runtime:runtime /app /opt/venv

USER runtime

EXPOSE 8000

CMD ["sh", "/app/entrypoint.sh"]
