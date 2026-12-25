# PulseWatch

**PulseWatch** — сервис мониторинга доступности сайтов, HTTP API и серверов (TCP-порт по IP)
с публичной статус-страницей.
Пользователь регистрируется, добавляет «мониторы» (URL, метод, ожидаемый код ответа, ключевое
слово, интервал), а фоновый планировщик конкурентно проверяет их, сохраняет историю, открывает и
закрывает инциденты, считает uptime / среднее / p95 время ответа и отдаёт метрики в Prometheus.

> Итоговый проект магистерского курса «Разработка приложений на Python», тема №23:
> *полный жизненный цикл Python-приложения* — анализ задачи → архитектура → разработка →
> БД/API → тестирование → Docker → CI/CD.

| Документ | Что внутри |
|---|---|
| [docs/report.md](docs/report.md) | Теоретический материал: требования, архитектура, решения и их обоснование |
| [docs/experiment.md](docs/experiment.md) | Документированный эксперимент: sequential vs asyncio vs threads + находка профилирования |
| [docs/presentation.md](docs/presentation.md) | Сценарий презентации (12 слайдов, 7–10 минут) с заметками докладчика |
| [docs/PulseWatch_presentation.pptx](docs/PulseWatch_presentation.pptx) | Готовая презентация (генерируется `docs/build_presentation.py`) |
| [docs/defense.md](docs/defense.md) | Подготовка к защите: вопросы оппонента, ответы, альтернативы, ограничения, выводы |
| [docs/CONTRACT.md](docs/CONTRACT.md) | Внутренний контракт модулей (как проект делился на части при разработке) |

---

## Возможности

- **Мониторы**: GET / HEAD / POST, ожидаемый HTTP-код, поиск ключевого слова в теле ответа,
  индивидуальные интервал (10 с … 24 ч) и таймаут; публичные и приватные мониторы, пауза.
- **Проверка серверов по IP (TCP)**: тип монитора `tcp` с адресом `хост:порт` — например,
  `203.0.113.10:22` (SSH на VPS), `db.example.com:5432`, `[2001:db8::1]:22`. Сервер считается
  живым, если порт принял TCP-соединение; время ответа = время рукопожатия. Подходит для VPS без
  веб-сервера. ICMP-ping сознательно не используется: его часто режут хостеры/файрволы, а в Docker
  он требует прав `NET_RAW`.
- **Конкурентные проверки**: `asyncio` + `httpx.AsyncClient` с общим пулом соединений,
  ограничение параллелизма семафором (`PW_CHECKER_CONCURRENCY`, по умолчанию 50 — подобрано
  экспериментом), таймауты, повтор с экспоненциальной задержкой только при сетевых ошибках.
- **Инциденты**: переход `up → down` (и `pending → down`) открывает инцидент, `down → up` закрывает.
- **Статистика**: uptime, среднее и p95 время ответа за период (1–720 ч).
- **Публичная статус-страница** `/status` и `GET /api/status` с общим статусом
  `operational / degraded / outage / unknown`. Ровно **2 SQL-запроса** при любом числе мониторов
  (решение проблемы N+1).
- **Аутентификация**: регистрация, вход по OAuth2 password flow, JWT; пароли — PBKDF2-SHA256.
  Каждый пользователь видит только свои мониторы (чужой → `404`).
- **Наблюдаемость**: JSON-логи с `request_id` (заголовок `X-Request-ID`), метрики Prometheus
  на `/metrics` (метки — шаблоны роутов, без взрыва кардинальности), `/health` с проверкой БД.
- **Веб-интерфейс без сборки**: SPA-дашборд на чистом JS (график времени ответа на `<canvas>`,
  без внешних CDN), вывод только через `textContent` (защита от XSS).
- **Эксплуатация**: Docker (multi-stage, non-root, HEALTHCHECK), docker compose
  (PostgreSQL + API + отдельный воркер + демо-цель), GitHub Actions (ruff, mypy, pytest + coverage,
  сборка образа и smoke-тест).

## Скриншоты

Сняты с работающего приложения (`docs/screenshots/`).

**Дашборд** — карточки мониторов с цветными статусами, сводка, «проверить сейчас», пауза, удаление:

![Дашборд PulseWatch](docs/screenshots/dashboard.png)

**Карточка монитора** — uptime / среднее / p95 за 24 ч, график времени ответа (canvas),
инциденты и последние проверки:

![Карточка монитора](docs/screenshots/monitor_detail.png)

**Публичная статус-страница** — без авторизации, только публичные активные мониторы;
2 из 5 недоступны → общий статус «Частичный сбой» (`degraded`):

![Публичная статус-страница](docs/screenshots/status.png)

