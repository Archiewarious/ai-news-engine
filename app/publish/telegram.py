"""Отправка поста в Telegram через aiogram `Bot` без polling — getUpdates остаётся боту.

Ошибки Bot API не ловятся здесь (кроме первого отказа в картинке): что делать с 429, 400/403 и обрывом, решает
runner. Превью ссылок выключено всегда: чужая карточка сайта под постом не нужна, ссылка остаётся в тексте.
"""
import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, LinkPreviewOptions

from app.imagecheck import as_jpeg
from app.textutil import visible_len

log = logging.getLogger(__name__)

CAPTION_MAX = 1024


NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def _photo(bot, chat_id, image, quiet: bool, caption: str | None):
    """sendPhoto; 400 — один повтор той же картинкой, перекодированной в JPEG (байты), и снова 400 — наружу."""
    kw = {"disable_notification": quiet}
    if caption is not None:
        kw.update(caption=caption, parse_mode="HTML")
    photo = BufferedInputFile(image, "image") if isinstance(image, bytes) else image
    try:
        return await bot.send_photo(chat_id, photo, **kw)
    except TelegramBadRequest:
        jpeg = as_jpeg(image) if isinstance(image, bytes) else None
        if jpeg is None:
            raise
        return await bot.send_photo(chat_id, BufferedInputFile(jpeg, "image"), **kw)


async def send_telegram(bot, chat_id: int | str, html: str, image, preview_url: str, loud: bool) -> int:
    """Картинка и подпись ≤ 1024 видимых знаков — один `sendPhoto`; без картинки и текст длиннее подписи — один
    `sendMessage` без картинки: пост — всегда одно сообщение. Два (фото, затем текст) нарушали «не больше одного
    раза»: 429 на тексте — повтор с фото ещё раз, 400 — фото без текста. Превью ссылок
    выключено. Telegram не принял картинку — повтор JPEG, и если опять отказ — исключение (короткий пост без картинки
    молча не уходит). image — байты, адрес (str) или готовый InputFile; preview_url оставлен в сигнатуре для
    вызывающих. Возвращает message_id."""
    quiet = not loud
    if image is not None and visible_len(html) <= CAPTION_MAX:
        return (await _photo(bot, chat_id, image, quiet, html)).message_id
    if image is not None:
        log.warning("пост длиннее подписи к картинке (%d знаков) — уходит одним сообщением без картинки",
                    visible_len(html))
    msg = await bot.send_message(chat_id, html, parse_mode="HTML", disable_notification=quiet,
                                 link_preview_options=NO_PREVIEW)
    return msg.message_id
