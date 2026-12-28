# Agent Runtime MVP

Локальный Docker-стенд агентского рантайма с governance-механиками: политика инструментов, Ledger идемпотентности, durable HITL, append-only аудит и бюджеты. Стенд собирается по слайсам `S0…S5`; план и принятые решения — в [docs/MVP-PLAN.md](docs/MVP-PLAN.md), [PRINCIPLES.md](PRINCIPLES.md), [GLOSSARY.md](GLOSSARY.md) и [docs/adr/](docs/adr/). Пошаговое практическое руководство по текущему состоянию — в [GUIDE.md](GUIDE.md).

Сейчас реализованы **S0 «Живой каркас стенда»**, **S1 «Базовый runtime»**, **S2 «Policy, Risk tier и аудит»**, **S2.5a-1 «Nacos в Docker-стенде и обязательная зависимость readiness»**, **S2.5a-2 «Prompt, Skill и Agent Profile из Nacos, снимок Run и agent_id»**, **S2.5a-3 «Schema-driven JSON output из Agent Profile»**, **S2.5a-4 «Профильные Tool, модель и аудит снимка»**, **S2.5b-5 «Агенты в отдельных Docker-контейнерах и маршрутизация Run по agent_id»** и **S2.5b-6 «A2A-сервер каждого агента: Agent Card, JSON-RPC 1.0 и Postgres TaskStore»**: профиль `s2.5` поднимает один generic-образ рантайма несколькими контейнерами — выделенный операторский `agent-operator` (только он публикует loopback API `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}`) и внутренние воркеры `agent-default` / `agent-minimal`, разделяющие `postgres`, `mcp-filesystem`, `mcp-memory` и `nacos`; каждый воркер забирает только Runs своего `AGENT_ID`. Каждый контейнер также поднимает внутренний A2A 1.0 сервер (Agent Card `/.well-known/agent-card.json`, которая управляется в Nacos Agent Registry и нормализуется рантаймом, и JSON-RPC `SendMessage`/`GetTask` на `A2A_PORT=8001`, не опубликованном на хост): A2A Task связан с Run 1:1 (`taskId` = `run_id`), хранится в Postgres (`a2a_tasks`), переживает рестарт контейнера, а его artifact `output` содержит валидированный результат Run; `SendMessage` идемпотентен по `messageId`/metadata. Тексты инструкций, промпты и сценарий заметок вынесены из production-кода: базовый **Prompt** (версии/labels/переменные), **Skills** (Agent Skills ZIP с `SKILL.md`) и **Agent Profile** (`agent.profile.<agent_id>` в Nacos Config Center) управляются в Nacos 3.3.1 через штатную консоль/API. Итоговые инструкции Run детерминированно собираются из Prompt профиля (с подстановкой переменных) и Skills в объявленном порядке; при создании Run сохраняются `agent_id` и снимок профиля/промпта/скиллов/JSON Schema (версии, хэши, инструкции, полная `output_schema` и `output_schema_sha256`), поэтому правки Nacos не меняют уже созданные/ожидающие Runs и влияют только на новые. `POST /runs` принимает `{agent_id?, task, idempotency_key}` (по умолчанию — профиль контейнера `AGENT_ID`), идемпотентность ограничена парой `(agent_id, task_id)`, `GET /runs/{id}` отдаёт `agent_id`; audit `run.created` содержит `agent_id`, выбранную `model` и сводку снимка без текстов, полной схемы и секретов.

**S2.5a-4 «Профильные Tool, модель и аудит снимка»:** Agent Profile выбирает `mcp_servers` и/или `tools`, а также несекретные `model`-настройки (`name`, `thinking`, `temperature`) с env-дефолтами `LLM_MODEL`/`LLM_THINKING`/`LLM_TEMPERATURE`; `LLM_BASE_URL`/`LLM_API_KEY` остаются только в env, секретоподобные поля профиля отклоняются. Эффективные Tool — пересечение выбора профиля с git Policy из `config/tools.yaml`: невыбранный/неизвестный Tool скрыт от модели и не исполняется, `deny`/`human_only`/`require_approval` из git не ослабляются. Список MCP-серверов и эндпоинты конфигурируются реестром и env `MCP_SERVERS` без захардкоженных имён в ядре; выбранный сервер без эндпоинта даёт `mcp_server_unavailable`, неизвестный сервер/Tool — `agent_profile_invalid`. Снимок Run и audit `run.created` обогащены `model`, `required_servers` и `tool_decisions` (решения Policy по каждому Tool) без текстов Prompt/Skills и секретов; `/ready` проверяет MCP-серверы, выбранные профилем контейнера, как `mcp_<server_id>` (см. [ADR 0007](docs/adr/0007-domain-agnostic-core-profile-tools-and-model.md)). Результат Run валидируется по обязательной JSON Schema `output_schema` (draft 2020-12) из Agent Profile: Pydantic AI динамически строит structured output (`StructuredDict(validate=True)` + `jsonschema`), невалидный ответ модели возвращается ей на исправление, после retry Run падает с `invalid_output` с сохранёнными usage/history/error; `output` в API и Postgres JSONB — произвольный валидированный JSON-объект (демо-заметки возвращают `summary`, `entities`, `observations`, `sources`), а схема заметок — пример конфигурации и тестовая фикстура. Реестр `config/tools.yaml` задаёт Risk tier, Policy и верификатор для каждого Tool; действует deny-by-default, каждый вызов проходит через `PolicyEngine`/`ToolGate` и оставляет запись в append-only `audit_events`. Чтение `mcp-memory` разрешено, а write-вызовы (`create_entities`, `add_observations`) требуют Approval: без него MCP не вызывается, Run уходит в `waiting_hitl`, а pending-запрос виден в `GET /hitl?status=pending` и CLI `runtime inbox` (одобрение/отклонение и resume — в S4a). Run, его история и audit-цепочка доступны через API и CLI. Локальный Nacos 3.3.1 — обязательный конфиг-источник для новых Runs: `GET /ready` публикует проверку `nacos`, порт чтения конфигурации/промптов/скиллов живёт в `application` (адаптер Client/Admin API v3 — в `infrastructure`), отсутствие профиля/промпта/скилла или невалидный формат дают структурированную ошибку `503` без fallback, а при недоступном Nacos новые Runs не создаются/не стартуют (`503` с кодом `nacos_unavailable`).

**S2.5b-6a «Agent Card из Nacos Agent Registry»:** описательные поля карточки (`displayName`/`name`, `description`, `provider`, `iconUrl`, `documentationUrl`) и `A2A AgentSkill` берутся только из опубликованной записи Nacos Agent Registry (`agentName = AGENT_ID`, `label=latest`, `protocol=a2a`, `callInterface.nativeDescriptor` + метаданные агента) и читаются заново на каждый `GET /.well-known/agent-card.json` без кеша и без снимка в Run — правка метаданных и публикация новой online-версии применяются без рестарта контейнера. Рантайм всегда сам выставляет структурные поля (`supportedInterfaces` `JSONRPC`/`1.0`/внутренний URL, `capabilities` `streaming=false`/`push_notifications=false`, `version` рантайма, `defaultInputModes`/`defaultOutputModes`, режимы A2A AgentSkill), поэтому значения в Nacos их не переопределяют. Ошибки структурированы (`503` `agent_card_not_found` / `agent_card_invalid` / `nacos_unavailable`), не имеют fallback на Agent Profile и не влияют на Runs и `/ready`. Agent Profile остаётся источником Prompt/Skills/`output_schema`/Tool/модели, его `name`/`description` на карточку не влияют; AgentSpecs Registry не используется, внутренний A2A-порт на хост не публикуется. См. [ADR 0009](docs/adr/0009-agent-card-from-nacos-agent-registry.md) и GUIDE.md, раздел 3.2, шаг 6.

**S2.5b-7 «Coordinator Agent и A2A-делегирование»:** добавлен runtime-Tool `delegate_to_agent(agent_id, task, idempotency_key=None)` (runtime-owned сервер `runtime` с `runtime: true` в `config/tools.yaml`, `idempotent_write` + `allow`, без MCP-эндпоинта и без `mcp_runtime` в `/ready`), включаемый только явным именем `tools: [delegate_to_agent]` в Agent Profile (runtime-сервер нельзя выбрать через `mcp_servers` — `agent_profile_invalid`); обычные профили его не видят и получают структурированный отказ. Цель ищется в Nacos Agent Profiles: `agent.profile.<id>` — проверка наличия (`agent_not_found`), внешний агент задаёт абсолютный `agent_card_url`, локальный получает URL по шаблону env `A2A_LOCAL_CARD_URL_TEMPLATE` (дефолт `http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`). Делегирование всегда идёт по A2A HTTP (`SendMessage`, streaming off) через изолированный адаптер `infrastructure/a2a/client.py`; детерминированный `messageId`/`idempotency_key` (SHA-256 от parent Run, target `agent_id` и ключа вызывающей стороны — явного `idempotency_key` или `ctx.tool_call_id` инструмента) и metadata `parent_run_id` делают повтор с тем же ключом идемпотентным и связывают дочерний Run (`runs.parent_run_id`, миграция `0005`); текст задачи не хэшируется и не переписывается (только trim). `GET /runs/{id}` отдаёт `parent_run_id`, audit родителя содержит `tool.called` с `target_agent_id`/`child_run_id`/`child_status`/`delegation_ok`/`error_code`, audit ребёнка — `run.created` с `parent_run_id`; неизвестный агент/недоступный эндпоинт/таймаут (`a2a_unavailable`)/провал ребёнка возвращаются модели структурированной ошибкой Tool без падения родительского Run. В compose добавлен внутренний контейнер `agent-coordinator`, внешние A2A-агенты вызываются так же, как локальные. См. [ADR 0010](docs/adr/0010-coordinator-a2a-delegation.md) и GUIDE.md, раздел 3.3.

**S3a «Ledger: один эффект на Idempotency key»:** добавлена таблица `tool_ledger` (миграция `0006`: статусы `claimed | completed | failed | uncertain`, явная выдача `SELECT/INSERT/UPDATE` restricted-роли приложения и отзыв унаследованного `DELETE`/`TRUNCATE`/`REFERENCES`/`TRIGGER` и прав `PUBLIC`) и сервис Ledger. Idempotency key = `sha256(canonical_json({task_id, tool_name, args}))` (типизирован `LedgerKey`, отдельно от бизнес-ключа задачи) без `run_id`; `task_id` — бизнес-ключ задачи (`runs.task_id`). `canonical_json` сортирует ключи, использует компактные разделители, UTF-8, запрещает `NaN`/`Infinity` и экранирует NUL. Claim атомарен (`INSERT … ON CONFLICT DO NOTHING RETURNING`), `complete`/`fail`/`mark_uncertain`/heartbeat возможны только владельцем Lease, просроченный Lease перехватывается атомарным `UPDATE … WHERE status='claimed' AND lease_expires_at < now() RETURNING` с `attempt+1`. В ToolGate write-путь после Policy/Approval идёт `claim → (read-after-crash при takeover) → MCP → complete/fail`: heartbeat (треть TTL Lease) запускается с момента claim, покрывает recovery-верификацию и вызов MCP и всегда останавливается в `finally`, поэтому медленный read-back или вызов не перехватываются другим воркером; `complete` записывается до audit `tool.called`, так что конфликт Lease не оставляет `tool.called` без исхода Ledger. Повтор по `completed` возвращает сохранённый результат без второго вызова MCP и пишет `ledger.replayed`, активный чужой Lease даёт структурированный отказ `ledger_in_progress` без вызова MCP, а `failed`/`uncertain` не повторяются автоматически. `failed` — только подтверждённая ошибка (`ToolFailed` → `ConfirmedToolFailure`); неоднозначные транспортные/таймаутные ошибки и ошибка сериализации успешного результата переводят ключ в `uncertain` (`ledger.uncertain`) и никогда не помечаются `failed`. Audit events `ledger.claimed/completed/failed/uncertain/replayed` видны в `GET /runs/{id}/audit` и CLI `audit` и не содержат сырых аргументов/результатов. Read-only Tool и runtime-owned `delegate_to_agent` (собственная A2A-идемпотентность) не оборачиваются в Ledger. См. [ADR 0012](docs/adr/0012-ledger-idempotent-write-path.md) и GUIDE.md, раздел 7.

**S3b «Read-after-crash и `uncertain`»:** после takeover просроченного `claimed` Lease (`attempt+1`, новый `owner_id`/Lease, `recovering=True`) `ToolGate.execute_write` до вызова MCP запускает `WriteVerifier` из `verify` реестра и получает `VerificationResult` с `VerificationOutcome` `applied | not_applied | unknown` (и опциональным read-back результатом). `McpWriteVerifier` в infrastructure через инжектируемый `McpReadCaller` (production — `PydanticAIMcpReadCaller` поверх `MCPToolset.direct_call_tool` и `MCP_SERVERS`) для `memory.add_observations`/`create_entities` читает граф через `open_nodes` с `{"names": [...]}` и сравнивает наблюдения/сущности (все → `applied`, ничего → `not_applied`, частично/неоднозначно/ошибка транспорта/невалидные аргументы → `unknown`), а для остальных Tool поддерживает контракт `{"found": bool}` и JSON-текст ответа. Tool без `verify` или без настроенного верификатора всегда даёт `unknown`. Ошибка верификатора логируется структурированным warning с `run_id`/`tool_name`/`verifier` без аргументов/секретов, а read-вызов `PydanticAIMcpReadCaller` ограничен таймаутом по умолчанию ~10 с. Heartbeat запускается до recovery-верификации и всегда останавливается в `finally`. `applied` → `completed` под новым владельцем с read-back результатом без повторного MCP-вызова (audit `ledger.claimed` → `ledger.completed`, `attempt+1`); `not_applied` → вызов MCP под тем же ключом с новым `attempt`/Lease и обычный `complete`; `unknown` → `uncertain`, pending HITL-эскалация и пауза Run без вызова MCP и без авто-повтора (HITL создаётся только после успешного `mark_uncertain`; конфликт Lease пробрасывается без HITL). Любой `uncertain` (включая неоднозначное исключение вызова и несериализуемый успешный результат) создаёт идемпотентный pending HITL `kind=verification` (`HitlService.request_verification`: payload `{tool, args, reason, error_code, idempotency_key}` после NUL-санитизации, TTL 24 ч, fallback `tool_call_id=ledger:<key>`, audit `hitl.requested` при создании), `ToolGate` поднимает `LedgerUncertainError`, `PydanticAIAgentRunner` возвращает `AgentPausedOutcome` с маркером `conversation.ledger_uncertain` и нулевым `usage`, а `RunWorker` переводит Run в `waiting_hitl` (не `failed`/`internal_error`). `ToolGateToolset` передаёт `ctx.tool_call_id` для идемпотентности эскалации. `failed` остаётся только подтверждённой ошибкой, не смешивается с `uncertain` и не повторяется автоматически; повтор после `failed`/`uncertain` даёт отказ `ledger_failed`/`ledger_uncertain` без вызова MCP. Audit-переходы Ledger покрывают recovery applied/not_applied/unknown и не содержат сырых аргументов/результатов. См. [ADR 0012](docs/adr/0012-ledger-idempotent-write-path.md) и GUIDE.md, раздел 7.1.

