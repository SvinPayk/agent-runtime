# 0002 — Трейсы в Langfuse Cloud, не self-hosted

**Статус:** accepted

## Контекст

Всё в MVP поднимается локально в Docker, но self-hosted Langfuse v4 — это 7 сервисов (web, worker, AI gateway, Postgres, ClickHouse, Redis, MinIO); рекомендации Langfuse по памяти — примерно 4 + 4 + 4 + 1.5 + 8 ГБ. На машине 16 ГБ RAM, а диск Docker Desktop (~12.8 ГБ) лежит на `C:`, где свободно ~6.3 ГБ.

## Решение

Для MVP трейсы идут в **Langfuse Cloud** по OTLP/HTTP (env: `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`), трейсинг можно полностью выключить флагом. По умолчанию содержимое сообщений не отправляется (`LANGFUSE_CAPTURE_CONTENT=false`) — только метаданные и usage. Аудит и состояние живут локально в Postgres (`audit_events`). Реализация OTel-адаптера, порта `Tracing`, атрибутов спанов и изоляции сбоев экспорта — [ADR 0016](0016-langfuse-otel-tracing.md).

Self-hosted Langfuse вынесен в опциональный post-MVP слайс S6 с предусловием: перенести disk image Docker Desktop на `D:` (128 ГБ свободно) или добавить память.

## Последствия

- Осознанное исключение из правила «всё в Docker»: метаданные трейсов уходят во внешний сервис; при чувствительных данных — выключаем трейсинг.
- Локальный Langfuse можно поднять позже без изменения кода: тот же OTLP-экспорт, меняется только `LANGFUSE_HOST`.
