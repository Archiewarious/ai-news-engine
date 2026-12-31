"""Публикатор: проверка перед отправкой, «не больше одного раза», 429, dry_run, закрытие историй."""
import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.methods import SendMessage

from app.http import BlockedAddress, FetchResult, host_key
from app.passport import load_passport, sync_passport
from app.publish.runner import (LINK_RETRY, LINK_WAIT_MAX, URGENT_LINK_RETRY, PublishDeps, finish_stories,
                                publish_due, recover_sending)
from tests.demo_topic import DEFAULTS, write_topic

NOW = datetime(2026, 11, 2, 7, 0, 30, tzinfo=UTC)       # 09:00:30 в Киеве
SLOT = datetime(2026, 11, 2, 7, 0, tzinfo=UTC)
TEST_CHAT = -1009876
PRIMARY = "https://chef.example.com/post?a=1&b=2"
IMAGE = "https://chef.example.com/img.jpg"
JPEG = b"\xff\xd8\xff" + b"0" * 100
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 100
UK = "<b>Новий рецепт</b> борщу: що в ньому змінилося і як його приготувати вдома вже сьогодні."


class FakeSender:
    def __init__(self):
        self.calls = 0
        self.last_image = self.last_chat = self.last_loud = None
        self.raise_before_send: Exception | None = None
        self.raise_after_send: Exception | None = None

    async def __call__(self, chat_id, html, image, preview_url, loud) -> int:
        if self.raise_before_send:
            raise self.raise_before_send
        self.calls += 1
        self.last_chat, self.last_image, self.last_loud = chat_id, image, loud
        if self.raise_after_send:
            raise self.raise_after_send
        return 500 + self.calls


class FakeFetcher:
    """pages: url → (статус, тело[, адрес после редиректов]) или исключение; waits: url → ready_in. Битый адрес, как
    у настоящего Fetcher, — ValueError из host_key."""
    def __init__(self, pages: dict | None = None, waits: dict[str, float] | None = None):
        self.pages = {PRIMARY: (200, b"<html>ok</html>"), IMAGE: (200, JPEG), **(pages or {})}
        self.waits = waits or {}
        self.got: list[str] = []

    def ready_in(self, url) -> float:
        host_key(url)
        return self.waits.get(url, 0.0)

    async def get(self, url, etag=None, last_modified=None, language=None):
        self.got.append(url)
        host_key(url)
        if url not in self.pages:
            raise httpx.ConnectError("нет")
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        status, body, *final = page
        return FetchResult(status, "", final[0] if final else url, None, None, body, None)


def dns_error(errno: int = socket.EAI_NONAME) -> httpx.ConnectError:
    """Как в app.http.Fetcher._check_public: socket.gaierror в причине httpx.ConnectError. Код ошибки — из socket:
    на Windows и Linux числа разные."""
    try:
        try:
            raise socket.gaierror(errno, "Name or service not known")
        except socket.gaierror as e:
            raise httpx.ConnectError(f"chef.example.com: getaddrinfo: {e}") from e
    except httpx.ConnectError as e:
        return e


class Alerts(list):
    async def __call__(self, text: str) -> None:
        self.append(text)


@pytest.fixture
def fake_sender():
    return FakeSender()


@pytest.fixture
def alerts():
    return Alerts()


def deps(sender, fetcher=None, alerts=None, mode="dry_run") -> PublishDeps:
    return PublishDeps(send=sender, fetcher=fetcher or FakeFetcher(), alert=alerts if alerts is not None else Alerts(),
                       mode=mode, test_chat_id=TEST_CHAT)


@pytest.fixture
async def tid(conn, tmp_path):
    return await sync_passport(conn, load_passport(write_topic(tmp_path), DEFAULTS))


async def channel(conn, tid, lang="uk") -> int:
    return await conn.fetchval("select id from channels where topic_id = $1 and lang = $2 and platform = 'telegram'",
                               tid, lang)


