import asyncpg
import pytest

from tests.db.conftest import insert_raw, test_db_name

# Полные списки статусов.
STATUSES = {
    "stories": ["collected", "selected", "written", "checked", "approved", "published",
                "discarded", "duplicate", "rejected", "expired", "failed"],
    "drafts": ["pending", "written", "passed", "dropped", "approved", "rejected"],
    "publications": ["planned", "sending", "sent", "failed", "expired", "unknown"],
    "raw_items": ["new", "skipped", "clustered"],
    "llm_jobs": ["queued", "submitted", "done", "error"],
}


async def insert_pub(conn, draft_id, channel_id):
    return await conn.fetchval(
        "insert into publications (draft_id, channel_id, planned_at, loud) values ($1, $2, now(), true) returning id",
        draft_id, channel_id)


async def insert_job(conn):
    return await conn.fetchval(
        "insert into llm_jobs (kind, model, mode, deadline_at) values ('select', 'm', 'batch', now()) returning id")


async def test_all_tables_exist(conn):
    names = {r["tablename"] for r in await conn.fetch("select tablename from pg_tables where schemaname='public'")}
    assert {"topics", "channels", "platform_tokens", "sources", "page_snapshots", "raw_items", "stories",
            "drafts", "publications", "llm_jobs", "feedback", "style_rules", "post_metrics",
            "channel_daily", "member_events", "settings", "schema_migrations"} <= names


async def test_topic_fields_exist(conn):
    cols = {(r["table_name"], r["column_name"]) for r in await conn.fetch(
        "select table_name, column_name from information_schema.columns where table_schema='public'")}
    assert {("sources", "must_not_miss"), ("channels", "paused"), ("channels", "autopilot")} <= cols


async def test_raw_item_unique_per_source(conn, source_id):
    await insert_raw(conn, source_id, "k1")
    with pytest.raises(asyncpg.UniqueViolationError):
        await insert_raw(conn, source_id, "k1")


async def test_publication_unique_per_draft_and_channel(conn, draft_id, channel_id):
    await insert_pub(conn, draft_id, channel_id)
    with pytest.raises(asyncpg.UniqueViolationError):
        await insert_pub(conn, draft_id, channel_id)


async def test_must_not_miss_defaults_false(conn, source_id):
    assert await conn.fetchval("select must_not_miss from sources where id=$1", source_id) is False


async def test_channel_runtime_fields_default(conn, channel_id):
    row = await conn.fetchrow("select paused, active, autopilot from channels where id=$1", channel_id)
    assert row["paused"] is False and row["active"] is True and row["autopilot"] == "{}"


async def test_new_rows_get_initial_status(conn, source_id, draft_id, channel_id):
    raw = await insert_raw(conn, source_id, "k1")
    assert await conn.fetchval("select status from raw_items where id=$1", raw) == "new"
    assert await conn.fetchval("select status from drafts where id=$1", draft_id) == "pending"
    pub = await insert_pub(conn, draft_id, channel_id)
    assert await conn.fetchval("select status from publications where id=$1", pub) == "planned"
    assert await conn.fetchval("select status from llm_jobs where id=$1", await insert_job(conn)) == "queued"


async def row_ids(conn, source_id, story_id, draft_id, channel_id):
    return {"stories": story_id, "drafts": draft_id, "raw_items": await insert_raw(conn, source_id, "k1"),
            "publications": await insert_pub(conn, draft_id, channel_id), "llm_jobs": await insert_job(conn)}


@pytest.mark.parametrize("table", sorted(STATUSES))
async def test_status_check_accepts_design_statuses(conn, table, source_id, story_id, draft_id, channel_id):
    row_id = (await row_ids(conn, source_id, story_id, draft_id, channel_id))[table]
    for status in STATUSES[table]:
        await conn.execute(f"update {table} set status=$2 where id=$1", row_id, status)


@pytest.mark.parametrize("table", sorted(STATUSES))
async def test_status_check_rejects_garbage(conn, table, source_id, story_id, draft_id, channel_id):
    row_id = (await row_ids(conn, source_id, story_id, draft_id, channel_id))[table]
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(f"update {table} set status='bogus' where id=$1", row_id)


async def test_draft_unique_per_story_and_lang(conn, story_id, draft_id):     # draft_id — язык uk
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute("insert into drafts (story_id, lang) values ($1, 'uk')", story_id)