## Архитектура

```mermaid
flowchart LR
    user["Браузер<br/>дашборд / статус-страница"]
    prom["Prometheus"]
    targets["Проверяемые сайты и API"]

    subgraph apiproc["Процесс API (uvicorn + FastAPI)"]
        mw["ObservabilityMiddleware<br/>request-id · метрики · access-лог"]
        routes["api/routes<br/>auth · monitors · status"]
        services["services<br/>auth · monitor · stats"]
        repos["repositories<br/>SQL через SQLAlchemy 2.0"]
        mw --> routes --> services --> repos
    end

    subgraph workerproc["Процесс worker (python -m app.worker)"]
        sched["Scheduler<br/>тик каждые 5 с"]
        checker["checker<br/>httpx.AsyncClient + Semaphore"]
        sched --> checker
    end

    db[("PostgreSQL<br/>(SQLite локально)")]

    user -- "HTTP/JSON + JWT" --> mw
    prom -- "GET /metrics" --> mw
    repos --> db
    sched -- "asyncio.to_thread" --> db
    checker -- "HTTP-проверки" --> targets
```

Слои (упрощённая Clean Architecture): **api → services → repositories → models/db**; сбоку —
`schemas` (Pydantic DTO) и `core` (config, security, logging, metrics). Роуты не пишут SQL,
сервисы ничего не знают об HTTP (бросают доменные исключения, которые `app.main` переводит в
коды ответа). Подробно и с обоснованием — в [docs/report.md](docs/report.md).

Локально планировщик работает **внутри процесса API** (`PW_SCHEDULER_ENABLED=true`), в Docker —
**в отдельном процессе-воркере**, а у API планировщик выключен.

## Быстрый старт (Windows, PowerShell)

Нужен Python 3.11+.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
uvicorn app.main:app --reload
```

> Если PowerShell запрещает запуск `activate`, выполните в этой сессии
> `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.

Откройте:

- http://127.0.0.1:8000/ — дашборд (зарегистрируйтесь и добавьте монитор, например `https://example.com`);
- http://127.0.0.1:8000/status — публичная статус-страница;
- http://127.0.0.1:8000/docs — интерактивная документация API (Swagger UI);
- http://127.0.0.1:8000/metrics и http://127.0.0.1:8000/health.

По умолчанию используется SQLite-файл `pulsewatch.db` в текущем каталоге, таблицы создаются при
старте. Чтобы изменить настройки, скопируйте `.env.example` в `.env` (`Copy-Item .env.example .env`).

Linux/macOS: то же самое, но активация — `source .venv/bin/activate`.

## Быстрый старт (Docker)

```powershell
docker compose up --build
```

Поднимутся четыре сервиса: `db` (PostgreSQL 16), `api` (порт 8000), `worker` (фоновые проверки)
и `target` — демо-сайт внутри сети compose. Откройте http://localhost:8000/, зарегистрируйтесь и
добавьте монитор с URL **`http://target:8080/`** — через несколько секунд он станет зелёным.
Остановите цель (`docker compose stop target`) — монитор уйдёт в `down`, откроется инцидент,
статус-страница покажет сбой.

Один контейнер без PostgreSQL (SQLite в томе `/data`, планировщик внутри API):

```powershell
docker build -t pulsewatch .
docker run -p 8000:8000 -v pulsewatch-data:/data pulsewatch
```

> В production обязательно задайте свой `PW_JWT_SECRET` и пароль PostgreSQL (через `.env`).

## Конфигурация

Все настройки — переменные окружения с префиксом `PW_` (или файл `.env`), см. `app/core/config.py`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `PW_APP_NAME` | `PulseWatch` | Имя приложения (заголовок OpenAPI и UI, User-Agent ручной проверки) |
| `PW_ENVIRONMENT` | `dev` | Окружение: `dev` / `test` / `prod` (пишется в логи) |
| `PW_DEBUG` | `false` | Режим отладки FastAPI |
| `PW_DATABASE_URL` | `sqlite:///./pulsewatch.db` | URL БД SQLAlchemy; PostgreSQL: `postgresql+psycopg://user:pass@host:5432/db` |
| `PW_JWT_SECRET` | `change-me-in-production-please-32b` | Секрет подписи JWT (минимум 16 символов) — **сменить в production** |
| `PW_JWT_ALGORITHM` | `HS256` | Алгоритм подписи JWT |
| `PW_JWT_EXPIRE_MINUTES` | `1440` | Срок жизни токена, минуты (24 ч) |
| `PW_SCHEDULER_ENABLED` | `true` | Запускать планировщик внутри процесса API (`false`, если работает отдельный воркер) |
| `PW_SCHEDULER_TICK_SECONDS` | `5.0` | Как часто планировщик ищет «созревшие» мониторы |
| `PW_CHECKER_CONCURRENCY` | `50` | Максимум одновременных HTTP-проверок (и размер пула соединений) |
| `PW_DEFAULT_TIMEOUT_SECONDS` | `10.0` | Таймаут HTTP-клиента по умолчанию (у каждого монитора ещё свой `timeout_seconds`) |
| `PW_RETRY_ATTEMPTS` | `2` | Число повторов при сетевой ошибке / таймауте |
| `PW_RETRY_BACKOFF_SECONDS` | `0.5` | Базовая задержка повтора: перед повтором *n* ждём `backoff · 2ⁿ` |
| `PW_HISTORY_RETENTION_DAYS` | `30` | Сколько дней хранить историю проверок и закрытые инциденты |
| `PW_LOG_LEVEL` | `INFO` | Уровень логирования |
| `PW_LOG_JSON` | `true` | JSON-логи (`false` — человекочитаемый формат для разработки) |

