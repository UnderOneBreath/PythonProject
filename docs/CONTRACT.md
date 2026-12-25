# Контракт модулей PulseWatch (внутренний документ разработки)

Уже готово (не менять без необходимости): `app/core/config.py`, `app/db/session.py`,
`app/models/__init__.py`, `app/schemas/__init__.py`, `pyproject.toml`.
Пустые `__init__.py` в `app/services`, `app/api`, `app/api/routes`, `app/repositories`, `tests` уже созданы.

Окружение: `.venv` в корне (Windows: `.venv/Scripts/python`). Python 3.11.

## Слои (Clean Architecture, упрощённо)
```
api (FastAPI routes, deps)  →  services (бизнес-логика)  →  repositories (SQL через SQLAlchemy)  →  models/db
              ↘ schemas (Pydantic DTO)            core (config, security, logging, metrics)
```
Роуты не пишут SQL напрямую — только через services/repositories.

## core
- `app/core/logging.py`: `setup_logging(level: str = "INFO", json_format: bool = True) -> None`,
  `get_logger(name: str) -> logging.Logger`. JSON-формат: ts, level, logger, msg + extra-поля.
  `bind_request_id` / contextvar `request_id_var` — id запроса попадает во все логи.
- `app/core/metrics.py`: собственная лёгкая реализация Prometheus text format (без зависимостей).
  Синглтон `metrics: MetricsRegistry` с методами
  `inc(name: str, labels: dict[str,str] | None = None, value: float = 1.0)`,
  `observe(name: str, value: float, labels: dict[str,str] | None = None)` (гистограмма с бакетами),
  `set_gauge(name: str, value: float, labels: dict[str,str] | None = None)`,
  `render() -> str`, `reset() -> None` (для тестов). Потокобезопасно (threading.Lock).
  Имена: `pulsewatch_http_requests_total{method,path,status}`,
  `pulsewatch_http_request_duration_seconds{method,path}`,
  `pulsewatch_checks_total{result="up"|"down"}`, `pulsewatch_check_duration_seconds`,
  `pulsewatch_monitors_down` (gauge).
- `app/core/security.py`: `hash_password(p) -> str`, `verify_password(p, h) -> bool`
  (hashlib.pbkdf2_hmac sha256, соль, 200_000 итераций, `hmac.compare_digest`),
  `create_access_token(subject: str, settings) -> str`, `decode_access_token(token, settings) -> str` (raises `InvalidTokenError`).

## services (проверки — модуль «checker»)
- `app/services/checker.py`:
  ```python
  @dataclass(frozen=True)
  class CheckTarget: url: str; method: str = "GET"; expected_status: int = 200;
                     keyword: str | None = None; timeout_seconds: float = 10.0
  @dataclass(frozen=True)
  class CheckOutcome: is_up: bool; status_code: int | None; response_ms: float | None; error: str | None
  async def check_target(client: httpx.AsyncClient, target: CheckTarget,
                         retry_attempts: int = 2, backoff_seconds: float = 0.5) -> CheckOutcome
  ```
  Retry с экспоненциальным backoff только на сетевых ошибках/таймаутах (не на «неверном коде»).
  Не бросает исключений наружу — всегда возвращает CheckOutcome.
- `app/services/scheduler.py`:
  ```python
  async def perform_check(session: Session, monitor: Monitor, client: httpx.AsyncClient,
                          settings: Settings) -> CheckResult
  ```
  выполняет проверку, сохраняет CheckResult, обновляет `monitor.last_*`, открывает/закрывает Incident
  (переход up→down открывает, down→up закрывает; pending→down тоже открывает), пишет метрики и лог.
  ```python
  class Scheduler:
      def __init__(self, session_factory: Callable[[], Session], settings: Settings,
                   client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None
      async def run_once(self) -> int      # проверить все активные «созревшие» мониторы, вернуть их число
      async def start(self) -> None        # фоновая asyncio-задача: run_once каждые tick секунд
      async def stop(self) -> None
  ```
  «Созревший» = is_active и (last_checked_at is None или now - last_checked_at >= interval_seconds).
  Конкурентность через `asyncio.Semaphore(settings.checker_concurrency)`; HTTP-проверки идут
  параллельно, запись в БД — после (одна сессия, один commit на тик). Также очистка истории старше
  `history_retention_days` (не чаще раза в час).
- `app/worker.py`: отдельный процесс `python -m app.worker` — init_db + Scheduler + graceful shutdown (SIGINT/SIGTERM).

