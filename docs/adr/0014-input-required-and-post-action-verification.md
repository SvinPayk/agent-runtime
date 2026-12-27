# 0014 — Durable HITL: input-required и Post-action verification

**Статус:** accepted

**Связан с:** [ADR 0012](0012-ledger-idempotent-write-path.md), [ADR 0013](0013-durable-approval-resume.md)

## Контекст

ADR 0013 довёл Approval до durable-цикла, но явно оставил за границами два вида HITL:
`ask_human`/input-required и подтверждение receipt после успешного `NON_IDEMPOTENT_WRITE`
(Post-action verification). Тикет #8 требует замкнуть оба вида через тот же механизм:
`runs.status = 'waiting_hitl'`, `hitl_requests`, `runs.conversation`/`message_history`
и `POST /hitl/{id}/resolve`, с рестартом контейнера без дублей HITL и без повторной записи.
Нужно было выбрать:

- как встроенный runtime Tool `ask_human(question)` превращается в external deferred tool
  Pydantic AI и возобновляется ответом человека без второго HITL-запроса;
- где и когда создаётся `verification` с receipt (Tool, аргументы, результат read-back) после
  успешного `NON_IDEMPOTENT_WRITE`, и что происходит при подтверждении/отклонении;
- как обобщить однократное решение, TTL, `claim_next_resumable` и resume, не ломая Approval;
- какие контракты API/CLI и audit сохраняют обратную совместимость и не раскрывают ответы,
  комментарии и аргументы в аудите.

## Решение

- **Встроенный runtime Tool `ask_human(question)`.** В `config/tools.yaml` в runtime-owned
  сервере `runtime` добавляется `ask_human` (`risk_tier: read_only`, `policy: allow`), без
  MCP-эндпоинта и без проверки readiness. Как и `delegate_to_agent`, он выбирается только
  явным именем в `Agent Profile.tools` (`tools: [ask_human]`); профиль без него Tool не видит,
  а попытка вызова отклоняется структурированным отказом. `FunctionToolset` runtime строит
  только выбранные профилем Tool. Функция `ask_human` проходит `ToolGate.authorize_call` и
  поднимает `pydantic_ai.CallDeferred(kind="question")`: Pydantic AI возвращает
  `DeferredToolRequests.calls` с `tool_name=ask_human`, аргументом `question` и `tool_call_id`.
- **HITL `input`.** `PydanticAIAgentRunner` при обработке `DeferredToolRequests.calls` для
  `ask_human` идемпотентно создаёт pending HITL `kind=input` (`HitlService.request_input`,
  `tool_name=ask_human`, `payload={"question": ...}`, TTL 24 часа, уникальность
  `(run_id, kind, tool_call_id)`, audit `hitl.requested` только при создании) и сохраняет
  беседу Pydantic AI с pending deferred call в `runs.conversation`; `RunWorker` переводит Run
  в `waiting_hitl`. Ответ передаётся как `POST /hitl/{id}/resolve {"text": "..."}` или CLI
  `runtime answer <hitl_id> "<text>"`: `HitlService.resolve_input` атомарно резолвит заявку
  (`response={"text": ...}`, NUL-санитизация и trim), пишет audit `hitl.resolved`
  (`decision="answered"`, без текста ответа/вопроса). После решения воркер через
  `claim_next_resumable` возобновляет Run: `PydanticAIAgentRunner.resume` собирает
  `DeferredToolResults(calls={tool_call_id: text}, answered_by={tool_call_id: decided_by})`,
  модель получает ответ как tool result и продолжает до финального `output`. Рестарт в
  `waiting_hitl` не вызывает LLM и не создаёт дубль HITL.
- **Post-action verification после успешного write.** `ToolGate.execute_write` по-прежнему
  отвечает за Ledger (`claim → invoke/recovery → complete/fail → tool.called`), а
  `ToolGateToolset.call_tool` после успешного завершения (включая replay `completed`)
  проверяет `ToolGate.requires_post_action_verification(tool_name)` — это MCP-backed Tool с
  `risk_tier: non_idempotent_write`. `ToolGate.request_post_action_verification` запускает
  read-back через тот же `WriteVerifier`/`verify` из реестра (ошибка/отсутствие верификатора
  даёт `unknown`, не блокируя создание receipt), затем идемпотентно создаёт HITL
  `kind=verification` с `tool_call_id` вызова модели, `payload`:
  `{tool, args, read_back: {outcome, result}, reason: "post_action_verification",
  idempotency_key}` и `audit hitl.requested` только при создании. После этого
  `ToolGateToolset` поднимает `CallDeferred(kind="external")` с metadata
  `hitl_kind=verification`; Pydantic AI сохраняет pending внешний вызов в
  `DeferredToolRequests.calls`, runner возвращает `AgentPausedOutcome`, а `RunWorker`
  переводит Run в `waiting_hitl`. Запись уже выполнена один раз и зафиксирована в Ledger
  (`completed`, `attempt=1`), пока человек проверяет receipt.
