# 0012 — Ledger в ToolGate: один эффект на Idempotency key и Lease

**Статус:** accepted

**Связано с:** [ADR 0005](0005-policy-toolgate-and-append-only-audit.md)

## Контекст

Write-вызов инструмента после разрешения Policy должен давать ровно один побочный эффект на
Idempotency key, даже если модель повторит вызов, два вызова выполняются параллельно или
воркер упадёт. Ключ обязан зависеть от бизнес-ключа задачи, имени Tool и канонических
аргументов, но не от `run_id`. Нужно было выбрать:

- где провести границу чистого домена (`canonical_json`, ключ, статусы) и application-сервиса;
- как сделать claim, перехват проистёкшего Lease, heartbeat и `complete`/`fail` атомарными в
  Postgres и проверяемыми на in-memory fake и реальном Postgres;
- какие Tool проходят через Ledger, чтобы не сломать runtime-owned `delegate_to_agent` с его
  собственной A2A-идемпотентностью и HITL-делегированием;
- что возвращать модели при активном чужом Lease, `failed` и `uncertain`, и что писать в аудит
  без утечки аргументов/результатов.

**Терминология.** В GLOSSARY.md для Lease исходно указано `_Avoid_: claim`: там Lease — это
ограниченное по времени право владельца. При этом тикет #5 и контракт Ledger явно используют
термины `Claim`/`claimed`, `ledger.claimed`, `LedgerClaimKind` и `insert_claim`. В этом ADR и
коде `claim` — атомарная операция получения Lease (перевод ключа в статус `claimed`), а не
синоним самого Lease; GLOSSARY Lease уточнён так же. Формулировка тикета сохранена.

**Типизация ключей.** В `domain/runs.py` уже есть `IdempotencyKey`, но это бизнес-ключ задачи
(`runs.task_id`, входит в ключ Ledger как `task_id`). Чтобы не смешивать его с SHA-256 ключом
Ledger, в `domain/ledger.py` введены отдельные `NewType`: `LedgerKey` (Idempotency key Ledger),
`ArgsHash` (SHA-256 канонических аргументов) и `LeaseOwnerId` (владелец Lease). Они
используются в порту, сервисе, Postgres/fake-репозиториях и тестах; бизнес-ключ задачи
передаётся как `task_id: str` и не притворяется `IdempotencyKey`. Эскалация `uncertain` также
типизирована: `HitlService.request_verification`, `ToolGate.request_verification` и
`UncertainHitlMarker.idempotency_key` принимают `LedgerKey`, а `UncertainHitlMarker.hitl_request_id`
— `HitlRequestId | None`; в строку ключи переводятся только при сериализации в JSON.

## Решение

- **Чистый домен.** `domain/ledger.py` содержит `LedgerStatus`
  (`claimed | completed | failed | uncertain`), `LedgerKey`, `ArgsHash`, `LeaseOwnerId`,
  `LedgerDraft`, `LedgerEntry`, `canonical_json`, `compute_args_hash` и
  `compute_idempotency_key(task_id, tool_name, args) -> LedgerKey =
  sha256(canonical_json({task_id, tool_name, args}))`. `canonical_json` сортирует ключи
  рекурсивно, использует компактные разделители `(",", ":")`, сохраняет UTF-8
  (`ensure_ascii=False`), запрещает `NaN`/`Infinity` (`allow_nan=False`) и экранирует NUL как
  `\u0000`. `task_id` — бизнес-ключ `runs.task_id` (`Run.idempotency_key`), `run_id` в
  формулу не входит и параметром не принимается.
- **Схема и права.** Миграция `0006_tool_ledger` создаёт `tool_ledger`
  (`idempotency_key` PK, `run_id` FK, `task_id`, `tool_name`, `args_hash`, `status` с CHECK
  на четыре статуса, `owner_id`, `attempt`, `lease_expires_at`, `result`/`error` JSONB,
  `claimed_at`, `completed_at`, индекс `(status, lease_expires_at)`). `0002` выдаёт
  `ALTER DEFAULT PRIVILEGES ... DELETE` будущим таблицам, поэтому `0006` явно выдаёт
  restricted-роли приложения `SELECT, INSERT, UPDATE` и отдельно отзывает унаследованный
  `DELETE` (а также `TRUNCATE, REFERENCES, TRIGGER` и права `PUBLIC`) на `tool_ledger`.
  `DELETE` от имени роли приложения проверяется на данных e2e через `psql` (`permission
  denied`). Downgrade удаляет таблицу и индекс. Метаданные таблицы продублированы в
  `infrastructure/postgres_tables.py`.