async def make_pub(conn, tid, *, text=UK, planned_at=SLOT, status="planned", sent_at=None, image=IMAGE,
                   fresh_until=NOW + timedelta(hours=12), story_status="approved", lang="uk", primary=PRIMARY,
                   urgent=False) -> int:
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, primary_url, image_url, fresh_until, urgent)"
        " values ($1, $2, 'Борщ', 'recipe', $3, $4, $5, $6) returning id", tid, story_status, primary, image,
        fresh_until, urgent)
    did = await conn.fetchval("insert into drafts (story_id, lang, status, telegram_html) values ($1, $2, 'approved', $3)"
                              " returning id", sid, lang, text)
    return await conn.fetchval(
        "insert into publications (draft_id, channel_id, status, planned_at, loud, sent_at) values ($1, $2, $3, $4,"
        " true, $5) returning id", did, await channel(conn, tid, lang), status, planned_at, sent_at)


@pytest.fixture
async def due_pub(conn, tid):
    return await make_pub(conn, tid)


@pytest.fixture
async def due_pub_with_webp(conn, tid):
    return await make_pub(conn, tid, image="https://chef.example.com/img.webp")


async def status(conn, pid) -> str:
    return await conn.fetchval("select status from publications where id = $1", pid)


async def planned_at(conn, pid) -> datetime:
    return await conn.fetchval("select planned_at from publications where id = $1", pid)


async def story_status(conn, pid) -> str:
    return await conn.fetchval("select s.status from publications p join drafts d on d.id = p.draft_id"
                               " join stories s on s.id = d.story_id where p.id = $1", pid)


async def test_ok_sends_once_with_image_and_permalink(conn, due_pub, fake_sender):
    assert await publish_due(conn, deps(fake_sender), NOW) == 1
    row = await conn.fetchrow("select * from publications where id = $1", due_pub)
    assert row["status"] == "sent" and row["external_id"] == "501" and row["sent_at"] is not None
    assert row["permalink"] == "dryrun:https://t.me/c/9876/501"   # dry_run: ссылка на тестовый чат с меткой
    assert fake_sender.last_image == JPEG and fake_sender.last_loud is True


async def test_webp_image_url_is_converted_to_jpeg(conn, due_pub_with_webp, fake_sender):     # 
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (900, 500), "#336699").save(out, "WEBP")
    fetcher = FakeFetcher({"https://chef.example.com/img.webp": (200, out.getvalue())})
    await publish_due(conn, deps(fake_sender, fetcher), NOW)
    assert fake_sender.last_image[:2] == bytes([0xFF, 0xD8]) and await status(conn, due_pub_with_webp) == "sent"


async def test_broken_image_fails_with_alert_not_text_only(conn, due_pub_with_webp, fake_sender, alerts):
    fetcher = FakeFetcher({"https://chef.example.com/img.webp": (200, WEBP)})                 # не картинка
    await publish_due(conn, deps(fake_sender, fetcher, alerts), NOW)
    assert fake_sender.calls == 0 and await status(conn, due_pub_with_webp) == "failed"
    assert alerts and "картинка поста недоступна" in alerts[0]


async def test_unreachable_image_fails_with_alert(conn, tid, fake_sender, alerts):
    pid = await make_pub(conn, tid, image="https://cdn.example.com/403.jpg")
    await publish_due(conn, deps(fake_sender, FakeFetcher({"https://cdn.example.com/403.jpg": (403, b"")}), alerts), NOW)
    assert fake_sender.calls == 0 and await status(conn, pid) == "failed" and alerts


async def test_missing_language_file_fails_not_text_only(conn, tid, fake_sender, alerts):
    pid = await make_pub(conn, tid, image=None)
    await conn.execute("update drafts set image_path = '/nonexistent/card.png'")
    await publish_due(conn, deps(fake_sender, alerts=alerts), NOW)
    assert fake_sender.calls == 0 and await status(conn, pid) == "failed" and alerts


async def test_no_image_at_all_sends_text(conn, tid, fake_sender):
    pid = await make_pub(conn, tid, image=None)
    await publish_due(conn, deps(fake_sender), NOW)
    assert fake_sender.calls == 1 and fake_sender.last_image is None and await status(conn, pid) == "sent"


async def test_sent_once(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender), NOW); await publish_due(conn, deps(fake_sender), NOW)
    assert fake_sender.calls == 1 and await status(conn, due_pub) == "sent"


async def test_crash_after_send_leaves_unknown(conn, due_pub, fake_sender, alerts):
    """Обрыв после отправки — `unknown` без алерта: её разбирает resolve_unknown по ленте канала (tests/db/test_unknown.py)."""
    fake_sender.raise_after_send = httpx.ReadTimeout("x")
    await publish_due(conn, deps(fake_sender, alerts=alerts), NOW)
    assert await status(conn, due_pub) == "unknown" and alerts == []


