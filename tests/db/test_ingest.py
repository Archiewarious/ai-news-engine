"""Приём сырья и опрос источников: baseline, старое и дубли, пустые опросы и алерты."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.alerts import alert_once, is_emergency
from app.collectors import ingest
from app.collectors.base import RawItemIn
from app.collectors.ingest import PollPolicy, poll_due_sources, save_items
from app.http import Fetcher, FetchResult

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
MAX_AGE = timedelta(days=14)

EMPTY_FEED = b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'
FEED = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
        b'<item><guid>x1</guid><title>Title</title><link>https://example.com/x1</link></item></channel></rss>')
PAGE = "<html><body><main><p>{}</p></main></body></html>"


def item(key: str, published_at: datetime | None = None, url: str | None = None) -> RawItemIn:
    return RawItemIn(external_key=key, url=f"https://example.com/{key}" if url is None else url, title=key,
                     text="text", published_at=published_at)


async def count_status(conn, status: str) -> int:
    return await conn.fetchval("select count(*) from raw_items where status=$1", status)


class FakeFetcher:
    """`responses`: url → (status, тело) или исключение. С `etag` отдаёт его в ответе 200, а на запрос
    с тем же If-None-Match — 304."""
    def __init__(self, responses: dict, etag: str | None = None):
        self.responses = responses
        self.etag = etag

    def ready_in(self, url) -> float:
        return 0.0

    async def get(self, url, etag=None, last_modified=None, language=None):
        if self.etag and etag == self.etag:
            return FetchResult(304, "", url, self.etag, None, b"", None)
        r = self.responses[url]
        if isinstance(r, Exception):
            raise r
        status, body = r
        return FetchResult(status, body.decode(), url, self.etag, None, body, "application/xml")


class Alerts:
    def __init__(self):
        self.sent: list[str] = []
        self.keys: list[str] = []

    async def send(self, key: str, text: str) -> None:
        self.sent.append(text)
        self.keys.append(key)


@pytest.fixture
def alerts():
    return Alerts()


@pytest.fixture
def policies(topic_id):
    return {topic_id: PollPolicy(max_age=MAX_AGE, empty_polls_alert=3, empty_polls_alert_must_not_miss=1)}


async def poll(conn, fetcher, now, alerts, policies) -> int:
    return await poll_due_sources(conn, fetcher, now, alerts.send, policies)


async def src(conn, source_id) -> dict:
    return dict(await conn.fetchrow("select * from sources where id=$1", source_id))


# --- save_items ---

async def test_first_poll_is_baseline(conn, source_id):
    n = await save_items(conn, source_id, [item("a"), item("b")], baseline=True, now=NOW, max_age=MAX_AGE)
    assert n == 0 and await count_status(conn, "skipped") == 2


async def test_old_items_skipped_and_duplicates_ignored(conn, source_id):
    old = item("old", published_at=NOW - timedelta(days=30))
    assert await save_items(conn, source_id, [item("a"), old], baseline=False, now=NOW, max_age=MAX_AGE) == 1
    assert await save_items(conn, source_id, [item("a")], baseline=False, now=NOW, max_age=MAX_AGE) == 0


async def test_keys_urls_and_future_dates(conn, source_id):
    long_key = "k" * 1500
    items = [item(long_key), item("", url=""), item("future", published_at=NOW + timedelta(days=1))]
    assert await save_items(conn, source_id, items, baseline=False, now=NOW, max_age=MAX_AGE) == 3
    rows = {r["title"]: r for r in await conn.fetch("select * from raw_items where source_id=$1", source_id)}
    assert rows[long_key]["external_key"].startswith("sha256:")
    assert rows[""]["external_key"].startswith("sha256:") and rows[""]["url_canonical"] is None
    assert rows["future"]["published_at"] == NOW


# --- poll_due_sources ---

async def test_silent_source_alerts_after_three_empty_polls(conn, source_id, alerts, policies):   # 
    await conn.execute("update sources set last_ok_at=$2 where id=$1", source_id, NOW - timedelta(days=1))
    fetcher = FakeFetcher({"https://example.com/feed": (200, EMPTY_FEED)})
    for i in range(3):
        assert await poll(conn, fetcher, NOW + timedelta(hours=i), alerts, policies) == 1
    assert (await src(conn, source_id))["fail_count"] == 3
    assert len(alerts.sent) == 1 and "пуст" in alerts.sent[-1]


async def test_must_not_miss_alerts_after_one_empty_poll(conn, source_id, alerts, policies):
    """Источник
    «нельзя пропускать» — аварийный алерт, владельцу сразу."""
    await conn.execute("update sources set must_not_miss=true where id=$1", source_id)
    await poll(conn, FakeFetcher({"https://example.com/feed": (200, EMPTY_FEED)}), NOW, alerts, policies)
    assert alerts.sent and "пуст" in alerts.sent[-1]
    assert alerts.keys == [f"must_not_miss:{source_id}:empty"] and is_emergency(alerts.keys[0])


async def test_ordinary_source_alert_goes_to_digest(conn, source_id, alerts, policies):
    for i in range(3):
        await poll(conn, FakeFetcher({"https://example.com/feed": (500, b"oops")}), NOW + timedelta(hours=i), alerts,
                   policies)
    assert alerts.keys == [f"source:{source_id}:error"] and not is_emergency(alerts.keys[0])


async def test_not_modified_is_not_empty(conn, source_id, alerts, policies):
    await conn.execute("update sources set must_not_miss=true, fail_count=2, last_ok_at=$2 where id=$1",
                       source_id, NOW - timedelta(days=1))
    await poll(conn, FakeFetcher({"https://example.com/feed": (304, b"")}), NOW, alerts, policies)
    s = await src(conn, source_id)
    assert s["fail_count"] == 0 and s["last_ok_at"] == NOW and not alerts.sent


async def test_fetch_error_increments_fail_count(conn, source_id, alerts, policies):
    await poll(conn, FakeFetcher({"https://example.com/feed": (500, b"oops")}), NOW, alerts, policies)
    s = await src(conn, source_id)
    assert s["fail_count"] == 1 and "500" in s["last_error"] and s["last_polled_at"] == NOW
    assert s["last_ok_at"] is None


async def test_first_good_poll_is_baseline_then_new(conn, source_id, alerts, policies):
    fetcher = FakeFetcher({"https://example.com/feed": (200, FEED)})
    await poll(conn, fetcher, NOW, alerts, policies)
    assert await count_status(conn, "skipped") == 1
    s = await src(conn, source_id)
    assert s["last_ok_at"] == NOW and s["fail_count"] == 0
    assert await poll(conn, fetcher, NOW + timedelta(minutes=10), alerts, policies) == 0   # ещё не пора


async def test_collector_exception_does_not_stop_other_sources(conn, topic_id, source_id, alerts, policies):
    other = await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes)"
        " values ($1, 'rss', 'https://other.example.org/feed', 'Other', 'official', 30) returning id", topic_id)
    fetcher = FakeFetcher({"https://example.com/feed": RuntimeError("boom"),
                           "https://other.example.org/feed": (200, FEED)})
    assert await poll(conn, fetcher, NOW, alerts, policies) == 2
    bad, good = await src(conn, source_id), await src(conn, other)
    assert bad["fail_count"] == 1 and "boom" in bad["last_error"]
    assert good["last_ok_at"] == NOW and good["fail_count"] == 0


async def test_empty_poll_drops_validators(conn, source_id, alerts, policies):
    await conn.execute("update sources set last_ok_at=$2 where id=$1", source_id, NOW - timedelta(days=1))
    fetcher = FakeFetcher({"https://example.com/feed": (200, EMPTY_FEED)}, etag='"v1"')
    await poll(conn, fetcher, NOW, alerts, policies)
    s = await src(conn, source_id)
    assert s["etag"] is None and s["last_modified"] is None and s["fail_count"] == 1
    await poll(conn, fetcher, NOW + timedelta(hours=1), alerts, policies)   # без If-None-Match: не 304
    assert (await src(conn, source_id))["fail_count"] == 2


async def test_host_retry_after_does_not_block_other_hosts(conn, topic_id, source_id, alerts, policies):
    slow = await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes)"
        " values ($1, 'rss', 'https://slow.example.org/feed', 'Slow', 'official', 30) returning id", topic_id)

    def handler(request):
        if request.url.host == "slow.example.org":
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(200, content=FEED)

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
    fetcher = Fetcher(httpx.AsyncClient(transport=httpx.MockTransport(handler)), {}, sleep=sleep)
    await fetcher.get("https://slow.example.org/other")              # хост под Retry-After 3600
    assert await poll(conn, fetcher, NOW, alerts, policies) == 1
    assert all(s <= 15 for s in sleeps)
    assert (await src(conn, source_id))["last_ok_at"] == NOW
    assert (await src(conn, slow))["last_polled_at"] is None         # остался «к опросу»


async def test_collect_timeout_is_poll_error(conn, source_id, alerts, policies):
    class Slow(FakeFetcher):
        async def get(self, url, etag=None, last_modified=None, language=None):
            await asyncio.sleep(1)
    await poll_due_sources(conn, Slow({}), NOW, alerts.send, policies, collect_timeout=0.01)
    s = await src(conn, source_id)
    assert s["fail_count"] == 1 and "таймаут" in s["last_error"]


async def test_page_watch_change_saved_with_snapshot(conn, topic_id, alerts, policies, monkeypatch):
    sid = await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes, config)"
        " values ($1, 'page_watch', 'https://example.com/page', 'Page', 'official', 30, $2::jsonb) returning id",
        topic_id, json.dumps({"selector": "main", "min_chars": 1}))
    page = lambda t: (200, PAGE.format(t).encode())    # noqa: E731
    snapshots = lambda: conn.fetchval("select count(*) from page_snapshots where source_id=$1", sid)   # noqa: E731

    await poll(conn, FakeFetcher({"https://example.com/page": page("v1")}), NOW, alerts, policies)
    assert await snapshots() == 1 and await count_status(conn, "new") == 0

    async def broken(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(ingest, "save_items", broken)
    await poll(conn, FakeFetcher({"https://example.com/page": page("v2")}), NOW + timedelta(hours=1), alerts, policies)
    assert await snapshots() == 1                     # снимок откатился вместе с элементами
    assert (await src(conn, sid))["fail_count"] == 1

    monkeypatch.undo()
    await poll(conn, FakeFetcher({"https://example.com/page": page("v2")}), NOW + timedelta(hours=2), alerts, policies)
    assert await snapshots() == 2 and await count_status(conn, "new") == 1


# --- alert_once ---

async def test_alert_not_sent_is_kept_and_does_not_block_budget_check(conn):
    """Telegram недоступен: разовый аварийный алерт не теряется — ложится в очередь с пометкой
    emergency, бот отправит его позже; служебный — исключение без метки, следующий вызов повторит. Проверка потолка
    перед запросами к API от сбоя алерта не падает."""
    from decimal import Decimal

    from app.llm.jobs import OPEN, STOP, HardCap, cap_state
    calls = []

    async def down(text):
        calls.append(text)
        raise RuntimeError("Telegram недоступен")
    assert await alert_once(conn, down, "pub_failed:1", "публикация 1 не ушла", timedelta(hours=6), now=NOW)
    assert not await alert_once(conn, down, "pub_failed:1", "публикация 1 не ушла", timedelta(hours=6), now=NOW)
    assert len(calls) == 1
    assert [tuple(r) for r in await conn.fetch("select key, text, emergency from alert_queue where sent_at is null")] \
        == [("pub_failed:1", "публикация 1 не ушла", True)]
    with pytest.raises(RuntimeError):
        await alert_once(conn, down, "stuck:stories:written", "a", timedelta(hours=6), now=NOW)
    with pytest.raises(RuntimeError):
        await alert_once(conn, down, "stuck:stories:written", "a", timedelta(hours=6), now=NOW)   # метки нет — повтор
    await conn.execute("insert into llm_jobs (kind, model, mode, deadline_at, cost_usd, updated_at) values"
                       " ('filter', 'claude-haiku-5-5', 'sync', $1, 5, $1)", NOW)
    assert await cap_state(conn, NOW, HardCap(Decimal("3")), down) == STOP
    assert await cap_state(conn, NOW, HardCap(), down) == OPEN


async def test_alert_once_respects_ttl(conn):
    sent = []

    async def send(text):
        sent.append(text)
    assert await alert_once(conn, send, "k", "a", timedelta(hours=6), now=NOW)
    assert not await alert_once(conn, send, "k", "b", timedelta(hours=6), now=NOW + timedelta(hours=1))
    assert await alert_once(conn, send, "k", "c", timedelta(hours=6), now=NOW + timedelta(hours=7))
    assert sent == ["a", "c"]


async def test_poll_sends_source_or_topic_language(conn, topic_id, source_id, alerts):
    """Опрос просит страницы на языке источника (config.accept_language), иначе — темы (http.accept_language)."""
    langs = {}

    class Recording(FakeFetcher):
        async def get(self, url, etag=None, last_modified=None, language=None):
            langs[url] = language
            return await super().get(url, etag, last_modified, language)
    other = await conn.fetchval(
        "insert into sources (topic_id, kind, url, name, trust, poll_minutes, config) values"
        " ($1, 'rss', 'https://example.org/uk', 'UK', 'secondary', 30, $2::jsonb) returning id", topic_id,
        json.dumps({"accept_language": "uk"}))
    feeds = {"https://example.com/feed": (200, EMPTY_FEED), "https://example.org/uk": (200, EMPTY_FEED)}
    policy = {topic_id: PollPolicy(max_age=MAX_AGE, empty_polls_alert=3, empty_polls_alert_must_not_miss=1,
                                   accept_language="es")}
    assert await poll(conn, Recording(feeds), NOW, alerts, policy) == 2 and other
    assert langs == {"https://example.com/feed": "es", "https://example.org/uk": "uk"}