## services (бизнес-логика API)
- `app/repositories/users.py`, `app/repositories/monitors.py`: функции/классы-репозитории над Session.
- `app/services/auth_service.py`: register (409 при дубликате email → `EmailAlreadyExists`), authenticate.
- `app/services/monitor_service.py`: CRUD мониторов текущего пользователя (чужой монитор → `MonitorNotFound` → 404).
- `app/services/stats.py`:
  `compute_stats(session, monitor_id, hours=24) -> MonitorStats`,
  `uptime_for_monitors(session, monitor_ids, hours=24) -> dict[int, float | None]` — ОДИН сгруппированный
  запрос (GROUP BY) — демонстрация решения проблемы N+1.
  p95 считать в Python по выборке response_ms за период.

## api
`app/main.py`: `create_app(settings: Settings | None = None) -> FastAPI`, модульный `app = create_app()`.
Lifespan: setup_logging → init_db → если `settings.scheduler_enabled`: Scheduler.start(); на выходе stop().
Middleware: request-id (заголовок `X-Request-ID`), HTTP-метрики, access-лог. Путь в метриках — шаблон роута
(`/api/monitors/{monitor_id}`), а не реальный URL (иначе взрыв кардинальности).
Глобальный обработчик неожиданных исключений → 500 JSON `{"detail": "Internal server error", "request_id": ...}`.

Эндпоинты:
| Метод | Путь | Описание | Auth |
|---|---|---|---|
| POST | /api/auth/register | UserCreate → 201 UserOut; 409 если email занят | — |
| POST | /api/auth/login | OAuth2PasswordRequestForm (username=email) → Token; 401 | — |
| GET | /api/auth/me | UserOut | Bearer |
| GET | /api/monitors | list[MonitorOut] своих | Bearer |
| POST | /api/monitors | MonitorCreate → 201 MonitorOut | Bearer |
| GET | /api/monitors/{monitor_id} | MonitorOut / 404 | Bearer |
| PATCH | /api/monitors/{monitor_id} | MonitorUpdate → MonitorOut | Bearer |
| DELETE | /api/monitors/{monitor_id} | 204 | Bearer |
| POST | /api/monitors/{monitor_id}/check-now | немедленная проверка → CheckResultOut | Bearer |
| GET | /api/monitors/{monitor_id}/checks?limit=100 | list[CheckResultOut], новые первыми, limit ≤ 1000 | Bearer |
| GET | /api/monitors/{monitor_id}/stats?hours=24 | MonitorStats (1 ≤ hours ≤ 720) | Bearer |
| GET | /api/monitors/{monitor_id}/incidents | list[IncidentOut], новые первыми | Bearer |
| GET | /api/status | StatusPage (только is_public и is_active мониторы всех пользователей) | — |
| GET | /health | `{"status":"ok","db":"ok","version":...}`; 503 если БД недоступна | — |
| GET | /metrics | Prometheus text/plain | — |
| GET | / | HTML-дашборд (templates/index.html) | — |
| GET | /status | HTML публичная статус-страница (templates/status.html) | — |

overall в StatusPage: нет мониторов или все pending → "unknown"; все up → "operational";
все down → "outage"; иначе (есть down) → "degraded".

Зависимость `get_settings_dep` и `get_current_user` в `app/api/deps.py`. Для тестов настройки и сессия
подменяются через `app.dependency_overrides` и/или аргумент `create_app(settings)`.
Важно: `create_app(settings)` должен использовать engine/sessionmaker для `settings.database_url`
(хранить в `app.state.engine`, `app.state.session_factory`), а `get_session` в deps — брать фабрику из
`request.app.state.session_factory`. Так тесты получают изолированную БД.

## web (UI)
`app/web/templates/index.html` — SPA-дашборд на чистом JS (без сборки): вход/регистрация (JWT в
localStorage), список мониторов с цветными статусами, форма добавления, кнопки «проверить сейчас»/удалить,
карточка монитора с графиком времени ответа (canvas, без внешних CDN), uptime, инциденты; автообновление 10 с.
`app/web/templates/status.html` — публичная статус-страница (GET /api/status), автообновление.
`app/web/static/` — css/js при необходимости (монтируется на `/static`).

## infra
`Dockerfile` (multi-stage, non-root), `docker-compose.yml` (postgres + api + worker, volume для данных,
healthchecks, `PW_SCHEDULER_ENABLED=false` у api, worker отдельно), `.github/workflows/ci.yml`
(ruff, mypy, pytest --cov, docker build), `.env.example`, `.gitignore`, `.dockerignore`.
