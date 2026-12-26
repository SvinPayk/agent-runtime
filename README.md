# Agent Runtime MVP

Локальный Docker-стенд агентского рантайма с governance-механиками: политика инструментов, Ledger идемпотентности, durable HITL, append-only аудит и бюджеты. Стенд собирается по слайсам `S0…S5`; план и принятые решения — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md) и [docs/adr/](docs/adr/).

Сейчас реализован **S0 «Живой каркас стенда»**: `agent-runtime` (FastAPI `/health` и `/ready`) и `postgres` поднимаются профилем `s0`, миграции Alembic применяются автоматически, наружу опубликован только loopback-порт рантайма.

## Предусловия

- **Docker Desktop** запущен (Docker 29+, Compose v5+). Образы `postgres:18-alpine`, `python:3.12-slim` и `ghcr.io/astral-sh/uv:0.11.13` скачиваются при первой сборке.
- **uv** и **Python 3.12** — для локальных гейтов качества (`uv sync` создаёт `.venv`).
- **Ключ DeepSeek** (`LLM_API_KEY`) — нужен для живых прогонов агента начиная с S1; для подъёма S0 и тестов по умолчанию не требуется.
- Ключи **Langfuse Cloud** опциональны: трейсинг по умолчанию выключен (`LANGFUSE_TRACING_ENABLED=false`), содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`).
- Git-репозиторий — `SvinPayk/agent-runtime`.

## Быстрый старт S0

```powershell
# 1. Локальный .env (в git не попадает; в репозитории только .env.example)
Copy-Item .env.example .env
# Задайте в .env как минимум POSTGRES_PASSWORD (и при желании AGENT_RUNTIME_PORT)

# 2. Поднять стенд S0 и дождаться healthy обоих сервисов
docker compose --profile s0 up -d --wait

# 3. Проверить liveness и readiness
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
# или: uv run runtime health

# 4. Остановить стенд (том pgdata сохраняется)
docker compose --profile s0 down

# Полный сброс с удалением данных Postgres
docker compose --profile s0 down -v
```

Ожидаемые ответы:

```json
{"status":"ok"}
{"status":"ready","checks":{"database":"ok"}}
```

Если Postgres недоступен, `/health` продолжает отвечать `200`, а `/ready` возвращает `503`:

```json
{"status":"not_ready","checks":{"database":"unavailable"}}
```

### Что поднимается

| Сервис | Профили | Порты | Назначение |
|---|---|---|---|
| `agent-runtime` | `s0–s5` | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000` | FastAPI + будущий воркер и CLI; при старте применяет `alembic upgrade head` |
| `postgres` | `s0–s5` | **не публикуется на хост** (только внутренняя сеть Docker) | состояние рантайма; named volume `pgdata` (`/var/lib/postgresql`) |

Оба контейнера работают non-root (`runtime`, `postgres`), с `cap_drop: ALL`, `no-new-privileges:true`, healthcheck, `restart: unless-stopped` и `stop_grace_period`. `agent-runtime` стартует только после `postgres: condition: service_healthy`.

Каждый Docker-ресурс — отдельная папка со своим `Dockerfile` в `resources/<name>/` (см. [ADR 0003](docs/adr/0003-docker-resource-layout.md)). Для `agent-runtime` контекст сборки — корень репозитория (код приложения лежит в `src/`), `Dockerfile` остаётся в `resources/agent-runtime/`.

## Переменные окружения

Все имена и значения по умолчанию — в [.env.example](.env.example). Реальный `.env` игнорируется git; секреты в репозиторий не попадают.

| Переменная | Обязательна | Назначение |
|---|---|---|
| `AGENT_RUNTIME_PORT` | нет (`8000`) | loopback-порт хоста для HTTP API (только compose) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | да (`${VAR:?}` в compose) | учётные данные и имя БД; `POSTGRES_PASSWORD` задайте свой |
| `POSTGRES_HOST`, `POSTGRES_PORT` | нет (`postgres`, `5432`) | адрес БД внутри docker-сети |
| `READINESS_TIMEOUT_S` | нет (`2`) | сколько `/ready` ждёт ответа Postgres |
| `LLM_BASE_URL`, `LLM_MODEL` | нет (`https://api.deepseek.com`, `deepseek-chat`) | OpenAI-совместимый endpoint DeepSeek |
| `LLM_API_KEY` | для живых прогонов (S1+) | ключ DeepSeek; в S0 не используется |
| `LANGFUSE_TRACING_ENABLED`, `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_CAPTURE_CONTENT` | нет | трейсинг Langfuse Cloud (S5), по умолчанию выключен |

## Разработка и гейты качества

```powershell
uv sync                      # окружение из uv.lock
.\scripts\check.ps1          # одна команда: ruff check, ruff format --check, pyright, pytest
```

Отдельные команды:

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pyright               # strict
uv run pytest                # детерминированные unit-тесты, без сети, DeepSeek и Docker
uv run pytest -m e2e         # приёмочная проверка поднятого стенда S0 на 127.0.0.1:8000
uv run pre-commit install    # хук перед коммитом (те же гейты)
uv run pre-commit run --all-files
```

Тесты по умолчанию не требуют сети, ключей и запущенного Docker; живой DeepSeek — маркер `llm`, Langfuse — `tracing`, стенд — `e2e`, локальный Postgres — `integration`.

### Миграции Alembic

Миграции лежат в `migrations/`, настройки — в `alembic.ini`; URL БД собирается из `POSTGRES_*` (напрямую или из `.env`). В контейнере `alembic upgrade head` выполняется в `resources/agent-runtime/entrypoint.sh` до старта uvicorn. Начальная миграция `0001_create_runs` создаёт таблицу `runs` и уникальный индекс `runs_task_id_uidx` (заготовка для S1, схема будет расширяться следующими миграциями).

```powershell
docker compose exec agent-runtime alembic current
docker compose exec agent-runtime alembic upgrade head
uv run alembic revision -m "describe change"   # новая миграция
```

## Структура репозитория

```text
compose.yml                      # один корневой compose с профилями s0…s5
.env.example                     # имена и примеры переменных, без секретов
pyproject.toml / uv.lock         # зависимости зафиксированы
alembic.ini / migrations/        # миграции Alembic
resources/
  agent-runtime/Dockerfile       # python:3.12-slim + uv, non-root, entrypoint.sh
  postgres/Dockerfile            # postgres:18-alpine + init/
src/agent_runtime/
  domain/                        # чистые правила и типы (без I/O)
  application/                   # порты (Protocol) и сервисы
  infrastructure/                # адаптеры: config.py, database.py
  api/                           # FastAPI-приложение и схемы
  composition.py                 # composition root
  cli.py                         # тонкий HTTP-клиент (`runtime health`)
tests/unit/ tests/e2e/           # поведенческие тесты
scripts/check.ps1                # единый гейт качества
docs/                            # план, ADR, критика
```

## Статус слайсов

- [x] **S0. Каркас и Docker** — живой стенд, `/health`, `/ready`, Alembic, гейты качества, README.
- [ ] S1. Базовый runtime: Pydantic AI + DeepSeek + read-MCP.
- [ ] S2. Policy, risk tiers, audit, `mcp-memory`.
- [ ] S3. Ledger: идемпотентность, Lease, read-after-crash.
- [ ] S4. Durable HITL.
- [ ] S5. Наблюдаемость, бюджеты, гигиена.