- **Решение по verification.** API принимает `{"confirmed": bool, "comment": str | null}`,
  CLI — `runtime confirm <hitl_id> [--comment <text>]` (и `--reject` для `confirmed=false`).
  `HitlService.resolve_verification`: `confirmed: true` атомарно переводит pending в
  `resolved` (`response={"confirmed": bool, "comment": ...}`, audit `hitl.resolved` с
  `decision="confirmed"|"rejected"`, без comment/аргументов). `confirmed: false` одной
  транзакцией резолвит pending в `resolved` и переводит ожидающий Run в `failed` с
  `error.code="verification_rejected"` и причиной (`comment`, по умолчанию «Post-action
  verification rejected by human»), чтобы воркер не мог забрать Run между двумя
  изменениями. `confirmed: true`
  оставляет Run `waiting_hitl`; воркер забирает его через обобщённый `claim_next_resumable`,
  а `PydanticAIAgentRunner.resume` передаёт модели результат read-back как
  `DeferredToolResults.calls[tool_call_id]` и продолжает беседу до финального `output` и
  `completed`. Повторное решение и позднее решение после TTL возвращают `409`.
- **TTL и однократность для всех видов HITL.** Существующие `expire_due`/`expire_if_pending`,
  audit `hitl.expired`, `fail_waiting_hitl` (`failed`/`hitl_expired`), уникальность
  `(run_id, kind, tool_call_id)` и атомарный `resolve_if_pending` применяются к `input` и
  `verification` без новой схемы и миграций. Просроченная pending-заявка любого вида не может
  быть решена; sweep воркера переводит её в `expired` и завершает Run.
- **Resume и восстановление.** `claim_next_resumable` забирает `waiting_hitl` Run своего
  агента, у которого есть хотя бы одна `resolved` HITL-заявка и нет `pending`/`expired`
  заявок; для `verification` resumable считается только подтверждённая (`confirmed: true`)
  Post-action verification (`reason=post_action_verification`) с receipt, поэтому
  унаследованные `uncertain`-эскалации без `deferred_tool_requests` не забираются воркером.
  `HitlService.resolved_approval_decisions` и `resolved_call_decisions` разделяют
  approvals и deferred calls; `PydanticAIAgentRunner.resume` валидирует сохранённую беседу,
  строит `DeferredToolResults.approvals` (`ToolApproved`/`ToolDenied`) и `.calls` (ответ
  input или результат read-back подтверждённой verification), заполняет `answered_by` и
  игнорирует исторические решения, не относящиеся к текущему `deferred_tool_requests`.
  При отмене воркера `release_resumed` возвращает Run в `waiting_hitl`; startup recovery
  оставляет прежнюю семантику (`running` с беседой → `waiting_hitl`, без беседы → `queued`).
- **Рестарт без дублей и повторной записи.** В `waiting_hitl` воркер не держит Run в памяти и
  не забирает его, пока verification `pending`: LLM не вызывается, повторный write не идёт,
  HITL-запрос не дублируется (уникальность `(run_id, kind, tool_call_id)` и идемпотентный
  `request_post_action_verification` — вторая линия защиты). Если Run был возвращён в
  `waiting_hitl` с сохранённой беседой approval и одобренный вызов исполняется повторно,
  `ToolGate.execute_write` возвращает `completed` из Ledger (`ledger.replayed`) без второго
  MCP-вызова, а verification-запрос идемпотентно переиспользуется.
- **Совместимость Approval.** Существующие `POST /hitl/{id}/resolve {"approved": bool,
  "comment"}` и CLI `approve`/`reject` сохранены; API валидирует ровно одну форму решения
  (`approved`, `text` или `confirmed`, с `comment` только для approval/verification),
  неподходящая форма/kind → `422`, неизвестный id → `404`, повтор/истечение → `409`.
  Обычные queued Runs, pause-сценарии `delegation_hitl` и `ledger_uncertain` не меняются:
  унаследованная `uncertain`-эскалация (`kind=verification` без receipt) остаётся на паузе и
  на `confirmed` возвращает `422`; resume родителя при HITL-делегировании остаётся вне
  тикета #8.

## Последствия

- Агент может задать человеку вопрос через `ask_human`; Run переживает рестарт в
  `waiting_hitl`, ответ через API/CLI возобновляет его с того же места, повторный ответ — `409`.
- После каждого успешного `NON_IDEMPOTENT_WRITE` Run останавливается на receipt verification
  с Tool, аргументами и read-back; только `confirmed: true` доводит Run до `completed`,
  `confirmed: false` завершает Run `failed`/`verification_rejected` с причиной.
- Рестарт в ожидании verification не создаёт дубль HITL и не повторяет запись; Ledger
  сохраняет `attempt=1`/`completed`, а повторный resume остаётся идемпотентным.
- Проверки: unit-тесты доменных правил (`resolution_verdict`, `is_post_action_verification`,
  `input_response`, `verification_response`), `HitlService` (input/verification resolve,
  атомарный reject, `uncertain` 422, TTL, audit, `resolved_call_decisions`),
  runtime Tool `ask_human` и resume через `DeferredToolResults.calls`, `ToolGateToolset` +
  Ledger (receipt verification, replay без дубля HITL), `RunWorker` (resume после ответа и
  подтверждения, pending не забирается), API/CLI (`answer`/`confirm`, `409`/`422`), e2e
  `tests/e2e/test_s4_durable_approval.py` и `tests/e2e/test_s4_input_verification.py` на
  compose-профиле `s4` с реальными `mcp-memory`/Postgres: вопрос → `docker kill` → `up` →
  `runtime answer` → `completed`; write → approve → receipt verification → `runtime confirm`
  → `completed`; рестарт в ожидании verification без дубля HITL и без второй записи; reject
  и TTL verification → `failed`.