async def test_429_replans(conn, due_pub, fake_sender):          # 
    fake_sender.raise_before_send = TelegramRetryAfter(method=SendMessage(chat_id=1, text="x"), message="Flood",
                                                       retry_after=30)
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, due_pub) == "planned" and await planned_at(conn, due_pub) == NOW + timedelta(seconds=30)


async def test_forbidden_fails_with_alert(conn, due_pub, fake_sender, alerts):
    fake_sender.raise_before_send = TelegramForbiddenError(method=SendMessage(chat_id=1, text="x"),
                                                           message="bot was kicked")
    await publish_due(conn, deps(fake_sender, alerts=alerts), NOW)
    assert await status(conn, due_pub) == "failed" and alerts


async def test_dry_run_goes_to_test_chat(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender), NOW)
    assert fake_sender.last_chat == TEST_CHAT


async def test_unknown_mode_goes_to_test_chat(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender, mode="Live "), NOW)
    assert fake_sender.last_chat == TEST_CHAT


async def test_live_goes_to_channel(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender, mode="live"), NOW)
    assert fake_sender.last_chat == "-1001"
    assert await conn.fetchval("select permalink from publications where id = $1", due_pub) == "https://t.me/demo_uk/501"


@pytest.mark.parametrize("bad", [BlockedAddress("не http(s) или нет хоста"), httpx.InvalidURL("битый адрес")],
                         ids=["blocked", "invalid"])
async def test_link_that_never_opens_fails_without_sending(conn, due_pub, fake_sender, alerts, bad):
    """`failed` по ссылке — только адрес, который не откроется никогда: не http(s), непубличный хост, битый URL."""
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: bad}), alerts), NOW)
    row = await conn.fetchrow("select status, error from publications where id = $1", due_pub)
    assert row["status"] == "failed" and fake_sender.calls == 0
    why = f"адрес не годится ({type(bad).__name__})"           # конкретная причина, а не общая фраза
    assert why in row["error"] and len(alerts) == 1 and why in alerts[0]


async def test_broken_address_fails_only_its_publication(conn, tid, fake_sender, alerts):
    """Адрес, на котором urlsplit бросает ValueError, не роняет проход: его публикация — failed, остальные идут."""
    broken = await make_pub(conn, tid, primary="https://[x", image=None)
    good = await make_pub(conn, tid, text="<b>Інший рецепт</b>: вареники з вишнею, які готуються за пів години"
                                          " і смакують навіть холодними.")
    await publish_due(conn, deps(fake_sender, FakeFetcher(), alerts), NOW)
    assert await status(conn, broken) == "failed" and await status(conn, good) == "sent"
    assert "адрес не годится (ValueError)" in await conn.fetchval("select error from publications where id = $1",
                                                                  broken)


async def test_inactive_channel_fails(conn, tid, due_pub, fake_sender):
    await conn.execute("update channels set active = false where id = $1", await channel(conn, tid))
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, due_pub) == "failed" and fake_sender.calls == 0


async def test_pause_holds_without_failing(conn, tid, due_pub, fake_sender):
    await conn.execute("update channels set paused = true where id = $1", await channel(conn, tid))
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0
    await conn.execute("insert into settings (key, value) values ('paused', 'true')")
    await conn.execute("update channels set paused = false")
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0


async def test_duplicate_in_channel_fails(conn, tid, fake_sender):
    await make_pub(conn, tid, status="sent", sent_at=NOW - timedelta(days=1), planned_at=NOW - timedelta(days=1),
                   story_status="published")
    pid = await make_pub(conn, tid, text=UK + " ")
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, pid) == "failed" and fake_sender.calls == 0


async def test_stale_fresh_is_replanned(conn, tid, fake_sender):
    pid = await make_pub(conn, tid, planned_at=NOW - timedelta(minutes=20))
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, pid) == "planned" and await planned_at(conn, pid) > NOW and fake_sender.calls == 0


@pytest.mark.parametrize("loud", [True, False])
async def test_stale_urgent_keeps_sound(conn, tid, fake_sender, loud):   # звук срочного — от главреда
    pid = await make_pub(conn, tid, planned_at=NOW - timedelta(minutes=20))
    await conn.execute("update publications set loud = $2 where id = $1", pid, loud)
    await conn.execute("update stories s set urgent = true from drafts d, publications p"
                       " where p.id = $1 and d.id = p.draft_id and s.id = d.story_id", pid)
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, pid) == "planned" and await planned_at(conn, pid) == NOW
    assert await conn.fetchval("select loud from publications where id = $1", pid) is loud


