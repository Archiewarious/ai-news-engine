import json
from datetime import time

from app.passport import deactivate_missing_topics, load_passport, sync_passport
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic


async def test_sync_creates_topic_channels_and_sources(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    tid = await sync_passport(conn, p)
    topic = await conn.fetchrow("select slug, name, passport, passport_hash from topics where id=$1", tid)
    assert (topic["slug"], topic["name"], topic["passport_hash"]) == ("demo", "Demo", p.hash)
    assert set(json.loads(topic["passport"])["post_types"]) == {"recipe", "howto"}

    rows = await conn.fetch("select * from channels where topic_id=$1 order by lang, platform", tid)
    assert [(r["lang"], r["platform"]) for r in rows] == [("en", "telegram"), ("uk", "telegram"), ("uk", "threads")]
    en, uk, _ = rows
    assert en["slots"] == [time(12)] and en["timezone"] == "America/New_York"
    assert uk["slots"] == [time(9), time(19)] and (uk["quiet_from"], uk["quiet_to"]) == (time(23), time(8))
    assert (uk["max_per_day"], uk["max_loud_per_day"], uk["max_silent_per_day"]) == (5, 1, 2)
    assert (uk["external_id"], uk["username"], uk["bot_key"], uk["active"]) == \
        ("-1001", "demo_uk", "TELEGRAM_BOT_TOKEN", True)
    assert json.loads(uk["autopilot"]) == {"howto": True}       # новый канал — moderation.autopilot_default

    src = await conn.fetch("select * from sources where topic_id=$1 order by id", tid)
    assert [(s["kind"], s["trust"], s["entity"], s["must_not_miss"], s["fast"], s["active"]) for s in src] == \
        [("rss", "official", "chef", True, True, True), ("html_list", "idea", "other", False, False, True)]
    assert src[1]["post_type_hint"] == "howto" and json.loads(src[1]["config"]) == {"item": "a.topic"}


async def test_sync_creates_channels_and_keeps_runtime_fields(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS); tid = await sync_passport(conn, p)
    await conn.execute("update channels set autopilot='{\"recipe\": true}', paused=true where topic_id=$1", tid)
    await sync_passport(conn, p)
    row = await conn.fetchrow("select autopilot, paused from channels where topic_id=$1 and lang='uk' and platform='telegram'", tid)
    assert json.loads(row["autopilot"]) == {"recipe": True} and row["paused"] is True


async def test_sync_updates_changed_fields_and_is_idempotent(conn, tmp_path):
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path), DEFAULTS))
    await conn.execute("update sources set etag='e1', fail_count=2 where topic_id=$1", tid)
    text = DEMO_YAML.replace("poll_minutes: 30", "poll_minutes: 45").replace('slots: ["12:00"]', 'slots: ["13:00"]')
    p2 = load_passport(write_topic(tmp_path / "v2", text), DEFAULTS)
    assert await sync_passport(conn, p2) == tid
    src = await conn.fetchrow("select poll_minutes, etag, fail_count from sources where topic_id=$1 and kind='rss'", tid)
    assert (src["poll_minutes"], src["etag"], src["fail_count"]) == (45, "e1", 2)   # состояние опроса не трогается
    assert await conn.fetchval(
        "select slots from channels where topic_id=$1 and lang='en'", tid) == [time(13)]
    assert await conn.fetchval("select count(*) from sources where topic_id=$1", tid) == 2
    assert await conn.fetchval("select count(*) from channels where topic_id=$1", tid) == 3


async def test_sync_deactivates_removed_source(conn, tmp_path):
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path), DEFAULTS))
    head, _, _ = DEMO_YAML.partition("  - {kind: html_list")
    p2 = load_passport(write_topic(tmp_path / "v2", head), DEFAULTS)
    await sync_passport(conn, p2)
    rows = await conn.fetch("select kind, active from sources where topic_id=$1 order by id", tid)
    assert [(r["kind"], r["active"]) for r in rows] == [("rss", True), ("html_list", False)]
    p3 = load_passport(write_topic(tmp_path / "v3"), DEFAULTS)                # источник вернулся в паспорт
    await sync_passport(conn, p3)
    assert await conn.fetchval("select active from sources where topic_id=$1 and kind='html_list'", tid) is True


