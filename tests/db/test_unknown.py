"""Публикация `unknown` (связь с Telegram оборвалась посреди отправки) разрешается сама, по публичной ленте канала
`t.me/s/<username>`: пост нашёлся — `sent`; поста нет 90 минут — снова в очередь (свежесть кончилась — `expired`).
Повторная отправка — только при «поста нет 90 минут»: любой другой ответ ленты решения не даёт.

Фикстура `tme_s_own_channel.html` — лента вымышленного канала (посты 101–106) в разметке `t.me/s/`. Пост 104:
попытка в 22:01 UTC, обрыв, пост появился в канале в 22:25."""
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import lxml.html
import pytest

from app import worker
from app.publish import runner
from app.publish.runner import FEED_EVERY, UNKNOWN_WAIT, publish_due, resolve_unknown
from tests.db.test_runner import FakeFetcher, FakeSender, channel, deps, make_pub, status, tid  # noqa: F401
from tests.db.test_stuck import Pool

FIXTURES = Path(__file__).resolve().parents[1] / "unit" / "fixtures"
FEED = "https://t.me/s/your_channel_en"
SLOT = datetime(2026, 11, 11, 22, 0, tzinfo=UTC)
ATTEMPT = datetime(2026, 11, 11, 22, 1, tzinfo=UTC)
POST_AT = datetime(2026, 11, 11, 22, 25, 10, tzinfo=UTC)
# Как пишет автор: заголовок жирным с эмодзи, пустая строка, текст. В ленте эмодзи — картинка, переносы — <br>.
TEXT = ("<b>✅ Example Tasks is now free</b>\n\nSmall teams can use it without a plan: up to 20 people"
        " and 100 tasks a month.")


def feed(drop=(), path="tme_s_own_channel.html") -> bytes:
    """Лента из фикстуры без сообщений с номерами из drop."""
    doc = lxml.html.fromstring((FIXTURES / path).read_bytes())
    for wrap in doc.cssselect(".tgme_widget_message_wrap"):
        if int(wrap.cssselect("[data-post]")[0].get("data-post").split("/")[1]) in drop:
            wrap.getparent().remove(wrap)
    return lxml.html.tostring(doc)


async def unknown_pub(conn, tid, *, text=TEXT, planned_at=SLOT, attempt=ATTEMPT, fresh=timedelta(days=1)) -> int:
    pid = await make_pub(conn, tid, text=text, planned_at=planned_at, status="unknown", fresh_until=attempt + fresh,
                         lang="en")
    await conn.execute("update channels set username = 'your_channel_en' where id = $1", await channel(conn, tid, "en"))
    await conn.execute("update publications set updated_at = $2, error = 'ReadTimeout', attempts = 1 where id = $1",
                       pid, attempt)
    return pid


def live(fetcher, sender=None, alerts=None):
    return deps(sender or FakeSender(), fetcher, alerts, mode="live")


async def test_post_in_feed_is_marked_sent(conn, tid):
    """Пост появился в канале через 30 минут после попытки: `sent` по ленте — ссылка, номер и время поста."""
    pid = await unknown_pub(conn, tid)
    sender = FakeSender()
    d = live(FakeFetcher({FEED: (200, feed())}), sender)
    assert await resolve_unknown(conn, d, POST_AT + timedelta(minutes=3)) == 1
    row = await conn.fetchrow("select * from publications where id = $1", pid)
    assert (row["status"], row["permalink"], row["external_id"], row["sent_at"], row["error"]) == (
        "sent", "https://t.me/your_channel_en/104", "104", POST_AT, None)
    await publish_due(conn, d, POST_AT + timedelta(hours=2))
    assert sender.calls == 0 and d.alert == []


async def test_post_not_yet_in_feed_waits(conn, tid):
    """Пока не прошло 90 минут, отсутствие поста — не решение: ждём, а через 5 минут читаем ленту снова."""
    pid = await unknown_pub(conn, tid)
    d = live(FakeFetcher({FEED: (200, feed(drop=(104, 105, 106)))}))
    await resolve_unknown(conn, d, ATTEMPT + timedelta(minutes=10))
    assert await status(conn, pid) == "unknown"
    d.fetcher.pages[FEED] = (200, feed(drop=(105, 106)))
    await resolve_unknown(conn, d, ATTEMPT + timedelta(minutes=10) + FEED_EVERY)
    assert await status(conn, pid) == "sent"