async def test_stale_quiet_stays_quiet(conn, tid, fake_sender):   # упущенный тихий слот не становится громким
    pid = await make_pub(conn, tid, planned_at=NOW - timedelta(minutes=20))
    await conn.execute("update publications set loud = false where id = $1", pid)
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, pid) == "planned" and await planned_at(conn, pid) > NOW
    assert await conn.fetchval("select loud from publications where id = $1", pid) is False


async def test_stale_not_fresh_expires(conn, tid, fake_sender):
    pid = await make_pub(conn, tid, planned_at=NOW - timedelta(minutes=20), fresh_until=NOW - timedelta(minutes=1))
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, pid) == "expired" and fake_sender.calls == 0


async def test_finish_stories(conn, tid):
    sent = await make_pub(conn, tid, status="sent", sent_at=NOW)
    gone = await make_pub(conn, tid, status="expired")
    waiting = await make_pub(conn, tid, status="planned")
    unsure = await make_pub(conn, tid, status="unknown")
    assert await finish_stories(conn, NOW) == 2
    assert await story_status(conn, sent) == "published" and await story_status(conn, gone) == "expired"
    assert await story_status(conn, waiting) == "approved" and await story_status(conn, unsure) == "approved"
    assert await conn.fetchval("select published_at from stories s join drafts d on d.story_id = s.id"
                               " join publications p on p.draft_id = d.id where p.id = $1", sent) == NOW


async def test_finish_after_publish(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender), NOW)
    await finish_stories(conn, NOW)
    assert await story_status(conn, due_pub) == "published"


async def _two_sending(conn, tid) -> tuple[int, int]:
    old = await make_pub(conn, tid, status="sending")
    young = await make_pub(conn, tid, status="sending")
    await conn.execute("update publications set updated_at = $2 where id = $1", old, NOW - timedelta(minutes=6))
    await conn.execute("update publications set updated_at = $2 where id = $1", young, NOW - timedelta(seconds=30))
    return old, young


async def test_recover_sending_on_start_takes_all(conn, tid):
    old, young = await _two_sending(conn, tid)
    assert await recover_sending(conn, NOW) == 2
    assert await status(conn, old) == "unknown" and await status(conn, young) == "unknown"


async def test_recover_sending_periodic_takes_stuck_only(conn, tid):
    old, young = await _two_sending(conn, tid)
    assert await recover_sending(conn, NOW, older_than=timedelta(minutes=5)) == 1
    assert await status(conn, old) == "unknown" and await status(conn, young) == "sending"


@pytest.mark.parametrize("code", [401, 403, 429, 503])
async def test_antibot_link_is_alive(conn, due_pub, fake_sender, code):
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (code, b"")})), NOW)
    assert await status(conn, due_pub) == "sent" and fake_sender.calls == 1


async def test_link_timeout_waits_next_pass(conn, due_pub, fake_sender):
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: httpx.ReadTimeout("x")})), NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0
    await publish_due(conn, deps(fake_sender), NOW)
    assert await status(conn, due_pub) == "sent"


@pytest.mark.parametrize("error, why", [
    ((404, b""), "ответ 404"), ((410, b""), "ответ 410"), (dns_error(), "нет такого хоста"),
    (dns_error(socket.EAI_AGAIN), "ConnectError"), (httpx.ReadTimeout("x"), "ReadTimeout"),
    (httpx.RemoteProtocolError("x"), "RemoteProtocolError")],
    ids=["404", "410", "nxdomain", "eai_again", "timeout", "disconnect"])
