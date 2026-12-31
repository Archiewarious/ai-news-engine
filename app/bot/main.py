"""Бот-модератор: aiogram 3, long polling, отвечает только ADMIN_IDS.

    python -m app.bot.main   — настройки из окружения (app.config.load_settings)

Структура: Dispatcher с роутером, фильтр админов, строгие шаблоны callback_data, обработчик
ошибок в лог, `delete_webhook(drop_pending_updates=False)` и `start_polling` только с message и callback_query;
SIGTERM aiogram обрабатывает сам — polling останавливается, фоновая задача снимается в shutdown.

Фоновая задача (раз в 20 с): карточки историй `checked` без `card_message_id` — первому из ADMIN_IDS, одним
сообщением на историю (срочные со звуком, остальные тихо; app/bot/moderation.py); модуль moderation темы выключен —
история одобряется сразу; история, которую погубил язык или критик (`discarded`, «не вышла: …»), — строка в
служебные алерты; устаревшие `checked` → `expired`, их карточка удаляется; сторож сердцебиения worker; служебные
алерты из `alert_queue` — в чат ALERTS_CHAT_ID или, если его нет, одной тихой сводкой в день. Напоминаний «ждёт
решения» и эскалации срочного нет. Боевой токен — только на сервере: getUpdates у токена один.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BotCommand, ErrorEvent

from app import alerts
from app.alerts import alert_once, digest_parts, queue_alert
from app.bot import handlers, moderation
from app.config import Settings, load_settings
from app.db import create_pool, get_setting, set_setting, transition
from app.logs import setup_logging
from app.pipeline.story import NOT_OUT, approve_story

log = logging.getLogger("bot")

TICK = 20                                  # с между проходами фоновой задачи
HEARTBEAT_STALE = timedelta(minutes=5)     # worker молчит дольше — алерт
HEARTBEAT_ALERT_TTL = timedelta(hours=1)
AUTO_BY = "autopilot"                      # approved_by, когда модуль moderation темы выключен
DIGEST_HOUR = 9                            # с этого часа (OWNER_TZ) уходит суточная сводка без чата алертов
DIGEST_KEY = "digest_sent_on"              # settings: дата последней сводки

_STORY = ("SELECT s.id, s.urgent, t.passport FROM stories s JOIN topics t ON t.id = s.topic_id"
          " WHERE s.status = 'checked'")


def _moderation(story) -> dict:
    return json.loads(story["passport"])["modules"]["moderation"]


async def send_cards(conn: asyncpg.Connection, bot: Bot, cfg: Settings, send, now: datetime) -> int:
    """Новые карточки владельцу; устаревшие `checked` → `expired` (карточка удаляется); модуль moderation выключен —
    одобрение сразу."""
    for r in await conn.fetch("SELECT id FROM stories WHERE status = 'checked' AND fresh_until <= $1", now):
        if await transition(conn, "stories", r["id"], "checked", "expired", reason="устарела без ответа модератора"):
            await moderation.retire_cards(bot, conn, r["id"], "устарела без решения")
    n = 0
    for s in await conn.fetch(_STORY + " AND s.card_message_id IS NULL ORDER BY s.urgent DESC, s.id"):
        # Одна карточка не держит остальные: Telegram её не принял — повтор не поможет
        # (пост длиннее 4096, битая разметка): метка и аварийный алерт; прочий сбой — повтор в следующем проходе.
        try:
            if not _moderation(s)["enabled"]:
                await approve_story(conn, s["id"], AUTO_BY, now, send=send)
                continue
            mid = await moderation.deliver(bot, conn, cfg.admin_ids[0], s["id"], cfg.owner_langs, s["urgent"], now)
        except TelegramBadRequest as e:
            log.error("история %s: Telegram не принял карточку: %s", s["id"], e)
            await conn.execute("UPDATE stories SET card_message_id = 0, card_sent_at = $2 WHERE id = $1", s["id"], now)
            try:
                await alert_once(conn, send, f"card_failed:{s['id']}", f"Карточка истории {s['id']} не ушла: Telegram"
                                 f" её не принял ({e.message}). История ждёт решения, но карточки нет.",
                                 timedelta(days=1), now)
            except Exception:
                log.exception("алерт о карточке истории %s не ушёл", s["id"])
            continue
        except Exception:
            log.exception("история %s: карточка не отправлена, повтор в следующем проходе", s["id"])
            continue
        if mid is None:   # показывать нечего: метка, чтобы не пробовать каждые 20 с
            log.error("история %s: у карточки нет ни одного поста", s["id"])
            await conn.execute("UPDATE stories SET card_message_id = 0, card_sent_at = $2 WHERE id = $1", s["id"], now)
            continue
        n += 1
    # Автор счёл, что интересного поста не выходит:
    # строка «не вышла» с причинами — в служебные алерты, не в чат карточек.
    for s in await conn.fetch("SELECT id, reason, primary_url FROM stories WHERE status = 'discarded'"
                              " AND card_message_id IS NULL AND reason LIKE $1 ORDER BY id", NOT_OUT + ":%"):
        langs = s["reason"].removeprefix(NOT_OUT + ":").strip().replace("; ", "\n")
        await queue_alert(conn, f"not_out:{s['id']}",
                          f"История {s['id']} не вышла ни в один канал.\n{langs}\n{s['primary_url'] or ''}".strip())
        await conn.execute("UPDATE stories SET card_message_id = 0, card_sent_at = $2 WHERE id = $1", s["id"], now)
    return n


async def _send_parts(conn: asyncpg.Connection, bot: Bot, chat_id: int, parts: list[tuple[str, list[int]]],
                      now: datetime, quiet: bool = False) -> None:
    """Сводку — сообщениями по очереди; отправленным помечаются только строки уже показанного сообщения. Сбой посреди
    — остальное ждёт следующего прохода."""
    for text, ids in parts:
        await bot.send_message(chat_id, text, parse_mode=None, **({"disable_notification": True} if quiet else {}))
        await conn.execute("UPDATE alert_queue SET sent_at = $2 WHERE id = ANY($1::bigint[])", ids, now)


async def flush_alerts(conn: asyncpg.Connection, bot: Bot, cfg: Settings, now: datetime) -> None:
    """Алерты из очереди, сообщениями до 4000 знаков (`digest_parts`: ничего не обрезается молча). Аварийные, которые
    не дошли сразу (Telegram был недоступен), — владельцу сейчас же, со звуком; не ушли и сейчас — останутся до
    следующего прохода. Служебные: есть ALERTS_CHAT_ID — сразу туда; нет — одна тихая сводка владельцу раз в день
    (после DIGEST_HOUR по OWNER_TZ)."""
    late = await conn.fetch("SELECT id, key, text, created_at FROM alert_queue WHERE sent_at IS NULL AND emergency"
                            " ORDER BY id")
    await _send_parts(conn, bot, cfg.admin_ids[0], digest_parts(
        [(r["id"], r["key"], f"{r['text']} (с {r['created_at']:%d.%m %H:%M} UTC)") for r in late]), now)
    rows = [(r["id"], r["key"], r["text"]) for r in await conn.fetch(
        "SELECT id, key, text FROM alert_queue WHERE sent_at IS NULL AND NOT emergency ORDER BY id")]
    if not rows:
        return
    if cfg.alerts_chat_id is not None:
        await _send_parts(conn, bot, cfg.alerts_chat_id, digest_parts(rows), now)
        return
    local = now.astimezone(ZoneInfo(cfg.owner_tz))
    if local.hour < DIGEST_HOUR or await get_setting(conn, DIGEST_KEY) == local.date().isoformat():
        return
    header = f"Служебные сообщения за сутки ({len({key for _, key, _ in rows})}):"
    await _send_parts(conn, bot, cfg.admin_ids[0], digest_parts(rows, header), now, quiet=True)
    await set_setting(conn, DIGEST_KEY, local.date().isoformat())


async def watch_heartbeat(conn: asyncpg.Connection, send, now: datetime) -> None:
    beat = await conn.fetchval("SELECT updated_at FROM settings WHERE key = 'worker_heartbeat'")
    if beat is None or beat < now - HEARTBEAT_STALE:
        await alert_once(conn, send, "worker_heartbeat",
                         f"Worker не обновлял сердцебиение с {beat:%d.%m %H:%M} UTC." if beat else
                         "Worker ни разу не отметил сердцебиение.", HEARTBEAT_ALERT_TTL, now)


async def background(bot: Bot, pool: asyncpg.Pool, cfg: Settings) -> None:
    send = handlers.alert_sender(bot, cfg.admin_ids[0])
    while True:
        now = datetime.now(timezone.utc)
        for name, step in (("карточки", lambda c: send_cards(c, bot, cfg, send, now)),
                           ("сердцебиение", lambda c: watch_heartbeat(c, send, now)),
                           ("служебные алерты", lambda c: flush_alerts(c, bot, cfg, now))):
            try:
                async with pool.acquire() as conn:
                    await step(conn)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("фоновая задача «%s» упала", name)
        await asyncio.sleep(TICK)


async def on_error(event: ErrorEvent) -> None:
    """Необработанная ошибка — в лог; бот работает дальше."""
    upd = event.update
    if isinstance(event.exception, TelegramBadRequest) and "query is too old" in str(event.exception):
        log.info("просроченный callback — пропускаю")
        return
    log.exception("ошибка обработчика: %s", event.exception)
    try:
        if upd.message:
            await upd.message.answer("Ошибка, подробности — в логе бота.", parse_mode=None)
        elif upd.callback_query:
            await upd.callback_query.answer("Ошибка, подробности — в логе бота.")
    except Exception:
        pass


async def main() -> None:
    cfg = load_settings()
    alerts.digest_mode = True   # неаварийные алерты (в т.ч. от одобрения) — в очередь, не владельцу
    pool = await create_pool(cfg.database_url)
    bot = Bot(cfg.telegram_bot_token,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(pool=pool, cfg=cfg)
    dp.include_router(handlers.router)
    dp.errors.register(on_error)
    tasks: set[asyncio.Task] = set()

    async def on_startup() -> None:
        tasks.add(asyncio.create_task(background(bot, pool, cfg)))

    async def on_shutdown() -> None:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    try:
        await bot.set_my_commands([
            BotCommand(command="list", description="истории, которые ждут решения"),
            BotCommand(command="queue", description="что запланировано на сутки"),
            BotCommand(command="pause", description="пауза: всё или канал по номеру"),
            BotCommand(command="resume", description="снять паузу"),
            BotCommand(command="budget", description="расход ИИ за месяц"),
            BotCommand(command="sent", description="публикация unknown отправлена"),
            BotCommand(command="resend", description="публикацию unknown отправить снова"),
            BotCommand(command="cancel", description="отменить ввод"),
        ])
        await bot.delete_webhook(drop_pending_updates=False)
        log.info("бот запущен, админов: %d", len(cfg.admin_ids))
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await bot.session.close()
        await pool.close()


if __name__ == "__main__":
    setup_logging("bot", load_settings().logs_dir)
    asyncio.run(main())