async def test_no_post_for_90_minutes_goes_back_to_queue_once(conn, tid):
    """Поста нет 90 минут, история свежая: снова `planned` с новым временем по обычному планированию (как /resend),
    и уходит ровно один раз."""
    pid = await unknown_pub(conn, tid)
    sender = FakeSender()
    d = live(FakeFetcher({FEED: (200, feed(drop=(104, 105, 106)))}), sender)
    now = ATTEMPT + UNKNOWN_WAIT - timedelta(minutes=1)
    await resolve_unknown(conn, d, now)
    assert await status(conn, pid) == "unknown"
    now = ATTEMPT + UNKNOWN_WAIT + timedelta(minutes=4)
    await resolve_unknown(conn, d, now)
    row = await conn.fetchrow("select status, planned_at, error from publications where id = $1", pid)
    assert row["status"] == "planned" and row["planned_at"] > now and "нет в ленте" in row["error"]
    tz = await conn.fetchval("select timezone from channels where username = 'your_channel_en'")
    local = row["planned_at"].astimezone(ZoneInfo(tz)).strftime("%H:%M")
    assert len(d.alert) == 1 and f"отправлю снова в {local}" in d.alert[0] and "удалите один" in d.alert[0]
    await publish_due(conn, d, now)
    assert sender.calls == 0                                   # новое время — по слотам канала, не сейчас
    await publish_due(conn, d, row["planned_at"])
    await publish_due(conn, d, row["planned_at"] + timedelta(minutes=1))
    assert sender.calls == 1 and await status(conn, pid) == "sent"


async def test_no_post_for_90_minutes_after_freshness_expires(conn, tid):
    pid = await unknown_pub(conn, tid, fresh=timedelta(minutes=60))
    d = live(FakeFetcher({FEED: (200, feed(drop=(104, 105, 106)))}))
    await resolve_unknown(conn, d, ATTEMPT + UNKNOWN_WAIT + timedelta(minutes=1))
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    assert row["status"] == "expired" and "нет в ленте" in row["error"] and "свежест" in row["error"]


OTHER = (FIXTURES / "tme_s_channel.html").read_bytes()
NO_POST = feed(drop=(104,))          # лента без нашего поста: верить ей можно только при ответе 200


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("нет связи"), httpx.ReadTimeout("x"), (500, NO_POST), (429, NO_POST), (403, NO_POST),
    (404, NO_POST),
    (200, b""), (200, b"<html><body>Service unavailable</body></html>"),
    (200, feed(drop=(104,)), "https://t.me/your_channel_en"),        # увод на страницу-превью канала
    (200, OTHER),                                               # лента другого канала
    (200, feed(drop=(101, 102, 103, 104))),                          # лента не достаёт до времени попытки
], ids=["network", "timeout", "500", "429", "403", "404", "empty", "garbage", "preview", "other_channel",
        "not_covering"])
async def test_feed_without_answer_never_resends(conn, tid, answer):
    """Самое опасное место: повторная отправка — только при «поста нет 90 минут». Лента не прочиталась, увела не
    туда, пуста или не достаёт до времени попытки — никакого решения, сколько бы часов ни прошло."""
    pid = await unknown_pub(conn, tid, fresh=timedelta(days=3))
    sender = FakeSender()
    d = live(FakeFetcher({FEED: answer}), sender)
    for hours in (2, 3, 6, 10, 30):
        now = ATTEMPT + timedelta(hours=hours)
        await resolve_unknown(conn, d, now)
        await publish_due(conn, d, now)
    assert FEED in d.fetcher.got and await status(conn, pid) == "unknown" and sender.calls == 0 and d.alert == []


async def test_stale_feed_never_resends(conn, tid):
    """Лента отстаёт: в ней нет поста, который уже точно вышел в канал (номер больше всех номеров ленты), — решения
    нет."""
    pid = await unknown_pub(conn, tid)
    old = await make_pub(conn, tid, text="<b>Another post</b>\n\nAbout something else.", status="sent", lang="en",
                         sent_at=ATTEMPT - timedelta(minutes=30), planned_at=ATTEMPT - timedelta(minutes=30))
    await conn.execute("update publications set external_id = '140', permalink = 'https://t.me/your_channel_en/140'"
                       " where id = $1", old)
    sender = FakeSender()
    d = live(FakeFetcher({FEED: (200, feed(drop=(104,)))}), sender)
    for hours in (2, 6, 20):
        await resolve_unknown(conn, d, ATTEMPT + timedelta(hours=hours))
        await publish_due(conn, d, ATTEMPT + timedelta(hours=hours))
    assert await status(conn, pid) == "unknown" and sender.calls == 0