async def test_sync_keeps_switched_off_source_inactive(conn, tmp_path):
    """active: false в паспорте — строка источника остаётся, но не опрашивается; вернули — снова опрашивается."""
    off = DEMO_YAML.replace("kind: html_list,", "kind: html_list, active: false,")
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path, off), DEFAULTS))
    rows = await conn.fetch("select kind, active from sources where topic_id=$1 order by id", tid)
    assert [(r["kind"], r["active"]) for r in rows] == [("rss", True), ("html_list", False)]
    await sync_passport(conn, load_passport(write_topic(tmp_path / "v2"), DEFAULTS))
    assert await conn.fetchval("select active from sources where topic_id=$1 and kind='html_list'", tid) is True


async def test_sync_deactivates_removed_channel(conn, tmp_path):
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path), DEFAULTS))
    text = DEMO_YAML.replace('  - {lang: uk, platform: threads, external_id: "1001"}\n', "")
    await sync_passport(conn, load_passport(write_topic(tmp_path / "v2", text), DEFAULTS))
    assert await conn.fetchval(
        "select active from channels where topic_id=$1 and platform='threads'", tid) is False
    assert await conn.fetchval(
        "select active from channels where topic_id=$1 and lang='uk' and platform='telegram'", tid) is True


async def test_inactive_channel_without_id_is_stored_inactive(conn, tmp_path):
    text = DEMO_YAML.replace('external_id: "-1002", username: demo_en', "external_id: null, active: false")
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path, text), DEFAULTS))
    row = await conn.fetchrow("select external_id, username, active from channels where topic_id=$1 and lang='en'", tid)
    assert (row["external_id"], row["username"], row["active"]) == (None, None, False)


async def test_sync_does_not_rewrite_unchanged_rows(conn, tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    tid = await sync_passport(conn, p)
    for table in ("topics", "channels", "sources"):
        col = "id" if table == "topics" else "topic_id"
        await conn.execute(f"update {table} set updated_at = '2000-01-01' where {col} = $1", tid)
    assert await sync_passport(conn, p) == tid
    for table in ("topics", "channels", "sources"):
        col = "id" if table == "topics" else "topic_id"
        assert await conn.fetchval(
            f"select count(*) from {table} where {col} = $1 and updated_at > '2000-01-01'", tid) == 0, table
    text = DEMO_YAML.replace("poll_minutes: 30", "poll_minutes: 45")
    await sync_passport(conn, load_passport(write_topic(tmp_path / "v2", text), DEFAULTS))
    assert await conn.fetchval(
        "select count(*) from sources where topic_id = $1 and updated_at > '2000-01-01'", tid) == 1
    assert await conn.fetchval(
        "select count(*) from channels where topic_id = $1 and updated_at > '2000-01-01'", tid) == 0


async def test_reactivated_source_starts_with_baseline(conn, tmp_path):
    tid = await sync_passport(conn, load_passport(write_topic(tmp_path), DEFAULTS))
    await conn.execute("update sources set last_ok_at = now() where topic_id = $1", tid)
    head, _, _ = DEMO_YAML.partition("  - {kind: html_list")
    await sync_passport(conn, load_passport(write_topic(tmp_path / "v2", head), DEFAULTS))
    await sync_passport(conn, load_passport(write_topic(tmp_path / "v3"), DEFAULTS))
    rows = await conn.fetch("select kind, active, last_ok_at from sources where topic_id = $1 order by id", tid)
    assert [(r["kind"], r["active"], r["last_ok_at"] is None) for r in rows] == \
        [("rss", True, False), ("html_list", True, True)]     # вернувшийся источник — опрос с базовой линии


async def test_deactivate_missing_topics(conn, tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    tid = await sync_passport(conn, p)
    assert await deactivate_missing_topics(conn, ["demo"]) == 0
    assert await deactivate_missing_topics(conn, ["other"]) == 5           # 3 канала + 2 источника
    assert await conn.fetchval("select count(*) from channels where topic_id = $1 and active", tid) == 0
    assert await conn.fetchval("select count(*) from sources where topic_id = $1 and active", tid) == 0
    assert await deactivate_missing_topics(conn, []) == 0
    await sync_passport(conn, p)                                           # тема вернулась
    assert await conn.fetchval("select count(*) from channels where topic_id = $1 and active", tid) == 3
    assert await conn.fetchval("select count(*) from sources where topic_id = $1 and active", tid) == 2
