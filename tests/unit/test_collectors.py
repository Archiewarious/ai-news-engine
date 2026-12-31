"""Сборщики rss, html_list, tg_web, hn на фикстурах.

Фикстуры вымышлены, но повторяют разметку настоящих лент и страниц: релизы GitHub, лента Reddit, список статей,
`t.me/s/<канал>`. hn_item.json — пример из документации Hacker News API.
"""
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import feedparser
import httpx
import pytest
import yaml

from app.collectors import COLLECTORS, html_list, rss, tg_web
from app.collectors.base import TEXT_MAX, CollectResult, RawItemIn, abs_http, element_images, parse_fragment
from app.collectors.hn import hn_item_to_raw, hn_matches
from app.collectors.html_list import parse_date, parse_html_list
from app.collectors.rss import parse_rss
from app.collectors.tg_web import parse_tg_web
from app.http import Fetcher
from app.textutil import canonical_url

FIX = Path(__file__).parent / "fixtures"
UTC = timezone.utc

# Селекторы Anthropic берутся из паспорта пилота: фикстура проверяет именно то, что уйдёт в бой. Это строки ленты,
# а не все a[href^="/news/"] (те захватывают разделы /news/features, /news/announcements и пропускают запуски моделей
# вне /news/).
_PILOT = yaml.safe_load((Path(__file__).parents[2] / "topics" / "ai" / "passport.yaml").read_text(encoding="utf-8"))
NEWS_CONFIG = next(s["config"] for s in _PILOT["sources"] if s["url"] == "https://www.anthropic.com/news")
NEWS_URL = "https://example.com/news"
NEWS_HTML = "news_list.html"


def fixture(name: str) -> bytes:
    """Тело ответа как есть — байты (сборщики разбирают FetchResult.content)."""
    return (FIX / name).read_bytes()


def make_fetcher(handler) -> Fetcher:
    async def no_sleep(_):
        return None
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Fetcher(client, {}, clock=lambda: 1000.0, sleep=no_sleep)


def source(kind: str, url: str, config=None, etag=None, last_modified=None) -> dict:
    """Как строка sources из базы: config — строкой jsonb (кодека у пула нет)."""
    return {"kind": kind, "url": url, "name": "x", "config": json.dumps(config or {}),
            "etag": etag, "last_modified": last_modified}


def atom(*entries: str) -> bytes:
    return ('<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>'
            '<id>f</id>' + "".join(entries) + "</feed>").encode()


def raise_on_marker(real):
    """Обёртка над element_text, которая падает на элементе с текстом BROKEN — «сломанная запись»."""
    def wrapped(el):
        if "BROKEN" in el.text_content():
            raise ValueError("сломанная запись")
        return real(el)
    return wrapped


# --- общее: ссылки и картинки ------------------------------------------------------------------------

@pytest.mark.parametrize("href", ["https://e.com:abc/x", "https://e.com:99999/x", "http://[::1/x"])
def test_abs_http_bad_port_or_host_is_none(href):
    assert abs_http(href, "https://e.com/") is None


def test_abs_http_good_port_kept():
    assert abs_http("https://e.com:8443/x#top", "https://e.com/") == "https://e.com:8443/x"


def test_images_prefer_data_src_then_srcset_then_src_and_skip_pixels():
    root = parse_fragment(
        '<img data-src="/lazy.png" src="/placeholder.png">'
        '<img srcset="/big.jpg 2x, /small.jpg 1x" src="/fallback.jpg">'
        '<img src="/plain.png">'
        '<img src="/anim.GIF">'
        '<img src="/pixel.png" width="1" height="1">'
        '<img src="/thin.png" height="2px">'
        '<img src="/wide.png" width="600">')
    assert element_images(root, "https://e.com/a/") == [
        "https://e.com/lazy.png", "https://e.com/big.jpg", "https://e.com/plain.png", "https://e.com/wide.png"]


