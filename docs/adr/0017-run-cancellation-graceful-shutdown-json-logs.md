# 0017 — Отмена Run, graceful shutdown, JSON-логи и мини-eval

**Статус:** accepted

**Связан с:** [ADR 0001](0001-pydantic-ai-own-durable-layer.md), [ADR 0005](0005-policy-toolgate-and-append-only-audit.md), [ADR 0012](0012-ledger-idempotent-write-path.md), [ADR 0013](0013-durable-approval-resume.md), [ADR 0015](0015-run-budget-enforcement.md), [ADR 0016](0016-langfuse-otel-tracing.md)

## Контекст

Тикет #11 (финальная сдача S5, родительская спецификация #1) требует, чтобы Run можно было
отменить в любой момент, воркер корректно завершался при остановке контейнера, логи были
структурным JSON с `run_id` без секретов и содержимого сообщений, живой DeepSeek проходил
мини-eval набор, а стенд поднимался с нуля по README (профиль `s5`).

До тикета домен уже знал статус `RunStatus.CANCELLED` и переходы `queued/running/waiting_hitl →
cancelled`, а A2A-проекция умела показывать `TASK_STATE_CANCELED`, но не было ни API/CLI/A2A
отмены, ни закрытия pending HITL, ни освобождения Lease, ни реакции воркера на отмену.
Стандартный `logging` писал plain-text, а `logger.exception` мог вынести текст исключения
(потенциально с секретом/содержимым) в лог. Мини-eval состоял из одного живого теста.

Нужно было решить:

- как отменить Run атомарно и безопасно для конкурентного воркера (в том числе в другом
  контейнере), не теряя durable-гарантии HITL и Ledger;
- как воркер узнаёт об отмене и как ведёт себя при остановке процесса;
- как логировать структурный JSON с `run_id`, не пропуская секреты и содержимое;
- какие фиксированные задачи включить в `pytest -m llm` и как задокументировать запуск с нуля.

## Решение

- **Доменный статус HITL и audit.** В `domain/hitl.py` добавлен терминальный статус
  `HitlStatus.CANCELLED` (переход `pending → cancelled`, `is_terminal=True`), вердикт
  `HitlResolutionVerdict.CANCELLED` (позднее решение даёт `409`) и `HitlWaitOutcome.CANCELLED`.
  Это осознанное расширение базовой схемы статусов HITL из спецификации #1
  (`pending | resolved | expired`): тикет #11 требует лишь закрывать pending HITL при отмене
  Run, но отдельный `cancelled` отличает отмену от `expired`/`resolved`, позволяет оператору
  видеть закрытые заявки через `GET /hitl?status=cancelled` и даёт позднему `resolve` явный
  `409`; миграция не потребовалась — статус HITL хранится текстом без CHECK-констрейнта, а
  схема `runs` уже допускает `cancelled`. В `domain/audit.py` добавлен тип события
  `run.cancelled`.
- **Атомарная отмена в репозитории.** Порт `RunRepository` получил `get_status(run_id)` (лёгкое
  чтение статуса для вотчера воркера) и `cancel_run(run_id, cancelled_at, audit_event)`. В
  Postgres-адаптере одна транзакция: `UPDATE runs … WHERE status IN ('queued','running',
  'waiting_hitl') SET status='cancelled', output=NULL, error=NULL, finished_at=… RETURNING`;
  `UPDATE hitl_requests SET status='cancelled', resolved_at=… WHERE run_id=… AND status='pending'`;
  `UPDATE tool_ledger SET owner_id=NULL, lease_expires_at=cancelled_at WHERE run_id=… AND
  status='claimed'`; `INSERT audit_events` (`run.cancelled`, `actor=user`, payload
  `{status, agent_id}`). Если Run уже терминальный, `cancel_run` возвращает `None` и API отдаёт
  `409`; отсутствующий Run — `404`, невалидный UUID — `422`. Реализация в `application`
  (`RunService.cancel`) строит audit-событие через `AuditService.run_cancelled_event`, пишет
  структурированный лог `run_cancelled` с `run_id` и через `HitlService.record_cancelled_waits`
  записывает `hitl.wait` с `hitl.outcome=cancelled` для закрытых pending HITL-запросов.
  In-memory fake повторяет ту же семантику (включая закрытие pending HITL и освобождение Lease)
  для детерминированных unit-тестов.