**S2.5b-8 «HITL при A2A-делегировании и приёмка S2.5»:** если делегированный ребёнок на write-вызове с `require_approval` уходит в `waiting_hitl`, его A2A Task становится `TASK_STATE_INPUT_REQUIRED`, создаётся один pending Approval с аргументами и TTL 24 часа, а `memory.jsonl` остаётся пустым/не созданным. `DelegationService` возвращает типизированный `DelegationOutcome` с `child_waiting_hitl`/`waiting_hitl` (`to_json()` сохраняет прежний Tool JSON), после чего runtime Tool `delegate_to_agent` записывает audit `tool.called` и поднимает `DelegationHitlPendingError` вместо возврата результата модели: `PydanticAIAgentRunner` возвращает `AgentPausedOutcome` без второго хода модели и `final_result` (маркер `conversation.delegation_hitl` с `agent_id`/`child_run_id`/`status`/`code`/`message`, нулевой `usage` — частичное usage прерванного хода не сохраняется), а `RunWorker` переводит родительский Run `RUNNING → WAITING_HITL` (`output`/`error`/`finished_at` = `null`). Родительский HITL-запрос не создаётся — в очереди только Approval ребёнка, решение остаётся за человеком (решение и resume ребёнка — S4a, родителя — S4b); повторный `SendMessage` с тем же `messageId`/idempotency metadata и повторный `POST /runs` с тем же ключом не создают дублей Run/HITL и не вызывают LLM повторно; Postgres `a2a_tasks`/`runs`/`hitl_requests` сохраняют состояние после рестарта контейнеров. Ошибки недоступного/неизвестного агента и `child_failed`/`child_cancelled` по-прежнему возвращаются модели структурированной ошибкой Tool. Финальная приёмка S2.5 (a+b) пройдена: полный e2e на compose-стенде (Nacos/Postgres/MCP/несколько агентов), тест-гард «инструкций нет в production-коде», `ruff`, `pyright`, `pytest`, `scripts/check.ps1` зелёные, `pytest -m llm` остаётся опциональным без ключа. См. [ADR 0011](docs/adr/0011-hitl-delegation-parent-pause.md) и GUIDE.md, раздел 3.4.

**S4a «Durable Approval: одобрение переживает рестарт»:** `require_approval` по-прежнему сохраняет паузу через Pydantic AI deferred tools (`runs.conversation` с `deferred_tool_requests` и `runs.message_history` в Postgres), а человек теперь принимает решение через `POST /hitl/{id}/resolve` (`{"approved": bool, "comment": str | null}`) или CLI `runtime approve`/`runtime reject`: `HitlService.resolve_approval` атомарно переводит pending в `resolved` (повтор/истёкшая заявка → `409`, неизвестный id → `404`, неподходящий kind → `422`), пишет `hitl.resolved` без аргументов write-вызова и не блокирует API на модели. TTL 24 часа остаётся дефолтом; просроченные pending-заявки атомарно (`UPDATE … RETURNING`) переводятся в `expired` с audit `hitl.expired`, а Run — в `failed` (`hitl_expired`) как фоновым sweep воркера, так и при попытке позднего решения. Воркер на каждой итерации забирает atomic `claim_next_resumable` только `waiting_hitl` Runs своего агента, у которых есть `resolved` approval и нет `pending` HITL (маркеры `delegation_hitl` и `verification` не трогаются), читает решения из `hitl_requests` и возобновляет Run через `PydanticAIAgentRunner.resume` (`ConversationTypeAdapter.validate_python` → `DeferredToolResults` с `ToolApproved`/`ToolDenied("Отклонено человеком…")` → `agent.run(conversation=…, deferred_tool_results=…)`), не держа ожидающий Run в памяти. Approve проходит через `ToolGateToolset` с `ctx.tool_call_approved=True` и Ledger (одна запись в `mcp-memory`, при повторном resume — `ledger.replayed` без второго MCP-вызова); reject не вызывает ни MCP, ни Ledger, модель получает отказ и завершает Run отчётом об отказе. При штатной отмене воркера во время resume Run возвращается в `waiting_hitl` (не в `queued`). Рестарт `agent-runtime` (`docker kill` + `up`) в `waiting_hitl` сохраняет pending-заявку, беседу и аудит без повторного вызова LLM и без дубля HITL. `ask_human`/input-required и подтверждение `verification` (Post-action verification) реализованы в S4b (см. ниже и [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md)); resume родителя при HITL-делегировании остаётся вне тикета #8. См. [ADR 0013](docs/adr/0013-durable-approval-resume.md) и GUIDE.md, разделы 4.2, 8 и 9.

**S5a «Бюджеты Run»:** `runs.budget` хранит `{max_steps, max_tokens, max_wall_clock_s}`; дефолты задаются env `RUN_BUDGET_MAX_STEPS` (20), `RUN_BUDGET_MAX_TOKENS` и `RUN_BUDGET_MAX_WALL_CLOCK_S` (пусто = без лимита), а при создании Task лимиты переопределяются полем `budget` в `POST /runs` или флагами CLI `runtime run --max-steps/--max-tokens/--max-wall-clock-s` (невалидные значения → `422`, невалидный `RunBudget` отклоняется доменом; повторный `idempotency_key` сохраняет бюджет исходного Run). Лимит шагов и суммарных токенов (`input_tokens + output_tokens`) применяется через Pydantic AI `UsageLimits` с накоплением по `runs.conversation`, поэтому после resume из HITL бюджеты не сбрасываются; wall-clock deadline считается от `usage.started_at` первого старта и включает время ожидания HITL (если ожидание дольше `max_wall_clock_s`, resume сразу даёт `budget_exceeded`/`wall_clock_limit_exceeded` до нового шага модели и выполнения отложенного Tool; TTL HITL отдельный); runner взводит таймер через инъектируемый `DeadlineScheduler` (`loop.call_later` в production) и отменяет долгий шаг через Pydantic AI `CancellationToken` с частичной историей/usage. При превышении любого лимита Run атомарно в одной транзакции переходит в терминальный `budget_exceeded` и пишет audit `budget.exceeded` (`actor=runtime`, payload `{limit, error_code, budget, usage}` без содержимого сообщений), сохраняет частичный `output` (`{"partial": true, ...}` из последнего ответа модели), `error` (`step_limit_exceeded`/`token_limit_exceeded`/`wall_clock_limit_exceeded`), `message_history` и `usage`, и виден в `GET /runs/{id}` вместе с `budget`. `usage` (`steps`, `input_tokens`, `output_tokens`, `started_at`) обновляется по ходу Run: capability-hook `after_model_request` передаёт накопленный usage observer'у воркера, который пишет `runs.usage` в Postgres после каждого ответа модели, поэтому `GET /runs/{id}` показывает растущий usage ещё в `running`. Успешный Run в пределах бюджета (включая ровно `max_tokens` и финальный ответ на шаге `max_steps`) завершается `completed` без изменений. См. [ADR 0015](docs/adr/0015-run-budget-enforcement.md) и GUIDE.md, раздел 4.1.

**S5b «Трейсинг Langfuse»:** OTel-спаны Pydantic AI (`invoke_agent`, `chat`, `execute_tool`) и Runtime (`run`, `hitl.request`, `hitl.wait`) экспортируются в Langfuse Cloud по OTLP/HTTP (`{LANGFUSE_HOST}/api/public/otel/v1/traces`, Basic auth из `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`, `x-langfuse-ingestion-version: 4`) при `LANGFUSE_TRACING_ENABLED=true` и заданных ключах; сегменты Run после паузы/resume/рестарта и HITL-решения/истечения связываются детерминированным trace id из `run_id`. В трейсе есть атрибуты `run.id`, `task.id`, `hitl.kind`, `tool.name`, `tool.risk_tier`, `ledger.replayed`, usage и метаданные; по умолчанию `LANGFUSE_CAPTURE_CONTENT=false` — содержимое сообщений/аргументов/результатов не отправляется, `true` явно разрешает его. Без ключей или с выключенным флагом трейсинг деградирует в no-op (warning без секретов), стенд стартует и Runs проходят; ошибки экспорта и зависший Langfuse не ломают Run, shutdown в lifespan ограничен по времени. Порты `Tracing`/`NullTracing` в application, OTel-адаптер `OpenTelemetryTracing`/`build_tracing`/`TracingRuntime` в infrastructure, wiring в composition root. См. [ADR 0016](docs/adr/0016-langfuse-otel-tracing.md).

**S5c «Отмена Run, graceful shutdown, JSON-логи и мини-eval»:** добавлены `POST /runs/{id}/cancel`, CLI `runtime cancel <run_id>` и A2A `CancelTask`: Run в `queued`, `running` или `waiting_hitl` атомарно переходит в терминальный `cancelled`, pending HITL-запросы закрываются намеренно расширенным статусом `cancelled` (поздний `resolve` → `409`; в трейсе `hitl.wait` с `hitl.outcome=cancelled`), claimed Lease Ledger освобождается в той же транзакции (owner снимается, `lease_expires_at` = момент отмены) для немедленного takeover/read-after-crash, пишется audit `run.cancelled`; терминальный Run → `409`, неизвестный → `404`, невалидный UUID → `422`. Воркер следит за durable-статусом Run, прерывает текущий шаг при отмене и не перезаписывает `cancelled`; при остановке контейнера (`SIGTERM`) lifespan ждёт завершения текущей операции до 10 с, затем отменяет её: `queued` Run возвращается в `queued`, resume — в `waiting_hitl`, Lease освобождается/протухает и Run не зависает. Логи процесса — структурный JSON через `structlog` (`timestamp`, `level`, `logger`, `event`, `run_id` во всех записях, безопасные метаданные; stdlib-логи uvicorn/Alembic проходят тот же processor chain) в stderr/`docker compose logs`; секреты, содержимое сообщений/задач/заметок/аргументов и тексты исключений не логируются (для исключений только `exception_type`). `pytest -m llm` — мини-eval из 4 фиксированных живых задач DeepSeek (обязательный `read_text_file`, валидный `NotesReport`, точные цитаты, usage); без ключа/stub тесты пропускаются. README содержит воспроизводимый запуск с нуля на профиле `s5` после `docker compose down -v`. См. [ADR 0017](docs/adr/0017-run-cancellation-graceful-shutdown-json-logs.md), GUIDE.md, раздел 4.7, и `tests/unit/test_logging.py`/`test_runs_api.py`/`test_run_worker.py`.

**S4b «Input-required и Post-action verification»:** встроенный runtime-Tool `ask_human(question)` (`runtime: true`, `read_only`+`allow`, включается явным `tools: [ask_human]` в Agent Profile) реализован как external deferred tool Pydantic AI (`CallDeferred(kind="question")`): создаётся идемпотентный HITL `kind=input` с payload `{question}` и TTL 24 ч, беседа сохраняется в `runs.conversation`, Run — в `waiting_hitl`; ответ `{"text": …}` через `POST /hitl/{id}/resolve` и CLI `runtime answer <hitl_id> "<text>"` возобновляет Run через `DeferredToolResults.calls`, ожидание переживает рестарт контейнера без дубля HITL и повторного вызова LLM, повторный ответ → `409`. После успешного `non_idempotent_write` (включая повтор по Ledger `completed`/`ledger.replayed`) `ToolGateToolset` запускает read-back верификатором из `verify` и создаёт идемпотентный HITL `kind=verification` с receipt `{tool, args, read_back: {outcome, result}, reason, idempotency_key}`; Run остаётся `waiting_hitl`, пока человек не решит: `confirmed: true` (CLI `confirm`) передаёт модели read-back результат через `DeferredToolResults.calls` и доводит Run до `completed`, `confirmed: false` (API или `runtime confirm --reject`) завершает Run `failed` с `error.code = "verification_rejected"` и причиной, повторное решение → `409`, TTL работает и для verification (`expired` → Run `failed`/`hitl_expired`). Рестарт в ожидании verification не создаёт дубль HITL-запроса и не повторяет запись (`memory.jsonl` — одна запись, Ledger `completed`, `attempt=1`). Audit `hitl.resolved` пишет kind-специфичный `decision` (`approved`/`rejected`/`answered`/`confirmed`) без ответов/комментариев/аргументов. E2E на compose-профиле `s4`: вопрос → рестарт → `answer` → `completed` и запись → receipt → `confirm` → `completed` плюс проверки рестарта/дублей, reject и TTL verification. См. [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md) и GUIDE.md, раздел 4.2.

## Предусловия

- **Docker Desktop** запущен (Docker 29+, Compose v5+). Образы `node:24-alpine`, `postgres:18-alpine`, `python:3.12-slim`, `nacos/nacos-server:v3.3.1` и `ghcr.io/astral-sh/uv:0.11.13` скачиваются при первой сборке.
- **uv** и **Python 3.12** — для локальных гейтов качества (`uv sync` создаёт `.venv`).
- **Ключ DeepSeek** (`LLM_API_KEY`) — нужен только для живых прогонов агента; для e2e со stub и тестов по умолчанию не требуется.
- Ключи **Langfuse Cloud** опциональны: трейсинг по умолчанию выключен (`LANGFUSE_TRACING_ENABLED=false`), содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`). Для включения задайте `LANGFUSE_TRACING_ENABLED=true`, `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` (см. GUIDE.md, раздел 4.6).

## Быстрый старт S5 (полный DoD с нуля, профиль `s5`)

Профиль `s5` — финальный стенд для сдачи: один контейнер `agent-runtime` (FastAPI + воркер + внутренний A2A, `AGENT_ID=default`) с `postgres`, `nacos`, `mcp-filesystem` и `mcp-memory`. Ниже — воспроизводимый сценарий после полного сброса.

```powershell
# 1. Полный сброс данных прошлых прогонов (pgdata, memory-data, nacos-data)
docker compose --profile s5 down -v

# 2. Локальный .env (в git не попадает)
Copy-Item .env.example .env
# Задайте в .env секреты и живой DeepSeek (или stub для детерминированной проверки):
#   POSTGRES_PASSWORD=... POSTGRES_APP_PASSWORD=... NACOS_PASSWORD=...
#   LLM_BASE_URL=https://api.deepseek.com
#   LLM_API_KEY=<ваш ключ DeepSeek>
#   LLM_MODEL=deepseek-flash
#   MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
#   LANGFUSE_TRACING_ENABLED=false   # трейсинг опционален (GUIDE.md, раздел 4.6)

# 3. Поднять стенд с нуля и дождаться healthy
docker compose --profile s5 up -d --build --wait
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
# {"status":"ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"ok"}}

# 4. Завести демо-конфигурацию заметок в Nacos (http://127.0.0.1:8080):
#    Prompt notes-base, Skills notes-reading/knowledge-graph, Agent Profile agent.profile.default
#    с output_schema, mcp_servers: [filesystem, memory] и tools: [ask_human] — по шагам GUIDE.md, раздел 3.2.
#    Без профиля POST /runs вернёт 503 agent_profile_not_found (fallback-инструкций в коде нет).

# 5. DoD-сценарий end-to-end:
# 5.1 Task -> run_id (Run читает заметки через mcp-filesystem и предлагает write в mcp-memory)
uv run runtime run "Прочитай заметки в /data и сохрани сущности в граф знаний" --key s5-dod-1
uv run runtime status <run_id>        # waiting_hitl: create_entities требует Approval, memory.jsonl пуст
uv run runtime inbox                  # pending HITL kind=approval с аргументами и TTL 24 ч

# 5.2 Остановка/рестарт контейнера не теряет ожидание и Lease (graceful shutdown)
docker compose --profile s5 stop agent-runtime
docker compose --profile s5 up -d --wait
uv run runtime status <run_id>        # всё ещё waiting_hitl, тот же pending HITL, дубля LLM/HITL нет

# 5.3 Одобрение -> запись через Ledger -> read-back receipt -> подтверждение человеком
uv run runtime approve <hitl_id>
uv run runtime inbox                  # pending verification с receipt (Tool, args, read-back)
uv run runtime confirm <verification_hitl_id>
uv run runtime status <run_id>        # completed; ровно одна запись в memory.jsonl, Ledger attempt=1

# 5.4 Аудит, повтор ключа и отмена
uv run runtime audit <run_id>         # run.created -> policy.approval_required -> hitl.requested -> hitl.resolved
                                      # -> ledger.claimed -> ledger.completed -> tool.called -> hitl.requested -> hitl.resolved