def test_raw_item_text_is_capped():
    item = RawItemIn(external_key="k", url="", title="t", text="x" * (TEXT_MAX + 5), published_at=None)
    assert len(item.text) == TEXT_MAX == 100_000


# --- rss ---------------------------------------------------------------------------------------------

def test_rss_atom_releases_have_id_date_and_body_text():
    items = parse_rss(fixture("releases.atom"), "https://github.com/example/tool/releases.atom")
    assert len(items) == 3
    first = items[0]
    assert first.external_key == "tag:github.com,2008:Repository/100200300/v2.1.0"
    assert first.url == "https://github.com/example/tool/releases/tag/v2.1.0"
    assert first.title == "v2.1.0"
    assert first.published_at == datetime(2026, 10, 23, 23, 39, tzinfo=UTC)
    assert "Added the watch command" in first.text and "<li>" not in first.text
    assert first.images == []           # media:thumbnail 30×30 — аватар автора, не картинка поста
    second = items[1]
    assert second.title == "v2.0.9"
    assert second.links == ["https://github.com/example/tool/issues/101", "https://github.com/example/tool/issues/102"]


def test_rss_links_come_from_body_and_exclude_own_url():
    data = atom("""<entry><id>e1</id><title>Release</title><updated>2026-10-20T10:00:00Z</updated>
<link rel="alternate" href="https://example.com/r/1"/>
<content type="html">&lt;p&gt;See &lt;a href="https://docs.example.com/x?a=1&amp;amp;b=2"&gt;docs&lt;/a&gt;,
&lt;a href="/r/1"&gt;self&lt;/a&gt; and &lt;a href="mailto:x@example.com"&gt;mail&lt;/a&gt;&lt;/p&gt;</content>
</entry>""")
    [item] = parse_rss(data, "https://example.com/feed.atom")
    assert item.links == ["https://docs.example.com/x?a=1&b=2"]


def test_rss_reddit_has_stable_key_preview_image_and_external_link():
    items = parse_rss(fixture("community.rss"), "https://www.reddit.com/r/example/top/.rss?t=day")
    by_key = {i.external_key: i for i in items}
    assert len(items) == 5 and set(by_key) >= {"t3_1aaaaa1", "t3_1aaaaa2"}
    pic = by_key["t3_1aaaaa1"]
    assert pic.url == "https://www.reddit.com/r/example/comments/1aaaaa1/my_window_garden_waters_itself/"
    assert pic.images and pic.images[0].startswith("https://preview.redd.it/garden1.png")
    assert "&amp;" not in pic.images[0]
    assert pic.published_at == datetime(2026, 10, 25, 5, 26, 13, tzinfo=UTC)
    link_post = by_key["t3_1aaaaa2"]
    assert "https://github.com/example/dryer-notify" in link_post.links
    assert link_post.url not in link_post.links
    # тот же разбор ещё раз — те же ключи (дубли по (source_id, external_key) отсекает приём)
    assert [i.external_key for i in parse_rss(fixture("community.rss"), "https://www.reddit.com/")] == list(by_key)


def test_rss_entry_without_date_has_no_published_at():
    data = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>No date</title><link>https://example.com/a</link><description>text</description></item>
