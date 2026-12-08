# guestbook — наблюдаемый сервис

Гостевая книга на FastAPI + PostgreSQL. Проект контейнеризирован и покрыт контуром наблюдаемости: healthchecks, структурированные логи, RED-метрики, Prometheus, Grafana, Alertmanager и нагрузочный сценарий k6, который доводит алерт до `firing`.

## Стек

| Компонент | Версия | Порт | Назначение |
| --- | --- | --- | --- |
| app | FastAPI / Python 3.12 | 8000 | сервис гостевой книги |
| db | PostgreSQL 16 | 5432 (внутри сети) | хранилище сообщений |
| prometheus | v2.55.1 | 9090 | сбор метрик и вычисление алертов |
| alertmanager | v0.27.0 | 9093 | маршрутизация алертов на вебхук сервиса |
| grafana | 11.2.2 | 3000 | RED-дашборд и источник данных |

## Быстрый старт

```bash
cp .env.example .env
# замените значения-заглушки в .env
docker compose up --build
```

Все пять сервисов поднимаются одной командой. После старта:

- сервис — http://localhost:8000
- Prometheus — http://localhost:9090
- Alertmanager — http://localhost:9093
- Grafana — http://localhost:3000 (дашборд `Guestbook — RED` уже собран)

## Эндпоинты

| Метод | Путь | Описание |
| --- | --- | --- |
| GET | `/` | приветствие |
| GET | `/health` | liveness: дешёвая проверка процесса, не обращается к БД |
| GET | `/ready` | readiness: `SELECT 1` к PostgreSQL с таймаутом, при недоступности — `503` |
| GET | `/messages` | список сообщений |
| POST | `/messages` | добавить сообщение: `{"author": "...", "text": "..."}` |
| GET | `/metrics` | метрики в формате Prometheus |
| POST | `/alerts/webhook` | приёмник алертов Alertmanager (Pydantic-модель, JSON в лог) |

`/health` отвечает `200` даже при упавшей базе. `/ready` в этом случае отвечает `503`:

```json
{"status": "not_ready", "database": "unavailable"}
```

Таймаут подключения и `statement_timeout` задаются через `READY_DB_TIMEOUT_SECONDS`
(по умолчанию 2 секунды).

## Логи

Логи пишутся в stdout в JSON через `structlog` (`logging_config.py`). Каждый HTTP-запрос
проходит через middleware и логируется событием `http_request`:

```json
{"service": "guestbook", "env": "local", "event": "http_request", "level": "info",
 "timestamp": "2026-12-08T12:00:00.000000Z", "request_id": "8f...",
 "method": "GET", "path": "/messages", "status_code": 200,
 "duration_ms": 3.42, "client": "172.18.0.1"}
```

- `path` — шаблон маршрута, а не сырой URL, поэтому кардинальность метрик и логов не растёт;
- заголовки, query string, тело запроса и `DATABASE_URL` не логируются;
- `request_id` приходит из `X-Request-ID` или генерируется, возвращается в ответе;
- uvicorn access log отключён (`--no-access-log`), чтобы не дублировать записи.

## Метрики

Модульные `Counter` и `Histogram` объявлены в `metrics.py`:

- `http_requests_total{method,path,status}` — счётчик запросов (R в RED);
- `http_request_duration_seconds{method,path}` — гистограмма задержки (D в RED);
- `guestbook_alerts_received_total{status}` — счётчик принятых алертов.

`/metrics` отдаёт стандартный exposition-формат Prometheus. Проверка:

```bash
curl -s http://localhost:8000/metrics | grep http_requests_total
```

## Алертинг

`prometheus/alert_rules.yml` содержит три правила:

- `GuestbookHighRequestRate` — `sum(rate(http_requests_total[1m])) > 5` в течение 30 секунд;
- `GuestbookHighErrorRate` — доля 5xx выше 5% в течение минуты;
- `GuestbookTargetDown` — Prometheus не может скрейпить `app:8000` 30 секунд.

Цепочка событий:

1. Prometheus вычисляет правило и переводит его в `firing`;
2. Alertmanager (`alertmanager/alertmanager.yml`) отправляет POST на
   `http://app:8000/alerts/webhook` (`send_resolved: true`);
3. сервис валидирует JSON Pydantic-моделью и пишет событие `alert_received`
   со всем входящим payload.

## Нагрузочный тест и приёмочный сценарий

Для запуска нужен установленный k6 (он работает с хоста и обращается к `localhost:8000`).

```bash
k6 run load-test.js
```

Сценарий создаёт управляемую нагрузку 20 запросов/с к `GET /messages` в течение 90 секунд.
Порог правила — 5 запросов/с в течение 30 секунд, поэтому алерт гарантированно переходит
в `firing`. Наблюдать:

- Prometheus → **Alerts**: `GuestbookHighRequestRate` в состоянии `firing`;
- Alertmanager → http://localhost:9093: активный алерт;
- лог сервиса:

```bash
docker compose logs app | grep alert_received
```

После остановки нагрузки алерт переходит в `resolved`, и Alertmanager присылает второе
событие — тоже с `alert_received` и `"status": "resolved"`.

### Полный чек-лист приёмки

1. `docker compose up --build` — подняты `app`, `db`, `prometheus`, `grafana`, `alertmanager`.
2. `curl -i http://localhost:8000/health` и `curl -i http://localhost:8000/ready` — оба `200`.
3. `docker compose stop db` → `/health` всё ещё `200`, `/ready` — `503`; затем `docker compose start db`.
4. `curl -s http://localhost:8000/metrics | grep http_requests_total` — реальные счётчики.
5. Prometheus → **Status → Targets** — target `guestbook` (`app:8000`) в состоянии `UP`.
6. Grafana → дашборд `Guestbook — RED`: Request rate, Error rate, Latency p95.
7. `k6 run load-test.js` → алерт `firing` в Prometheus, `alert_received` в логах сервиса.

## Структура проекта

```
.
├── main.py                     # приложение, health/ready, метрики, вебхук, middleware
├── config.py                   # настройки из окружения
├── logging_config.py           # structlog → JSON
├── metrics.py                  # Counter и Histogram
├── compose.yaml                # app, db, prometheus, grafana, alertmanager
├── Dockerfile
├── load-test.js                # сценарий k6
├── prometheus/
│   ├── prometheus.yml          # scrape-конфигурация и связь с Alertmanager
│   └── alert_rules.yml         # правила алертов
├── alertmanager/
│   └── alertmanager.yml        # маршрут на вебхук сервиса
└── grafana/
    ├── provisioning/
    │   ├── datasources/prometheus.yml
    │   └── dashboards/dashboards.yml
    └── dashboards/red.json     # RED-дашборд (3 панели)
```

## Безопасность

- `.env` не коммитится (`.gitignore`), в репозитории только `.env.example` с заглушками;
- секреты передаются через переменные окружения Compose;
- пароль PostgreSQL должен быть URL-безопасным, потому что он подставляется в `DATABASE_URL`;
- в логи не попадают заголовки, тела запросов и строка подключения к БД;
- Grafana доступна анонимно только на чтение (Viewer); административный пароль задаётся
  через `GRAFANA_ADMIN_PASSWORD`.

## Git

Работа велась в ветке `observability`, затем влита в `main` через merge-коммит.