uv run runtime run "..." --key s5-dod-1   # повтор того же ключа -> 200, тот же run_id (без дубля)
uv run runtime run "..." --key s5-cancel-1
uv run runtime cancel <cancel_run_id>     # cancelled; pending HITL закрыт (cancelled), Lease освобождён, audit run.cancelled
# HTTP: curl.exe -s -X POST http://127.0.0.1:8000/runs/<cancel_run_id>/cancel
# A2A: CancelTask на внутреннем :8001 (GUIDE.md, раздел 4.7)

# 5.5 Логи — structlog JSON с run_id, без секретов и содержимого сообщений
docker compose --profile s5 logs --no-color agent-runtime | Select-String "<run_id>"
# {"timestamp":"...","level":"info","logger":"agent_runtime.application.run_service","event":"run_submitted","run_id":"...","agent_id":"default",...}

# 5.6 Мини-eval на живом DeepSeek (4 фиксированные задачи; нужен LLM_API_KEY, не stub)
uv run pytest -m llm

# 6. Остановка (тома сохраняются) / полный сброс
docker compose --profile s5 down
docker compose --profile s5 down -v
```

Для детерминированной проверки стенда без сети/DeepSeek те же шаги выполняются со scripted stub: задайте `LLM_BASE_URL=http://host.docker.internal:18089`, `LLM_API_KEY=stub-key`, поднимите стенд `--profile s5` (или `s2.5`) и запустите `uv run pytest -m e2e` (см. `tests/e2e/test_s5_cancel.py` и `test_s5_tracing.py`). Логи читаются из `docker compose --profile s5 logs agent-runtime` (в `s2.5` — `agent-operator`); ключи Langfuse и содержимое сообщений туда не попадают. После `down -v` конфигурация Nacos вводится заново по GUIDE.md, раздел 3.2.

## Быстрый старт S1

```powershell
# 1. Локальный .env (в git не попадает; в репозитории только .env.example)
Copy-Item .env.example .env
# Задайте в .env как минимум POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, NACOS_PASSWORD и LLM_API_KEY
# (для живого DeepSeek: LLM_BASE_URL=https://api.deepseek.com, LLM_MODEL=deepseek-flash)
# MCP_SERVERS: для s1 оставьте только filesystem=..., для s2/s2.5 добавьте
# memory=http://mcp-memory:3001/mcp.

# 2. Поднять стенд S1 (postgres + nacos + mcp-filesystem + agent-runtime) и дождаться healthy
docker compose --profile s1 up -d --build --wait

# 3. Проверить liveness и readiness (Postgres + MCP + Nacos)
curl.exe http://127.0.0.1:8000/health
curl.exe http://127.0.0.1:8000/ready
# или: uv run runtime health

# 4. Завести демо-конфигурацию заметок в Nacos (Prompt notes-base, Skills notes-reading/knowledge-graph,
#    Agent Profile agent.profile.default) по шагам GUIDE.md, раздел 3.2. Без профиля новый Run
#    вернёт 503 agent_profile_not_found (fallback-инструкций в коде нет). Для A2A Agent Card
#    опубликуйте запись в Nacos Agent Registry (agentName=AGENT_ID, protocol=a2a).
#    Затем отправить Task и посмотреть статус (CLI — тонкий HTTP-клиент к API):
uv run runtime run "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты" --key notes-demo-1
uv run runtime status <run_id>

# То же самое изнутри контейнера:
docker compose exec agent-runtime runtime run "Прочитай заметки в /data и собери отчёт по заметкам" --key notes-demo-2
docker compose exec agent-runtime runtime status <run_id>

# То же самое через HTTP API:
curl.exe -s -X POST http://127.0.0.1:8000/runs -H "Content-Type: application/json" `
  -d '{"task":"Прочитай заметки в /data и собери отчёт по заметкам","idempotency_key":"notes-demo-3"}'
curl.exe -s http://127.0.0.1:8000/runs/<run_id>

# 5. Остановить стенд (том pgdata сохраняется)
docker compose --profile s1 down

# Полный сброс с удалением данных Postgres
docker compose --profile s1 down -v
```

### Быстрый старт S2 (Policy, аудит, `mcp-memory`)

```powershell
# 1. В .env (из .env.example) задайте POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, NACOS_PASSWORD,
#    LLM_API_KEY и подключите knowledge-graph MCP Server:
#      MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
#    (в .env.example по умолчанию указан только filesystem, чтобы профили s0/s1 оставались
#     filesystem-only; остальные Nacos-переменные уже заполнены локальными примерами)

# 2. Поднять стенд S2: postgres + nacos + mcp-filesystem + mcp-memory + agent-runtime
docker compose --profile s2 up -d --build --wait

# 3. Readiness проверяет Postgres, Nacos и MCP-серверы, выбранные профилем контейнера
curl.exe http://127.0.0.1:8000/ready
# {"status":"ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"ok"}}

# 4. Завести демо-конфигурацию заметок в Nacos по GUIDE.md, раздел 3.2; затем
#    read-вызовы mcp-memory/mcp-filesystem разрешены; write-вызов уходит в Approval
uv run runtime run "Прочитай заметки в /data и сохрани сущности в граф знаний" --key notes-s2-1
uv run runtime status <run_id>      # waiting_hitl после попытки write

# 5. Очередь HITL и audit-цепочка Run
uv run runtime inbox                # GET /hitl?status=pending (JSON)
uv run runtime audit <run_id>       # GET /runs/{run_id}/audit (JSON, по порядку)

# То же через HTTP API:
curl.exe -s http://127.0.0.1:8000/hitl?status=pending
curl.exe -s http://127.0.0.1:8000/runs/<run_id>/audit

# 6. Остановить стенд и удалить данные Postgres, Nacos и графа знаний
docker compose --profile s2 down -v
```

В S2 попытка write **не исполняется**: `mcp-memory` не получает вызов, `memory.jsonl` в томе `memory-data` остаётся пустым/отсутствует, создаётся pending HITL-запрос (`kind=approval`, payload с аргументами Tool, TTL 24 ч), Run переходит в `waiting_hitl`, в аудите появляются `policy.approval_required` и `hitl.requested`. Одобрение/отклонение и resume Run реализованы в S4a (см. «Быстрый старт S4»): без решения человека waiting Run остаётся pending. Профиль `s1` продолжает работать с одним `mcp-filesystem` (когда `MCP_SERVERS` содержит только `filesystem=...`), профиль `s0` не изменился. Профили `s1`/`s2` тоже поднимают `nacos`, потому что Nacos обязателен для новых Runs.

### Быстрый старт S4 (Durable HITL, профиль `s4`)

```powershell
# .env: MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
# Для ручного прогона со stub: LLM_BASE_URL=http://host.docker.internal:18089, LLM_API_KEY=stub-key
# и запущенный `uv run python -m tests.support.llm_stub --port 18089`.
docker compose --profile s4 up -d --build --wait

# Write-вызов с require_approval -> Run waiting_hitl, pending Approval, memory.jsonl пуст
uv run runtime run "S4_WRITE:demo: save the entity to the knowledge graph" --key s4-approve-1
uv run runtime inbox

# Одобрить (или отклонить) заявку; после approve запись выполняется через Ledger и Run
# останавливается в waiting_hitl на Post-action verification с receipt (Tool, args, read-back)
uv run runtime approve <hitl_id>
# uv run runtime reject <hitl_id> --comment "не сохранять"
uv run runtime inbox                 # pending verification с receipt
uv run runtime confirm <verification_hitl_id>
# uv run runtime confirm <verification_hitl_id> --reject --comment "неверная запись"
uv run runtime status <run_id>       # completed; одна запись в mcp-memory и Ledger attempt=1
uv run runtime audit <run_id>        # hitl.resolved -> ledger.* -> tool.called -> hitl.requested/resolved

# Input-required: агент с tools: [ask_human] задаёт вопрос -> Run waiting_hitl (kind=input)
uv run runtime run "S4_ASK:demo: ask the operator for the value" --key s4-ask-1
uv run runtime answer <input_hitl_id> "demo-answer"   # resume и completed
```

Повторный `approve`/`reject`/`answer`/`confirm` по той же заявке вернёт `409`. Рестарт `agent-runtime` в `waiting_hitl` (`docker kill` контейнера и `docker compose --profile s4 up -d --wait`) не теряет заявку и не создаёт дубль; рестарт в ожидании verification не повторяет запись (Ledger остаётся `completed`, `attempt=1`). Просроченная pending-заявка любого вида (`expires_at <= now()`) становится `expired`, а Run — `failed` с `error.code = "hitl_expired"`; для verification `confirmed: false` завершает Run `failed` с `error.code = "verification_rejected"` и причиной. Подробности — [ADR 0013](docs/adr/0013-durable-approval-resume.md), [ADR 0014](docs/adr/0014-input-required-and-post-action-verification.md) и GUIDE.md, раздел 4.2.

### Быстрый старт S2.5 (Nacos — обязательный конфиг-источник)

Профиль `s2.5` — multi-agent профиль: `postgres`, `nacos`, `mcp-filesystem`, `mcp-memory`, `agent-operator` (публикует loopback API), `agent-default`, `agent-minimal` и `agent-coordinator` (все только во внутренней docker-сети). Все четыре рантайм-контейнера собраны из одного `resources/agent-runtime/Dockerfile` и отличаются только `AGENT_ID` (`operator`, `default`, `minimal`, `coordinator`); `agent-operator` выполняет `alembic upgrade head`, остальные стартуют с `RUN_MIGRATIONS=false` после его healthcheck. Каждый контейнер слушает `:8000` (HTTP API) и `:8001` (`A2A_PORT`, Agent Card + JSON-RPC A2A 1.0), причём на хост публикуется только `:8000` оператора на loopback; `:8001` доступен только во внутренней docker-сети. Скопированный из `.env.example` файл `.env` уже содержит локальные примеры Nacos-переменных; для полного сценария S2 задайте `MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp`.

```powershell
# 1. В .env (из .env.example) уже есть локальные примеры:
#    NACOS_URL=http://nacos:8848, NACOS_NAMESPACE=public, NACOS_GROUP=DEFAULT_GROUP,
#    NACOS_USERNAME=nacos, NACOS_PASSWORD=change-me-nacos, NACOS_CONSOLE_PORT=8080,
#    NACOS_AUTH_TOKEN=<Base64 >= 32 байт>, NACOS_AUTH_IDENTITY_KEY/VALUE.
#    Для локального стенда достаточно значений из .env.example; для любого внешнего
#    Nacos задайте свои секреты только в .env (в git он не попадает).

# 2. Поднять стенд S2.5 (сборка Nacos-образа ~0.6 ГБ, первый старт ~30-60 с)
docker compose --profile s2.5 up -d --build --wait

# 3. Readiness оператора проверяет Postgres, Nacos и MCP-серверы из agent.profile.operator
curl.exe http://127.0.0.1:8000/ready
# {"status":"ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"ok"}}
# Внутренние контейнеры проверяют свой профиль:
#   agent-default: database, mcp_filesystem, mcp_memory, nacos
#   agent-minimal: database, mcp_memory, nacos
#   agent-coordinator: database, nacos (runtime-Tool delegate_to_agent не требует MCP-эндпоинта)
# docker compose --profile s2.5 exec -T agent-minimal python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/ready').read().decode())"

# 4. Консоль Nacos (только loopback): http://127.0.0.1:8080
#    Логин: NACOS_USERNAME / NACOS_PASSWORD из .env (по умолчанию nacos / change-me-nacos).
#    Admin-пользователь создаётся автоматически при первом старте из NACOS_PASSWORD.
#    Заведите демо-Prompt/Skills/Agent Profiles (agent.profile.default, agent.profile.minimal,
#    agent.profile.operator, agent.profile.coordinator) и записи Agent Registry для A2A Agent Card
#    (operator/default/minimal/coordinator) по GUIDE.md, раздел 3.2; для внешнего A2A-агента
#    достаточно Agent Profile с agent_card_url (раздел 3.3) — без профиля новый Run возвращает 503
#    с кодом agent_profile_not_found / prompt_not_found / skill_not_found, а без карточки
#    GET /.well-known/agent-card.json отвечает 503 agent_card_not_found (Runs и /ready работают).

# 5. Остановить, сохранив данные (pgdata, memory-data, nacos-data)
docker compose --profile s2.5 down

# Полный сброс, включая конфиги Nacos (volume nacos-data), Postgres и граф знаний
docker compose --profile s2.5 down -v
```

Nacos в локальном стенде:

- **Консоль и Console API:** `http://127.0.0.1:${NACOS_CONSOLE_PORT:-8080}` (публикуется только на loopback). **Client/Admin API v3:** `http://nacos:8848/nacos/v3/...` — только внутри docker-сети; gRPC `9848` тоже внутренний.
- **Учётные данные:** логин в консоль — `NACOS_USERNAME`/`NACOS_PASSWORD` из `.env` (по умолчанию `nacos`/`change-me-nacos`). В Nacos 3.3 auth включён по умолчанию и дефолтного пароля нет: `resources/nacos/entrypoint.sh` при первом старте (пока нет глобального администратора) вызывает `POST /nacos/v3/auth/user/admin` с `NACOS_PASSWORD`; повторный вызов на существующем томе безопасен. Runtime логинится через `POST /nacos/v3/auth/user/login` и передаёт `accessToken` в заголовке `accessToken`.
- **Данные:** named volume `nacos-data` монтируется в `/home/nacos/data` (embedded Derby: конфиги, namespace, история версий, AI Prompt/Skill Registry). Том переживает `docker compose down`; `down -v` сбрасывает его вместе с `pgdata` и `memory-data`. Встроенные seed-skills/agent-specs из образа удалены, чтобы не раздувать том; демо-конфигурация заметок вводится в Nacos по `GUIDE.md` (раздел 3.2).
- **AI Registry (Prompt/Skill):** Prompt Registry (`/nacos/v3/client/ai/prompt` для чтения runtime; консоль/API `/v3/console/ai/prompt`, `/v3/admin/ai/prompt`) и Skill Registry (`/nacos/v3/client/ai/skills` для ZIP-пакетов Agent Skills; `/v3/console/ai/skills`, `/v3/admin/ai/skills`). Публикация проходит draft → submit/reviewing → publish (после одобрения pipeline `skill-scanner`). В `resources/nacos/Dockerfile` создан writable `/home/nacos/work` для multipart-загрузки и открыт доступ uid 1000 к bundled Python `skill-scanner`, чтобы стандартный review/publish работал в non-root контейнере.
- **Секреты:** `NACOS_PASSWORD`, `NACOS_AUTH_TOKEN`, `NACOS_AUTH_IDENTITY_KEY/VALUE` живут только в `.env`; в `.env.example` — имена и локальные примеры-заглушки. `NACOS_AUTH_TOKEN` — Base64, декодирующийся минимум в 32 байта. Ключи LLM (`LLM_*`) тоже только в env, не в Agent Profile/Nacos.

Ожидаемые ответы readiness (для s1: filesystem; для s2/s2.5-оператора с профилем, выбирающим оба MCP-сервера; внутренние агенты s2.5 показывают набор `mcp_*` своего профиля):

```json
{"status":"ok"}
{"status":"ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"ok"}}
```

Ключи MCP-проверок имеют вид `mcp_<server_id>` и собираются из профиля контейнера (`AGENT_ID`) и `MCP_SERVERS`; при недоступном Nacos/профиле проверяются все серверы из `MCP_SERVERS`. Если Postgres, MCP или Nacos недоступен, `/health` продолжает отвечать `200`, а `/ready` возвращает `503` с `unavailable` в соответствующей проверке:

```json
{"status":"not_ready","checks":{"database":"ok","mcp_filesystem":"unavailable","nacos":"ok"}}
{"status":"not_ready","checks":{"database":"ok","mcp_filesystem":"ok","mcp_memory":"ok","nacos":"unavailable"}}
```

При недоступном Nacos создание/старт нового Run завершается явной ошибкой `nacos_unavailable` (fallback-промптов/конфигов в коде нет):

```http
POST /runs
503 Service Unavailable
{"error":{"code":"nacos_unavailable","message":"Nacos configuration source is unavailable"}}
```

