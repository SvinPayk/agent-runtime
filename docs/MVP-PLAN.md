# План реализации MVP «Agent Runtime»

Версия: 1.0 (согласовано в обсуждении 27.12.2026)
Основание: [CRITIQUE.md](CRITIQUE.md), термины — [GLOSSARY.md](../GLOSSARY.md), принципы кода — [PRINCIPLES.md](../PRINCIPLES.md), решения — `docs/adr/`.

## 1. Цель

Локальный стенд на личном ПК, чтобы на практике освоить стек (Python 3.12, Pydantic AI, DeepSeek, MCP, Postgres, SQLAlchemy/Alembic, FastAPI, Docker Compose, OTel → Langfuse) и собрать с нуля ядро governance-механик: политика инструментов, ledger идемпотентности, durable HITL, аудит, бюджеты.

Строим с нуля: без OpenCode и без кода из прежних проектов. Всё поднимаем сами в Docker; каждый docker-ресурс — отдельная папка с Dockerfile.

### Definition of Done (MVP)

Один сценарий проходит end-to-end на локальном Docker:

1. Клиент отправляет Task (текст + idempotency key) → Run создан.
2. Рантайм через `mcp-filesystem` читает заметки из `/notes`.
3. DeepSeek формирует сущности/наблюдения и предлагает запись в `mcp-memory` (`create_entities` / `add_observations`); write-инструмент требует Approval.
4. Run уходит в `waiting_hitl`; контейнер рантайма можно убить и поднять — ожидание не теряется.
5. Человек одобряет через API/CLI → Run возобновляется → ToolGate выдаёт Ledger Lease → вызов MCP → запись → read-back → receipt.
6. Повторный вызов/повторная доставка с тем же ключом не создают дубль (replay из Ledger).
7. После падения между побочным эффектом и `completed` повторный запуск делает read-after-crash и не повторяет запись; при «неизвестно» — эскалация человеку.
8. Post-action verification подтверждается человеком → Run `completed`.
9. В Postgres есть `audit_events` по всем шагам; в Langfuse Cloud виден трейс Run (или трейсинг выключен флагом и остаются только логи); бюджет (шаги/токены/wall-clock) останавливает Run при превышении.
10. Стенд поднимается с нуля по README после заполнения `.env`; `ruff`, `pyright`, `pytest` зелёные.

## 2. Границы

**Входит:** цикл агента на Pydantic AI с типизированным финальным отчётом; MCP-клиент (Streamable HTTP) с allowlist deny-by-default и risk tier; Ledger с бизнес-ключом, Lease и read-after-crash; durable HITL (Approval, input-required, post-action verification); `audit_events` (+ запись прав на UPDATE/DELETE); бюджеты; трейсы в Langfuse Cloud (опционально выключаемые); FastAPI + CLI; Postgres; два MCP-сервера (`filesystem`, `memory`).

**Не входит (осознанно, post-MVP):** Temporal; Keycloak / OAuth / mTLS / Token Exchange; Kubernetes; A2A-делегирование; RLS и мультитенантность; Nacos и любой внешний реестр (реестр инструментов — `config/tools.yaml` в git); stage gates L1–L3 (в S5 только мини-eval-смоук); веб-UI; Phoenix; SQLite; self-hosted Langfuse; реальные сетевые устройства; параллельные воркеры и горизонтальное масштабирование.

## 3. Стек

| Слой | Выбор | Примечание |
|---|---|---|
| Язык, зависимости | Python 3.12, `uv` | `src`-layout, `uv.lock` в git |
| Агентский фреймворк | Pydantic AI | typed output, toolsets, `MCPServerStreamableHTTP`, `requires_approval` / `DeferredToolRequests` / `DeferredToolResults`, OTel-инструментация |
| LLM | DeepSeek, `deepseek-chat` | OpenAI-совместимый endpoint: `LLM_BASE_URL=https://api.deepseek.com`, `LLM_API_KEY`, `LLM_MODEL` |
| API | FastAPI + uvicorn | только `127.0.0.1` на хосте |
| CLI | Typer + httpx + rich | отдельный тонкий клиент к API, не in-process |
| БД | Postgres 18 (alpine) в Docker | SQLAlchemy 2 async + asyncpg; Alembic; критичный SQL Ledger — явными запросами |
| Конфиг | pydantic-settings + `.env`, `config/tools.yaml` | секреты только в `.env` (gitignored) |
| Логи | structlog, JSON | с `run_id`, без секретов |
| Трейсинг | OTel SDK → OTLP/HTTP → Langfuse Cloud | env-конфиг, можно выключить; содержимое трейсов — по флагу |
| Тесты | pytest, pytest-asyncio; fakes | реальные DeepSeek/Langfuse — только под маркерами `llm` / `tracing` |
| Качество | ruff (lint + format), pyright strict, pre-commit | гейты до коммита |
| MCP-серверы | `@modelcontextprotocol/server-filesystem`, `@modelcontextprotocol/server-memory` | официальные reference-серверы (открытые, бесплатные), Streamable HTTP нативно; точные версии пинуем в Dockerfile на S1 |

