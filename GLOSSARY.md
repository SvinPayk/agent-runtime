# Agent Runtime MVP

Локальный стенд агентского рантайма: один процесс-рантайм, Postgres и MCP-серверы в Docker на личном ПК. Стенд нужен, чтобы на практике освоить стек и собрать ядро governance-механик без корпоративной инфраструктуры.

## Language

### Исполнение

**Agent Runtime**:
Слой, который исполняет агентскую задачу: ведёт цикл шагов, вызывает модель и инструменты, применяет политики, хранит состояние и обеспечивает HITL и аудит. Сами MCP-серверы, данные и тексты промптов в него не входят.
_Avoid_: платформа, движок, оркестратор

**Run**:
Один прогон агента над одной задачей с собственным идентификатором, состоянием и бюджетом; переживает рестарт процесса.
_Avoid_: сессия, джоба, инвокация

**Task**:
Входная единица работы от клиента: текст запроса и бизнес-ключ идемпотентности.
_Avoid_: заявка, промпт

**Run budget**:
Лимиты одного Run в `runs.budget` — `{max_steps, max_tokens, max_wall_clock_s}`: лимит шагов модели, суммарных токенов (`input_tokens + output_tokens`) и wall-clock времени с первого старта. Wall-clock включает время ожидания HITL: если Run ждал человека дольше `max_wall_clock_s`, resume сразу завершается `budget_exceeded`/`wall_clock_limit_exceeded` без нового хода модели и без выполнения отложенного Tool (TTL HITL — отдельный механизм). Дефолты задаются конфигом (`RUN_BUDGET_MAX_STEPS`, `RUN_BUDGET_MAX_TOKENS`, `RUN_BUDGET_MAX_WALL_CLOCK_S`), а при создании Task лимиты можно переопределить (`POST /runs` поле `budget`, CLI `--max-steps`/`--max-tokens`/`--max-wall-clock-s`). При превышении любого лимита Run детерминированно останавливается в терминальном статусе `budget_exceeded`, пишет Audit event `budget.exceeded` в той же транзакции, что и терминальный переход, и сохраняет частичный `output` и `error` (`step_limit_exceeded` / `token_limit_exceeded` / `wall_clock_limit_exceeded`); лимиты и накопленный usage действуют и после resume из HITL. См. ADR 0015.
_Avoid_: квота, таймаут контейнера, лимит только в памяти

**Run cancellation**:
Отмена Run в любой момент через `POST /runs/{id}/cancel`, CLI `runtime cancel` или A2A `CancelTask`: Run в `queued`, `running` или `waiting_hitl` атомарно переходит в терминальный `cancelled`, его pending HITL-запросы закрываются статусом `cancelled` (в трейсе — `hitl.wait` с `hitl.outcome=cancelled`), а claimed Lease Ledger освобождается (owner снимается, `lease_expires_at` = момент отмены) для немедленного takeover/read-after-crash; пишется audit `run.cancelled`. Терминальный Run отменить нельзя (`409`), неизвестный — `404`. Воркер замечает отмену по durable-статусу, прерывает текущий шаг и не перезаписывает отменённый Run (гонка cancel/usage не приводит к ложному `failed`); при остановке контейнера незавершённый Run возвращается в `queued`/`waiting_hitl`, а Lease освобождается или протухает. См. ADR 0017.
_Avoid_: удаление Run, kill процесса вместо отмены

**Structured log**:
Одна строка JSON на событие процесса через `structlog` (и `ProcessorFormatter` для stdlib-логов `uvicorn*`/`alembic`/сторонних библиотек): `timestamp`, `level`, `logger`, `event`, `run_id` (`null` для событий вне Run) и безопасные метаданные (`agent_id`, `tool_name`, `error_type`, usage и т.п.) со стабильными event-ключами. `run_id` присутствует во всех логах; тексты сообщений/задач, ответы модели, аргументы и результаты Tool, содержимое заметок, секреты и тексты исключений не логируются (для исключений пишется только тип). См. ADR 0017.
_Avoid_: `print`, plain-text лог с секретами, замена Audit event

**Usage**:
Накопленный расход Run в `runs.usage` — `{steps, input_tokens, output_tokens, started_at}`: `steps` считает ответы модели, токены — по usage провайдера. Обновляется по ходу Run (incremental persist после каждого ответа модели) и виден в `GET /runs/{id}`; итоговые значения сохраняются при `completed`, `failed`, `waiting_hitl` и `budget_exceeded`.
_Avoid_: метрики, стоимость вместо usage

