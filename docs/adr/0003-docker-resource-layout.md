# 0003 — Один docker-ресурс = папка с Dockerfile; один compose с профилями-слайсами

**Статус:** accepted

## Контекст

MVP строится по слайсам S0–S5, каждый должен подниматься и проверяться независимо. Пользователь зафиксировал раскладку: каждый отдельный ресурс в Docker — отдельная папка в проекте с Dockerfile.

## Решение

- Каждый ресурс живёт в `resources/<name>/` со своим `Dockerfile` (включая `postgres`: `FROM postgres:18-alpine` + `init/`).
- Образы собираются локально из этих папок; сторонние образы в compose напрямую не подключаются.
- Один корневой `compose.yml` с `build: ./resources/<name>` и профилями `s0…s5`: `docker compose --profile s3 up -d --wait` поднимает только нужное слайсу.
- Наружу публикуется только HTTP API рантайма на `127.0.0.1` (и loopback-консоль Nacos): в одиночных профилях `s0–s2` это `agent-runtime`, в multi-agent профиле `s2.5` — выделенный `agent-operator`, а внутренние воркеры (`agent-default`, `agent-minimal`) и Postgres/MCP/Nacos API доступны только по внутренней сети. Все агентские сервисы используют один generic-образ `resources/agent-runtime/Dockerfile` и различаются env `AGENT_ID`.

## Последствия

- `docker compose up` без профиля ничего не запускает — это осознанно; команды с профилями описаны в README.
- Добавление ресурса = новая папка в `resources/` + сервис в `compose.yml`; никаких общих «инфраструктурных» Dockerfile-свалок.