- **Атомарные операции порта.** `LedgerRepository` (`application/ports.py`) реализован
  `PostgresLedgerRepository` и `InMemoryLedgerRepository`:
  - `insert_claim` — `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING ...`;
  - `takeover` — `UPDATE ... SET owner_id=..., run_id=..., attempt=attempt+1, ... WHERE
    idempotency_key=... AND status='claimed' AND lease_expires_at < :now RETURNING ...`;
  - `heartbeat` — продление `lease_expires_at` только при `status='claimed'` и совпадении
    `owner_id`;
  - `complete` / `fail` / `mark_uncertain` — только владельцем Lease (`owner_id`) и только из
    `claimed`; результат/ошибка санитизируются от NUL перед записью в `jsonb`.
  Время Lease (`now`, `lease_expires_at`) передаётся из `Clock` сервиса, поэтому fake-тесты
  детерминированы, а SQL остаётся одной атомарной операцией. Реальные SQL-инварианты
  (claim/ON CONFLICT, owner-only update, heartbeat, takeover с `attempt+1`) дополнительно
  проверяются e2e-пробой `PostgresLedgerRepository` против Postgres стенда под restricted-ролью.
- **LedgerService.** `application/ledger_service.py` владеет TTL Lease (по умолчанию 60 с,
  инжектируется конструктором) и `heartbeat_interval = lease_ttl / 3`; генерирует `owner_id`
  через `IdGenerator`, классифицирует существующую строку общим helper'ом и пишет Audit events
  через общий builder payload'а. Новый ключ → `CLAIMED` + `ledger.claimed`; просроченный
  `claimed` → атомарный takeover (`attempt+1`) и `CLAIMED` + `ledger.claimed`; активный чужой
  Lease → `IN_PROGRESS` без вызова MCP; `completed` → `REPLAYED` + `ledger.replayed`;
  `failed` и `uncertain` — терминальны, автоматического повтора нет. `mark_uncertain` —
  owner-only переход в `uncertain` с audit `ledger.uncertain`. Payload Ledger-событий содержит
  только `idempotency_key`, `attempt`, `status` (и `error_code` для `failed`/`uncertain`) — без
  сырых аргументов, результата и текста ошибки.
- **Интеграция в ToolGate после Policy.** `ToolGate` получает опциональный `LedgerService`
  (проводится через `scoped`), `ToolGateToolset.call_tool` после `authorize_call`/Approval
  вызывает `ToolGate.execute_write` для write-Tool. `ToolExecution.result` типизирован как
  `JsonValue` для raw и replay-результатов. Порядок: Policy → claim → MCP invocation →
  `complete` → `tool.called`. Завершение Ledger записывается до audit `tool.called`: конфликт
  Lease не оставляет цепочку `tool.called` без исхода Ledger, а сбой audit после `complete` не
  приводит к повторному вызову MCP (повтор вернёт сохранённый результат).
- **Heartbeat во время recovery и вызова MCP.** Задача heartbeat запускается сразу после claim и
  до recovery-верификации (`_verify_recovery`) и периодически (`heartbeat_interval`, треть TTL)
  вызывает `LedgerService.heartbeat` для текущего `owner_id`; она всегда отменяется и дожидается
  в `finally` на всех путях (applied, not_applied/invoke, unknown-эскалация, подтверждённая и
  неоднозначная ошибка, ошибка сериализации, конфликт Lease). Конфликт Lease останавливает
  heartbeat; временная ошибка логируется без проглатывания. Медленные read-back и MCP-вызов
  дольше TTL не перехватываются другим воркером, пока процесс жив. Ошибка верификатора
  логируется структурированным warning/exception с `run_id`/`tool_name`/`verifier` без аргументов
  и секретов.
