# Agent Runtime MVP

Локальный Docker-стенд агентского рантайма с governance-механиками: политика инструментов, Ledger идемпотентности, durable HITL, append-only аудит и бюджеты. Стенд собирается по слайсам `S0…S5`; план и принятые решения — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md) и [docs/adr/](docs/adr/). Пошаговое практическое руководство по текущему состоянию — в [GUIDE.md](GUIDE.md).

Сейчас реализованы **S0 «Живой каркас стенда»**, **S1 «Базовый runtime»** и **S2 «Policy, Risk tier и аудит»**: `agent-runtime` (FastAPI + фоновый воркер + CLI), `postgres`, `mcp-filesystem` и `mcp-memory` поднимаются профилем `s2`; агент на Pydantic AI + DeepSeek читает демо-заметки через read-only MCP и возвращает типизированный `NotesReport` (`summary`, `entities`, `observations`, `sources`). Реестр `config/tools.yaml` задаёт Risk tier, Policy и верификатор для каждого Tool; действует deny-by-default, каждый вызов проходит через `PolicyEngine`/`ToolGate` и оставляет запись в append-only `audit_events`. Чтение `mcp-memory` разрешено, а write-вызовы (`create_entities`, `add_observations`) требуют Approval: без него MCP не вызывается, Run уходит в `waiting_hitl`, а pending-запрос виден в `GET /hitl?status=pending` и CLI `runtime inbox` (возобновление — в S4). Run, его история и audit-цепочка доступны через API и CLI.

## Предусловия

- **Docker Desktop** запущен (Docker 29+, Compose v5+). Образы `node:24-alpine`, `postgres:18-alpine`, `python:3.12-slim` и `ghcr.io/astral-sh/uv:0.11.13` скачиваются при первой сборке.
- **uv** и **Python 3.12** — для локальных гейтов качества (`uv sync` создаёт `.venv`).
- **Ключ DeepSeek** (`LLM_API_KEY`) — нужен только для живых прогонов агента; для e2e со stub и тестов по умолчанию не требуется.
- Ключи **Langfuse Cloud** опциональны: трейсинг по умолчанию выключен (`LANGFUSE_TRACING_ENABLED=false`), содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`).

## Быстрый старт S1

```powershell
# 1. Локальный .env (в git не попадает; в репозитории только .env.example)
Copy-Item .env.example .env
# Задайте в .env как минимум POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD и LLM_API_KEY
# (для живого DeepSeek: LLM_BASE_URL=https://api.deepseek.com, LLM_MODEL=deepseek-flash)
# MCP_MEMORY_URL оставьте пустым для профиля s1 (filesystem only) или задайте
# http://mcp-memory:3001/mcp для профиля s2.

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

### Быстрый старт S2 (Policy, аудит, `mcp-memory`)

```powershell
# 1. В .env (из .env.example) задайте POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, LLM_API_KEY
#    и включите knowledge-graph MCP Server:
#      MCP_MEMORY_URL=http://mcp-memory:3001/mcp
#    (в .env.example значение пустое, чтобы профили s0/s1 оставались filesystem-only)

# 2. Поднять стенд S2: postgres + mcp-filesystem + mcp-memory + agent-runtime
docker compose --profile s2 up -d --build --wait

# 3. Readiness проверяет Postgres и оба MCP Server
curl.exe http://127.0.0.1:8000/ready
# {"status":"ready","checks":{"database":"ok","mcp":"ok","mcp_memory":"ok"}}

# 4. Read-вызовы mcp-memory/mcp-filesystem разрешены; write-вызов уходит в Approval
uv run runtime run "Прочитай заметки в /data и сохрани сущности в граф знаний" --key notes-s2-1
uv run runtime status <run_id>      # waiting_hitl после попытки write

# 5. Очередь HITL и audit-цепочка Run
uv run runtime inbox                # GET /hitl?status=pending (JSON)
uv run runtime audit <run_id>       # GET /runs/{run_id}/audit (JSON, по порядку)

# То же через HTTP API:
curl.exe -s http://127.0.0.1:8000/hitl?status=pending
curl.exe -s http://127.0.0.1:8000/runs/<run_id>/audit

# 6. Остановить стенд и удалить данные Postgres и графа знаний
docker compose --profile s2 down -v
```