Run не создаётся и audit-событие `run.created` не пишется. Если Run уже был поставлен в очередь, а Nacos стал недоступен до старта воркера, Run помечается `failed` с `error.code = "nacos_unavailable"`. Уже завершённые Runs и ожидающие HITL Runs не затрагиваются.

Отсутствующий или невалидный Agent Profile/Prompt/Skill/`output_schema`/выбор Tool или MCP-сервера/`model`/секретное поле в Nacos даёт структурированную ошибку `503 {"error":{"code":"agent_profile_not_found"|"agent_profile_invalid"|"output_schema_invalid"|"prompt_not_found"|"skill_not_found"|"prompt_variable_missing"|"skill_invalid"|"mcp_server_unavailable","message":"..."}}`; Run не создаётся, fallback-инструкций/схемы/модели/endpoint'ов и локальных файлов-промптов в коде нет. Неизвестный сервер/Tool и секретоподобные поля (`api_key`, `password`, `token`, …) отклоняются как `agent_profile_invalid`; выбранный сервер без эндпоинта в `MCP_SERVERS` — `mcp_server_unavailable`. `POST /runs` также принимает опциональный `agent_id` (по умолчанию — профиль контейнера `AGENT_ID`: `operator` в s2.5, `default` в одиночном `agent-runtime`) и опциональный `budget` (`{"max_steps"?: int, "max_tokens"?: int, "max_wall_clock_s"?: number}`; невалидные значения → `422`); невалидный `agent_id` возвращает `422`. Повторный ключ в рамках `agent_id` возвращает `200` и тот же Run, одинаковый ключ разных агентов создаёт разные Runs; Run с чужим `agent_id` для данного контейнера создаётся в общей БД и обрабатывается контейнером целевого агента.

`runtime run` отправляет Task асинхронно (`202`, статус `queued`) и печатает `run_id` и `status`; опция `--agent <agent_id>` выбирает Agent Profile (по умолчанию контейнерный), а `--max-steps`, `--max-tokens`, `--max-wall-clock-s` переопределяют лимиты бюджета Task (по умолчанию — `RUN_BUDGET_*` из env). `runtime status <run_id>` опрашивает `GET /runs/{run_id}` и печатает JSON с `agent_id`, статусом, `output`, `usage` (`steps`, `input_tokens`, `output_tokens`, `started_at`), `budget` и `error`. Для завершившегося по бюджету Run статус — `budget_exceeded`, в `output` может быть частичный вывод `{"partial": true, ...}`, в `error` — код `step_limit_exceeded`/`token_limit_exceeded`/`wall_clock_limit_exceeded`, а в `GET /runs/{id}/audit` — событие `budget.exceeded`. Повторный `POST /runs` с тем же `idempotency_key` в рамках агента возвращает `200` и тот же Run, дубль не создаётся.

### Профиль S0

Профиль `s0` по-прежнему поднимает только `postgres` и `agent-runtime` (без `mcp-filesystem` и `nacos`). `/health` отвечает `200`, а `/ready` честно возвращает `503` с `{"database":"ok","mcp_filesystem":"unavailable","nacos":"unavailable"}`: без MCP и Nacos рантайм не готов исполнять Runs.

### Что поднимается