async def test_same_text_before_attempt_never_resends(conn, tid):
    """Такой же пост в ленте есть, но раньше попытки: отмечать им нельзя, а слать снова опасно — решения нет."""
    later = datetime(2026, 11, 12, 1, 0, tzinfo=UTC)
    pid = await unknown_pub(conn, tid, planned_at=later, attempt=later + timedelta(minutes=1))
    sender = FakeSender()
    d = live(FakeFetcher({FEED: (200, feed())}), sender)
    for hours in (2, 6, 20):
        await resolve_unknown(conn, d, later + timedelta(hours=hours))
    assert await status(conn, pid) == "unknown" and sender.calls == 0


@pytest.mark.parametrize("case", ["dry_run", "no_username", "host_paused", "no_letters"])
async def test_no_feed_to_read_never_resends(conn, tid, case):
    """dry_run (пост ушёл в закрытый тестовый чат), канал без username, хост t.me на паузе, у поста нет букв для
    поиска — ленту не читаем и ничего не решаем."""
    pid = await unknown_pub(conn, tid, text="🔥🔥🔥" if case == "no_letters" else TEXT, fresh=timedelta(days=3))
    if case == "no_username":
        await conn.execute("update channels set username = null")
    fetcher = FakeFetcher({FEED: (200, feed(drop=(104, 105, 106)))}, waits={FEED: 60} if case == "host_paused" else {})
    sender = FakeSender()
    d = deps(sender, fetcher, mode="dry_run" if case == "dry_run" else "live")
    for hours in (2, 6, 30):
        await resolve_unknown(conn, d, ATTEMPT + timedelta(hours=hours))
        await publish_due(conn, d, ATTEMPT + timedelta(hours=hours))
    assert await status(conn, pid) == "unknown" and sender.calls == 0
    assert case == "no_letters" or FEED not in fetcher.got


async def test_feed_read_once_per_5_minutes_per_channel(conn, tid):
    """Два `unknown` одного канала — одно чтение ленты; ошибка чтения — следующая попытка не раньше чем через 5 минут."""
    await unknown_pub(conn, tid)
    await unknown_pub(conn, tid, text="<b>One more post</b>\n\nAbout something else.")
    d = live(FakeFetcher({FEED: httpx.ConnectError("нет")}))
    start = ATTEMPT + timedelta(minutes=2)
    for minutes in (0, 1, 4):
        await resolve_unknown(conn, d, start + timedelta(minutes=minutes))
    assert d.fetcher.got.count(FEED) == 1
    await resolve_unknown(conn, d, start + FEED_EVERY)
    assert d.fetcher.got.count(FEED) == 2


async def test_send_error_makes_unknown_without_alert(conn, tid):
    """Обрыв при отправке: `unknown` без алерта с командами — разбирает worker сам."""
    pid = await make_pub(conn, tid, planned_at=ATTEMPT, fresh_until=ATTEMPT + timedelta(days=1), text=TEXT, lang="en")
    sender = FakeSender()
    sender.raise_after_send = httpx.ReadTimeout("x")
    d = live(FakeFetcher(), sender)
    await publish_due(conn, d, ATTEMPT)
    assert await status(conn, pid) == "unknown" and d.alert == []


async def test_worker_resolves_unknown_before_publishing(conn, tid):
    """Шаг publish воркера сам разрешает `unknown` по ленте."""
    pid = await unknown_pub(conn, tid)
    w = worker.Worker(Pool(conn), FakeFetcher(), None, publish=live(FakeFetcher({FEED: (200, feed())})))
    await w.publish(POST_AT + timedelta(minutes=5))
    assert await status(conn, pid) == "sent"


async def test_stuck_unknown_alert_lists_ids_and_commands(conn, tid):
    """Сторож «застряло»: `unknown` не разрешился за 6 ч — алерт называет все id и команды /sent и /resend."""
    first = await unknown_pub(conn, tid)
    second = await unknown_pub(conn, tid, text="<b>One more post</b>\n\nAbout something else.")
    out = []

    async def send(text):
        out.append(text)
    await worker.Worker(Pool(conn), FakeFetcher(), None, send=send).stuck(ATTEMPT + timedelta(hours=7))
    text = next(a for a in out if "unknown" in a)
    assert f"{first}, {second}" in text
    assert "/sent N — если пост в канале" in text and "/resend N — если нет" in text


async def back_to_queue(conn, tid, sender) -> tuple[int, object, datetime]:
    """unknown → два чтения ленты без поста после 90 минут → planned; (публикация, deps, новое время)."""
    pid = await unknown_pub(conn, tid)
    d = live(FakeFetcher({FEED: (200, NO_POST)}), sender)
    await resolve_unknown(conn, d, ATTEMPT + UNKNOWN_WAIT)
    await resolve_unknown(conn, d, ATTEMPT + UNKNOWN_WAIT + FEED_EVERY)
    assert await status(conn, pid) == "planned"
    return pid, d, await conn.fetchval("select planned_at from publications where id = $1", pid)


