# Гайд: как запустить и проверить Agent Runtime (S0–S2)

Практическое руководство по текущему состоянию проекта. Подробные детали и таблица переменных — в [README.md](README.md), план — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), решения — в [docs/adr/](docs/adr/).

## Что уже работает

| Слайс | Возможности |
|---|---|
| **S0** | Docker-стенд: `agent-runtime` (FastAPI + CLI) и `postgres`; `/health`, `/ready`; Alembic-миграции; гейты качества. |
| **S1** | Run по HTTP API/CLI: `POST /runs` → фоновая обработка моделью → `GET /runs/{id}`; чтение демо-заметок через `mcp-filesystem` (read-only); типизированный `NotesReport`; повторный `idempotency_key` возвращает тот же Run. |
| **S2** | Реестр инструментов `config/tools.yaml` (deny-by-default), `PolicyEngine` + `ToolGate`, структурированный отказ для скрытых/запрещённых Tool, `mcp-memory` (чтение разрешено, write требует Approval), pending HITL-очередь, append-only `audit_events` под restricted-ролью Postgres, `GET /runs/{id}/audit`, `GET /hitl?status=pending`, CLI `audit`/`inbox`. |

Важно понимать границы текущего состояния:

- Write-вызовы `mcp-memory` (`create_entities`, `add_observations`) **не исполняются**: Run останавливается в `waiting_hitl`, создаётся pending Approval. Одобрение/отклонение и resume Run появятся в S4.
- Ledger/Lease/read-after-crash — S3; бюджеты, отмена, Langfuse и мини-eval — S5.
- Живой DeepSeek требует `LLM_API_KEY`. Без ключа стенд запускается, но Run завершится `failed` с `llm_not_configured`; для проверки без ключа есть scripted LLM stub и e2e-тесты.

## 1. Предусловия

- Docker Desktop запущен (Docker 29+, Compose v5+).
- Для локальных гейтов и CLI: `uv` и Python 3.12.
- Для живого сценария: ключ DeepSeek в `.env`.

## 2. Настройка `.env`

```powershell
Copy-Item .env.example .env
```

Откройте `.env` и задайте свои значения:

```dotenv
POSTGRES_PASSWORD=change-me
POSTGRES_APP_PASSWORD=change-me-app

LLM_BASE_URL=https://api.deepseek.com
LLM_API_KEY=<ваш ключ DeepSeek>
LLM_MODEL=deepseek-flash

MCP_FILESYSTEM_URL=http://mcp-filesystem:3001/mcp
MCP_MEMORY_URL=http://mcp-memory:3001/mcp
```

Пояснения:

- `POSTGRES_USER` — admin/owner для init и Alembic; `POSTGRES_APP_USER` — restricted-роль, под которой работает runtime. На `audit_events` у неё только `SELECT`/`INSERT`.
- `MCP_MEMORY_URL` должен быть **пустым** для профилей `s0`/`s1` (там нет контейнера `mcp-memory`) и равен `http://mcp-memory:3001/mcp` для `s2+`.
- `deepseek-chat` — устаревший legacy-алиас, по умолчанию используется `deepseek-flash` (см. ADR 0004).
- Переменные окружения оболочки имеют приоритет над `.env` при подстановке в compose.

## 3. Запуск стенда S2

```powershell
docker compose --profile s2 up -d --build --wait
docker compose --profile s2 ps
```

Должны быть healthy четыре сервиса: `postgres`, `mcp-filesystem`, `mcp-memory`, `agent-runtime`.

Проверка готовности:

```powershell
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
uv run runtime health
```

Ожидаемый `/ready`:

```json
{"status":"ready","checks":{"database":"ok","mcp":"ok","mcp_memory":"ok"}}
```

На хост опубликован только loopback-порт API `127.0.0.1:8000`; Postgres и MCP-серверы доступны только внутри docker-сети.

## 4. Сценарий A — живой DeepSeek

### 4.1. Чтение заметок и отчёт `NotesReport`

```powershell
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --key demo-notes-1
uv run runtime status <run_id>
```

Команда `runtime run` печатает `run_id` и начальный статус `queued`, затем воркер выполняет Run. В `status` смотрите:

- `status`: `queued` → `running` → `completed` (или `failed` с `error`);
- `output`: `summary`, `entities`, `observations`, `sources` (файл + цитата);
- `usage`: `steps`, `input_tokens`, `output_tokens`, `started_at`.

Проверка идемпотентности отправки:

```powershell
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --key demo-notes-1
```

