# 0015 — Бюджеты Run: детерминированная остановка и наблюдаемый usage

**Статус:** accepted

**Связан с:** [ADR 0001](0001-pydantic-ai-own-durable-layer.md), [ADR 0005](0005-policy-toolgate-and-append-only-audit.md), [ADR 0013](0013-durable-approval-resume.md), [ADR 0014](0014-input-required-and-post-action-verification.md)

## Контекст

Тикет #9 требует сделать бюджеты Run реальным governance-механизмом: `runs.budget` хранит
`{max_steps, max_tokens, max_wall_clock_s}`, лимиты можно переопределить при создании Task, а
дефолты берутся из конфига. Превышение любого лимита должно детерминированно переводить Run в
`budget_exceeded`, писать audit `budget.exceeded` и отдавать частичный вывод и ошибку через
`GET /runs/{id}`; `usage` (`steps`, `input_tokens`, `output_tokens`) должен обновляться по ходу
Run и быть виден в API, а бюджеты должны действовать и после resume из HITL.

До тикета колонки `runs.budget`/`runs.usage` и статус `RunStatus.BUDGET_EXCEEDED` уже были в
схеме и домене, но `RunService` всегда сохранял `RunBudget()` без учёта конфига и переопределений,
`PydanticAIAgentRunner` передавал только `UsageLimits(request_limit=max_steps)` и превращал
`UsageLimitExceeded` в `failed`/`step_limit_exceeded`, токены и wall-clock не проверялись, а usage
сохранялся только в момент завершения/паузы Run. Нужно было выбрать:

- где считать лимиты шагов/токенов и wall-clock, чтобы они одинаково работали для первого запуска
  и resume из `waiting_hitl` без второй схемы состояния;
- как отдавать частичный вывод и ошибку при остановке по бюджету;
- как обновлять usage во время долгого Run, не нарушая ports & adapters;
- как расширить API/CLI/конфиг, сохранив обратную совместимость.

## Решение

- **Модель и конфиг.** `RunBudget` и `InvalidBudgetError` живут в `domain/budgets.py` рядом с
  `BudgetLimit` и чистыми правилами бюджета; `RunUsage` и `RunError` вынесены в
  `domain/budgets.py`/`domain/errors.py`, а `domain/runs.py` реэкспортирует их для совместимости.
  `RunBudget` проверяет доменные инварианты (положительные `max_steps`/`max_tokens`, конечный
  `max_wall_clock_s > 0`), а строгую валидацию внешних типов (включая `bool`/строки) выполняет
  граница: Pydantic-схема `SubmitRunBudget` (`strict=True`, `extra="forbid"`), CLI и legacy-парсер
  `run_budget_from_json`; сериализация `budget`/`usage` для API, audit и Postgres идёт через общие
  `run_budget_to_json`/`run_usage_to_json`. `RunService` получает дефолтный `RunBudget` из
  настроек `RUN_BUDGET_MAX_STEPS` (20), `RUN_BUDGET_MAX_TOKENS` (пусто = без лимита),
  `RUN_BUDGET_MAX_WALL_CLOCK_S` (пусто = без лимита) через composition root и принимает в
  `submit` один опциональный `RunBudget`; `POST /runs` преобразует частичные переопределения
  `budget: {max_steps?, max_tokens?, max_wall_clock_s?}` в полный `RunBudget` поверх
  `run_service.default_budget` (`422` на невалидные значения), CLI `runtime run` — флаги
  `--max-steps`, `--max-tokens`, `--max-wall-clock-s`; повторный `idempotency_key` по-прежнему
  возвращает существующий Run с его исходным бюджетом. Миграция не нужна:
  `runs.budget`/`runs.usage` — JSONB с `0001`.
- **Лимиты шагов и токенов — Pydantic AI `UsageLimits`.** `PydanticAIAgentRunner` строит
  `UsageLimits(request_limit=max_steps, total_tokens_limit=max_tokens)` для `agent.run`.
  Pydantic AI считает лимиты от `RunUsage` беседы: при resume из `runs.conversation` накопленные
  `requests`/токены сохраняются, поэтому `max_steps` и `max_tokens` не сбрасываются после HITL.
  `UsageLimitExceeded` содержит `conversation` с частичной историей и usage; чистые правила
  `domain/budgets.py` классифицируют превышенный лимит (`tokens` проверяется раньше `steps`, как
  и в Pydantic AI: токены проверяются сразу после ответа, шаги — перед следующим запросом) и дают
  стабильные коды ошибок `step_limit_exceeded` / `token_limit_exceeded` / `wall_clock_limit_exceeded`.
- **Wall-clock deadline.** `usage.started_at` — время первого старта Run; оно сохраняется при
  паузе HITL. `RunWorker` передаёт в `AgentTask` уже прошедшее время через доменную функцию
  `wall_clock_elapsed_s(usage.started_at, now)` (с клампом ≥ 0), а runner считает остаток
  `remaining_wall_clock_s`. Вместо `agent.run(timeout=…)` runner взводит одноразовый таймер через
  инъектируемый `DeadlineScheduler` (в production `AsyncioDeadlineScheduler` использует
  `loop.call_later`, в тестах — детерминированный `ManualDeadlineScheduler`) и передаёт в
  `agent.run(cancellation_token=…)` Pydantic AI `CancellationToken`: по истечении срока токен
  отменяет Run, Pydantic AI поднимает `RunCancelled` с частичной историей/usage, который runner
  классифицирует как `wall_clock_limit_exceeded`; таймер всегда отменяется в `finally`. Перед
  запуском runner проверяет уже накопленные usage и остаток wall-clock: если бюджет исчерпан во
  время ожидания HITL, Run сразу завершается `budget_exceeded` без нового хода модели и без
  выполнения отложенного Tool. Wall-clock сознательно считается от первого старта Run и включает
  время ожидания человека: если Run ждал HITL дольше `max_wall_clock_s`, resume сразу завершается
  `budget_exceeded`/`wall_clock_limit_exceeded` без нового хода модели и без выполнения отложенного
  Tool (накопленные usage и `started_at` сохраняются); TTL HITL при этом остаётся отдельным
  механизмом и не продлевает wall-clock deadline.