## 4. Архитектура

```text
  CLI / curl
      │ HTTP (127.0.0.1:8000)
      ▼
┌───────────────────────────── agent-runtime ─────────────────────────────┐
│  api/ (FastAPI)                                                          │
│  application/: RunService · RunWorker · ToolGate · PolicyEngine ·        │
│                LedgerService · HitlService · AuditService · BudgetGuard  │
│  domain/: модели, enum'ы, чистая логика (ключи, политика, переходы)      │
│  infrastructure/: Postgres-репозитории · MCP-обёртка (Pydantic AI) ·     │
│                   DeepSeek-провайдер · OTel → Langfuse · config          │
└───────┬───────────────────────┬───────────────────────────┬─────────────┘
        │ SQL                   │ Streamable HTTP           │ HTTPS
        ▼                       ▼                           ▼
┌──────────────┐   ┌──────────────────────────┐   ┌──────────────────┐
│  Postgres    │   │ mcp-filesystem (read)    │   │ DeepSeek API     │
│  runs        │   │   ./notes → /data (ro)   │   └──────────────────┘
│  hitl_…      │   ├──────────────────────────┤   ┌──────────────────┐
│  tool_ledger │   │ mcp-memory (write)       │   │ Langfuse Cloud   │
│  audit_events│   │   volume memory-data     │   │ (OTLP, опц.)     │
└──────────────┘   └──────────────────────────┘   └──────────────────┘
```

**Модули (ports & adapters):**

- `domain/` — `RunStatus`, `HitlKind`, `RiskTier`, `PolicyDecision`, `LedgerStatus`, `IdempotencyKey`; чистые функции: `canonical_json`, `compute_idempotency_key`, правила политики, проверка бюджета, переходы статусов. Без импортов `pydantic_ai`, `sqlalchemy`, `fastapi`.
- `application/` — порты (`Protocol`): `RunRepository`, `HitlRepository`, `LedgerRepository`, `AuditRepository`, `ToolInvoker`, `ModelRunner`, `Clock`, `IdGenerator`; сервисы: `RunService`, `RunWorker`, `ToolGate`, `PolicyEngine`, `LedgerService`, `HitlService`, `AuditService`, `BudgetGuard`, `Verifiers`.
- `infrastructure/` — реализации портов: Postgres-репозитории, MCP-обёртка над тулсетом Pydantic AI (перехватывает вызов инструмента до фактического вызова), провайдер DeepSeek, OTel-экспорт, `config.py`.
- `api/` — FastAPI-роуты, схемы, обработчики ошибок.
- `cli.py` — Typer-клиент к API.

**Поток write-вызова:** `policy (allow / deny / require_approval / human_only)` → при `require_approval`: Pydantic AI deferred tool → `DeferredToolRequests` сохраняется, Run `waiting_hitl` → человек решает → resume через `DeferredToolResults` → `ToolGate`: `LedgerService.claim` → вызов MCP → `complete/fail` → для `non_idempotent_write` — read-back верификатором и HITL `verification` (receipt) → `completed`.

**Воркер:** один фоновый asyncio-воркер внутри процесса `agent-runtime` (MVP — одна реплика). Поллит `runs` в статусе `queued` и `waiting_hitl`, у которых появились решённые HITL-запросы; в ожидании HITL не держит Run в памяти.

## 5. Docker-ресурсы

Правило: каждый ресурс — папка `resources/<name>/` со своим `Dockerfile`; корневой `compose.yml` собирает `build: ./resources/<name>`; запуск — профилями `s0…s5` (`docker compose --profile s3 up -d --wait`).