async def test_link_not_alive_waits_then_sends(conn, due_pub, fake_sender, alerts, error, why):
    """Свежая официальная статья первые часы отдаёт 404, и посты стали failed навсегда. Первоисточник
    не открылся — пост остаётся planned, сайт проверяется не каждый проход (30 с), а раз в LINK_RETRY; ожил — пост
    уходит. Об ожидании — одна служебная строка на публикацию, не аварийный алерт."""
    d = deps(fake_sender, FakeFetcher({PRIMARY: error}), alerts)
    await publish_due(conn, d, NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0
    assert len(alerts) == 1 and f"Публикация {due_pub}" in alerts[0] and why in alerts[0]
    assert await conn.fetchval("select count(*) from settings where key = $1", f"alert:link_wait:{due_pub}") == 1
    d.fetcher.got.clear()
    await publish_due(conn, d, NOW + timedelta(seconds=30))
    assert PRIMARY not in d.fetcher.got and await status(conn, due_pub) == "planned"
    await publish_due(conn, d, NOW + LINK_RETRY)
    assert PRIMARY in d.fetcher.got and await status(conn, due_pub) == "planned" and len(alerts) == 1
    d.fetcher.pages[PRIMARY] = (200, b"<html>ok</html>")
    await publish_due(conn, d, NOW + 2 * LINK_RETRY)
    assert await status(conn, due_pub) == "sent" and fake_sender.calls == 1


@pytest.mark.parametrize("stub", [503, 403])
async def test_after_dead_answer_only_2xx_sends(conn, due_pub, fake_sender, alerts, stub):
    """Статью удалили: сайт ответил 404, пост ждёт; потом сайт отдаёт 503 или 403-заглушку — это не «ожила», пост
    по-прежнему ждёт. Отправляет только ответ 2xx."""
    d = deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts)
    await publish_due(conn, d, NOW)
    d.fetcher.pages[PRIMARY] = (stub, b"")
    await publish_due(conn, d, NOW + LINK_RETRY)
    assert PRIMARY in d.fetcher.got and await status(conn, due_pub) == "planned" and fake_sender.calls == 0
    d.fetcher.pages[PRIMARY] = (200, b"<html>ok</html>")
    await publish_due(conn, d, NOW + 2 * LINK_RETRY)
    assert await status(conn, due_pub) == "sent" and fake_sender.calls == 1


async def test_primary_redirected_to_home_waits(conn, due_pub, fake_sender, alerts):
    """Адрес статьи уводит на главную страницу сайта — статьи нет: пост ждёт, а не уходит со ссылкой на главную."""
    d = deps(fake_sender, FakeFetcher({PRIMARY: (200, b"<html>home</html>", "https://chef.example.com/")}), alerts)
    await publish_due(conn, d, NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0 and "главную" in alerts[0]
    d.fetcher.pages[PRIMARY] = (200, b"<html>ok</html>")
    await publish_due(conn, d, NOW + LINK_RETRY)
    assert await status(conn, due_pub) == "sent"


async def test_wait_for_primary_ends_after_limit_even_after_restart(conn, tid, fake_sender, alerts):
    """Свежесть — две недели (tip), первоисточник отвечает 404: пост ждёт не дольше LINK_WAIT_MAX от первого провала,
    потом expired с причиной и служебный алерт. Время первого провала переживает перезапуск воркера."""
    pid = await make_pub(conn, tid, fresh_until=NOW + timedelta(days=14))
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts), NOW)
    assert await status(conn, pid) == "planned" and len(alerts) == 1
    for later in (LINK_WAIT_MAX - timedelta(hours=1), LINK_WAIT_MAX + timedelta(minutes=1)):
        await conn.execute("update publications set planned_at = $2 where id = $1", pid, NOW + later)   # перенос
        await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts), NOW + later)
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    hours = int(LINK_WAIT_MAX.total_seconds() // 3600)
    assert row["status"] == "expired" and row["error"] == f"первоисточник не открылся за {hours} ч: ответ 404"
    assert len(alerts) == 2 and f"Публикация {pid}" in alerts[1] and row["error"] in alerts[1]
    assert await conn.fetchval("select count(*) from settings where key like 'alert:pub_%'") == 0   # не аварийный
    await finish_stories(conn, NOW + LINK_WAIT_MAX + timedelta(minutes=2))
    await publish_due(conn, deps(fake_sender), NOW + LINK_WAIT_MAX + timedelta(minutes=2))
    assert await conn.fetchval("select count(*) from settings where key like 'primary_wait:%'") == 0


async def test_urgent_rechecks_primary_soon(conn, tid, fake_sender):
    """Срочное после сбоя первоисточника перепроверяется через URGENT_LINK_RETRY, а не через LINK_RETRY."""
    pid = await make_pub(conn, tid, urgent=True)
    d = deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}))
    await publish_due(conn, d, NOW)
    d.fetcher.pages[PRIMARY] = (200, b"<html>ok</html>")
    await publish_due(conn, d, NOW + URGENT_LINK_RETRY)
    assert await status(conn, pid) == "sent" and URGENT_LINK_RETRY <= timedelta(seconds=60)