| Сервис | Профили | Порты | Назначение |
|---|---|---|---|
| `agent-runtime` | `s0–s2`, `s3–s5` (без `s2.5`) | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000`; A2A `:8001` только internal | Одиночный FastAPI + воркер + внутренний A2A-сервер (`AGENT_ID`, по умолчанию `default`) для профилей S0–S2; при старте применяет `alembic upgrade head` от admin-роли, работает в Postgres под restricted-ролью `POSTGRES_APP_USER` |
| `agent-operator` | `s2.5` | `127.0.0.1:${AGENT_RUNTIME_PORT:-8000}:8000`; A2A `:8001` только internal (`expose`) | Выделенный операторский контейнер (`AGENT_ID=operator`): публикует HTTP API/CLI, применяет миграции, обрабатывает только Runs `operator`; Agent Card и A2A JSON-RPC на внутреннем `A2A_PORT` |
| `agent-default` | `s2.5` | **не публикуется на хост** (`expose: 8000`, `A2A_PORT`) | Внутренний воркер (`AGENT_ID=default`) notes-профиля; забирает только Runs `agent_id=default`; A2A-сервер на `:8001` |
| `agent-minimal` | `s2.5` | **не публикуется на хост** (`expose: 8000`, `A2A_PORT`) | Внутренний воркер (`AGENT_ID=minimal`) второго профиля с другой Prompt/Skill/JSON Schema; забирает только Runs `agent_id=minimal`; A2A-сервер на `:8001` |
| `agent-coordinator` | `s2.5` | **не публикуется на хост** (`expose: 8000`, `A2A_PORT`) | Внутренний Coordinator Agent (`AGENT_ID=coordinator`): профиль выбирает только runtime-Tool `delegate_to_agent` (без MCP-инструментов), вызывает цели по A2A; `/ready` проверяет `database` и `nacos`; A2A-сервер на `:8001` |
| `postgres` | `s0–s5` (+ `s2.5`) | **не публикуется на хост** | состояние рантайма (`runs`, `hitl_requests`, `audit_events`, `a2a_tasks`, `tool_ledger`), named volume `pgdata` (`/var/lib/postgresql`) |
| `nacos` | `s1–s5` (+ `s2.5`) | `127.0.0.1:${NACOS_CONSOLE_PORT:-8080}:8080` (консоль/Console API); `8848` и `9848` **не публикуются на хост** (`expose`) | Nacos 3.3.1 standalone (embedded Derby), auth включён (Client/Admin/Console), healthcheck `/nacos/v3/admin/core/state/readiness` + инициализированный admin, `restart: unless-stopped`, `stop_grace_period: 30s`, named volume `nacos-data:/home/nacos/data` |
| `mcp-filesystem` | `s1–s5` (+ `s2.5`) | **не публикуется на хост** (`expose: 3001`) | официальный reference MCP Server по Streamable HTTP (`/mcp`), пакет `@modelcontextprotocol/server-filesystem@2.6.0`, `--read-only`, заметки `./notes:/data:ro` |
| `mcp-memory` | `s2–s5` (+ `s2.5`) | **не публикуется на хост** (`expose: 3001`) | официальный reference MCP Server по Streamable HTTP (`/mcp`), пакет `@modelcontextprotocol/server-memory@2.2.4`, knowledge graph в `/data/memory.jsonl`, named volume `memory-data:/data` |

Все контейнеры работают non-root (Nacos — под uid 1000 из базового образа), с `cap_drop: ALL`, `no-new-privileges:true`, healthcheck, `restart: unless-stopped` и `stop_grace_period`. `agent-runtime`/`agent-operator` стартуют после `postgres: condition: service_healthy` и (в профилях с MCP/Nacos) `mcp-filesystem`/`mcp-memory`/`nacos: condition: service_healthy` (`required: false`, чтобы профиль `s0` оставался рабочим); `agent-default`/`agent-minimal`/`agent-coordinator` ждут healthy `agent-operator`. Наружу публикуются только loopback-порты API (только у выделенного операторского контейнера) и консоли Nacos. `A2A_PORT` (`8001`) не публикуется на хост ни у одного контейнера. Воркер каждого контейнера в SQL-запросе фильтрует `queued` Runs по своему `agent_id`; чтение/маршрутизация чужих Runs для него невозможны, а `POST /runs` с `agent_id` создаёт Run в общей БД для контейнера целевого агента.

**Как добавить нового агента в S2.5 без правки Python-кода:** опубликуйте в Nacos `agent.profile.<new_agent_id>` (и нужные Prompt/Skills), опубликуйте A2A Agent Card в Nacos Agent Registry с `agentName = <new_agent_id>` (GUIDE.md, раздел 3.2, шаг 6), затем добавьте в `compose.yml` сервис-копию `agent-minimal` с `AGENT_ID: <new_agent_id>`, `A2A_PORT: "${A2A_PORT:-8001}"`, `A2A_PUBLIC_URL: "http://agent-<new_agent_id>:${A2A_PORT:-8001}"`, `RUN_MIGRATIONS: "false"` и `depends_on: agent-operator: condition: service_healthy`, `expose: ["8000", "${A2A_PORT:-8001}"]`, без `ports` (только внутренняя сеть). Пересобирать образ под сценарий не нужно — используется тот же generic-образ; после `docker compose --profile s2.5 up -d --wait` контейнер сам начнёт забирать Runs этого `agent_id` и автоматически получит A2A-сервер (без записи в Agent Registry карточка отвечает `503`/`agent_card_not_found`, но Runs и `/ready` продолжают работать).

Каждый Docker-ресурс — отдельная папка со своим `Dockerfile` в `resources/<name>/` (см. [ADR 0003](docs/adr/0003-docker-resource-layout.md)). Для `agent-runtime` контекст сборки — корень репозитория (код приложения лежит в `src/`, реестр инструментов — в `config/`), `Dockerfile` остаётся в `resources/agent-runtime/`.

### Агент, конфигурация в Nacos и реестр инструментов

- **Внешние инструкции:** Prompt и Skills управляются только в Nacos AI Registry, Agent Profile — в Nacos Config Center (`agent.profile.<agent_id>` в `NACOS_NAMESPACE`/`NACOS_GROUP`, YAML). Итоговые инструкции Run = Prompt профиля (подстановка переменных `{{name}}` из профиля/`defaultValue`) + содержимое `SKILL.md` Skills в объявленном порядке. В `src/`, `config/`, `examples/` нет текстов инструкций/промптов и имени `notes_agent` (тест-гард `tests/unit/test_no_instructions.py`); демо-тексты заметок — в `GUIDE.md` (раздел 3.2), тестовые фикстуры — только в `tests/`. Подробности и ADR: [ADR 0006](docs/adr/0006-external-prompts-nacos-no-instructions-in-code.md).
- **Output schema из Agent Profile:** обязательное поле `output_schema` — JSON Schema draft 2020-12 с корнем `type: object`; при загрузке профиля схема линтуется (поддерживаются `required`, вложенные `properties`, массивы/`items`, локальные нерекурсивные `$defs`/`$ref`, `additionalProperties`, базовые ограничения значений и аннотации; осознанно отклоняются рекурсивные/удалённые `$ref`, legacy `definitions`/draft-07, списки `type`, `format` и `oneOf`/`anyOf`/`allOf`/`not`/`if`/`then`/`else`/`patternProperties`/`contains`/`prefixItems`/`dependent*`/`unevaluated*`/`$dynamicRef`/`$anchor`/`$recursiveRef`). Ошибка схемы — `503`/`output_schema_invalid` с dataId профиля; отсутствие поля — `agent_profile_invalid`. Схема уходит модели как параметры output-tool `final_result`; `result.output` — валидированный JSON-объект; свободный текст не принимается, ошибка схемы возвращается модели на исправление, после retry — `failed`/`invalid_output` с сохранёнными usage/history/error. Подробный формат, пример `output_schema` и инструкция «как добавить профиль с другой схемой» — в [GUIDE.md](GUIDE.md), раздел 3.2, и [ADR 0006](docs/adr/0006-external-prompts-nacos-no-instructions-in-code.md).
- **Профильные Tool и модель:** Agent Profile задаёт `mcp_servers` и/или `tools` и `model` (`name`/`thinking`/`temperature`; строка или объект, незаданные поля берутся из `LLM_MODEL`/`LLM_THINKING`/`LLM_TEMPERATURE`). Эффективные Tool — пересечение выбора профиля с git Policy: `deny`/`human_only`/`require_approval` не ослабляются, невыбранный Tool не показывается модели и получает отказ `tool_unavailable`/`not_selected_by_profile`; профиль без выбора не видит ни одного Tool. Список MCP-серверов — `config/tools.yaml`, эндпоинты — `MCP_SERVERS`; ядро не содержит имён `filesystem`/`memory`. `LLM_BASE_URL`/`LLM_API_KEY` остаются только в env. Подробности — [ADR 0007](docs/adr/0007-domain-agnostic-core-profile-tools-and-model.md).
- **A2A 1.0 сервер и Postgres TaskStore:** каждый контейнер поднимает внутренний A2A-сервер на `A2A_PORT` (`8001`, не публикуется на хост): Agent Card по `/.well-known/agent-card.json` и JSON-RPC endpoint `/a2a` (`A2A-Version: 1.0`, операции `SendMessage`/`GetTask`/`ListTasks`); A2A SDK `a2a-sdk[fastapi]==1.4.1` изолирован в `infrastructure/a2a/` за портами `application` (`domain`/`application` не импортируют `a2a`, проверяется архитектурным тестом). **Agent Card** читается заново на каждый запрос из Nacos Agent Registry (`agentName=AGENT_ID`, `label=latest`, `protocol=a2a` → `callInterface.nativeDescriptor` через Client discovery API и метаданные агента `displayName`/`description`/`iconUrl`/`provider` через Admin API `/nacos/v3/admin/ai/agents`; `NACOS_USERNAME`/`NACOS_PASSWORD` должны иметь право читать оба, в стенде это admin-пользователь `nacos`): описательные поля и `A2A AgentSkill` берутся из записи Agent Registry, а `supportedInterfaces` (`JSONRPC`, `protocolVersion: 1.0`, внутренний URL), `capabilities` (`streaming=false`, `push_notifications=false`), `version` рантайма, `defaultInputModes=["text/plain"]`, `defaultOutputModes=["application/json"]` и режимы A2A AgentSkill всегда задаёт рантайм — значения в Nacos перезаписываются. Ошибки карточки — `503 {"error":{"code","message"}}`: `agent_card_not_found` (нет/disable/offline/нет a2a-интерфейса), `agent_card_invalid` (невалидный/неполный `nativeDescriptor`, включая пустые `skills`), `nacos_unavailable` (Nacos недоступен); fallback на Agent Profile нет, ошибки не влияют на Runs и `/ready`. Agent Profile (`agent.profile.<agent_id>`) остаётся источником Prompt/Skills/`output_schema`/Tool/модели; его `name`/`description` на карточку не влияют, других A2A-полей (кроме опционального `agent_card_url` для внешнего агента-цели делегирования, ADR 0010) в профиле нет; AgentSpecs Registry не используется. A2A Task хранится в Postgres (`a2a_tasks`, миграция `0004`) и переживает рестарт контейнера; Task ↔ Run 1:1 (`taskId` = `run_id`), состояния мапятся на жизненный цикл Run (`SUBMITTED`→`queued`, `WORKING`→`running`, `INPUT_REQUIRED`→`waiting_hitl`, `COMPLETED`→`completed` + artifact `output` с валидированным JSON, `FAILED`→`failed` с `metadata.runStatus`, `CANCELED`→`cancelled`), `SendMessage` идемпотентен по `messageId`/metadata, write-вызов с Approval возвращает `TASK_STATE_INPUT_REQUIRED` без вызова MCP. `CancelTask`, внешние auth/mTLS/streaming/push и gRPC/REST вне scope. Подробности — [ADR 0008](docs/adr/0008-a2a-server-postgres-taskstore.md) и [ADR 0009](docs/adr/0009-agent-card-from-nacos-agent-registry.md).
- **Agent Card в Nacos Agent Registry (UI/API):** в консоли Nacos 3.3.1 (**AI → Agents**, не AgentSpecs) заведите агента `agentName = AGENT_ID` (`operator`/`default`/`minimal`) с метаданными (`displayName`, `description`, `iconUrl`, `provider` `{name,url}`, `tags`) и call interface `protocol=a2a`, `protocolVersion=1.0`, `descriptorMediaType=application/json`, `endpointSourceOrder=["DECLARED","RUNTIME"]`, `nativeDescriptor` (A2A 1.0 JSON с `description`, `provider`, `iconUrl`, `documentationUrl`, `skills: [{id,name,description,tags,examples}]`), затем **Submit for review** → **Publish** (в этом стенде submit сразу переводит версию в `online`, а publish для уже online-версии возвращает `400` — это штатно). Через Console API: `POST /v3/console/ai/agents/draft` (первый draft — с метаданными) → `POST .../submit` → `POST .../publish`; метаданные правятся `PUT /v3/console/ai/agents`, новая online-версия — `POST .../draft` с новым `version` и `callInterfaces` (без метаданных). Проверка карточки: `docker compose --profile s2.5 exec -T agent-operator python -c "import urllib.request; print(urllib.request.urlopen('http://agent-minimal:8001/.well-known/agent-card.json').read().decode())"`; правки метаданных и новой версии видны на следующем запросе без рестарта. Проверка ошибок: удалить/disable/offline запись или убрать `a2a`-интерфейс → `503`/`agent_card_not_found`; `nativeDescriptor` с `skills: []` или без обязательных полей → `503`/`agent_card_invalid`; `docker compose --profile s2.5 stop nacos` → `503`/`nacos_unavailable`; при этом `/ready` и Runs не зависят от карточки. Полный пошаговый рецепт с JSON — [GUIDE.md](GUIDE.md), раздел 3.2, шаг 6.
- **Снимок Run:** при создании Run в `runs.agent_id` и `runs.profile_snapshot` (JSONB) фиксируются `agent_id`, dataId/md5/sha256 профиля, key/version/label/md5/sha256 Prompt, Skills (версии/метки/md5/sha256), итоговые инструкции, полная `output_schema` с `output_schema_sha256`, `model`, `mcp_servers`/`tools`, `required_servers`, `tool_decisions` (эффективные решения Policy по каждому зарегистрированному Tool) и общий hash. Правки в Nacos (Prompt/Skill/Profile/схема/Tool/модель) после создания Run не меняют существующий/ожидающий Run (resume approval (S4a) использует снимок), но влияют на новые Runs. Audit `run.created` содержит `agent_id`, `model` и `profile_snapshot`-сводку (hash/версии/хэши, `output_schema_sha256`, `model`, `required_servers`, `tool_decisions`) без полных текстов, полной схемы и секретов.
- Демо-заметки: 6 markdown-файлов в `notes/` (книги, путешествия, рецепты, фильмы, походы, кофе — не телеком). В контейнер они монтируются в `/data` только на чтение; модель и инструменты работают с путями вида `/data/books.md`.
- Реестр инструментов — [config/tools.yaml](config/tools.yaml) (deny-by-default). Каждая запись задаёт MCP Server, Tool, `risk_tier`, `policy` и (для write) верификатор `verify`:
  - `filesystem`: шесть read-инструментов (`list_directory`, `directory_tree`, `search_files`, `read_text_file`, `read_multiple_files`, `get_file_info`) — `read_only` + `allow`;
  - `memory`: `search_nodes`, `open_nodes`, `read_graph` — `read_only` + `allow`; `create_entities`, `add_observations` — `non_idempotent_write` + `require_approval` + `verify: memory.open_nodes` (верификатор read-after-crash через `open_nodes`).
  - `runtime`: `delegate_to_agent` — `idempotent_write` + `allow`, `runtime: true` (собственная A2A-идемпотентность, Ledger не оборачивает).
  - Всё остальное (write-инструменты filesystem, deprecated `read_file`, `read_media_file`, delete/relation-инструменты memory и любые неизвестные имена) не попадает в список инструментов модели. `deny` и `human_only` поддерживаются реестром и тоже скрываются.
- `PolicyEngine` (чистые правила в `domain/tools.py`) и `ToolGate` (application) применяют Policy к каждому вызову: `allow` → MCP-вызов → audit `tool.called`; `deny`/`human_only`/неизвестный Tool → MCP не вызывается, модель получает структурированный отказ `{tool, code, message, next_action}`, в аудит пишется `policy.denied`; `require_approval` → вызов откладывается через Pydantic AI deferred tools, создаётся pending HITL (`payload={"args": ...}`), Run переходит в `waiting_hitl`, аудит получает `policy.approval_required` и `hitl.requested`. Если модель всё же называет скрытый Tool, runtime подменяет вызов на внутренний refusal-инструмент, который скрыт от модели и возвращает структурированный отказ.
- **Ledger write-вызовов (`tool_ledger`, миграция `0006`):** после разрешения Policy (включая Approval после решения человека) MCP-backed write Tool с `risk_tier` `idempotent_write`/`non_idempotent_write` проходит `claim → вызов MCP → complete/fail` через `LedgerService`; read-only Tool и runtime-owned `delegate_to_agent` идут прежним путём. Ключ `sha256(canonical_json({task_id, tool_name, args}))` (тип `LedgerKey`, `task_id` = бизнес-ключ задачи, не `run_id`) и `args_hash` (`ArgsHash`) считаются чистыми функциями `domain/ledger.py`; `canonical_json` сортирует ключи, использует компактные разделители `(",", ":")`, UTF-8, запрещает `NaN`/`Infinity` и экранирует NUL (`\u0000`). Строка `tool_ledger` хранит `run_id`/`task_id`/`tool_name`/`args_hash`/`status`/`owner_id`/`attempt`/`lease_expires_at`/`result`/`error`/`claimed_at`/`completed_at`; статусы `claimed | completed | failed | uncertain` закреплены CHECK-констрейнтом; restricted-роль приложения получает `SELECT, INSERT, UPDATE`, а унаследованный из `0002` `DELETE` (и `TRUNCATE`/`REFERENCES`/`TRIGGER`, права `PUBLIC`) отозван и проверяется e2e. `INSERT … ON CONFLICT DO NOTHING RETURNING` делает claim атомарным, Lease (TTL 60 с, `owner_id`, `attempt`) продлевается периодическим heartbeat во время вызова MCP и вручную только владельцем, `complete`/`fail`/`mark_uncertain` принимаются только от владельца, а просроченный Lease перехватывается атомарным `UPDATE … WHERE status='claimed' AND lease_expires_at < now() RETURNING` с `attempt+1`. Повтор после `completed` возвращает сохранённый `result` без вызова MCP и пишет `ledger.replayed`; активный чужой Lease даёт структурированный отказ `ledger_in_progress` без вызова MCP; `failed` (только подтверждённая ошибка `ToolFailed`; в `error` только `code`/`error_type`) и `uncertain` (неоднозначный исход/ошибка сериализации результата после эффекта, `tool_outcome_uncertain`/`tool_result_not_serializable`) терминальны и автоматически не повторяются. `result`/`error` санитизируются от NUL перед записью в `jsonb`. Audit events `ledger.claimed/completed/failed/uncertain/replayed` пишутся от `runtime` с payload только `{idempotency_key, attempt, status}` (+ `error_code` для `failed`/`uncertain`) без сырых аргументов и результата. При takeover просроченного Lease `WriteVerifier` (`applied | not_applied | unknown`) читает фактическое состояние до повтора: `applied` завершает ключ с read-back без вызова MCP, `not_applied` повторяет под новым `attempt`/Lease, `unknown` переводит ключ в `uncertain`, создаёт pending HITL `kind=verification` и переводит Run в `waiting_hitl` без автоповтора; неоднозначные ошибки вызова и несериализуемый результат также эскалируются в HITL `verification`.
- Провайдер: DeepSeek через OpenAI-совместимый endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`). Pydantic AI v2 использует `MCPToolset` (класс `MCPServerStreamableHTTP` удалён в v2) и модель `deepseek-flash` по умолчанию (`deepseek-chat` — устаревший legacy-алиас); подробности — [ADR 0004](docs/adr/0004-pydantic-ai-v2-toolset-and-deepseek-model.md), политика и аудит — [ADR 0005](docs/adr/0005-policy-toolgate-and-append-only-audit.md).
- Финальный результат Run валидируется JSON Schema `output_schema` из Agent Profile (draft 2020-12) через динамический `StructuredDict(copy.deepcopy(output_schema), validate=True)` Pydantic AI и явную зависимость `jsonschema`; `output_type=[structured, DeferredToolRequests]`. Свободный текст как результат не принимается: ошибка валидации возвращается модели как структурированный tool result и повторяется, после исчерпания retry Run завершается `failed` с кодом `invalid_output` (сообщение про `output_schema`), а `message_history`, `usage` и `error` сохраняются. Новый агент с другой схемой — только новый Agent Profile (и при необходимости Prompt/Skills) и запись Agent Card в Nacos Agent Registry, без изменения Python-кода.
- Фоновый воркер внутри каждого процесса рантайма (один контейнер = один `AGENT_ID`): забирает только `queued` Runs своего `agent_id`, исполняет агента по инструкциям из `runs.profile_snapshot` (Run без снимка, включая legacy-снимок без `output_schema`, завершается `failed` с `run_snapshot_missing`, fallback-инструкций нет, а очередь продолжает обрабатывать следующие Runs), сохраняет `message_history`, `conversation` (для resume approval/input/verification), `output`, `usage`, статус (`running` → `completed`/`failed`/`waiting_hitl`) и `error`; после очереди `queued` воркер атомарно забирает `claim_next_resumable` `waiting_hitl` Runs с решёнными HITL-заявками (`approval`/`input`/подтверждённая `verification`) и без pending HITL (ожидающий Run в памяти не держится) и возобновляет `conversation` через `DeferredToolResults` (`approvals` и `calls`), а на каждой итерации истекает просроченные pending HITL; при штатной остановке процесса прерванный `queued` Run возвращается в `queued`, а прерванный resume — в `waiting_hitl`.
- Аудит: `audit_events` append-only, события `run.created`, `tool.called`, `policy.denied`, `policy.approval_required`, `hitl.requested`, `hitl.resolved`, `hitl.expired`, `ledger.claimed`, `ledger.completed`, `ledger.failed`, `ledger.uncertain`, `ledger.replayed`, `budget.exceeded`. `run.created` содержит `agent_id` и `profile_snapshot` (общий hash, версии/хэши профиля, Prompt, Skills и `output_schema_sha256`), но не полные тексты Prompt/Skills и не полную схему. Payload не содержит секретов и содержимого заметок/сообщений/аргументов, результатов Tool, ответов и комментариев человека; аргументы write-вызова хранятся только в payload HITL-запроса (нужны оператору для решения). Символ `\u0000` санитизируется до записи в `jsonb`. Приложение подключается к Postgres под ролью `POSTGRES_APP_USER`, у которой на `audit_events` есть только `SELECT`/`INSERT`: `UPDATE`/`DELETE` падают с `permission denied`. Миграции выполняет admin-роль `POSTGRES_USER`.
- **Трейсинг Langfuse (`S5b`):** при `LANGFUSE_TRACING_ENABLED=true` и заданных `LANGFUSE_HOST`/`LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY` спаны Pydantic AI (`invoke_agent`/`chat`/`execute_tool`) и Runtime (`run`, `hitl.request`, `hitl.wait`) уходят в Langfuse Cloud по OTLP/HTTP на `{LANGFUSE_HOST}/api/public/otel/v1/traces` с Basic auth; общий trace id вычисляется детерминированно из `run_id`, поэтому пауза/resume/рестарт и HITL-решения/истечение остаются в одном трейсе. Атрибуты: `run.id`, `task.id`, `hitl.kind`, `tool.name`, `tool.risk_tier`, `ledger.replayed`; usage и метаданные экспортируются всегда, содержимое сообщений/аргументов/результатов — только при `LANGFUSE_CAPTURE_CONTENT=true` (по умолчанию `false`). С выключенным флагом или без ключей трейсинг — no-op (warning без значений секретов), стенд стартует и Runs проходят; ошибки экспорта и недоступный Langfuse не ломают Run, shutdown ограничен по времени. См. GUIDE.md, раздел 4.6, и [ADR 0016](docs/adr/0016-langfuse-otel-tracing.md).
- `GET /hitl?status=pending` и `runtime inbox` показывают очередь HITL (`approval`, `input`, `verification`), `POST /hitl/{id}/resolve` принимает однократное kind-специфичное решение: `{"approved": bool, "comment"}` (CLI `runtime approve`/`reject`), `{"text": string}` (CLI `runtime answer`) или `{"confirmed": bool, "comment"}` (CLI `runtime confirm [--reject] [--comment]`) — `409` при повторе или истечении TTL, `404` для неизвестного id, `422` для неподходящего тела/kind; `GET /runs/{run_id}/audit` и `runtime audit <run_id>` — упорядоченную цепочку Audit event Run. TTL 24 часа переводит просроченный pending в `expired`, а Run — в `failed` (`hitl_expired`). После approve Run возобновляется из `runs.conversation`/`runs.message_history` (включая рестарт процесса), проходит write через Ledger и останавливается на Post-action verification с receipt; `confirmed: true` доводит Run до `completed`, `confirmed: false` — до `failed`/`verification_rejected`; reject Approval не вызывает MCP и завершает Run отчётом об отказе. `runtime answer` возобновляет Run, задавший вопрос через `ask_human`. Бюджеты Run реализованы в S5a, трейсинг Langfuse — в S5b (см. выше); resume родителя при HITL-делегировании остаётся вне тикета #8.

## Переменные окружения

Все имена и значения по умолчанию — в [.env.example](.env.example). Реальный `.env` игнорируется git; секреты в репозиторий не попадают. Переменные окружения оболочки имеют приоритет над `.env` при подстановке в compose.

