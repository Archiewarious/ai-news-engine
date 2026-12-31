"""Проверка перед отправкой и формат картинки."""
import io
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from PIL import Image

from app.publish.guard import GuardInput, guard_reasons, image_ok
from app.publish.telegram import send_telegram

T = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
UK = "<b>Нова модель</b> вийшла сьогодні: що в ній змінилося і як її спробувати вже зараз."
BASE = GuardInput(paused=False, channel_paused=False, channel_active=True, draft_lang="uk", channel_lang="uk",
                  draft_topic=1, channel_topic=1, text=UK, now=T, fresh_until=T + timedelta(hours=5),
                  link_ok=True, duplicate_recent=False)


def g(**kw) -> GuardInput:
    return replace(BASE, **kw)


def test_guard_ok():                       assert guard_reasons(g()) == []
def test_guard_blocks_language_mismatch(): assert guard_reasons(g(draft_lang="ru", channel_lang="uk"))
def test_guard_blocks_text_in_other_language():
    assert guard_reasons(g(text="Новая модель вышла сегодня: что в ней изменилось и как её попробовать уже сейчас."))
def test_guard_blocks_topic_mismatch():    assert guard_reasons(g(channel_topic=2))
def test_guard_blocks_inactive_channel():  assert guard_reasons(g(channel_active=False))
def test_guard_blocks_expired():           assert guard_reasons(g(now=T, fresh_until=T - timedelta(minutes=1)))
def test_guard_blocks_pause_and_dead_link(): assert len(guard_reasons(g(paused=True, link_ok=False))) == 2
def test_guard_names_link_reason():
    assert any("адрес не годится (BlockedAddress)" in r
               for r in guard_reasons(g(link_ok=False, link_why="адрес не годится (BlockedAddress)")))
def test_guard_blocks_channel_pause():     assert guard_reasons(g(channel_paused=True))
def test_guard_blocks_duplicate():         assert guard_reasons(g(duplicate_recent=True))
def test_guard_blocks_empty_text():        assert guard_reasons(g(text="<b> </b>"))


def test_image_ok_formats():                                      # 
    assert image_ok(b"\xff\xd8\xff" + b"0" * 100) and image_ok(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    assert not image_ok(b"RIFF\x00\x00\x00\x00WEBP") and not image_ok(b"\xff\xd8\xff" + b"0" * (8 * 1024 * 1024))
    assert not image_ok(b"") and not image_ok(b"GIF89a" + b"0" * 100)


class FakeBot:
    def __init__(self, photo_error: Exception | None = None, fail_times: int = 99):
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[bytes] = []
        self.photo_error, self.fail_times = photo_error, fail_times

    async def send_photo(self, chat_id, photo, **kw):
        self.calls.append(("photo", {"chat_id": chat_id, **kw}))
        self.sent.append(getattr(photo, "data", b""))
        if self.photo_error and len([c for c in self.calls if c[0] == "photo"]) <= self.fail_times:
            raise self.photo_error
        return type("M", (), {"message_id": 7})()

    async def send_message(self, chat_id, text, **kw):
        self.calls.append(("message", {"chat_id": chat_id, "text": text, **kw}))
        return type("M", (), {"message_id": 8})()


JPEG = b"\xff\xd8\xff" + b"0" * 100


def _real_png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (800, 400), "#336699").save(out, "PNG")
    return out.getvalue()


async def test_short_text_with_image_is_photo_without_preview():
    bot = FakeBot()
    assert await send_telegram(bot, -1, UK, JPEG, "https://x.example/a", loud=False) == 7
    kind, kw = bot.calls[0]
    assert kind == "photo" and kw["caption"] == UK and kw["disable_notification"] is True and len(bot.calls) == 1


async def test_long_text_with_image_is_one_message_without_image():
    """Пост длиннее подписи — одно сообщение без картинки: два (фото, затем текст) при 429 на тексте повторяли фото,
    при 400 оставляли фото без текста."""
    bot = FakeBot()
    assert await send_telegram(bot, -1, "я" * 1100, JPEG, "https://x.example/a", loud=True) == 8
    assert [k for k, _ in bot.calls] == ["message"] and bot.calls[0][1]["link_preview_options"].is_disabled is True


async def test_without_image_is_plain_message_with_preview_disabled():
    bot = FakeBot()
    await send_telegram(bot, "@chan", UK, None, "https://x.example/a", loud=True)
    kind, kw = bot.calls[0]
    assert kind == "message" and kw["link_preview_options"].is_disabled is True   # чужой карточки сайта под постом нет


async def test_photo_rejected_is_retried_as_jpeg_then_raises():     # 
    err = TelegramBadRequest(method=SendPhoto(chat_id=-1, photo="x"), message="IMAGE_PROCESS_FAILED")
    bot = FakeBot(photo_error=err, fail_times=1)
    assert await send_telegram(bot, -1, UK, _real_png(), "https://x.example/a", loud=True) == 7
    assert [k for k, _ in bot.calls] == ["photo", "photo"]                  # текстом не отправлено
    assert bot.sent[1][:2] == bytes([0xFF, 0xD8])                          # повтор — JPEG
    bot = FakeBot(photo_error=err)
    with pytest.raises(TelegramBadRequest):                                  # опять отказ — пост без картинки не уходит
        await send_telegram(bot, -1, UK, _real_png(), "https://x.example/a", loud=True)
    assert [k for k, _ in bot.calls] == ["photo", "photo"]