@pytest.mark.parametrize("error, why", [((404, b""), "ответ 404"),
                                        (httpx.ReadTimeout("x"), "не открылась (ReadTimeout)")], ids=["404", "timeout"])
async def test_link_down_until_freshness_ends_expires(conn, tid, fake_sender, alerts, error, why):
    """Первоисточник не открылся до конца окна свежести: публикация expired с причиной, а не failed."""
    pid = await make_pub(conn, tid, fresh_until=NOW + timedelta(minutes=8))
    d = deps(fake_sender, FakeFetcher({PRIMARY: error}), alerts)
    await publish_due(conn, d, NOW)
    await publish_due(conn, d, NOW + LINK_RETRY)
    assert await status(conn, pid) == "planned"
    await publish_due(conn, d, NOW + timedelta(minutes=9))
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    assert row["status"] == "expired" and fake_sender.calls == 0
    assert row["error"] == f"первоисточник не открылся до конца свежести: {why}"


async def test_host_on_pause_skips_without_fetch(conn, due_pub, fake_sender, alerts):
    """Хост на паузе — не провал первоисточника: пост ждёт без запроса и без алерта «ждёт первоисточник»."""
    fetcher = FakeFetcher(waits={IMAGE: 60})
    await publish_due(conn, deps(fake_sender, fetcher, alerts), NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0 and fetcher.got == [] and alerts == []


async def test_unknown_stops_pass(conn, tid, fake_sender, alerts):
    first = await make_pub(conn, tid)
    second = await make_pub(conn, tid, text="<b>Інший рецепт</b>: вареники з вишнею, які готуються за пів години"
                                            " і смакують навіть холодними.")
    fake_sender.raise_after_send = httpx.ReadTimeout("x")
    await publish_due(conn, deps(fake_sender, alerts=alerts), NOW)
    assert await status(conn, first) == "unknown" and await status(conn, second) == "planned"
    assert fake_sender.calls == 1


async def test_unauthorized_stops_pass_keeps_planned(conn, tid, fake_sender, alerts):
    first = await make_pub(conn, tid)
    second = await make_pub(conn, tid, text="<b>Інший рецепт</b>: вареники з вишнею, які готуються за пів години"
                                            " і смакують навіть холодними.")
    fake_sender.raise_before_send = TelegramUnauthorizedError(method=SendMessage(chat_id=1, text="x"),
                                                              message="Unauthorized")
    await publish_due(conn, deps(fake_sender, alerts=alerts), NOW)
    assert await status(conn, first) == "planned" and await status(conn, second) == "planned"
    assert any("401" in a for a in alerts)


async def test_dry_run_send_is_not_a_duplicate(conn, tid, fake_sender):
    old = await make_pub(conn, tid, status="sent", sent_at=NOW - timedelta(days=1), planned_at=NOW - timedelta(days=1),
                         story_status="published")
    await conn.execute("update publications set permalink = 'dryrun:https://t.me/c/9876/1' where id = $1", old)
    pid = await make_pub(conn, tid, text=UK + " ")
    await publish_due(conn, deps(fake_sender, mode="live"), NOW)
    assert await status(conn, pid) == "sent"


async def test_language_image_file_beats_story_image(conn, tid, fake_sender, tmp_path):
    """Картинка языка канала (drafts.image_path) — раньше общей картинки истории и её адреса."""
    pid = await make_pub(conn, tid)
    file = tmp_path / "card_uk.png"
    file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 50)
    await conn.execute("update drafts set image_path = $1", str(file))
    fetcher = FakeFetcher()
    await publish_due(conn, deps(fake_sender, fetcher), NOW)
    assert fake_sender.last_image == file.read_bytes() and IMAGE not in fetcher.got and await status(conn, pid) == "sent"