Только для `docker-compose.yml`: `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`
(по умолчанию `pulsewatch`) и `PW_PORT` (внешний порт API, `8000`).

## API

Полная схема — `/docs` (Swagger) и `/openapi.json`.

| Метод | Путь | Описание | Auth |
|---|---|---|---|
| POST | `/api/auth/register` | Регистрация → `201 UserOut`; `409`, если email занят | — |
| POST | `/api/auth/login` | Форма OAuth2 (`username` = email, `password`) → `Token`; `401` | — |
| GET | `/api/auth/me` | Профиль текущего пользователя | Bearer |
| GET | `/api/monitors` | Список своих мониторов | Bearer |
| POST | `/api/monitors` | Создать монитор → `201 MonitorOut` | Bearer |
| GET | `/api/monitors/{monitor_id}` | Монитор / `404` | Bearer |
| PATCH | `/api/monitors/{monitor_id}` | Частичное обновление | Bearer |
| DELETE | `/api/monitors/{monitor_id}` | Удалить вместе с историей → `204` | Bearer |
| POST | `/api/monitors/{monitor_id}/check-now` | Проверить немедленно → `CheckResultOut` | Bearer |
| GET | `/api/monitors/{monitor_id}/checks?limit=100` | История проверок, новые первыми (`limit` ≤ 1000) | Bearer |
| GET | `/api/monitors/{monitor_id}/stats?hours=24` | Uptime, avg, p95 за период (1–720 ч) | Bearer |
| GET | `/api/monitors/{monitor_id}/incidents` | Инциденты, новые первыми | Bearer |
| GET | `/api/status` | Публичный статус (только `is_public` и `is_active` мониторы) | — |
| GET | `/health` | `{"status":"ok","db":"ok","version":...}`; `503`, если БД недоступна | — |
| GET | `/metrics` | Метрики Prometheus (text format 0.0.4) | — |
| GET | `/`, `/status` | HTML: дашборд и публичная статус-страница | — |

Поле `check_type` монитора: `http` (по умолчанию, `url` — полный URL) или `tcp` (`url` — `хост:порт`,
префикс `tcp://` допускается). Голый IP с типом `http` отклоняется с `422` и подсказкой выбрать TCP.
Поля `method`, `expected_status`, `keyword` для TCP игнорируются.

```json
{"name": "Мой VPS", "check_type": "tcp", "url": "203.0.113.10:22", "interval_seconds": 60}
```

Пример (PowerShell):

```powershell
$base = "http://127.0.0.1:8000"
Invoke-RestMethod "$base/api/auth/register" -Method Post -ContentType "application/json" `
  -Body '{"email":"demo@example.com","password":"demo-password"}'