async def test_one_read_without_post_is_not_enough(conn, tid):
    """Повтор — только если поста нет в двух чтениях подряд с разницей не меньше FEED_EVERY; чтение с ошибкой
    между ними начинает счёт заново."""
    pid = await unknown_pub(conn, tid)
    d = live(FakeFetcher({FEED: (200, NO_POST)}))
    start = ATTEMPT + UNKNOWN_WAIT + timedelta(minutes=5)
    await resolve_unknown(conn, d, start)
    assert await status(conn, pid) == "unknown"
    d.fetcher.pages[FEED] = (500, NO_POST)
    await resolve_unknown(conn, d, start + FEED_EVERY)
    d.fetcher.pages[FEED] = (200, NO_POST)
    await resolve_unknown(conn, d, start + 2 * FEED_EVERY)
    assert await status(conn, pid) == "unknown"
    await resolve_unknown(conn, d, start + 3 * FEED_EVERY)
    assert await status(conn, pid) == "planned"


async def test_post_out_after_back_to_queue_is_not_sent_again(conn, tid):
    """Блокирующая находка проверки: Telegram выпустил первое сообщение позже T+90, когда публикация уже снова
    `planned`. Перед повторной отправкой лента сверяется ещё раз: пост есть — `sent` по нему, второй отправки нет."""
    sender = FakeSender()
    pid, d, at = await back_to_queue(conn, tid, sender)
    d.fetcher.pages[FEED] = (200, feed())
    await publish_due(conn, d, at)
    await publish_due(conn, d, at + timedelta(minutes=1))
    row = await conn.fetchrow("select status, external_id, permalink from publications where id = $1", pid)
    assert sender.calls == 0 and (row["status"], row["external_id"]) == ("sent", "104")
    assert row["permalink"] == "https://t.me/your_channel_en/104"


async def test_resend_waits_while_feed_unreadable(conn, tid):
    """Перед повторной отправкой лента не прочиталась — в этот проход не шлём; прочиталась и поста нет — шлём."""
    sender = FakeSender()
    pid, d, at = await back_to_queue(conn, tid, sender)
    d.fetcher.pages[FEED] = (503, NO_POST)
    await publish_due(conn, d, at)
    await publish_due(conn, d, at + timedelta(minutes=1))
    assert sender.calls == 0 and await status(conn, pid) == "planned"
    d.fetcher.pages[FEED] = (200, NO_POST)
    await publish_due(conn, d, at + FEED_EVERY + timedelta(minutes=1))
    assert sender.calls == 1 and await status(conn, pid) == "sent"


@pytest.mark.parametrize("case", ["network", "not_covering", "stale", "dry_run"])
async def test_no_answer_after_freshness_expires_without_sending(conn, tid, case):
    """Решения нет, а свежесть кончилась — `expired` без отправки, а не `unknown` навсегда."""
    pid = await unknown_pub(conn, tid, fresh=timedelta(hours=3))
    if case == "stale":
        old = await make_pub(conn, tid, text="<b>Another post</b>\n\nAbout something else.", status="sent", lang="en",
                             sent_at=ATTEMPT - timedelta(minutes=30), planned_at=ATTEMPT - timedelta(minutes=30))
        await conn.execute("update publications set external_id = '140' where id = $1", old)
    answer = {"network": httpx.ConnectError("нет"), "not_covering": (200, feed(drop=(101, 102, 103, 104))),
              "stale": (200, NO_POST), "dry_run": (200, NO_POST)}[case]
    sender = FakeSender()
    d = deps(sender, FakeFetcher({FEED: answer}), mode="dry_run" if case == "dry_run" else "live")
    await resolve_unknown(conn, d, ATTEMPT + timedelta(hours=2))
    assert await status(conn, pid) == "unknown"
    await resolve_unknown(conn, d, ATTEMPT + timedelta(hours=4))
    row = await conn.fetchrow("select status, error from publications where id = $1", pid)
    assert row["status"] == "expired" and "свежесть кончилась" in row["error"] and sender.calls == 0


async def test_feed_read_times_out(conn, tid, monkeypatch):
    """Лента зависла — чтение обрывается по таймауту, проход не ждёт (срочное стоит за ним)."""
    monkeypatch.setattr(runner, "FEED_TIMEOUT", 0.05, raising=False)

    class Hang(FakeFetcher):
        async def get(self, url, etag=None, last_modified=None, language=None):
            await asyncio.Event().wait()
    pid = await unknown_pub(conn, tid)
    await asyncio.wait_for(resolve_unknown(conn, live(Hang()), ATTEMPT + timedelta(hours=2)), 5)
    assert await status(conn, pid) == "unknown"
