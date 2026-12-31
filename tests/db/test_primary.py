"""Первоисточник и картинка источника для автора (`materials._primary`, `materials.first_hand_image`).
Тема demo: Chef blog — official, Cooking forum — idea."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from app.http import FetchResult
from app.passport import TRUSTS, load_passport, sync_passport
from app.pipeline import edit, materials
from tests.demo_topic import DEFAULTS, DEMO_DIR, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
P = load_passport(DEMO_DIR, DEFAULTS)
CHEF = "https://chef.example.com/feed.xml"           # official, fast
FORUM = "https://forum.example.org/recipes"          # idea
PAGE = ("<html><head><meta property='og:image' content='https://chef.example.com/borsch.png'></head><body>"
        "<article><h1>Борщ</h1><p>" + "Свёклу варить 40 минут, капусту класть в конце. " * 20 + "</p></article>"
        "</body></html>")
HOME = "<html><head><meta property='og:image' content='https://chef.example.com/logo.png'></head></html>"


class FakeFetcher:
    def __init__(self, pages: dict[str, str] | None = None):
        self.pages = pages or {}
        self.calls: list[str] = []

    async def get(self, url, etag=None, last_modified=None, language=None):
        self.calls.append(url)
        if url == "https://down.example/x":
            raise httpx.ConnectError("нет сети")
        text = self.pages.get(url)
        status = 200 if text is not None else 404
        return FetchResult(status, text or "", url, None, None, (text or "").encode(), "text/html")


@pytest.fixture
async def tid(conn):
    return await sync_passport(conn, P)


async def add_source(conn, tid, kind, url, trust) -> int:
    return await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes) values ($1, $2, $3, $4, $5, 30)"
        " returning id", tid, kind, url, f"src {url}", trust)


async def story(conn, tid, source_url, *, primary_url=None, url="https://x.example/1", text="текст сырья",
                images=(), links=()) -> int:
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, primary_url) values ($1, 'selected', 'Борщ',"
        " 'recipe', $2) returning id", tid, primary_url)
    src = await conn.fetchval("select id from sources where topic_id = $1 and url = $2", tid, source_url)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, images, links, status,"
        " story_id) values ($1, $2, $3, $3, 'Борщ', $4, $5::jsonb, $6::jsonb, 'clustered', $7)",
        src, f"k{sid}", url, text, json.dumps(list(images)), json.dumps(list(links)), sid)
    return sid


async def items(conn, sid) -> list[dict]:
    return [dict(r) for r in await conn.fetch(edit._ITEMS, sid, list(TRUSTS))]


async def primary(conn, sid, f, mode="strict", slug="demo"):
    s = await conn.fetchrow("select * from stories where id = $1", sid)
    return await materials._primary(conn, f, s, await items(conn, sid), mode, slug)


async def test_page_of_official_host_confirmed_with_html(conn, tid):
    sid = await story(conn, tid, FORUM, primary_url="https://chef.example.com/borsch")
    url, text, html, unconfirmed = await primary(conn, sid, FakeFetcher({"https://chef.example.com/borsch": PAGE}))
    assert url == "https://chef.example.com/borsch" and "Свёклу варить 40 минут" in text
    assert html == PAGE and unconfirmed is None


async def test_unconfirmed_host_named_and_no_html(conn, tid):
    """Ссылка на чужой хост (не official/primary темы и не сырьё истории) — имя источника, из текста которого она."""
    sid = await story(conn, tid, FORUM, primary_url="https://news.example.com/borsch",
                      links=["https://news.example.com/borsch"])
    url, _, html, unconfirmed = await primary(conn, sid, FakeFetcher({"https://news.example.com/borsch": PAGE}))
    assert url == "https://news.example.com/borsch" and html is None
    assert unconfirmed == await conn.fetchval("select name from sources where url = $1", FORUM)


async def test_idea_link_not_downloaded_is_no_primary(conn, tid):
    sid = await story(conn, tid, FORUM, primary_url="https://down.example/x")
    assert await primary(conn, sid, FakeFetcher()) is None


async def test_official_raw_text_when_page_gone(conn, tid):
    sid = await story(conn, tid, CHEF, url="https://chef.example.com/gone", text="Официальный текст про борщ")
    f = FakeFetcher()
    assert await primary(conn, sid, f) == ("https://chef.example.com/gone", "Официальный текст про борщ", None, None)
    assert f.calls == ["https://chef.example.com/gone"]


async def test_page_without_article_falls_back_to_raw(conn, tid):
    """Подвал, баннер или плеер вместо статьи (меньше PAGE_MIN_WORDS слов) — текст записи из ленты."""
    sid = await story(conn, tid, CHEF, url="https://chef.example.com/video", text="Описание видео про борщ")
    f = FakeFetcher({"https://chef.example.com/video": "<html><body><p>Cookie settings</p></body></html>"})
    assert (await primary(conn, sid, f))[1] == "Описание видео про борщ"


async def test_page_watch_primary_is_the_change_not_the_page(conn, tid):
    """Первоисточник page_watch — новое на странице (текст элемента изменения), а не последний снимок всей страницы
    с соседними записями."""
    src = await add_source(conn, tid, "page_watch", "https://chef.example.com/prices", "official")
    await conn.execute("insert into page_snapshots (source_id, content_hash, text, fetched_at) values"
                       " ($1, 'b', 'Цена борща 100 грн\nЦена щей 80 грн', $2)", src, NOW)
    sid = await story(conn, tid, "https://chef.example.com/prices", url="https://chef.example.com/prices",
                      text="Новое на странице:\nЦена борща 100 грн\n(было: Цена борща 90 грн)")
    f = FakeFetcher()
    assert await primary(conn, sid, f) == ("https://chef.example.com/prices",
                                           "Новое на странице:\nЦена борща 100 грн\n(было: Цена борща 90 грн)", None, None)
    assert f.calls == []


@pytest.mark.parametrize("mode, found", [("strict", False), ("relaxed", True), ("off", True)])
async def test_secondary_raw_by_factcheck_mode(conn, tid, mode, found):
    await add_source(conn, tid, "rss", "https://blog.example.net/feed", "secondary")
    sid = await story(conn, tid, "https://blog.example.net/feed", url="https://blog.example.net/borsch",
                      text="Блогер пересказал рецепт")
    got = await primary(conn, sid, FakeFetcher(), mode)
    assert (got is not None) == found
    if found:
        assert got[:2] == ("https://blog.example.net/borsch", "Блогер пересказал рецепт")


async def test_factcheck_off_takes_idea(conn, tid):
    sid = await story(conn, tid, FORUM, url="https://forum.example.org/t/1", text="Совет с форума")
    assert await primary(conn, sid, FakeFetcher(), "strict") is None
    assert (await primary(conn, sid, FakeFetcher(), "off"))[1] == "Совет с форума"


async def test_primary_material_cuts_text(conn, tid):
    sid = await story(conn, tid, CHEF, url="https://chef.example.com/long", text="я" * (edit.PRIMARY_MAX + 10))
    s = await conn.fetchrow("select * from stories where id = $1", sid)
    url, text, _, _ = await edit.primary_material(conn, FakeFetcher(), P, s, await items(conn, sid))
    assert url == "https://chef.example.com/long" and len(text) == edit.PRIMARY_MAX


async def test_image_og_of_confirmed_primary(conn, tid):
    sid = await story(conn, tid, FORUM, primary_url="https://chef.example.com/borsch")
    f = FakeFetcher({"https://chef.example.com/borsch": PAGE, "https://chef.example.com/": HOME})
    got = await materials.first_hand_image(conn, f, P, await items(conn, sid), "https://chef.example.com/borsch", PAGE, None)
    assert got == "https://chef.example.com/borsch.png"


async def test_image_site_default_and_idea_pictures_skipped(conn, tid):
    sid = await story(conn, tid, FORUM, primary_url="https://chef.example.com/borsch",
                      images=["https://forum.example.org/pic.jpg"])
    page = PAGE.replace("borsch.png", "logo.png")
    f = FakeFetcher({"https://chef.example.com/": HOME})
    assert await materials.first_hand_image(conn, f, P, await items(conn, sid), "https://chef.example.com/borsch", page,
                                       None) is None


async def test_image_only_for_confirmed_primary(conn, tid):
    sid = await story(conn, tid, CHEF, images=["https://chef.example.com/pic.jpg"])
    f = FakeFetcher()
    assert await materials.first_hand_image(conn, f, P, await items(conn, sid), "https://news.example.com/x", None,
                                       "Cooking forum") is None
    assert await materials.first_hand_image(conn, f, P, await items(conn, sid), "https://chef.example.com/x", None,
                                       None) == "https://chef.example.com/pic.jpg"


async def test_image_module_off(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  images: {enabled: false}\n",
                                                                1)), DEFAULTS)
    tid = await sync_passport(conn, p)
    sid = await story(conn, tid, CHEF, images=["https://chef.example.com/pic.jpg"])
    assert await materials.first_hand_image(conn, FakeFetcher(), p, await items(conn, sid), "https://chef.example.com/x",
                                       None, None) is None