</channel></rss>"""
    [item] = parse_rss(data, "https://example.com/rss")
    assert item.published_at is None
    assert item.external_key == canonical_url("https://example.com/a")      # нет guid — ключ по ссылке


def test_rss_bad_port_links_do_not_break_feed():
    data = atom(
        '<entry><id>e1</id><title>Bad link</title><link href="https://e.com:abc/x"/>'
        '<content type="html">&lt;a href="https://e.com:99999/y"&gt;y&lt;/a&gt; '
        '&lt;a href="https://ok.example.com/z"&gt;z&lt;/a&gt;</content></entry>',
        '<entry><title>No id, bad link</title><link href="https://e.com:99999/x"/></entry>',
        '<entry><id>e3</id><title>Good</title><link href="https://example.com/3"/></entry>')
    items = parse_rss(data, "https://example.com/feed")
    assert [i.external_key for i in items] == ["e1", "e3"]
    assert items[0].url == "" and items[0].links == ["https://ok.example.com/z"]
    assert items[1].url == "https://example.com/3"


def test_rss_broken_entry_is_skipped(monkeypatch):
    monkeypatch.setattr(rss, "element_text", raise_on_marker(rss.element_text))
    data = atom('<entry><id>e1</id><title>a</title><content type="html">BROKEN</content></entry>',
                '<entry><id>e2</id><title>b</title><content type="html">fine</content></entry>')
    assert [i.external_key for i in parse_rss(data, "https://example.com/feed")] == ["e2"]


def test_rss_untrusted_body_is_not_fetched_as_url(monkeypatch):
    opened = []

    def no_network(self, req, *a, **kw):
        opened.append(req)
        raise urllib.error.URLError("сеть в тесте запрещена")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", no_network)
    feedparser.parse("http://169.254.169.254/latest/meta-data/")     # строкой feedparser сам пошёл бы в сеть
    assert opened
    opened.clear()
    assert parse_rss(b"http://169.254.169.254/latest/meta-data/", "https://example.com/feed") == []
    assert opened == []


def test_rss_untrusted_body_is_not_read_as_file(tmp_path):
    feed = tmp_path / "local.rss"
    feed.write_bytes(b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
                     b'<item><guid>secret</guid><title>from disk</title></item></channel></rss>')
    assert feedparser.parse(str(feed)).entries            # строкой feedparser сам прочёл бы файл
    assert parse_rss(str(feed).encode(), "https://example.com/feed") == []


def test_rss_windows_1251_declared_in_xml():
    data = ('<?xml version="1.0" encoding="windows-1251"?><rss version="2.0"><channel><title>Канал</title>'
            '<item><guid>1</guid><title>Привет, мир</title><description>Текст новости</description></item>'
            '</channel></rss>').encode("cp1251")
    [item] = parse_rss(data, "https://example.ru/rss", "text/xml")
    assert item.title == "Привет, мир" and item.text == "Текст новости"


async def test_rss_collect_found_counts_entries():
    body = fixture("releases.atom")
    res = await COLLECTORS["rss"](source("rss", "https://github.com/x.atom"),
                                  make_fetcher(lambda r: httpx.Response(200, content=body)))
    assert res.status == 200 and res.found == len(res.items) == 3


# --- html_list ---------------------------------------------------------------------------------------

def test_html_list_gives_absolute_article_links_with_dates():
    items = parse_html_list(fixture(NEWS_HTML), NEWS_URL, NEWS_CONFIG)
    assert len(items) >= 5
    assert all(i.url.startswith("https://example.com/") for i in items)
    assert all(i.external_key == canonical_url(i.url) for i in items)
    assert len({i.external_key for i in items}) == len(items)
    first = items[0]
    assert first.url == "https://example.com/news/grants-for-school-labs"
    assert first.title == "Grants for school labs"
    assert first.published_at == datetime(2026, 10, 28, tzinfo=UTC)
    assert first.text.startswith("We’re funding 20 school laboratories")


def test_html_list_skips_section_links_and_keeps_articles_outside_section():
    items = parse_html_list(fixture(NEWS_HTML), NEWS_URL, NEWS_CONFIG)
    paths = {i.url.removeprefix("https://example.com") for i in items}
    sections = {"/news/announcements", "/news/features", "/news/product", "/news/policy"}
    assert not paths & sections
    assert {"/research/early-results-battery-tests", "/example-model-5"} <= paths    # статьи ленты вне /news/


@pytest.mark.parametrize("name, first", [
    ("engineering", ("https://example.com/research/how-we-moved-the-build", "How we moved the build",
                     datetime(2026, 10, 13, tzinfo=UTC))),
    ("research", ("https://example.com/research/early-results-battery-tests", "Early results from battery tests",
                  datetime(2026, 10, 27, tzinfo=UTC)))])
def test_html_list_by_topic_config(name, first):
    """Ссылка статьи — из h3: первая ссылка строки Research — раздел (/science)."""
    url = f"https://www.anthropic.com/{name}"
    config = next(s["config"] for s in _PILOT["sources"] if s["url"] == url)
    items = parse_html_list(fixture(f"{name}_list.html"), f"https://example.com/{name}", config)
    assert len(items) == 6 and (items[0].url, items[0].title, items[0].published_at) == first
    assert all(i.url.startswith("https://example.com/research/") and i.published_at for i in items)


def test_html_list_item_is_link_itself_and_relative_urls_resolve():
    html = b"""<ul><li><a class="post" href="/blog/one">One</a></li><li><a class="post" href="two">Two</a></li>
              <li><a class="post" href="/blog/one#top">One again</a></li><li><a class="post">no href</a></li></ul>"""
    items = parse_html_list(html, "https://example.com/blog/", {"item": "a.post"})
    assert [(i.url, i.title) for i in items] == [("https://example.com/blog/one", "One"),
                                                 ("https://example.com/blog/two", "Two")]
    assert items[0].published_at is None


def test_html_list_requires_item_selector():
    with pytest.raises(ValueError, match="item"):
        parse_html_list(b"<a href='/x'>x</a>", "https://example.com/", {})


def test_html_list_bad_port_href_skips_only_that_item():
    html = b"""<div class="c"><a href="https://e.com:abc/x">A</a></div><div class="c"><a href="https://e.com:99999/y">B</a>
               </div><div class="c"><a href="/ok">C</a></div>"""
    items = parse_html_list(html, "https://e.com/", {"item": "div.c"})
    assert [i.url for i in items] == ["https://e.com/ok"]


def test_html_list_broken_item_is_skipped(monkeypatch):
    monkeypatch.setattr(html_list, "element_text", raise_on_marker(html_list.element_text))
    html = b"""<div class="c"><a href="/a">A</a><p>BROKEN</p></div><div class="c"><a href="/b">B</a><p>fine</p></div>"""
    items = parse_html_list(html, "https://e.com/", {"item": "div.c", "text": "p"})
    assert [i.title for i in items] == ["B"]


def test_html_list_title_falls_back_to_link_text_or_item_is_dropped():
    html = b"""<div class="c"><a href="/a">Link A</a><h3>Title A</h3></div>
               <div class="c"><a href="/b">Link B</a></div>
               <div class="c"><a href="/c"><img src="/c.png"></a><h3>  </h3></div>"""
    items = parse_html_list(html, "https://e.com/", {"item": "div.c", "title": "h3"})
    assert [(i.url, i.title) for i in items] == [("https://e.com/a", "Title A"), ("https://e.com/b", "Link B")]


async def test_html_list_title_selector_broken_and_links_without_text_is_empty_poll():
    html = b"""<div class="c"><a href="/a"><img src="/a.png"></a><h3>A</h3></div>
               <div class="c"><a href="/b"><img src="/b.png"></a><h3>B</h3></div>"""
    res = await COLLECTORS["html_list"](source("html_list", "https://e.com/", {"item": "div.c", "title": "h2"}),
                                        make_fetcher(lambda r: httpx.Response(200, content=html)))
    assert (res.items, res.status, res.found) == ([], 200, 0)


async def test_html_list_no_matching_items_is_empty_poll():
    res = await COLLECTORS["html_list"](source("html_list", "https://e.com/", {"item": "article.gone"}),
                                        make_fetcher(lambda r: httpx.Response(200, content=b"<p>redesign</p>")))
    assert (res.items, res.status, res.found) == ([], 200, 0)


@pytest.mark.parametrize("body", [b"", b"   \n", b"<!-- -->"])
async def test_html_list_and_tg_web_empty_body(body):
    assert parse_html_list(body, "https://e.com/", {"item": "a"}) == []
    assert parse_tg_web(body) == []
    for kind in ("html_list", "tg_web"):
        res = await COLLECTORS[kind](source(kind, "https://e.com/", {"item": "a"}),
                                     make_fetcher(lambda r: httpx.Response(200, content=body)))
        assert (res.items, res.status, res.found) == ([], 200, 0)


def test_html_list_xhtml_with_xml_declaration_and_encoding():
    html = ('<?xml version="1.0" encoding="windows-1251"?>\n<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            '<div class="c"><a href="/n/1">Новость дня</a></div></body></html>').encode("cp1251")
    [item] = parse_html_list(html, "https://e.ru/", {"item": "div.c"})
    assert item.title == "Новость дня" and item.url == "https://e.ru/n/1"


def test_html_list_charset_from_header_wins():
    html = '<div class="c"><a href="/n/1">Привет</a></div>'.encode("cp1251")
    [item] = parse_html_list(html, "https://e.ru/", {"item": "div.c"}, "text/html; charset=windows-1251")
    assert item.title == "Привет"


@pytest.mark.parametrize("value,expected", [
    ("Sept 3, 2026", datetime(2026, 9, 3, tzinfo=UTC)),
    ("Sep 3, 2026", datetime(2026, 9, 3, tzinfo=UTC)),
    ("October 22, 2026", datetime(2026, 10, 22, tzinfo=UTC)),
    ("2026-10-22T10:00:00Z", datetime(2026, 10, 22, 10, tzinfo=UTC)),
    ("someday", None),
])
def test_parse_date(value, expected):
    assert parse_date(value) == expected


# --- tg_web ------------------------------------------------------------------------------------------

def test_tg_web_gives_channel_id_key_text_date_and_links():
    items = parse_tg_web(fixture("tme_s_channel.html"))
    by_key = {i.external_key: i for i in items}
    # 10193 и 10194 — фото и видео без текста и ссылок: пропускаются
    assert len(items) == 5 and not {"example_source/10193", "example_source/10194"} & set(by_key)
    post = by_key["example_source/10190"]
    assert post.url == "https://t.me/example_source/10190"
    assert post.published_at == datetime(2026, 10, 21, 17, 19, 10, tzinfo=UTC)
    assert post.title.startswith("Библиотека Example 5.6")
    assert "Мейнтейнеры библиотеки уже выпустили исправление." in post.text
    assert post.links == ["https://example.com/security/advisory-1"]
    assert post.images and post.images[0].startswith("https://cdn4.telesco.pe/file/")
    assert "https://example.org/articles/two-reviewers" in by_key["example_source/10191"].links


TG_PAGE = """<html><body>
<div class="tgme_widget_message" data-post="chan/1"><div class="tgme_widget_message_bubble">
  <div class="tgme_widget_message_forwarded_from">Forwarded from
    <a class="tgme_widget_message_forwarded_from_name" href="https://t.me/origin/77"><span>Origin</span></a></div>
  <div class="tgme_widget_message_text">New thing <a href="?q=%23release">#release</a>
    <a href="https://t.me/s/chan?q=%23tools">#tools</a> <a href="https://e.com/post">post</a>
    <a href="https://e.com:abc/bad">bad</a> <a href="https://t.me/other/5">other</a></div>
  <a class="tgme_widget_message_date" href="https://t.me/chan/1"><time datetime="2026-10-21T17:19:10+00:00"></time></a>