В S2 попытка write **не исполняется**: `mcp-memory` не получает вызов, `memory.jsonl` в томе `memory-data` остаётся пустым/отсутствует, создаётся pending HITL-запрос (`kind=approval`, payload с аргументами Tool, TTL 24 ч), Run переходит в `waiting_hitl`, в аудите появляются `policy.approval_required` и `hitl.requested`. Одобрение/отклонение и resume Run появятся в S4; сейчас waiting Run остаётся pending. Профиль `s1` продолжает работать с одним `mcp-filesystem` (при пустом `MCP_MEMORY_URL`), профиль `s0` не изменился.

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
| `agent-runtime` | `s0–s5` | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000` | FastAPI + фоновый воркер + CLI; при старте применяет `alembic upgrade head` от admin-роли, а работает в Postgres под restricted-ролью `POSTGRES_APP_USER` |
| `postgres` | `s0–s5` | **не публикуется на хост** | состояние рантайма (`runs`, `hitl_requests`, `audit_events`), named volume `pgdata` (`/var/lib/postgresql`) |
| `mcp-filesystem` | `s1–s5` | **не публикуется на хост** (`expose: 3001`) | официальный reference MCP Server по Streamable HTTP (`/mcp`), пакет `@modelcontextprotocol/server-filesystem@2.6.0`, `--read-only`, заметки `./notes:/data:ro` |
| `mcp-memory` | `s2–s5` | **не публикуется на хост** (`expose: 3001`) | официальный reference MCP Server по Streamable HTTP (`/mcp`), пакет `@modelcontextprotocol/server-memory@2.2.4`, knowledge graph в `/data/memory.jsonl`, named volume `memory-data:/data` |

Все контейнеры работают non-root, с `cap_drop: ALL`, `no-new-privileges:true`, healthcheck, `restart: unless-stopped` и `stop_grace_period`. `agent-runtime` стартует после `postgres: condition: service_healthy` и (в профилях с MCP) `mcp-filesystem`/`mcp-memory: condition: service_healthy` (`required: false`, чтобы профили `s0`/`s1` оставались рабочими). Наружу публикуется только loopback-порт API.

Каждый Docker-ресурс — отдельная папка со своим `Dockerfile` в `resources/<name>/` (см. [ADR 0003](docs/adr/0003-docker-resource-layout.md)). Для `agent-runtime` контекст сборки — корень репозитория (код приложения лежит в `src/`, реестр инструментов — в `config/`), `Dockerfile` остаётся в `resources/agent-runtime/`.

### Агент, заметки и реестр инструментов

- Демо-заметки: 6 markdown-файлов в `notes/` (книги, путешествия, рецепты, фильмы, походы, кофе — не телеком). В контейнер они монтируются в `/data` только на чтение; модель и инструменты работают с путями вида `/data/books.md`.
- Реестр инструментов — [config/tools.yaml](config/tools.yaml) (deny-by-default). Каждая запись задаёт MCP Server, Tool, `risk_tier`, `policy` и (для write) верификатор `verify`:
  - `filesystem`: шесть read-инструментов (`list_directory`, `directory_tree`, `search_files`, `read_text_file`, `read_multiple_files`, `get_file_info`) — `read_only` + `allow`;
  - `memory`: `search_nodes`, `open_nodes`, `read_graph` — `read_only` + `allow`; `create_entities`, `add_observations` — `non_idempotent_write` + `require_approval` + `verify: memory.open_nodes` (реализация верификатора — в S3).
  - Всё остальное (write-инструменты filesystem, deprecated `read_file`, `read_media_file`, delete/relation-инструменты memory и любые неизвестные имена) не попадает в список инструментов модели. `deny` и `human_only` поддерживаются реестром и тоже скрываются.
- `PolicyEngine` (чистые правила в `domain/tools.py`) и `ToolGate` (application) применяют Policy к каждому вызову: `allow` → MCP-вызов → audit `tool.called`; `deny`/`human_only`/неизвестный Tool → MCP не вызывается, модель получает структурированный отказ `{tool, code, message, next_action}`, в аудит пишется `policy.denied`; `require_approval` → вызов откладывается через Pydantic AI deferred tools, создаётся pending HITL (`payload={"args": ...}`), Run переходит в `waiting_hitl`, аудит получает `policy.approval_required` и `hitl.requested`. Если модель всё же называет скрытый Tool, runtime подменяет вызов на внутренний refusal-инструмент, который скрыт от модели и возвращает структурированный отказ.
- Провайдер: DeepSeek через OpenAI-совместимый endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`). Pydantic AI v2 использует `MCPToolset` (класс `MCPServerStreamableHTTP` удалён в v2) и модель `deepseek-flash` по умолчанию (`deepseek-chat` — устаревший legacy-алиас); подробности — [ADR 0004](docs/adr/0004-pydantic-ai-v2-toolset-and-deepseek-model.md), политика и аудит — [ADR 0005](docs/adr/0005-policy-toolgate-and-append-only-audit.md).
- Финальный результат Run валидируется схемой `NotesReport`; свободный текст как результат не принимается (после retry Run завершается `failed` с кодом `invalid_output`).
- Воркер один, фоновый, внутри процесса `agent-runtime`: забирает `queued` Runs, исполняет агента, сохраняет `message_history`, `conversation` (для resume в S4), `output`, `usage`, статус (`running` → `completed`/`failed`/`waiting_hitl`) и `error`; при штатной остановке процесса прерванный Run возвращается в `queued`.
- Аудит: `audit_events` append-only, события `run.created`, `tool.called`, `policy.denied`, `policy.approval_required`, `hitl.requested` (Ledger/HITL-решения/бюджеты — в следующих слайсах). Payload не содержит секретов и содержимого заметок/сообщений; аргументы write-вызова хранятся только в payload HITL-запроса (нужны оператору для решения). Символ `\u0000` санитизируется до записи в `jsonb`. Приложение подключается к Postgres под ролью `POSTGRES_APP_USER`, у которой на `audit_events` есть только `SELECT`/`INSERT`: `UPDATE`/`DELETE` падают с `permission denied`. Миграции выполняет admin-роль `POSTGRES_USER`.
- `GET /hitl?status=pending` и `runtime inbox` показывают очередь HITL; `GET /runs/{run_id}/audit` и `runtime audit <run_id>` — упорядоченную цепочку Audit event Run. Бюджеты, Ledger и трейсинг Langfuse — в слайсах S3/S5.

