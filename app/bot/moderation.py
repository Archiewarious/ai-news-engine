"""Карточки модерации в чате бота: одно сообщение на историю (фото с подписью или текст) — отправка, переключение
языка, строка внизу после решения, замена и удаление старых. Отправка и правка — aiogram, состояние — в
`moderation_cards` (сообщение, file_id картинок по языкам)."""
import json
import logging
from datetime import datetime
from pathlib import Path

import asyncpg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputMediaPhoto, Message

from app.bot import cards
from app.config import LANGS
from app.pipeline import edit

log = logging.getLogger(__name__)

_STORY = ("SELECT s.*, t.name AS topic_name, t.passport,"
          " (SELECT cp.late FROM chief_picks cp WHERE cp.story_id = s.id ORDER BY cp.id DESC LIMIT 1) AS late"
          " FROM stories s JOIN topics t ON t.id = s.topic_id WHERE s.id = $1")


async def load(conn: asyncpg.Connection, sid: int) -> tuple[dict, list[dict]] | None:
    """История с темой, признаком «опоздали» и датой первоисточника и её черновики; нет истории — None."""
    s = await conn.fetchrow(_STORY, sid)
    if s is None:
        return None
    story = {**dict(s), "source_day": await edit.primary_date(conn, s)}
    drafts = [dict(r) for r in await conn.fetch(
        "SELECT lang, status, telegram_html, image_path FROM drafts WHERE story_id = $1", sid)]
    return story, drafts


def _post(drafts: list[dict], lang: str) -> str | None:
    return next((d["telegram_html"] for d in drafts if d["lang"] == lang and d["telegram_html"]), None)


def _image(story: dict, drafts: list[dict], lang: str) -> tuple[str, str] | None:
    """Картинка поста на языке: файл языка, общий файл истории, адрес картинки источника, файл другого языка."""
    own = next((d["image_path"] for d in drafts if d["lang"] == lang and d["image_path"]), None)
    other = next((d["image_path"] for d in drafts if d["image_path"]), None)
    for kind, value in (("file", own), ("file", story.get("image_path")), ("url", story.get("image_url")),
                        ("file", other)):
        if value:
            return kind, value
    return None


def _photo(story: dict, drafts: list[dict], lang: str, files: dict[str, str]) -> str | BufferedInputFile | None:
    """Что отдать Telegram: file_id, если эту картинку уже отправляли, иначе файл или адрес; нет картинки — None."""
    if files.get(lang):
        return files[lang]
    img = _image(story, drafts, lang)
    if img is None:
        return None
    kind, value = img
    if kind == "url":
        return value
    try:
        return BufferedInputFile(Path(value).read_bytes(), "image")
    except OSError as e:
        log.warning("история %s: картинка не читается (%s)", story["id"], e)
        return None


def card_keyboard(story: dict, drafts: list[dict], owner_langs: tuple[str, ...], lang: str) -> InlineKeyboardMarkup:
    return cards.card_keyboard(story["id"], lang, cards.card_langs(drafts, owner_langs),
                               cards.is_loud(story))


async def _files(conn: asyncpg.Connection, chat_id: int, message_id: int) -> dict[str, str]:
    raw = await conn.fetchval("SELECT files FROM moderation_cards WHERE chat_id = $1 AND message_id = $2",
                              chat_id, message_id)
    return json.loads(raw) if raw else {}


async def _remember(conn: asyncpg.Connection, chat_id: int, message_id: int, lang: str, sent: Message) -> None:
    if sent.photo:
        await conn.execute("UPDATE moderation_cards SET files = files || $3::jsonb WHERE chat_id = $1"
                           " AND message_id = $2", chat_id, message_id, json.dumps({lang: sent.photo[-1].file_id}))


async def send_card(bot: Bot, conn: asyncpg.Connection, chat_id: int, story: dict, drafts: list[dict],
                    owner_langs: tuple[str, ...], loud: bool) -> int | None:
    """Карточка одним сообщением: картинка поста с подписью (пост + сведения ≤ 1024) или, если картинки нет, она не
    читается или какой-то пост не помещается в подпись, — текстом. Показан первый язык карточки. None — показывать
    нечего (нет ни одного поста). Разметку, которую Telegram не принял, шлём обычным текстом."""
    langs = cards.card_langs(drafts, owner_langs)
    if not langs:
        return None
    shown = langs[0]
    kb, info = card_keyboard(story, drafts, owner_langs, shown), cards.info_lines(story, shown)
    msg = None
    photo = _photo(story, drafts, shown, {})
    if photo is not None and all(cards.compose(_post(drafts, x), [], "") is not None for x in langs):
        try:
            msg = await bot.send_photo(chat_id, photo, caption=cards.compose(_post(drafts, shown), info),
                                       parse_mode="HTML", reply_markup=kb, disable_notification=not loud)
        except TelegramBadRequest as e:
            log.warning("история %s: фото-карточка не ушла (%s) — шлю текстом", story["id"], e)
    if msg is None:
        text = cards.compose(_post(drafts, shown), info, "", cards.MSG_MAX) or _post(drafts, shown)
        try:
            msg = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb,
                                         disable_notification=not loud)
        except TelegramBadRequest as e:
            log.warning("история %s: Telegram не принял разметку карточки (%s) — шлю текстом", story["id"], e)
            msg = await bot.send_message(chat_id, text, parse_mode=None, reply_markup=kb,
                                         disable_notification=not loud)
    files = {shown: msg.photo[-1].file_id} if msg.photo else {}
    await conn.execute("INSERT INTO moderation_cards (story_id, chat_id, message_id, files) VALUES ($1, $2, $3, $4::jsonb)",
                       story["id"], chat_id, msg.message_id, json.dumps(files))
    return msg.message_id