| Ресурс | Dockerfile | Назначение | Порты / тома | Профили |
|---|---|---|---|---|
| `agent-runtime` | `FROM python:3.12-slim` + `uv`, non-root | FastAPI + воркер + CLI (внутри образа) | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000` | s0–s5 |
| `postgres` | `FROM postgres:18-alpine` + `init/` | состояние рантайма | без публикации на хост; volume `pgdata` | s0–s5 |
| `mcp-filesystem` | `FROM node:24-alpine` + pinned npm-пакет | read-only доступ к заметкам по Streamable HTTP | internal `expose: 3001`; `./notes:/data:ro` | s1–s5 |
| `mcp-memory` | `FROM node:24-alpine` + pinned npm-пакет | граф знаний (запись по approval) | internal `expose: 3001`; volume `memory-data:/data` | s2–s5 |

Общие правила compose (уроки из практики Docker): точные теги/версии (никаких `latest`), healthcheck + `depends_on: condition: service_healthy`, `restart: unless-stopped`, `cap_drop: [ALL]`, `security_opt: no-new-privileges:true`, non-root пользователь, `stop_grace_period`, обязательные переменные через `${VAR:?set in .env}`, named volume на мажорную версию Postgres.

```text
mvp2026/
├── compose.yml
├── .env.example            # имена переменных; .env — gitignored
├── pyproject.toml / uv.lock
├── alembic.ini / migrations/
├── config/tools.yaml       # реестр инструментов: risk tier, policy, verify
├── notes/                  # 5–6 демо-заметок (книги, путешествия, рецепты)
├── resources/
│   ├── agent-runtime/Dockerfile
│   ├── postgres/{Dockerfile, init/}
│   ├── mcp-filesystem/Dockerfile
│   └── mcp-memory/Dockerfile
├── src/agent_runtime/{domain,application,infrastructure,api,cli.py}
├── tests/{unit,integration,e2e}/
├── scripts/check.ps1
├── docs/{CRITIQUE.md,MVP-PLAN.md,adr/}
├── GLOSSARY.md / PRINCIPLES.md / README.md
```

## 6. Данные (Postgres)

```sql
CREATE TABLE runs (
  id uuid PRIMARY KEY,
  task_id text NOT NULL,                       -- бизнес-ключ задачи (idempotency key отправки)
  input text NOT NULL,
  status text NOT NULL,                        -- queued|running|waiting_hitl|completed|failed|budget_exceeded|cancelled
  output jsonb,
  error jsonb,
  message_history jsonb NOT NULL DEFAULT '[]', -- история сообщений Pydantic AI (ModelMessage[])
  budget jsonb NOT NULL,                       -- {max_steps, max_tokens, max_wall_clock_s}
  usage jsonb NOT NULL DEFAULT '{}',           -- {steps, input_tokens, output_tokens, started_at}
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE UNIQUE INDEX runs_task_id_uidx ON runs(task_id);

CREATE TABLE hitl_requests (
  id uuid PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES runs(id),
  kind text NOT NULL,                          -- approval | input | verification
  tool_call_id text,
  tool_name text,
  payload jsonb NOT NULL,                      -- args / question / receipt
  status text NOT NULL DEFAULT 'pending',      -- pending | resolved | expired
  response jsonb,                              -- {approved,comment} | {text} | {confirmed,comment}
  decided_by text,
  expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz,
  UNIQUE (run_id, kind, tool_call_id)
);

CREATE TABLE tool_ledger (
  idempotency_key text PRIMARY KEY,            -- sha256(canonical_json({task_id, tool_name, args}))
  run_id uuid NOT NULL REFERENCES runs(id),
  task_id text NOT NULL,
  tool_name text NOT NULL,
  args_hash text NOT NULL,
  status text NOT NULL,                        -- claimed | completed | failed | uncertain
  owner_id text,                               -- владелец Lease
  attempt integer NOT NULL DEFAULT 1,
  lease_expires_at timestamptz,
  result jsonb,
  error jsonb,
  claimed_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz
);

CREATE TABLE audit_events (
  id bigserial PRIMARY KEY,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  run_id uuid,
  task_id text,
  event_type text NOT NULL,                    -- run.created, policy.denied, hitl.requested, ledger.claimed, … 
  actor text NOT NULL,                         -- user | runtime | model | tool name
  tool_name text,
  hitl_request_id uuid,
  payload jsonb NOT NULL DEFAULT '{}'
);
```

`audit_events` — append-only: роль приложения имеет только `INSERT, SELECT` (отзыв `UPDATE, DELETE`), проверяется интеграционным тестом. `\u0000` санитизируется до записи в `jsonb`.

## 7. API и CLI

| Метод и путь | Назначение |
|---|---|
| `POST /runs` `{task, idempotency_key}` | создать Run (202); повторный ключ → тот же Run (200) |
| `GET /runs/{run_id}` | статус, output, usage, открытые HITL, ошибка |
| `POST /runs/{run_id}/cancel` | отмена (S5) |
| `GET /runs/{run_id}/audit` | цепочка `audit_events` по Run (S5) |
| `GET /hitl?status=pending` | очередь решений человека |
| `POST /hitl/{id}/resolve` | `{"approved": bool, "comment"}` / `{"text"}` / `{"confirmed": bool, "comment"}`; 409 если уже решён/истёк |
| `GET /health`, `GET /ready` | liveness; readiness = Postgres + MCP |

CLI: `runtime run "<текст>" [--key …]`, `runtime status <run_id>`, `runtime inbox`, `runtime approve|reject <hitl_id>`, `runtime answer <hitl_id> "<текст>"`, `runtime confirm <hitl_id>`, `runtime audit <run_id>`, `runtime cancel <run_id>`.

## 8. Слайсы

Каждый слайс заканчивается зелёной приёмкой и коммитом. Следующий не начинается, пока не принят предыдущий.

### S0. Каркас и Docker — «пустой, но живой стенд»

- `git init`, `.gitignore` (`.env`, `.venv`, кэши), `.env.example`, `pyproject.toml`, `uv`, `ruff`, `pyright`, `pytest`, `pre-commit`, `scripts/check.ps1`.
- `resources/agent-runtime/Dockerfile` (python:3.12-slim + uv, non-root), FastAPI `/health` и `/ready` (`SELECT 1`).
- `resources/postgres/Dockerfile` (`FROM postgres:18-alpine` + init-скрипт роли/БД), volume `pgdata`.
- `compose.yml` с профилем `s0`; скелет пакетов `domain/application/infrastructure/api`, `config.py` (pydantic-settings), `composition.py`.

**Приёмка:** `docker compose --profile s0 up -d --wait` → `/health` и `/ready` отвечают 200 на `127.0.0.1:8000`; Postgres с хоста недоступен; `ruff`, `pyright`, `pytest` зелёные.

### S1. Базовый runtime: Pydantic AI + DeepSeek + read-MCP (M1)

- Pydantic AI: провайдер DeepSeek (`deepseek-chat`), типизированный `output_type = NotesReport` (`summary`, `entities`, `observations`, `sources` с файлом и цитатой).
- `resources/mcp-filesystem/Dockerfile`: `node:24-alpine`, пин `@modelcontextprotocol/server-filesystem`, Streamable HTTP (`HOST=0.0.0.0`, `PORT=3001`), `./notes:/data:ro`; 5–6 демо-заметок (не телеком).
- MCP-клиент Pydantic AI `MCPServerStreamableHTTP`; `config/tools.yaml` с allowlist только read-инструментов filesystem.
- Таблица `runs` (Alembic), `RunService.submit/get`, `RunWorker`: берёт `queued`, запускает `agent.run`, сохраняет историю/вывод/usage/статус.
- `POST /runs`, `GET /runs/{id}`, `/ready` проверяет MCP; CLI `runtime run`, `runtime status`.

**Приёмка:** реальный прогон DeepSeek: «Прочитай заметки в /notes и собери сущности и наблюдения про <тему>» → инструменты filesystem вызваны, `NotesReport` валиден, Run `completed`; повторный POST с тем же ключом возвращает тот же Run; e2e-тест на `FunctionModel` + реальные MCP-контейнеры без сети и без DeepSeek.

### S2. Policy, risk tiers, audit, `mcp-memory`

- `config/tools.yaml`: сервер, инструмент, `risk_tier` (`read_only | idempotent_write | non_idempotent_write | human_only`), `policy` (`allow | deny | require_approval | human_only`), `verify` (для write). Неизвестный инструмент → deny и модели не показывается.
- `PolicyEngine` (чистые функции) + `ToolGate` (обёртка над MCP-тулсетом): решение политики и аудит каждого вызова.
- `audit_events` + `AuditService`; отзыв UPDATE/DELETE у роли приложения.
- `resources/mcp-memory/Dockerfile`: `node:24-alpine`, пин `@modelcontextprotocol/server-memory`, `MEMORY_FILE_PATH=/data/memory.jsonl`, volume `memory-data`; read: `search_nodes`, `open_nodes`, `read_graph` — `allow`; write: `create_entities`, `add_observations` — `non_idempotent_write` + `require_approval`.
- В S2 при `require_approval` вызов не исполняется: создаётся `hitl_requests(pending)`, Run → `waiting_hitl` (resume появится в S4).

**Приёмка:** попытка write → в `memory.jsonl` ничего не записано, Run `waiting_hitl`, в аудите `policy.approval_required`; read-вызовы пишут `tool.called`; `UPDATE audit_events` от роли приложения падает; инструмент вне allowlist отклоняется.

### S3. Ledger: идемпотентность, Lease, read-after-crash

- `tool_ledger` + `LedgerService`: `canonical_json` (сортировка ключей, компактные разделители, UTF-8, запрет NaN/Infinity, экранирование NUL), `compute_idempotency_key(task_id, tool_name, args)` — **без `run_id`**.
- Claim: `INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING …`; `complete/fail` только владельцем Lease; перехват протухшего Lease атомарным `UPDATE … WHERE status='claimed' AND lease_expires_at < now() RETURNING …`; heartbeat.
- Встраивание в `ToolGate` для write (в S3 живой сценарий write всё ещё за approval; ledger-механика покрывается тестами через тестовую политику и фейковый MCP-инвокер).
- Replay: статус `completed` → вернуть сохранённый `result` без вызова MCP + audit `ledger.replayed`.
- Верификаторы (`Protocol WriteVerifier`, реализация для `memory.add_observations` через `open_nodes`): `applied | not_applied | unknown`. `applied` → `completed` с результатом read-back (без повтора); `not_applied` → повтор под тем же ключом (новый attempt, новый Lease); `unknown` → статус `uncertain` + эскалация человеку.

**Приёмка (integration, инъекция сбоев):**
1. повтор с тем же ключом → один вызов MCP, второй ответ из Ledger;
2. падение после side effect до `complete` → после истечения Lease второй воркер делает read-back, ставит `completed`, MCP повторно не вызывается (в `memory.jsonl` одна запись);
3. падение до вызова → `not_applied` → вызов выполняется;
4. неизвестное состояние → `uncertain`, Run ждёт человека;
5. юнит-тест: ключ не меняется при смене `run_id`.

### S4. Durable HITL: Approval, input-required, post-action verification

- `hitl_requests`, `HitlService`; история сообщений (`ModelMessagesTypeAdapter` → JSONB) и `DeferredToolRequests` сохраняются в `runs`; Run `waiting_hitl`, воркер освобождается.
- Возобновление: воркер забирает Run, у которого HITL-запрос решён, собирает `DeferredToolResults` и вызывает `agent.run(message_history=…, deferred_tool_results=…)`.
- **Approval:** write-инструменты помечаются `requires_approval`; `GET /hitl?status=pending`, `POST /hitl/{id}/resolve`; однократность через `UPDATE … WHERE status='pending' RETURNING …`, повтор → 409; TTL (`expires_at`, по умолчанию 24 ч) → `expired`, Run `failed`.
- **После approve:** ToolGate → Ledger claim → MCP → complete → для `non_idempotent_write` создаётся HITL `verification` с receipt (инструмент, аргументы, read-back) → Run `waiting_hitl` → `confirmed: true` → `completed`; `confirmed: false` → `failed` с причиной.
- **Отклонение:** `{"approved": false}` → в модель возвращается результат «отклонено человеком», Run завершается `completed` с отчётом об отказе.
- **Input-required:** встроенный инструмент рантайма `ask_human(question)` как external deferred tool; ответ — `POST /hitl/{id}/resolve {"text": …}` → resume.

**Приёмка (e2e в compose):**
1. Run доходит до approval → `docker kill agent-runtime` → `up -d` → заявка всё ещё `pending` → approve → Run доезжает, запись в память ровно одна, receipt подтверждён → `completed`;
2. reject → MCP не вызывался;
3. повторный approve → 409;
4. рестарт в `waiting_hitl` не создаёт дубль HITL-запроса;
5. input-required: вопрос → рестарт → ответ → Run продолжается.

### S5. Наблюдаемость, бюджеты, гигиена

- OTel-инструментация Pydantic AI → OTLP/HTTP → Langfuse Cloud (`LANGFUSE_HOST/api/public/otel/v1/traces`, Basic auth из ключей проекта, `LANGFUSE_TRACING_ENABLED`); атрибуты: `run.id`, `task.id`, `hitl.kind`, `tool.name`, `tool.risk_tier`, `ledger.replayed`. По умолчанию содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`), только метаданные/usage.
- Бюджеты: `UsageLimits` Pydantic AI (request_limit, tool_calls_limit, total_tokens_limit) + wall-clock deadline; при исчерпании → `budget_exceeded`, audit `budget.exceeded`.
- Структурные JSON-логи (structlog) с `run_id`; без секретов.
- Отмена Run, `GET /runs/{id}/audit`, graceful shutdown воркера.
- Мини-eval-смоук: `pytest -m llm` — 3–5 фиксированных задач на DeepSeek (ожидаемые инструменты + валидный отчёт).
- `README.md` (quickstart с нуля), актуализация `GLOSSARY.md` и ADR.