async def test_source_unique_per_topic_and_url(conn, topic_id, source_id):
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "insert into sources (topic_id, kind, url, name, trust, poll_minutes)"
            " values ($1, 'rss', 'https://example.com/feed', 'Другое имя', 'primary', 60)", topic_id)


async def test_lang_columns_use_domain(conn):
    rows = await conn.fetch(
        "select table_name, domain_name, is_nullable from information_schema.columns"
        " where table_schema='public' and column_name='lang'")
    assert {r["table_name"]: (r["domain_name"], r["is_nullable"]) for r in rows} == {
        "channels": ("lang_code", "NO"), "drafts": ("lang_code", "NO"), "llm_jobs": ("lang_code", "YES"),
        "feedback": ("lang_code", "YES"), "style_rules": ("lang_code", "YES"), "writer_ab": ("lang_code", "NO")}


async def test_lang_code_rejects_unknown_language(conn, story_id):
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("insert into drafts (story_id, lang) values ($1, 'de')", story_id)


async def test_publication_loud_has_no_default(conn, draft_id, channel_id):
    with pytest.raises(asyncpg.NotNullViolationError):
        await conn.execute("insert into publications (draft_id, channel_id) values ($1, $2)", draft_id, channel_id)


async def test_story_card_sent_at_exists(conn, story_id):
    await conn.execute("update stories set card_message_id=1, card_sent_at=now() where id=$1", story_id)
    assert await conn.fetchval("select card_sent_at from stories where id=$1", story_id) is not None


async def test_raw_items_new_partial_index(conn):
    indexdef = await conn.fetchval("select indexdef from pg_indexes where indexname='raw_items_new_idx'")
    assert indexdef and "(source_id)" in indexdef and "'new'" in indexdef


async def test_external_key_length_limited(conn, source_id):
    await insert_raw(conn, source_id, "k" * 2000)
    with pytest.raises(asyncpg.CheckViolationError):    # 1001 знак, но 2002 байта: индексу важны байты
        await insert_raw(conn, source_id, "я" * 1001)


@pytest.mark.parametrize("dsn", ["postgresql://u:p@postgres:5432/ai_news_engine",
                                 "postgresql://u:p@postgres:5432/ai_news_engine_test_old", "postgresql://u:p@h/"])
def test_guard_refuses_non_test_database(dsn):
    with pytest.raises(RuntimeError):
        test_db_name(dsn)


def test_guard_accepts_test_database():
    assert test_db_name("postgresql://u:p@postgres:5432/ai_news_engine_test") == "ai_news_engine_test"


async def insert_channel(conn, topic_id, lang, external_id, active=True):
    return await conn.fetchval(
        "insert into channels (topic_id, lang, platform, external_id, timezone, slots, quiet_from, quiet_to,"
        " max_per_day, max_loud_per_day, max_silent_per_day, active)"
        " values ($1, $2, 'telegram', $3, 'Europe/Kyiv', '{09:00}', '23:00', '08:00', 5, 2, 2, $4) returning id",
        topic_id, lang, external_id, active)


async def test_active_channel_external_id_unique_across_topics(conn, channel_id):
    other = await conn.fetchval("insert into topics (slug, name) values ('other', 'Other') returning id")
    await insert_channel(conn, other, "uk", "-100", active=False)          # неактивный дубль допустим
    with pytest.raises(asyncpg.UniqueViolationError):
        await insert_channel(conn, other, "ru", "-100")


async def test_active_channel_needs_external_id(conn, topic_id):
    await insert_channel(conn, topic_id, "ru", None, active=False)
    with pytest.raises(asyncpg.CheckViolationError):
        await insert_channel(conn, topic_id, "uk", None)


async def test_hot_indexes(conn):
    """Индексы горячих запросов есть, неиспользуемых нет."""
    names = {r["indexname"] for r in await conn.fetch("select indexname from pg_indexes where schemaname = 'public'")}
    assert {"llm_jobs_updated_idx", "llm_jobs_kind_created_idx", "stories_live_idx", "stories_not_out_idx",
            "chief_picks_run_idx", "chief_runs_job_idx"} <= names
    assert not {"drafts_telegram_html_trgm_idx", "stories_title_trgm_idx", "llm_jobs_finished_idx",
                "raw_items_status_idx"} & names