async def test_dry_run_send_does_not_take_slot_on_replan(conn, tid, fake_sender):
    """Упущенный слот перепланируется без учёта dry_run-отправок (тестовый чат — не канал)."""
    old = await make_pub(conn, tid, status="sent", sent_at=SLOT, story_status="published")
    await conn.execute("update publications set permalink = 'dryrun:https://t.me/c/9876/1' where id = $1", old)
    pid = await make_pub(conn, tid, planned_at=NOW - timedelta(minutes=20))
    await publish_due(conn, deps(fake_sender), NOW)
    row = await conn.fetchrow("select status, planned_at, loud from publications where id = $1", pid)
    assert (row["status"], row["planned_at"], row["loud"]) == ("planned", datetime(2026, 11, 2, 17, 0, tzinfo=UTC), True)


async def test_unapproved_draft_is_not_sent(conn, tid, fake_sender, alerts):
    """Публикация уходит только с одобренным черновиком."""
    pid = await make_pub(conn, tid)
    await conn.execute("update drafts set status = 'passed' where id = (select draft_id from publications where id = $1)",
                       pid)
    assert await publish_due(conn, deps(fake_sender, alerts=alerts), NOW) == 0
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    assert fake_sender.calls == 0 and row["status"] == "failed" and "черновик в статусе passed" in row["error"]


# Первоисточник временно не открывается.

EVENING = datetime(2026, 11, 2, 17, 0, tzinfo=UTC)      # второй слот дня, 19:00 в Киеве


async def test_wait_for_primary_longer_than_15_minutes_keeps_checking(conn, due_pub, fake_sender, alerts):
    """Ожидание первоисточника дольше STALE (15 минут) не уводит пост в перепланирование: правило ссылки действует —
    проверка раз в LINK_RETRY. Статья открылась после слота — пост перепланируется как упущенный слот (тихие часы,
    лимиты дня), а не уходит в случайный момент."""
    d = deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts)
    for minutes in range(0, 45, 5):
        await publish_due(conn, d, NOW + timedelta(minutes=minutes))
        assert await status(conn, due_pub) == "planned" and await planned_at(conn, due_pub) == SLOT
    assert d.fetcher.got.count(PRIMARY) == 9 and fake_sender.calls == 0
    d.fetcher.pages[PRIMARY] = (200, b"<html>ok</html>")
    await publish_due(conn, d, NOW + timedelta(minutes=45))
    assert await status(conn, due_pub) == "planned" and await planned_at(conn, due_pub) == EVENING
    await publish_due(conn, d, EVENING)
    assert await status(conn, due_pub) == "sent" and fake_sender.calls == 1


async def test_wait_for_primary_past_freshness_after_15_minutes_expires_with_link_reason(conn, tid, fake_sender,
                                                                                         alerts):
    """Свежесть кончилась на 40-й минуте ожидания: expired с причиной про первоисточник и служебный алерт, а не
    «слот упущен»."""
    pid = await make_pub(conn, tid, fresh_until=NOW + timedelta(minutes=40))
    d = deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts)
    for minutes in range(0, 50, 5):
        await publish_due(conn, d, NOW + timedelta(minutes=minutes))
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    assert row["status"] == "expired" and row["error"] == "первоисточник не открылся до конца свежести: ответ 404"
    assert fake_sender.calls == 0 and any(row["error"] in a for a in alerts)


async def test_wait_for_primary_survives_restart_after_15_minutes(conn, due_pub, fake_sender, alerts):
    """Перезапуск воркера посреди ожидания (новый PublishDeps — link_retry в памяти пропал): «статьи не было» и время
    первого провала — в settings. После перезапуска 503 — не «ожила», пост ждёт; 2xx — дальше как упущенный слот."""
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts), NOW)
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (503, b"")}), alerts), NOW + timedelta(minutes=20))
    assert await status(conn, due_pub) == "planned" and await planned_at(conn, due_pub) == SLOT
    assert fake_sender.calls == 0
    await publish_due(conn, deps(fake_sender, FakeFetcher(), alerts), NOW + timedelta(minutes=21))
    assert await planned_at(conn, due_pub) == EVENING
    await publish_due(conn, deps(fake_sender, FakeFetcher(), alerts), EVENING)
    assert await status(conn, due_pub) == "sent" and fake_sender.calls == 1


