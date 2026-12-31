"""Обработчики бота-модератора: кнопки карточки, правка, отказ с причиной, команды.

Карточка истории — одно сообщение; все действия правят его же (строка внизу), новых сообщений не шлют. Язык, который
показан в карточке, несёт callback_data кнопок. Отвечает только `ADMIN_IDS` в личке, остальных молча игнорирует.
callback_data принимается только целиком по шаблону: чужой клиент пришлёт что угодно.
Ожидание следующего сообщения админа (причина отказа, правка) — в памяти процесса: реплика бота одна; любая команда
ожидание сбрасывает.
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot import cards, moderation
from app.bot.cards import REASONS, label
from app.config import LANGS, Settings
from app.db import get_setting, set_setting, transition
from app.llm.jobs import month_spend
from app.llm.pause import PAUSED_REPLY, ai_paused
from app.passport import Passport, load_all
from app.pipeline import edit
from app.pipeline.story import approve_story, reject_story
from app.publish.runner import PAUSED   # ключ settings общей паузы: один на бота и публикатор

log = logging.getLogger(__name__)
router = Router()

ID = r"[0-9]{1,18}"
LANG = "|".join(LANGS)
CB = {
    "ap": rf"ap:({ID}):({LANG})", "ed": rf"ed:({ID}):({LANG})", "rj": rf"rj:({ID}):({LANG})",
    "lg": rf"lg:({ID}):({LANG})", "sd": rf"sd:({ID}):({LANG})", "rc": rf"rc:({ID}):({LANG})",
    "rr": rf"rr:({ID}):({'|'.join(REASONS)}):({LANG})", "ls": rf"ls:({ID})",
}
CB_RX = {k: re.compile(rf"\A{v}\Z") for k, v in CB.items()}
STALE = "Эта карточка устарела — актуальная внизу чата или в /list"

WAIT_TTL = timedelta(hours=6)   # ожидание текста старше этого не считаем: владелец уже о нём забыл


# Ожидание следующего сообщения владельца (что ждём — reject | instruct, история, язык, карточка) — в settings, а не
# в памяти: бот перезапускается при каждом деплое, и ожидание не должно теряться.
async def _wait_set(conn: asyncpg.Connection, user: int, kind: str, sid: int, lang: str, card: Message) -> None:
    await set_setting(conn, f"waiting:{user}", {"kind": kind, "sid": sid, "lang": lang, "chat_id": card.chat.id,
                                                "message_id": card.message_id, "photo": bool(card.photo),
                                                "at": datetime.now(timezone.utc).isoformat()})


async def _wait_get(conn: asyncpg.Connection, user: int) -> dict | None:
    state = await get_setting(conn, f"waiting:{user}")
    if state is None or datetime.fromisoformat(state["at"]) < datetime.now(timezone.utc) - WAIT_TTL:
        return None
    return state


async def _wait_clear(pool_or_conn, user: int) -> None:
    await pool_or_conn.execute("DELETE FROM settings WHERE key = $1", f"waiting:{user}")


def _card_of(state: dict) -> SimpleNamespace:
    """Сообщение карточки по сохранённому состоянию: хватает того, что нужно `moderation.show`."""
    return SimpleNamespace(chat=SimpleNamespace(id=state["chat_id"]), message_id=state["message_id"],
                           photo=[1] if state["photo"] else None)


class Admin(Filter):
    async def __call__(self, event, cfg: Settings) -> bool:
        return event.from_user is not None and event.from_user.id in cfg.admin_ids


router.message.filter(F.chat.type == ChatType.PRIVATE, Admin())
router.callback_query.filter(Admin())


def _cb(name: str):
    rx = CB_RX[name]
    return F.data.func(lambda d: d is not None and rx.match(d) is not None)


def _args(cb: CallbackQuery, name: str) -> tuple[str, ...]:
    return CB_RX[name].match(cb.data).groups()


def alert_sender(bot: Bot, chat_id: int):
    async def send(text: str) -> None:
        await bot.send_message(chat_id, text[:4000], parse_mode=None)
    return send


def _passport(cfg: Settings, slug: str) -> Passport | None:
    passports, _ = load_all(cfg.topics_dir)
    return next((p for p in passports if p.slug == slug), None)


async def _status(conn: asyncpg.Connection, sid: int) -> str | None:
    return await conn.fetchval("SELECT status FROM stories WHERE id = $1", sid)


async def _dead(cb: CallbackQuery, conn: asyncpg.Connection, sid: int) -> bool:
    """История уже не на модерации: кнопки карточки мертвы — убираем их и говорим об этом. True — дальше не идём."""
    status = await _status(conn, sid)
    if status == "checked":
        return False
    await cb.answer(f"Уже не на модерации: {status}", show_alert=True)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass
    return True


# ----------------------------------------------------------------------------- переключение языка, отмена

@router.callback_query(_cb("lg"))
async def cb_lang(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    """RU · UA · ES · EN — тот же пост на другом языке в том же сообщении; она же — «Назад» и «Отмена»."""
    sid, lang = int(_args(cb, "lg")[0]), _args(cb, "lg")[1]
    async with pool.acquire() as conn:
        await _wait_clear(conn, cb.from_user.id)
        if await _dead(cb, conn, sid):
            return
        ok = await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs, switch=True)
    if ok:
        await cb.answer()
    else:
        await cb.answer(f"{label(lang)}: пост не помещается в подпись к картинке", show_alert=True)


@router.callback_query(_cb("sd"))
async def cb_sound(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    """«🔔 Со звуком / 🔕 Тихо»: выбор владельца вместо решения главреда; расписание берёт его при одобрении."""
    sid, lang = int(_args(cb, "sd")[0]), _args(cb, "sd")[1]
    async with pool.acquire() as conn:
        if await _dead(cb, conn, sid):
            return
        row = await conn.fetchrow("SELECT s.score, s.loud_override, t.passport FROM stories s"
                                  " JOIN topics t ON t.id = s.topic_id WHERE s.id = $1", sid)
        await conn.execute("UPDATE stories SET loud_override = $2, updated_at = now() WHERE id = $1", sid,
                           not cards.is_loud(dict(row)))
        await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs)
    await cb.answer()


# ----------------------------------------------------------------------------- одобрение

@router.callback_query(_cb("ap"))
async def cb_approve(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    sid, lang = int(_args(cb, "ap")[0]), _args(cb, "ap")[1]
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        ok = await approve_story(conn, sid, str(cb.from_user.id), now, send=alert_sender(bot, cfg.admin_ids[0]))
        if not ok:
            await _dead(cb, conn, sid)
            return
        slots = await moderation.planned_slots(conn, sid, cfg.owner_langs)
        await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs, keyboard=None,
                              footer=cards.approved_footers(slots, cfg.owner_tz, now))
    await cb.answer("Одобрено")


# ----------------------------------------------------------------------------- отказ

@router.callback_query(_cb("rj"))
async def cb_reject(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    sid, lang = int(_args(cb, "rj")[0]), _args(cb, "rj")[1]
    async with pool.acquire() as conn:
        if await _dead(cb, conn, sid):
            return
        await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs, footer="❌ Почему отказываем?",
                              keyboard=cards.reasons_keyboard(sid, lang))
    await cb.answer()


async def _do_reject(conn: asyncpg.Connection, bot: Bot, cfg: Settings, card: Message, sid: int, lang: str,
                     by: int, code: str, text: str) -> bool:
    """Отказ из `checked`; карточка сменяет кнопки строкой «Отклонено: …», причина остаётся в `feedback`
    (`reject_story`). False — история уже не на модерации."""
    if not await reject_story(conn, sid, str(by), code, text):
        return False
    await moderation.show(bot, conn, card, sid, lang, cfg.owner_langs, keyboard=None,
                          footer=cards.rejected_footers(text))
    return True


@router.callback_query(_cb("rr"))
async def cb_reject_reason(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    sid, code, lang = int(_args(cb, "rr")[0]), _args(cb, "rr")[1], _args(cb, "rr")[2]
    async with pool.acquire() as conn:
        if not await _do_reject(conn, bot, cfg, cb.message, sid, lang, cb.from_user.id, code, REASONS[code]):
            await _dead(cb, conn, sid)
            return
    await cb.answer("Отклонено")


@router.callback_query(_cb("rc"))
async def cb_reject_custom(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    sid, lang = int(_args(cb, "rc")[0]), _args(cb, "rc")[1]
    async with pool.acquire() as conn:
        await _wait_set(conn, cb.from_user.id, "reject", sid, lang, cb.message)
        await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs, footer=cards.REJECT_ASK,
                              keyboard=cards.back_keyboard(sid, lang))
    await cb.answer()


# ----------------------------------------------------------------------------- правка

@router.callback_query(_cb("ed"))
async def cb_edit(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    """Бот просит прислать правку ответом: подсказка — строкой внизу карточки, кнопки — «Отмена». При паузе ИИ
    правку принять некому — одна строка в ответ, ожидание не включается."""
    if ai_paused():
        await cb.answer(PAUSED_REPLY, show_alert=True)
        return
    sid, lang = int(_args(cb, "ed")[0]), _args(cb, "ed")[1]
    async with pool.acquire() as conn:
        if await _dead(cb, conn, sid):
            return
        await _wait_set(conn, cb.from_user.id, "instruct", sid, lang, cb.message)
        await moderation.show(bot, conn, cb.message, sid, lang, cfg.owner_langs, footer=cards.EDIT_ASK,
                              keyboard=cards.back_keyboard(sid, lang))
    await cb.answer()


async def instruct(conn: asyncpg.Connection, p: Passport, sid: int, lang: str, text: str, now: datetime) -> str | None:
    """Комментарий владельца: правка автора сразу на всех языках (`edit.instruct`). None — поставлено. При паузе ИИ —
    отказ одной строкой."""
    if ai_paused():
        return PAUSED_REPLY
    return await edit.instruct(conn, p, sid, lang, text, now)


# ----------------------------------------------------------------------------- список ожидающих

@router.message(Command("list"))
async def cmd_list(msg: Message, pool: asyncpg.Pool, cfg: Settings) -> None:
    """Одно сообщение со списком историй, которые ждут решения: номер, заголовок, тема. Кнопка с номером приносит
    карточку вниз чата, старая удаляется."""
    await _wait_clear(pool, msg.from_user.id)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT s.id, s.title, t.name AS topic, (SELECT d.telegram_html FROM drafts d WHERE d.story_id = s.id"
            " AND d.status = 'passed' AND d.lang = $1) AS post FROM stories s JOIN topics t ON t.id = s.topic_id"
            " WHERE s.status = 'checked' AND s.card_message_id > 0 ORDER BY s.urgent DESC, s.id",
            cfg.owner_langs[0])
    if not rows:
        await msg.answer("Ждущих решения историй нет.", parse_mode=None)
        return
    lines = [f"{i}. {cards.headline(r['post'] or r['title'])} · {r['topic']}" for i, r in enumerate(rows, 1)]
    buttons = [InlineKeyboardButton(text=str(i), callback_data=f"ls:{r['id']}") for i, r in enumerate(rows, 1)]
    kb = InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 6] for i in range(0, len(buttons), 6)])
    await msg.answer(f"Ждут решения ({len(rows)}):\n" + "\n".join(lines), parse_mode=None, reply_markup=kb)


@router.callback_query(_cb("ls"))
async def cb_list_pick(cb: CallbackQuery, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    sid = int(_args(cb, "ls")[0])
    async with pool.acquire() as conn:
        mid = await moderation.deliver(bot, conn, cb.message.chat.id, sid, cfg.owner_langs, False,
                                       datetime.now(timezone.utc))
    await cb.answer("Карточка внизу" if mid else "Уже не на модерации", show_alert=not mid)


@router.callback_query()
async def cb_stale(cb: CallbackQuery) -> None:
    """Кнопка старой карточки (прежний вид или чужой шаблон)."""
    await cb.answer(STALE, show_alert=True)


# ----------------------------------------------------------------------------- команды

@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    """Отменяет ввод правки или причины: карточка получает прежние кнопки, команда из чата убирается."""
    async with pool.acquire() as conn:
        state = await _wait_get(conn, msg.from_user.id)
        await _wait_clear(conn, msg.from_user.id)
        if state is not None:
            await moderation.show(bot, conn, _card_of(state), state["sid"], state["lang"], cfg.owner_langs)
    await _forget(msg)


async def _forget(msg: Message) -> None:
    """Сообщение владельца, уже обработанное, убираем из чата: в нём остаются только карточки."""
    try:
        await msg.delete()
    except TelegramAPIError:
        pass


@router.message(Command("queue"))
async def cmd_queue(msg: Message, pool: asyncpg.Pool, cfg: Settings) -> None:
    await _wait_clear(pool, msg.from_user.id)
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT c.id AS ch, c.lang, c.platform, c.paused, p.planned_at, p.loud, d.story_id FROM publications p"
            " JOIN channels c ON c.id = p.channel_id JOIN drafts d ON d.id = p.draft_id"
            " WHERE p.status = 'planned' AND p.planned_at < $1 ORDER BY c.id, p.planned_at", now + timedelta(days=1))
        waiting_cards = await conn.fetchval("SELECT count(*) FROM stories WHERE status = 'checked'")
        paused = await get_setting(conn, PAUSED, False)
    lines = [f"На модерации историй: {waiting_cards}." + (" Публикации на общей паузе." if paused else "")]
    if not rows:
        lines.append("На ближайшие 24 часа ничего не запланировано.")
    tz = ZoneInfo(cfg.owner_tz)
    for r in rows:
        at = r["planned_at"].astimezone(tz).strftime("%d.%m %H:%M")
        lines.append(f"канал {r['ch']} {label(r['lang'])}/{r['platform']}{' (пауза)' if r['paused'] else ''}:"
                     f" {at} — история {r['story_id']}{'' if r['loud'] else ', тихо'}")
    await msg.answer("\n".join(lines)[:4000], parse_mode=None)


async def _pause(msg: Message, pool: asyncpg.Pool, arg: str | None, on: bool) -> None:
    await _wait_clear(pool, msg.from_user.id)
    word = "на паузе" if on else "сняты с паузы"
    async with pool.acquire() as conn:
        if not arg:
            await set_setting(conn, PAUSED, on)
            await msg.answer(f"Все публикации {word}.")
            return
        if not arg.strip().isdigit():
            await msg.answer("Нужен номер канала из /queue, например /pause 3.")
            return
        r = await conn.fetchrow("UPDATE channels SET paused = $2, updated_at = now() WHERE id = $1"
                                " RETURNING lang, platform", int(arg), on)
    await msg.answer(f"Канал {arg} ({label(r['lang'])}/{r['platform']}): публикации {word}." if r
                     else f"Канала {arg} нет.")


@router.message(Command("pause"))
async def cmd_pause(msg: Message, command: CommandObject, pool: asyncpg.Pool) -> None:
    await _pause(msg, pool, command.args, True)


@router.message(Command("resume"))
async def cmd_resume(msg: Message, command: CommandObject, pool: asyncpg.Pool) -> None:
    await _pause(msg, pool, command.args, False)


@router.message(Command("budget"))
async def cmd_budget(msg: Message, pool: asyncpg.Pool, cfg: Settings) -> None:
    await _wait_clear(pool, msg.from_user.id)
    async with pool.acquire() as conn:
        spent = await month_spend(conn, datetime.now(timezone.utc))
    await msg.answer(f"Расход ИИ за месяц: ${spent:.2f} из ${cfg.budget_usd} ({spent / cfg.budget_usd:.0%}).")


async def _pub_fix(msg: Message, pool: asyncpg.Pool, arg: str | None, new: str) -> None:
    """/sent и /resend — для публикации `unknown`: отправка подтверждена вручную или нужна повторная."""
    await _wait_clear(pool, msg.from_user.id)
    if not arg or not arg.strip().isdigit():
        await msg.answer(f"Нужен номер публикации: /{'sent' if new == 'sent' else 'resend'} 123.")
        return
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        fields = {"sent_at": now} if new == "sent" else {"planned_at": now}
        ok = await transition(conn, "publications", int(arg), "unknown", new, **fields)
    await msg.answer(f"Публикация {arg}: " + ("отмечена отправленной." if new == "sent" else "отправится повторно.")
                     if ok else f"Публикация {arg} не в статусе unknown — ничего не меняю.")


@router.message(Command("sent"))
async def cmd_sent(msg: Message, command: CommandObject, pool: asyncpg.Pool) -> None:
    await _pub_fix(msg, pool, command.args, "sent")


@router.message(Command("resend"))
async def cmd_resend(msg: Message, command: CommandObject, pool: asyncpg.Pool) -> None:
    await _pub_fix(msg, pool, command.args, "planned")


@router.message(F.text)
async def on_text(msg: Message, pool: asyncpg.Pool, bot: Bot, cfg: Settings) -> None:
    """Следующее сообщение владельца после «Исправить» (комментарий для редактора) или «Своими словами» в отказе
    (причина) — отвечать на карточку не нужно. Ответ бота — строкой внизу карточки; сообщение владельца после
    обработки удаляется из чата."""
    user = msg.from_user.id
    if msg.text.startswith("/"):
        await _wait_clear(pool, user)
        await msg.answer("Команды: /list /queue /pause /resume /budget /sent /resend /cancel")
        return
    async with pool.acquire() as conn:
        state = await _wait_get(conn, user)
        if state is None:
            await msg.answer("Чтобы поправить или отклонить пост, нажмите кнопку под его карточкой. Команды: /list.")
            return
        await _wait_clear(conn, user)
        kind, sid, lang, card, text = state["kind"], state["sid"], state["lang"], _card_of(state), msg.text.strip()
        if kind == "reject":
            if not await _do_reject(conn, bot, cfg, card, sid, lang, user, "custom", text):
                await msg.answer(f"История {sid} уже не на модерации.")
                return
        else:
            slug = await conn.fetchval("SELECT t.slug FROM stories s JOIN topics t ON t.id = s.topic_id"
                                       " WHERE s.id = $1", sid)
            p = _passport(cfg, slug) if slug else None
            err = ("паспорт темы не загрузился — правка невозможна" if p is None else
                   await instruct(conn, p, sid, lang, text, datetime.now(timezone.utc)))
            if err is None:
                await moderation.show(bot, conn, card, sid, lang, cfg.owner_langs, footer=cards.EDIT_SENT,
                                      keyboard=None)
            else:
                await moderation.show(bot, conn, card, sid, lang, cfg.owner_langs, footer=f"✏️ Не вышло: {err}")
    await _forget(msg)