$tok = (Invoke-RestMethod "$base/api/auth/login" -Method Post `
  -Body @{username="demo@example.com"; password="demo-password"}).access_token
Invoke-RestMethod "$base/api/monitors" -Method Post -ContentType "application/json" `
  -Headers @{Authorization="Bearer $tok"} `
  -Body '{"name":"Example","url":"https://example.com","interval_seconds":30}'
Invoke-RestMethod "$base/api/status"
```

## Тесты и качество кода

```powershell
pytest                                             # все тесты
pytest --cov=app --cov-report=term-missing         # с покрытием
pytest --cov=app --cov-fail-under=80               # как в CI: порог покрытия 80%
ruff check .                                       # линтер
mypy app                                           # статическая типизация
```

Стратегия: unit-тесты чистой логики (хеширование паролей, JWT, перцентиль, общий статус,
переходы инцидентов, повторы в checker) и интеграционные тесты API через `TestClient` с
изолированной БД на каждый тест (`create_app(settings)`); внешние HTTP-запросы подменяются
`httpx.MockTransport` — тесты не ходят в сеть. Отдельный регрессионный тест считает SQL-запросы
`/api/status` и падает, если вернулась проблема N+1.

**Текущее состояние:** 266 тестов проходят примерно за 22 с, покрытие кода — **99%**
(в CI задан порог 80%), реальных сетевых запросов — 0.

## Эксперимент (бенчмарк checker)

```powershell
python scripts/benchmark_checker.py                 # полный прогон: N = 10, 50, 100, 200; 3 повтора
python scripts/benchmark_checker.py --quick         # быстрый прогон (N = 10, 30; 1 повтор)
python scripts/benchmark_checker.py --sizes 10 100 --repeats 5
python scripts/benchmark_checker.py --from-csv docs/experiment/results.csv   # перерисовать график
```

Результаты — `docs/experiment/results.csv` и `docs/experiment/benchmark.png`. Главное:
проверка 200 целей последовательно — **35.2 с**, `asyncio` (50 одновременных) — **0.86 с (×41)**,
пул из 100 потоков — 0.72 с. Профилирование нашло неочевидное узкое место в стеке
`httpx/httpcore` (неудачный `import sniffio` на каждое создание блокировки) — после исправления
asyncio-50 на 200 целях ускорился с 3.13 до 0.86 с. Подробности: [docs/experiment.md](docs/experiment.md).

![Результаты эксперимента](docs/experiment/benchmark.png)

## Презентация

```powershell
python -P docs/build_presentation.py
```

Скрипт строит `docs/PulseWatch_presentation.pptx` из [docs/presentation.md](docs/presentation.md)
(слайды и заметки докладчика берутся из одного источника). Нужен пакет `python-pptx`
(`pip install python-pptx`); флаг `-P` не добавляет текущий каталог в `sys.path`.

## Структура проекта

```text
.
├── app/
│   ├── main.py                 # create_app(): lifespan, middleware, обработчики ошибок, роутеры
│   ├── worker.py               # отдельный процесс проверок, graceful shutdown (SIGINT/SIGTERM)
│   ├── core/
│   │   ├── config.py           # Settings (pydantic-settings, префикс PW_)
│   │   ├── logging.py          # JSON-логи, request_id в contextvar
│   │   ├── metrics.py          # реестр метрик в формате Prometheus (без зависимостей)
│   │   └── security.py         # PBKDF2-SHA256, JWT
│   ├── db/session.py           # engine, sessionmaker, init_db
│   ├── models/__init__.py      # ORM: User, Monitor, CheckResult, Incident
│   ├── schemas/__init__.py     # Pydantic DTO запросов/ответов
│   ├── repositories/           # доступ к данным: users, monitors, system
│   ├── services/
│   │   ├── checker.py          # одна HTTP-проверка: таймаут, retry с backoff, keyword
│   │   ├── scheduler.py        # тик: выборка → конкурентные проверки → запись, инциденты
│   │   ├── stats.py            # uptime/avg/p95, статус-страница (GROUP BY, без N+1)
│   │   ├── auth_service.py     # регистрация, аутентификация
│   │   ├── monitor_service.py  # CRUD мониторов пользователя
│   │   └── errors.py           # доменные исключения
│   ├── api/
│   │   ├── deps.py             # зависимости: настройки, сессия, HTTP-клиент, текущий пользователь
│   │   ├── middleware.py       # X-Request-ID, HTTP-метрики, access-лог (чистый ASGI)
│   │   └── routes/             # auth.py, monitors.py, status.py
│   └── web/                    # templates/ (index.html, status.html) и static/ (js, css)
├── tests/                      # pytest: unit + интеграционные
├── scripts/benchmark_checker.py
├── docs/                       # отчёт, эксперимент, презентация, защита
│   ├── experiment/             # results*.csv, benchmark*.png
│   └── screenshots/            # dashboard.png, monitor_detail.png, status.png
├── Dockerfile                  # multi-stage, non-root, HEALTHCHECK
├── docker-compose.yml          # db + api + worker + target
├── .github/workflows/ci.yml    # lint, typecheck, test (3.11/3.12), docker
├── .env.example
└── pyproject.toml
```

## Технологии

Python 3.11 · FastAPI · Pydantic v2 / pydantic-settings · SQLAlchemy 2.0 · SQLite / PostgreSQL
(psycopg 3) · httpx · PyJWT · Jinja2 · uvicorn · pytest / pytest-asyncio / pytest-cov · ruff ·
mypy · Docker / Docker Compose · GitHub Actions · matplotlib (графики эксперимента).
# PythonProject
