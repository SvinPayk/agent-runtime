# Agent Runtime MVP

Локальный Docker-стенд агентского рантайма с governance-механиками: политика инструментов, Ledger идемпотентности, durable HITL, append-only аудит и бюджеты. Стенд собирается по слайсам `S0…S5`; план и принятые решения — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md) и [docs/adr/](docs/adr/).

Сейчас реализован **S0 «Живой каркас стенда»** и **S1 «Базовый runtime»**: `agent-runtime` (FastAPI + фоновый воркер + CLI), `postgres` и `mcp-filesystem` поднимаются профилем `s1`; агент на Pydantic AI + DeepSeek читает демо-заметки через read-only MCP по Streamable HTTP и возвращает типизированный `NotesReport` (`summary`, `entities`, `observations`, `sources`). Run и его история сохраняются в Postgres, статус/вывод/usage/ошибка доступны через API и CLI.

## Предусловия

- **Docker Desktop** запущен (Docker 29+, Compose v5+). Образы `node:24-alpine`, `postgres:18-alpine`, `python:3.12-slim` и `ghcr.io/astral-sh/uv:0.11.13` скачиваются при первой сборке.
- **uv** и **Python 3.12** — для локальных гейтов качества (`uv sync` создаёт `.venv`).
- **Ключ DeepSeek** (`LLM_API_KEY`) — нужен только для живых прогонов агента; для e2e со stub и тестов по умолчанию не требуется.
- Ключи **Langfuse Cloud** опциональны: трейсинг по умолчанию выключен (`LANGFUSE_TRACING_ENABLED=false`), содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`).

## Быстрый старт S1

```powershell
# 1. Локальный .env (в git не попадает; в репозитории только .env.example)
Copy-Item .env.example .env
# Задайте в .env как минимум POSTGRES_PASSWORD и LLM_API_KEY
# (для живого DeepSeek: LLM_BASE_URL=https://api.deepseek.com, LLM_MODEL=deepseek-flash)

# 2. Поднять стенд S1 и дождаться healthy всех трёх сервисов
docker compose --profile s1 up -d --build --wait

# 3. Проверить liveness и readiness (Postgres + MCP)
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
# или: uv run runtime health

# 4. Отправить Task и посмотреть статус (CLI — тонкий HTTP-клиент к API)
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --key notes-demo-1
uv run runtime status <run_id>

# То же самое изнутри контейнера:
docker compose exec agent-runtime runtime run "Прочитай заметки в /data и собери NotesReport" --key notes-demo-2
docker compose exec agent-runtime runtime status <run_id>

# То же самое через HTTP API:
curl.exe -s -X POST http://127.0.0.1:8000/runs -H "Content-Type: application/json" `
  -d '{"task":"Прочитай заметки в /data и собери NotesReport","idempotency_key":"notes-demo-3"}'
curl.exe -s http://127.0.0.1:8000/runs/<run_id>

# 5. Остановить стенд (том pgdata сохраняется)
docker compose --profile s1 down

# Полный сброс с удалением данных Postgres
docker compose --profile s1 down -v
```

Ожидаемые ответы readiness:

```json
{"status":"ok"}
{"status":"ready","checks":{"database":"ok","mcp":"ok"}}
```

Если Postgres или MCP недоступен, `/health` продолжает отвечать `200`, а `/ready` возвращает `503` с `unavailable` в соответствующей проверке:

```json
{"status":"not_ready","checks":{"database":"ok","mcp":"unavailable"}}
```

`runtime run` отправляет Task асинхронно (`202`, статус `queued`) и печатает `run_id` и `status`; `runtime status <run_id>` опрашивает `GET /runs/{run_id}` и печатает JSON со статусом, `output`, `usage` (`steps`, `input_tokens`, `output_tokens`, `started_at`) и `error`. Повторный `POST /runs` с тем же `idempotency_key` возвращает `200` и тот же Run, дубль не создаётся.

### Профиль S0

Профиль `s0` по-прежнему поднимает только `postgres` и `agent-runtime` (без `mcp-filesystem`). `/health` отвечает `200`, а `/ready` честно возвращает `503` с `{"database":"ok","mcp":"unavailable"}`: без MCP рантайм не готов исполнять Runs.

### Что поднимается

| Сервис | Профили | Порты | Назначение |
|---|---|---|---|
| `agent-runtime` | `s0–s5` | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000` | FastAPI + фоновый воркер + CLI; при старте применяет `alembic upgrade head` |
| `postgres` | `s0–s5` | **не публикуется на хост** | состояние рантайма (`runs`), named volume `pgdata` (`/var/lib/postgresql`) |
| `mcp-filesystem` | `s1–s5` | **не публикуется на хост** (`expose: 3001`) | официальный reference MCP Server по Streamable HTTP (`/mcp`), пакет `@modelcontextprotocol/server-filesystem@2.6.0`, `--read-only`, заметки `./notes:/data:ro` |