**Trace (трейс Run)**:
Набор OTel-спанов одного Run, экспортируемый по OTLP/HTTP в Langfuse Cloud при `LANGFUSE_TRACING_ENABLED=true` и заданных `LANGFUSE_HOST`/`LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`: корневой спан `run`, спаны Pydantic AI `invoke_agent`/`chat`/`execute_tool`, а также `hitl.request` и `hitl.wait` с явными временными метками ожидания/решения/истечения/отмены (`hitl.outcome` включает `cancelled`); все сегменты Run (пауза/resume/рестарт) и HITL-ожидания разделяют детерминированный trace id, вычисленный из `run_id`. Обязательные атрибуты — `run.id`, `task.id`, `hitl.kind`, `tool.name`, `tool.risk_tier`, `ledger.replayed`; usage и метаданные инструментов передаются всегда, а содержимое сообщений/аргументов/результатов — только при `LANGFUSE_CAPTURE_CONTENT=true` (по умолчанию `false`). При выключенном флаге или неполных ключах трейсинг деградирует в no-op, а ошибки экспорта не влияют на Run и его статус. См. ADR 0002 и ADR 0016.
_Avoid_: аудит-событие, лог, замена Audit event

**(A2A Task)**:
Протокольная задача A2A 1.0, связанная с Run 1:1 (`taskId` = `run_id`): её состояние мапится на жизненный цикл Run (`SUBMITTED`→`queued`, `WORKING`→`running`, `INPUT_REQUIRED`→`waiting_hitl`, `COMPLETED`→`completed`, `FAILED`→`failed`, `CANCELED`→`cancelled`), а артефакт `output` содержит валидированный результат Run. Хранится в Postgres (`a2a_tasks`) через TaskStore рантайма и переживает рестарт контейнера; повторный `SendMessage` с тем же `messageId`/idempotency metadata возвращает ту же задачу/Run. Не путать с входным Task клиента HTTP API.
_Avoid_: задача в памяти, отдельный от Run жизненный цикл

**Slice**:
Вертикальный инкремент MVP, который поднимается и проверяется независимо от остальных.
_Avoid_: шаг, модуль, фаза

### Конфигурация агента

**Agent Profile**:
Декларативное описание исполнения агента в Nacos-конфиге с предсказуемым dataId `agent.profile.<agent_id>`: ссылка на Prompt, упорядоченный список Skills, обязательная JSON Schema результата (`output_schema`), выбранные MCP-серверы (`mcp_servers`) и/или Tool (`tools`), модель и несекретные настройки модели; поля `name`/`description` могут присутствовать для читаемости, но на Agent Card больше не влияют. Опциональный `agent_card_url` (абсолютный http(s)-URL) — единственное A2A-поле профиля: он задаёт адрес Agent Card внешнего A2A-агента для делегирования; для локальных агентов URL вычисляется из `agent_id` и `A2A_PORT` по шаблону env `A2A_LOCAL_CARD_URL_TEMPLATE` (дефолт `http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json`), а содержимое их Agent Card по-прежнему берётся из Agent Registry (ADR 0009/0010). Runtime-owned серверы (`runtime: true`) нельзя выбирать через `mcp_servers` — только их Tool по явному имени в `tools`. Секреты, включая `LLM_API_KEY`, в профиль не входят и отклоняются валидацией; других A2A-полей (A2A AgentSkill, version/capabilities, содержимое карточки) в профиле нет.
_Avoid_: конфиг агента в коде, манифест агента, источник Agent Card

**Agent Registry**:
Реестр записей агентов в Nacos 3.3.1 (Console/Admin/Client API `/v3/.../ai/agents`), где для каждого `AGENT_ID` публикуется версионируемая запись с метаданными (`displayName`, `description`, `iconUrl`, `provider`, `tags`) и call interface `a2a` с `nativeDescriptor`. Единственный источник описательных полей и **A2A AgentSkill** для Agent Card; AgentSpecs Registry в MVP не используется, Agent Profile в Config Center остаётся источником Prompt/Skills/`output_schema`/Tool/модели.
_Avoid_: AgentSpecs, хранение карточки в Agent Profile