- **API, CLI и A2A.** Добавлен `POST /runs/{run_id}/cancel` (возвращает обновлённый
  `RunResponse`, `200`; `404`/`409`), CLI `runtime cancel <run_id>` (тонкий HTTP-клиент,
  печатает JSON Run), а также A2A `CancelTask` (`A2AService.cancel_task`, проекция
  `TASK_STATE_CANCELED`; неизвестный/чужой task — `TaskNotFoundError`, терминальный —
  `TaskNotCancelableError`). `GET /hitl?status=cancelled` показывает закрытые заявки; попытка
  `resolve` по такой заявке возвращает `409`.
- **Освобождение Lease.** В `LedgerRepository`/`LedgerService` добавлен `release_lease`:
  `UPDATE tool_ledger SET owner_id=NULL, lease_expires_at=released_at WHERE … status='claimed'
  AND owner_id=…`. `ToolGate.execute_write` в `except asyncio.CancelledError` освобождает Lease
  и пробрасывает отмену; heartbeat в `finally` останавливается, поэтому после прерывания
  шага (отмена Run или остановка воркера) Lease немедленно доступен для takeover с
  read-after-crash. Атомарная отмена Run освобождает все claimed Lease этого Run в той же
  транзакции.
- **Воркер: наблюдение за отменой и graceful shutdown.** `RunWorker.process_next` запускает
  выполнение агента как задачу и раз в `cancel_poll_interval_s` (по умолчанию 0.25 с) читает
  durable-статус Run через `get_status`: при `cancelled` задача агента отменяется, текущий шаг
  (включая MCP/Ledger) получает `CancelledError` и освобождает Lease, а воркер не перезаписывает
  Run результатом/ошибкой/паузой. Гонка «агент завершился одновременно с отменой» (включая
  конфликт `update_usage` после ответа модели) обрабатывается через `RunStateConflictError`:
  best-effort usage-observer игнорирует конфликт статуса, а если статус уже `cancelled`, исход
  игнорируется без ложного `run_failed_unexpected` (один helper на все пути сохранения). При
  штатной остановке процесса (`SIGTERM`/`SIGINT`) lifespan выставляет `stop_event`, ждёт
  завершения текущей операции до `WORKER_SHUTDOWN_TIMEOUT_S` (10 с) и по таймауту отменяет
  задачу воркера: прерванный `queued` Run возвращается в `queued`, прерванный resume — в
  `waiting_hitl`, Lease освобождается/протухает, Run не зависает. В лог пишутся события
  `run_claimed`, `run_completed`, `run_failed`, `run_paused`, `run_cancelled` (API/CLI/A2A-отмена),
  `run_cancelled_detected`/`run_cancelled_before_start`/`run_cancelled_before_persist` (воркер
  заметил отмену), `run_released_after_shutdown`, `run_worker_started/stopped`,
  `runtime_shutdown_started/completed`.
