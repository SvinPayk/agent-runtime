# 0005 — Policy/ToolGate, структурированный отказ и append-only аудит под restricted-ролью

**Статус:** accepted

## Контекст

S2 вводит governance-слой: реестр инструментов с Risk tier и Policy, deny-by-default, обязательный аудит каждого вызова Tool, `mcp-memory` с write только по Approval и append-only `audit_events`. Нужно было выбрать:
- где проходит граница между чистыми правилами и Pydantic AI, чтобы `domain`/`application` не зависели от фреймворка;
- как вернуть модели структурированный отказ, если она всё же называет скрытый/неизвестный Tool (штатный `filtered(...)` в Pydantic AI 2.84 превращает такой вызов в retry-текст и не даёт перехватить его для аудита);
- как гарантировать, что роль приложения реально не сможет изменить/удалить `audit_events` в Postgres (владелец таблицы и superuser обходят `REVOKE`).

## Решение

- **Чистое ядро.** `domain/tools.py` содержит `ToolSpec`, `ToolRegistry`, `PolicyEngine` и `ToolRefusal`; `PolicyEngine.evaluate` — чистая функция: неизвестный Tool → `deny`, `risk_tier=human_only` или `policy=human_only` → `human_only` (риск-тир сильнее `allow`), `policy=deny` → `deny`, `policy=require_approval` → `require_approval`, иначе `allow`. Модели показываются только `allow` и `require_approval`.
- **ToolGate в application.** `ToolGate` принимает `PolicyEngine`, `AuditService`, `HitlService` через конструктор. Он не знает Pydantic AI: адаптер `ToolGateToolset` (infrastructure) оборачивает `MCPToolset`, фильтрует `get_tools` по `ToolGate.exposed_tool_names(server_id)` и в `call_tool` вызывает `authorize_call` → MCP → `record_tool_called`; при `require_approval` поверх стоит штатный `.approval_required(...)`, который поднимает `ApprovalRequired` до вызова MCP. Для write-вызова Pydantic AI возвращает `DeferredToolRequests`; runner сохраняет `Conversation` в `runs.conversation` и `message_history` (JSONB) для resume в S4, а через `ToolGate.request_approval` создаёт pending HITL с TTL 24 ч и пишет `policy.approval_required` + `hitl.requested`. В S2 resume не реализован: Run остаётся в `waiting_hitl`, на MCP ничего не вызывается.
- **Структурированный отказ для скрытых вызовов.** В агент добавлен runtime-only function tool `policy_refusal`, скрытый от модели хуком `before_model_request`; хук `after_model_request` заменяет вызов любого имени вне фактического списка function/output tools на вызов `policy_refusal(tool_name=...)`. Тот через `ToolGate.refuse_attempt` пишет `policy.denied` и возвращает `{tool, code, message, next_action}`. Так модель никогда не видит запрещённый Tool в `tools`, не исполняет его и получает структурированный отказ; модель видит только разрешённые имена и `final_result`.
- **Append-only аудит и restricted-роль.** Admin-роль `POSTGRES_USER` (owner) остаётся для Postgres init и Alembic. Миграция `0002_policy_audit_hitl` создаёт/обновляет отдельную роль `POSTGRES_APP_USER` (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE`, пароль из `POSTGRES_APP_PASSWORD`), выдаёт ей DML на `runs`/`hitl_requests` и только `SELECT, INSERT` на `audit_events`; `UPDATE/DELETE/TRUNCATE` отозваны, `PUBLIC` прав на таблицу не имеет, `audit_events_id_seq` доступна только на `USAGE, SELECT`. Runtime-движок подключается под app-ролью, Alembic — под admin. Проверка — e2e через `psql` внутри контейнера `postgres`: `UPDATE`/`DELETE` падают с `permission denied`.
- **JSONB и NUL.** `domain/json.py` (`to_json_value`, `sanitize_json_value`, `sanitize_json_object`) удаляет `\u0000` из строк и ключей рекурсивно; `AuditService` и `HitlService` санитизируют payload до порта, Postgres-адаптеры — повторно перед записью jsonb (включая `runs.conversation`/`message_history`). В audit payload не попадают аргументы Tool и содержимое заметок/сообщений: только решение, причина, risk tier, `tool_call_id`, `hitl_request_id`; полные аргументы write-вызова хранятся только в `hitl_requests.payload.args`, необходимом оператору.
- **MCP Server discovery.** ~~Наличие `mcp-memory` определяется env `MCP_MEMORY_URL`~~ (историческое решение S2; заменено generic-конфигурацией `MCP_SERVERS` и выбором серверов профилем в ADR 0007): memory подключается, только если выбран профилем и имеет эндпоинт, а `/ready` проверяет `mcp_<server_id>`. Это позволяет одному `.env.example` обслуживать s0/s1/s2 без дублирования compose-сервисов.

## Последствия

- S4 может продолжить Run из `runs.conversation` (`ConversationTypeAdapter.validate_json`) и `DeferredToolRequests` через `DeferredToolResults`; HITL-строки уже привязаны к `run_id`, `kind=approval`, `tool_call_id` с уникальностью `(run_id, kind, tool_call_id)`.
- S3 добавит Ledger и верификатор `memory.open_nodes` (уже объявлен в `config/tools.yaml` для write-инструментов) в `ToolGate`/write-путь.
- Изменение схемы прав требует, чтобы миграции выполнялись admin-ролью; runtime никогда не должен подключаться под `POSTGRES_USER`.
- Один и тот же `.env` с непустым `MCP_MEMORY_URL` не подходит для профиля s1 без контейнера `mcp-memory`: для s1 значение должно быть пустым (как в `.env.example`).
- Внутренний Tool `policy_refusal` зарезервирован конфигом (`RESERVED_TOOL_NAMES = {final_result, policy_refusal}`); реестр не даст занять это имя.