**Agent Card**:
JSON-дескриптор A2A 1.0 по well-known пути `/.well-known/agent-card.json`, который каждый контейнер агента отдаёт только во внутренней Docker-сети и читает заново из Nacos Agent Registry на каждый запрос (без кеша и без снимка в Run): `name`/`description`/`iconUrl`/`provider` и `documentationUrl` согласуются из метаданных записи и `nativeDescriptor`, `A2A AgentSkill` берутся из `nativeDescriptor.skills`. Транспортно-протокольные поля всегда задаёт рантайм: `supportedInterfaces` с JSON-RPC и `protocolVersion` 1.0 (внутренний URL из `A2A_PUBLIC_URL`/`A2A_PORT`), `capabilities` (`streaming=false`, `push_notifications=false`), `version` рантайма, `defaultInputModes=["text/plain"]`, `defaultOutputModes=["application/json"]` и режимы ввода/вывода каждого A2A AgentSkill; значения этих полей в Nacos перезаписываются. Ошибки: `503`/`agent_card_not_found` (нет записи/отключена/offline/нет a2a-интерфейса), `503`/`agent_card_invalid` (невалидный или неполный `nativeDescriptor`, включая пустые `skills`), `503`/`nacos_unavailable` (Nacos недоступен); ошибки карточки не влияют на Runs и `/ready`. Порт `A2A_PORT` не публикуется на хост.
_Avoid_: манифест в git, карточка на публичном порту, fallback на Agent Profile, кеш или снимок карточки в Run

**A2A AgentSkill**:
Возможность агента, объявленная в Agent Card (поля `id`, `name`, `description`, `tags`, `examples`; режимы ввода/вывода всегда выставляет рантайм). Источник — список `skills` в `nativeDescriptor` опубликованной записи Nacos Agent Registry. Это не наш **Skill** из Nacos Skill Registry и не синтезированная из Agent Profile возможность: Skill — переиспользуемый пакет инструкций для Prompt Run, а A2A AgentSkill — протокольный дескриптор возможности для обнаружения другими A2A-клиентами.
_Avoid_: Skill из Nacos как A2A AgentSkill, синтез A2A AgentSkill из Agent Profile, смешение терминов

**Coordinator Agent**:
Agent Profile/контейнер (`AGENT_ID=coordinator`), которому рантайм даёт служебный runtime-Tool `delegate_to_agent(agent_id, task, idempotency_key=None)`, включаемый только явным выбором в профиле (`tools: [delegate_to_agent]`); прямой доступ к чужим MCP-инструментам у него отсутствует. Целевой агент и его Agent Card URL определяются из Agent Profiles в Nacos (`agent_card_url` для внешнего или локальный URL по шаблону env `A2A_LOCAL_CARD_URL_TEMPLATE`), вызов всегда идёт по A2A (`SendMessage`) с детерминированным `messageId`/idempotency key из parent Run, `agent_id` и idempotency key вызывающей стороны (явного `idempotency_key` или `ctx.tool_call_id` инструмента) и с metadata `parent_run_id`; текст задачи не хэшируется и передаётся без переписывания (только trim). Результат/структурированная ошибка возвращается модели Tool-result'ом; Policy/Audit/HITL дочернего агента применяются как для обычного Run, а цепочка parent → child видна в `GET /runs/{id}` (`parent_run_id`) и аудите. Исключение — `child_waiting_hitl`: Tool не возвращает результат модели, а переводит родительский Run в `waiting_hitl` (см. **HITL-делегирование**). Неизвестный агент/недоступный A2A-эндпоинт не роняют родительский Run (S2.5b-7, ADR 0010).
_Avoid_: in-process вызов агента, обход A2A, захардкоженные адреса агентов

**Parent/child Run (`parent_run_id`)**:
Связь делегированного Run с родительским: дочерний Run создаётся целевым агентом через A2A `SendMessage` с metadata `parent_run_id` и хранит `runs.parent_run_id` (nullable FK на `runs.id`). Видна в `GET /runs/{id}` (`parent_run_id`, `agent_id`), в `run.created` дочернего Run и в `tool.called` родителя (`target_agent_id`, `child_run_id`/`task_id`); повторный вызов делегирования с тем же idempotency key (parent Run + target `agent_id` + ключ) переиспользует того же ребёнка (тот же `taskId`/`run_id`), а не создаёт дубль; разные ключи создают разные дочерние Runs даже при одинаковом тексте задачи.
_Avoid_: копирование Run, отдельный от родителя жизненный цикл, дубль при повторе

