import asyncio
from pathlib import Path

import asyncpg
import pytest

from app.db import create_pool, get_setting, set_setting, transition
from app.migrate import LOCK_KEY, apply_migrations
from tests.db.conftest import DSN, MIGRATIONS


async def test_transition_only_from_expected_status(conn, story_id):     # story в 'collected'
    assert await transition(conn, "stories", story_id, "collected", "selected", score=8)
    assert not await transition(conn, "stories", story_id, "collected", "discarded")
    row = await conn.fetchrow("select status, score from stories where id=$1", story_id)
    assert row["status"] == "selected" and row["score"] == 8


async def test_transition_accepts_several_old_statuses(conn, story_id):
    assert await transition(conn, "stories", story_id, ("selected", "collected"), "discarded", reason="скучно")
    assert await conn.fetchval("select reason from stories where id=$1", story_id) == "скучно"


async def test_transition_sets_updated_at(conn, story_id):
    await conn.execute("update stories set updated_at = now() - interval '1 day' where id=$1", story_id)
    assert await transition(conn, "stories", story_id, "collected", "selected")
    assert await conn.fetchval("select updated_at = now() from stories where id=$1", story_id)


async def test_transition_rejects_unknown_table(conn):
    with pytest.raises(ValueError):
        await transition(conn, "users", 1, "a", "b")


@pytest.mark.parametrize("field", ["score = 1, title", "score; drop table stories", "Score", "status", "updated_at", ""])
async def test_transition_rejects_bad_field_names(conn, story_id, field):
    with pytest.raises(ValueError):
        await transition(conn, "stories", story_id, "collected", "selected", **{field: 1})


async def test_migrations_are_idempotent(conn):
    assert await apply_migrations(conn, Path("migrations")) == []
    assert await apply_migrations(conn, MIGRATIONS) == []


async def test_new_migrations_apply_each_in_own_transaction(conn, tmp_path):
    (tmp_path / "001_a.sql").write_text("create table t_a (x int);", encoding="utf-8")
    (tmp_path / "002_b.sql").write_text("create table t_b (x int);", encoding="utf-8")
    assert await apply_migrations(conn, tmp_path) == ["001_a.sql", "002_b.sql"]
    assert await apply_migrations(conn, tmp_path) == []

    (tmp_path / "003_bad.sql").write_text("create table t_c (x int); select 1/0;", encoding="utf-8")
    with pytest.raises(asyncpg.DivisionByZeroError):
        await apply_migrations(conn, tmp_path)
    assert await conn.fetchval("select to_regclass('t_c')") is None
    assert not await conn.fetchval("select 1 from schema_migrations where name='003_bad.sql'")
    assert await conn.fetchval("select to_regclass('t_b')") is not None


async def test_migrations_wait_for_advisory_lock(conn):
    other = await asyncpg.connect(DSN)
    try:
        await other.execute("select pg_advisory_lock($1)", LOCK_KEY)
        task = asyncio.create_task(apply_migrations(conn, MIGRATIONS))
        await asyncio.sleep(0.5)
        assert not task.done()                     # второй запуск ждёт, пока первый не отпустит замок
        await other.execute("select pg_advisory_unlock($1)", LOCK_KEY)
        assert await asyncio.wait_for(task, 10) == []
    finally:
        await other.close()
    assert not await conn.fetchval("select count(*) from pg_locks where locktype='advisory' and pid=pg_backend_pid()")


async def test_settings_roundtrip(conn):
    assert await get_setting(conn, "missing") is None
    assert await get_setting(conn, "missing", {"a": 0}) == {"a": 0}
    await set_setting(conn, "k", {"a": 1, "b": [1, "два"]})
    assert await get_setting(conn, "k") == {"a": 1, "b": [1, "два"]}
    await set_setting(conn, "k", "dry_run")
    assert await get_setting(conn, "k") == "dry_run"
    await set_setting(conn, "flag", False)
    assert await get_setting(conn, "flag", True) is False


async def test_create_pool(_schema):
    pool = await create_pool(DSN)
    try:
        assert await pool.fetchval("select 1") == 1
    finally:
        await pool.close()
