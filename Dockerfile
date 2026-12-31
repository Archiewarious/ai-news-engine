# Две цели: base — зависимости строго по хешам; prod (последняя, по умолчанию) — без тестов и без pytest.
#   docker compose build — боевой образ
# Тесты на сервере не запускаются: их гоняет GitHub Actions (.github/workflows/tests.yml) со своим Postgres.
# Код копируется в prod после установки зависимостей: правка кода не переустанавливает их из-за кэша слоёв.
FROM python:3.12-slim AS base

# HOME в /tmp: корень контейнера только на чтение (compose.yaml), писать можно лишь в tmpfs и ./logs.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp

WORKDIR /srv
# Шрифт с кириллицей для фирменной обложки (app/cover.py): в slim-образе шрифтов нет.
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
# --require-hashes: ставится ровно то, что закреплено (uv pip compile --generate-hashes).
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
# Процессы — не root.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app


FROM base AS prod
COPY app ./app
COPY migrations ./migrations
COPY topics ./topics
COPY prompts ./prompts
COPY brand ./brand
# Команду каждому сервису (migrate, worker, bot) задаёт compose.yaml.
USER app