**Tool selection**:
Выбор Agent Profile в виде списка MCP-серверов и/или отдельных Tool. Эффективные Tool агента — пересечение Tool selection с git Policy из `config/tools.yaml`: профиль не ослабляет `deny`/`human_only`/`require_approval`, неизвестный или невыбранный Tool не показывается модели и не исполняется, а попытка вызова получает структурированный отказ и `policy.denied` в аудите.
_Avoid_: права агента, allowlist профиля, фильтр инструментов

**Model settings**:
Несекретные настройки модели в Agent Profile (`model.name`, `thinking`, `temperature`) с глобальными дефолтами из env (`LLM_MODEL`, `LLM_THINKING`, `LLM_TEMPERATURE`). Провайдер, `LLM_BASE_URL` и `LLM_API_KEY` задаются только в env и в профиль/снимок не попадают.
_Avoid_: ключ модели в профиле, модель в коде

**Prompt**:
Версионируемый шаблон базовых инструкций агента в Nacos Prompt Registry: версии, labels (например, `latest`), переменные `{{name}}`. Управляется вне кода; правки в Nacos влияют только на новые Runs.
_Avoid_: системный промпт в коде, инструкции в репозитории

**Skill**:
Переиспользуемый пакет инструкций в Nacos Skill Registry (Agent Skills ZIP с `SKILL.md` и опциональными файлами). Не Tool и не отдельный агент; не путать с A2A AgentSkill (возможность в Agent Card).
_Avoid_: плагин, инструмент, промпт-файл в коде

**Output schema**:
Обязательное поле `output_schema` Agent Profile — JSON Schema draft 2020-12, описывающая JSON-объект `output` соответствующего Run. Схема линтуется при загрузке профиля: поддерживаются `required`, вложенные объекты/`properties`, массивы/`items`, локальные нерекурсивные `$defs`/`$ref`, `additionalProperties` и базовые ограничения значений; рекурсивные `$ref`, legacy `definitions`, `format`, `oneOf`/`anyOf`/`allOf`, списки `type` и другие неподдерживаемые конструкции осознанно отклоняются ошибкой `output_schema_invalid`. По схеме на каждый Run динамически строится structured output Pydantic AI (`StructuredDict(validate=True)` + `jsonschema`); `output` в API и Postgres — произвольный валидированный JSON-объект.
_Avoid_: NotesReport, Pydantic-класс результата в коде, схема заметок в ядре

**Profile snapshot**:
Зафиксированный при создании Run снимок Agent Profile, Prompt, Skills, Output schema, Model settings и Tool selection: версии, хэши (включая полную `output_schema` и её `output_schema_sha256`), итоговые инструкции, выбранная модель, требуемые MCP-серверы и эффективные решения Policy по каждому Tool. Используется воркером и будущим resume; правки Nacos его не меняют, а audit-сводка содержит только хэши, модель и решения Policy без текстов Prompt/Skills, полной схемы и секретов.
_Avoid_: кэш конфигурации

### Инструменты и доверие

**MCP Server**:
Внешний по отношению к рантайму процесс, публикующий инструменты по протоколу MCP; в MVP — отдельный контейнер.
_Avoid_: плагин, адаптер, тул

**Tool**:
Именованная операция, которую агенту предоставляет MCP Server или сам рантайм (runtime-owned Tool, например `delegate_to_agent` в сервере `runtime` из `config/tools.yaml`); для обоих действуют Risk tier, Policy и ToolGate, но runtime-owned Tool не требует MCP-эндпоинта и readiness-проверки.
_Avoid_: функция, действие, команда, только MCP-инструмент

**Risk tier**:
Класс риска инструмента, определяющий политику рантайма: `READ_ONLY`, `IDEMPOTENT_WRITE`, `NON_IDEMPOTENT_WRITE`, `HUMAN_ONLY`.
_Avoid_: уровень доступа, критичность

**Policy**:
Правило рантайма, разрешающее или запрещающее вызов инструмента и требующее ли одобрение; по умолчанию запрещено всё, кроме явно разрешённого.
_Avoid_: права, permissions