- **Классификация ошибок.** `failed` — только подтверждённая ошибка: инфраструктурный адаптер
  мапит `pydantic_ai.exceptions.ToolFailed` (MCP `tool_error_behavior="failed"`) в
  application-level `ConfirmedToolFailure`; `ToolGate` пишет `failed`
  (`error_code=tool_execution_failed`, `error_type`) и пробрасывает исходное исключение.
  Транспортные/таймаутные/прочие неоднозначные исключения вызова и ошибка сериализации
  успешного результата (`tool_result_not_serializable`) переводят ключ в `uncertain`
  (`tool_outcome_uncertain` / `tool_result_not_serializable`) и никогда не помечаются
  `failed`; повтор по `failed`/`uncertain` возвращает структурированный отказ
  (`ledger_failed`/`ledger_uncertain`) без вызова MCP. Активный чужой Lease — отказ
  `ledger_in_progress`. Read-only Tool идут прежним путём без Ledger-строки; неодобренный
  `require_approval` по-прежнему поднимает `ApprovalRequired` до claim.
- **Граница для runtime-owned Tool.** Ledger применяется к MCP-backed write Tool
  (`risk_tier` из `WRITE_RISK_TIERS`, `spec.runtime is False`). `delegate_to_agent`
  (`idempotent_write`, `runtime: true`) сохраняет собственную идемпотентность A2A
  (`messageId` из parent Run + target agent + ключ вызова) и HITL-делегирование, поэтому в
  `tool_ledger` не оборачивается.
