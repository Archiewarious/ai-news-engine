import asyncio
import time
from email.utils import formatdate

import httpx
import pytest

from app.http import Fetcher


def fake_sleep(sleeps):
    async def sleep(seconds):
        sleeps.append(seconds)
    return sleep


def make_fetcher(responses=None, sleep=None, intervals=None, requests=None, handler=None,
                 clock=lambda: 1000.0, **kw):
    """Fetcher на MockTransport: отдаёт responses по порядку (по умолчанию — 200), часы стоят."""
    queue = list(responses or [])

    def default_handler(request):
        if requests is not None:
            requests.append(request)
        return queue.pop(0) if queue else httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler or default_handler))
    return Fetcher(client, intervals or {}, clock=clock, sleep=sleep or fake_sleep([]), **kw)


async def test_fetcher_waits_between_requests_to_same_host():
    sleeps = []; f = make_fetcher(sleep=fake_sleep(sleeps), intervals={"www.reddit.com": 60})
    await f.get("https://www.reddit.com/r/a/.rss"); await f.get("https://www.reddit.com/r/b/.rss")
    assert sleeps and sleeps[-1] >= 59


async def test_fetcher_respects_retry_after_on_429():   # 
    f = make_fetcher(responses=[httpx.Response(429, headers={"Retry-After": "120"}), httpx.Response(200)])
    r1 = await f.get("https://www.reddit.com/r/a/.rss"); assert r1.status == 429
    sleeps = []; f.sleep = fake_sleep(sleeps); await f.get("https://www.reddit.com/r/b/.rss")
    assert sleeps[-1] >= 119


async def test_fetcher_does_not_wait_for_other_host():
    sleeps = []; f = make_fetcher(sleep=fake_sleep(sleeps), intervals={"www.reddit.com": 60})
    await f.get("https://www.reddit.com/r/a/.rss"); await f.get("https://example.com/feed")
    assert sleeps == []


async def test_fetcher_sends_conditional_headers_and_returns_304():
    requests = []
    f = make_fetcher(responses=[httpx.Response(304, headers={"ETag": '"v2"'})], requests=requests)
    r = await f.get("https://example.com/feed", etag='"v1"', last_modified="Sat, 25 Oct 2026 10:00:00 GMT")
    assert r.status == 304 and r.etag == '"v2"' and r.url == "https://example.com/feed"
    h = requests[0].headers
    assert h["If-None-Match"] == '"v1"' and h["If-Modified-Since"] == "Sat, 25 Oct 2026 10:00:00 GMT"
    assert h["User-Agent"].startswith("AINewsEngine/1.0")


async def next_sleep_after_429(headers, **kw):
    """Пауза перед следующим запросом к хосту после ответа 429 с данными заголовками."""
    f = make_fetcher(responses=[httpx.Response(429, headers=headers)], **kw)
    await f.get("https://example.com/a")
    sleeps = []; f.sleep = fake_sleep(sleeps); await f.get("https://example.com/b")
    return sleeps[-1]


@pytest.mark.parametrize("value", [None, "soon", "inf", "1e309", "nan"])
async def test_retry_after_missing_or_garbage_waits_at_least_60(value):
    headers = {} if value is None else {"Retry-After": value}
    assert await next_sleep_after_429(headers) == 60


async def test_retry_after_http_date():
    when = formatdate(time.time() + 120, usegmt=True)
    assert 118 <= await next_sleep_after_429({"Retry-After": when}) <= 121


async def test_retry_after_is_capped():
    assert await next_sleep_after_429({"Retry-After": "99999999"}) == 3600
    assert await next_sleep_after_429({"Retry-After": "99999999"}, max_retry_after=600) == 600


async def test_retry_after_negative_is_zero():
    assert await next_sleep_after_429({"Retry-After": "-5"}) == 2.0      # только обычная пауза


async def test_fetcher_host_key_ignores_www_and_case():
    sleeps = []; f = make_fetcher(sleep=fake_sleep(sleeps), intervals={"WWW.Reddit.com": 60})
    await f.get("https://reddit.com/r/a/.rss"); await f.get("https://www.REDDIT.com/r/b/.rss")
    assert sleeps == [60]


async def test_fetcher_redirect_sets_pause_for_final_host():
    def handler(request):
        if request.url.host == "old.example.com":
            return httpx.Response(301, headers={"Location": "https://new.example.com/feed"})
        return httpx.Response(200)

    sleeps = []
    f = make_fetcher(handler=handler, sleep=fake_sleep(sleeps), intervals={"new.example.com": 30})
    r = await f.get("https://old.example.com/feed")
    assert r.url == "https://new.example.com/feed"
    await f.get("https://new.example.com/other")
    assert sleeps == [30]


async def test_fetcher_no_sleep_when_interval_passed():
    now = [1000.0]; sleeps = []
    f = make_fetcher(sleep=fake_sleep(sleeps), intervals={"example.com": 60}, clock=lambda: now[0])
    await f.get("https://example.com/a")
    now[0] += 61
    await f.get("https://example.com/b")
    assert sleeps == []


async def test_fetcher_pause_set_after_network_error():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200)

    sleeps = []
    f = make_fetcher(handler=handler, sleep=fake_sleep(sleeps), intervals={"example.com": 60})
    with pytest.raises(httpx.ConnectError):
        await f.get("https://example.com/a")
    await f.get("https://example.com/b")
    assert sleeps == [60]