Повторный `POST /runs` с тем же `idempotency_key` вернёт `200` и тот же `run_id`, второй Run не создаётся.

Audit-цепочка чтения:

```powershell
uv run runtime audit <run_id>
```

В ней будут `run.created` и `tool.called` для реальных вызовов `mcp-filesystem`.

### 4.2. Попытка записи в граф знаний → Approval

```powershell
uv run runtime run "Прочитай заметки в /data, собери сущности о книгах и сохрани их в граф знаний" --key demo-write-1
uv run runtime status <run_id>
```

Ожидаемо Run перейдёт в `waiting_hitl`. Проверьте очередь HITL:

```powershell
uv run runtime inbox
```

В ней будет pending-запрос:

- `kind`: `approval`;
- `tool_name`: `create_entities` или `add_observations`;
- `payload.args`: аргументы, которые модель хочет записать;
- `expires_at`: TTL 24 часа.

Проверьте, что запись **не** произошла:

```powershell
docker compose --profile s2 exec -T mcp-memory sh -c "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi"
```

Должно быть `MISSING` или `0`. В аудите Run должны быть `run.created`, `policy.approval_required`, `hitl.requested`:

```powershell
uv run runtime audit <run_id>
```

Сейчас этот Run так и останется в `waiting_hitl` — resume после Approval появится в S4.

### 4.3. Чтение графа знаний

Пока граф пуст, но read-инструменты разрешены. Задача вида «прочитай граф знаний» приведёт к вызову `read_graph`/`search_nodes`/`open_nodes`, Run завершится `completed`, а в аудите появится `tool.called`.

### 4.4. Запрещённые инструменты

Модель видит только разрешённые `config/tools.yaml` инструменты. Удаление/изменение сущностей (`delete_entities`, `delete_observations`, …) и запись файлов (`write_file`, `edit_file`, …) скрыты. Даже если модель назовёт скрытый Tool, MCP не вызывается: модель получает структурированный отказ `{tool, code, message, next_action}`, а в аудит пишется `policy.denied`.

## 5. Сценарий B — без ключа DeepSeek (scripted stub)

В репозитории есть OpenAI-совместимый stub, который воспроизводит детерминированные ответы и tool calls. Он реагирует на маркеры в тексте задачи:

- обычный текст — чтение заметок и `NotesReport`;
- `S2_WRITE_APPROVAL` — `search_nodes` + `create_entities` → `waiting_hitl`;
- `S2_READ` — `read_graph` + `read_text_file` → `completed`;
- `S2_DENIED` — попытка вызвать `delete_entities` и `write_file` → структурированный отказ;
- `S2_NUL_WRITE` — write с `\u0000` в аргументах → проверка санитизации;
- `FORCE_TEXT` — свободный текст вместо `NotesReport` → `failed`/`invalid_output`.

### 5.1. Автоматический e2e-прогон

Терминал 1 — поднять stub:

```powershell
uv run python -m tests.support.llm_stub --port 18089
```

Терминал 2 — поднять стенд, указав контейнеру адрес stub на хосте:

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_MEMORY_URL = "http://mcp-memory:3001/mcp"
docker compose --profile s2 up -d --build --wait
uv run pytest -m e2e
```

Если stub не запускать вручную, e2e-тесты сами поднимают его внутри pytest на порту `18089` (тогда отдельный процесс stub не нужен). Второй вариант предпочтительнее:

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_MEMORY_URL = "http://mcp-memory:3001/mcp"
docker compose --profile s2 up -d --build --wait
uv run pytest -m e2e
```

### 5.2. Ручной прогон со stub

Запустите stub в отдельном терминале (`uv run python -m tests.support.llm_stub --port 18089`), затем:

```powershell
uv run runtime run "S2_WRITE_APPROVAL: save Dune to memory" --key stub-write-1
uv run runtime status <run_id>
uv run runtime inbox
uv run runtime audit <run_id>

uv run runtime run "S2_READ: read graph and notes" --key stub-read-1
uv run runtime status <run_id>

uv run runtime run "S2_DENIED: try forbidden tools" --key stub-denied-1
uv run runtime status <run_id>
uv run runtime audit <run_id>
```

Для возврата к живому DeepSeek уберите временные `LLM_*` из окружения оболочки и пересоздайте `agent-runtime`:

```powershell
Remove-Item Env:LLM_BASE_URL, Env:LLM_API_KEY
docker compose --profile s2 up -d --force-recreate agent-runtime
```

## 6. Проверка append-only аудита

Попытка `UPDATE`/`DELETE` от роли приложения должна завершиться `permission denied`:

```powershell
docker compose --profile s2 exec -T postgres sh -c 'PGPASSWORD=$POSTGRES_APP_PASSWORD psql -U $POSTGRES_APP_USER -d $POSTGRES_DB -c "DELETE FROM audit_events;"'
```

Ожидаемо:

```text
ERROR:  permission denied for table audit_events
```

`SELECT` и `INSERT` для этой роли разрешены — именно так runtime пишет аудит.

## 7. Реестр инструментов и Policy

Файл `config/tools.yaml` — единственный источник правды для Tool:

- `risk_tier`: `read_only | idempotent_write | non_idempotent_write | human_only`;
- `policy`: `allow | deny | require_approval | human_only`;
- `verify`: верификатор для write (объявлен, начнёт использоваться в S3).

Правила:

- Tool вне реестра → `deny` (deny-by-default) и модели не показывается.
- `allow` → показывается и исполняется, аудит `tool.called`.
- `require_approval` → показывается, но вызов создаёт pending HITL, Run → `waiting_hitl`, MCP не вызывается.
- `deny` / `human_only` → не показывается и не исполняется; попытка вызывает структурированный отказ и `policy.denied`.

После правки `config/tools.yaml` пересоберите образ runtime (файл копируется в образ при сборке):

```powershell
docker compose --profile s2 up -d --build --wait
```

## 8. API и CLI — шпаргалка

### HTTP API (`http://127.0.0.1:8000`)

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/health` | liveness |
| `GET` | `/ready` | готовность Postgres + настроенных MCP (`503` если что-то недоступно) |
| `POST` | `/runs` `{task, idempotency_key}` | создать Task/Run: `202` новый, `200` повторный ключ |
| `GET` | `/runs/{run_id}` | статус, `output`, `usage`, `error` |
| `GET` | `/runs/{run_id}/audit` | упорядоченная цепочка Audit event Run |
| `GET` | `/hitl?status=pending` | очередь HITL-запросов |

Пример через `curl.exe`:

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/runs -H "Content-Type: application/json" `
  -d '{"task":"S2_WRITE_APPROVAL: save Dune to memory","idempotency_key":"curl-demo-1"}'
curl.exe -s http://127.0.0.1:8000/runs/<run_id>
curl.exe -s http://127.0.0.1:8000/hitl?status=pending
curl.exe -s http://127.0.0.1:8000/runs/<run_id>/audit
```

### CLI

CLI — тонкий HTTP-клиент (можно запускать на хосте через `uv run runtime ...` или внутри контейнера `docker compose exec agent-runtime runtime ...`). Базовый URL задаётся `--url` или `AGENT_RUNTIME_URL`.

| Команда | Действие |
|---|---|
| `runtime health` | проверить `/health` и `/ready` |
| `runtime run "<текст>" [--key <key>]` | отправить Task и напечатать `run_id`/`status` |
| `runtime status <run_id>` | показать JSON Run |
| `runtime audit <run_id>` | показать цепочку Audit event |
| `runtime inbox` | показать pending HITL-очередь |

## 9. Гейты качества и тесты

```powershell
uv sync
.\scripts\check.ps1
```

Или по отдельности:

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest                 # 115 unit-тестов по умолчанию, без сети/DeepSeek/Docker
uv run pytest -m e2e          # 13 e2e-тестов против поднятого s2-стенда (со stub)
uv run pytest -m llm          # живой DeepSeek; пропускается без LLM_API_KEY
```

E2E-набор проверяет S0, S1 и S2: readiness, `NotesReport`, идемпотентность, allowlist инструментов, write → `waiting_hitl`, пустой `memory.jsonl`, pending HITL, структурированный отказ, NUL-санитизацию, audit-цепочку и запрет `UPDATE`/`DELETE` для роли приложения.

## 10. Остановка и сброс

```powershell
# Остановить, сохранив данные (pgdata и memory-data)
docker compose --profile s2 down

# Полный сброс: удалить контейнеры, сети и тома pgdata/memory-data
docker compose --profile s2 down -v
```

## 11. Куда смотреть дальше

- Архитектура и принципы: [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md), [docs/adr/](docs/adr/).
- Решения S1/S2: [ADR 0004](docs/adr/0004-pydantic-ai-v2-toolset-and-deepseek-model.md), [ADR 0005](docs/adr/0005-policy-toolgate-and-append-only-audit.md).
- Следующие слайсы: S3 Ledger/Lease/read-after-crash, S4 durable HITL (approve/reject/answer/confirm, verification), S5 бюджеты/отмена/Langfuse/README и мини-eval.