- **WriteVerifier и read-after-crash (тикет #6).** В `domain/ledger.py` добавлены
  `VerificationOutcome` (`applied | not_applied | unknown`), `VerificationResult`
  (`outcome`, опциональный JSON `result`/read-back) и чистый helper `classify_presence`
  (все ожидаемые элементы → `applied`, ни одного → `not_applied`, частичное/пустое → `unknown`).
  Application-порт `WriteVerifier` (`application/ports.py`) принимает `run_id`, `tool_name`, имя
  верификатора из реестра (`verify`, вида `server.tool`) и аргументы записи. `LedgerService.claim`
  при takeover просроченного `claimed` Lease возвращает `LedgerClaimKind.CLAIMED` с
  `recovering=True` (новый `attempt`, `owner_id` и Lease, существующее поведение сохранено).
  `ToolGate.execute_write` после такого takeover и **до** вызова MCP запускает верификатор
  (heartbeat уже работает):
  `applied` → `complete` под новым владельцем с read-back результатом без повторного MCP
  (`ToolExecution(invoked=False)`, audit `ledger.claimed` → `ledger.completed` с `attempt+1`);
  `not_applied` → обычный вызов MCP под тем же ключом с новым `attempt`/Lease и `complete`;
  `unknown` → `mark_uncertain` под новым владельцем, pending HITL-эскалация и пауза Run без
  вызова MCP и без автоматического повтора. Tool без `verify` в реестре, без настроенной
  реализации верификатора, с ошибкой верификатора/транспорта, невалидными аргументами или
  неоднозначным read-back всегда трактуется как `unknown` (никогда не `not_applied`).
  Конкретный `McpWriteVerifier` (`infrastructure/write_verifier.py`) через инжектируемый
  `McpReadCaller` (production — `PydanticAIMcpReadCaller` поверх `MCPToolset.direct_call_tool`
  и `MCP_SERVERS`, с ограниченным таймаутом чтения по умолчанию 10 с) читает граф; при
  исключении логирует структурированный warning с `run_id`/`tool_name`/`verifier` (без аргументов
  и секретов) и возвращает `unknown`. Для `add_observations`/`create_entities` вызывает
  `open_nodes` с `{"names": [...]}` и сравнивает наблюдения/сущности (все присутствуют →
  `applied` с read-back, ни одного → `not_applied`, частично/несовпадение → `unknown`);
  для остальных Tool поддерживает общий контракт `{"found": bool}` и JSON-текст ответа.
- **Эскалация `uncertain` в HITL.** `HitlService.request_verification` создаёт идемпотентный
  pending HITL `kind=verification` (уникальность `(run_id, kind, tool_call_id)`;
  детерминированный fallback `tool_call_id = ledger:<idempotency_key>`, если модель не дала
  id), TTL 24 ч, payload `{tool, args, reason, error_code, idempotency_key}` после NUL-санитизации.
  `ToolGateToolset.call_tool` передаёт `ctx.tool_call_id` в `execute_write`; `ToolGate`
  пишет audit `hitl.requested` только при создании запроса. `ledger.mark_uncertain` вызывается
  без подавления `LedgerLeaseConflictError`: HITL-эскалация создаётся только после того, как
  текущий владелец действительно перевёл ключ в `uncertain`, иначе конфликт Lease
  пробрасывается, а ключ не остаётся `claimed` с ложно созданным HITL. Неоднозначное исключение вызова
  MCP (`tool_outcome_uncertain`) и несериализуемый успешный результат
  (`tool_result_not_serializable`), как и `verification_unknown` при takeover, переводят ключ
  в `uncertain`, создают verification HITL и поднимают `LedgerUncertainError`; `ToolGate` не
  отдаёт сырое исключение наружу как `internal_error`. `PydanticAIAgentRunner` превращает эту
  ошибку в `AgentPausedOutcome` с маркером `conversation.ledger_uncertain` (`tool_name`,
  `idempotency_key`, `error_code`, `hitl_request_id`, `message`) и нулевым `usage`, а
  `RunWorker` переводит Run в `waiting_hitl`. `failed` остаётся только подтверждённой ошибкой
  и не смешивается с `uncertain`; повтор после `failed`/`uncertain` — структурированный отказ
  `ledger_failed`/`ledger_uncertain` без вызова MCP и без автоматического повтора.
- **E2E-инъекция.** Для проверки через HTTP API добавлены `config/tools.s3-test.yaml`
  (копия production-реестра + `ledgerstub` с `stub_write: allow` и `verify: ledgerstub.read_back`)
  и управляемый Streamable HTTP MCP stub `tests/support/mcp_stub.py` (`stub_write` + `read_back`,
  включая режим `set_read_back_unknown(True)` с ответом без `found`);
  `tests/e2e/test_s3_ledger.py` поднимает LLM/MCP stub, временно публикует профиль `default`
  с `stub_write`, проверяет повтор (replay без второго MCP-вызова), параллельный вызов (один
  side effect, отказ `ledger_in_progress`), NUL-аргументы, строку `tool_ledger` и audit/CLI,
  запрет `DELETE` для роли приложения, реальные SQL-инварианты репозитория, replay одного
  бизнес-ключа в другом Run/агенте (второй контейнер `AGENT_ID=s3second`, один MCP side effect)
  и read-after-crash: crash-after-effect (`read_back` → `applied` без повторного `stub_write`),
  crash-before-effect (`read_back` → `not_applied` → один повтор с `attempt+1`) и ambiguous
  read-back (`unknown` → `uncertain` + Run `waiting_hitl` + pending HITL `verification` +
  audit `run.created/ledger.claimed/ledger.uncertain/hitl.requested` без вызова `stub_write` и
  без повтора при повторном `POST /runs`).

## Последствия

- Read-after-crash закрывает crash-after-effect: после takeover просроченного Lease эффект
  проверяется через read-инструмент до повтора записи, пока heartbeat удерживает новый Lease.
  `applied` не вызывает MCP повторно, `not_applied` повторяет вызов под тем же ключом с новым
  `attempt`/Lease, `unknown` оставляет ключ `uncertain` и эскалирует человеку через HITL
  `verification`; автоматического повтора `uncertain`/`failed` нет. Конфликт Lease при
  `mark_uncertain` не создаёт HITL и не оставляет ключ `claimed`.
- Переходы Ledger отражены в Audit events: takeover/первый claim → `ledger.claimed`,
  recovery `applied` → `ledger.completed`, `not_applied` → `ledger.completed`/`ledger.failed`/
  `ledger.uncertain`, `unknown`/неоднозначный invoke/несериализуемый результат →
  `ledger.uncertain` + `hitl.requested`; payload Ledger-событий и audit не содержат сырых
  аргументов, результата или секретов (аргументы есть только в payload HITL-запроса).
- `failed` означает подтверждённую ошибку и не смешивается с `uncertain`; ошибка доставки
  результата после успешного побочного эффекта не помечает ключ `failed`.
- E2E Ledger требует поднятого compose-профиля `s3` с тестовой политикой; unit-тесты Ledger
  и верификатора не требуют сети/Docker, а реальный Postgres/SQL и HTTP-путь проверяются e2e.
