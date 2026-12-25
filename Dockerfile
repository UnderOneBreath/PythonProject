# syntax=docker/dockerfile:1
# ---------- Stage 1: сборка зависимостей в изолированный venv ----------
FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Только метаданные проекта — слой с зависимостями кешируется, пока не меняется pyproject.toml.
# Пакет ставится с пустой заглушкой app/ и затем удаляется: в venv остаются лишь зависимости,
# а код приложения (вместе с шаблонами и статикой) копируется в runtime-образ отдельно.
COPY pyproject.toml README.md* ./
RUN test -f README.md || echo "# PulseWatch" > README.md \
    && mkdir -p app && touch app/__init__.py \
    && pip install --upgrade pip \
    && pip install ".[postgres]" \
    && pip uninstall -y pulsewatch

# ---------- Stage 2: минимальный runtime-образ ----------
FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.title="PulseWatch" \
      org.opencontainers.image.description="Сервис мониторинга доступности сайтов и API"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PW_ENVIRONMENT=prod \
    PW_DATABASE_URL=sqlite:////data/pulsewatch.db

# Непривилегированный пользователь; /data — единственный каталог с правом записи
# (SQLite по умолчанию при `docker run` без PostgreSQL)
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data && chown app:app /data
VOLUME ["/data"]

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
# Код приложения импортируется из рабочего каталога (/app/app), включая templates/ и static/.
# Владелец — root: процесс от пользователя app не может модифицировать собственный код.
COPY app ./app

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
