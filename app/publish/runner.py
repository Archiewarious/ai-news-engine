"""Цикл отправки: «не больше одного раза».

Для каждой `planned` публикации Telegram с `planned_at <= now`: сеть (живая ссылка, картинка) — вне транзакций;
транзакция 1 — захват `FOR UPDATE SKIP LOCKED`, проверка `guard_reasons`, `planned → sending` (или `failed`);
отправка; транзакция 2 — `sending → sent` с message_id и ссылкой. Ответы Telegram:
429 → обратно в `planned` на `now + retry_after`, конец прохода; 401 — ошибка токена, не поста: обратно в
`planned`, алерт, конец прохода; 400/403/404 — Telegram отказал, ничего не ушло → `failed`; всё остальное (таймаут,
обрыв, 5xx) — неизвестно, ушло ли → `unknown` и конец прохода. Отметку «отправлено» пишем до MARK_TRIES раз; не
вышло — алерт с номером сообщения, строка остаётся `sending` и повторно не шлётся (её захватывает только `planned`);
`recover_sending` делает её `unknown`.

`unknown` разбирает `resolve_unknown` по публичной ленте канала `t.me/s/<username>` (Bot API историю канала не
читает): пост с тем же началом и датой не раньше попытки нашёлся — `sent`; поста нет UNKNOWN_WAIT после попытки и в
двух чтениях подряд — снова `planned` по обычному планированию со служебным алертом (свежесть кончилась — `expired`).
Любой другой ответ ленты (не прочиталась, увела не туда, отстаёт, не достаёт до времени попытки, такой же пост раньше
попытки) решения не даёт: дубль хуже пропуска; после конца свежести такая публикация — `expired` без отправки. Перед
повторной отправкой (`attempts > 0`) лента сверяется ещё раз: первое сообщение могло выйти позже — тогда `sent` по нему;
ленту не прочитать — не шлём в этот проход. Не разрешилось за 6 ч — алерт сторожа «застряло» с /sent и /resend.

Первоисточник проверяется общим правилом `app.http.check_link`: 401/403/429/5xx — сайт жив (антибот), пост уходит;
404/410, нет такого хоста, увод на главную, таймаут, обрыв, временный сбой DNS — пост ждёт (свежая статья первые часы
бывает 404), ссылка проверяется снова через LINK_RETRY (срочное — URGENT_LINK_RETRY), о первом ожидании — служебный
алерт. После такого ответа статьи нет — пост уходит только при 2xx: 503 или 403-заглушка удалённой статьи — не «ожила».
Ждёт не дольше LINK_WAIT_MAX от первого провала (ключ settings `primary_wait:<история>` — переживает перезапуск) и не
дольше свежести, потом — `expired` с причиной и служебный алерт. `failed` по ссылке — только адрес, который не
откроется никогда (не http(s), непубличный хост, битый URL), или её нет. Хост ссылки или картинки на паузе дольше
FETCH_WAIT — пост ждёт следующего прохода.

Пауза (общая или канала) публикацию не проваливает: она ждёт снятия паузы, а упущенный слот перепланируется.
`dry_run` (и любое значение, кроме `live`) — всё уходит в тестовый чат, `permalink` с префиксом `dryrun:`: такие
отправки не считаются в проверке похожих постов и в дневных квотах.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import asyncpg
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter,
                                TelegramUnauthorizedError)

from app.alerts import alert_once
from app.db import get_setting, set_setting, transition
from app.http import check_link
from app.imagecheck import telegram_bytes
from app.publish.feed import FeedPost, lead, parse_feed
from app.publish.guard import GuardInput, guard_reasons
from app.schedule import LIVE, LOOKBACK, Planned, channel_plan, plan_now, plan_one

log = logging.getLogger(__name__)

PLATFORM = "telegram"
LIVE_MODE = "live"
PAUSED = "paused"                       # ключ settings общей паузы (его ставит /pause бота)
STALE = timedelta(minutes=15)           # planned старше — момент слота упущен: перепланировать или expired
SENDING_STUCK = timedelta(minutes=5)    # sending старше (проверка раз в минуту) — отправка зависла
FETCH_WAIT = 5.0                        # хост первоисточника/картинки на паузе дольше — пост ждёт прохода
LINK_RETRY = timedelta(minutes=5)       # первоисточник не открылся — следующая проверка не раньше (проход — 30 с)
URGENT_LINK_RETRY = timedelta(seconds=45)   # то же для срочного: оно не ждёт слота
LINK_WAIT_MAX = timedelta(hours=24)     # дольше первоисточник не ждём: иначе пост со свежестью в недели держит слоты
LINK_WAIT_TTL = timedelta(days=7)       # алерты ожидания первоисточника — по одному на публикацию
PRIMARY_WAIT = "primary_wait:"          # ключ settings: + id истории → {"since": первый провал, "gone": статьи не было}
BEFORE_PUBLISH = ("written", "checked", "approved")   # истории, чью метку primary_wait не трогаем и без planned
HOST_PAUSED = "хост на паузе"
DRY = "dryrun:"                         # префикс permalink отправок в тестовый чат
DUPLICATE_DAYS = 7
SIMILARITY = 0.5
MARK_TRIES = 3
ALERT_TTL = timedelta(hours=6)
REJECTED = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)
DONE = ("sent", "failed", "expired")
FEED = "https://t.me/s/"                # публичная лента канала: + username
FEED_EVERY = timedelta(minutes=5)       # ленту одного канала читаем не чаще
UNKNOWN_WAIT = timedelta(minutes=90)    # поста нет в ленте столько после попытки — слать снова (бывает, пост появляется через полчаса)
FEED_SKEW = timedelta(minutes=2)        # часы сервера и Telegram расходятся: пост ищем с planned_at минус это
FEED_TIMEOUT = 10.0                     # с: дольше ленту не ждём — за ней в проходе стоит срочное
FEED_FRESH = timedelta(minutes=1)       # перед повторной отправкой лента не старше этого


@dataclass
class PublishDeps:
    send: Callable[..., Awaitable[int]]   # (chat_id, html, image, preview_url, loud) -> message_id
    fetcher: Any                          # .get(url) -> FetchResult (app.http.Fetcher)
    alert: Callable[[str], Awaitable]
    mode: str                             # PUBLISH_MODE
    test_chat_id: int | None
    # история → (когда снова проверить первоисточник, почему не открылся); в памяти процесса: после перезапуска
    # лишняя проверка безвредна
    link_retry: dict[int, tuple[datetime, str]] = field(default_factory=dict)
    # username канала → когда можно снова читать его ленту после ошибки чтения; всё это — в памяти процесса: после
    # перезапуска — лишнее чтение и счёт «поста нет» заново
    feed_next: dict[str, datetime] = field(default_factory=dict)
    # username канала → (когда прочитана лента, её посты): последнее удачное чтение
    feed_read: dict[str, tuple[datetime, list]] = field(default_factory=dict)
    # публикация unknown → время первого из чтений подряд, где её поста нет (повтор — после двух таких чтений)
    absent: dict[int, datetime] = field(default_factory=dict)


_DUE = """
SELECT p.id, p.planned_at, p.loud, p.draft_id, p.channel_id, p.attempts, c.paused AS channel_paused, c.username,
       d.telegram_html,
       s.id AS story_id, s.urgent, s.fresh_until, s.primary_url, s.image_url, s.image_path,
       d.image_path AS draft_image_path, t.passport
  FROM publications p JOIN channels c ON c.id = p.channel_id JOIN drafts d ON d.id = p.draft_id
  JOIN stories s ON s.id = d.story_id JOIN topics t ON t.id = s.topic_id
 WHERE p.status = 'planned' AND p.planned_at <= $1 AND c.platform = $2
 ORDER BY s.urgent DESC, p.planned_at, p.id"""

_CLAIM = """
SELECT p.id, p.loud, p.draft_id, p.channel_id, d.lang AS draft_lang, d.telegram_html, d.status AS draft_status,
       s.topic_id AS draft_topic, s.fresh_until, s.primary_url,
       c.lang AS channel_lang, c.topic_id AS channel_topic, c.active, c.paused, c.external_id, c.username
  FROM publications p JOIN drafts d ON d.id = p.draft_id JOIN stories s ON s.id = d.story_id
  JOIN channels c ON c.id = p.channel_id
 WHERE p.id = $1 AND p.status = 'planned'
   FOR UPDATE OF p SKIP LOCKED"""

_UNKNOWN = """
SELECT p.id, p.planned_at, p.updated_at, p.loud, p.channel_id, c.username, c.timezone, d.telegram_html,
       s.urgent, s.fresh_until, t.passport,
       (SELECT max(q.external_id::bigint) FROM publications q
         WHERE q.channel_id = p.channel_id AND q.status = 'sent' AND q.external_id ~ '^[0-9]{1,18}$'
           AND coalesce(q.permalink, '') NOT LIKE 'dryrun:%') AS last_id
  FROM publications p JOIN channels c ON c.id = p.channel_id JOIN drafts d ON d.id = p.draft_id
  JOIN stories s ON s.id = d.story_id JOIN topics t ON t.id = s.topic_id
 WHERE p.status = 'unknown' AND c.platform = $1
 ORDER BY p.channel_id, p.id"""

_DUPLICATE = """
SELECT EXISTS (SELECT 1 FROM publications p JOIN drafts d ON d.id = p.draft_id
                WHERE p.channel_id = $1 AND p.status = 'sent' AND p.sent_at > $2 AND d.id <> $3
                  AND coalesce(p.permalink, '') NOT LIKE 'dryrun:%' AND d.telegram_html % $4)"""


def permalink(chat_id: int | str, username: str | None, message_id: int, live: bool) -> str | None:
    """t.me/<username>/<id> для канала; в dry_run — `dryrun:` + t.me/c/<id>/<id> закрытого тестового чата (или
    `dryrun:chat:<id>/<id>`): по префиксу такие отправки исключаются из проверок похожих постов и квот."""
    if live and username:
        return f"https://t.me/{username}/{message_id}"
    s = str(chat_id)
    if s.startswith("-100"):
        link = f"https://t.me/c/{s[4:]}/{message_id}"
    elif s.startswith("@"):
        link = f"https://t.me/{s[1:]}/{message_id}"
    else:
        link = None
    if live:
        return link
    return DRY + (link or f"chat:{s}/{message_id}")


def _ready_in(fetcher, url: str) -> float:
    try:
        return fetcher.ready_in(url)
    except ValueError:   # битый адрес (urlsplit): приговор вынесет check_link — не откроется никогда
        return 0.0


async def _link_ok(conn: asyncpg.Connection, deps: PublishDeps, sid: int, url: str | None, now: datetime,
                   urgent: bool) -> tuple[bool | None, str, datetime | None]:
    """(True — отправлять, False — не откроется никогда или ссылки нет, None — ждать; почему; когда первый провал).
    Не открылся — следующая проверка не раньше LINK_RETRY (срочное — URGENT_LINK_RETRY): сайт не дёргается каждый
    проход. Время первого провала и «статьи не было» — в settings, чтобы пережить перезапуск."""
    if not url:
        return False, "ссылки нет", None
    key = f"{PRIMARY_WAIT}{sid}"
    wait = await get_setting(conn, key)
    since = datetime.fromisoformat(wait["since"]) if wait else None
    retry = deps.link_retry.get(sid)
    if retry and retry[0] > now:
        return None, retry[1], since
    c = await check_link(deps.fetcher, url)
    if c.never_opens:
        log.info("первоисточник %s не откроется никогда: %s", url, c.why)
        return False, c.why, since
    gone = bool(wait and wait["gone"])
    if c.alive and (not gone or (c.status is not None and 200 <= c.status < 300)):
        deps.link_retry.pop(sid, None)
        if wait:
            await conn.execute("DELETE FROM settings WHERE key = $1", key)
        return True, c.why, None
    why = c.why if not c.alive else f"{c.why} после того, как статьи не было"
    since = since or now
    await set_setting(conn, key, {"since": since.isoformat(), "gone": gone or c.gone})
    step = URGENT_LINK_RETRY if urgent else LINK_RETRY
    deps.link_retry[sid] = (now + step, why)
    log.info("первоисточник %s: %s — проверю снова в %s", url, why, (now + step).isoformat())
    return None, why, since


async def primary_gone_mark(conn: asyncpg.Connection, story_id: int, now: datetime) -> None:
    """Первоисточник ответил мёртвым до публикатора (проверка ссылок перед карточкой, app/pipeline/edit.py): метка
    ожидания с «статьи не было» — публикатор отправит пост только при 2xx. Время первого провала не сдвигается."""
    key = f"{PRIMARY_WAIT}{story_id}"
    wait = await get_setting(conn, key)
    await set_setting(conn, key, {"since": wait["since"] if wait else now.isoformat(), "gone": True})


def _every(step: timedelta) -> str:
    s = int(step.total_seconds())
    return f"{s // 60} мин" if s % 60 == 0 else f"{s} с"


async def _image(fetcher, url: str | None) -> bytes | None:
    """Картинка для загрузки файлом (старые истории, у которых есть только адрес): WebP и прочее — в JPEG;
    недоступна или не картинка — None."""
    if not url:
        return None
    try:
        r = await fetcher.get(url)
    except Exception as e:
        log.info("картинка %s не скачалась: %s", url, type(e).__name__)
        return None
    if r.status == 200 and (data := telegram_bytes(r.content)) is not None:
        return data
    log.info("картинка %s не подходит (HTTP %s, %d байт)", url, r.status, len(r.content))
    return None


def _image_file(path: str | None) -> bytes | None:
    """Картинка поста с диска (data/images): ровно те байты, что владелец видел в карточке; нет файла или не
    картинка — None."""
    try:
        data = open(path, "rb").read() if path else None
    except OSError as e:
        log.info("картинка %s не читается: %s", path, e)
        return None
    return telegram_bytes(data) if data else None


async def _replan(conn: asyncpg.Connection, row, now: datetime, old: str = "planned", why: str = "слот упущен") -> str:
    """Упущенный слот (или `unknown`, которой нет в ленте канала): свежая — новое время от now тем же планировщиком,
    иначе — expired."""
    async with conn.transaction():
        ch = await conn.fetchrow("SELECT * FROM channels WHERE id = $1", row["channel_id"])
        fresh = row["fresh_until"]
        pl = None
        if fresh is not None and fresh > now:
            existing = [Planned(r["at"], r["loud"], r["urgent"]) for r in await conn.fetch(
                "SELECT coalesce(p.sent_at, p.planned_at) AS at, p.loud, s.urgent FROM publications p"
                " JOIN drafts d ON d.id = p.draft_id JOIN stories s ON s.id = d.story_id"
                " WHERE p.channel_id = $1 AND p.id <> $2 AND p.status = ANY($3::text[])"
                " AND coalesce(p.sent_at, p.planned_at) >= $4 AND coalesce(p.permalink, '') NOT LIKE 'dryrun:%'", ch["id"], row["id"], list(LIVE), now - LOOKBACK)]
            slots = json.loads(row["passport"])["modules"]["schedule"]["enabled"]
            plan = channel_plan(ch)
            # тем же планировщиком и с прежним звуком публикации: тихая не уходит в слот со звуком
            pl = (plan_one(plan, existing, now, fresh, row["urgent"], row["loud"]) if slots or row["urgent"]
                  else plan_now(plan, existing, now, fresh, row["loud"]))
        if pl is None:
            done = await transition(conn, "publications", row["id"], old, "expired", error=f"{why}, окно закончилось")
            return "expired" if done else "raced"
        extra = {} if old == "planned" else {"error": why}
        if not await transition(conn, "publications", row["id"], old, "planned", planned_at=pl.at, loud=pl.loud,
                                **extra):
            return "raced"
    log.info("публикация %s: %s, новое время %s", row["id"], why, pl.at.isoformat())
    return "replanned"


async def _mark_sent(conn: asyncpg.Connection, pid: int, message_id: int, link: str | None, now: datetime) -> bool:
    """Отметка «отправлено» — отдельной транзакцией, MARK_TRIES попыток. Не вышло — не шлём
    повторно: строка остаётся `sending`, номер сообщения — в лог."""
    for attempt in range(MARK_TRIES):
        try:
            async with conn.transaction():
                await transition(conn, "publications", pid, "sending", "sent", sent_at=now,
                                 external_id=str(message_id), permalink=link, error=None)
            return True
        except Exception as e:
            log.warning("публикация %s: отметка «отправлено» не записалась (%s-я попытка): %s", pid, attempt + 1, e)
            await asyncio.sleep(0.5 * (attempt + 1))
    log.error("ОТПРАВЛЕНО, НО НЕ ОТМЕЧЕНО: публикация %s, сообщение Telegram №%s — повторно не шлю", pid, message_id)
    return False


async def _alert(conn, deps: PublishDeps, key: str, text: str, now: datetime, ttl: timedelta = ALERT_TTL) -> None:
    try:
        await alert_once(conn, deps.alert, key, text, ttl, now)
    except Exception:
        log.exception("алерт %s не ушёл", key)


async def _read_feed(deps: PublishDeps, username: str, now: datetime) -> tuple[list[FeedPost] | None, str | None]:
    """Читает ленту канала сейчас (не дольше FEED_TIMEOUT). (посты, None) — прочиталась; (None, почему) — нет, и
    следующая попытка не раньше FEED_EVERY; (None, None) — не читали: пауза после ошибки или хост t.me на паузе."""
    url = FEED + username
    if deps.feed_next.get(username, now) > now or _ready_in(deps.fetcher, url) > FETCH_WAIT:
        return None, None
    try:
        posts, why = parse_feed(await asyncio.wait_for(deps.fetcher.get(url), FEED_TIMEOUT), username)
    except Exception as e:                                  # в том числе TimeoutError
        posts, why = None, type(e).__name__
    if posts is None:
        deps.feed_next[username] = now + FEED_EVERY
        log.warning("лента %s не прочиталась: %s", url, why)
        return None, why
    deps.feed_read[username] = (now, posts)
    return posts, None


async def _expire_unsure(conn: asyncpg.Connection, row, now: datetime, hold: str) -> int:
    """`unknown`, по которой решения нет: свежесть кончилась (и прошло UNKNOWN_WAIT) — `expired` без отправки, иначе
    ждём. Возвращает 1, если сняли."""
    if (row["fresh_until"] is not None and row["fresh_until"] > now) or now < row["updated_at"] + UNKNOWN_WAIT:
        return 0
    async with conn.transaction():
        done = await transition(conn, "publications", row["id"], "unknown", "expired",
                                error=f"неизвестно, ушла ли ({hold}), свежесть кончилась")
    if done:
        log.warning("публикация %s: unknown без решения (%s), свежесть кончилась — expired", row["id"], hold)
    return int(done)


async def resolve_unknown(conn: asyncpg.Connection, deps: PublishDeps, now: datetime) -> int:
    """`unknown` по публичной ленте канала. Ленту канала читаем не чаще FEED_EVERY (и после ошибки — не раньше),
    не дольше FEED_TIMEOUT; хост t.me на паузе дольше FETCH_WAIT — не в этот проход. Ленты нет (dry_run шлёт в
    закрытый тестовый чат, у канала нет username) или не прочиталась — решения нет, после свежести `expired`.
    Возвращает число разобранных."""
    now = now.astimezone(timezone.utc)
    live = deps.mode == LIVE_MODE
    by_channel: dict[str, list] = {}
    n = 0
    for row in await conn.fetch(_UNKNOWN, PLATFORM):
        if live and row["username"]:
            by_channel.setdefault(row["username"], []).append(row)
        else:
            n += await _expire_unsure(conn, row, now, "ленты нет: " + ("у канала нет username" if live else deps.mode))
    for username, rows in by_channel.items():
        last = deps.feed_read.get(username)
        if last and now - last[0] < FEED_EVERY:
            continue
        posts, why = await _read_feed(deps, username, now)
        if posts is None:
            for row in rows:
                if why is not None:                         # читали и не прочитали: счёт «поста нет» — заново
                    deps.absent.pop(row["id"], None)
                    n += await _expire_unsure(conn, row, now, f"лента не прочиталась: {why}")
            continue
        for row in rows:
            n += await _resolve_one(conn, deps, row, posts, now)
    return n


async def _resolve_one(conn: asyncpg.Connection, deps: PublishDeps, row, posts: list[FeedPost],
                       now: datetime) -> int:
    """Одна `unknown` по только что прочитанной ленте её канала. Повторная отправка — только если поста нет в двух
    чтениях подряд не меньше FEED_EVERY друг от друга, прошло UNKNOWN_WAIT от перехода в `unknown` (updated_at — не
    раньше попытки) и лента точно покрывает время попытки."""
    pid, key = row["id"], lead(row["telegram_html"] or "")
    since = row["planned_at"] - FEED_SKEW                   # попытка — не раньше planned_at
    same = [p for p in posts if key and p.text.startswith(key)]
    found = sorted((p for p in same if p.at >= since), key=lambda p: p.at)
    if found:
        deps.absent.pop(pid, None)
        async with conn.transaction():
            done = await _sent_by_feed(conn, pid, "unknown", row["username"], found[0])
        return int(done)
    newest = max(p.id for p in posts)
    if not key:
        hold = "в тексте нет букв для поиска"
    elif same:
        hold = "такой же пост в ленте есть, но раньше попытки"
    elif row["last_id"] is not None and newest < row["last_id"]:
        hold = f"лента отстаёт: последний пост №{newest}, а вышел уже №{row['last_id']}"
    elif min(p.at for p in posts) >= since:
        hold = "лента не достаёт до времени попытки"
    else:
        hold = ""
    if hold:
        deps.absent.pop(pid, None)
        log.warning("публикация %s: unknown, решения нет — %s", pid, hold)
        return await _expire_unsure(conn, row, now, hold)
    first = deps.absent.setdefault(pid, now)                # первое чтение подряд, где поста нет
    if now < row["updated_at"] + UNKNOWN_WAIT:
        return 0                                            # пост может появиться позже и через полчаса
    why = f"поста нет в ленте канала {UNKNOWN_WAIT.total_seconds() / 60:.0f} мин после попытки"
    if row["fresh_until"] is None or row["fresh_until"] <= now:
        deps.absent.pop(pid, None)
        async with conn.transaction():
            done = await transition(conn, "publications", pid, "unknown", "expired", error=f"{why}, свежесть кончилась")
        if done:
            log.warning("публикация %s: %s, свежесть кончилась — expired", pid, why)
        return int(done)
    if now - first < FEED_EVERY:
        return 0                                            # слать снова — только если поста нет в двух чтениях подряд
    deps.absent.pop(pid, None)
    result = await _replan(conn, row, now, "unknown", why)
    log.warning("публикация %s: %s — %s", pid, why, result)
    if result == "replanned":
        at = await conn.fetchval("SELECT planned_at FROM publications WHERE id = $1", pid)
        local = at.astimezone(ZoneInfo(row["timezone"])).strftime("%H:%M")
        await _alert(conn, deps, f"unknown_resend:{pid}",
                     f"Публикация {pid}: поста нет в ленте {UNKNOWN_WAIT.total_seconds() / 60:.0f} мин — отправлю"
                     f" снова в {local} (время канала @{row['username']}); если в канале окажется два, удалите один.",
                     now)
    return int(result != "raced")


async def _sent_by_feed(conn: asyncpg.Connection, pid: int, old: str, username: str, post: FeedPost) -> bool:
    """Пост публикации нашёлся в ленте канала — `sent` по нему."""
    done = await transition(conn, "publications", pid, old, "sent", sent_at=post.at, external_id=str(post.id),
                            permalink=f"https://t.me/{username}/{post.id}", error=None)
    if done:
        log.warning("публикация %s: нашлась в ленте канала — сообщение №%s, %s", pid, post.id, post.at.isoformat())
    return done


async def _not_in_feed(conn: asyncpg.Connection, deps: PublishDeps, row, now: datetime) -> bool:
    """Перед повторной отправкой (attempts > 0: после `unknown`, /resend, 429, 401) — сверка с лентой канала: первое
    сообщение могло выйти позже, чем решили слать снова. True — поста в ленте нет, слать можно; пост есть — `sent`
    по нему; ленту не прочитать или она отстаёт — в этот проход не шлём."""
    pid, username = row["id"], row["username"]
    if not username:
        log.warning("публикация %s: повторная отправка, у канала нет username — ленту не сверить, не шлю", pid)
        return False
    last = deps.feed_read.get(username)
    posts = last[1] if last and now - last[0] < FEED_FRESH else (await _read_feed(deps, username, now))[0]
    if posts is None:
        log.warning("публикация %s: повторная отправка, лента не прочиталась — жду прохода", pid)
        return False
    key = lead(row["telegram_html"] or "")
    if not key:
        return True                                         # искать нечем; unknown без букв сюда не доходит
    same = sorted((p for p in posts if p.text.startswith(key)), key=lambda p: p.at)
    if same:
        async with conn.transaction():
            await _sent_by_feed(conn, pid, "planned", username, same[-1])
        return False
    last_id = await conn.fetchval(
        "SELECT max(external_id::bigint) FROM publications WHERE channel_id = $1 AND status = 'sent'"
        " AND external_id ~ '^[0-9]{1,18}$' AND coalesce(permalink, '') NOT LIKE 'dryrun:%'", row["channel_id"])
    if last_id is not None and max(p.id for p in posts) < last_id:
        log.warning("публикация %s: повторная отправка, лента отстаёт — жду прохода", pid)
        return False
    return True


async def publish_due(conn: asyncpg.Connection, deps: PublishDeps, now: datetime) -> int:
    """Отправляет созревшие публикации Telegram; возвращает число отправленных."""
    now = now.astimezone(timezone.utc)
    live = deps.mode == LIVE_MODE
    paused = bool(await get_setting(conn, PAUSED, False))
    links: dict[int, bool | None] = {}                       # None — ждать следующего прохода
    why: dict[int, str] = {}                                 # почему первоисточник не открылся
    since: dict[int, datetime | None] = {}                   # когда первоисточник не открылся впервые
    images: dict[tuple, bytes | None] = {}                   # (история, файл языка) → картинка
    waiting: dict[int, bool] = {}                            # история ждёт первоисточник (метка до проверки ссылки)
    sent = 0
    for row in await conn.fetch(_DUE, now, PLATFORM):
        pid = row["id"]
        if paused or row["channel_paused"]:
            continue
        sid = row["story_id"]
        if sid not in waiting:
            waiting[sid] = await get_setting(conn, f"{PRIMARY_WAIT}{sid}") is not None
        stale = row["planned_at"] < now - STALE
        # Ждущий первоисточник пост не перепланируется, пока ждёт: иначе через STALE правило ссылки (проверка раз в
        # LINK_RETRY, предел LINK_WAIT_MAX, конец свежести) переставало действовать до следующего слота.
        if stale and not waiting[sid]:
            await _replan(conn, row, now)
            continue
        if not live and deps.test_chat_id is None:
            log.error("публикация %s: режим %r без TEST_CHAT_ID — не отправляю", pid, deps.mode)
            continue
        file = row["draft_image_path"] or row["image_path"]     # файл языка канала, затем общий; адрес — запасной
        key = (sid, file)
        if sid not in links:                                   # сеть — вне транзакций, раз на историю
            urls = [u for u in (row["primary_url"], None if file else row["image_url"]) if u]
            if any(_ready_in(deps.fetcher, u) > FETCH_WAIT for u in urls):
                log.info("публикация %s: хост первоисточника или картинки на паузе — жду прохода", pid)
                wait = await get_setting(conn, f"{PRIMARY_WAIT}{sid}")   # пауза хоста не отменяет LINK_WAIT_MAX
                links[sid], why[sid] = None, HOST_PAUSED
                since[sid] = datetime.fromisoformat(wait["since"]) if wait else None
            else:
                links[sid], why[sid], since[sid] = await _link_ok(conn, deps, sid, row["primary_url"], now,
                                                                  row["urgent"])
        if links[sid] and stale:
            # Статья открылась, когда слот уже прошёл: дальше — как упущенный слот (тихие часы, лимиты дня, звук).
            await _replan(conn, row, now)
            continue
        if links[sid] and key not in images:
            images[key] = (_image_file(file) if file else await _image(deps.fetcher, row["image_url"]))
        if links[sid] and images.get(key) is None and (file or row["image_url"]):
            # У поста была картинка (владелец видел её в карточке), а теперь её нет: без картинки не публикуем.
            async with conn.transaction():
                failed = await transition(conn, "publications", pid, "planned", "failed",
                                          error="картинка поста недоступна")
            if failed:
                what = file or row["image_url"]
                log.error("публикация %s: картинка поста недоступна (%s)", pid, what)
                await _alert(conn, deps, f"pub_failed:{pid}",
                             f"Публикация {pid} (история {sid}) не отправлена: картинка поста недоступна ({what})."
                             " Без картинки не публикуем.", now)
            continue
        if links[sid] is None:
            # Алерты ожидания — служебные, не аварийные (ключи не на pub_): пост не потерян, он ждёт или опоздал.
            if row["fresh_until"] is not None and row["fresh_until"] <= now:
                error = f"первоисточник не открылся до конца свежести: {why[sid]}"
            elif since[sid] is not None and now >= since[sid] + LINK_WAIT_MAX:
                error = f"первоисточник не открылся за {LINK_WAIT_MAX.total_seconds() / 3600:.0f} ч: {why[sid]}"
            else:
                if why[sid] != HOST_PAUSED:
                    every = _every(URGENT_LINK_RETRY if row["urgent"] else LINK_RETRY)
                    await _alert(conn, deps, f"link_wait:{pid}",
                                 f"Публикация {pid} (история {sid}) ждёт: первоисточник — {why[sid]}, проверяю раз"
                                 f" в {every}.", now, LINK_WAIT_TTL)
                continue
            # Пост не плохой, он опоздал — expired, не failed.
            async with conn.transaction():
                done = await transition(conn, "publications", pid, "planned", "expired", error=error)
            if done:
                log.warning("публикация %s: %s", pid, error)
                await _alert(conn, deps, f"link_expired:{pid}", f"Публикация {pid} (история {sid}) снята: {error}.",
                             now, LINK_WAIT_TTL)
            continue

        if live and row["attempts"] and not await _not_in_feed(conn, deps, row, now):
            continue                                           # повтор: пост уже в канале или лента не прочиталась
        async with conn.transaction():                         # транзакция 1: захват и проверка
            p = await conn.fetchrow(_CLAIM, pid)
            if p is None:
                continue
            await conn.execute(f"SET LOCAL pg_trgm.similarity_threshold = {SIMILARITY}")
            dup = await conn.fetchval(_DUPLICATE, p["channel_id"], now - timedelta(days=DUPLICATE_DAYS),
                                      p["draft_id"], p["telegram_html"] or "")
            paused_now = bool(await get_setting(conn, PAUSED, False))
            if paused_now or p["paused"]:
                continue                                       # пауза поставлена только что — ждём
            reasons = guard_reasons(GuardInput(
                paused=paused_now, channel_paused=p["paused"],
                channel_active=p["active"], draft_lang=p["draft_lang"], channel_lang=p["channel_lang"],
                draft_topic=p["draft_topic"], channel_topic=p["channel_topic"], text=p["telegram_html"] or "",
                now=now, fresh_until=p["fresh_until"] or now, link_ok=links[sid], duplicate_recent=dup,
                link_why="" if links[sid] else why[sid]))
            if p["draft_status"] != "approved":
                reasons.append(f"черновик в статусе {p['draft_status']}")
            if reasons:
                await transition(conn, "publications", pid, "planned", "failed", error="; ".join(reasons))
            else:
                await conn.execute("UPDATE publications SET attempts = attempts + 1 WHERE id = $1", pid)
                await transition(conn, "publications", pid, "planned", "sending")
        if reasons:
            log.warning("публикация %s не отправлена: %s", pid, "; ".join(reasons))
            await _alert(conn, deps, f"pub_failed:{pid}",
                         f"Публикация {pid} (история {sid}) не отправлена: {'; '.join(reasons)}.", now)
            continue

        chat = p["external_id"] if live else deps.test_chat_id
        try:
            message_id = await deps.send(chat, p["telegram_html"], images.get(key), p["primary_url"], p["loud"])
        except TelegramRetryAfter as e:
            log.warning("публикация %s: flood control Telegram, пауза %s с", pid, e.retry_after)
            async with conn.transaction():
                await transition(conn, "publications", pid, "sending", "planned",
                                 planned_at=now + timedelta(seconds=e.retry_after), error=f"429: {e.retry_after} с")
            break                                              # остальным тоже ждать: лимит у бота общий
        except TelegramUnauthorizedError as e:
            async with conn.transaction():
                await transition(conn, "publications", pid, "sending", "planned", error=f"401: {str(e)[:300]}")
            await _alert(conn, deps, "pub_unauthorized",
                         f"Telegram ответил 401 — токен бота не принят, публикации стоят: {str(e)[:300]}.", now)
            break                                              # ошибка токена, не поста: дальше не шлём
        except REJECTED as e:
            async with conn.transaction():
                await transition(conn, "publications", pid, "sending", "failed", error=str(e)[:400])
            await _alert(conn, deps, f"pub_failed:{pid}",
                         f"Публикация {pid} (история {sid}): Telegram отказал — {str(e)[:300]}.", now)
            continue
        except Exception as e:
            log.exception("публикация %s: неизвестно, ушла ли", pid)
            async with conn.transaction():
                await transition(conn, "publications", pid, "sending", "unknown", error=type(e).__name__)
            break                                              # сеть до Telegram сбоит — остальным ждать
        if await _mark_sent(conn, pid, message_id, permalink(chat, p["username"], message_id, live), now):
            sent += 1
            log.info("публикация %s отправлена: чат %s, сообщение №%s", pid, chat, message_id)
        else:
            await _alert(conn, deps, f"pub_unmarked:{pid}",
                         f"Публикация {pid} ОТПРАВЛЕНА (сообщение Telegram №{message_id}, чат {chat}), но отметка"
                         f" не записалась в базу. Повторно не шлю; когда она станет unknown, worker отметит её по"
                         f" ленте канала.", now)
    await _forget_waits(conn, deps)
    return sent


async def _forget_waits(conn: asyncpg.Connection, deps: PublishDeps) -> None:
    """Ожидание первоисточника кончилось у всех публикаций истории (ушли, сняты, expired) — его следы не нужны: метка
    `primary_wait:` (кроме историй до публикаций — её мог оставить шаг проверки ссылок), срок перепроверки в
    `link_retry` и метки алертов ожидания. Префиксы — через starts_with: `_` в LIKE — любой знак."""
    await conn.execute(
        "DELETE FROM settings st WHERE starts_with(st.key, $1) AND NOT EXISTS (SELECT 1 FROM stories s"
        " WHERE s.id::text = substr(st.key, length($1) + 1) AND (s.status = ANY($2::text[]) OR EXISTS ("
        "SELECT 1 FROM drafts d JOIN publications p ON p.draft_id = d.id WHERE d.story_id = s.id"
        " AND p.status = 'planned')))", PRIMARY_WAIT, list(BEFORE_PUBLISH))
    await conn.execute(
        "DELETE FROM settings st WHERE (starts_with(st.key, 'alert:link_wait:') OR starts_with(st.key,"
        " 'alert:link_expired:')) AND NOT EXISTS (SELECT 1 FROM publications p"
        " WHERE p.id::text = split_part(st.key, ':', 3) AND p.status = 'planned')")
    if deps.link_retry:
        alive = {r["story_id"] for r in await conn.fetch(
            "SELECT DISTINCT d.story_id FROM publications p JOIN drafts d ON d.id = p.draft_id"
            " WHERE p.status = 'planned' AND d.story_id = ANY($1::int[])", list(deps.link_retry))}
        for sid in set(deps.link_retry) - alive:
            del deps.link_retry[sid]


async def finish_stories(conn: asyncpg.Connection, now: datetime) -> int:
    """`approved` истории, у которых все публикации завершены (`sent`/`failed`/`expired`): есть `sent` →
    `published`, иначе → `expired`. История без публикаций (активных каналов не было) закрывается `expired`, когда
    кончилось окно свежести. Возвращает число закрытых."""
    rows = await conn.fetch(
        "SELECT s.id, bool_or(p.status = 'sent') AS any_sent, count(p.id) AS n,"
        " bool_and(p.status = ANY($1::text[])) AS done, s.fresh_until"
        " FROM stories s LEFT JOIN drafts d ON d.story_id = s.id LEFT JOIN publications p ON p.draft_id = d.id"
        " WHERE s.status = 'approved' GROUP BY s.id", list(DONE))
    n = 0
    for r in rows:
        if r["n"] and r["done"]:
            if r["any_sent"]:
                n += await transition(conn, "stories", r["id"], "approved", "published", published_at=now)
            else:
                n += await transition(conn, "stories", r["id"], "approved", "expired", reason="ни одна публикация не ушла")
        elif not r["n"] and r["fresh_until"] is not None and r["fresh_until"] <= now:
            n += await transition(conn, "stories", r["id"], "approved", "expired", reason="не было активных каналов")
    return n


async def recover_sending(conn: asyncpg.Connection, now: datetime, older_than: timedelta | None = None) -> int:
    """`sending` → `unknown` (дальше её разбирает `resolve_unknown`). При старте worker (`older_than=None`) — все:
    прошлый процесс упал посреди отправки; периодически — старше `older_than` (SENDING_STUCK): отправка зависла."""
    if older_than is None:
        rows = await conn.fetch("SELECT id FROM publications WHERE status = 'sending'")
        why = "worker перезапущен посреди отправки"
    else:
        rows = await conn.fetch("SELECT id FROM publications WHERE status = 'sending' AND updated_at < $1",
                                now - older_than)
        why = "отправка зависла"
    n = 0
    for r in rows:
        if await transition(conn, "publications", r["id"], "sending", "unknown", error=why):
            n += 1
            log.warning("публикация %s: sending → unknown (%s)", r["id"], why)
    return n