| Переменная | Обязательна | Назначение |
|---|---|---|
| `AGENT_RUNTIME_PORT` | нет (`8000`) | loopback-порт хоста для HTTP API (только compose) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | да (`${VAR:?}` в compose) | owner/admin-роль для init и Alembic-миграций, пароль и имя БД; `POSTGRES_PASSWORD` задайте свой |
| `POSTGRES_APP_USER` | нет (`agent_runtime_app`) | restricted-роль приложения (создаётся миграцией `0002`): DML на `runs`/`hitl_requests`, `SELECT`/`INSERT`/`UPDATE` на `tool_ledger` и только `SELECT`/`INSERT` на `audit_events` |
| `POSTGRES_APP_PASSWORD` | да (`${VAR:?}` в compose) | пароль restricted-роли приложения; задайте свой (не равен admin-паролю) |
| `POSTGRES_HOST`, `POSTGRES_PORT` | нет (`postgres`, `5432`) | адрес БД внутри docker-сети |
| `READINESS_TIMEOUT_S` | нет (`2`) | сколько `/ready` ждёт ответа Postgres, MCP и Nacos |
| `LLM_BASE_URL`, `LLM_MODEL` | нет (`https://api.deepseek.com`, `deepseek-flash`) | OpenAI-совместимый endpoint DeepSeek и модель-дефолт для профилей без `model.name` |
| `LLM_API_KEY` | для живых прогонов | ключ DeepSeek (только env); пустой ключ → Run падает с `llm_not_configured` |
| `LLM_THINKING`, `LLM_TEMPERATURE` | нет (`false`, пусто) | глобальные дефолты несекретных `model`-настроек Agent Profile |
| `MCP_SERVERS` | нет (`filesystem=http://mcp-filesystem:3001/mcp` в `.env.example`) | карта `id=url` через запятую или JSON-объект для MCP-серверов из `config/tools.yaml`; для s2+ добавьте `memory=http://mcp-memory:3001/mcp` |
| `TOOLS_CONFIG_PATH` | нет (`config/tools.yaml`) | путь к YAML-реестру инструментов |
| `WORKER_POLL_INTERVAL_S` | нет (`0.25`) | период опроса `queued` Runs фоновым воркером, секунды |
| `RUN_BUDGET_MAX_STEPS` | нет (`20`, ≥ 1) | дефолтный лимит шагов (ответов модели) для нового Run, если `POST /runs` не переопределил `budget.max_steps` |
| `RUN_BUDGET_MAX_TOKENS` | нет (пусто = без лимита, ≥ 1) | дефолтный лимит суммарных токенов (`input_tokens + output_tokens`) для нового Run |
| `RUN_BUDGET_MAX_WALL_CLOCK_S` | нет (пусто = без лимита, > 0) | дефолтный wall-clock deadline Run в секундах от первого старта (`usage.started_at`), включая время ожидания HITL |
| `RUN_MIGRATIONS` | нет (`true`) | выполнять ли `alembic upgrade head` в `entrypoint.sh`; в compose `s2.5` включено только у `agent-operator`, внутренние воркеры работают с `false` после его healthcheck |
| `AGENT_ID` | нет (`default`; в `s2.5` задан сервисам: `operator`, `default`, `minimal`, `coordinator`) | Agent Profile id (`agent.profile.<AGENT_ID>`) и `agentName` записи Agent Card в Nacos Agent Registry, которые обслуживает контейнер: воркер забирает только его Runs, `/ready` проверяет его MCP-серверы, `POST /runs` без `agent_id` выбирает его по умолчанию, а `GET /.well-known/agent-card.json` читает запись `agentName=AGENT_ID` |
| `A2A_PORT` | нет (`8001`; `expose` только внутри docker-сети) | внутренний порт A2A-сервера контейнера (Agent Card `/.well-known/agent-card.json` и JSON-RPC `/a2a`); на хост не публикуется; подставляется в `{a2a_port}` шаблона локального Agent Card URL цели делегирования |
| `A2A_PUBLIC_URL` | нет (в compose задан сервисам как `http://agent-<id>:${A2A_PORT:-8001}`) | базовый URL, который Agent Card публикует в `supportedInterfaces[0].url` (итоговый endpoint `.../a2a`) |
| `A2A_CLIENT_TIMEOUT_S` | нет (`60`; `1..600`) | таймаут исходящих A2A-вызовов координатора (`delegate_to_agent`: чтение Agent Card + блокирующий `SendMessage`); таймаут мапится в структурированную ошибку `a2a_unavailable` |
| `A2A_LOCAL_CARD_URL_TEMPLATE` | нет (`http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`) | шаблон URL Agent Card локальной цели делегирования из Nacos Agent Profile; поддерживает обязательный `{agent_id}` и `{a2a_port}`, валидируется при загрузке Settings |
| `NACOS_URL` | нет (`http://nacos:8848`) | адрес Nacos Client/Admin API v3 (корень сервера; суффикс `/nacos` допускается) |
| `NACOS_NAMESPACE` | нет (`public`) | namespace для конфигов, Prompt/Skill Registry и Agent Registry (Agent Card) |
| `NACOS_GROUP` | нет (`DEFAULT_GROUP`) | группа Config Center для dataId конфигов (AI Prompt/Skill используют namespace) |
| `NACOS_USERNAME` | нет (`nacos`) | пользователь Nacos, под которым runtime логинится и получает `accessToken`; для отдачи Agent Card должен иметь право читать Client discovery (`/nacos/v3/client/ai/agents`) и Admin API (`/nacos/v3/admin/ai/agents`) — admin-пользователь стенда `nacos` может |
| `NACOS_PASSWORD` | да (`${NACOS_PASSWORD:?}` в compose; только `.env`) | пароль Nacos-пользователя; им же инициализируется admin `nacos` локального контейнера; этот пользователь читает оба API Agent Registry (Client discovery и Admin `/nacos/v3/admin/ai/agents`) для Agent Card |
| `NACOS_CONSOLE_PORT` | нет (`8080`, только compose) | loopback-порт хоста для консоли/Console API Nacos |
| `NACOS_AUTH_TOKEN` | да для локального Nacos (compose; только `.env`) | Base64-секрет подписи токенов Nacos (≥ 32 байт после декодирования) |
| `NACOS_AUTH_IDENTITY_KEY`, `NACOS_AUTH_IDENTITY_VALUE` | да для локального Nacos (compose; только `.env`) | server identity для внутренних запросов Nacos |
| `LANGFUSE_TRACING_ENABLED`, `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_CAPTURE_CONTENT` | нет (`false`, пусто, пусто, пусто, `false`) | трейсинг Langfuse Cloud (S5b): OTLP/HTTP на `{LANGFUSE_HOST}/api/public/otel/v1/traces` с Basic auth; активен только при `true` + host + обоих ключах, иначе no-op и warning; `LANGFUSE_CAPTURE_CONTENT=false` подавляет содержимое сообщений/аргументов/результатов (только метаданные/usage), `true` разрешает |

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
uv run pytest -m e2e         # приёмка против поднятого compose-стека (s2/s2.5/s4/s5, см. ниже)
uv run pytest -m llm         # мини-eval на живом DeepSeek (4 фиксированные задачи; нужен ключ и стек с живым endpoint)
uv run pytest -m tracing     # живой Langfuse Cloud (нужны LANGFUSE_* и стек с трейсингом)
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

Тест проверяет: `POST /runs` → `202`, Run доходит до `completed` с `output`, валидным по `output_schema` демо-профиля; реальные инструменты `mcp-filesystem` (`list_directory`, `search_files`, `read_text_file`) вызваны и их вывод дошёл до модели; модель видит только разрешённые инструменты; повторный `POST` с тем же `idempotency_key` возвращает тот же Run без второго исполнения; свободный текст отклоняется; CLI `run`/`status`/`health` работают против HTTP API.

Для ручной проверки stub можно запустить отдельно: `uv run python -m tests.support.llm_stub --port 18089` (тогда `pytest -m e2e` одновременно не запускайте — порт занят).

### E2E S2/S2.5: policy, audit, `mcp-memory`, Nacos и scripted LLM stub

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp"
docker compose --profile s2.5 up -d --build --wait
uv run pytest -m e2e
# Только S0/S1-сценарии на профиле s1:
# uv run pytest -m e2e tests/e2e/test_s0_stack.py tests/e2e/test_s1_runs.py
```

Nacos-e2e читает `NACOS_USERNAME`/`NACOS_PASSWORD`/`NACOS_NAMESPACE`/`NACOS_GROUP`/`NACOS_CONSOLE_PORT` из окружения, а при отсутствии — из `.env`. `tests/e2e/conftest.py` перед прогоном заводит фиксированные профили и Agent Cards multi-agent compose через Console API Nacos (жизненный цикл draft → review → publish; для Agent Registry — draft → submit → publish): Prompt `notes-base` + Skills `notes-reading`/`knowledge-graph` + `agent.profile.default` (заметки), Prompt `minimal-base` + Skill `minimal-skill` + `agent.profile.minimal` (минимальная схема `answer`), `agent.profile.operator`, Prompt `coordinator-base` + `agent.profile.coordinator` (только runtime-Tool `delegate_to_agent`), а также демо-карточки Agent Registry для `operator`/`default`/`minimal`/`coordinator` (`displayName`/`description`/`provider`/`iconUrl`/`documentationUrl` и `A2A AgentSkill`); тексты фикстур лежат только в `tests/support/fixtures.py`. `tests/e2e/test_s25_nacos.py` проверяет:

- создание и чтение конфига через Console API Nacos (`http://127.0.0.1:${NACOS_CONSOLE_PORT:-8080}/v3/console/cs/config`) с логином/`accessToken`, `/ready` `200` с `nacos: ok`;
- остановку реального контейнера `nacos`: `/ready` `503` с `nacos: unavailable` (при `/health` `200`), отказ нового `POST /runs` с `503` и `{"error":{"code":"nacos_unavailable",...}}`;
- возврат Nacos: `/ready` снова `200` со всеми `ok`.

`tests/e2e/test_s25_agent_config.py` проверяет S2.5a-2 на реальном Nacos:

- композицию Prompt (с подстановкой `{{notes_dir}}`) и Skills в объявленном порядке в инструкциях, которые получает scripted LLM stub; `agent_id` в `POST/GET /runs`;
- смену Prompt в Nacos (версия 2.0.0 / label `latest`): новый Run получает новые инструкции, старый Run/`runs.profile_snapshot`/audit не меняются; профиль с закреплённой `version` продолжает получать старую версию;
- жизненный цикл Skill Registry через Console API (upload ZIP с `SKILL.md` и опциональным файлом → draft → submit → review → publish → online/latest);
- область идемпотентности `(agent_id, task_id)`: одинаковый ключ у разных агентов создаёт разные Runs, повтор в рамках агента возвращает `200` и тот же Run;
- Audit `run.created` содержит `agent_id` и `profile_snapshot` (hash/версии/хэши, включая `output_schema_sha256`), но не тексты Prompt/Skills, не полную схему и не секреты; снимок сохранён в Postgres JSONB с полной `output_schema` и её хэшем;
- отсутствующий профиль, невалидный YAML профиля, невалидная `output_schema` (`output_schema_invalid`) и отсутствующий Prompt дают структурированные `503`-ошибки без создания Run; невалидный `agent_id` — `422`.

`tests/e2e/test_s25_profile_tools_model.py` проверяет S2.5a-4 на реальном Nacos, MCP-стенде и scripted stub:

- профиль с ограниченным Tool (`tools: [read_text_file]`) и другой моделью (`deepseek-alt-model`, `thinking`, `temperature`) выполняет Run; модель видит в запросе только `read_text_file`/`final_result`, скрытые Tool отсутствуют, вызовы скрытых Tool дают `policy.denied`/`not_selected_by_profile`;
- неизвестный Tool/сервер и секретоподобное поле (`api_key`) отклоняются на `POST /runs` с `503`/`agent_profile_invalid` без создания Run;
- профиль только с `filesystem` не показывает memory Tool, не создаёт HITL и не пишет `memory.jsonl`; профиль, выбравший `create_entities`, по-прежнему уходит в `waiting_hitl` (`require_approval` не ослабляется);
- снимок в Postgres и audit `run.created` содержат `model`, `required_servers`, `tool_decisions`, хэши/версии и не содержат текстов Prompt/Skills и секретов.

`tests/e2e/test_s25_schema_output.py` проверяет S2.5a-3 на реальном Nacos и scripted stub:

- два Agent Profile с разными JSON Schema и разными Prompt/Skills (демо-заметки и минимальный `answer`-профиль) работают без изменения кода и возвращают `output` своей формы; схема видна модели параметрами output-tool;
- `RETRY_OUTPUT`: ошибка валидации по схеме возвращается модели, и после повтора Run завершается `completed` валидным результатом;
- `INVALID_OUTPUT`: после исчерпания retry Run завершается `failed`/`invalid_output` (сообщение про `output_schema`), usage/message_history сохранены в Postgres;
- изменение `output_schema` в Nacos после создания Run не меняет старый Run/снимок/audit, но применяется к новому Run; снимки содержат полную схему и `output_schema_sha256`, audit-сводка — только хэш;
- профиль с рекурсивным `$ref`, `oneOf` или draft-07 схемой отклоняется на `POST /runs` с `503`/`output_schema_invalid`.

`tests/e2e/test_s25_multi_agent_containers.py` проверяет S2.5b-5 на реальном multi-agent compose-стенде:

- `/ready` каждого контейнера отвечает `200` и проверяет Postgres, Nacos и MCP-серверы своего `AGENT_ID`: `agent-operator` — `mcp_filesystem`, `agent-default` — `mcp_filesystem` + `mcp_memory`, `agent-minimal` — `mcp_memory`, `agent-coordinator` — только `database` и `nacos` (runtime-Tool `delegate_to_agent` не MCP);
- все четыре рантайм-контейнера запущены из одного образа; только `agent-operator` публикует loopback-порт, `agent-default`/`agent-minimal`/`agent-coordinator` — без публикации на хост;
- `POST /runs` на операторском API с `agent_id=default` / `agent_id=minimal` (и без `agent_id` → профиль контейнера `operator`) создаёт Runs в общей БД, реплеи возвращают тот же Run, а разные агенты с одинаковым ключом получают разные Runs; каждый Run завершается своим контейнером с валидным `output` своей JSON Schema, в инструкциях stub видит свой Prompt/Skill, `GET /runs/{id}` отдаёт `agent_id`, audit `run.created` и `runs.profile_snapshot` содержат `agent_id`;
- остановка `agent-minimal`: Run для `default` завершается другим контейнером, а Run для `minimal` остаётся `queued` (чужие воркеры его не забирают); после `docker compose start agent-minimal` он завершается контейнером `agent-minimal`.

`tests/e2e/test_s25_a2a_server.py` проверяет S2.5b-6/S2.5b-6a на реальном multi-agent compose-стенде с A2A-клиентом `a2a-sdk`:

- демо-карточки `operator`/`default`/`minimal` создаются и публикуются через Nacos Agent Registry (Console API draft → submit → publish, как у консоли); Agent Card `/.well-known/agent-card.json` на внутреннем `:8001` отдаёт `name`/`description`/`provider`/`iconUrl`/`documentationUrl` и `A2A AgentSkill` из Agent Registry с нормализованными `supportedInterfaces` (`JSONRPC`/`protocolVersion: 1.0`), `capabilities` (`streaming=false`, `push_notifications=false`), `version` рантайма и режимами `text/plain`/`application/json`; опубликованный loopback API `:8000` карточку не отдаёт; порт `8001` не публикуется на хост ни у одного контейнера;
- правка метаданных (`displayName`/`description`/`iconUrl`/`provider`) и публикация новой online-версии с новыми `A2A AgentSkill` применяются на следующем запросе без рестарта контейнера; неподдерживаемые `supportedInterfaces`/`capabilities`/`version`/`defaultInputModes`/`defaultOutputModes` и режимы skill из `nativeDescriptor` перезаписываются рантаймом;
- структурированные ошибки `503` (`agent_card_not_found` для отсутствующей/disabled/offline записи и версии без `a2a`-интерфейса, `agent_card_invalid` для неполного/невалидного `nativeDescriptor` с пустыми `skills`, `nacos_unavailable` при остановленном Nacos); при ошибке карточки `/ready` остаётся `200`, Run для этого агента завершается штатно; после восстановления демо-состояние карточек возвращается;
- `SendMessage` создаёт Run (`taskId` = `run_id`), блокирующий ответ возвращает `TASK_STATE_COMPLETED` с artifact `output`, равным валидированному `output` Run; `GetTask` и сырой JSON-RPC с `A2A-Version: 1.0` возвращают то же состояние;
- повторный `SendMessage` с тем же `messageId` (и с metadata `idempotency_key`) возвращает тот же Run/Task, не создаёт дубль и не вызывает LLM повторно;
- write-вызов с `require_approval` через A2A даёт `TASK_STATE_INPUT_REQUIRED` и Run `waiting_hitl`, pending HITL создан, `memory.jsonl` не изменён; повтор сообщения остаётся идемпотентным;
- `docker compose restart agent-minimal` не теряет A2A-задачу: `GetTask` и повторный `SendMessage` после рестарта читают её из Postgres `a2a_tasks` и возвращают `TASK_STATE_COMPLETED` с тем же артефактом.

`tests/e2e/test_s25_coordinator_delegation.py` проверяет S2.5b-7 на реальном multi-agent compose-стенде (scripted LLM stub + fake внешний A2A HTTP-сервер на `host.docker.internal:${EXTERNAL_A2A_STUB_PORT:-18090}`):

- `agent-coordinator` (профиль только с `delegate_to_agent`, без MCP) делегирует задачу в `agent-minimal` (другой контейнер, другая JSON Schema) по A2A HTTP; оба Run завершаются `completed`, `taskId = run_id` ребёнка, `GET /runs/{id}` показывает `agent_id` и `parent_run_id`, `output` родителя валиден по `COORDINATOR_OUTPUT_SCHEMA` и агрегирует `output` ребёнка;
- audit-цепочка: `run.created` родителя (`agent_id=coordinator`), `tool.called` с `tool_name=delegate_to_agent` и payload `target_agent_id`/`child_run_id`/`child_status`/`delegation_ok`, `run.created` ребёнка (`agent_id=minimal`, `parent_run_id=parent_id`);
- повторный вызов `delegate_to_agent` с тем же явным `idempotency_key` из того же родительского Run переиспользует тот же дочерний Run (`parent_run_id`), в Postgres одна строка ребёнка, LLM ребёнка не вызывается повторно;
- внешний A2A-агент, зарегистрированный в Nacos только Agent Profile с `agent_card_url`, вызывается так же, как локальный (реальный HTTP-запрос к внешнему серверу с `messageId`/idempotency key и metadata `parent_run_id`, результат агрегируется в `output` координатора);
- недоступный A2A-эндпоинт и неизвестный `agent_id` дают структурированные Tool-ошибки (`a2a_unavailable`/`agent_not_found`), родительский Run при этом завершается `completed` с валидным `output`, а `tool.called` фиксирует `delegation_ok=false`/`error_code`.