**ToolGate**:
Единая точка применения Policy к каждому вызову Tool: разрешает вызов, отклоняет его структурированным отказом или откладывает до Approval, и записывает Audit event. Вызов MCP в обход ToolGate запрещён.
_Avoid_: фильтр, middleware, перехватчик

**Structured refusal**:
Структурированный ответ модели на запрещённый вызов Tool: код (`unknown_tool` / `policy_denied` / `human_only` / `tool_unavailable`), сообщение и следующее действие; Tool при этом не исполняется, а в аудит пишется `policy.denied` (для известного, но не выбранного профилем Tool — причина `not_selected_by_profile` и код `tool_unavailable`).
_Avoid_: ошибка валидации, исключение

**Approval**:
Явное решение человека разрешить или отклонить вызов инструмента до его выполнения.
_Avoid_: подтверждение (когда речь о решении до вызова), согласование

**Durable Approval**:
Approval, пауза и решение которого хранятся в Postgres (`runs.conversation`/`runs.message_history` и `hitl_requests`) и переживают рестарт процесса: Run в `waiting_hitl` не держится в памяти воркера, `POST /hitl/{id}/resolve` (CLI `approve`/`reject`) принимает однократное решение (повтор → `409`), approve возобновляет Run из сохранённой беседы через ToolGate/Ledger (`ledger.replayed` при повторном resume), reject не вызывает MCP и возвращает модели «Отклонено человеком…», а TTL 24 часа переводит заявку в `expired`, Run — в `failed` (`hitl_expired`). См. ADR 0013.
_Avoid_: in-memory approval, повторное решение, approve без Ledger

**Expired HITL**:
Терминальный статус HITL-запроса `expired`: TTL (`expires_at`, по умолчанию 24 часа) истёк раньше решения; переход атомарный `pending → expired`, Run в `waiting_hitl` завершается `failed` с кодом `hitl_expired`, пишется audit `hitl.expired`, позднее решение отклоняется `409`. Действует для всех видов HITL (`approval`, `input`, `verification`).
_Avoid_: timeout, rejected, cancelled

**Cancelled HITL**:
Терминальный статус HITL-запроса `cancelled` — намеренное расширение базовой схемы `pending | resolved | expired` из спецификации #1: при отмене Run его pending HITL-запросы закрываются атомарно (`pending → cancelled`, `resolved_at` = момент отмены), видны в `GET /hitl?status=cancelled`, а поздний `resolve` получает `409`; в трейсе пишется `hitl.wait` с `hitl.outcome=cancelled`. Статус хранится текстом без CHECK-констрейнта, миграция не нужна. См. ADR 0017.
_Avoid_: expired для отменённого запроса, resolved без решения

**Input-required**:
Остановка Run в `waiting_hitl` в ожидании ответа человека на уточняющий вопрос встроенного runtime-Tool `ask_human(question)` (external deferred tool Pydantic AI): создаётся HITL `kind=input` с payload `{question}`, ответ `{"text": …}` через `POST /hitl/{id}/resolve` или CLI `answer` возобновляет Run из сохранённой беседы, ожидание переживает рестарт, повторный ответ → `409`, TTL общий. См. ADR 0014.
_Avoid_: авто-ответ, ожидание в памяти

**Post-action verification**:
Проверка человеком receipt (Tool, аргументы и результат read-back) после успешного `NON_IDEMPOTENT_WRITE`; отдельный вид HITL `kind=verification`, не заменяется Approval до вызова и не является `Read-after-crash`: Run остаётся `waiting_hitl`, пока `confirmed: true` (API/CLI `confirm`) не возобновит его до `completed`, а `confirmed: false` завершает Run `failed` с причиной (`verification_rejected`); повтор решения → `409`, TTL работает, рестарт не дублирует запрос и не повторяет запись. См. ADR 0014.
_Avoid_: постпроверка, подтверждение до вызова, автоматическое подтверждение

**HITL**:
Остановка Run в ожидании человека: Approval вызова (`approval`), ответ на уточняющий вопрос (`input`) или проверка receipt после вызова (`verification`). Ожидание хранится в Postgres, переживает рестарт процесса и ограничено TTL (по умолчанию 24 часа, `expired` → Run `failed`); при отмене Run его pending-запросы закрываются намеренным расширенным статусом `cancelled` (см. **Cancelled HITL**) и позднее решение отклоняется `409`.
_Avoid_: пауза, interrupt