- **Результат превышения бюджета.** Runner возвращает `AgentBudgetExceededOutcome(limit, output,
  error, message_history, usage)` вместо `AgentExecutionError`. Частичный `output` строится
  безопасно из последнего завершённого `ModelResponse`: `{"partial": true}` плюс `text` и/или
  `tool_calls` (аргументы вызова модели), если они были; полный `message_history` сохраняется.
  `RunWorker` обязательно получает `AuditService` через конструктор, строит
  `AuditEventDraft` (`budget.exceeded`, `actor=runtime`, payload `{limit, error_code, budget,
  usage}` без содержимого сообщений/аргументов) и передаёт его в
  `RunRepository.budget_exceeded(output, error, message_history, usage, finished_at,
  audit_event)`. Адаптер Postgres в одной транзакции обновляет Run `running → budget_exceeded`
  и вставляет audit-событие; in-memory fake сначала добавляет событие и только потом меняет
  статус. Ошибка записи audit откатывает/не применяет терминальный переход, поэтому Run не может
  остаться `budget_exceeded` без `budget.exceeded`. `GET /runs/{id}` отдаёт `status`, частичный
  `output`, `error`, `usage` и `budget`; A2A-проекция по-прежнему показывает такой Run как
  `TASK_STATE_FAILED` с `metadata.runStatus="budget_exceeded"` и `errorCode`.
  Неожиданное исключение runner в `RunWorker._fail` перечитывает актуальный Run и сохраняет уже
  записанный live `usage`, не перетирая его устаревшим снимком.
- **Наблюдаемый usage по ходу Run.** `PydanticAIAgentRunner` добавляет capability-hook
  `after_model_request`, который накапливает usage каждого ответа модели (начиная с usage
  сохранённой беседы при resume) и передаёт его `RunUsageObserver` из `AgentTask`. Воркер
  реализует observer через `RunRepository.update_usage(...)`: JSONB `runs.usage` обновляется
  после каждого ответа модели, пока Run в `running`, поэтому `GET /runs/{id}` видит растущие
  `steps`/`input_tokens`/`output_tokens` и `started_at`. Итоговый usage из результата runner
  (`AgentOutcome`/`AgentPausedOutcome`/`AgentBudgetExceededOutcome`/ошибка) записывается при
  завершении или паузе и остаётся источником истины; частичные обновления не меняют статус и
  не пишут audit.
- **Границы и совместимость.** Успешный Run в пределах бюджета (включая ровно `max_tokens`
  суммарно и финальный ответ на шаге `max_steps`) завершается `completed` как раньше; старые
  Run без лимитов токенов/wall-clock и дефолт `max_steps=20` ведут себя прежним образом.
  Обычные ошибки runner (`invalid_output`, `llm_unavailable`, `resume_state_invalid` и т.п.)
  по-прежнему переводят Run в `failed`; `budget_exceeded` — только для исчерпания бюджета.
  Отдельный `BudgetGuard`-сервис не вводился: правила бюджета — чистые функции домена,
  применение — в портах/адаптерах (`UsageLimits`, `timeout`, observer) и `RunWorker`.

## Последствия

- `runs.budget` реально заполняется при создании Task (дефолты из env, переопределения через API
  и CLI), а превышение шагов/токенов/wall-clock даёт `budget_exceeded` + audit `budget.exceeded`
  + частичный `output`/`error` в `GET /runs/{id}`.
- `usage` обновляется во время выполнения Run и виден в API до завершения; при рестарте/паузе
  HITL сохраняются прежние `started_at` и накопленные шаги/токены, лимиты продолжают действовать
  на resume. Wall-clock бюджет включает ожидание HITL: ожидание дольше `max_wall_clock_s` даёт
  `budget_exceeded` на resume до следующего шага модели; TTL HITL проверяется отдельно.
- Проверки: доменные тесты `RunBudget`/`exceeded_budget_limit`/`remaining_wall_clock_s`/
  `wall_clock_elapsed_s`/`budget_exceeded_error` и JSON-хелперов, `Settings` (`RUN_BUDGET_*`,
  `.env.example`), API `POST/GET /runs` (переопределения/defaults/422/`budget_exceeded`), CLI-флаги,
  runner на `FunctionModel` (лимит шагов, лимит токенов по usage, детерминированный wall-clock
  через `ManualDeadlineScheduler`, pre-check и resume из HITL с превышением на последующих ходах,
  успешный Run ровно на границе `max_steps`/`max_tokens`), `RunWorker` (incremental usage через
  observer, сохранение live usage при неожиданной ошибке, атомарные `budget_exceeded` + audit и
  отсутствие терминального Run при сбое audit, сохранение бюджета/elapsed при resume, частичный
  вывод/ошибка).