async def test_fetcher_parallel_requests_to_same_host_are_spaced():
    sleeps = []; f = make_fetcher(sleep=fake_sleep(sleeps), intervals={"example.com": 60})
    await asyncio.gather(f.get("https://example.com/a"), f.get("https://example.com/b"))
    assert sleeps == [60]


async def test_ready_in_reports_host_pause():
    now = [1000.0]
    f = make_fetcher(responses=[httpx.Response(429, headers={"Retry-After": "120"})], clock=lambda: now[0])
    assert f.ready_in("https://www.reddit.com/r/a/.rss") == 0
    await f.get("https://reddit.com/r/a/.rss")
    assert f.ready_in("https://www.reddit.com/r/b/.rss") == 120 and f.ready_in("https://example.com/") == 0
    now[0] += 200
    assert f.ready_in("https://reddit.com/x") == 0


async def test_fetch_result_keeps_raw_bytes_and_content_type():
    body = '<?xml version="1.0" encoding="windows-1251"?><rss/>'.encode("cp1251") + "Привет".encode("cp1251")
    f = make_fetcher(responses=[httpx.Response(200, content=body, headers={"Content-Type": "text/xml"})])
    r = await f.get("https://example.com/feed")
    assert r.content == body and r.content_type == "text/xml"
    r2 = await make_fetcher(responses=[httpx.Response(204)]).get("https://example.com/feed")
    assert r2.content == b"" and r2.content_type is None


async def test_body_longer_than_limit_is_not_read():
    """Предел тела ответа: длиннее body_max — ResponseTooLarge (это httpx.HTTPError — его ловят
    все вызывающие), а не весь файл в память."""
    from app.http import ResponseTooLarge
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 5000)))
    f = Fetcher(client, {}, clock=lambda: 0.0, sleep=fake_sleep([]), body_max=4096)
    with pytest.raises(httpx.HTTPError) as e:
        await f.get("https://big.example/file")
    assert isinstance(e.value, ResponseTooLarge)
    small = Fetcher(client, {}, clock=lambda: 0.0, sleep=fake_sleep([]), body_max=5000)
    r = await small.get("https://big.example/file")
    assert r.content == b"x" * 5000 and r.text == "x" * 5000


@pytest.mark.parametrize("url", ["http://127.0.0.1/admin", "http://10.0.0.5/", "http://169.254.169.254/latest/meta-data",
                                 "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://192.168.1.1/", "file:///etc/passwd",
                                 "http://224.0.0.1/"])
async def test_private_addresses_are_not_fetched(url):
    """Адреса берутся из чужих страниц и ответов модели: в частную сеть и к служебным адресам облака запрос не
    уходит."""
    from app.http import BlockedAddress
    requests = []
    f = make_fetcher(requests=requests)
    with pytest.raises(BlockedAddress):
        await f.get(url)
    assert requests == []


async def test_name_resolving_to_private_address_is_blocked():
    from app.http import BlockedAddress

    async def resolve(host):
        return {"intranet.example.com": ["10.1.2.3"], "dual.example.com": ["93.184.216.34", "127.0.0.1"]}.get(
            host, ["93.184.216.34"])
    requests = []
    f = make_fetcher(requests=requests, resolve=resolve)
    for url in ("https://intranet.example.com/", "https://dual.example.com/"):
        with pytest.raises(BlockedAddress):
            await f.get(url)
    assert (await f.get("https://public.example.com/")).status == 200 and len(requests) == 1


async def test_redirect_to_private_address_is_blocked():
    """Редирект проверяется так же: публичная страница не уведёт запрос в частную сеть."""
    from app.http import BlockedAddress
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
    f = make_fetcher(handler=handler)
    with pytest.raises(BlockedAddress):
        await f.get("https://public.example.com/go")
    assert requests == ["https://public.example.com/go"]


async def test_dns_failure_is_connect_error_with_gaierror():
    import socket

    async def resolve(host):
        raise socket.gaierror(-2, "Name or service not known")
    with pytest.raises(httpx.ConnectError) as e:
        await make_fetcher(resolve=resolve).get("https://nowhere.example/")
    assert isinstance(e.value.__cause__, socket.gaierror)


async def test_wait_after_429_does_not_hold_host_lock():
    """Ожидание после 429 (Retry-After до часа) — вне замка хоста: замок свободен, пока запрос ждёт."""
    release = asyncio.Event()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        await release.wait()
    f = make_fetcher(responses=[httpx.Response(429, headers={"Retry-After": "600"})], sleep=sleep)
    assert (await f.get("https://busy.example.com/a")).status == 429
    task = asyncio.create_task(f.get("https://busy.example.com/b"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert waits == [600.0] and not f._locks["busy.example.com"].locked()
    release.set()
    assert (await task).status == 200


async def test_pages_are_requested_in_english():
    """Без Accept-Language сайты отдают язык по IP сервера: Gemini release notes — по-немецки, даты «29. Okt. 2026»
    parse_date не понимает."""
    requests = []
    await make_fetcher(requests=requests).get("https://gemini.example/release-notes/")
    assert requests[0].headers["Accept-Language"] == "en"