</div></div>
<div class="tgme_widget_message" data-post="chan/2"><div class="tgme_widget_message_bubble">
  <div class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.e.com/p.jpg')"></div>
  <a class="tgme_widget_message_date" href="https://t.me/chan/2"><time datetime="2026-10-21T18:00:00+00:00"></time></a>
</div></div>
</body></html>"""


def test_tg_web_skips_hashtags_and_empty_messages_and_adds_forwarded_from():
    [item] = parse_tg_web(TG_PAGE.encode())
    assert item.external_key == "chan/1"
    assert item.links == ["https://t.me/origin/77", "https://e.com/post", "https://t.me/other/5"]


def test_tg_web_broken_message_is_skipped(monkeypatch):
    monkeypatch.setattr(tg_web, "element_text", raise_on_marker(tg_web.element_text))
    page = TG_PAGE.replace("New thing", "BROKEN").replace(
        "</body>", '<div class="tgme_widget_message" data-post="chan/3"><div class="tgme_widget_message_bubble">'
                   '<div class="tgme_widget_message_text">fine</div></div></div></body>')
    assert [i.external_key for i in parse_tg_web(page.encode())] == ["chan/3"]


# --- hn ----------------------------------------------------------------------------------------------

def test_hn_matches_keywords_and_score():
    cfg = {"keywords": ["claude"], "min_score": 100}
    assert hn_matches({"title": "Claude Code now supports hooks", "score": 150}, cfg) is True
    assert hn_matches({"title": "Claude Code now supports hooks", "score": 50}, cfg) is False
    assert hn_matches({"type": "comment", "title": "Claude", "score": 500}, cfg) is False
    assert hn_matches({"type": "story", "title": "Claudette is a new editor", "score": 500}, cfg) is False
    assert hn_matches({"type": "story", "title": "Claude", "score": 500, "dead": True}, cfg) is False


def test_hn_item_to_raw_from_fixture():
    item = json.loads(fixture("hn_item.json"))
    raw = hn_item_to_raw(item, {"discussion_url": "https://news.ycombinator.com/item?id={id}"})
    assert raw.external_key == "8863"
    assert raw.url == "http://www.getdropbox.com/u/2/screencast.html"
    assert raw.title == "My YC app: Dropbox - Throw away your USB drive"
    assert raw.published_at == datetime.fromtimestamp(1175714200, UTC)
    assert raw.links == ["https://news.ycombinator.com/item?id=8863"]


def test_hn_text_post_without_discussion_template_points_to_api_item():
    raw = hn_item_to_raw({"id": 7, "type": "story", "title": "Ask HN: x", "text": "<p>See <a href=\"https://example.com/y\">y</a></p>",
                          "time": 1761300000}, {}, "https://hacker-news.firebaseio.com/v0/")
    assert raw.url == "https://hacker-news.firebaseio.com/v0/item/7.json"
    assert raw.links == ["https://example.com/y"] and raw.text == "See y"


@pytest.mark.parametrize("template", ["https://d.example.com/item?id={id}&x={}", "https://d.example.com/{id}/{x}{"])
def test_hn_discussion_template_with_extra_braces_does_not_crash(template):
    raw = hn_item_to_raw({"id": 7, "type": "story", "title": "Ask HN: x", "time": 1761300000},
                         {"discussion_url": template})
    assert "7" in raw.url and "{id}" not in raw.url


def test_hn_bad_story_url_falls_back_to_discussion():
    raw = hn_item_to_raw({"id": 7, "type": "story", "title": "x", "url": "https://e.com:abc/x", "time": 1761300000},
                         {"discussion_url": "https://d.example.com/item?id={id}"})
    assert raw.url == "https://d.example.com/item?id=7"


def hn_handler(stories, lists, seen, fail=None):
    def handler(request):
        path = request.url.path
        seen.append(path)
        if fail and path in fail:
            return httpx.Response(fail[path])
        name = path.rsplit("/", 1)[1].removesuffix(".json")
        if name in lists:
            return httpx.Response(200, json=lists[name])
        title, score = stories[int(name)]
        return httpx.Response(200, json={"id": int(name), "type": "story", "title": title, "score": score,
                                         "time": 1761300000})
    return handler


HN_STORIES = {1: ("Claude does X", 300), 2: ("Other thing", 900), 3: ("Show HN: Claude tool", 120),
              4: ("Claude too late", 999), 5: ("Show HN: my Claude agent", 10)}
HN_CFG = {"keywords": ["claude"], "min_score": 100, "limit": 2}


async def test_hn_collect_takes_limit_from_each_list_and_filters():
    seen = []
    handler = hn_handler(HN_STORIES, {"topstories": [1, 2, 4], "showstories": [3, 1, 5]}, seen)
    res = await COLLECTORS["hn"](source("hn", "https://hacker-news.firebaseio.com/v0/", HN_CFG), make_fetcher(handler))
    assert res.status == 200
    assert [i.external_key for i in res.items] == ["1", "3"]
    assert res.found == 3                         # получено историй 1, 2, 3 — до отбора по словам и очкам
    assert "/v0/item/4.json" not in seen and seen.count("/v0/item/1.json") == 1


@pytest.mark.parametrize("status", [429, 503])
async def test_hn_list_error_stops_at_once(status):
    seen = []
    handler = hn_handler(HN_STORIES, {"topstories": [1, 2], "showstories": [3]}, seen, {"/v0/topstories.json": status})
    res = await COLLECTORS["hn"](source("hn", "https://hacker-news.firebaseio.com/v0/", HN_CFG), make_fetcher(handler))
    assert (res.items, res.status, res.found) == ([], status, 0)
    assert seen == ["/v0/topstories.json"]


@pytest.mark.parametrize("status", [429, 500])
async def test_hn_story_error_returns_collected_and_stops(status):
    seen = []
    handler = hn_handler(HN_STORIES, {"topstories": [1, 2, 3], "showstories": []}, seen, {"/v0/item/2.json": status})
    res = await COLLECTORS["hn"](source("hn", "https://hacker-news.firebaseio.com/v0/", {**HN_CFG, "limit": 3}),
                                 make_fetcher(handler))
    assert res.status == 200 and [i.external_key for i in res.items] == ["1"] and res.found == 1
    assert "/v0/item/3.json" not in seen


# --- collect: сеть и коды ответа ---------------------------------------------------------------------

async def test_collect_304_gives_empty_result_without_error():
    sent = []

    def handler(request):
        sent.append(request.headers.get("If-None-Match"))
        return httpx.Response(304)

    src = source("rss", "https://example.com/feed.xml", etag='"abc"', last_modified="Sat, 25 Oct 2026 10:00:00 GMT")
    res = await COLLECTORS["rss"](src, make_fetcher(handler))
    assert res == CollectResult(items=[], status=304, etag='"abc"', last_modified="Sat, 25 Oct 2026 10:00:00 GMT")
    assert res.found == 0                         # 304 — не «пустой опрос»: тот — только при статусе 200
    assert sent == ['"abc"']


async def test_collect_200_parses_and_returns_validators():
    body = fixture("tme_s_channel.html")

    def handler(request):
        return httpx.Response(200, content=body, headers={"ETag": '"v2"', "Content-Type": "text/html; charset=utf-8"})

    res = await COLLECTORS["tg_web"](source("tg_web", "https://t.me/s/example_source"), make_fetcher(handler))
    assert res.status == 200 and res.etag == '"v2"' and len(res.items) == 5 and res.found == 5
    assert all(isinstance(i, RawItemIn) for i in res.items)


async def test_collect_html_list_uses_source_config():
    body = fixture(NEWS_HTML)
    res = await COLLECTORS["html_list"](source("html_list", NEWS_URL, NEWS_CONFIG),
                                        make_fetcher(lambda r: httpx.Response(200, content=body)))
    assert res.status == 200 and len(res.items) == 6 and res.found == 6


async def test_collect_error_status_is_returned_not_raised():
    res = await COLLECTORS["rss"](source("rss", "https://example.com/feed.xml"),
                                  make_fetcher(lambda r: httpx.Response(429, headers={"Retry-After": "5"})))
    assert res.status == 429 and res.items == [] and res.found == 0


def test_all_dates_are_aware_utc():
    items = (parse_rss(fixture("releases.atom"), "https://github.com/")
             + parse_rss(fixture("community.rss"), "https://www.reddit.com/")
             + parse_html_list(fixture(NEWS_HTML), NEWS_URL, NEWS_CONFIG)
             + parse_tg_web(fixture("tme_s_channel.html")))
    assert all(i.published_at is not None and i.published_at.utcoffset().total_seconds() == 0 for i in items)