`tests/e2e/test_s25_hitl_delegation.py` проверяет S2.5b-8 на реальном multi-agent compose-стенде:

- Coordinator (`agent_id=coordinator`) делегирует `agent=default` задачу `S2_WRITE_APPROVAL`; дочерний Run и A2A Task уходят в `waiting_hitl`/`TASK_STATE_INPUT_REQUIRED`, родительский Run также остаётся `waiting_hitl` без `output`/`error` (второго хода модели и `final_result` нет), а единственный pending HITL — Approval ребёнка (`create_entities`, аргументы, TTL 24 часа), видимый через `GET /hitl?status=pending` и `runtime inbox`;
- `memory.jsonl` не создан/пуст; audit родителя содержит `run.created` и `tool.called` `delegate_to_agent` с `target_agent_id`/`child_run_id`/`child_status=waiting_hitl`/`delegation_ok=false`/`error_code=child_waiting_hitl` и без Approval/HITL событий, audit ребёнка — `run.created` с `parent_run_id`, `policy.approval_required`, `hitl.requested` и `tool.called` только для `search_nodes` (без write-Tool);
- повторный A2A `SendMessage` с тем же `messageId` и с тем же metadata `idempotency_key` возвращает тот же Task/Run и один pending HITL, повторный `POST /runs` с тем же ключом — того же родителя; LLM повторно не вызывается;
- после `docker compose restart agent-default agent-coordinator` `GetTask` ребёнка остаётся `TASK_STATE_INPUT_REQUIRED`, оба Run — `waiting_hitl`, pending Approval и audit-цепочки сохранены; CLI `status`/`audit` совпадают с API.

`tests/e2e/test_s3_ledger.py` проверяет S3a Ledger через HTTP API с тестовой политикой и управляемым MCP stub (`tests/support/mcp_stub.py` на `host.docker.internal:${MCP_STUB_PORT:-18091}`):

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp,ledgerstub=http://host.docker.internal:18091/mcp"
$env:TOOLS_CONFIG_PATH = "config/tools.s3-test.yaml"
docker compose --profile s3 up -d --build --wait
uv run pytest -m e2e tests/e2e/test_s3_ledger.py
```

- `config/tools.s3-test.yaml` — production-реестр плюс тестовый сервер `ledgerstub` с write-Tool `stub_write` (`non_idempotent_write` + `allow`), чтобы проверить Ledger-путь независимо от Approval (S3); после каждого успешного `stub_write` тест подтверждает `verification`-receipt через API; тест временно публикует профиль `default` с `stub_write` и восстанавливает демо-профиль;
- повторный write-вызов в одном Run: MCP получил ровно один вызов/побочный эффект, второй ответ — replay из `tool_ledger`, audit-цепочка `run.created → ledger.claimed → ledger.completed → tool.called → hitl.requested → hitl.resolved → ledger.replayed → hitl.requested → hitl.resolved`, CLI `audit` совпадает с API, payload без сырых аргументов/результата;
- параллельные вызовы в одном ходе модели (stub с задержкой): один Lease/один MCP-вызов и один side effect, второй вызов получает структурированный отказ `ledger_in_progress`, в `tool_ledger` одна строка `completed` с `attempt=1`;
- аргументы с `\u0000`: ключ считается по каноническому JSON с экранированным NUL, результат санитизируется перед записью в `jsonb`;
- data-level через `psql` под restricted-ролью: `idempotency_key = sha256(canonical_json({task_id, tool_name, args}))` (без `run_id`), `status/attempt/result/run_id/task_id`, `task_id` = бизнес-ключ `POST /runs`; роль приложения не может `DELETE` строку `tool_ledger` (`permission denied`), но может `UPDATE`; миграция `0006` применяется и откатывается (`alembic downgrade 0005_run_parent` / `upgrade head`);
- реальный Postgres SQL репозитория (e2e-проба внутри `agent-runtime` под restricted-ролью): атомарный claim/ON CONFLICT, owner-only heartbeat/complete/fail/mark_uncertain, takeover только после истечения Lease с `attempt+1`, NUL-санитизация результата;
- replay одного бизнес-ключа в другом Run и другом агенте (`AGENT_ID=s3second` в отдельном контейнере, тот же `POST /runs` `idempotency_key`): второй Run завершается `completed` через `ledger.replayed`, MCP/side effect остаётся один, строка `tool_ledger.run_id` указывает на первый Run;
- read-after-crash через `ledgerstub.read_back`: crash-after-effect (предзаполненный просроченный `claimed` + side effect в stub) → `read_back` возвращает `found=true`, ключ `completed` с read-back (`attempt=2`) без повторного `stub_write` и подтверждением receipt; crash-before-effect → `found=false` → один повтор `stub_write` под новым `attempt`/Lease и `completed` с подтверждением receipt; ambiguous read-back (`set_read_back_unknown(True)`, ответ без `found`) → `unknown` → ключ `uncertain` (`attempt=2`, `verification_unknown`, `result=null`), Run `waiting_hitl`, pending HITL `kind=verification` с args/idempotency key/reason, audit `run.created → ledger.claimed → ledger.uncertain → hitl.requested`, без вызова `stub_write`, попытка `confirmed` возвращает `422` (унаследованная `uncertain`-эскалация остаётся на паузе), повторный `POST /runs` (`200`, тот же Run) не меняет состояние.

`tests/e2e/test_s2_policy_audit.py` проверяет на реальном compose-стеке (Postgres + `mcp-filesystem` + `mcp-memory` + `nacos` + агентские контейнеры, без внешней сети):

- `/ready` проверяет Postgres, оба MCP Server и Nacos;
- попытка write (`create_entities`/`add_observations`) → Run `waiting_hitl`, pending Approval в `GET /hitl?status=pending` и `runtime inbox`, `memory.jsonl` в томе `memory-data` не создан/пуст (data-level проверка через `docker compose exec mcp-memory`), в аудите есть `policy.approval_required` и `hitl.requested`, аргументы не попали в audit payload;
- read-вызовы обоих серверов (`read_graph`, `read_text_file`) → `tool.called`, Run `completed`;
- скрытые/неизвестные Tool (`delete_entities`, `write_file`) не показываются модели, не исполняются, модель получает структурированный отказ `{tool, code, message, next_action}`, аудит получает `policy.denied`;
- аргументы write с `\u0000` санитизируются перед записью в `jsonb` (HITL payload);
- `GET /runs/{id}/audit` и `runtime audit <run_id>` возвращают одинаковую упорядоченную цепочку;
- роль приложения `POSTGRES_APP_USER` не может `UPDATE`/`DELETE` `audit_events` (проверка через `psql` внутри контейнера `postgres`).

`tests/e2e/test_s4_durable_approval.py` проверяет S4a Durable Approval на реальном compose-профиле `s4` (Postgres + Nacos + `mcp-filesystem` + `mcp-memory` + scripted LLM stub, production-реестр `config/tools.yaml`):

```powershell
$env:LLM_BASE_URL = "http://host.docker.internal:18089"
$env:LLM_API_KEY = "stub-key"
$env:MCP_SERVERS = "filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp"
$env:TOOLS_CONFIG_PATH = "config/tools.yaml"
docker compose --profile s4 up -d --build --wait
uv run pytest -m e2e tests/e2e/test_s4_durable_approval.py
```

- Run доходит до Approval (`waiting_hitl`, pending HITL `kind=approval` с аргументами и TTL 24 часа, `memory.jsonl` пуст), затем тест реально выполняет `docker kill` контейнера `agent-runtime` → `docker compose up -d --wait`: заявка остаётся той же и `pending`, в БД одна строка HITL, audit-цепочка не меняется, LLM повторно не вызывается; `runtime approve` → Run `completed`, в `mcp-memory` ровно одна запись, в `tool_ledger` одна строка `completed` с `attempt=1`, audit `run.created → policy.approval_required → hitl.requested → hitl.resolved → ledger.claimed → ledger.completed → tool.called`, повторный `approve` → `409`;
- reject через CLI с комментарием: MCP и Ledger не вызываются, `memory.jsonl` без записи, модель получает tool result «Отклонено человеком: …», Run `completed` с валидным отчётом об отказе, audit только `hitl.resolved` (decision `rejected`), повтор решения → `409`;
- TTL: `expires_at` сдвигается в прошлое через `psql` → worker-sweep переводит HITL в `expired` и Run в `failed`/`hitl_expired`, поздний `resolve` → `409`, audit `hitl.expired`;
- повторный resume: Run с уже одобренной заявкой возвращается в `waiting_hitl` (симуляция повторной доставки после записи) → worker возобновляет сохранённую беседу, Ledger отвечает `replayed` без второго MCP-вызова, запись в `mcp-memory` остаётся одна, audit завершается `ledger.replayed`;
- HTTP-валидация `POST /hitl/{id}/resolve`: неизвестный UUID → `404`, невалидный UUID/тело → `422`.

### Живой DeepSeek (`pytest -m llm`)

```powershell
# В .env: POSTGRES_PASSWORD=..., LLM_BASE_URL=https://api.deepseek.com,
#         LLM_API_KEY=<ключ>, LLM_MODEL=deepseek-flash
# Демо-профиль заметок заведён в Nacos по GUIDE.md, раздел 3.2 (Prompt/Skills/agent.profile.default).
# Уберите временные LLM_* из окружения оболочки, если задавали их для stub.
docker compose --profile s5 up -d --build --wait
uv run pytest -m llm
```

Мини-eval (`tests/llm/test_live_deepseek.py`) содержит 4 фиксированные задачи по демо-заметкам (`books`, `travel`, `recipes`, `all-notes`): каждая проверяет, что вызван ожидаемый инструмент чтения (`read_text_file` в audit `tool.called`), Run завершился `completed` с валидным по `NOTES_OUTPUT_SCHEMA` отчётом, цитаты в `sources` — точные подстроки разрешённых файлов заметок, а usage ненулевой. Если `LLM_API_KEY` не задан или `LLM_BASE_URL` указывает на локальный stub, тест пропускается с явной причиной.

### Живой Langfuse (`pytest -m tracing`)

```powershell
# В .env: LANGFUSE_TRACING_ENABLED=true, LANGFUSE_HOST=https://cloud.langfuse.com,
#         LANGFUSE_PUBLIC_KEY=pk-lf-..., LANGFUSE_SECRET_KEY=sk-lf-...,
#         LANGFUSE_CAPTURE_CONTENT=false
docker compose --profile s5 up -d --build --wait
uv run pytest -m tracing
```

`tests/tracing/test_live_langfuse.py` читает настройки через pydantic-settings `load_settings` (env важнее `.env`), отправляет простой Run, вычисляет детерминированный `trace_id_for_run(RunId(run_id))` и опрашивает Langfuse Observations API v2 (`GET {LANGFUSE_HOST}/api/public/v2/observations?traceId=...`) до появления трейса: проверяются спаны `run`/`invoke_agent`/`chat`/`execute_tool`, атрибуты `run.id`/`task.id`/`tool.name`/`tool.risk_tier`, usage и отсутствие маркера содержимого задачи при `LANGFUSE_CAPTURE_CONTENT=false`. Второй тест при scripted LLM stub (`LLM_BASE_URL` на локальный stub) и `memory` в `MCP_SERVERS` проводит approval/verification через API и проверяет `hitl.request`/`hitl.wait`, `hitl.kind`, `tool.risk_tier` и `ledger.replayed`; без этих условий он пропускается. Без флага или ключей тесты пропускаются с явной причиной; для прогона подходит стек с реальным DeepSeek или scripted stub.

`tests/e2e/test_s5_tracing.py` (маркер `e2e`) — тест «трейсинг выключен»: на compose-профиле `s5` с `LANGFUSE_TRACING_ENABLED=false` (или `true` с пустыми ключами) проверяет, что `/health` отвечает `200`, а Run со scripted LLM stub завершается `completed` с валидным `NotesReport`. Unit-тесты дополнительно покрывают disabled/missing-keys/invalid-host без сети, подавление/захват содержимого (включая `include_binary_content`), атрибуты и HITL/ledger-спаны через `InMemorySpanExporter`, восстановление истёкшего HITL без дублей, ошибки экспортёра и недоступный OTLP-endpoint.

### Миграции Alembic

Миграции лежат в `migrations/`, настройки — в `alembic.ini`; для миграций URL БД собирается из admin-переменных `POSTGRES_USER`/`POSTGRES_PASSWORD` (напрямую или из `.env`), а runtime-движок использует restricted-роль `POSTGRES_APP_USER`/`POSTGRES_APP_PASSWORD`. В контейнере `alembic upgrade head` выполняется в `resources/agent-runtime/entrypoint.sh` до старта uvicorn, если `RUN_MIGRATIONS=true` (по умолчанию; в `s2.5` миграции выполняет только `agent-operator`, внутренние воркеры стартуют с `RUN_MIGRATIONS=false` после его healthcheck).

- `0001_create_runs` — таблица `runs` (S1);
- `0002_policy_audit_hitl` — таблицы `hitl_requests` (уникальность `(run_id, kind, tool_call_id)`) и `audit_events`, колонка `runs.conversation` (JSONB для `Conversation` Pydantic AI на паузе approval, resume в S4a), создание/обновление restricted-роли приложения и выдача ей прав: `SELECT/INSERT/UPDATE/DELETE` на `runs`/`hitl_requests`, только `SELECT/INSERT` на `audit_events` (`UPDATE/DELETE/TRUNCATE` отозваны), default privileges для будущих таблиц/последовательностей;
- `0003_agent_profile_snapshot` — `runs.agent_id` (NOT NULL, дефолт `default` для legacy-строк), `runs.profile_snapshot` (JSONB: версии/хэши профиля/Prompt/Skills и итоговые инструкции), замена уникального индекса `runs_task_id_uidx` на `runs_agent_task_uidx (agent_id, task_id)` для идемпотентности в рамках агента;
- `0004_a2a_tasks` — таблица `a2a_tasks` (`id` = `run_id`, `agent_id`, `context_id`, `task` JSONB с сериализованным A2A Task) и права restricted-роли приложения для Postgres-backed TaskStore;
- `0005_run_parent` — `runs.parent_run_id` (nullable `UUID` FK на `runs.id`, индекс `runs_parent_run_id_idx`) для дочерних делегированных Runs;
- `0006_tool_ledger` — таблица `tool_ledger` (`idempotency_key` PK, `run_id` FK, `task_id`, `tool_name`, `args_hash`, `status` CHECK `claimed|completed|failed|uncertain`, `owner_id`, `attempt`, `lease_expires_at`, `result`/`error` JSONB, `claimed_at`, `completed_at`, индекс `(status, lease_expires_at)`), явные права restricted-роли приложения `SELECT, INSERT, UPDATE` и отзыв унаследованных `DELETE/TRUNCATE/REFERENCES/TRIGGER` и прав `PUBLIC`.

```powershell
docker compose --profile s2.5 exec agent-operator alembic current
docker compose --profile s2.5 exec agent-operator alembic upgrade head
# Для профилей s0-s2 вместо agent-operator используется agent-runtime.
uv run alembic revision -m "describe change"   # новая миграция
```

## Структура репозитория

```text
compose.yml                      # один корневой compose с профилями s0…s5
.env.example                     # имена и примеры переменных, без секретов
pyproject.toml / uv.lock         # зависимости зафиксированы
alembic.ini / migrations/        # миграции Alembic (0001_create_runs … 0005_run_parent, 0006_tool_ledger)
config/tools.yaml                # реестр инструментов: deny-by-default, risk tier, policy, verifier
notes/                           # 6 демо-заметок (книги, путешествия, рецепты, …)
resources/
  agent-runtime/Dockerfile       # python:3.12-slim + uv, non-root, entrypoint.sh
  postgres/Dockerfile            # postgres:18-alpine + init/
  nacos/Dockerfile               # nacos/nacos-server:v3.3.1, non-root uid 1000, entrypoint.sh (admin init)
  mcp-filesystem/Dockerfile      # node:24-alpine + pinned server-filesystem, non-root
  mcp-memory/Dockerfile          # node:24-alpine + pinned server-memory, non-root, /data volume