Все контейнеры работают non-root, с `cap_drop: ALL`, `no-new-privileges:true`, healthcheck, `restart: unless-stopped` и `stop_grace_period`. `agent-runtime` стартует после `postgres: condition: service_healthy` и (в профилях с MCP) `mcp-filesystem: condition: service_healthy` (`required: false`, чтобы профиль `s0` оставался рабочим). Наружу публикуется только loopback-порт API.

Каждый Docker-ресурс — отдельная папка со своим `Dockerfile` в `resources/<name>/` (см. [ADR 0003](docs/adr/0003-docker-resource-layout.md)). Для `agent-runtime` контекст сборки — корень репозитория (код приложения лежит в `src/`, реестр инструментов — в `config/`), `Dockerfile` остаётся в `resources/agent-runtime/`.

### Агент, заметки и реестр инструментов

- Демо-заметки: 6 markdown-файлов в `notes/` (книги, путешествия, рецепты, фильмы, походы, кофе — не телеком). В контейнер они монтируются в `/data` только на чтение; модель и инструменты работают с путями вида `/data/books.md`.
- Реестр инструментов — [config/tools.yaml](config/tools.yaml) (deny-by-default). В S1 модели видны только шесть read-инструментов filesystem: `list_directory`, `directory_tree`, `search_files`, `read_text_file`, `read_multiple_files`, `get_file_info`. Write-инструменты, deprecated alias `read_file`, `read_media_file` и всё остальное не попадает в список инструментов модели.
- Провайдер: DeepSeek через OpenAI-совместимый endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`). Pydantic AI v2 использует `MCPToolset` (класс `MCPServerStreamableHTTP` удалён в v2) и модель `deepseek-flash` по умолчанию (`deepseek-chat` — устаревший legacy-алиас); подробности — [ADR 0004](docs/adr/0004-pydantic-ai-v2-toolset-and-deepseek-model.md).
- Финальный результат Run валидируется схемой `NotesReport`; свободный текст как результат не принимается (после retry Run завершается `failed` с кодом `invalid_output`).
- Воркер один, фоновый, внутри процесса `agent-runtime`: забирает `queued` Runs, исполняет агента, сохраняет `message_history`, `output`, `usage`, статус (`running` → `completed`/`failed`) и `error`; при штатной остановке процесса прерванный Run возвращается в `queued`. Бюджеты, PolicyEngine, аудит, `mcp-memory`, HITL и Ledger — в следующих слайсах.

## Переменные окружения

Все имена и значения по умолчанию — в [.env.example](.env.example). Реальный `.env` игнорируется git; секреты в репозиторий не попадают. Переменные окружения оболочки имеют приоритет над `.env` при подстановке в compose.

| Переменная | Обязательна | Назначение |
|---|---|---|
| `AGENT_RUNTIME_PORT` | нет (`8000`) | loopback-порт хоста для HTTP API (только compose) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | да (`${VAR:?}` в compose) | учётные данные и имя БД; `POSTGRES_PASSWORD` задайте свой |
| `POSTGRES_HOST`, `POSTGRES_PORT` | нет (`postgres`, `5432`) | адрес БД внутри docker-сети |
| `READINESS_TIMEOUT_S` | нет (`2`) | сколько `/ready` ждёт ответа Postgres и MCP |
| `LLM_BASE_URL`, `LLM_MODEL` | нет (`https://api.deepseek.com`, `deepseek-flash`) | OpenAI-совместимый endpoint DeepSeek и модель |
| `LLM_API_KEY` | для живых прогонов | ключ DeepSeek; пустой ключ → Run падает с `llm_not_configured` |
| `MCP_FILESYSTEM_URL` | нет (`http://mcp-filesystem:3001/mcp`) | Streamable HTTP endpoint `mcp-filesystem` внутри docker-сети |
| `TOOLS_CONFIG_PATH` | нет (`config/tools.yaml`) | путь к YAML-реестру инструментов |
| `WORKER_POLL_INTERVAL_S` | нет (`0.25`) | период опроса `queued` Runs фоновым воркером, секунды |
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
uv run pytest -m e2e         # приёмка S1 против поднятого стека (см. ниже)
uv run pytest -m llm         # живой DeepSeek (нужен ключ и стек с живым endpoint)
uv run pre-commit install    # хук перед коммитом (те же гейты)
uv run pre-commit run --all-files
```

Тесты по умолчанию не требуют сети, ключей и запущенного Docker; живой DeepSeek — маркер `llm`, Langfuse — `tracing`, стенд — `e2e`, локальный Postgres — `integration`.

### E2E со scripted LLM stub (без сети и DeepSeek)

E2E-тест сам поднимает OpenAI-совместимый stub в процессе pytest на `0.0.0.0:${LLM_STUB_PORT:-18089}`; контейнер `agent-runtime` должен ходить на него через `LLM_BASE_URL=http://host.docker.internal:18089` (Docker Desktop на Windows). Ключ может быть любым непустым (stub не проверяет авторизацию):

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
docker compose --profile s1 up -d --build --wait
uv run pytest -m e2e
```

Тест проверяет: `POST /runs` → `202`, Run доходит до `completed` с валидным `NotesReport`; реальные инструменты `mcp-filesystem` (`list_directory`, `search_files`, `read_text_file`) вызваны и их вывод дошёл до модели; модель видит только разрешённые инструменты; повторный `POST` с тем же `idempotency_key` возвращает тот же Run без второго исполнения; свободный текст отклоняется; CLI `run`/`status`/`health` работают против HTTP API.

Для ручной проверки stub можно запустить отдельно: `uv run python -m tests.support.llm_stub --port 18089` (тогда `pytest -m e2e` одновременно не запускайте — порт занят).

### Живой DeepSeek (`pytest -m llm`)

```powershell
# В .env: POSTGRES_PASSWORD=..., LLM_BASE_URL=https://api.deepseek.com,
#         LLM_API_KEY=<ключ>, LLM_MODEL=deepseek-flash
# Уберите временные LLM_* из окружения оболочки, если задавали их для stub.
docker compose --profile s1 up -d --build --wait
uv run pytest -m llm
```

Если `LLM_API_KEY` не задан или `LLM_BASE_URL` указывает на локальный stub, тест пропускается с явной причиной.

### Миграции Alembic

Миграции лежат в `migrations/`, настройки — в `alembic.ini`; URL БД собирается из `POSTGRES_*` (напрямую или из `.env`). В контейнере `alembic upgrade head` выполняется в `resources/agent-runtime/entrypoint.sh` до старта uvicorn. Миграция `0001_create_runs` уже содержит все колонки, нужные S1 (`runs`, `output`, `error`, `message_history`, `budget`, `usage`, `created_at`, `updated_at`, `finished_at`, уникальный индекс `runs_task_id_uidx`), поэтому новых миграций в S1 нет.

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
alembic.ini / migrations/        # миграции Alembic (0001_create_runs)
config/tools.yaml                # реестр инструментов: deny-by-default allowlist
notes/                           # 6 демо-заметок (книги, путешествия, рецепты, …)
resources/
  agent-runtime/Dockerfile       # python:3.12-slim + uv, non-root, entrypoint.sh
  postgres/Dockerfile            # postgres:18-alpine + init/
  mcp-filesystem/Dockerfile      # node:24-alpine + pinned server-filesystem, non-root
src/agent_runtime/
  domain/                        # чистые правила и типы: reports.py, runs.py, tools.py
  application/                   # порты (Protocol), RunService, RunWorker, readiness
  infrastructure/                # адаптеры: Postgres, Pydantic AI/DeepSeek, MCP, config, YAML
  api/                           # FastAPI-приложение и схемы
  composition.py                 # composition root
  cli.py                         # тонкий HTTP-клиент (`runtime health|run|status`)
tests/unit/ tests/e2e/ tests/llm/ # поведенческие тесты; tests/support — fakes и LLM stub
scripts/check.ps1                # единый гейт качества
docs/                            # план, ADR, критика
```

## Статус слайсов

- [x] **S0. Каркас и Docker** — живой стенд, `/health`, `/ready`, Alembic, гейты качества, README.
- [x] **S1. Базовый runtime** — Pydantic AI + DeepSeek + `mcp-filesystem` (read-only), `NotesReport`, `runs`, `POST /runs` / `GET /runs/{id}`, фоновый воркер, CLI `run`/`status`, e2e со scripted stub.
- [ ] S2. Policy, risk tiers, audit, `mcp-memory`.
- [ ] S3. Ledger: идемпотентность, Lease, read-after-crash.
- [ ] S4. Durable HITL.
- [ ] S5. Наблюдаемость, бюджеты, гигиена.
