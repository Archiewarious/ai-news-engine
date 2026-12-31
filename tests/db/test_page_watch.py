"""Снимки page_watch в базе: первый снимок — без элемента, изменение — один элемент, хранятся 10 снимков."""
import json
from datetime import datetime, timezone

import pytest

from app.collectors.page_watch import KEEP_SNAPSHOTS, NORMALIZE_VERSION, SNAPSHOT_MAX, content_hash, save_snapshot


@pytest.fixture
async def source(conn, topic_id):
    return await conn.fetchrow(
        "insert into sources (topic_id, kind, url, name, trust, entity, poll_minutes, config)"
        " values ($1, 'page_watch', 'https://example.com/pricing', 'Pricing', 'official', 'chef', 60, $2::jsonb)"
        " returning *", topic_id, json.dumps({"selector": "main"}))


async def snapshots(conn, source) -> list[str]:
    return [r["text"] for r in await conn.fetch(
        "select text from page_snapshots where source_id=$1 order by id", source["id"])]


async def test_first_snapshot_has_no_item_then_change_gives_one(conn, source):
    assert await save_snapshot(conn, source, "Plans\nPro $20") == []
    assert await snapshots(conn, source) == ["Plans\nPro $20"]
    row = await conn.fetchrow("select content_hash from page_snapshots where source_id=$1", source["id"])
    version, cfg8, sha = row["content_hash"].split(":")           # <версия нормализации>:<хеш настроек>:<sha256>
    assert (version, len(cfg8), sha) == (str(NORMALIZE_VERSION), 8, content_hash("Plans\nPro $20"))

    [item] = await save_snapshot(conn, source, "Plans\nPro $25")
    assert item.url == "https://example.com/pricing"
    assert item.title == "Pricing: убрано «$20»; добавлено «$25»"
    assert item.text == "Новое на странице:\nубрано: «$20»; добавлено: «$25»\nстало: Pro $25\n(было: Pro $20)"
    assert item.published_at is None
    assert len(await snapshots(conn, source)) == 2


async def test_same_text_gives_nothing(conn, source):
    await save_snapshot(conn, source, "Plans")
    assert await save_snapshot(conn, source, "Plans") == []
    assert len(await snapshots(conn, source)) == 1


async def test_empty_text_saves_no_snapshot(conn, source):
    assert await save_snapshot(conn, source, "") == []
    assert await snapshots(conn, source) == []
    await save_snapshot(conn, source, "Plans")
    assert await save_snapshot(conn, source, "") == []          # пустая страница — не «всё удалили»
    assert await snapshots(conn, source) == ["Plans"]


async def test_keeps_last_ten_snapshots(conn, source):
    for i in range(13):                                         # первый снимок и 12 изменений
        await save_snapshot(conn, source, f"version {i}")
    texts = await snapshots(conn, source)
    assert KEEP_SNAPSHOTS == 10
    assert texts == [f"version {i}" for i in range(3, 13)]


async def test_same_hash_pair_repeats_after_version_left_the_window_with_own_key(conn, source):
    # keep=1: прошлая версия уже не хранится, поэтому A→B→A→B — три изменения; пара хешей A→B повторяется,
    # ключ различается по id предыдущего снимка: иначе второе A→B отсеклось бы ON CONFLICT (source_id, external_key)
    await save_snapshot(conn, source, "A", keep=1)
    items = []
    for text in ("B", "A", "B"):
        items += await save_snapshot(conn, source, text, keep=1)
    assert [i.text for i in items] == ["Новое на странице:\nB", "Новое на странице:\nA", "Новое на странице:\nB"]
    assert len({i.external_key for i in items}) == 3
    for i in items:
        await conn.execute(
            "insert into raw_items (source_id, external_key, url, url_canonical, title, text)"
            " values ($1, $2, $3, $3, $4, $5)", source["id"], i.external_key, i.url, i.title, i.text)


async def test_return_to_recent_version_saves_snapshot_without_item(conn, source):
    await save_snapshot(conn, source, "A")
    assert len(await save_snapshot(conn, source, "B")) == 1
    assert await save_snapshot(conn, source, "A") == []          # откат/мерцание A↔B — не новое изменение
    assert await save_snapshot(conn, source, "B") == []
    assert await snapshots(conn, source) == ["A", "B", "A", "B"]


