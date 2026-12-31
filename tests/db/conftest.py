"""Тесты с базой: TEST_DATABASE_URL (в compose — ai_news_engine_test).

Раз за сессию: база создаётся, если её нет, схема public пересоздаётся, применяются миграции.
Каждый тест — в своей транзакции, которая откатывается. Без TEST_DATABASE_URL тесты пропускаются; при REQUIRE_DB=1
(так в CI) — падают: пропуск тестов с базой не должен выглядеть зелёным прогоном.
"""
import asyncio
import os
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from app.migrate import apply_migrations

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
DSN = os.environ.get("TEST_DATABASE_URL", "").strip()


def test_db_name(dsn: str) -> str:
    """Имя базы из строки подключения; не *_test — отказ: схема public будет удалена."""
    name = urlsplit(dsn).path.lstrip("/")
    if not re.fullmatch(r"[a-z0-9_]+_test", name):
        raise RuntimeError(f"TEST_DATABASE_URL указывает на базу {name!r}: тесты работают только с базой *_test")
    return name


test_db_name.__test__ = False   # не тест, хоть и начинается с test_


async def _prepare(dsn: str) -> None:
    name = test_db_name(dsn)
    admin = await asyncpg.connect(urlunsplit(urlsplit(dsn)._replace(path="/postgres")))
    try:
        if not await admin.fetchval("select 1 from pg_database where datname = $1", name):
            await admin.execute(f'CREATE DATABASE "{name}"')   # имя проверено регуляркой выше
    finally:
        await admin.close()

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public")
        await apply_migrations(conn, MIGRATIONS)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def _schema():
    if not DSN:
        if os.environ.get("REQUIRE_DB", "").strip() == "1":
            pytest.fail("REQUIRE_DB=1, а TEST_DATABASE_URL не задан — тесты с базой не запустить")
        pytest.skip("TEST_DATABASE_URL не задан — тесты с базой пропущены")
    # Своим циклом событий: соединение подготовки не переживает его, а тестам каждому — своё соединение.
    asyncio.run(_prepare(DSN))


@pytest.fixture
async def conn(_schema):
    c = await asyncpg.connect(DSN)
    tr = c.transaction()
    await tr.start()
    try:
        yield c
    finally:
        await tr.rollback()
        await c.close()


async def insert_raw(conn, source_id: int, key: str, *, url: str | None = None, title: str = "Заголовок") -> int:
    url = url or f"https://example.com/{key}"
    return await conn.fetchval(
        "insert into raw_items (source_id, external_key, url, url_canonical, title) values ($1, $2, $3, $3, $4)"
        " returning id", source_id, key, url, title)


@pytest.fixture
async def topic_id(conn):
    return await conn.fetchval("insert into topics (slug, name) values ('demo', 'Demo') returning id")


@pytest.fixture
async def source_id(conn, topic_id):
    return await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, entity, poll_minutes)"
        " values ($1, 'rss', 'https://example.com/feed', 'Example', 'official', 'chef', 30) returning id", topic_id)


@pytest.fixture
async def channel_id(conn, topic_id):
    return await conn.fetchval(
        "insert into channels (topic_id, lang, platform, external_id, timezone, slots, quiet_from, quiet_to,"
        " max_per_day, max_loud_per_day, max_silent_per_day)"
        " values ($1, 'uk', 'telegram', '-100', 'Europe/Kyiv', '{09:00,19:00}', '23:00', '08:00', 5, 2, 2)"
        " returning id", topic_id)


@pytest.fixture
async def story_id(conn, topic_id):
    return await conn.fetchval(
        "insert into stories (topic_id, status, title) values ($1, 'collected', 'История') returning id", topic_id)


@pytest.fixture
async def draft_id(conn, story_id):
    return await conn.fetchval("insert into drafts (story_id, lang) values ($1, 'uk') returning id", story_id)
