"""Экспорт историй для прогона «до и после» (tools/export_stories.py): только чтение, материалы — нынешним кодом
конвейера, page_watch — пересборкой по двум снимкам."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.collectors.page_watch import content_hash
from app.passport import load_passport, sync_passport
from app.pipeline import edit
from tests.db.test_edit import PAGE, POST, URL, FakeFetcher, jobs, story, written
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic
from tools.export_stories import story_json

RELEASE_NOTES = (Path(__file__).resolve().parents[1] / "unit" / "fixtures" / "cases" / "release_notes.txt"
                 ).read_text(encoding="utf-8")
NOTES = "https://platform.example.com/release-notes"


@pytest.fixture
def p(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  edit: {enabled: true}\n", 1)),
                      DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


async def test_export_after_author_rebuilds_same_materials_with_brief_and_posts(conn, p):
    sid = await story(conn, p)
    tid = await conn.fetchval("select topic_id from stories where id = $1", sid)
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger) values ($1, 'slot:e', 'slot')"
                              " returning id", tid)
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why,"
                       " angle, late) values ($1, $2, 1, 'recipe', true, false, true, 'шеф поменял рецепт',"
                       " 'когда это пригодится', false)", run, sid)
    await written(conn, p, sid)
    fc = {"claims": [{"claim": "свёклу варят 40 минут", "status": "confirmed", "code_ok": True}], "mismatch": []}
    await conn.execute("update stories set fact_card = fact_card || jsonb_build_object('factcheck', $2::jsonb)"
                       " where id = $1", sid, json.dumps(fc, ensure_ascii=False))
    before = await conn.fetchval("select count(*) from llm_jobs")
    data = await story_json(conn, FakeFetcher({URL: PAGE}), p, sid)
    request = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert data["materials"] == edit._MATERIALS.search(request).group(0) and data["materials_source"] == "new"
    assert (data["post_type"], data["primary_url"], data["posts"]) == ("recipe", URL, POST)
    assert data["brief"] == {"angle": "когда это пригодится", "why": "шеф поменял рецепт", "late": False}
    assert data["before_factcheck"] == fc                                         # проверка «до» в конвейере
    assert await conn.fetchval("select count(*) from llm_jobs") == before         # только чтение
    json.dumps(data, ensure_ascii=False)


async def test_export_before_author_and_old_materials(conn, p):
    sid = await story(conn, p)
    data = await story_json(conn, FakeFetcher({URL: PAGE}), p, sid)
    assert "Свёклу варить 40 минут" in data["materials"] and data["posts"] == {} and data["brief"] is None
    assert data["before_factcheck"] is None
    assert await conn.fetchval("select count(*) from llm_jobs where story_id = $1", sid) == 0
    await conn.execute("update stories set primary_url = null where id = $1", sid)
    await conn.execute("update raw_items set source_id = (select id from sources where trust = 'idea' limit 1)"
                       " where story_id = $1", sid)
    assert await story_json(conn, FakeFetcher(), p, sid) is None       # первоисточник ищет репортёр, материалов нет
    done = await story(conn, p, title="Борщ 2")
    await written(conn, p, done)
    await conn.execute("update stories set primary_url = null where id = $1", done)
    await conn.execute("update raw_items set source_id = (select id from sources where trust = 'idea' limit 1)"
                       " where story_id = $1", done)
    old = await story_json(conn, FakeFetcher(), p, done)                # не вышло — старые материалы с пометкой
    assert old["materials_source"] == "old" and "Свёклу варить 40 минут" in old["materials"]


async def page_story(conn, p, old: str, new: str) -> int:
    """История из элемента изменения release notes — сырьё page_watch с ключом «<old16>-<new16>-<id прежнего>»."""
    tid = await sync_passport(conn, p)
    src = await conn.fetchval("insert into sources (topic_id, kind, url, name, trust, poll_minutes) values"
                              " ($1, 'page_watch', $2, 'Release notes', 'official', 30)"
                              " on conflict (topic_id, url) do update set name = excluded.name returning id",
                              tid, NOTES)
    found = datetime(2026, 10, 29, 20, 55, tzinfo=timezone.utc)
    old_id = await conn.fetchval("insert into page_snapshots (source_id, content_hash, text, fetched_at) values"
                                 " ($1, $2, $3, $4) returning id", src, f"3:tag:{content_hash(old)}", old,
                                 found.replace(hour=1))
    await conn.execute("insert into page_snapshots (source_id, content_hash, text, fetched_at) values ($1, $2, $3, $4)",
                       src, f"3:tag:{content_hash(new)}", new, found)
    sid = await conn.fetchval("insert into stories (topic_id, status, title, post_type, primary_url) values"
                              " ($1, 'selected', 'Изменение: Release notes', 'recipe', $2) returning id", tid, NOTES)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, status, story_id)"
        " values ($1, $2, $3, $3, 'Изменение: Release notes', '  контекст\n- было\n+ стало', 'clustered', $4)",
        src, f"{content_hash(old)[:16]}-{content_hash(new)[:16]}-{old_id}", NOTES, sid)
    return sid


async def test_page_watch_581_and_692_rebuilt_from_snapshots(conn, p):
    """581: правка ссылки в июньской записи — после пересборки нового нет (поста нет — верно). 692: новая запись от
    28 октября — первоисточник только она, а не вся страница release notes."""
    lines = RELEASE_NOTES.splitlines()
    start, end = lines.index("October 28, 2026"), lines.index("October 23, 2026")
    s581 = await page_story(conn, p, RELEASE_NOTES.replace("API support section", "Compatibility section"),
                            RELEASE_NOTES)
    s692 = await page_story(conn, p, "\n".join(lines[:start] + lines[end:]), RELEASE_NOTES)
    f = FakeFetcher()
    no_news = await story_json(conn, f, p, s581)
    assert (no_news["materials_source"], no_news["no_news"]) == ("new", True)
    data = await story_json(conn, f, p, s692)
    assert data["materials_source"] == "new" and f.calls == []
    assert (f'<primary url="{NOTES}">\nЗапись от 2026-10-28:\nWe’ve raised the maximum request size for the Upload '
            "API and the Preview API from 32 MB to 128 MB") in data["materials"]
    assert "Usage and Cost" not in data["materials"] and "Private tunnels" not in data["materials"]
    await conn.execute("delete from page_snapshots where source_id = (select source_id from raw_items"
                       " where story_id = $1)", s692)                    # снимков нет — нечего пересобирать
    assert await story_json(conn, f, p, s692) is None