**Приёмка:** трейс Run виден в Langfuse (или трейсинг явно выключен); бюджет останавливает Run; `runtime audit <id>` показывает цепочку; в `memory.jsonl` нет дублей после всех e2e; после `docker compose down -v` стенд поднимается по README; гейты зелёные.

## 9. Тестирование и качество

- **Unit** (без Docker): ключи, `canonical_json`, политика, бюджет, переходы статусов, верификатор.
- **Integration** (Postgres из compose + фейковый `ToolInvoker` с инъекцией сбоев + `FunctionModel`): Ledger, HITL, audit-права.
- **E2E** (compose: рантайм + реальные MCP-контейнеры + scripted-модель; `pytest -m llm` — живой DeepSeek).
- Fakes: `FunctionModel` Pydantic AI, `FakeToolInvoker` (crash-after-effect, timeout), `FakeClock`.
- Контрактные тесты: векторы `canonical_json`/idempotency key, поведение верификатора, risk-tier правила.
- Гейты: `ruff check`, `ruff format --check`, `pyright`, `pytest` (pre-commit + `scripts/check.ps1`).

## 10. Риски и митигации

| Риск | Митигация |
|---|---|
| Качество tool calling DeepSeek | маленькие строгие инструменты, typed output, `pytest -m llm` как регрессия |
| На `C:` свободно ~6.3 ГБ, диск Docker Desktop там же | тонкие образы (slim/alpine, без лишних слоёв), регулярная чистка, при необходимости перенести disk image на `D:` (Settings → Resources → Advanced) |
| Langfuse Cloud — внешний получатель данных | `LANGFUSE_CAPTURE_CONTENT=false` по умолчанию (метаданные/usage), полное выключение флагом |
| Флаги/поведение MCP-серверов отличаются от README | пин версий в Dockerfile; smoke-тест discovery инструментов в S1; verifier — по фактическому поведению `memory` |
| Pydantic AI меняет API deferred tools | пин версии, контрактные тесты на паузу/резюм |
| Docker Desktop должен быть запущен | указано в README как prerequisite; стенд не зависит от старых контейнеров (Docker очищен) |

## 11. Допущения и открытые вопросы

- DeepSeek: официальный `https://api.deepseek.com`, модель `deepseek-chat`, ключ в `.env`; endpoint/модель конфигурируемы.
- Langfuse Cloud: проект и пара ключей (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST`); ключи в `.env`, не в git.
- Локальный git-репозиторий в `D:\OpencodeProjects\mvp2026`, без remote, коммит на слайс.
- Точные версии библиотек и MCP-пакетов фиксируются при реализации S0–S1 (`uv.lock`, Dockerfile).
- Post-MVP (не сейчас): self-hosted Langfuse после переноса Docker-диска на `D:`; `git` MCP как второй write; bearer-аутентификация на MCP; параллельные воркеры.

## 12. Порядок работы

1. Каждый слайс: тесты (red) → реализация → приёмка → обновление `GLOSSARY.md`/ADR → коммит.
2. Файлы в `mvp2026`: `CRITIQUE.md`, `MVP-PLAN.md`, `PRINCIPLES.md`, `GLOSSARY.md` — поддерживаются в актуальном состоянии по ходу.
3. Решения, меняющие архитектуру, фиксируются коротким ADR в `docs/adr/`.