src/agent_runtime/
  domain/                        # чистые правила и типы: agent_config (Agent Profile/снимок), output_schema (JSON Schema lint/hash), instructions (композиция), runs, tools (PolicyEngine), a2a (маппинг состояний/идемпотентность без SDK), audit, hitl, json, ledger (canonical_json/Idempotency key)
  application/                   # порты (Protocol), ConfigurationSource, AgentConfigResolver, RunService, RunWorker, A2AService, ToolGate, LedgerService, AuditService, HitlService, tracing (Tracing/NullTracing), readiness
  infrastructure/                # адаптеры: Postgres (runs/hitl/audit/a2a_tasks/tool_ledger), Nacos v3 (config, Prompt/Skill API, Agent Registry metadata/discovery), Pydantic AI/DeepSeek, MCP+ToolGate toolset, a2a (Agent Card нормализация/JSON-RPC/executor/TaskStore), OpenTelemetry/Langfuse tracing, JSON logging, config, YAML
  api/                           # FastAPI-приложение и схемы
  composition.py                 # composition root (общий Runtime для API и A2A приложений)
  server.py                      # запуск HTTP API (:8000) и внутреннего A2A (:A2A_PORT) в одном процессе
  cli.py                         # тонкий HTTP-клиент (`runtime health|run|status|cancel|audit|inbox|approve|reject|answer|confirm`)
tests/unit/ tests/e2e/ tests/llm/ tests/tracing/ # поведенческие тесты; tests/support — fakes, фикстуры промптов/скиллов/Agent Card, Nacos API helper, LLM/MCP stub и e2e helpers
scripts/check.ps1                # единый гейт качества
docs/                            # план, ADR, критика
```

## Статус слайсов

- [x] **S0. Каркас и Docker** — живой стенд, `/health`, `/ready`, Alembic, гейты качества, README.
- [x] **S1. Базовый runtime** — Pydantic AI + DeepSeek + `mcp-filesystem` (read-only), валидированный JSON-результат (с S2.5a-3 — по `output_schema` профиля), `runs`, `POST /runs` / `GET /runs/{id}`, фоновый воркер, CLI `run`/`status`, e2e со scripted stub.
- [x] **S2. Policy, risk tiers, audit, `mcp-memory`** — реестр с risk tier/policy/verifier, `PolicyEngine` + `ToolGate`, deny-by-default и структурированный отказ, append-only `audit_events` (restricted app role), `hitl_requests` + pending Approval без исполнения write, `mcp-memory` в compose `s2`, `GET /runs/{id}/audit`, `GET /hitl?status=pending`, CLI `audit`/`inbox`, e2e на реальном стеке.
- [x] **S2.5a-1. Nacos в Docker-стенде** — ресурс `resources/nacos` (v3.3.1, named volume, healthcheck, non-root), профиль `s2.5`, env `NACOS_*`, порт `ConfigurationSource` + Nacos v3 адаптер (config, AI Prompt/Skill registry, login/`accessToken`), проверка `nacos` в `/ready`, явная ошибка `nacos_unavailable` при создании/старте нового Run, e2e на реальном контейнере.
- [x] **S2.5a-2. Prompt/Skill/Agent Profile из Nacos и снимок Run** — Prompt и Skill через штатные AI Registry Nacos (Client API чтения, консоль/API жизненного цикла draft → review → publish), Agent Profile в Nacos Config Center (`agent.profile.<agent_id>`), детерминированная композиция Prompt+Skills с переменными, снимок `runs.profile_snapshot`, `agent_id` и идемпотентность `(agent_id, task_id)`, структурированные ошибки конфигурации, audit-сводка без текстов, запрет инструкций в production-путях (тест-гард), e2e на реальном Nacos.
- [x] **S2.5a-3. Schema-driven JSON output из Agent Profile** — обязательная `output_schema` (draft 2020-12) в Agent Profile с линтингом (`output_schema_invalid`), динамический `StructuredDict(validate=True)` + `jsonschema` по снимку схемы, ретраи и `invalid_output` с usage/history/error, произвольный валидированный `output` в API/Postgres JSONB, снимок с полной схемой и `output_schema_sha256`, e2e двух профилей с разными схемами/Prompt/Skills, retry/invalid_output, смены схемы и отказов загрузки.
- [x] **S2.5a-4. Профильные Tool, модель и аудит снимка** — выбор `mcp_servers`/`tools` в Agent Profile и пересечение с git Policy (невыбранные/неизвестные Tool скрыты, `deny`/`human_only`/`require_approval` не ослабляются), generic MCP-серверы и эндпоинты через `config/tools.yaml` + `MCP_SERVERS`, профильный `model` (`name`/`thinking`/`temperature`) с env-дефолтами и запретом секретов, динамический `/ready` по выбранным серверам, снимок и audit с моделью, `required_servers` и `tool_decisions`, ADR 0007 и обновлённые GUIDE/GLOSSARY, e2e профильных Tool/модели.
- [x] **S2.5b-5. Агенты в отдельных Docker-контейнерах и маршрутизация Run по `agent_id`** — generic-образ рантайма в контейнерах `agent-operator` (loopback API), `agent-default` и `agent-minimal` (внутренняя сеть), общий Postgres/Nacos/MCP, `AGENT_ID` на контейнер, фильтрация `claim_next_queued` по `agent_id`, readiness по профилю каждого контейнера, маршрутизация `POST /runs` по `agent_id`, идемпотентность в рамках агента, multi-agent e2e и GUIDE/README.
- [x] **S2.5b-6. A2A-сервер каждого агента: Agent Card, JSON-RPC 1.0 и Postgres TaskStore** — `a2a-sdk[fastapi]==1.4.1` закреплён и изолирован в `infrastructure/a2a` (ядро не импортирует A2A SDK); каждый контейнер отдаёт Agent Card `/.well-known/agent-card.json` и JSON-RPC `/a2a` (`A2A-Version: 1.0`, `SendMessage`/`GetTask`) на внутреннем `A2A_PORT=8001` без публикации на хост; A2A Task ↔ Run 1:1 (`taskId=run_id`), маппинг состояний и artifact `output`, `SendMessage` идемпотентен по `messageId`/metadata, write → `TASK_STATE_INPUT_REQUIRED`/`waiting_hitl` без вызова MCP; задачи переживают рестарт в Postgres `a2a_tasks` (миграция `0004`); ADR 0008, GLOSSARY, GUIDE, README, unit/e2e тесты.
- [x] **S2.5b-6a. Agent Card из Nacos Agent Registry: управление, нормализация и отдача** — единственный источник описательных полей и `A2A AgentSkill` — запись Agent Registry (`agentName=AGENT_ID`, `label=latest`, `protocol=a2a`, `nativeDescriptor` + метаданные `displayName`/`description`/`iconUrl`/`provider`), чтение свежее на каждый `GET /.well-known/agent-card.json` без кеша и снимка в Run; рантайм всегда задаёт `supportedInterfaces` (`JSONRPC`/`1.0`/внутренний URL), `capabilities` (`streaming=false`, `push_notifications=false`), `version`, `defaultInputModes`/`defaultOutputModes` и режимы A2A AgentSkill; ошибки `503` `agent_card_not_found`/`agent_card_invalid`/`nacos_unavailable` не ломают Runs и `/ready`; Agent Profile больше не влияет на карточку (остаётся Prompt/Skills/`output_schema`/Tool/модель), AgentSpecs не используется; unit-тесты нормализации/адаптера/эндпоинта, e2e на compose с публикацией демо-карточек draft→submit→publish, динамическими правками/версиями, перезаписью structural fields и ошибками; ADR 0009, GLOSSARY/GUIDE/README.
- [x] **S2.5b-7. Coordinator Agent и A2A-делегирование** — runtime-Tool `delegate_to_agent(agent_id, task, idempotency_key=None)` (`runtime: true` в `config/tools.yaml`, выбирается только явным именем в профиле, без MCP-эндпоинта/readiness), резолв цели из Nacos Agent Profiles (`agent_card_url` для внешнего или локальный Agent Card URL по шаблону `A2A_LOCAL_CARD_URL_TEMPLATE`), исходящий A2A-клиент за application-портом, детерминированный идемпотентный `messageId`/`parent_run_id` по ключу вызывающей стороны (`idempotency_key` или `ctx.tool_call_id`), `runs.parent_run_id` (миграция `0005`) в API и audit, структурированные Tool-результаты/ошибки без падения родителя, контейнер `agent-coordinator`, `A2A_CLIENT_TIMEOUT_S`; ADR 0010, GLOSSARY/GUIDE/README, unit/e2e тесты.
- [x] **S2.5b-8. HITL-делегирование и приёмка S2.5** — дочерний write-вызов с `require_approval` при A2A-делегировании: дочерний Run `waiting_hitl`, A2A Task `TASK_STATE_INPUT_REQUIRED`, pending HITL с аргументами и TTL 24 часа, `memory.jsonl` пуст/не создан; родитель видит `input-required`/`waiting_hitl`, не завершается успешно и не обходит Approval (`delegate_to_agent` после аудита поднимает `DelegationHitlPendingError`, runner возвращает `AgentPausedOutcome` без второго хода модели, RunWorker переводит родителя в `waiting_hitl` без родительского HITL), Approval ребёнка решается только человеком (resume — S4); повторный `SendMessage`/`POST /runs` идемпотентен, TaskStore/Run согласованы и переживают рестарт; audit отражает делегирование, ожидание Approval и отсутствие write; unit/e2e (`tests/e2e/test_s25_hitl_delegation.py`), ADR 0011, GLOSSARY/GUIDE/README.
- [x] **Приёмка S2.5 (a+b)** — полный e2e-набор зелёный на compose-стенде (`s2.5`: Nacos, Postgres, MCP, несколько агентских контейнеров), тест-гард «инструкций нет в production-коде» зелёный, `ruff`/`pyright`/`pytest`/`scripts/check.ps1` зелёные, `pytest -m llm` опционален и не требует ключа по умолчанию; ADR/GLOSSARY/README/GUIDE актуальны, переносимость на Temporal сохранена.
- [x] **S3a. Ledger: один эффект на Idempotency key** — `tool_ledger` (миграция `0006`, статусы `claimed|completed|failed|uncertain`, права restricted-роли без унаследованного `DELETE`), типизированные `LedgerKey`/`ArgsHash`/`LeaseOwnerId`, чистые `canonical_json`/`compute_idempotency_key`/`compute_args_hash` (без `run_id`, сортировка ключей, компактные сепараторы, UTF-8, запрет `NaN`/`Infinity`, экранирование NUL), атомарные claim/takeover/heartbeat и owner-only complete/fail/mark_uncertain, периодический heartbeat во время вызова MCP, `LedgerService` + ToolGate write-путь после Policy (claim → MCP → complete → tool.called), replay `completed` с `ledger.replayed`, отказы `ledger_in_progress`/`ledger_failed`/`ledger_uncertain`, `failed` только для подтверждённых ошибок и `uncertain` для неоднозначных/ошибок сериализации, Audit events `ledger.claimed/completed/failed/uncertain/replayed` без сырых аргументов/результатов, e2e через HTTP API с тестовой политикой и управляемым MCP stub (повтор, параллель, cross-run replay, запрет `DELETE`, реальный SQL на Postgres), ADR 0012.
- [x] **S3b. Read-after-crash и `uncertain`** — порт `WriteVerifier` и `VerificationOutcome` (`applied | not_applied | unknown`), `McpWriteVerifier` для `add_observations`/`create_entities` через `open_nodes` и контракта `{"found": bool}` (инжектируемый `McpReadCaller` поверх `MCPToolset.direct_call_tool` и `MCP_SERVERS`), takeover просроченного Lease с `recovering=True` и read-after-crash до вызова MCP (`applied` → `completed` с read-back без повтора, `not_applied` → повтор под новым `attempt`/Lease, `unknown` → `uncertain`), HITL-эскалация `kind=verification` (`HitlService.request_verification`, payload tool/args/reason/error_code/idempotency_key, TTL 24 ч, идемпотентность, audit `hitl.requested`), `LedgerUncertainError` → `AgentPausedOutcome` с маркером `conversation.ledger_uncertain` → Run `waiting_hitl`, `failed` не смешивается с `uncertain` и не повторяется, heartbeat с момента claim (включая recovery-верификацию), структурированные логи и таймаут read-вызова, audit-переходы Ledger, unit-тесты без сети/Docker и e2e recovery/unknown через `ledgerstub.read_back`, ADR 0012.
- [x] **S4a. Durable Approval: одобрение переживает рестарт** — `POST /hitl/{id}/resolve` и CLI `approve`/`reject` с однократным атомарным решением (`409` на повтор/истечение), TTL 24 ч → `expired` + Run `failed`/`hitl_expired`, audit `hitl.resolved`/`hitl.expired`; `runs.conversation`/`message_history` и `hitl_requests` как durable-состояние, `claim_next_resumable` в воркере (без хранения ожидающего Run в памяти), `PydanticAIAgentRunner.resume` через `ConversationTypeAdapter` + `DeferredToolResults` (`ToolApproved`/`ToolDenied("Отклонено человеком…")`), approve через ToolGate/Ledger (повторный resume → `ledger.replayed`), reject без MCP с отчётом об отказе, рестарт в `waiting_hitl` без дубля HITL/повторного LLM, `release_resumed` при отмене; e2e профиля `s4` с реальными `mcp-memory`/Postgres (`docker kill` + `up`), ADR 0013.
- [x] **S4b. Input-required и Post-action verification** — встроенный runtime-Tool `ask_human(question)` (external deferred tool `CallDeferred(kind="question")`, HITL `input` с payload `{question}`, ответ `{"text": …}` через API/CLI `answer`, resume через `DeferredToolResults.calls`, рестарт без дубля HITL/LLM, TTL); после успешного `non_idempotent_write` (включая Ledger replay) HITL `verification` с receipt `{tool, args, read_back}`, Run `waiting_hitl`, `confirmed: true` (CLI `confirm`) возобновляет Run до `completed`, `confirmed: false` → `failed`/`verification_rejected` с причиной, повтор → `409`, TTL; рестарт в ожидании verification не дублирует HITL и не повторяет запись; e2e `tests/e2e/test_s4_input_verification.py` + обновлённый `test_s4_durable_approval.py`, ADR 0014. Resume родителя при HITL-делегировании остаётся вне тикета #8.
- [x] **S5. Наблюдаемость, бюджеты, гигиена** — S5a бюджеты Run (`budget_exceeded`, audit `budget.exceeded`, live usage), S5b трейсинг Langfuse (OTLP/HTTP, content suppression, HITL/tool-спаны), S5c отмена Run (`POST /runs/{id}/cancel`, CLI `cancel`, A2A `CancelTask`: `cancelled`, закрытие pending HITL, освобождение Lease, audit `run.cancelled`), graceful shutdown воркера, структурные JSON-логи с `run_id` без секретов/содержимого, мини-eval `pytest -m llm` (4 фиксированные задачи), README с запуском с нуля на профиле `s5`; ADR 0015–0017, гейты зелёные.