async def test_config_change_starts_new_baseline_without_item(conn, source):
    await save_snapshot(conn, source, "Plans\nPro $20")
    changed = dict(source, config=json.dumps({"selector": "article"}))      # другой селектор — другой текст страницы
    assert await save_snapshot(conn, changed, "Pro $20") == []
    assert len(await snapshots(conn, changed)) == 2
    [item] = await save_snapshot(conn, changed, "Pro $25")
    assert item.text == "Новое на странице:\nубрано: «$20»; добавлено: «$25»\nстало: Pro $25\n(было: Pro $20)"


async def test_canonical_equal_text_is_not_a_new_snapshot(conn, source):
    """893, 894: неразрывный, нулевой и хвостовой пробел — не изменение и не новый снимок (хеш — по canon_text)."""
    await save_snapshot(conn, source, "Plans\nPro costs $20 per month")
    assert await save_snapshot(conn, source, "Plans \nPro\u00a0costs $20\u200b per month  ") == []
    assert await snapshots(conn, source) == ["Plans\nPro costs $20 per month"]


async def test_old_entry_change_is_item_marked_as_edit(conn, source):
    """Правка июньской записи по сути (снято «off by default») — элемент с пометкой «Правка записи от …»: решает
    фильтр."""
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    await save_snapshot(conn, source, "June 2, 2026\nMemory is available to all organizations and off by default until"
                        " an owner turns it on.", now)
    [item] = await save_snapshot(conn, source, "June 2, 2026\nMemory is available to all organizations.", now)
    assert item.text == ("Правка записи от 2026-06-02:\nубрано: «and off by default until an owner turns it on»\n"
                         "стало: Memory is available to all organizations.\n"
                         "(было: Memory is available to all organizations and off by default until an owner turns it"
                         " on.)")


async def test_wording_edits_give_snapshot_without_item(conn, source):
    """Правка формулировки или ссылки в старой записи — снимок есть, элемента нет."""
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    await save_snapshot(conn, source, "June 18, 2026\nSee the Compatibility section.", now)
    assert await save_snapshot(conn, source, "June 18, 2026\nSee the API support section.", now) == []
    [item] = await save_snapshot(conn, source, "October 29, 2026\nNew API in beta.\nJune 18, 2026\n"
                                 "See the API support section.", now)
    assert (item.title, item.text) == ("Pricing: New API in beta.", "Запись от 2026-10-29:\nNew API in beta.")
    assert len(await snapshots(conn, source)) == 3


async def test_snapshot_text_is_capped(conn, source):
    await save_snapshot(conn, source, "x" * (SNAPSHOT_MAX + 5000))
    [text] = await snapshots(conn, source)
    assert len(text) == SNAPSHOT_MAX


async def test_snapshots_of_other_sources_untouched(conn, source, source_id):
    await conn.execute("insert into page_snapshots (source_id, content_hash, text) values ($1, 'h', 'other')",
                       source_id)
    for i in range(12):
        await save_snapshot(conn, source, f"v{i}")
    assert await conn.fetchval("select count(*) from page_snapshots where source_id=$1", source_id) == 1


async def test_first_snapshot_after_language_change_is_baseline(conn, source):
    """Fetcher просит страницы на английском (Accept-Language: en): Gemini release notes с сервера шли по-немецки.
    Снимок, сделанный до смены языка, — с другой меткой настроек, поэтому первый английский снимок — новый первый, а
    не «изменение» всей страницы (новые записи за неделю иначе стали бы ложными новостями)."""
    import hashlib
    old = {"selector": "main", "volatile": [], "exclude": [], "min_chars": 200}   # метка до Accept-Language
    cfg8 = hashlib.sha256(json.dumps(old, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
    german = "29. Okt. 2026\nGemini 4 Carbon ist da."
    await conn.execute("insert into page_snapshots (source_id, content_hash, text) values ($1, $2, $3)",
                       source["id"], f"{NORMALIZE_VERSION}:{cfg8}:{content_hash(german)}", german)
    now = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
    assert await save_snapshot(conn, source, "October 29, 2026\nGemini 4 Carbon is here.", now) == []
    [item] = await save_snapshot(conn, source, "October 30, 2026\nGemini 4 Argon update.\nOctober 29, 2026\n"
                                 "Gemini 4 Carbon is here.", now)
    assert item.text == "Запись от 2026-10-30:\nGemini 4 Argon update."

