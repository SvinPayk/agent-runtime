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
  Postgres и проверяемыми на in-memory fake;
- какие Tool проходят через Ledger, чтобы не сломать runtime-owned `delegate_to_agent` с его
  собственной A2A-идемпотентностью и HITL-делегированием;
- что возвращать модели при активном чужом Lease, `failed` и `uncertain`, и что писать в аудит
  без утечки аргументов/результатов.

## Решение

- **Чистый домен.** `domain/ledger.py` содержит `LedgerStatus`
  (`claimed | completed | failed | uncertain`), `LedgerDraft`, `LedgerEntry`,
  `canonical_json`, `compute_args_hash` и
  `compute_idempotency_key(task_id, tool_name, args) =
  sha256(canonical_json({task_id, tool_name, args}))`. `canonical_json` сортирует ключи
  рекурсивно, использует компактные разделители `(",", ":")`, сохраняет UTF-8
  (`ensure_ascii=False`), запрещает `NaN`/`Infinity` (`allow_nan=False`) и экранирует NUL как
  `\u0000`. `task_id` — бизнес-ключ `runs.task_id` (`Run.idempotency_key`), `run_id` в
  формулу не входит и параметром не принимается.
- **Схема и права.** Миграция `0006_tool_ledger` создаёт `tool_ledger`
  (`idempotency_key` PK, `run_id` FK, `task_id`, `tool_name`, `args_hash`, `status` с CHECK
  на четыре статуса, `owner_id`, `attempt`, `lease_expires_at`, `result`/`error` JSONB,
  `claimed_at`, `completed_at`, индекс `(status, lease_expires_at)`) и явно выдаёт
  restricted-роли приложения `SELECT, INSERT, UPDATE` (без `DELETE`); downgrade удаляет
  таблицу и индекс. Метаданные таблицы продублированы в `infrastructure/postgres_tables.py`.
- **Атомарные операции порта.** `LedgerRepository` (`application/ports.py`) реализован
  `PostgresLedgerRepository` и `InMemoryLedgerRepository`:
  - `insert_claim` — `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING ...`;
  - `takeover` — `UPDATE ... SET owner_id=..., run_id=..., attempt=attempt+1, ... WHERE
    idempotency_key=... AND status='claimed' AND lease_expires_at < :now RETURNING ...`;
  - `heartbeat` — продление `lease_expires_at` только при `status='claimed'` и совпадении
    `owner_id`;
  - `complete` / `fail` — только владельцем Lease (`owner_id`) и только из `claimed`;
    результат/ошибка санитизируются от NUL перед записью в `jsonb`.
  Время Lease (`now`, `lease_expires_at`) передаётся из `Clock` сервиса, поэтому fake-тесты
  детерминированы, а SQL остаётся одной атомарной операцией.
- **LedgerService.** `application/ledger_service.py` владеет TTL Lease (по умолчанию 60 с,
  инжектируется конструктором), генерирует `owner_id` через `IdGenerator`, классифицирует
  существующую строку и пишет Audit events. Новый ключ → `CLAIMED` + `ledger.claimed`;
  просроченный `claimed` → атомарный takeover (`attempt+1`) и `CLAIMED` + `ledger.claimed`;
  активный чужой Lease → `IN_PROGRESS` без вызова MCP; `completed` → `REPLAYED` +
  `ledger.replayed`; `failed` и `uncertain` — терминальны, автоматического повтора нет.
  Payload Ledger-событий содержит только `idempotency_key`, `attempt`, `status` (и
  `error_code` для `failed`) — без сырых аргументов, результата и текста ошибки.
- **Интеграция в ToolGate после Policy.** `ToolGate` получает опциональный `LedgerService`
  (проводится через `scoped`), `ToolGateToolset.call_tool` после `authorize_call`/Approval
  вызывает `ToolGate.execute_write` для write-Tool. Порядок: Policy → claim → MCP
  invocation → `tool.called` → complete/fail. На успехе `complete` пишет `ledger.completed`;
  при исключении MCP строка помечается `failed` (`error_code=tool_execution_failed`,
  `error_type`) и исключение пробрасывается; повтор по `failed`/`uncertain` возвращает
  структурированный отказ (`ledger_failed`/`ledger_uncertain`) без вызова MCP, активный
  Lease — отказ `ledger_in_progress`. Read-only Tool идут прежним путём без Ledger-строки;
  неодобренный `require_approval` по-прежнему поднимает `ApprovalRequired` до claim.
- **Граница для runtime-owned Tool.** Ledger применяется к MCP-backed write Tool
  (`risk_tier` из `WRITE_RISK_TIERS`, `spec.runtime is False`). `delegate_to_agent`
  (`idempotent_write`, `runtime: true`) сохраняет собственную идемпотентность A2A
  (`messageId` из parent Run + target agent + ключ вызова) и HITL-делегирование, поэтому в
  `tool_ledger` не оборачивается.
- **E2E-инъекция.** Для проверки через HTTP API добавлены `config/tools.s3-test.yaml`
  (копия production-реестра + `ledgerstub` с `stub_write: allow`) и управляемый
  Streamable HTTP MCP stub `tests/support/mcp_stub.py`; `tests/e2e/test_s3_ledger.py`
  поднимает LLM/MCP stub, временно публикует профиль `default` с `stub_write`, проверяет
  повтор (replay без второго MCP-вызова), параллельный вызов (один side effect, отказ
  `ledger_in_progress`), NUL-аргументы, строку `tool_ledger` и audit/CLI.

## Последствия

- Статус `uncertain` уже поддержан схемой/CHECK, доменом, маппингом и классификацией
  replay (повтор запрещён). Реализация `WriteVerifier`/read-after-crash (`applied |
  not_applied | unknown`) и эскалация `uncertain` в HITL — продолжение S3 (тикет #6):
  до него takeover проистёкшего Lease выдаёт новый Lease и допускает повторный вызов MCP,
  что приемлемо для покрытых тестами сценариев, но не закрывает crash-after-effect.
- `failed` означает подтверждённую ошибку и не смешивается с `uncertain`.
- Тесты Ledger не требуют сети/Docker: чистая формула ключа и сервис проверяются на fakes;
  реальный Postgres/HTTP-путь проверяется e2e на compose-профиле `s3` с тестовой политикой.