- **Структурные JSON-логи (structlog).** Логи пишутся через `structlog`, как требует
  спецификация #1. `infrastructure/logging.py` настраивает structlog (`structlog.stdlib.LoggerFactory`
  + `ProcessorFormatter`) и совместимый `JsonFormatter` для stdlib-записей: одна компактная
  JSON-строка с полями `timestamp` (UTC ISO), `level`, `logger`, `event`, `run_id` (во всех
  записях; `null` вне Run) и безопасные метаданные (`agent_id`, `tool_name`, `error_code`,
  `error_type`, `steps`, `input_tokens`, `output_tokens`, `idempotency_key`, `missing`,
  `span_name` и т.п.). Прикладные модули используют `structlog.get_logger(__name__)` с
  keyword-полями и стабильными event-ключами; stdlib-логи `uvicorn*`, `alembic`,
  `sqlalchemy.engine` и сторонних библиотек проходят тот же processor chain (через
  `foreign_pre_chain` с переносом безопасных `extra`). Тексты исключений и traceback не
  сериализуются — только `exception_type` (processor извлекает тип и удаляет `exc_info`);
  вызовы с исключениями не передают текст исключения, чтобы секреты/содержимое не попадали в
  логи. `configure_json_logging` ставит `JsonFormatter` на root logger, перенаправляет
  `uvicorn*`/`alembic`/`sqlalchemy.engine` в root; `server.py` вызывает его до загрузки
  настроек и передаёт `log_config=None` обоим uvicorn-серверам, `migrations/env.py` — после
  `fileConfig`. `RunService`, `RunWorker`, `HitlService`, `ToolGate`, `composition`,
  `infrastructure/tracing.py` и `write_verifier.py` логируют ключевые события с `run_id` без
  задач, инструкций, ответов, аргументов и секретов; ошибки shutdown трейсинга логируются
  структурированным событием `tracing_shutdown_failed`/`tracing_shutdown_timed_out` с
  `error_type`.
- **Мини-eval.** `tests/llm/test_live_deepseek.py` содержит 4 фиксированные задачи
  (`books`, `travel`, `recipes`, `all-notes`) под маркером `llm`: каждая требует
  `read_text_file` в audit `tool.called`, `completed` Run, валидный по `NOTES_OUTPUT_SCHEMA`
  `output`, точные цитаты из разрешённых файлов заметок и ненулевой usage. Без `LLM_API_KEY`
  или при `LLM_BASE_URL` на локальный stub тесты пропускаются с явной причиной; сбор тестов
  (`pytest --collect-only -m llm`) не требует ключа и сети.
- **Документация и совместимость.** README получил раздел «Быстрый старт S5 (полный DoD с нуля)»
  с последовательностью от `docker compose --profile s5 down -v` до seed конфигурации в Nacos
  (GUIDE 3.2), DoD-сценария (read → write Approval → restart → approve → receipt →
  confirm → completed), отмены, логов и мини-eval; обновлены GUIDE (разделы 4.7, 8, 9, 11),
  GLOSSARY, PRINCIPLES и этот ADR. Новых обязательных env-переменных и миграций нет; профили
  `s0–s4` и `s2.5` продолжают работать.

## Последствия

- Run отменяется в любой момент из API/CLI/A2A; отмена durable и видна другому контейнеру;
  pending HITL закрываются намеренным расширенным статусом `cancelled` (поздний `resolve` →
  `409`), Lease освобождается для takeover/read-after-crash, в аудите появляется
  `run.cancelled`, в трейсе пишется `hitl.wait` с `hitl.outcome=cancelled`, а воркер прерывает
  текущий шаг и не перетирает терминальный статус.
- Остановка контейнера не оставляет Run/Lease зависшими: текущая операция успевает
  завершиться в пределах grace-периода либо отменяется с возвратом Run в `queued`/
  `waiting_hitl` и освобождением Lease.
- Логи процесса — structlog JSON-строки с `run_id`; секреты, содержимое
  сообщений/заметок/аргументов и тексты исключений не попадают в логи. Проверки:
  `tests/unit/test_logging.py` (structlog и stdlib/uvicorn/Alembic), `tests/unit/test_runs_api.py`,
  `tests/unit/test_cli.py`, `tests/unit/test_run_worker.py` (включая гонку cancel/usage),
  `tests/unit/test_tool_gate_ledger.py`, `tests/unit/test_a2a_service.py`,
  `tests/unit/test_tracing.py` (`hitl.wait` cancelled).
- `pytest -m llm` — 4 фиксированные живые задачи DeepSeek (ожидаемые инструменты + валидный
  отчёт); по умолчанию `pytest` остаётся детерминированным и без сети/Docker/DeepSeek/Langfuse.
- README воспроизводит стенд с нуля на профиле `s5` после `docker compose down -v`; DoD-сценарий
  проходит end-to-end, все гейты (`ruff`, `pyright`, `pytest`, `scripts/check.ps1`) зелёные.
