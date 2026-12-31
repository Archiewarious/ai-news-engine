"""Склейка сырья в истории."""
import json
from datetime import datetime, timedelta, timezone

from app.pipeline.cluster import cluster_new_items

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
WINDOW = timedelta(hours=72)
FRESH = timedelta(hours=48)


async def add_source(conn, topic_id, url, trust="secondary", kind="rss") -> int:
    return await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes) values ($1, $2, $3, 'S', $4, 30)"
        " returning id", topic_id, kind, url, trust)


async def raw(conn, source_id, key, url, title, links=()) -> int:
    return await conn.fetchval(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, links)"
        " values ($1, $2, $3, $3, $4, $5::jsonb) returning id", source_id, key, url, title, json.dumps(list(links)))


async def story_of(conn, raw_id) -> int:
    row = await conn.fetchrow("select status, story_id from raw_items where id=$1", raw_id)
    assert row["status"] == "clustered"
    return row["story_id"]


async def run(conn, topic_id, **kw) -> int:
    return await cluster_new_items(conn, topic_id, NOW, WINDOW, FRESH, **kw)


async def test_same_canonical_url_one_story(conn, topic_id, source_id):
    other = await add_source(conn, topic_id, "https://other.example/feed")
    a = await raw(conn, source_id, "a", "https://example.com/news/x", "Первый заголовок")
    b = await raw(conn, other, "b", "https://example.com/news/x", "Совсем другое")
    assert await run(conn, topic_id) == 2
    sid = await story_of(conn, a)
    assert await story_of(conn, b) == sid
    st = await conn.fetchrow("select * from stories where id=$1", sid)
    assert st["status"] == "collected" and st["primary_url"] == "https://example.com/news/x"
    assert st["fresh_until"] == NOW + FRESH and st["title"] == "Первый заголовок"


async def test_link_to_primary_url_joins(conn, topic_id, source_id):
    forum = await add_source(conn, topic_id, "https://forum.example/feed")
    a = await raw(conn, source_id, "a", "https://anthropic.com/news/x", "Official post")
    b = await raw(conn, forum, "b", "https://forum.example/p/1", "Look at this",
                  links=["https://www.anthropic.com/news/x/?utm_source=forum"])
    await run(conn, topic_id)
    assert await story_of(conn, b) == await story_of(conn, a)


async def test_secondary_source_story_has_no_primary_url(conn, topic_id):
    forum = await add_source(conn, topic_id, "https://forum.example/feed")
    a = await raw(conn, forum, "a", "https://forum.example/p/1", "Something")
    await run(conn, topic_id)
    assert await conn.fetchval("select primary_url from stories where id=$1", await story_of(conn, a)) is None


async def test_similar_titles_one_story(conn, topic_id, source_id):
    other = await add_source(conn, topic_id, "https://other.example/feed")
    a = await raw(conn, source_id, "a", "https://a.example/1", "Anthropic gives Max users $200 API credits")
    b = await raw(conn, other, "b", "https://b.example/2", "Anthropic gives Max subscribers $200 in API credits")
    c = await raw(conn, other, "c", "https://b.example/3", "Completely unrelated cooking recipe")
    await run(conn, topic_id)
    assert await story_of(conn, b) == await story_of(conn, a)
    assert await story_of(conn, c) != await story_of(conn, a)


async def test_taken_story_joins_only_by_exact_url(conn, topic_id, source_id):
    other = await add_source(conn, topic_id, "https://other.example/feed")
    a = await raw(conn, source_id, "a", "https://anthropic.com/news/x", "Anthropic gives Max users $200 API credits")
    await run(conn, topic_id)
    sid = await story_of(conn, a)
    await conn.execute("update stories set status = 'selected' where id = $1", sid)
    by_link = await raw(conn, other, "b", "https://forum.example/p/1", "Look", links=["https://anthropic.com/news/x"])
    by_title = await raw(conn, other, "c", "https://b.example/2", "Anthropic gives Max subscribers $200 in API credits")
    same = await raw(conn, other, "d", "https://anthropic.com/news/x", "Repost")
    await run(conn, topic_id)
    assert await story_of(conn, same) == sid
    assert sid not in {await story_of(conn, by_link), await story_of(conn, by_title)}


async def test_same_source_titles_not_merged(conn, topic_id, source_id):
    pairs = [("Introducing Claude Haiku 5.5", "Introducing Claude Sonnet 5.5"),
             ("Как мы строили агента: Часть 1", "Как мы строили агента: Часть 2")]
    for n, (t1, t2) in enumerate(pairs):
        a = await raw(conn, source_id, f"a{n}", f"https://example.com/{n}/a", t1)
        b = await raw(conn, source_id, f"b{n}", f"https://example.com/{n}/b", t2)
        await run(conn, topic_id)
        assert await story_of(conn, a) != await story_of(conn, b), t1