async def test_host_pause_keeps_24h_limit(conn, tid, fake_sender, alerts):
    """Хост первоисточника на паузе не отменяет предел LINK_WAIT_MAX от первого провала."""
    pid = await make_pub(conn, tid, fresh_until=NOW + timedelta(days=14))
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts), NOW)
    later = NOW + LINK_WAIT_MAX + timedelta(minutes=1)
    await conn.execute("update publications set planned_at = $2 where id = $1", pid, later)   # перенос
    fetcher = FakeFetcher(waits={PRIMARY: 60})
    await publish_due(conn, deps(fake_sender, fetcher, alerts), later)
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    hours = int(LINK_WAIT_MAX.total_seconds() // 3600)
    assert row["status"] == "expired" and row["error"].startswith(f"первоисточник не открылся за {hours} ч")
    assert fetcher.got == [] and fake_sender.calls == 0


async def test_waiting_leftovers_are_cleaned(conn, tid, fake_sender, alerts):
    """Ожидание кончилось (публикация expired): история уходит из link_retry, метки алертов ожидания и primary_wait
    удаляются."""
    pid = await make_pub(conn, tid, fresh_until=NOW + timedelta(minutes=8))
    d = deps(fake_sender, FakeFetcher({PRIMARY: (404, b"")}), alerts)
    await publish_due(conn, d, NOW)
    assert d.link_retry and await conn.fetchval("select count(*) from settings where key = $1",
                                                f"alert:link_wait:{pid}") == 1
    await publish_due(conn, d, NOW + timedelta(minutes=9))
    assert await status(conn, pid) == "expired"
    await finish_stories(conn, NOW + timedelta(minutes=9))
    await publish_due(conn, d, NOW + timedelta(minutes=10))
    assert d.link_retry == {}
    assert await conn.fetchval("select count(*) from settings where key like 'alert:link%'"
                               " or key like 'primary_wait:%'") == 0


async def test_foreign_settings_key_does_not_break_pass(conn, tid, due_pub, fake_sender):
    """`_` в LIKE — любой знак: чужой ключ «primaryXwait:abc» ронял проход приведением к int и мог быть удалён."""
    await make_pub(conn, tid, planned_at=NOW + timedelta(hours=5), text="<b>Інший рецепт</b>: вареники з вишнею.")
    await conn.execute("insert into settings (key, value) values ('primaryXwait:abc', '1')")
    assert await publish_due(conn, deps(fake_sender), NOW) == 1
    assert await conn.fetchval("select count(*) from settings where key = 'primaryXwait:abc'") == 1


@pytest.mark.parametrize("final", ["https://chef.example.com/en-us/", "https://chef.example.com/blog/",
                                   "https://chef.example.com/404"], ids=["locale", "section", "404"])
async def test_primary_redirected_away_from_article_waits(conn, due_pub, fake_sender, final):
    """Увод с адреса статьи на главную языка, раздел или «не найдено» при ответе 200 — статьи нет: пост ждёт."""
    d = deps(fake_sender, FakeFetcher({PRIMARY: (200, b"<html>x</html>", final)}))
    await publish_due(conn, d, NOW)
    assert await status(conn, due_pub) == "planned" and fake_sender.calls == 0


async def test_wait_mark_from_check_survives_until_publication(conn, tid, fake_sender, alerts):
    """Метку primary_wait «статьи не было», которую оставила проверка ссылок, проход публикатора не стирает, пока у
    истории нет публикаций; потом публикация при 503 ждёт, а не уходит."""
    pid = await make_pub(conn, tid)
    sid = await conn.fetchval("select d.story_id from publications p join drafts d on d.id = p.draft_id"
                              " where p.id = $1", pid)
    await conn.execute("delete from publications where id = $1", pid)
    await conn.execute("update stories set status = 'checked' where id = $1", sid)
    await conn.execute("insert into settings (key, value) values ($1, $2::jsonb)", f"primary_wait:{sid}",
                       '{"since": "2026-11-02T06:00:00+00:00", "gone": true}')
    await publish_due(conn, deps(fake_sender), NOW)
    assert await conn.fetchval("select count(*) from settings where key = $1", f"primary_wait:{sid}") == 1
    await conn.execute("update stories set status = 'approved' where id = $1", sid)
    await conn.execute("insert into publications (draft_id, channel_id, status, planned_at, loud)"
                       " select id, $2, 'planned', $3, true from drafts where story_id = $1",
                       sid, await channel(conn, tid), SLOT)
    await publish_due(conn, deps(fake_sender, FakeFetcher({PRIMARY: (503, b"")}), alerts), NOW)
    assert fake_sender.calls == 0 and await conn.fetchval(
        "select p.status from publications p join drafts d on d.id = p.draft_id where d.story_id = $1", sid) == "planned"