**HITL-делегирование**:
Ситуация, когда делегированный по A2A дочерний Run уходит в `waiting_hitl`/`TASK_STATE_INPUT_REQUIRED` из-за `require_approval` Tool: pending HITL с аргументами и TTL создаётся только у ребёнка, MCP не вызывается, а родительский Run видит `input-required`/`waiting_hitl`, не получает Tool-result для успешного завершения (типизированный `DelegationOutcome` → runtime Tool после audit `tool.called` поднимает `DelegationHitlPendingError` → `AgentPausedOutcome` без второго хода модели с маркером `conversation` `delegation_hitl` и нулевым `usage`: частичное usage прерванного хода не сохраняется) и также переводится в `waiting_hitl` без собственного HITL-запроса. Approval ребёнка остаётся человеческим; решение и resume ребёнка выполняются durable-механизмом Approval (ADR 0013), а родитель с маркером `delegation_hitl` не возобновляется автоматически (resume родителя — вне тикета #7); повторный A2A-запрос идемпотентен, TaskStore/Run переживают рестарт (S2.5b-8, ADR 0011).
_Avoid_: авто-одобрение родителем, обход Approval, успешный Run родителя при waiting_hitl ребёнка

**Ledger**:
Журнал идемпотентности побочных эффектов: для каждого MCP-backed write-вызова после разрешения Policy хранит ключ, статус (`claimed | completed | failed | uncertain`), Lease и результат; повторный вызов с тем же ключом после `completed` возвращает сохранённый результат без вызова MCP, активный чужой Lease получает структурированный отказ, а `failed`/`uncertain` не повторяются автоматически. `uncertain` эскалируется человеку через HITL `verification` и паузу Run в `waiting_hitl`. Runtime-owned Tool (например `delegate_to_agent`) сохраняют собственную идемпотентность и в Ledger не оборачиваются.
_Avoid_: кэш, журнал вызовов, история

**Lease**:
Ограниченное по времени право конкретного воркера выполнять write-вызов по ключу Ledger (`owner_id`, TTL, `attempt`): `complete`/`fail`/`mark_uncertain` и heartbeat возможны только от имени владельца, а истёкший Lease перехватывается атомарным `UPDATE` с `attempt+1`. Атомарный `claim` (`INSERT … ON CONFLICT DO NOTHING RETURNING`) переводит ключ в статус `claimed` и выдаёт Lease владельцу (термин тикета #5, см. ADR 0012). При отмене Run или прерывании шага Lease освобождается (owner снимается, срок истекает сразу), после чего takeover выполняет read-after-crash; при штатной остановке воркера heartbeat останавливается и Lease либо завершается, либо протухает по TTL.
_Avoid_: блокировка; не путать операцию `claim` (получение Lease) с самим Lease

**Idempotency key**:
Бизнес-ключ побочного эффекта `sha256(canonical_json({task_id, tool_name, args}))` (тип `LedgerKey` в `domain/ledger.py`, не путать с бизнес-ключом задачи `IdempotencyKey`/`runs.task_id`), где `task_id` — бизнес-ключ задачи, а `run_id` в ключ не входит; канонический JSON сортирует ключи, использует компактные разделители, UTF-8, запрещает `NaN`/`Infinity` и экранирует NUL.
_Avoid_: run key

**Audit event**:
Неизменяемая запись о значимом событии Run: кто, что, с каким результатом.
_Avoid_: лог, трейс

**Read-after-crash**:
Recovery-шаг Ledger после падения воркера с истёкшим Lease — до повтора write-вызова: application-порт `WriteVerifier` (реализация `McpWriteVerifier` читает состояние через read-инструмент) возвращает `applied | not_applied | unknown`. `applied` завершает ключ с read-back без повтора, `not_applied` повторяет под тем же ключом с новым `attempt`/Lease, `unknown` переводит ключ в `uncertain` и эскалирует человеку через pending HITL `verification` и паузу Run в `waiting_hitl`; автоматического повтора при `unknown` нет. Это не `Post-action verification` после `NON_IDEMPOTENT_WRITE` (для неё read-back результат входит в receipt, а решение человека подтверждает или отклоняет уже выполненную запись).
_Avoid_: reconciliation, слепой повтор