async def test_url_match_beats_title(conn, topic_id, source_id):
    other = await add_source(conn, topic_id, "https://other.example/feed")
    third = await add_source(conn, topic_id, "https://third.example/feed")
    a = await raw(conn, source_id, "a", "https://example.com/news/x", "Something else entirely")
    b = await raw(conn, other, "b", "https://b.example/1", "Anthropic gives Max users $200 API credits")
    c = await raw(conn, third, "c", "https://c.example/1", "Anthropic gives Max users $200 API credits",
                  links=["https://example.com/news/x"])
    await run(conn, topic_id)
    assert await story_of(conn, c) == await story_of(conn, a) != await story_of(conn, b)


async def test_old_story_outside_window_new_story(conn, topic_id, source_id):
    old = await conn.fetchval(
        "insert into stories (topic_id, title, primary_url, created_at) values ($1, 'Old', $2, $3) returning id",
        topic_id, "https://example.com/news/x", NOW - timedelta(hours=73))
    await raw(conn, source_id, "old", "https://example.com/news/x", "Old")
    await conn.execute("update raw_items set status='clustered', story_id=$1", old)
    a = await raw(conn, source_id, "a", "https://example.com/news/x", "Old")
    await run(conn, topic_id)
    assert await story_of(conn, a) != old


async def test_page_watch_always_new_story(conn, topic_id):
    page = await add_source(conn, topic_id, "https://example.com/pricing", trust="official", kind="page_watch")
    a = await raw(conn, page, "v1", "https://example.com/pricing", "Pricing page changed")
    b = await raw(conn, page, "v2", "https://example.com/pricing", "Pricing page changed")
    await run(conn, topic_id)
    assert await story_of(conn, a) != await story_of(conn, b)


async def test_empty_url_does_not_merge(conn, topic_id, source_id):
    ids = [await conn.fetchval(
        "insert into raw_items (source_id, external_key, title) values ($1, $2, $3) returning id",
        source_id, k, t) for k, t in (("a", "Alpha one"), ("b", "Zebra two"))]
    await run(conn, topic_id)
    assert await story_of(conn, ids[0]) != await story_of(conn, ids[1])


async def test_merge_off_story_per_item(conn, topic_id, source_id):
    other = await add_source(conn, topic_id, "https://other.example/feed")
    a = await raw(conn, source_id, "a", "https://example.com/news/x", "Same")
    b = await raw(conn, other, "b", "https://example.com/news/x", "Same")
    assert await run(conn, topic_id, merge=False) == 2
    assert await story_of(conn, a) != await story_of(conn, b)


async def test_other_topic_untouched(conn, topic_id, source_id):
    t2 = await conn.fetchval("insert into topics (slug, name) values ('t2', 'T2') returning id")
    s2 = await add_source(conn, t2, "https://t2.example/feed")
    r = await raw(conn, s2, "a", "https://t2.example/1", "X")
    assert await run(conn, topic_id) == 0
    assert await conn.fetchval("select status from raw_items where id=$1", r) == "new"


async def test_late_item_of_merged_story_goes_to_main(conn, topic_id, source_id):
    """Сырьё, пришедшее позже к истории, которую главред склеил (`duplicate`), — в основную: автор ищет сырьё только
    у неё, без OR по duplicate_of."""
    other = await add_source(conn, topic_id, "https://other.example/feed")
    a = await raw(conn, source_id, "a", "https://example.com/news/x", "Новость")
    await run(conn, topic_id)
    dup = await story_of(conn, a)
    main = await conn.fetchval("insert into stories (topic_id, status, title) values ($1, 'selected', 'Основная')"
                               " returning id", topic_id)
    await conn.execute("update stories set status = 'duplicate', duplicate_of = $2 where id = $1", dup, main)
    b = await raw(conn, other, "b", "https://example.com/news/x", "Та же ссылка")
    await run(conn, topic_id)
    assert await story_of(conn, b) == main


async def test_r0_moves_items_of_merged_stories_to_main(conn, topic_id, source_id):
    """Миграция 013 переносит сырьё, которое уже лежит у склеенных историй, в основные — до неё автор брал его через
    OR по duplicate_of."""
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[2] / "migrations" / "013_r0_indexes.sql").read_text(encoding="utf-8")
    a = await raw(conn, source_id, "a", "https://example.com/news/y", "Новость")
    await run(conn, topic_id)
    dup = await story_of(conn, a)
    main = await conn.fetchval("insert into stories (topic_id, status, title) values ($1, 'selected', 'Основная')"
                               " returning id", topic_id)
    await conn.execute("update stories set status = 'duplicate', duplicate_of = $2 where id = $1", dup, main)
    await conn.execute("UPDATE raw_items" + sql.split("UPDATE raw_items", 1)[1])
    assert await story_of(conn, a) == main

