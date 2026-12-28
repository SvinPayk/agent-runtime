# Гайд: как запустить и проверить Agent Runtime (S0–S5)

Практическое руководство по текущему состоянию проекта. Подробные детали и таблица переменных — в [README.md](README.md), план — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), решения — в [docs/adr/](docs/adr/).

## Что уже работает

| Слайс | Возможности |
|---|---|
| **S0** | Docker-стенд: `agent-runtime` (FastAPI + CLI) и `postgres`; `/health`, `/ready`; Alembic-миграции; гейты качества. |
| **S1** | Run по HTTP API/CLI: `POST /runs` → фоновая обработка моделью → `GET /runs/{id}`; чтение демо-заметок через `mcp-filesystem` (read-only); валидированный JSON-результат (с S2.5a-3 — по JSON Schema из Agent Profile); повторный `idempotency_key` возвращает тот же Run. |
| **S2** | Реестр инструментов `config/tools.yaml` (deny-by-default), `PolicyEngine` + `ToolGate`, структурированный отказ для скрытых/запрещённых Tool, `mcp-memory` (чтение разрешено, write требует Approval), pending HITL-очередь, append-only `audit_events` под restricted-ролью Postgres, `GET /runs/{id}/audit`, `GET /hitl?status=pending`, CLI `audit`/`inbox`. |
| **S3a** | Ledger write-вызовов (`tool_ledger`, миграция `0006`): канонический JSON и типизированный `LedgerKey` без `run_id`, атомарные claim/Lease-takeover/heartbeat, owner-only complete/fail/mark_uncertain, периодический heartbeat во время вызова MCP, replay сохранённого результата с `ledger.replayed`, интеграция в ToolGate после Policy (MCP-backed write Tool), статусы `claimed/completed/failed/uncertain` (`failed` только для подтверждённых ошибок, неоднозначные — `uncertain`), audit events Ledger без сырых аргументов/результатов; runtime-owned `delegate_to_agent` и read-only Tool не оборачиваются. |
| **S3b** | Read-after-crash и `uncertain` (тикет #6): порт `WriteVerifier` (принимает `run_id`) с `applied | not_applied | unknown`, `McpWriteVerifier` для `memory.add_observations`/`create_entities` через `open_nodes` и общего контракта `{"found": bool}` (структурированный warning при сбое без аргументов/секретов, ограниченный таймаут read-вызова ~10 с), takeover просроченного Lease помечается `recovering` и до вызова MCP проверяет эффект под уже работающим heartbeat (applied → `completed` с read-back без повтора MCP; not_applied → вызов под новым `attempt`/Lease; unknown → `uncertain`), эскалация любого uncertain в pending HITL `kind=verification` (payload tool/args/reason/error_code/idempotency_key, TTL 24 ч, идемпотентность, audit `hitl.requested`) только после успешного `mark_uncertain` (конфликт Lease пробрасывается без HITL) и пауза Run в `waiting_hitl` через `LedgerUncertainError` → `AgentPausedOutcome` с маркером `ledger_uncertain`; `failed` не смешивается с `uncertain` и не повторяется. |
| **S4a** | Durable Approval (тикет #7): `POST /hitl/{id}/resolve` и CLI `approve`/`reject` с однократным атомарным решением (повтор/истечение → `409`), TTL 24 ч → `expired` + Run `failed`/`hitl_expired`, audit `hitl.resolved`/`hitl.expired` без аргументов; беседа (`runs.conversation` с `deferred_tool_requests`) и `message_history` в Postgres, воркер не держит ожидающий Run в памяти; `claim_next_resumable` и `PydanticAIAgentRunner.resume` через `ConversationTypeAdapter` + `DeferredToolResults`: approve идёт через ToolGate/Ledger (повторный resume → `ledger.replayed`), reject не вызывает MCP, модель получает «Отклонено человеком…» и Run завершается отчётом об отказе; рестарт в `waiting_hitl` не создаёт дубль HITL и не вызывает LLM. |
| **S4b** | Input-required и Post-action verification (тикет #8): runtime-Tool `ask_human(question)` (`CallDeferred(kind="question")`) → HITL `input` с вопросом, ответ `{"text": …}` через API и CLI `answer` возобновляет Run, ожидание переживает рестарт; после успешного `non_idempotent_write` (включая Ledger replay) создаётся идемпотентный HITL `verification` с receipt `{tool, args, read_back}`, Run `waiting_hitl` до решения: `confirmed: true` (CLI `confirm`) → `completed`, `confirmed: false` → `failed`/`verification_rejected` с причиной, повтор → `409`, TTL; рестарт в ожидании verification не дублирует HITL и не повторяет запись. |
| **S2.5a-1** | Локальный Nacos 3.3.1 как Docker-ресурс (профиль `s2.5`, свой Dockerfile, named volume `nacos-data`, healthcheck, non-root), порт чтения конфигурации в `application` и Nacos v3 адаптер в `infrastructure` (логин/`accessToken`, config, AI Prompt/Skill Registry), проверка `nacos` в `/ready`, явная ошибка `nacos_unavailable` для новых Runs при недоступном Nacos. |
| **S2.5a-2** | Prompt, Skill и Agent Profile управляются в Nacos (AI Prompt/Skill Registry + Config Center) без текстов инструкций в коде; итоговые инструкции Run собираются детерминированно (Prompt + Skills в объявленном порядке, подстановка переменных); Run хранит `agent_id` и снимок профиля/промпта/скиллов (версии/хэши/инструкции); `POST /runs` принимает опциональный `agent_id`, идемпотентность ограничена `(agent_id, task_id)`, `GET /runs/{id}` отдаёт `agent_id`; audit `run.created` содержит `agent_id` и сводку снимка без текстов и секретов. |
| **S2.5a-3** | Schema-driven JSON output: обязательная `output_schema` (JSON Schema draft 2020-12) в Agent Profile линтуется при загрузке (`output_schema_invalid` при ошибке), Pydantic AI динамически строит structured output по снимку схемы (`StructuredDict(validate=True)` + `jsonschema`), невалидный ответ модели возвращается ей на исправление, после retry — `failed`/`invalid_output` с сохранёнными usage/history/error; `output` в API и Postgres JSONB — произвольный валидированный JSON-объект; снимок хранит полную схему и её SHA-256, audit-сводка — только хэш. |
| **S2.5a-4** | Профильные Tool и модель: Agent Profile выбирает `mcp_servers` и/или `tools`, эффективные Tool — пересечение с git Policy (невыбранный/неизвестный скрыт и не исполняется, `deny`/`human_only`/`require_approval` не ослабляются); MCP-серверы и эндпоинты задаются реестром + `MCP_SERVERS` без захардкоженных имён в ядре; `model` (`name`/`thinking`/`temperature`) задаётся профилем с env-дефолтами, `LLM_BASE_URL`/`LLM_API_KEY` только в env, секреты в профиле отклоняются; снимок и audit `run.created` обогащены моделью, требуемыми серверами и решениями Policy по Tool; `/ready` проверяет `mcp_<server_id>` по выбору профиля контейнера. |
| **S2.5b-5** | Multi-agent Docker-раскладка: профиль `s2.5` поднимает один generic-образ как `agent-operator` (только он публикует loopback API), `agent-default` и `agent-minimal` во внутренней сети; контейнеры разделяют Postgres/Nacos/MCP, различаются `AGENT_ID`; воркер каждого забирает только `queued` Runs своего `agent_id`; `POST /runs` с `agent_id` маршрутизирует Run целевому контейнеру, идемпотентность ограничена `(agent_id, idempotency_key)`, `GET /runs/{id}` отдаёт `agent_id`; `/ready` каждого контейнера проверяет MCP-серверы его профиля; новый агент добавляется Agent Profile в Nacos + сервисом в compose без правки Python-кода. |
| **S2.5b-6** | A2A 1.0 сервер в каждом контейнере: Agent Card по `/.well-known/agent-card.json` и JSON-RPC endpoint на внутреннем порту `A2A_PORT=8001` (`A2A-Version: 1.0`, `SendMessage`/`GetTask`), порт не публикуется на хост; A2A SDK изолирован в `infrastructure/a2a` за портами `application` (`domain`/`application` не импортируют `a2a`); TaskStore хранит A2A-задачи в Postgres (`a2a_tasks`, миграция `0004`) и переживает рестарт контейнера; связь Task ↔ Run 1:1 (`taskId=run_id`), маппинг состояний и artifact `output` с валидированным JSON; идемпотентность `SendMessage` по `messageId`/metadata; write-вызов через A2A → `TASK_STATE_INPUT_REQUIRED` + `waiting_hitl` без вызова MCP; ADR 0008. |
| **S2.5b-6a** | Agent Card из Nacos Agent Registry: единственный источник описательных полей (`displayName`, `description`, `provider`, `iconUrl`, `documentationUrl`) и `A2A AgentSkill` — опубликованная запись `agentName=AGENT_ID`, `label=latest`, `protocol=a2a`; карточка читается заново на каждый запрос без кеша и снимка в Run, правки метаданных и новые online-версии применяются без рестарта; рантайм всегда сам задаёт `supportedInterfaces` (JSONRPC 1.0, внутренний URL), `capabilities` (`streaming=false`, `push_notifications=false`), `version`, `defaultInputModes`/`defaultOutputModes` и режимы A2A AgentSkill; ошибки `503` `agent_card_not_found`/`agent_card_invalid`/`nacos_unavailable` не ломают Runs и `/ready`; Agent Profile остаётся источником Prompt/Skills/`output_schema`/Tool/модели, его `name`/`description` на карточку не влияют; AgentSpecs Registry не используется; ADR 0009, GLOSSARY/GUIDE/README. |
| **S2.5b-7** | Coordinator Agent и A2A-делегирование: runtime-Tool `delegate_to_agent(agent_id, task, idempotency_key=None)` в `config/tools.yaml` (runtime-owned сервер `runtime`, включается только явным именем в Agent Profile `tools`, без MCP-эндпоинта/readiness), поиск цели в Nacos Agent Profiles (`agent_card_url` для внешнего агента или локальный URL по шаблону env `A2A_LOCAL_CARD_URL_TEMPLATE`, дефолт `http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`), вызов всегда по A2A `SendMessage` с детерминированным `messageId`/idempotency key из parent Run, target `agent_id` и ключа вызывающей стороны (`idempotency_key` или `ctx.tool_call_id`) и metadata `parent_run_id`; `runs.parent_run_id` (миграция `0005`) в API и audit, структурированные Tool-результаты/ошибки (`agent_not_found`, `a2a_unavailable`, `a2a_protocol_error`, `child_failed`, ...) без падения родителя; контейнер `agent-coordinator`; ADR 0010. |
| **S2.5b-8** | HITL при A2A-делегировании: дочерний write-вызов с `require_approval` → дочерний Run `waiting_hitl`, A2A Task `TASK_STATE_INPUT_REQUIRED`, один pending Approval с аргументами и TTL 24 часа, `memory.jsonl` пуст/не создан; родительский Run видит `input-required`/`waiting_hitl`, не завершается успешно и не обходит Approval (`delegate_to_agent` после аудита поднимает `DelegationHitlPendingError` → `AgentPausedOutcome` без второго хода модели → родитель `waiting_hitl` без родительского HITL); Approval решает человек (решение и resume ребёнка — S4a, родителя — S4b); повторные `SendMessage`/`POST /runs` идемпотентны, TaskStore/Run переживают рестарт; audit фиксирует делегирование, ожидание Approval и отсутствие write; ADR 0011. Финальная приёмка S2.5 (a+b) пройдена. |
| **S5a** | Бюджеты Run: `runs.budget`/`runs.usage`, лимиты шагов/токенов/wall-clock из env/API/CLI, детерминированный `budget_exceeded` + audit `budget.exceeded` + частичный `output`/`error`, live usage по ходу Run и сохранение лимитов после resume из HITL; ADR 0015. |
| **S5b** | Трейсинг Langfuse: OTel-спаны Pydantic AI и Runtime → OTLP/HTTP → Langfuse Cloud при `LANGFUSE_TRACING_ENABLED=true` и ключах; атрибуты `run.id`, `task.id`, `hitl.kind`, `tool.name`, `tool.risk_tier`, `ledger.replayed`; по умолчанию `LANGFUSE_CAPTURE_CONTENT=false` (только метаданные/usage); без ключей/с выключенным флагом no-op, ошибки экспорта не ломают Run; HITL `hitl.request`/`hitl.wait` и tool-спаны в одном трейсе; ADR 0016. |
| **S5c** | Отмена Run в любой момент (`POST /runs/{id}/cancel`, CLI `cancel`, A2A `CancelTask`): `queued/running/waiting_hitl` → `cancelled`, pending HITL закрываются (`cancelled`, поздний `resolve` → `409`), Lease Ledger освобождается для takeover/read-after-crash, audit `run.cancelled`, воркер прерывает текущий шаг и не перезаписывает `cancelled`; graceful shutdown воркера (текущая операция завершается или Run возвращается в `queued`/`waiting_hitl`, Lease освобождается/протухает); структурные JSON-логи с `run_id` без секретов/содержимого; мини-eval `pytest -m llm` (4 фиксированные задачи DeepSeek); воспроизведение с нуля по README на профиле `s5`; ADR 0017. |

Важно понимать границы текущего состояния:

- **Инструкций и промптов в production-коде нет**: `src/`, `config/`, `examples/` не содержат текстов инструкций, имени `notes_agent`, удалённого единого класса результата заметок и демо-сценария заметок; это проверяет тест-гард `tests/unit/test_no_instructions.py`. Демо-конфигурация заметок (Prompt `notes-base`, Skills `notes-reading`/`knowledge-graph`, Agent Profile `agent.profile.default` с `output_schema`) вводится в Nacos по шагам раздела 3.2. Без профиля/промпта/скилла/валидной схемы в Nacos новый Run не создаётся: возвращается структурированная ошибка `503`, fallback-инструкций и fallback-схемы нет.
- **Результат Run — произвольный JSON-объект по `output_schema` профиля**: ядро не знает про заметки; другой агент с другой схемой, Prompt/Skills, набором Tool и моделью добавляется только конфигурацией в Nacos. Профиль видит только выбранные им Tool из разрешённых `config/tools.yaml`; профиль без `mcp_servers`/`tools` не видит ни одного Tool. Имена MCP-серверов и их эндпоинты не захардкожены в ядре: серверы перечислены в `config/tools.yaml`, эндпоинты — в env `MCP_SERVERS`.
- **Multi-agent контейнеры (`s2.5`)**: каждый Agent Profile обслуживается своим Docker-контейнером из одного generic-образа (`AGENT_ID=operator|default|minimal|coordinator`), наружу на loopback опубликован API только у `agent-operator`; остальные агенты доступны только во внутренней сети. Воркер каждого контейнера выбирает из общей таблицы `runs` только строки своего `agent_id`; чужой Run останется `queued`, пока его контейнер не запущен.
- **Coordinator Agent (`s2.5b-7`)**: `agent-coordinator` — обычный контейнер того же образа с профилем `agent.profile.coordinator` (Prompt/Skills/`output_schema` в Nacos), который выбирает только runtime-Tool `delegate_to_agent` и не имеет доступа к MCP-инструментам других агентов. Делегирование всегда идёт по A2A HTTP (даже между локальными контейнерами), дочерний Run получает `parent_run_id` и `agent_id` цели, повторный вызов с тем же idempotency key переиспользует того же ребёнка (разные ключи создают разные дочерние Runs даже при одинаковом тексте задачи), а внешний A2A-агент регистрируется в Nacos через `agent_card_url` в Agent Profile. Связь parent/child видна в `GET /runs/{id}` и audit-цепочке; неизвестный агент/недоступный эндпоинт дают структурированную ошибку Tool без падения родительского Run. Подробности — раздел 3.3 и [ADR 0010](docs/adr/0010-coordinator-a2a-delegation.md).
- **HITL-делегирование (`s2.5b-8`)**: если делегированный ребёнок на write-вызове с `require_approval` уходит в `waiting_hitl`, его A2A Task становится `TASK_STATE_INPUT_REQUIRED`, создаётся pending Approval ребёнка, а родительский Run также переходит в `waiting_hitl` без успешного `output` и без собственного HITL-запроса. Модель родителя не получает Tool-result для финального ответа (второго хода модели нет); Approval ребёнка остаётся человеческим и решается через API/CLI (S4a: approve возобновляет ребёнка через Ledger, reject завершает его отчётом об отказе), а родительский Run с маркером `delegation_hitl` остаётся в `waiting_hitl` до отдельного resume родителя (вне тикета #8). Подробности — раздел 3.4 и [ADR 0011](docs/adr/0011-hitl-delegation-parent-pause.md).
- **A2A 1.0 сервер каждого агента**: Agent Card (из Nacos Agent Registry, с нормализацией структурных полей рантаймом) и JSON-RPC (`SendMessage`/`GetTask`/`CancelTask`) слушают внутренний порт `A2A_PORT=8001` в том же процессе, что и API; на хост он не публикуется ни у одного контейнера. A2A Task хранится в Postgres (`a2a_tasks`) и связан с Run 1:1 (`taskId` = `run_id`); артефакт `output` содержит валидированный JSON результата. `CancelTask` отменяет Run и возвращает задачу в `TASK_STATE_CANCELED` (неизвестный/чужой task — `TaskNotFoundError`, терминальный — `TaskNotCancelableError`). Ошибка Agent Card (`agent_card_not_found`/`agent_card_invalid`/`nacos_unavailable`) не влияет на исполнение Runs и набор проверок `/ready`. Внешние auth/mTLS/OAuth, streaming, push-notifications, gRPC/REST вне scope.
- Write-вызовы `mcp-memory` (`create_entities`, `add_observations`) **не исполняются до решения человека**: Run останавливается в `waiting_hitl`, создаётся pending Approval, беседа и `message_history` сохраняются в `runs`. `runtime approve`/`POST /hitl/{id}/resolve` (`{"approved": true}`) возобновляет Run из сохранённой беседы (в том числе после рестарта контейнера) через ToolGate/Ledger (ровно одна запись в графе; повторный resume получает `ledger.replayed`), после чего для `non_idempotent_write` создаётся HITL `verification` с receipt (Tool, аргументы, read-back) и Run остаётся в `waiting_hitl`, пока человек не подтвердит receipt (`runtime confirm` → `completed`) или не отклонит (`confirmed: false` → `failed`/`verification_rejected`); `runtime reject` Approval не вызывает MCP, возвращает модели «Отклонено человеком…» и завершает Run валидным отчётом об отказе. Решение однократно (повтор → `409`); по истечении TTL 24 ч заявка любого вида становится `expired`, Run — `failed`/`hitl_expired`. Агент, у которого профиль выбирает `ask_human`, может задать уточняющий вопрос: создаётся HITL `kind=input`, Run ждёт в `waiting_hitl`, ответ `runtime answer`/`{"text": …}` возобновляет Run; ожидание переживает рестарт без дубля HITL.
- **Ограничения и переносимость:** durable-слой (Postgres-репозитории, фоновый воркер, ожидание HITL, пауза родителя при `child_waiting_hitl`, отмена Run) остаётся за портами `application` (`RunRepository.pause_for_hitl`/`cancel_run`, `RunWorker`, `AgentRunner`, A2A-порты); контракт A2A Task ↔ Run, Agent Profile/Prompt/Skill в Nacos, Policy/ToolGate и аудит не зависят от способа оркестрации, поэтому позже durable-слой можно заменить Temporal-адаптером без переписывания A2A-клиента, профилей и API (ADR 0001, 0008, 0010, 0011, 0017). Вне scope MVP: внешняя аутентификация A2A, streaming, push-notifications, gRPC/REST, auto-resume родителя при HITL-делегировании.
- **Бюджеты Run (`S5a`)**: `runs.budget` хранит `{max_steps, max_tokens, max_wall_clock_s}`; дефолты — `RUN_BUDGET_MAX_STEPS`/`RUN_BUDGET_MAX_TOKENS`/`RUN_BUDGET_MAX_WALL_CLOCK_S` из env, переопределения — поле `budget` в `POST /runs` или флаги `runtime run --max-steps/--max-tokens/--max-wall-clock-s`. Лимиты шагов/токенов действуют cumulative по беседе (включая resume из HITL), wall-clock deadline прерывает долгий шаг и считается с первого старта Run, включая время ожидания HITL: если ожидание дольше `max_wall_clock_s`, resume сразу даёт `budget_exceeded`/`wall_clock_limit_exceeded` до следующего шага модели и без выполнения отложенного Tool (TTL HITL отдельный); при превышении Run атомарно становится `budget_exceeded` и пишет audit `budget.exceeded`, а `GET /runs/{id}` показывает частичный `output`, `error` и актуальный `usage` (обновляется по ходу Run). Подробности — раздел 4.1 и [ADR 0015](docs/adr/0015-run-budget-enforcement.md).
- **Ledger (`S3a`/`S3b`)** работает для MCP-backed write Tool после разрешения Policy (после Approval, включая resume S4a): `claim → (read-after-crash при takeover) → MCP → complete/fail`, Lease с TTL 60 с, периодический heartbeat во время вызова MCP, takeover просроченного Lease с `attempt+1`, replay после `completed` без вызова MCP. Read-only Tool и runtime-owned `delegate_to_agent` (собственная A2A-идемпотентность) идут прежним путём. `failed` — только подтверждённая ошибка, неоднозначные исходы и ошибки сериализации результата — `uncertain` с HITL-эскалацией `verification` и паузой Run в `waiting_hitl`; `WriteVerifier`/read-after-crash поддерживает `applied | not_applied | unknown`. При отмене Run или остановке воркера Lease освобождается/протухает, а takeover выполняет read-after-crash.
- **Трейсинг Langfuse (`S5b`)**: при `LANGFUSE_TRACING_ENABLED=true` и заданных ключах спаны Run уходят в Langfuse Cloud по OTLP/HTTP; по умолчанию содержимое сообщений не отправляется, а без ключей/флага стенд работает как обычно. Подробности — раздел 4.6 и [ADR 0016](docs/adr/0016-langfuse-otel-tracing.md).
- **Отмена, shutdown, логи и мини-eval (`S5c`)**: `POST /runs/{id}/cancel`/CLI `cancel`/A2A `CancelTask` переводят Run в `cancelled`, закрывают pending HITL, освобождают Lease и пишут audit `run.cancelled`; остановка контейнера не оставляет Run/Lease зависшими; логи — JSON с `run_id` без секретов/содержимого; `pytest -m llm` — 4 фиксированные живые задачи DeepSeek. Подробности — раздел 4.7 и [ADR 0017](docs/adr/0017-run-cancellation-graceful-shutdown-json-logs.md).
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
LLM_THINKING=false
LLM_TEMPERATURE=

# Дефолтный бюджет нового Run (пустые лимиты токенов/wall-clock = без ограничения).
RUN_BUDGET_MAX_STEPS=20
RUN_BUDGET_MAX_TOKENS=
RUN_BUDGET_MAX_WALL_CLOCK_S=

MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp

# Профиль агента для одиночных профилей s0-s2 (dataId agent.profile.<AGENT_ID>).
# В s2.5 каждый сервис сам задаёт AGENT_ID (operator, default, minimal) и забирает только свои Runs.
AGENT_ID=default

# Nacos — обязательный конфиг-источник новых Runs (локальные примеры из .env.example;
# для внешнего Nacos задайте свои значения только в .env)
NACOS_URL=http://nacos:8848
NACOS_NAMESPACE=public
NACOS_GROUP=DEFAULT_GROUP
NACOS_USERNAME=nacos
NACOS_PASSWORD=change-me-nacos
NACOS_CONSOLE_PORT=8080
NACOS_AUTH_TOKEN=VGhpc0lzTXlMb2NhbERldk5hY29zQXV0aFRva2VuU2VjcmV0S2V5MDEyMzQ1Njc4OQ==
NACOS_AUTH_IDENTITY_KEY=change-me-identity
NACOS_AUTH_IDENTITY_VALUE=change-me-identity-value
```

Пояснения:

- `POSTGRES_USER` — admin/owner для init и Alembic; `POSTGRES_APP_USER` — restricted-роль, под которой работает runtime. На `audit_events` у неё только `SELECT`/`INSERT`.
- `MCP_SERVERS` — карта `id=url` через запятую (или JSON-объект) для MCP-серверов из `config/tools.yaml`. Для `s0`/`s1` без `mcp-memory` оставьте только `filesystem=...`; для `s2/s2.5+` добавьте `memory=http://mcp-memory:3001/mcp` (как в `.env.example` для s2.5 удобнее сразу указать оба сервера). Сервер, выбранный профилем, но отсутствующий в `MCP_SERVERS`, даёт структурированную ошибку `mcp_server_unavailable`.
- `NACOS_URL`/`NACOS_NAMESPACE`/`NACOS_GROUP`/`NACOS_USERNAME`/`NACOS_PASSWORD` читает `agent-runtime`; `NACOS_CONSOLE_PORT`, `NACOS_AUTH_TOKEN`, `NACOS_AUTH_IDENTITY_KEY/VALUE` нужны локальному контейнеру Nacos. Отдача Agent Card использует оба API Nacos — Client discovery (`GET /nacos/v3/client/ai/agents`) и Admin (`GET /nacos/v3/admin/ai/agents`), — поэтому `NACOS_USERNAME`/`NACOS_PASSWORD` должны иметь право читать оба (в стенде это admin-пользователь `nacos`). Секреты храните только в `.env`; в `.env.example` — имена и локальные примеры-заглушки. `NACOS_AUTH_TOKEN` — Base64, декодирующийся минимум в 32 байта.
- `LLM_THINKING`/`LLM_TEMPERATURE` — глобальные дефолты несекретных `model`-настроек; профиль может переопределить `name`/`thinking`/`temperature`. `LLM_BASE_URL`/`LLM_API_KEY` остаются только в env и в профиль не попадают.
- `RUN_BUDGET_MAX_STEPS` (дефолт `20`), `RUN_BUDGET_MAX_TOKENS` и `RUN_BUDGET_MAX_WALL_CLOCK_S` — дефолтные лимиты бюджета нового Run (пустое значение optional-лимита = без ограничения); переопределяются на Task полем `budget` в `POST /runs` или флагами `runtime run --max-steps/--max-tokens/--max-wall-clock-s`.
- `deepseek-chat` — устаревший legacy-алиас, по умолчанию используется `deepseek-flash` (см. ADR 0004).
- `A2A_PORT` (`8001`) — внутренний порт A2A-сервера (Agent Card + JSON-RPC), не публикуется на хост; `A2A_PUBLIC_URL` — базовый URL, который рантайм нормализации всегда сам подставляет в `supportedInterfaces[0].url` Agent Card (`http://agent-<id>:8001/a2a`), независимо от значений в Nacos. В compose оба задаются сервисам автоматически; при добавлении своего агента задайте `A2A_PORT` и `A2A_PUBLIC_URL: http://agent-<new_id>:8001`. `A2A_CLIENT_TIMEOUT_S` (дефолт `60`) — таймаут исходящих A2A-вызовов координатора (чтение Agent Card + `SendMessage`), документирован в `.env.example` и передаётся в compose. `A2A_LOCAL_CARD_URL_TEMPLATE` (дефолт `http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`) — шаблон URL Agent Card локальной цели делегирования; поддерживает обязательный `{agent_id}` и `{a2a_port}`, валидируется при загрузке Settings (абсолютный http(s) URL), документирован в `.env.example` и передаётся в compose.
- Переменные окружения оболочки имеют приоритет над `.env` при подстановке в compose.

## 3. Запуск стенда S2.5 (Nacos + S2)

```powershell
docker compose --profile s2.5 up -d --build --wait
docker compose --profile s2.5 ps
```

Должны быть healthy восемь сервисов: `postgres`, `nacos`, `mcp-filesystem`, `mcp-memory`, `agent-operator`, `agent-default`, `agent-minimal`, `agent-coordinator`. Все четыре рантайм-контейнера собраны из одного `resources/agent-runtime/Dockerfile`; `agent-operator` публикует API на loopback и применяет миграции, `agent-default`/`agent-minimal`/`agent-coordinator` доступны только во внутренней docker-сети и обрабатывают Runs своих `agent_id`. Профили `s1`/`s2` тоже поднимают `nacos` (он обязателен для новых Runs) и по-прежнему используют один `agent-runtime`; `s0` остаётся минимальным и честно `not_ready`.

Проверка готовности оператора:

```powershell
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
uv run runtime health
```

Ожидаемый `/ready` оператора (после заведения `agent.profile.operator`, см. 3.2):

```json
{"status":"ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"ok"}}
```

Readiness каждого контейнера проверяет Postgres, Nacos и MCP-серверы **своего** профиля (`AGENT_ID`): `agent-operator` (read-only filesystem + memory tools) — оба MCP-сервера, `agent-default` (`filesystem` + `memory`) — оба MCP-сервера, `agent-minimal` (`tools: [search_nodes]`) — `mcp_memory`, `agent-coordinator` (`tools: [delegate_to_agent]`, runtime-owned Tool) — только `database` и `nacos` (`mcp_runtime` не добавляется). Проверить внутренний контейнер без публикации порта:

```powershell
docker compose --profile s2.5 exec -T agent-minimal python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/ready').read().decode())"
# {"status":"ready","checks":{"database":"ok","mcp_memory":"ok","nacos":"ok"}}
```

Ключи MCP-проверок строятся динамически как `mcp_<server_id>` по серверам, выбранным профилем контейнера (`AGENT_ID`), а не по захардкоженным именам. Если профиль или Nacos недоступны, проверяются все серверы из `MCP_SERVERS`, чтобы отказ Nacos не скрывал состояние MCP.

На хост опубликованы только loopback-порт API `127.0.0.1:8000` (только у `agent-operator`) и консоль Nacos `127.0.0.1:8080`; Postgres, Client/Admin API Nacos (`8848`), gRPC (`9848`), MCP-серверы и внутренние агенты (`agent-default`, `agent-minimal`) доступны только внутри docker-сети. `agent-default` и `agent-minimal` слушают 8000 только во внутренней сети (`expose`). A2A-порт `8001` (`A2A_PORT`) тоже только `expose` во внутренней сети и у оператора, и у остальных агентов — с хоста Agent Card и JSON-RPC недоступны.

### A2A 1.0: Agent Card из Nacos Agent Registry, JSON-RPC и TaskStore

- **Agent Card** отдаётся по `GET /.well-known/agent-card.json` на внутреннем порту `A2A_PORT` (`http://agent-<id>:8001/.well-known/agent-card.json`). Единственный источник описательных полей и `A2A AgentSkill` — **Nacos Agent Registry** (не Agent Profile и не AgentSpecs): на каждый запрос без кеша и без снимка в Run читается опубликованная запись `agentName = AGENT_ID`, `label = latest`, `protocol = a2a` через Client API `GET /nacos/v3/client/ai/agents` (`callInterface.nativeDescriptor`) и метаданные агента через Admin API `GET /nacos/v3/admin/ai/agents` (`displayName`, `description`, `iconUrl`, `provider`). Namespace и учётные данные берутся из env (`NACOS_NAMESPACE`, `NACOS_USERNAME`, `NACOS_PASSWORD`, `NACOS_URL`); учётные данные должны иметь право читать оба API (Client discovery и Admin `/nacos/v3/admin/ai/agents`; в стенде это admin-пользователь `nacos`). Правка метаданных и публикация новой online-версии применяются на следующем запросе без рестарта контейнера.
- **Нормализация**: `displayName` (иначе `nativeDescriptor.name`), `description` (метаданные Admin API, иначе `nativeDescriptor.description`; описание discovery не используется), `provider` (`{name,url}` метаданных целиком, если хотя бы одно поле непусто, иначе `{organization,url}` дескриптора; поля не смешиваются), `iconUrl` (метаданные, иначе дескриптор), `documentationUrl` (из `nativeDescriptor`) и `skills` (`id`, `name`, `description`, `tags`, `examples`) берутся из записи Agent Registry. Обязательны непустые итоговые `name`, `description` и непустой `skills`; невалидный/неполный `nativeDescriptor` отклоняется как `agent_card_invalid`. Транспортно-протокольные поля всегда задаёт рантайм и значения из Nacos их не переопределяют: `supportedInterfaces` ровно один `JSONRPC`/`protocolVersion: 1.0` с внутренним URL `A2A_PUBLIC_URL` + `/a2a` (`http://agent-<id>:8001/a2a`), `capabilities` (`streaming=false`, `push_notifications=false`), `version` рантайма (`__version__`), `defaultInputModes=["text/plain"]`, `defaultOutputModes=["application/json"]`, а также `inputModes`/`outputModes` каждого `A2A AgentSkill` (`text/plain`/`application/json`). `Agent Profile` в Config Center остаётся источником Prompt/Skills/`output_schema`/Tool/модели; его `name`/`description` на карточку не влияют, других A2A-полей (кроме опционального `agent_card_url` для внешнего агента-цели делегирования, см. 3.3) в профиле нет.
- **Ошибки карточки**: `GET /.well-known/agent-card.json` возвращает `503 {"error":{"code","message"}}` без fallback на Agent Profile: отсутствующая/отключённая/offline запись или отсутствие `a2a` callInterface → `agent_card_not_found`; невалидный/неполный `nativeDescriptor` (включая пустые `skills`) → `agent_card_invalid`; недоступный Nacos/ошибка логина/HTTP/не-JSON → `nacos_unavailable`. Ошибки карточки не влияют на создание/исполнение Runs и на набор проверок `/ready` (карточка не входит в `ProfileSnapshot` Run). Внутренний A2A-порт на хост не публикуется.
- **JSON-RPC endpoint** — `POST http://agent-<id>:8001/a2a` с заголовком `A2A-Version: 1.0` (операции A2A 1.0 в PascalCase: `SendMessage`, `GetTask`, `ListTasks`). Без заголовка/с другой версией SDK возвращает JSON-RPC ошибку версии.

Проверить карточку и отправить задачу из контейнера `agent-operator` (внутренняя docker-сеть):

```powershell
docker compose --profile s2.5 exec -T agent-operator python -c "import urllib.request; print(urllib.request.urlopen('http://agent-minimal:8001/.well-known/agent-card.json').read().decode())"

@'
import asyncio, json, httpx
async def main():
    payload = {
        "jsonrpc": "2.0", "id": "demo-1", "method": "SendMessage",
        "params": {"message": {
            "messageId": "demo-message-1",
            "role": "ROLE_USER",
            "parts": [{"text": "MINIMAL_OUTPUT: answer through A2A."}],
        }},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            "http://agent-minimal:8001/a2a",
            headers={"A2A-Version": "1.0"},
            json=payload,
        )
        print(json.dumps(response.json()))
asyncio.run(main())
'@ | docker compose --profile s2.5 exec -T agent-operator python -
```

- **Связь с Run**: `taskId` = `run_id`; `SUBMITTED`→`queued`, `WORKING`→`running`, `INPUT_REQUIRED`→`waiting_hitl`, `COMPLETED`→`completed` (артефакт `output` с валидированным JSON в `Part.data`, `mediaType=application/json`), `FAILED`→`failed` (`budget_exceeded` проецируется как `TASK_STATE_FAILED` с `metadata.runStatus="budget_exceeded"`), `CANCELED`→`cancelled`. `GetTask` (`params={"id": "<run_id>"}`) возвращает сохранённую задачу и сверяет её с текущим Run.
- **Идемпотентность**: повторный `SendMessage` с тем же `messageId` (или с metadata `idempotency_key`/`idempotencyKey`) возвращает тот же Run/Task без второго Run, повторного аудита и вызова LLM.
- **Write → Approval**: задача с write-вызовом `require_approval` (например, `S2_WRITE_APPROVAL` на `agent-default`) возвращает `TASK_STATE_INPUT_REQUIRED`, Run остаётся `waiting_hitl`, создаётся pending HITL, MCP не вызывается; Approve/reject и resume ребёнка — S4a (ADR 0013), resume родителя — S4b.
- **Рестарт**: A2A-задачи лежат в Postgres (`a2a_tasks`, миграция `0004`), поэтому после `docker compose restart agent-minimal` `GetTask` по тому же `taskId` продолжает отдавать завершённую задачу с артефактом.

Проверка нормализации и ошибок карточки из внутренней сети:

```powershell
# Нормализованная карточка minimal (name/description/provider/iconUrl/skills из Agent Registry,
# supportedInterfaces/capabilities/version/modes — от рантайма)
docker compose --profile s2.5 exec -T agent-operator python -c "import urllib.request; print(urllib.request.urlopen('http://agent-minimal:8001/.well-known/agent-card.json').read().decode())"

# Ошибка без записи/после disable/offline: 503 {"error":{"code":"agent_card_not_found",...}}
# Невалидный nativeDescriptor (например, skills: []): 503 {"error":{"code":"agent_card_invalid",...}}
# Остановленный Nacos: 503 {"error":{"code":"nacos_unavailable",...}} (при этом /ready minimal
# продолжает проверять только database/mcp_<server>/nacos и не зависит от карточки)
docker compose --profile s2.5 exec -T agent-operator python -c "import urllib.request, urllib.error;`ntry:`n r=urllib.request.urlopen('http://agent-minimal:8001/.well-known/agent-card.json'); print(r.status, r.read().decode())`nexcept urllib.error.HTTPError as e: print(e.code, e.read().decode())"
```

**Добавление нового агента без правки Python-кода:** опубликуйте в Nacos `agent.profile.<new_agent_id>` (и ссылки на нужные Prompt/Skills), опубликуйте A2A Agent Card в Nacos Agent Registry с `agentName = <new_agent_id>` (как в разделе 3.2, шаг 6), затем добавьте в `compose.yml` сервис по образцу `agent-minimal`: тот же `<<: *agent-runtime-common`, `profiles: ["s2.5"]`, `environment` с `AGENT_ID: <new_agent_id>`, `A2A_PORT: "${A2A_PORT:-8001}"`, `A2A_PUBLIC_URL: "http://agent-<new_agent_id>:${A2A_PORT:-8001}"` и `RUN_MIGRATIONS: "false"`, `depends_on: agent-operator: condition: service_healthy`, `expose: ["8000", "${A2A_PORT:-8001}"]` и **без** `ports`. Затем `docker compose --profile s2.5 up -d --wait`. Образ пересобирать не нужно; новый контейнер начнёт забирать только Runs своего `agent_id` и автоматически получит A2A-сервер (без карточки в Agent Registry он всё равно исполняет Runs, но карточка отвечает `503`/`agent_card_not_found`).

### 3.1. Nacos: консоль, доступы, том и сброс

- **Консоль:** `http://127.0.0.1:8080` (loopback). Логин — `NACOS_USERNAME` / `NACOS_PASSWORD` из `.env` (по умолчанию `nacos` / `change-me-nacos`).
- **Первичная инициализация:** в Nacos 3.3 auth включён по умолчанию и дефолтного пароля админа нет. При первом старте (пустой том `nacos-data`) `resources/nacos/entrypoint.sh` после готовности сервера вызывает `POST /nacos/v3/auth/user/admin` с паролем из `NACOS_PASSWORD`. Healthcheck контейнера ждёт и readiness, и инициализированного администратора (`auth_admin_request=false`), поэтому `up --wait` возвращается, когда логин уже работает. На существующем томе повторный вызов безопасен.
- **API:** runtime ходит на `NACOS_URL` (`http://nacos:8848`) — логин `POST /nacos/v3/auth/user/login` выдаёт `accessToken`, дальнейшие вызовы Admin API v3 идут с заголовком `accessToken`. Наружу этот порт не публикуется.
- **Данные:** named volume `nacos-data` монтируется в `/home/nacos/data` (embedded Derby: конфиги, namespace, версии). Том переживает `docker compose down`; `down -v` удаляет его вместе с `pgdata` и `memory-data`. Встроенные seed-skills из образа удалены для экономии диска/тома.
- **Сброс только Nacos:** `docker compose --profile s2.5 rm -sf nacos` затем `docker volume rm <project>_nacos-data` (имя проекта — из `docker compose ls`), либо полный `down -v`. После сброса admin снова создаётся из `NACOS_PASSWORD`.

Проверка поведения при недоступном Nacos:

```powershell
docker compose --profile s2.5 stop nacos
curl.exe -i http://127.0.0.1:8000/ready
# 503 {"status":"not_ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"unavailable"}}
curl.exe http://127.0.0.1:8000/health
# 200 {"status":"ok"}
uv run runtime run "Read notes" --key nacos-down-demo
# Failed to submit Run: HTTP 503 {"error":{"code":"nacos_unavailable","message":"Nacos configuration source is unavailable"}}
docker compose --profile s2.5 start nacos
# подождите ~20-40 с, пока /ready снова не вернёт 200 с "nacos":"ok"
```

При недоступном Nacos новый `POST /runs` не создаёт Run и не пишет audit `run.created`; ошибка имеет статус `503` и формат `{"error":{"code":"nacos_unavailable","message":"Nacos configuration source is unavailable"}}`. Если Run уже стоял в очереди и Nacos пропал до старта воркера, Run завершается `failed` с `error.code = "nacos_unavailable"`. Fallback-промптов/конфигов в коде нет.

### 3.2. Демо-конфигурация заметок в Nacos: Prompt, Skills, Agent Profile и Agent Card

Перед первым Run заведите демо-конфигурацию в Nacos (консоль `http://127.0.0.1:${NACOS_CONSOLE_PORT:-8080}`, логин `NACOS_USERNAME`/`NACOS_PASSWORD`). Все сущности используют namespace `NACOS_NAMESPACE` (по умолчанию `public`) и group `NACOS_GROUP` (по умолчанию `DEFAULT_GROUP`); Prompt/Skill Registry и Agent Registry используют namespace. Тексты ниже — демо-сценарий заметок; в production-пути репозитория они не входят. Agent Profile (`agent.profile.<id>`) управляет исполнением Run (Prompt/Skills/`output_schema`/Tool/модель), а Agent Card и `A2A AgentSkill` заводятся отдельно в Nacos Agent Registry (шаг 6). `name`/`description` Agent Profile на Agent Card не влияют; единственное допустимое A2A-поле профиля — опциональный `agent_card_url` для внешнего агента-цели делегирования (см. 3.3). AgentSpecs Registry не используется.

**1. Prompt `notes-base`.** Консоль: **AI → Prompt**, создать Prompt с key `notes-base`, версией `1.0.0`, переменной `notes_dir` (default `/data`) и шаблоном:

```text
You are the Agent Runtime notes assistant.
The personal notes are mounted read-only in {{notes_dir}}.
Use the read-only filesystem tools to list, search and read the note files; do not rely on memory instead of reading them.
When the knowledge-graph (memory) tools are available, use the read-only memory tools to look up existing entities; write tools (create_entities, add_observations) require human approval before they execute.
Never try to call unregistered or human-only tools.
Then return a NotesReport through the final_result tool: a concise summary, the key entities and observations found in the notes, and sources where every item has the note file path and an exact quote taken from that file.
Never invent facts, files or quotes that are not present in the notes.
```

Публикация Prompt/версии: создать draft → **Submit for review** → дождаться, пока статус версии станет `reviewed` (pipeline `skill-scanner` проверяет контент; в логах Nacos видно прогресс) → **Publish**. После публикации версия становится `online`, а label `latest` указывает на неё. Runtime читает только опубликованную (online) версию Prompt через Client API `/nacos/v3/client/ai/prompt`; черновики и reviewing не видны. Для новой версии создайте draft с новым `version` (например, `2.0.0`) и опубликуйте так же.

**2. Skills `notes-reading` и `knowledge-graph`.** Консоль: **AI → Skills → Upload ZIP**. Каждый Skill — Agent Skills ZIP-пакет, внутри `SKILL.md` с YAML frontmatter (`name`, `description`, `version`) и markdown-инструкциями; опциональные файлы (например, `references/*.md`) кладутся рядом и сохраняются в пакете.

`notes-reading/SKILL.md`:

```markdown
---
name: notes-reading
description: Read personal notes through read-only filesystem tools and cite exact quotes.
version: 1.0.0
---

# notes-reading

Read notes only through filesystem tools under the notes directory. Discover files with list_directory or search_files, then read_text_file or read_multiple_files before citing any content.
```

`knowledge-graph/SKILL.md`:

```markdown
---
name: knowledge-graph
description: Look up existing entities in the memory knowledge graph and respect write approval.
version: 1.0.0
---

# knowledge-graph

Use search_nodes, open_nodes and read_graph for read-only lookups. Writing to the graph with create_entities or add_observations requires human Approval; never assume a write happened before it was approved.
```

ZIP можно собрать, например: `Compress-Archive -Path notes-reading\* -DestinationPath notes-reading.zip` (внутри корня пакета должен быть `SKILL.md` или одна папка с ним). После загрузки Skill создаётся `draft`; далее **Submit for review** → дождаться `reviewed` → **Publish** (версия становится `online`, label `latest` обновляется). Runtime читает опубликованный Skill как ZIP через Client API `/nacos/v3/client/ai/skills` и берёт инструкции из `SKILL.md`. Локальный Dockerfile Nacos создаёт writable `/home/nacos/work` для multipart-загрузки и открывает uid 1000 доступ к bundled Python `skill-scanner`, поэтому штатный review/publish работает в non-root контейнере.

**3. Agent Profile `agent.profile.default`.** Консоль: **Configuration Management → Configs**, namespace `NACOS_NAMESPACE`, group `NACOS_GROUP`, dataId `agent.profile.default`, тип `YAML`:

```yaml
id: default
name: Notes assistant
prompt:
  key: notes-base
  label: latest
  variables:
    notes_dir: /data
skills:
  - name: notes-reading
    label: latest
  - name: knowledge-graph
    label: latest
mcp_servers:
  - filesystem
  - memory
tools:
  - ask_human
output_schema:
  $schema: https://json-schema.org/draft/2020-12/schema
  title: NotesReport
  description: Structured report extracted from the personal notes.
  type: object
  properties:
    summary:
      type: string
      minLength: 1
      pattern: '\S'
    entities:
      type: array
      minItems: 1
      items:
        type: string
        minLength: 1
        pattern: '\S'
    observations:
      type: array
      minItems: 1
      items:
        type: string
        minLength: 1
        pattern: '\S'
    sources:
      type: array
      minItems: 1
      items:
        $ref: '#/$defs/source'
  required: [summary, entities, observations, sources]
  additionalProperties: false
  $defs:
    source:
      type: object
      properties:
        file:
          type: string
          minLength: 1
          pattern: '\S'
        quote:
          type: string
          minLength: 1
          pattern: '\S'
      required: [file, quote]
      additionalProperties: false
```

Профиль ссылается на Prompt и Skills по `version` или `label` (ровно одно из двух; можно не указывать — тогда берётся последняя online-версия). `variables` в профиле переопределяют `defaultValue` переменных Prompt. Формат строгий: неизвестные поля (включая `api_key`/секреты) и невалидный YAML отклоняются ошибкой `agent_profile_invalid`; ссылки на отсутствующий Prompt/Skill — `prompt_not_found`/`skill_not_found`; неразрешённая переменная — `prompt_variable_missing`. `LLM_BASE_URL`/`LLM_API_KEY` остаются только в env и в профиль не попадают. Для профиля `s1` (где нет контейнера `mcp-memory`) уберите `memory` из `mcp_servers`.

**Выбор Tool и модели профилем.** Поля `mcp_servers` и/или `tools` задают поверхность агента, а `model` — модель и несекретные настройки:

```yaml
# Только чтение одного файла: конкретный Tool без всего сервера
mcp_servers: []
tools:
  - read_text_file
model:
  name: deepseek-flash
  thinking: false
  temperature: 0.2
```

- `mcp_servers` открывает все разрешённые git-Policy Tool перечисленных серверов; `tools` открывает конкретные Tool (и подключает их серверы). Runtime-owned Tool (`delegate_to_agent`, `ask_human`) выбираются только явным именем в `tools`, не через `mcp_servers`; без имени они модели не показываются. Эффективные Tool — пересечение с `config/tools.yaml`: `deny`/`human_only`/`require_approval` нельзя ослабить, невыбранный Tool не показывается модели и не исполняется (вызов получает структурированный отказ `tool_unavailable` и `policy.denied` с причиной `not_selected_by_profile`). Профиль без `mcp_servers`/`tools` не видит ни одного Tool.
- Неизвестный сервер/Tool, дубликаты, невалидный `model` или секретоподобное поле (`api_key`, `password`, `token`, `secret`, `credential`, …) дают `503`/`agent_profile_invalid` без создания Run. Выбранный сервер без эндпоинта в `MCP_SERVERS` даёт `503`/`mcp_server_unavailable`.
- `model` можно задать строкой (`model: deepseek-flash`) или объектом `{name, thinking, temperature}`; незаданные поля наследуются от env-дефолтов `LLM_MODEL`, `LLM_THINKING`, `LLM_TEMPERATURE`. `LLM_BASE_URL`/`LLM_API_KEY` остаются только в env.
- Снимок Run фиксирует выбранную модель (`model`), `mcp_servers`, `tools`, `required_servers` и `tool_decisions` по каждому зарегистрированному Tool; audit `run.created` содержит `agent_id`, `model` и сводку снимка с хэшами/версиями, `required_servers` и `tool_decisions` без текстов Prompt/Skills, полной схемы и секретов. Правки профиля в Nacos влияют только на новые Runs.

`output_schema` — **обязательное** поле Agent Profile: JSON Schema draft 2020-12 с корнем `type: object`. Она линтуется при загрузке профиля (`POST /runs`), а ошибка возвращается как `503 {"error":{"code":"output_schema_invalid","message":"..."}}` с dataId профиля и без создания Run. Поддерживаются:

- `required`, вложенные `properties`, `additionalProperties` (bool или схема), `minProperties`/`maxProperties`;
- массивы: `items` (один объект-схема), `minItems`/`maxItems`/`uniqueItems`;
- локальные `$defs` и нерекурсивные `$ref` вида `#/$defs/<name>`;
- ограничения значений: `type` (одна строка), `enum`, `const`, `minimum`/`maximum`/`exclusiveMinimum`/`exclusiveMaximum`/`multipleOf`, `minLength`/`maxLength`, `pattern` (регулярное выражение без lookaround и обратных ссылок);
- аннотации: `title`, `description`, `default`, `examples`, `$comment`, а также `$schema` только со значением draft 2020-12 (или без него).

Неподдерживаемые конструкции отклоняются осознанно (allowlist ключевых слов, без fallback-схемы) понятной ошибкой `output_schema_invalid`: не-объектный корень, список типов (`type: [string, "null"]`), другие черновики (`draft-07`, `2019-09`), legacy `definitions`/`dependencies`/`additionalItems`, рекурсивные (прямые и косвенные) `$ref`, удалённые/неразрешённые ссылки, `oneOf`/`anyOf`/`allOf`/`not`/`if`/`then`/`else`, `patternProperties`, `propertyNames`, `contains`, `prefixItems`, `dependentSchemas`/`dependentRequired`, `unevaluatedProperties`/`unevaluatedItems`, `$dynamicRef`/`$anchor`/`$recursiveRef`, а также `format` (его checkers не гарантируют семантическую валидацию в `jsonschema`/Pydantic AI, поэтому он не обещается как поддерживаемый). Отсутствие `output_schema` или неверный тип поля — `agent_profile_invalid`.

На каждый Run runtime строит structured output Pydantic AI динамически из снимка схемы (`StructuredDict(validate=True)` + `jsonschema`): схема уходит модели параметрами output-tool `final_result`, а `result.output` — валидированный JSON-объект. Невалидный по схеме ответ модели возвращается ей структурированной ошибкой (`json_schema_mismatch`) и повторяется; после исчерпания попыток Run завершается `failed` с `error.code = "invalid_output"` (сообщение про `output_schema`), при этом `message_history`, `usage` и `error` сохраняются. `output` в `GET /runs/{id}` и Postgres JSONB — произвольный валидированный JSON-объект, а не единый класс результата.

**4. Дополнительные агенты (`minimal`, `operator`) и профиль с другой JSON Schema.** Профиль для другого агента — отдельный config `agent.profile.<agent_id>` (dataId с тем же namespace/group). В multi-agent профиле `s2.5` контейнеры обслуживают фиксированные `agent_id`: `operator` (публичный API), `default` (notes-профиль из шага 3) и `minimal` (второй агент с другой Prompt/Skill/JSON Schema). Чтобы `POST /runs` без `agent_id` и `/ready` оператора работали после запуска compose, заведите также:

- Prompt `minimal-base` (версия `1.0.0`, переменная `question` с default `task`): «Answer {{question}} through the final_result tool.» и Skill `minimal-skill` (ZIP с `SKILL.md`, например «Use the minimal output schema.»);
- Agent Profile `agent.profile.minimal`:

```yaml
id: minimal
name: Minimal schema agent
prompt:
  key: minimal-base
  label: latest
skills:
  - name: minimal-skill
    label: latest
output_schema:
  $schema: https://json-schema.org/draft/2020-12/schema
  title: MinimalOutput
  type: object
  properties:
    answer:
      type: string
      minLength: 1
    confidence:
      type: number
      minimum: 0
      maximum: 1
  required: [answer]
  additionalProperties: false
tools:
  - search_nodes
```

- Agent Profile `agent.profile.operator` (использует уже созданный Prompt `notes-base`; контейнер `agent-operator` публикует API и обрабатывает Runs без явного `agent_id`):

```yaml
id: operator
name: Operator agent
prompt:
  key: notes-base
  label: latest
  variables:
    notes_dir: /data
skills: []
output_schema:
  $schema: https://json-schema.org/draft/2020-12/schema
  title: NotesReport
  type: object
  properties:
    summary: {type: string}
  required: [summary]
tools:
  - list_directory
  - directory_tree
  - search_files
  - read_text_file
  - read_multiple_files
  - get_file_info
  - search_nodes
  - open_nodes
  - read_graph
  - ask_human
```

(Полный `output_schema` оператора можно взять из профиля `default` шага 3 — важно, чтобы он был валиден по draft 2020-12; выбор read-only filesystem + memory tools даёт readiness обоих MCP-серверов и позволяет агенту находить и читать файлы заметок; `ask_human` — runtime-owned Tool без MCP-эндпоинта, поэтому readiness не меняет.)

Отправьте `POST /runs` с `"agent_id": "minimal"` (или `"default"`) — Run создастся в общей БД, а обработает его контейнер целевого агента (`agent-minimal` / `agent-default`); `POST /runs` без `agent_id` обрабатывает `agent-operator` по профилю `operator`. Тот же generic-образ возвращает `output` формы, валидированной по схеме профиля; `GET /runs/{id}` отдаёт `agent_id`. Профили с разными схемами и Prompt/Skills работают одновременно в одном стенде, а изменение `output_schema` в Nacos влияет только на новые Runs (снимок уже созданного Run хранит старую схему и `output_schema_sha256`).

**Маршрутизация и разделение воркеров.** `POST /runs {agent_id?, task, idempotency_key}` создаёт Run для `agent_id` (по умолчанию — `AGENT_ID` контейнера, принимающего запрос; у оператора это `operator`). Воркер каждого контейнера в `claim_next_queued` фильтрует `runs` по своему `agent_id`, поэтому чужие Runs не забирает: если остановить `agent-minimal`, его Run останется `queued`, пока контейнер не запустят снова, а Run для `agent-default` тем временем завершится. Повтор того же `idempotency_key` у того же `agent_id` возвращает `200` и тот же Run; одинаковый ключ у разных агентов создаёт разные Runs.

Чтобы добавить третьего агента без правки Python-кода: опубликуйте его Prompt/Skills/`agent.profile.<new_id>` и Agent Card (`agentName = <new_id>`) в Nacos Agent Registry и добавьте в `compose.yml` сервис-копию `agent-minimal` с `AGENT_ID: <new_id>` (см. раздел 3).

**5. Автоматизация через API Nacos (контракт консоли).** Те же действия доступны через Console API v3 (`http://127.0.0.1:8080`, логин `POST /v3/auth/user/login`, заголовок `accessToken`):

- Config Center: `POST /v3/console/cs/config` (dataId, groupName, namespaceId, content, type) и `GET`/`DELETE` того же пути;
- Prompt Registry: `POST /v3/console/ai/prompt/draft` (promptKey, namespaceId, targetVersion, template, variables JSON, commitMsg), `POST .../submit` (promptKey, namespaceId, version), `POST .../publish`; публикация проходит только после `reviewed` (при публикации через Admin API `/nacos/v3/admin/ai/prompt/{draft,submit,publish}` — та же последовательность draft → submit → дождаться reviewing→reviewed → publish);
- Skill Registry: `POST /v3/console/ai/skills/upload` (multipart `file` + `namespaceId` + `overwrite`), `POST .../submit` (skillName, namespaceId, version), `POST .../publish` после `reviewed`.
- Agent Registry (A2A Agent Card): `POST /v3/console/ai/agents/draft` (первый draft: `agentName`, `version`, `displayName`, `description`, `provider` JSON `{name,url}`, `iconUrl`, `tags` JSON, `extensions` JSON, `callInterfaces` JSON), `POST .../submit` (`agentName`, `version`), `POST .../publish`; метаданные редактируются `PUT /v3/console/ai/agents` (обязателен `status: enable|disable`), новая online-версия — `POST .../draft` с `version` и `callInterfaces` (без метаданных агента), чтение — `GET /v3/console/ai/agents?namespaceId=&agentName=` (в runtime — Client/Admin API `/nacos/v3/client/ai/agents` и `/nacos/v3/admin/ai/agents`; `NACOS_USERNAME`/`NACOS_PASSWORD` runtime должны иметь право читать оба API, в стенде это admin-пользователь `nacos`).

E2E-тесты (`tests/support/nacos_api.py`) заводят те же демо-Prompt/Skills/Profile и демо-Agent Card оператора/default/minimal через этот API, включая жизненный цикл draft → review → publish (и для Agent Registry — draft → submit → publish), и проверяют, что scripted LLM stub получает собранные инструкции, а Agent Card отдаётся из Agent Registry.

**6. Agent Card в Nacos Agent Registry (A2A).** Для каждого контейнера (`agentName = AGENT_ID`: `operator`, `default`, `minimal`) в консоли Nacos откройте **AI → Agents** (Agent Registry; не AgentSpecs) и создайте агента с версией (например `1.0.0`):
- метаданные: `displayName`, `description`, `iconUrl`, `provider` (`name`, `url`), `tags`;
- call interface: protocol `a2a`, protocolVersion `1.0`, descriptorMediaType `application/json`, endpoint source order `DECLARED`+`RUNTIME`, `nativeDescriptor` — A2A 1.0 Agent Card JSON с `name`, `description`, `provider`, `iconUrl`, `documentationUrl`, `skills` (каждый skill: `id`, `name`, `description`, `tags`, `examples`; `inputModes`/`outputModes` можно не задавать — рантайм всё равно выставит `text/plain`/`application/json`). В `nativeDescriptor` можно указать `supportedInterfaces`/`capabilities`/`version`/`defaultInputModes`/`defaultOutputModes`, но рантайм всегда перезаписывает их своими значениями;
- нажмите **Submit for review** → дождитесь статуса версии `online` (в Nacos 3.3.1 с pipeline по умолчанию submit сразу переводит версию в `online`, а кнопка/запрос **Publish** для уже online-версии возвращает `400` — это нормально; контракт остаётся draft → submit → publish). После публикации label `latest` указывает на новую версию.

Пример `nativeDescriptor` для `minimal` (аналогично для `default`/`operator`; демо-фикстуры — в `tests/support/fixtures.py`):

```json
{
  "name": "minimal",
  "description": "MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
  "version": "1.0.0",
  "iconUrl": "https://agent-runtime.example/icons/minimal.svg",
  "provider": {"organization": "Agent Runtime", "url": "https://agent-runtime.example"},
  "documentationUrl": "https://agent-runtime.example/docs/minimal",
  "skills": [
    {
      "id": "minimal",
      "name": "Minimal answers",
      "description": "Answer questions using the minimal output schema.",
      "tags": ["minimal", "schema"],
      "examples": ["MINIMAL_OUTPUT: answer through the A2A server."]
    }
  ]
}
```

Эквивалент через Console API (первый draft; `callInterfaces` — JSON-массив с одним `a2a`-интерфейсом, `provider` — JSON `{"name": ..., "url": ...}`):

```powershell
# POST /v3/console/ai/agents/draft
#   namespaceId=public&agentName=minimal&version=1.0.0
#   &displayName=Minimal schema agent&description=...
#   &iconUrl=https://agent-runtime.example/icons/minimal.svg
#   &provider={"name":"Agent Runtime","url":"https://agent-runtime.example"}
#   &tags=["minimal","schema"]&extensions={}
#   &callInterfaces=[{"protocol":"a2a","protocolVersion":"1.0","descriptorMediaType":"application/json","nativeDescriptor":{...},"endpointSourceOrder":["DECLARED","RUNTIME"],"endpointSets":[{"source":"DECLARED","endpoints":[{"uri":"http://agent-minimal:8001/a2a","transport":"JSONRPC"}]}]}]
# POST /v3/console/ai/agents/submit   namespaceId=public&agentName=minimal&version=1.0.0
# POST /v3/console/ai/agents/publish  namespaceId=public&agentName=minimal&version=1.0.0
```

- **Динамическое обновление без рестарта:** правка метаданных (`PUT /v3/console/ai/agents`: `displayName`/`description`/`iconUrl`/`provider`/`status`) или публикация новой online-версии (`POST /draft` с новым `version` и новым `callInterfaces`, затем submit/publish) применяются на следующем же `GET /.well-known/agent-card.json`; кеша и снимка карточки в Run нет.
- **Как проверить нормализацию и ошибки:** запросите карточку из внутренней сети (`docker compose --profile s2.5 exec -T agent-operator python -c "import urllib.request; print(urllib.request.urlopen('http://agent-minimal:8001/.well-known/agent-card.json').read().decode())"`). Убедитесь, что `description`/`skills` соответствуют записи Agent Registry, `supportedInterfaces` = `[{url: "http://agent-minimal:8001/a2a", protocolBinding: "JSONRPC", protocolVersion: "1.0"}]`, `capabilities.streaming=false`, `capabilities.pushNotifications=false`, `version` — версия рантайма, режимы `text/plain`/`application/json` даже если в Nacos были указаны другие. Ошибки возвращаются как `503 {"error":{"code","message"}}`: удалите/отключите (`status=disable`) агента или снимите версию offline (`POST /v3/console/ai/agents/offline`) / уберите `a2a`-интерфейс → `agent_card_not_found`; опубликуйте `nativeDescriptor` без обязательных полей или с `skills: []` → `agent_card_invalid`; остановите Nacos (`docker compose --profile s2.5 stop nacos`) → `nacos_unavailable`. Во всех этих случаях `agent-minimal` продолжает отвечать `/ready` `200` (проверки `database`/`mcp_memory`/`nacos` без карточки) и исполнять Runs; порт `8001` на хост не публикуется.

### 3.3. Coordinator Agent и A2A-делегирование (`s2.5b-7`)

`agent-coordinator` — контейнер того же generic-образа (`AGENT_ID=coordinator`, без публикации портов), обслуживающий профиль `agent.profile.coordinator`. Профиль выбирает **только** runtime-Tool `delegate_to_agent` (сервер `runtime` в `config/tools.yaml`, `runtime: true`) и не выбирает MCP-серверы/инструменты других агентов; runtime-сервер нельзя указать в `mcp_servers` (профиль отклоняется как `agent_profile_invalid`), Tool выбирается только явным именем в `tools`. Обычные профили без `tools: [delegate_to_agent]` этот Tool не видят, а попытка вызова получает `tool_unavailable`/`policy.denied` (`not_selected_by_profile`).

Prompt/Skills для координатора заводятся в Nacos как обычно (Prompt, например `coordinator-base` с инструкцией вызвать `delegate_to_agent(agent_id, task, idempotency_key?)` и вернуть агрегированный результат). Пример Agent Profile (Prompt/Skills и `output_schema` — свои; важно `tools: [delegate_to_agent]` и отсутствие `mcp_servers`):

```yaml
id: coordinator
name: Coordinator agent
prompt:
  key: coordinator-base
  label: latest
skills: []
output_schema:
  $schema: https://json-schema.org/draft/2020-12/schema
  title: CoordinatorReport
  type: object
  properties:
    delegated_agent_id: {type: string}
    ok: {type: boolean}
    child_status: {type: string}
    child_output: {type: object}
    error_code: {type: string}
    summary: {type: string}
  required: [delegated_agent_id, ok, child_status, summary]
  additionalProperties: false
tools:
  - delegate_to_agent
```

- **Поиск цели:** реестр агентов — Agent Profiles в Nacos Config Center. Для локального агента `agent.profile.<target_id>` без `agent_card_url` координатор форматирует URL Agent Card из шаблона `A2A_LOCAL_CARD_URL_TEMPLATE` (дефолт `http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`, порт из `A2A_PORT`); для внешнего A2A-агента в профиль добавляется абсолютный http(s)-`agent_card_url` (содержимое самой карточки локальных агентов по-прежнему берётся из Nacos Agent Registry — ADR 0009/0010). Захардкоженных id/адресов в коде нет: отсутствие `agent.profile.<target_id>` даёт структурированную ошибку Tool `agent_not_found`, невалидный профиль/URL — `agent_config_invalid`.
- **Пример внешнего агента в Nacos:**

```yaml
id: external-agent
name: External A2A agent
prompt:
  key: minimal-base
  label: latest
output_schema:
  $schema: https://json-schema.org/draft/2020-12/schema
  type: object
  properties:
    answer: {type: string}
  required: [answer]
agent_card_url: http://host.docker.internal:18090/.well-known/agent-card.json
```

- **Вызов:** отправьте задачу координатору через тот же API: `POST /runs` с `"agent_id": "coordinator"` (или `uv run runtime run "<текст>" --agent coordinator --key coord-1`). Когда модель вызывает `delegate_to_agent(agent_id, task, idempotency_key?)`, рантайм по A2A HTTP читает Agent Card цели, отправляет `SendMessage` с детерминированным `messageId`/`idempotency_key` (SHA-256 от `parent_run_id` + `agent_id` + ключа вызывающей стороны: явного `idempotency_key` или `ctx.tool_call_id`, если модель ключ не передала) и metadata `parent_run_id`, ждёт завершения/прерывания дочернего Run и возвращает модели структурированный результат `{ok, agent_id, task_id, child_run_id, status, output}` либо ошибку `{ok: false, error: {code, message}}` (`invalid_agent_id`, `invalid_task`, `invalid_idempotency_key`, `agent_not_found`, `nacos_unavailable`, `a2a_unavailable` при недоступном эндпоинте или таймауте, `a2a_protocol_error`, `child_failed`, `child_cancelled` и т. п.). Исключение — `child_waiting_hitl`/`status: waiting_hitl`: результат маппится в структурированную ошибку, но runtime Tool после audit `tool.called` поднимает `DelegationHitlPendingError`, не возвращает Tool-result модели и переводит родительский Run в `waiting_hitl` (см. раздел 3.4). Текст задачи не переписывается: обрезаются только ведущие/замыкающие пробелы, внутренние переводы строк и форматирование сохраняются; пустая задача или длиннее 10000 символов отклоняется. Родительский Run не падает из-за ожидаемой ошибки делегирования — модель получает Tool-result и формирует валидный по своей `output_schema` итог. Повторный вызов с тем же `idempotency_key` переиспользует тот же дочерний Run/Task (дубль не создаётся и LLM ребёнка не вызывается повторно), а разные ключи с одинаковым текстом задачи создают разные дочерние Runs; явный ключ — 1–128 символов `[A-Za-z0-9._:-]`, начиная с буквы/цифры.
- **Просмотр цепочки:** `GET /runs/{parent_id}` показывает родителя (`agent_id=coordinator`, `parent_run_id=null`) и его `output` с агрегированным результатом; `GET /runs/{child_id}` — дочерний Run (`agent_id=<target>`, `parent_run_id=<parent_id>`, свой `output`). `child_run_id` берётся из audit родителя: `GET /runs/{parent_id}/audit` содержит `run.created` и `tool.called` с `tool_name=delegate_to_agent` и payload `target_agent_id`, `child_run_id`/`task_id`, `child_status`, `delegation_ok` (и `error_code` при ошибке); `GET /runs/{child_id}/audit` содержит `run.created` с `agent_id` цели и `parent_run_id`. Внешний агент не создаёт строку в `runs` — его задача/`child_run_id` возвращается внешним A2A-сервером и попадает в `tool.called` родителя.
- **Проверка ошибок:** остановите/укажите недоступный `agent_card_url` → `output` координатора с `ok: false`/`error_code: "a2a_unavailable"` (таймаут чтения карточки или `SendMessage` также `a2a_unavailable`), родительский Run остаётся `completed`; укажите несуществующий `agent_id` → `agent_not_found`; write-вызов ребёнка, ушедший в `waiting_hitl`, переводит и родителя в `waiting_hitl` без успешного результата и без обхода Approval (раздел 3.4).

### 3.4. HITL-делегирование: `input-required` ребёнка и пауза родителя (`s2.5b-8`)

Сценарий проверяет, что governance дочернего агента сохраняется при A2A-делегировании. В scripted stub достаточно отправить координатору задачу с маркером `S2_WRITE_APPROVAL`:

```powershell
uv run runtime run "COORDINATE_DELEGATE agent=default task=S2_WRITE_APPROVAL: save Dune to the graph" --agent coordinator --key coord-hitl-1
uv run runtime status <parent_id>
```

Что происходит:

- Координатор вызывает `delegate_to_agent(agent_id="default", task="S2_WRITE_APPROVAL: ...")`; дочерний Run создаётся в `agent-default` с `parent_run_id=<parent_id>` и получает по A2A Task `taskId = child_run_id`.
- Ребёнок вызывает `search_nodes` (`tool.called`) и `create_entities` (`require_approval`); MCP не вызывается, создаётся pending Approval с аргументами и TTL 24 часа, дочерний Run → `waiting_hitl`, его A2A Task → `TASK_STATE_INPUT_REQUIRED`. Блокирующий `SendMessage` возвращает это состояние.
- `DelegationService.delegate` возвращает типизированный `DelegationOutcome` с `DelegationErrorCode.CHILD_WAITING_HITL` и `RunStatus.WAITING_HITL` (`to_json()` сохраняет прежний Tool JSON); runtime Tool пишет audit `tool.called` (`delegation_ok=false`, `error_code=child_waiting_hitl`) и поднимает `DelegationHitlPendingError`; модель координатора не получает второго хода и не формирует `final_result`. Родительский Run также переходит в `waiting_hitl` с `output=null`, `error=null`, `finished_at=null` и маркером `conversation` `{delegation_hitl: {agent_id, child_run_id, status, code, message}}`; `usage` родителя нулевой (`steps=0`, токены 0), потому что `agent.run` прерван на вызове Tool и частичное usage прерванного хода модели не сохраняется. Отдельный HITL-запрос для родителя не создаётся.
- В очереди HITL один pending-запрос — Approval ребёнка; `memory.jsonl` остаётся `MISSING`/`0`; в аудите ребёнка `run.created` (`parent_run_id`), `policy.approval_required`, `hitl.requested` и нет `tool.called` для write-Tool; в аудите родителя только `run.created` и `tool.called` `delegate_to_agent`.

Проверка через API/CLI и данные:

```powershell
uv run runtime status <parent_id>   # agent_id=coordinator, status=waiting_hitl, output=null
uv run runtime status <child_id>    # agent_id=default, parent_run_id=<parent_id>, status=waiting_hitl
uv run runtime inbox                # один pending Approval ребёнка: create_entities, args, expires_at (+24h)
uv run runtime audit <parent_id>    # run.created + tool.called delegate_to_agent
uv run runtime audit <child_id>     # run.created + policy.approval_required + hitl.requested + tool.called search_nodes
docker compose --profile s2.5 exec -T mcp-memory sh -c "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi"
```

Идемпотентность и рестарт:

- Повторный `SendMessage` ребёнку с тем же `messageId` (или metadata `idempotency_key`) возвращает тот же `taskId`/Run в состоянии `TASK_STATE_INPUT_REQUIRED` (`metadata.runStatus=waiting_hitl`) и не создаёт второй Run/HITL и не вызывает LLM ребёнка повторно. Повторный `POST /runs` с тем же ключом родителя возвращает `200` и тот же `parent_id`.
- `docker compose --profile s2.5 restart agent-default agent-coordinator` не теряет состояние: `GetTask` ребёнка остаётся `TASK_STATE_INPUT_REQUIRED`, оба Run — `waiting_hitl`, pending Approval один, audit-цепочки не меняются.
- Решение Approval принимает человек через общий durable-механизм (S4a, ADR 0013): approve/reject ребёнка возобновляет или завершает ребёнка через Ledger/без MCP, а родительский Run с маркером `delegation_hitl` остаётся в `waiting_hitl` до отдельного resume родителя (вне тикета #8); автоматического обхода Approval нет. Ошибки недоступного/неизвестного агента и `child_failed`/`child_cancelled` по-прежнему возвращаются модели структурированной ошибкой Tool и не переводят родителя в `waiting_hitl`.

## 4. Сценарий A — живой DeepSeek

### 4.1. Чтение заметок и отчёт по `output_schema`

Перед запуском убедитесь, что демо-конфигурация из раздела 3.2 заведена в Nacos. Без неё `POST /runs` вернёт `503` с кодом `agent_profile_not_found`/`output_schema_invalid`/`prompt_not_found`/`skill_not_found` и Run не создастся.

```powershell
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --agent default --key demo-notes-1
uv run runtime status <run_id>
```

Команда `runtime run` печатает `run_id` и начальный статус `queued`, затем воркер выполняет Run. В `status` смотрите:

- `agent_id`: профиль агента (`operator` для `s2.5`-оператора, если `agent_id` не передан; для заметок укажите `--agent default` или `"agent_id": "default"` в `POST /runs`);
- `status`: `queued` → `running` → `completed` (или `failed` с `error`, либо `budget_exceeded` при исчерпании бюджета);
- `output`: произвольный валидированный JSON-объект по `output_schema` профиля (для демо-заметок — `summary`, `entities`, `observations`, `sources` с файлом и цитатой); при `budget_exceeded` может быть частичным `{"partial": true, ...}`;
- `usage`: `steps`, `input_tokens`, `output_tokens`, `started_at` — обновляется по ходу Run и виден в `GET /runs/{id}` ещё в `running`;
- `budget`: `max_steps`, `max_tokens`, `max_wall_clock_s`, с которыми создан Run; при `budget_exceeded` в `error` будет `step_limit_exceeded`/`token_limit_exceeded`/`wall_clock_limit_exceeded`, а в audit — `budget.exceeded`. Wall-clock считается от `usage.started_at` (первый старт Run) и включает время ожидания человека: если Run ждал HITL дольше `max_wall_clock_s`, resume сразу завершается `budget_exceeded`/`wall_clock_limit_exceeded` без нового хода модели и без выполнения отложенного Tool; TTL HITL (24 ч) — отдельный механизм.

Переопределить бюджет на один Task можно флагами CLI (или полем `budget` в `POST /runs`):

```powershell
uv run runtime run "Прочитай заметки в /data" --key budget-demo-1 --max-steps 2 --max-tokens 2000 --max-wall-clock-s 30
uv run runtime status <run_id>   # при превышении: budget_exceeded, частичный output, error, usage
uv run runtime audit <run_id>    # содержит budget.exceeded
```

Профиль другого агента выбирается опцией CLI `--agent <agent_id>` (или полем `agent_id` в `POST /runs`). Итоговые инструкции Run собраны из базового Prompt профиля (с подстановкой переменных) и Skills в объявленном порядке; при создании Run в `runs.profile_snapshot` сохраняются версии/хэши профиля, Prompt, Skills, итоговые инструкции, полная `output_schema` и `output_schema_sha256`. Правка Prompt/Skill/Profile/схемы в Nacos после создания Run не меняет этот Run (включая ожидающий HITL и будущий resume по снимку), но влияет на новые Runs. Если модель не смогла вернуть результат по схеме после retry, Run завершается `failed` с `error.code = "invalid_output"`, а usage/история сообщений/ошибка сохраняются для разбора.

Проверка идемпотентности отправки:

```powershell
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --key demo-notes-1
```

Повторный `POST /runs` с тем же `idempotency_key` в рамках того же `agent_id` вернёт `200` и тот же `run_id`, второй Run не создаётся. Одинаковый `idempotency_key` у разных `agent_id` создаёт разные Runs. Run для `agent_id=minimal` обрабатывается контейнером `agent-minimal`, а `default` — `agent-default`; при остановленном целевом контейнере Run остаётся `queued` (другие воркеры не имеют права его забрать).

Audit-цепочка чтения:

```powershell
uv run runtime audit <run_id>
```

В ней будут `run.created` и `tool.called` для реальных вызовов `mcp-filesystem`. Payload `run.created` содержит `agent_id`, выбранную `model` и `profile_snapshot`-сводку (общий hash снимка, версии/хэши профиля, Prompt, Skills, `output_schema_sha256`, `required_servers` и `tool_decisions` — эффективные решения Policy по Tool), но **не** полные тексты Prompt/Skills, не полную схему, не аргументы Tool и не секреты.

Проверка влияния Nacos на новые Runs: измените Prompt (например, опубликуйте версию `2.0.0` и обновите label `latest`) или `output_schema` в профиле, затем отправьте новый Run с тем же агентом — stub/модель получит новые инструкции и/или новую схему output-tool, а `profile_snapshot` старого Run и его audit останутся прежними. Если в профиле указан `version: '1.0.0'` вместо `label: latest`, новые Runs продолжат использовать закреплённую версию.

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
docker compose --profile s2.5 exec -T mcp-memory sh -c "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi"
```

Должно быть `MISSING` или `0`. В аудите Run должны быть `run.created`, `policy.approval_required`, `hitl.requested`:

```powershell
uv run runtime audit <run_id>
```

Пока заявка не решена, Run остаётся в `waiting_hitl` (в том числе после рестарта контейнера). Решение принимается однократно:

```powershell
# Одобрить: Run возобновится из сохранённой беседы, вызов пройдёт через ToolGate/Ledger
uv run runtime approve <hitl_id>
uv run runtime inbox                 # теперь pending verification с receipt (tool, args, read_back)
uv run runtime confirm <verification_hitl_id>
uv run runtime status <run_id>       # completed, output — валидный отчёт
uv run runtime audit <run_id>        # hitl.resolved -> ledger.claimed -> ledger.completed -> tool.called -> hitl.requested -> hitl.resolved

# Или отклонить Approval: MCP не вызывается, модель получает «Отклонено человеком…», Run — completed с отказом
uv run runtime reject <hitl_id> --comment "не сохранять"
uv run runtime status <run_id>

# Отклонить receipt verification: Run — failed с причиной verification_rejected
uv run runtime confirm <verification_hitl_id> --reject --comment "неверная запись"

# Повторное решение по той же заявке -> 409
uv run runtime approve <hitl_id>

# Проверить граф знаний после approve
docker compose --profile s4 exec -T mcp-memory sh -c "cat /data/memory.jsonl"
```

После успешного `non_idempotent_write` создаётся HITL `kind=verification` с `payload`
`{tool, args, read_back: {outcome, result}, reason, idempotency_key}` (receipt); Run остаётся
`waiting_hitl`, пока человек не подтвердит `confirmed: true` (Run возобновляется и доходит до
`completed`) или не отклонит `confirmed: false` (Run `failed` с `error.code =
"verification_rejected"` и причиной в message). Рестарт в ожидании verification не создаёт
дубль HITL-запроса и не повторяет запись (`memory.jsonl` — одна запись, Ledger `completed`,
`attempt=1`).

TTL по умолчанию 24 часа: просроченная pending-заявка любого вида (`approval`, `input`,
`verification`) переходит в `expired` (audit `hitl.expired`), Run — в `failed` с
`error.code = "hitl_expired"`, а поздний `approve`/`reject`/`answer`/`confirm` возвращает
`409`. Если такой write-вызов делегирован координатором (раздел 3.4), в `waiting_hitl`
остаются оба Run — ребёнок и родитель, pending Approval один (у ребёнка); решение по нему
возобновляет/завершает ребёнка, а родитель с маркером `delegation_hitl` ожидает отдельного
resume родителя (вне тикета #8). Подробности — [ADR 0013](docs/adr/0013-durable-approval-resume.md)
и [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md).

### 4.3. Чтение графа знаний

Пока граф пуст, но read-инструменты разрешены. Задача вида «прочитай граф знаний» приведёт к вызову `read_graph`/`search_nodes`/`open_nodes`, Run завершится `completed`, а в аудите появится `tool.called`.

### 4.4. Запрещённые инструменты

Модель видит только разрешённые `config/tools.yaml` инструменты, выбранные профилем (`mcp_servers`/`tools`). Удаление/изменение сущностей (`delete_entities`, `delete_observations`, …), запись файлов (`write_file`, `edit_file`, …) и любые Tool вне выбора профиля скрыты. Даже если модель назовёт скрытый Tool, MCP не вызывается: модель получает структурированный отказ `{tool, code, message, next_action}`, а в аудит пишется `policy.denied` (`unknown_tool` для незарегистрированного или `not_selected_by_profile` для известного, но не выбранного Tool).

### 4.5. Input-required: вопрос человеку через `ask_human`

Встроенный runtime-Tool `ask_human(question)` включается в Agent Profile явным именем (`tools: [ask_human]`; в демо-профилях `agent.profile.default` из раздела 3.2 и `agent.profile.operator` из раздела 3.4 он уже выбран, поэтому и агент по умолчанию, и оператор multi-agent стенда могут задать вопрос человеку). Со scripted stub используйте задачу с маркером `S4_ASK:<token>`:

```powershell
uv run runtime run "S4_ASK:demo: ask the operator for the value" --key demo-ask-1
uv run runtime status <run_id>       # waiting_hitl
uv run runtime inbox                 # pending HITL kind=input, tool_name=ask_human, payload.question
# рестарт контейнера в waiting_hitl не теряет вопрос и не создаёт дубль HITL
uv run runtime answer <hitl_id> "demo-answer"
uv run runtime status <run_id>       # completed, output содержит ответ человека
uv run runtime audit <run_id>        # run.created -> hitl.requested -> hitl.resolved (decision=answered)
```

Ответ передаётся как `POST /hitl/{id}/resolve {"text": "..."}` (CLI `runtime answer <hitl_id> "<text>"`); повторный ответ → `409`, TTL 24 часа → `expired` и Run `failed`/`hitl_expired`. Модель получает ответ как tool result и продолжает беседу с того же места; `message_history` и `conversation` хранятся в `runs`. Подробности — [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md).

### 4.6. Трейсинг Langfuse (`S5b`)

Трейсинг полностью опционален и по умолчанию выключен. Включение — только через env/`.env`:

```powershell
# .env
LANGFUSE_TRACING_ENABLED=true
LANGFUSE_HOST=https://cloud.langfuse.com   # или https://us.cloud.langfuse.com / https://jp.cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_CAPTURE_CONTENT=false            # по умолчанию: содержимое сообщений не отправляется
docker compose --profile s5 up -d --build --wait
```

Спаны уходят по OTLP/HTTP на `{LANGFUSE_HOST}/api/public/otel/v1/traces` с заголовком `Authorization: Basic base64(public:secret)` и `x-langfuse-ingestion-version: 4` (реалтайм-ингест Langfuse v4). Если задать `LANGFUSE_TRACING_ENABLED=true`, но оставить host или любой из ключей пустым либо указать невалидный host, трейсинг деградирует в no-op с warning в лог (без значений секретов): стенд всё равно стартует, а Runs выполняются. С выключенным флагом не создаются ни OTel-провайдер, ни экспортёр, ни инструментация Pydantic AI.

Что видно в Langfuse Cloud (все сегменты Run имеют один trace id, вычисленный из `run_id`, поэтому пауза/resume/рестарт и HITL-ожидания не распадаются на разные трейсы):

- `run` — настоящий корневой спан трейса первого сегмента Run (`run.id`, `task.id`, `run.agent.id`, `run.resumed=false`, `isRootObservation=true`); при resume создаётся дочерний `run` с `run.resumed=true` в том же трейсе;
- `invoke_agent agent-<id>` → `chat <model>` (usage `gen_ai.usage.input_tokens`/`output_tokens`, определения Tool) → `execute_tool <tool>` (`tool.name`, `tool.risk_tier`, `run.id`, `task.id`, `ledger.replayed`: `false` при выполнении записи и `true` при replay из Ledger);
- `hitl.request` — дочерний спан корневого `run` при создании pending-запроса (`approval`/`input`/`verification`, `hitl.kind`, `hitl.request_id`, `tool.name`, `run.id`, `task.id`); идемпотентный повтор запроса спан не дублирует;
- `hitl.wait` — дочерний спан корневого `run` при решении, истечении TTL, отмене Run (закрытые pending HITL получают `hitl.outcome=cancelled`) или восстановлении уже истёкшего запроса с осиротевшим Run (без дублей между путями) с реальными временными метками ожидания (`start_time=created_at`, `end_time=resolved_at|now`), `hitl.outcome` (`approved`/`rejected`/`answered`/`confirmed`/`expired`/`cancelled`), `hitl.waited_s`, `hitl.kind`, `tool.name`, `run.id`, `task.id`. Корневой span `run` получает детерминированные trace/span id явно через одноразовый tracer с фиксированным id generator (без глобальных ContextVar и мутации id generator провайдера); список уже выпущенных корней ограничен 1024 ключами.

Содержимое сообщений, аргументов Tool, результатов и финального ответа по умолчанию не экспортируется (`LANGFUSE_CAPTURE_CONTENT=false`): Pydantic AI получает `include_content=false`/`include_binary_content=false`/`include_message_history=false`, а HITL-спаны содержат только ID/виды/имена/времена. `LANGFUSE_CAPTURE_CONTENT=true` явно разрешает отправку содержимого, включая binary content (`include_binary_content=true`; структурные `gen_ai.input.messages`/`output.messages` без текста при `false` остаются — это метаданные). Не кладите секреты в текст задач, если включаете захват содержимого.

Ошибки экспорта не ломают Run: экспорт идёт в фоне `BatchSpanProcessor`, сетевые/HTTP-ошибки Langfuse логируются и дропают батч, а адаптер дополнительно изолирует вызовы телеметрии. При остановке процесса lifespan делает ограниченный по времени `force_flush`/`shutdown` (не блокирует остановку недоступным Langfuse). Стенд без ключей/с выключенным флагом проверяется детерминированными unit-тестами и e2e `tests/e2e/test_s5_tracing.py`.

Живая проверка трейса в Langfuse Cloud (опционально, нужен проект Langfuse и ключи):

```powershell
docker compose --profile s5 up -d --build --wait
uv run pytest -m tracing
```

`tests/tracing/test_live_langfuse.py` читает настройки через `load_settings` (env важнее `.env`) и пропускается, если настройки не загружаются, `LANGFUSE_TRACING_ENABLED` не `true` или ключи/host пусты. Первый сценарий отправляет read Run, ждёт появления трейса через Langfuse Observations API v2 и проверяет по каждому observation/типу спана: `run.id`/`task.id`/`run.resumed` на корневом `run`, `tool.name`/`tool.risk_tier`/`run.id`/`task.id` на tool-observations, usage и отсутствие маркера содержимого при `LANGFUSE_CAPTURE_CONTENT=false`. Второй сценарий (при scripted LLM stub `LLM_BASE_URL` и `memory` в `MCP_SERVERS`) проводит approval → verification через API и проверяет по конкретным observations `hitl.request`/`hitl.wait` (`hitl.kind`/`hitl.outcome`/`hitl.request_id`/`hitl.waited_s`/`tool.name`) и tool `create_entities` (`tool.risk_tier=non_idempotent_write`, `ledger.replayed`); иначе он пропускается с явной причиной. Детерминированные хелперы проверки observations и их unit-тесты (`tests/unit/test_langfuse_observations.py`) не требуют живого Langfuse. Если Langfuse Cloud изменит схему auth для прямого OTLP (например, потребует Bearer + `langfuse-project-id`), это правится в одной функции `langfuse_otlp_headers` (ADR 0016).

### 4.7. Отмена Run, graceful shutdown, JSON-логи и мини-eval (`S5c`)

**Отмена.** Run можно отменить в любой момент:

```powershell
# CLI (тонкий HTTP-клиент) или HTTP API
uv run runtime run "Прочитай заметки в /data и сохрани сущности в граф знаний" --key cancel-demo-1
uv run runtime status <run_id>        # queued/running/waiting_hitl
uv run runtime cancel <run_id>        # 200, status=cancelled, finished_at заполнен
# curl.exe -s -X POST http://127.0.0.1:8000/runs/<run_id>/cancel
```

- Отменяются `queued`, `running` и `waiting_hitl` Run: статус атомарно становится `cancelled`, `output`/`error` пусты, `finished_at` заполнен; пишется audit `run.cancelled` (`actor=user`, payload `{status, agent_id}`).
- Pending HITL-запросы Run закрываются статусом `cancelled` (`GET /hitl?status=cancelled`), `GET /hitl?status=pending` их больше не показывает, поздний `resolve` возвращает `409`, а в трейсе пишется `hitl.wait` с `hitl.outcome=cancelled`. Статус `cancelled` — намеренное расширение базовых статусов HITL (`pending`/`resolved`/`expired`) из спецификации #1 (см. ADR 0017 и GLOSSARY «Cancelled HITL»).
- Claimed Lease Ledger этого Run освобождается в той же транзакции (`owner_id=NULL`, `lease_expires_at` = момент отмены): следующий takeover сразу выполняет read-after-crash (см. раздел 7.1).
- Воркер раз в ~0.25 с сверяет durable-статус выполняемого Run; при `cancelled` он отменяет задачу агента (включая MCP/Ledger-шаг, который освобождает Lease в `except CancelledError`) и не перезаписывает терминальный статус результатом/ошибкой/паузой. Работает и когда отмену делает другой контейнер (`agent-operator` → `agent-default` в `s2.5`).
- Терминальный Run (`completed`/`failed`/`budget_exceeded`/`cancelled`) отменить нельзя → `409`; неизвестный id → `404`; невалидный UUID → `422`.
- A2A `CancelTask` (`POST /a2a` на внутреннем `:8001`, операция `CancelTask` с `A2A-Version: 1.0`) отменяет Run своей задачи и возвращает `TASK_STATE_CANCELED` (`GetTask`/повторный `SendMessage` видят тот же статус через Postgres TaskStore).

**Graceful shutdown.** При `docker compose stop agent-runtime` (или `agent-operator` в `s2.5`) контейнер получает `SIGTERM`: lifespan выставляет `stop_event`, ждёт завершения текущей операции до 10 с, а по таймауту отменяет задачу воркера. Прерванный `queued` Run возвращается в `queued`, прерванный resume — в `waiting_hitl`, `ToolGate` освобождает Lease, heartbeat останавливается; после `up -d --wait` Run продолжает обрабатываться (или остаётся ждать HITL) и не зависает. Проверка:

```powershell
docker compose --profile s5 stop agent-runtime
docker compose --profile s5 up -d --wait
uv run runtime status <run_id>        # не завис в running; queued/waiting_hitl/completed
```

**Структурные JSON-логи.** Логи пишутся через `structlog`; stdlib-логи `uvicorn*`/`alembic`/`sqlalchemy.engine` и сторонних библиотек проходят тот же processor chain (`ProcessorFormatter`). Процесс пишет по одной JSON-строке на событие в stderr (`docker compose logs`): обязательные поля `timestamp`, `level`, `logger`, `event`, `run_id` (`null` вне Run) и безопасные метаданные (`agent_id`, `tool_name`, `error_code`, `error_type`, `steps`/токены, `hitl_request_id` и т.п.) со стабильными event-ключами. Сообщения/ответы, текст задач, содержимое заметок, аргументы/результаты Tool, секреты и тексты исключений в логи не попадают (для исключений пишется только `exception_type`).

```powershell
docker compose --profile s5 logs --no-color agent-runtime | Select-String "<run_id>"
# {"timestamp":"2026-...Z","level":"info","logger":"agent_runtime.application.run_service","event":"run_submitted","run_id":"...","agent_id":"default","created":true,"status":"queued"}
```

**Мини-eval (`pytest -m llm`).** `tests/llm/test_live_deepseek.py` содержит 4 фиксированные задачи по демо-заметкам (`books`, `travel`, `recipes`, `all-notes`). Для каждой проверяются: `completed` Run, вызов ожидаемого инструмента чтения (`read_text_file` в audit `tool.called`), валидный по `NOTES_OUTPUT_SCHEMA` `output`, точные цитаты из разрешённых файлов заметок и ненулевой usage. Без `LLM_API_KEY` или при `LLM_BASE_URL` на локальный stub тесты пропускаются; сбор (`uv run pytest --collect-only -m llm`) работает без ключа. Для прогона поднимите `--profile s5` с живым DeepSeek в `.env` и заведённым `agent.profile.default` (раздел 3.2), затем `uv run pytest -m llm`.

## 5. Сценарий B — без ключа DeepSeek (scripted stub)

В репозитории есть OpenAI-совместимый stub, который воспроизводит детерминированные ответы и tool calls. Он реагирует на маркеры в тексте задачи:

- обычный текст — чтение заметок и валидный результат по демо-схеме;
- `MINIMAL_OUTPUT` — ответ формы минимальной схемы (`answer`, `confidence`) для второго Agent Profile;
- `RETRY_OUTPUT` — первый ответ не проходит `output_schema`, после ошибки валидации модель возвращает валидный результат;
- `INVALID_OUTPUT` — всегда невалидный ответ → `failed`/`invalid_output` с сохранёнными usage/history;
- `S2_WRITE_APPROVAL` — `search_nodes` + `create_entities` → `waiting_hitl` (а в составе `COORDINATE_DELEGATE ...` — `waiting_hitl`/`input-required` и у ребёнка, и у родителя);
- `S2_READ` — `read_graph` + `read_text_file` → `completed`;
- `S2_DENIED` — попытка вызвать `delete_entities` и `write_file` → структурированный отказ;
- `S2_NUL_WRITE` — write с `\u0000` в аргументах → проверка санитизации;
- `S4_WRITE:<token>` — `create_entities` для `S4Entity-<token>` → Approval → после approve запись через Ledger и receipt `verification` → `waiting_hitl`; после `confirm` модель получает read-back и возвращает отчёт, после reject Approval видит «Отклонено человеком» и возвращает отчёт об отказе;
- `S4_ASK:<token>` — `ask_human` с вопросом → HITL `input`; после `runtime answer` модель получает ответ и возвращает отчёт с ним;
- `FORCE_TEXT` — свободный текст без output-tool → `failed`/`invalid_output`.

### 5.1. Автоматический e2e-прогон

Терминал 1 — поднять stub:

```powershell
uv run python -m tests.support.llm_stub --port 18089
```

Терминал 2 — поднять стенд, указав контейнеру адрес stub на хосте:

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp"
docker compose --profile s2.5 up -d --build --wait
uv run pytest -m e2e
```

Если stub не запускать вручную, e2e-тесты сами поднимают его внутри pytest на порту `18089` (тогда отдельный процесс stub не нужен). Второй вариант предпочтительнее:

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp"
docker compose --profile s2.5 up -d --build --wait
uv run pytest -m e2e
```

Nacos-e2e (`tests/e2e/test_s25_nacos.py`) читает Nacos-переменные из окружения или `.env`, создаёт/читает конфиг через Console API Nacos, затем останавливает и возвращает реальный контейнер `nacos`, проверяя `/ready` `200`/`503`, `/health` `200` и отказ нового Run с `nacos_unavailable`. `tests/e2e/conftest.py` перед e2e-набором заводит демо-конфигурацию заметок (Prompt/Skills/Agent Profile) в реальном Nacos через Console API (draft → review → publish), используя фикстуры только из `tests/support/fixtures.py`.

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

# HITL-делегирование: Coordinator → default → create_entities Approval
uv run runtime run "COORDINATE_DELEGATE agent=default task=S2_WRITE_APPROVAL: save Dune" --agent coordinator --key stub-coord-hitl-1
uv run runtime status <parent_run_id>
uv run runtime inbox
uv run runtime audit <parent_run_id>

# S4a Durable Approval: approve/reject и resume (нужен профиль s4 с mcp-memory)
uv run runtime run "S4_WRITE:demo: save the entity to the knowledge graph" --key stub-s4-1
uv run runtime status <run_id>       # waiting_hitl
uv run runtime inbox                 # взять hitl_id
uv run runtime approve <hitl_id>     # completed; или reject <hitl_id> --comment "..."
uv run runtime audit <run_id>        # hitl.resolved + ledger.*
```

Для возврата к живому DeepSeek уберите временные `LLM_*` из окружения оболочки и пересоздайте агентские контейнеры `s2.5`:

```powershell
Remove-Item Env:LLM_BASE_URL, Env:LLM_API_KEY
docker compose --profile s2.5 up -d --force-recreate agent-operator agent-default agent-minimal
```

## 6. Проверка append-only аудита

Попытка `UPDATE`/`DELETE` от роли приложения должна завершиться `permission denied`:

```powershell
docker compose --profile s2.5 exec -T postgres sh -c 'PGPASSWORD=$POSTGRES_APP_PASSWORD psql -U $POSTGRES_APP_USER -d $POSTGRES_DB -c "DELETE FROM audit_events;"'
```

Ожидаемо:

```text
ERROR:  permission denied for table audit_events
```

`SELECT` и `INSERT` для этой роли разрешены — именно так runtime пишет аудит.

## 7. Реестр инструментов и Policy

Файл `config/tools.yaml` — единственный источник правды для Tool и состава MCP-серверов; эндпоинты серверов задаются env `MCP_SERVERS` (пары `id=url` или JSON-объект). Серверы и Tool не захардкожены в ядре:

- `risk_tier`: `read_only | idempotent_write | non_idempotent_write | human_only`;
- `policy`: `allow | deny | require_approval | human_only`;
- `verify`: верификатор для write в формате `server.tool` (например `memory.open_nodes` для `create_entities`/`add_observations`; для `ledgerstub.stub_write` — `ledgerstub.read_back`). Используется read-after-crash при takeover просроченного Lease и для общего контракта `{"found": bool}`.

Правила:

- Tool вне реестра → `deny` (deny-by-default) и модели не показывается.
- Tool вне выбора профиля (`mcp_servers`/`tools`) скрыт, даже если разрешён в git; попытка вызова даёт `policy.denied`/`not_selected_by_profile`.
- `allow` → показывается и исполняется, аудит `tool.called`.
- `require_approval` → показывается, но вызов создаёт pending HITL, Run → `waiting_hitl`, MCP не вызывается.
- `deny` / `human_only` → не показывается и не исполняется; попытка вызывает структурированный отказ и `policy.denied`.

После правки `config/tools.yaml` пересоберите образ runtime (файл копируется в образ при сборке):

```powershell
docker compose --profile s2.5 up -d --build --wait
```

## 7.1. Ledger: один эффект на Idempotency key

Ledger включается для MCP-backed write Tool с `risk_tier` `idempotent_write`/`non_idempotent_write` после `ToolGate.authorize_call`/Approval: `Policy → claim → (read-after-crash при takeover) → вызов MCP → complete/fail`. Read-only вызовы и runtime-owned `delegate_to_agent` (у него собственная A2A-идемпотентность и HITL-делегирование) в `tool_ledger` не попадают; неодобренный `require_approval` по-прежнему останавливает Run до claim.

- **Ключ и типы:** `sha256(canonical_json({task_id, tool_name, args}))` (тип `LedgerKey`, отдельно от бизнес-ключа задачи `IdempotencyKey`/`runs.task_id`), где `task_id` — бизнес-ключ `POST /runs` (`runs.task_id`), а `run_id` в формулу не входит. `canonical_json` сортирует ключи рекурсивно, использует компактные разделители `(",", ":")`, сохраняет UTF-8, запрещает `NaN`/`Infinity` и экранирует NUL как `\u0000`; `args_hash` (`ArgsHash`) — SHA-256 канонических аргументов; `owner_id` типизирован как `LeaseOwnerId`.
- **Строка `tool_ledger`** (миграция `0006`): `idempotency_key` PK, `run_id` (FK, метаданные текущего владельца Lease), `task_id`, `tool_name`, `args_hash`, `status` (`claimed | completed | failed | uncertain`), `owner_id`, `attempt`, `lease_expires_at`, `result`/`error` JSONB, `claimed_at`, `completed_at`. Restricted-роль приложения получает `SELECT, INSERT, UPDATE`; унаследованный из `0002` `DELETE` (и `TRUNCATE`/`REFERENCES`/`TRIGGER`, права `PUBLIC`) явно отозван и проверяется через `psql` (`permission denied`).
- **Lease и переходы:** claim — `INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`; TTL по умолчанию 60 с; heartbeat (каждую треть TTL с момента claim, включая recovery-верификацию и вызов MCP, и вручную) продлевает Lease только текущему `owner_id` и всегда останавливается в `finally` на всех путях; `complete`/`fail`/`mark_uncertain` принимаются только от владельца из `claimed`; просроченный Lease перехватывается атомарным `UPDATE … WHERE status='claimed' AND lease_expires_at < now() RETURNING` с `attempt+1`, новым `owner_id` и `recovering=True`; повтор после `completed` возвращает сохранённый `result` без вызова MCP и пишет audit `ledger.replayed`; активный чужой Lease даёт модели структурированный отказ `ledger_in_progress`, `failed`/`uncertain` — `ledger_failed`/`ledger_uncertain` без автоматического повтора. `failed` ставится только при подтверждённой ошибке (`ToolFailed` → `ConfirmedToolFailure`; `error_code=tool_execution_failed`, `error_type`) с пробросом исходного исключения; неоднозначные транспортные/таймаутные ошибки и ошибка сериализации успешного результата переводят ключ в `uncertain` (`tool_outcome_uncertain`/`tool_result_not_serializable`) и никогда не помечаются `failed`. `result`/`error` санитизируются от NUL перед записью в `jsonb`.
- **Read-after-crash (`WriteVerifier`):** при takeover просроченного `claimed` ключа `ToolGate` до вызова MCP запускает верификатор из `verify` реестра под уже работающим heartbeat (`WriteVerifier.verify(run_id, tool_name, verifier, args)` → `VerificationOutcome`: `applied | not_applied | unknown`, `VerificationResult.result` — опциональный read-back); ошибка верификатора логируется с `run_id`/`tool_name`/`verifier` без аргументов/секретов. `applied` → `complete` под новым владельцем с read-back результатом, MCP не вызывается (`ToolExecution(invoked=False)`, без `tool.called`); `not_applied` → обычный вызов MCP под тем же ключом с новым `attempt` и Lease; `unknown` → `mark_uncertain`, pending HITL-эскалация и пауза Run, без вызова MCP и без авто-повтора. Tool без `verify` в реестре, без настроенного верификатора, с ошибкой транспорта/верификатора, невалидными аргументами или частичным/неоднозначным read-back трактуется как `unknown`. `McpWriteVerifier` (infrastructure) через инжектируемый `McpReadCaller` (production — `PydanticAIMcpReadCaller` через `MCPToolset.direct_call_tool` и `MCP_SERVERS` с ограниченным таймаутом чтения по умолчанию 10 с) при исключении пишет структурированный warning с `run_id`/`tool_name`/`verifier` (без аргументов/секретов) и возвращает `unknown`; для `add_observations`/`create_entities` вызывает `open_nodes` с `{"names": [...]}` и сравнивает наблюдения/сущности (все → `applied` с read-back, ничего → `not_applied`, частично/несовпадение → `unknown`); для остальных write Tool поддерживает контракт ответа `{"found": bool}` (JSON-текст ответа декодируется).
- **Эскалация `uncertain` в HITL:** `HitlService.request_verification` принимает типизированный `LedgerKey` и создаёт идемпотентный pending HITL `kind=verification` (уникальность `(run_id, kind, tool_call_id)`; fallback `tool_call_id = ledger:<idempotency_key>` без id модели), TTL 24 ч, payload `{tool, args, reason, error_code, idempotency_key}` (NUL-санитизирован, ключ сериализуется в строку); `ToolGate` пишет audit `hitl.requested` только при создании. `ToolGate` вызывает `mark_uncertain` без подавления `LedgerLeaseConflictError`: при конфликте Lease HITL не создаётся, ключ не остаётся `claimed`, а ошибка пробрасывается. `ToolGateToolset` передаёт `ctx.tool_call_id` в `execute_write`. Любой `uncertain` (unknown при recovery, неоднозначное исключение вызова, несериализуемый успешный результат) переводит ключ в `uncertain` с `error_code` (`verification_unknown`/`tool_outcome_uncertain`/`tool_result_not_serializable`), создаёт verification HITL и поднимает `LedgerUncertainError`: `PydanticAIAgentRunner` возвращает `AgentPausedOutcome` с маркером `conversation.ledger_uncertain` (`tool_name`, `idempotency_key`, `error_code`, `hitl_request_id`, `message`; в JSON строки только при сериализации) и нулевым `usage`, `RunWorker` переводит Run в `waiting_hitl`; Run не падает с `internal_error`.
- **Аудит:** `ledger.claimed`, `ledger.completed`, `ledger.failed`, `ledger.uncertain`, `ledger.replayed` (actor `runtime`, tool_name, task_id, payload только `{idempotency_key, attempt, status}` и `error_code` для `failed`/`uncertain`) видны в `GET /runs/{id}/audit` и `runtime audit <id>`; сырые аргументы, результат и текст ошибки в payload не попадают. Цепочка первого write-вызова: `run.created → ledger.claimed → ledger.completed → tool.called` (`complete` пишется до `tool.called`, чтобы конфликт Lease не оставлял `tool.called` без исхода Ledger); повтор: дополнительно `ledger.replayed`; подтверждённая ошибка: `ledger.claimed → ledger.failed` без `tool.called`; неоднозначная ошибка: `ledger.claimed → ledger.uncertain → hitl.requested`; recovery `applied`: `ledger.claimed (attempt+1) → ledger.completed (attempt+1)` без `tool.called`; recovery `not_applied`: `ledger.claimed (attempt+1) → ledger.completed/failed/uncertain (attempt+1)`.
- **Проверка данных:** `docker compose --profile s3 exec -T postgres sh -c 'PGPASSWORD=$POSTGRES_APP_PASSWORD psql -U $POSTGRES_APP_USER -d $POSTGRES_DB -c "SELECT task_id, tool_name, status, attempt, result FROM tool_ledger ORDER BY claimed_at DESC LIMIT 5;"'`.
- **E2E S3a** (отдельная тестовая политика `config/tools.s3-test.yaml`: production-реестр + `ledgerstub`/`stub_write: allow`; управляемый MCP stub `tests/support/mcp_stub.py` на `host.docker.internal:18091`):

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp,ledgerstub=http://host.docker.internal:18091/mcp"
$env:TOOLS_CONFIG_PATH = "config/tools.s3-test.yaml"
docker compose --profile s3 up -d --build --wait
uv run pytest -m e2e tests/e2e/test_s3_ledger.py
```

Тест временно публикует в Nacos `agent.profile.default` с `tools: [stub_write]` и восстанавливает демо-профиль; после каждого успешного `stub_write` (`non_idempotent_write`) он подтверждает post-action `verification` через API, а затем проверяет повтор (один вызов MCP, replay, `ledger.replayed`, CLI `audit`), параллельные вызовы в одном ходе модели (один side effect, у второго `ledger_in_progress`), NUL-аргументы/результат и строку `tool_ledger` через `psql` под restricted-ролью, запрет `DELETE` для роли приложения, реальные SQL-инварианты `PostgresLedgerRepository` через e2e-пробу в контейнере `agent-runtime`, cross-run replay одного бизнес-ключа в другом агенте (`AGENT_ID=s3second`) и read-after-crash через `ledgerstub.read_back` (crash-after-effect → `applied` с read-back без повторного `stub_write`; crash-before-effect → `not_applied` → один повтор с `attempt+1`; ambiguous read-back `set_read_back_unknown(True)` → `uncertain`, Run `waiting_hitl`, pending HITL `verification`, audit `run.created → ledger.claimed → ledger.uncertain → hitl.requested` с `attempt=2`, без вызова `stub_write`; `confirmed` для унаследованной `uncertain`-эскалации возвращает `422`, заявка остаётся pending, повторный `POST /runs` не меняет Run). Миграция `0006` обратима: `alembic downgrade 0005_run_parent` / `alembic upgrade head` внутри `agent-runtime`.

## 8. API и CLI — шпаргалка

### HTTP API (`http://127.0.0.1:8000`)

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/health` | liveness (всегда `200`, пока процесс жив) |
| `GET` | `/ready` | готовность Postgres + Nacos + MCP-серверов, выбранных профилем контейнера (`mcp_<server_id>`), `503` если что-то недоступно |
| `POST` | `/runs` `{agent_id?, task, idempotency_key}` | создать Task/Run: `202` новый, `200` повторный ключ в рамках агента, `422` невалидный `agent_id`/`task`, `503` `nacos_unavailable`/`mcp_server_unavailable` или структурированная ошибка конфигурации (`agent_profile_not_found`/`agent_profile_invalid`/`output_schema_invalid`/`prompt_not_found`/`skill_not_found`/`prompt_variable_missing`/`skill_invalid`) |
| `GET` | `/runs/{run_id}` | `agent_id`, статус, `output` (валидированный JSON-объект по `output_schema`), `usage`, `error` |
| `POST` | `/runs/{run_id}/cancel` | отменить `queued`/`running`/`waiting_hitl` Run: `200` с обновлённым Run (`status=cancelled`), pending HITL → `cancelled`, Lease освобождён, audit `run.cancelled`; `404` неизвестный, `409` уже терминальный, `422` невалидный UUID |
| `GET` | `/runs/{run_id}/audit` | упорядоченная цепочка Audit event Run |
| `GET` | `/hitl?status=pending` | очередь HITL-запросов (`status`: `pending`/`resolved`/`expired` + намеренно расширенный `cancelled`) |
| `POST` | `/hitl/{hitl_id}/resolve` `{approved: bool, comment?}` / `{text: string}` / `{confirmed: bool, comment?}` | однократное kind-специфичное решение: Approval (`approved`), input-required (`text`), verification (`confirmed`); `200` с обновлённой заявкой; `404` неизвестный id, `409` уже решено или истекло, `422` невалидное тело или kind не подходит телу |

Пример через `curl.exe`:

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/runs -H "Content-Type: application/json" `
  -d '{"agent_id":"default","task":"S2_WRITE_APPROVAL: save Dune to memory","idempotency_key":"curl-demo-1"}'
curl.exe -s http://127.0.0.1:8000/runs/<run_id>
curl.exe -s http://127.0.0.1:8000/hitl?status=pending
curl.exe -s -X POST http://127.0.0.1:8000/hitl/<hitl_id>/resolve -H "Content-Type: application/json" `
  -d '{"approved":true,"comment":"ok"}'
curl.exe -s -X POST http://127.0.0.1:8000/hitl/<hitl_id>/resolve -H "Content-Type: application/json" `
  -d '{"approved":false,"comment":"no"}'
curl.exe -s -X POST http://127.0.0.1:8000/hitl/<hitl_id>/resolve -H "Content-Type: application/json" `
  -d '{"text":"ответ человека"}'
curl.exe -s -X POST http://127.0.0.1:8000/hitl/<hitl_id>/resolve -H "Content-Type: application/json" `
  -d '{"confirmed":true,"comment":"ok"}'
curl.exe -s -X POST http://127.0.0.1:8000/runs/<run_id>/cancel
curl.exe -s http://127.0.0.1:8000/runs/<run_id>/audit
```

### CLI

CLI — тонкий HTTP-клиент (можно запускать на хосте через `uv run runtime ...` или внутри контейнера `docker compose --profile s2.5 exec agent-operator runtime ...`; для профилей s0–s2 используется `agent-runtime`). Базовый URL задаётся `--url` или `AGENT_RUNTIME_URL`.

| Команда | Действие |
|---|---|
| `runtime health` | проверить `/health` и `/ready` |
| `runtime run "<текст>" [--key <key>] [--agent <agent_id>]` | отправить Task и напечатать `run_id`/`status` |
| `runtime status <run_id>` | показать JSON Run |
| `runtime cancel <run_id>` | отменить Run (`POST /runs/{run_id}/cancel`; `409` для терминального → код возврата 1) |
| `runtime audit <run_id>` | показать цепочку Audit event |
| `runtime inbox` | показать pending HITL-очередь |
| `runtime approve <hitl_id> [--comment <text>]` | одобрить Approval (однократно; повтор/истечение → код возврата 1) |
| `runtime reject <hitl_id> [--comment <text>]` | отклонить Approval (MCP не вызывается, модель получает «Отклонено человеком…») |
| `runtime answer <hitl_id> "<text>"` | ответить на вопрос input-required (однократно; повтор → код возврата 1) |
| `runtime confirm <hitl_id> [--reject] [--comment <text>]` | подтвердить receipt verification (`--reject` — отклонить, Run `failed`/`verification_rejected`) |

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
uv run pytest                 # детерминированные unit-тесты по умолчанию, без сети/DeepSeek/Docker/Langfuse
uv run pytest -m e2e          # e2e-тесты против поднятого s2.5/s5-стенда (со stub)
uv run pytest -m llm          # мини-eval на живом DeepSeek (4 фиксированные задачи); пропускается без LLM_API_KEY
uv run pytest -m tracing      # живой Langfuse Cloud; пропускается без LANGFUSE_* и флага
```

E2E-набор проверяет S0, S1, S2, S2.5a-1, S2.5a-2, S2.5a-3, S2.5a-4, S2.5b-5, S2.5b-6, S2.5b-6a, S2.5b-7 и S2.5b-8: HITL-делегирование (`tests/e2e/test_s25_hitl_delegation.py`: Coordinator → `default` write Approval → `waiting_hitl`/`TASK_STATE_INPUT_REQUIRED`, пауза родителя без обхода Approval и без второго хода модели, pending HITL ребёнка с аргументами/TTL через API и CLI, пустой `memory.jsonl`, audit parent/child, идемпотентный повтор A2A/`POST /runs`, сохранение после рестарта `agent-default`/`agent-coordinator`); Coordinator/A2A (`tests/e2e/test_s25_coordinator_delegation.py`: локальный/внешний агент, идемпотентность, ошибки); A2A: Agent Card из Nacos Agent Registry (draft→submit→publish, нормализация, динамическое обновление, ошибки `agent_card_not_found`/`agent_card_invalid`/`nacos_unavailable`), внутренний порт без публикации, `SendMessage`→Run/artifact, `GetTask`, идемпотентность `messageId`/metadata, write→`input-required` без MCP-записи, сохранение A2A-задачи после рестарта контейнера; см. `tests/e2e/test_s25_a2a_server.py`): multi-agent compose (`agent-operator`/`agent-default`/`agent-minimal` из одного образа, только оператор публикует loopback-порт), readiness каждого контейнера по его профилю, маршрутизацию `POST /runs` по `agent_id` (включая дефолт оператора и идемпотентность в рамках агента), разделение воркеров (остановленный `agent-minimal` оставляет свой Run `queued`, другие агенты его не забирают), readiness (database, `mcp_<server_id>` по выбору профиля, nacos), валидированный JSON-результат по JSON Schema профиля, идемпотентность (включая область `(agent_id, task_id)`), allowlist инструментов, write → `waiting_hitl`, пустой `memory.jsonl`, pending HITL, структурированный отказ, NUL-санитизацию, audit-цепочку, запрет `UPDATE`/`DELETE` для роли приложения; Nacos: создание/чтение конфига через Console API, `/ready` `200`; остановку Nacos → `/ready` `503`, `/health` `200` и `503 nacos_unavailable` на `POST /runs`; возврат Nacos → снова `/ready` `200`; Prompt/Skill/Agent Profile через API Nacos (жизненный цикл draft → review → publish, ZIP Skill с `SKILL.md` и опциональным файлом), композицию инструкций в stub, смену Prompt/Schema в Nacos только для новых Runs, закреплённую версию, снимок в `runs.profile_snapshot` (включая `output_schema`, `output_schema_sha256`, `model`, `required_servers` и `tool_decisions`), audit без текстов и полной схемы, `agent_id` в `GET /runs/{id}`, структурированные ошибки отсутствующего/невалидного профиля, схемы (`output_schema_invalid`), промпта, неизвестного сервера/Tool и секретных полей (`agent_profile_invalid`); два Agent Profile с разными JSON Schema и разными Prompt/Skills работают без изменения кода и возвращают `output` своей формы; retry после ошибки схемы и `INVALID_OUTPUT` → `failed`/`invalid_output` с сохранёнными usage/history; рекурсивная/неподдерживаемая схема отклоняется на `POST /runs` с `503`/`output_schema_invalid`; профиль с ограниченным набором Tool и другой моделью (`deepseek-alt-model`, `temperature`, `thinking`) работает, скрытые Tool отсутствуют в запросе к модели, неизвестный/запрещённый Tool не даёт доступа, `require_approval` из профиля не ослабляется, снимок и audit содержат модель и решения Policy по Tool. Юнит-гард `tests/unit/test_no_instructions.py` проверяет отсутствие инструкций, имени `notes_agent` и удалённого `NotesReport`/`domain/reports` в `src/`, `config/` и `examples/`.

S3a Ledger (`tests/e2e/test_s3_ledger.py`, профиль `s3` с `config/tools.s3-test.yaml` и управляемым MCP stub) проверяет повторный/параллельный write через HTTP API: один MCP-вызов/один side effect, replay с `ledger.replayed`, отказ `ledger_in_progress` при активном Lease, NUL-аргументы и санитизированный `jsonb`-результат, строку `tool_ledger` (ключ без `run_id`, `status/attempt/result`), audit/CLI-цепочку, запрет `DELETE` на `tool_ledger` для роли приложения, реальные SQL-инварианты репозитория на Postgres и cross-run replay в другом агенте; миграция `0006` проверена upgrade/downgrade.

S4a Durable Approval (`tests/e2e/test_s4_durable_approval.py`, профиль `s4` с production-реестром `config/tools.yaml` и реальными `mcp-memory`/`mcp-filesystem`/Postgres) проверяет через HTTP API/CLI и `psql` под restricted-ролью: Run до Approval → `docker kill` `agent-runtime` + `docker compose --profile s4 up -d --wait` → заявка/беседа/аудит сохранены, дубля HITL и повторного вызова LLM нет → `runtime approve` → запись через Ledger и receipt verification → `waiting_hitl` → `runtime confirm` → Run `completed`, ровно одна запись в `memory.jsonl`, одна строка `tool_ledger` (`completed`, `attempt=1`), audit `run.created → policy.approval_required → hitl.requested → hitl.resolved → ledger.claimed → ledger.completed → tool.called → hitl.requested → hitl.resolved`, повторный `resolve` → `409`; reject Approval через CLI → MCP/Ledger не вызваны, модель получила «Отклонено человеком…», Run `completed` с отчётом об отказе, audit только `hitl.resolved` (`rejected`); TTL Approval → `expired`/Run `failed`/`hitl_expired`/аудит `hitl.expired`/поздний `resolve` → `409`; рестарт в ожидании verification сохраняет pending-заявку и не повторяет запись (`attempt=1`); kill во время resume после confirm восстанавливается без второй записи; валидация `POST /hitl/{id}/resolve` (`404`/`422`).

S4b Input-required и Post-action verification (`tests/e2e/test_s4_input_verification.py`, тот же профиль `s4`): `S4_ASK:<token>` → HITL `input` → `docker kill`/`up` → `runtime answer` → `completed` с ответом в output (плюс TTL input → `hitl_expired`); `S4_WRITE:<token>` → approve → receipt verification → `runtime confirm` → `completed`; `runtime confirm --reject` → Run `failed`/`verification_rejected` с причиной; TTL verification → `expired`/`hitl_expired`/поздний `confirm` → `409`.

S5b «трейсинг выключен» (`tests/e2e/test_s5_tracing.py`, профиль `s5` или `s2.5` с `LANGFUSE_TRACING_ENABLED=false` или пустыми ключами и scripted stub): `/health` `200`, Run проходит и завершается `completed` с валидным `NotesReport`; детерминированные unit-тесты `tests/unit/test_tracing.py` покрывают disabled/missing-keys/invalid-host, content suppression/capture, атрибуты и HITL/Ledger-спаны (включая восстановление истёкшего HITL), ошибки экспорта и shutdown; опциональный `tests/tracing/test_live_langfuse.py` (`pytest -m tracing`) проверяет живой Langfuse Cloud (read Run и, при stub + memory MCP, HITL approval/verification).

S5c отмена, shutdown и логи (`tests/e2e/test_s5_cancel.py`, профиль `s5` или `s2.5` со scripted stub): отмена `waiting_hitl` Run (pending HITL → `cancelled`, поздний `resolve` → `409`, audit `run.cancelled`), отмена `running` Run во время заблокированного ответа stub (воркер прерывает шаг и не перезаписывает `cancelled`), CLI `runtime cancel`, логи контейнера — JSON-строки с `run_id` без текста задачи/секретов; unit-тесты `tests/unit/test_logging.py`, `tests/unit/test_runs_api.py` (cancel queued/running/waiting_hitl, Lease, 409/404/422), `tests/unit/test_cli.py` (`cancel`), `tests/unit/test_run_worker.py` (отмена in-flight Run и graceful shutdown), `tests/unit/test_tool_gate_ledger.py` (освобождение Lease) и `tests/unit/test_a2a_service.py` (`CancelTask`); `pytest -m llm` — 4 фиксированные живые задачи DeepSeek.

## 10. Остановка и сброс

```powershell
# Остановить, сохранив данные (pgdata, memory-data и nacos-data)
docker compose --profile s2.5 down

# Полный сброс: удалить контейнеры, сети и тома pgdata/memory-data/nacos-data
docker compose --profile s2.5 down -v

# То же для финального стенда S5 (README.md, «Быстрый старт S5»)
docker compose --profile s5 down -v
```

## 11. Куда смотреть дальше

- Архитектура и принципы: [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md), [docs/adr/](docs/adr/).
- Решения S1/S2: [ADR 0004](docs/adr/0004-pydantic-ai-v2-toolset-and-deepseek-model.md), [ADR 0005](docs/adr/0005-policy-toolgate-and-append-only-audit.md).
- Внешнее управление промптами, схемой результата и запрет инструкций в коде: [ADR 0006](docs/adr/0006-external-prompts-nacos-no-instructions-in-code.md).
- A2A и отдельные контейнеры агентов: [ADR 0007](docs/adr/0007-domain-agnostic-core-profile-tools-and-model.md), [ADR 0008](docs/adr/0008-a2a-server-postgres-taskstore.md), [ADR 0009](docs/adr/0009-agent-card-from-nacos-agent-registry.md).
- Coordinator Agent (`delegate_to_agent`) и HITL-делегирование (S2.5b-7/8): [ADR 0010](docs/adr/0010-coordinator-a2a-delegation.md), [ADR 0011](docs/adr/0011-hitl-delegation-parent-pause.md). S2.5 (a+b) принят; переносимость на Temporal сохраняется за счёт портов `application` и контракта A2A Task ↔ Run.
- Ledger write-вызовов: [ADR 0012](docs/adr/0012-ledger-idempotent-write-path.md) (GUIDE.md, раздел 7.1).
- Durable Approval (approve/reject, TTL, resume после рестарта через Ledger): [ADR 0013](docs/adr/0013-durable-approval-resume.md) (GUIDE.md, разделы 4.2 и 8).
- Input-required (`ask_human`) и Post-action verification (receipt, confirm/reject, TTL, рестарт без дублей): [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md) (GUIDE.md, разделы 4.2, 4.5 и 8).
- Бюджеты Run (`budget_exceeded`, `budget.exceeded`, usage по ходу Run, лимиты из env/API/CLI): [ADR 0015](docs/adr/0015-run-budget-enforcement.md) (GUIDE.md, разделы 4.1 и 11).
- Трейсинг Langfuse (OTLP/HTTP, порт `Tracing`, content suppression, HITL/tool-спаны, изоляция сбоев): [ADR 0016](docs/adr/0016-langfuse-otel-tracing.md) (GUIDE.md, раздел 4.6).
- Отмена Run, graceful shutdown, JSON-логи и мини-eval: [ADR 0017](docs/adr/0017-run-cancellation-graceful-shutdown-json-logs.md) (GUIDE.md, раздел 4.7).
- Дальше (post-MVP): resume родителя при HITL-делегировании, Temporal-адаптер durable-слоя.