async def deliver(bot: Bot, conn: asyncpg.Connection, chat_id: int, sid: int, owner_langs: tuple[str, ...],
                  loud: bool, now: datetime) -> int | None:
    """Карточка истории `checked` в чат; прежние карточки этой истории — удалены. Возвращает message_id, None — истории
    нет, она уже не на модерации или показывать нечего."""
    loaded = await load(conn, sid)
    if loaded is None or loaded[0]["status"] != "checked":
        return None
    mid = await send_card(bot, conn, chat_id, *loaded, owner_langs, loud)
    if mid is None:
        return None
    await conn.execute("UPDATE stories SET card_message_id = $2, card_sent_at = $3 WHERE id = $1", sid, mid, now)
    await retire_cards(bot, conn, sid, keep=mid)
    return mid


async def retire(bot: Bot, chat_id: int, message_id: int, note: str = cards.REPLACED) -> None:
    """Убирает сообщение бота из чата: удаляет, а если Telegram не даёт (старше 48 часов) — переписывает в одну строку."""
    try:
        await bot.delete_message(chat_id, message_id)
        return
    except TelegramAPIError:
        pass
    for edit_message in (lambda: bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=note,
                                                          parse_mode=None, reply_markup=None),
                         lambda: bot.edit_message_text(note, chat_id=chat_id, message_id=message_id,
                                                       parse_mode=None, reply_markup=None)):
        try:
            await edit_message()
            return
        except TelegramBadRequest:
            continue
    log.warning("сообщение %s в чате %s не удалось ни удалить, ни переписать", message_id, chat_id)


async def retire_cards(bot: Bot, conn: asyncpg.Connection, sid: int, note: str = cards.REPLACED,
                       keep: int | None = None) -> None:
    """Убирает отправленные карточки истории (кроме `keep`): новая карточка заменяет старые."""
    for r in await conn.fetch("SELECT id, chat_id, message_id FROM moderation_cards WHERE story_id = $1"
                              " AND replaced_at IS NULL AND message_id IS DISTINCT FROM $2", sid, keep):
        await retire(bot, r["chat_id"], r["message_id"], note)
        await conn.execute("UPDATE moderation_cards SET replaced_at = now() WHERE id = $1", r["id"])


async def show(bot: Bot, conn: asyncpg.Connection, msg: Message, sid: int, lang: str,
               owner_langs: tuple[str, ...], *, footer: str | list[str] = "",
               keyboard: InlineKeyboardMarkup | str | None = "card", switch: bool = False) -> bool:
    """Переписывает сообщение карточки `msg` постом на языке `lang`, сведениями и строкой `footer` внизу. keyboard:
    "card" — кнопки карточки, None — без кнопок, или своя. switch — сменить и картинку на картинку языка. False —
    собрать не вышло (нет поста на языке или пост с подписью не помещается): сообщение не тронуто."""
    loaded = await load(conn, sid)
    post = _post(loaded[1], lang) if loaded else None
    if post is None:
        return False
    story, drafts = loaded
    as_photo = bool(msg.photo)
    text = cards.compose(post, cards.info_lines(story, lang), footer,
                         cards.CAPTION_MAX if as_photo else cards.MSG_MAX)
    if text is None:
        return False
    if keyboard == "card":
        keyboard = card_keyboard(story, drafts, owner_langs, lang)
    where = dict(chat_id=msg.chat.id, message_id=msg.message_id)
    try:
        if as_photo and switch:
            media = _photo(story, drafts, lang, await _files(conn, msg.chat.id, msg.message_id))
            if media is not None:
                try:
                    sent = await bot.edit_message_media(InputMediaPhoto(media=media, caption=text, parse_mode="HTML"),
                                                        reply_markup=keyboard, **where)
                    if not isinstance(sent, bool):
                        await _remember(conn, msg.chat.id, msg.message_id, lang, sent)
                    return True
                except TelegramBadRequest as e:
                    if "not modified" in str(e):
                        return True
                    log.warning("история %s: картинку языка %s не сменить (%s) — меняю только подпись", sid, lang, e)
        if as_photo:
            await bot.edit_message_caption(caption=text, parse_mode="HTML", reply_markup=keyboard, **where)
        else:
            await bot.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard, **where)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise
    return True


async def planned_slots(conn: asyncpg.Connection, sid: int,
                        owner_langs: tuple[str, ...]) -> list[tuple[str, datetime, bool]]:
    """Когда выйдет одобренная история: язык, время и со звуком ли публикация Telegram — язык владельца первым."""
    rows = await conn.fetch(
        "SELECT c.lang, p.planned_at, p.loud FROM publications p JOIN channels c ON c.id = p.channel_id"
        " JOIN drafts d ON d.id = p.draft_id WHERE d.story_id = $1 AND p.status = 'planned'"
        " AND c.platform = 'telegram' AND p.planned_at IS NOT NULL", sid)
    order = [*owner_langs[:1], *LANGS]
    return sorted(((r["lang"], r["planned_at"], r["loud"]) for r in rows), key=lambda x: order.index(x[0]))