## Переменные окружения

Все имена и значения по умолчанию — в [.env.example](.env.example). Реальный `.env` игнорируется git; секреты в репозиторий не попадают. Переменные окружения оболочки имеют приоритет над `.env` при подстановке в compose.

| Переменная | Обязательна | Назначение |
|---|---|---|
| `AGENT_RUNTIME_PORT` | нет (`8000`) | loopback-порт хоста для HTTP API (только compose) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | да (`${VAR:?}` в compose) | owner/admin-роль для init и Alembic-миграций, пароль и имя БД; `POSTGRES_PASSWORD` задайте свой |
| `POSTGRES_APP_USER` | нет (`agent_runtime_app`) | restricted-роль приложения (создаётся миграцией `0002`): только DML на `runs`/`hitl_requests` и `SELECT`/`INSERT` на `audit_events` |
| `POSTGRES_APP_PASSWORD` | да (`${VAR:?}` в compose) | пароль restricted-роли приложения; задайте свой (не равен admin-паролю) |
| `POSTGRES_HOST`, `POSTGRES_PORT` | нет (`postgres`, `5432`) | адрес БД внутри docker-сети |
| `READINESS_TIMEOUT_S` | нет (`2`) | сколько `/ready` ждёт ответа Postgres и MCP |
| `LLM_BASE_URL`, `LLM_MODEL` | нет (`https://api.deepseek.com`, `deepseek-flash`) | OpenAI-совместимый endpoint DeepSeek и модель |
| `LLM_API_KEY` | для живых прогонов | ключ DeepSeek; пустой ключ → Run падает с `llm_not_configured` |
| `MCP_FILESYSTEM_URL` | нет (`http://mcp-filesystem:3001/mcp`) | Streamable HTTP endpoint `mcp-filesystem` внутри docker-сети |
| `MCP_MEMORY_URL` | нет (пусто) | Streamable HTTP endpoint `mcp-memory`; пусто → memory не подключён (профили s0/s1), для s2+ задайте `http://mcp-memory:3001/mcp` |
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
uv run pytest -m e2e         # приёмка S0–S2 против поднятого стека s2 (см. ниже)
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

