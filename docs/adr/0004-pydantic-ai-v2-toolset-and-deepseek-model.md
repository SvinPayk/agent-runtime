# 0004 — Pydantic AI 2.x: `MCPToolset` вместо `MCPServerStreamableHTTP`, модель `deepseek-flash`

**Статус:** accepted

## Контекст

План S1 называл MCP-клиент `MCPServerStreamableHTTP` и модель `deepseek-chat`. Проверка актуальных пакетов (27.12.2026) показала:

- в Pydantic AI 2.84.0 класс `MCPServerStreamableHTTP` удалён; импорт падает с ошибкой, рекомендованная замена — `MCPToolset`, транспорт выбирается по аргументу (URL → Streamable HTTP);
- в документации DeepSeek `deepseek-chat` и `deepseek-reasoner` — legacy-алиасы, которые планировались к отключению 24.07.2026; актуальная модель — `deepseek-flash` (thinking включён по умолчанию, поддерживает tool calls);
- `@modelcontextprotocol/server-filesystem@2.6.0` поддерживает нативный Streamable HTTP (`--transport streamable-http`), а в режиме `--read-only` не регистрирует write-инструменты; при этом сервер дополнительно отдаёт `read_file` (deprecated alias) и другие read-инструменты вне узкого allowlist.

## Решение

- Зафиксирован `pydantic-ai-slim[openai,mcp]==2.84.0`; MCP-подключение — `MCPToolset(url, tool_error_behavior="failed")`, поверх него `.filtered(...)` по allowlist из `config/tools.yaml` (deny-by-default: только шесть read-инструментов filesystem).
- Модель строится явно: `DeepSeekProvider(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)` + `DeepSeekChatModel(LLM_MODEL)`; значение по умолчанию для `LLM_MODEL` — `deepseek-flash`, модель конфигурируема через env.
- Для предсказуемого tool calling используется `ModelSettings(thinking=False)`; вывод агента — динамический structured output по JSON Schema из Agent Profile: `output_type=[StructuredDict(copy.deepcopy(output_schema), validate=True), DeferredToolRequests]` (свободный текст не принимается; ошибка валидации по схеме возвращается модели как tool result и повторяется, после исчерпания retry Run падает с `invalid_output`; `jsonschema` — явная зависимость). Обновлено тикетом #15 и ADR 0006.
- Лимит шагов S1 — `UsageLimits(request_limit=budget.max_steps)` (по умолчанию 20); полноценные бюджеты (`budget_exceeded`, токены, wall-clock) остаются на S5.
- Имя таблицы/полей и `runs.message_history` не меняются: история сохраняется как JSON-массив сообщений Pydantic AI (`all_messages_json()`); в S4 при необходимости будет добавлено сохранение `Conversation`/`DeferredToolRequests`.

## Последствия

- Спецификация и план содержат устаревшее имя класса; фактические API и версии отражены здесь и в README.
- Проверка живого DeepSeek вынесена в `pytest -m llm` и требует ключа; без ключа или при `LLM_BASE_URL` на локальный stub тест пропускается с явной причиной.
- Скрытие инструментов вне allowlist в S1 достигается фильтром тулсета; PolicyEngine, риск-тиры, аудит каждого вызова и `mcp-memory` появятся в S2.