### E2E S2: policy, audit, `mcp-memory` и scripted LLM stub

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_MEMORY_URL = "http://mcp-memory:3001/mcp"
docker compose --profile s2 up -d --build --wait
uv run pytest -m e2e
# Только S0/S1-сценарии на профиле s1:
# uv run pytest -m e2e tests/e2e/test_s0_stack.py tests/e2e/test_s1_runs.py
```

`tests/e2e/test_s2_policy_audit.py` проверяет на реальном compose-стеке (Postgres + `mcp-filesystem` + `mcp-memory` + `agent-runtime`, без внешней сети):

- `/ready` проверяет Postgres и оба MCP Server;
- попытка write (`create_entities`/`add_observations`) → Run `waiting_hitl`, pending Approval в `GET /hitl?status=pending` и `runtime inbox`, `memory.jsonl` в томе `memory-data` не создан/пуст (data-level проверка через `docker compose exec mcp-memory`), в аудите есть `policy.approval_required` и `hitl.requested`, аргументы не попали в audit payload;
- read-вызовы обоих серверов (`read_graph`, `read_text_file`) → `tool.called`, Run `completed`;
- скрытые/неизвестные Tool (`delete_entities`, `write_file`) не показываются модели, не исполняются, модель получает структурированный отказ `{tool, code, message, next_action}`, аудит получает `policy.denied`;
- аргументы write с `\u0000` санитизируются перед записью в `jsonb` (HITL payload);
- `GET /runs/{id}/audit` и `runtime audit <run_id>` возвращают одинаковую упорядоченную цепочку;
- роль приложения `POSTGRES_APP_USER` не может `UPDATE`/`DELETE` `audit_events` (проверка через `psql` внутри контейнера `postgres`).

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

Миграции лежат в `migrations/`, настройки — в `alembic.ini`; для миграций URL БД собирается из admin-переменных `POSTGRES_USER`/`POSTGRES_PASSWORD` (напрямую или из `.env`), а runtime-движок использует restricted-роль `POSTGRES_APP_USER`/`POSTGRES_APP_PASSWORD`. В контейнере `alembic upgrade head` выполняется в `resources/agent-runtime/entrypoint.sh` до старта uvicorn.

- `0001_create_runs` — таблица `runs` (S1);
- `0002_policy_audit_hitl` — таблицы `hitl_requests` (уникальность `(run_id, kind, tool_call_id)`) и `audit_events`, колонка `runs.conversation` (JSONB для `Conversation` Pydantic AI на паузе S4), создание/обновление restricted-роли приложения и выдача ей прав: `SELECT/INSERT/UPDATE/DELETE` на `runs`/`hitl_requests`, только `SELECT/INSERT` на `audit_events` (`UPDATE/DELETE/TRUNCATE` отозваны), default privileges для будущих таблиц/последовательностей.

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
alembic.ini / migrations/        # миграции Alembic (0001_create_runs, 0002_policy_audit_hitl)
config/tools.yaml                # реестр инструментов: deny-by-default, risk tier, policy, verifier
notes/                           # 6 демо-заметок (книги, путешествия, рецепты, …)
resources/
  agent-runtime/Dockerfile       # python:3.12-slim + uv, non-root, entrypoint.sh
  postgres/Dockerfile            # postgres:18-alpine + init/
  mcp-filesystem/Dockerfile      # node:24-alpine + pinned server-filesystem, non-root
  mcp-memory/Dockerfile          # node:24-alpine + pinned server-memory, non-root, /data volume
src/agent_runtime/
  domain/                        # чистые правила и типы: reports, runs, tools (PolicyEngine), audit, hitl, json
  application/                   # порты (Protocol), RunService, RunWorker, ToolGate, AuditService, HitlService, readiness
  infrastructure/                # адаптеры: Postgres (runs/hitl/audit), Pydantic AI/DeepSeek, MCP+ToolGate toolset, config, YAML
  api/                           # FastAPI-приложение и схемы
  composition.py                 # composition root
  cli.py                         # тонкий HTTP-клиент (`runtime health|run|status|audit|inbox`)
tests/unit/ tests/e2e/ tests/llm/ # поведенческие тесты; tests/support — fakes и LLM stub
scripts/check.ps1                # единый гейт качества
docs/                            # план, ADR, критика
```

## Статус слайсов

- [x] **S0. Каркас и Docker** — живой стенд, `/health`, `/ready`, Alembic, гейты качества, README.
- [x] **S1. Базовый runtime** — Pydantic AI + DeepSeek + `mcp-filesystem` (read-only), `NotesReport`, `runs`, `POST /runs` / `GET /runs/{id}`, фоновый воркер, CLI `run`/`status`, e2e со scripted stub.
- [x] **S2. Policy, risk tiers, audit, `mcp-memory`** — реестр с risk tier/policy/verifier, `PolicyEngine` + `ToolGate`, deny-by-default и структурированный отказ, append-only `audit_events` (restricted app role), `hitl_requests` + pending Approval без исполнения write, `mcp-memory` в compose `s2`, `GET /runs/{id}/audit`, `GET /hitl?status=pending`, CLI `audit`/`inbox`, e2e на реальном стеке.
- [ ] S3. Ledger: идемпотентность, Lease, read-after-crash.
- [ ] S4. Durable HITL.
- [ ] S5. Наблюдаемость, бюджеты, гигиена.
