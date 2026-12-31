"""Модерация в боте: одна карточка на историю, переключение языка, решения правят то же сообщение, список ожидающих,
служебные алерты (без настоящего Telegram: бот — запись вызовов)."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from aiogram.types import BufferedInputFile, InputMediaPhoto

from app import alerts
from app.bot import cards, handlers, moderation
from app.bot.main import flush_alerts, send_cards
from tests.db.test_schedule_story import LANGS, topic

NOW = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
CHAT = 555
OWNER = ("ru", "uk")
CFG = SimpleNamespace(owner_langs=OWNER, owner_tz="Europe/Kyiv", admin_ids=(CHAT,), alerts_chat_id=None, topics_dir=None)
FAR = datetime(2099, 1, 1, tzinfo=UTC)


class Pool:
    def __init__(self, conn):
        self.conn = conn

    async def execute(self, *args):   # как у asyncpg.Pool
        return await self.conn.execute(*args)

    def acquire(self):
        conn = self.conn

        class Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False
        return Ctx()


class FakeBot:
    """Запоминает вызовы; отправленные сообщения получают номера 100, 101, …; delete_message для `old` падает."""

    def __init__(self, old: tuple[int, ...] = ()):
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 100
        self.old = old

    def _msg(self, chat_id: int, photo: bool):
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id, chat=SimpleNamespace(id=chat_id),
                               photo=[SimpleNamespace(file_id=f"fid{self.next_id}")] if photo else None)

    async def send_photo(self, chat_id, photo, **kw):
        self.calls.append(("send_photo", {"chat_id": chat_id, "photo": photo, **kw}))
        return self._msg(chat_id, True)

    async def send_message(self, chat_id, text, **kw):
        self.calls.append(("send_message", {"chat_id": chat_id, "text": text, **kw}))
        return self._msg(chat_id, False)

    async def edit_message_media(self, media, **kw):
        self.calls.append(("edit_message_media", {"media": media, **kw}))
        return self._msg(kw["chat_id"], True)

    async def edit_message_caption(self, **kw):
        self.calls.append(("edit_message_caption", kw))

    async def edit_message_text(self, text, **kw):
        self.calls.append(("edit_message_text", {"text": text, **kw}))

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete_message", {"chat_id": chat_id, "message_id": message_id}))
        if message_id in self.old:
            raise TelegramBadRequest(DeleteMessage(chat_id=chat_id, message_id=message_id), "message can't be deleted")

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def post(lang: str, extra: str = "") -> str:
    return f"<b>Борщ {lang}</b>\n\nТекст поста {lang}.{extra}\n\n@borsch_{lang}"


async def story(conn, tmp_path, *, status="checked", urgent=False, images: Path | None = None, extra="",
                why="редкий рецепт") -> int:
    tid = await conn.fetchval("select id from topics where slug = 'demo'") or await topic(conn, tmp_path)
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, urgent, score, why, fresh_until, primary_url,"
        " fact_card) values ($1, $2, 'Borscht', 'recipe', $3, 8, $4, $5, 'https://chef.example.com/a', $6::jsonb)"
        " returning id", tid, status, urgent, why, FAR,
        json.dumps({"stage": "done", "readers": {"ru": {"retell": "Повар варит борщ", "stumbles": "нигде"}}}))
    for lang in LANGS:
        path = None
        if images is not None:
            path = images / f"{sid}_{lang}.png"
            path.write_bytes(b"png-" + lang.encode())
        await conn.execute("insert into drafts (story_id, lang, status, telegram_html, image_path)"
                           " values ($1, $2, 'passed', $3, $4)", sid, lang, post(lang, extra), path and str(path))
    return sid


def card_msg(bot_msg_id: int, *, photo=True):
    return SimpleNamespace(message_id=bot_msg_id, chat=SimpleNamespace(id=CHAT), edit_reply_markup=AsyncMock(),
                           photo=[SimpleNamespace(file_id="x")] if photo else None)


async def test_card_is_one_photo_message_with_post_info_and_buttons(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    assert bot.names() == ["send_photo"] and mid == 101                       # одно сообщение, без ответов и приписок
    call = bot.calls[0][1]
    assert isinstance(call["photo"], BufferedInputFile) and call["photo"].data == b"png-ru"   # картинка языка карточки
    assert call["caption"].startswith(post("ru")) and cards.DIVIDER in call["caption"]
    assert "Читатель понял: Повар варит борщ" in call["caption"] and call["disable_notification"] is True
    assert [b.callback_data for b in call["reply_markup"].inline_keyboard[0]] == [f"ap:{sid}:ru", f"ed:{sid}:ru",
                                                                                   f"rj:{sid}:ru"]
    assert [b.text for b in call["reply_markup"].inline_keyboard[1]] == ["• RU", "UA", "ES", "EN"]
    row = await conn.fetchrow("select message_id, files from moderation_cards where story_id = $1", sid)
    assert row["message_id"] == 101 and json.loads(row["files"]) == {"ru": "fid101"}
    assert await conn.fetchval("select card_message_id from stories where id = $1", sid) == 101


async def test_urgent_card_with_sound(conn, tmp_path):
    sid = await story(conn, tmp_path, urgent=True, images=tmp_path)
    bot = FakeBot()
    await moderation.deliver(bot, conn, CHAT, sid, OWNER, True, NOW)
    assert bot.calls[0][1]["disable_notification"] is False and "срочно" in bot.calls[0][1]["caption"]


async def test_text_card_without_image_or_when_post_does_not_fit(conn, tmp_path):
    bot = FakeBot()
    await moderation.deliver(bot, conn, CHAT, await story(conn, tmp_path), OWNER, False, NOW)          # картинки нет
    await moderation.deliver(bot, conn, CHAT, await story(conn, tmp_path, images=tmp_path, extra="я" * 1100),
                             OWNER, False, NOW)                                                       # пост > 1024
    assert bot.names() == ["send_message", "send_message"]
    assert bot.calls[1][1]["text"].startswith(post("ru", "я" * 1100))                                 # пост цел


async def test_language_switch_edits_same_message_and_caches_file_id(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    msg = card_msg(mid)
    assert await moderation.show(bot, conn, msg, sid, "es", OWNER, switch=True)
    name, call = bot.calls[0]
    assert bot.names() == ["edit_message_media"] and isinstance(call["media"], InputMediaPhoto)
    assert isinstance(call["media"].media, BufferedInputFile) and call["media"].media.data == b"png-es"
    assert call["media"].caption.startswith(post("es")) and call["message_id"] == mid
    assert [b.text for b in call["reply_markup"].inline_keyboard[1]] == ["RU", "UA", "• ES", "EN"]
    files = json.loads(await conn.fetchval("select files from moderation_cards where message_id = $1", mid))
    assert set(files) == {"ru", "es"}
    bot.calls.clear()                                                         # назад на RU — file_id, без загрузки
    assert await moderation.show(bot, conn, msg, sid, "ru", OWNER, switch=True)
    assert bot.calls[0][1]["media"].media == "fid101"
    assert "send_message" not in bot.names() and "send_photo" not in bot.names()


async def test_switch_text_card_edits_text(conn, tmp_path):
    sid = await story(conn, tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    assert await moderation.show(bot, conn, card_msg(mid, photo=False), sid, "en", OWNER, switch=True)
    assert bot.names() == ["edit_message_text"] and bot.calls[0][1]["text"].startswith(post("en"))
    assert not await moderation.show(bot, conn, card_msg(mid), sid, "ru", OWNER, footer="x" * 3000)   # не влезло — не тронуто
    assert bot.names() == ["edit_message_text"]


async def test_new_card_replaces_old_one_and_old_message_becomes_one_line(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot(old=(101,))                                                   # первая карточка «старше 48 часов»
    first = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    second = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    assert (first, second) == (101, 102)
    assert ("delete_message", {"chat_id": CHAT, "message_id": 101}) in bot.calls
    edit = next(c for n, c in bot.calls if n == "edit_message_caption")
    assert edit["message_id"] == 101 and edit["caption"] == "заменено" and edit["reply_markup"] is None
    rows = await conn.fetch("select message_id, replaced_at is not null as gone from moderation_cards"
                            " where story_id = $1 order by id", sid)
    assert [(r["message_id"], r["gone"]) for r in rows] == [(101, True), (102, False)]
    assert await moderation.deliver(bot, conn, CHAT, await story(conn, tmp_path, status="approved"),
                                    OWNER, False, NOW) is None                  # не на модерации — карточки нет


async def test_approve_edits_card_with_slots_and_removes_buttons(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    cb = SimpleNamespace(data=f"ap:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(mid),
                         answer=AsyncMock())
    await handlers.cb_approve(cb, Pool(conn), bot, CFG)
    assert bot.names() == ["edit_message_caption"]                              # то же сообщение, нового нет
    edit = bot.calls[0][1]
    assert edit["reply_markup"] is None and edit["caption"].startswith(post("ru"))
    footer = edit["caption"].splitlines()[-1]
    assert footer.startswith("✅ Одобрено · выйдет (по вашему времени): RU ") and "UA " in footer
    assert await conn.fetchval("select status from stories where id = $1", sid) == "approved"
    await handlers.cb_approve(cb, Pool(conn), bot, CFG)                         # второй раз: алерт и кнопок нет
    cb.answer.assert_awaited_with("Уже не на модерации: approved", show_alert=True)


async def test_reject_with_reason_and_custom_text(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    msg = card_msg(mid)
    cb = SimpleNamespace(data=f"rj:{sid}:uk", from_user=SimpleNamespace(id=CHAT), message=msg, answer=AsyncMock())
    await handlers.cb_reject(cb, Pool(conn), bot, CFG)                          # кнопки сменились причинами
    kb = bot.calls[0][1]["reply_markup"]
    assert [b.text for row in kb.inline_keyboard for b in row][:5] == ["Скучно", "Ошибка факта", "Не наша тема",
                                                                       "Уже было", "✍️ Своими словами"]
    assert bot.calls[0][1]["caption"].startswith(post("uk"))                    # язык не потерялся
    cb = SimpleNamespace(data=f"rr:{sid}:facts:uk", from_user=SimpleNamespace(id=CHAT), message=msg,
                         answer=AsyncMock())
    await handlers.cb_reject_reason(cb, Pool(conn), bot, CFG)
    edit = bot.calls[-1][1]
    assert edit["caption"].splitlines()[-1] == "❌ Отклонено: ошибка факта" and edit["reply_markup"] is None
    fb = await conn.fetchrow("select reason_code, text from feedback where story_id = $1", sid)
    assert (fb["reason_code"], fb["text"]) == ("facts", "ошибка факта")
    assert await conn.fetchval("select status from stories where id = $1", sid) == "rejected"
    assert not any(n in ("send_message", "send_photo") for n in bot.names())


async def test_reject_in_own_words_next_message_is_the_reason(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    cb = SimpleNamespace(data=f"rc:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(mid),
                         answer=AsyncMock())
    await handlers.cb_reject_custom(cb, Pool(conn), bot, CFG)
    assert bot.calls[0][1]["caption"].splitlines()[-1] == cards.REJECT_ASK
    reply = SimpleNamespace(text="Не понятно, зачем это читать", from_user=SimpleNamespace(id=CHAT),
                            delete=AsyncMock(), answer=AsyncMock())              # обычное сообщение, не ответ на карточку
    await handlers.on_text(reply, Pool(conn), bot, CFG)
    assert bot.calls[-1][1]["caption"].splitlines()[-1] == "❌ Отклонено: Не понятно, зачем это читать"
    fb = await conn.fetchrow("select reason_code, text from feedback where story_id = $1", sid)
    assert (fb["reason_code"], fb["text"]) == ("custom", "Не понятно, зачем это читать")
    assert await conn.fetchval("select status from stories where id = $1", sid) == "rejected"
    reply.answer.assert_not_awaited()
    reply.delete.assert_awaited()


async def test_edit_next_plain_message_goes_to_editor_as_comment(conn, tmp_path, monkeypatch):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    bot.calls.clear()
    msg = card_msg(mid)
    cb = SimpleNamespace(data=f"ed:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=msg, answer=AsyncMock())
    await handlers.cb_edit(cb, Pool(conn), bot, CFG)
    assert bot.calls[0][1]["caption"].splitlines()[-1] == cards.EDIT_ASK
    state = await handlers._wait_get(conn, CHAT)                                # ожидание — в базе, переживает деплой
    assert (state["kind"], state["sid"], state["lang"]) == ("instruct", sid, "ru")
    seen = []

    async def fake_instruct(conn_, p, sid_, lang, text, now):
        seen.append((sid_, lang, text))

    monkeypatch.setattr(handlers, "instruct", fake_instruct)
    monkeypatch.setattr(handlers, "_passport", lambda cfg, slug: object())
    reply = SimpleNamespace(text="короче", from_user=SimpleNamespace(id=CHAT), delete=AsyncMock(), answer=AsyncMock())
    await handlers.on_text(reply, Pool(conn), bot, CFG)                         # обычное сообщение, не ответ на карточку
    assert seen == [(sid, "ru", "короче")] and await handlers._wait_get(conn, CHAT) is None
    assert bot.calls[-1][1]["caption"].splitlines()[-1] == cards.EDIT_SENT and bot.calls[-1][1]["reply_markup"] is None
    reply.delete.assert_awaited()                                               # сообщение владельца убрано из чата
    reply.answer.assert_not_awaited()                                           # и новых сообщений бот не слал
    assert "send_message" not in bot.names()


async def test_list_shows_waiting_and_pick_moves_card_down(conn, tmp_path):
    bot = FakeBot()
    first = await story(conn, tmp_path, images=tmp_path)
    second = await story(conn, tmp_path, images=tmp_path)
    for sid in (first, second):
        await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=CHAT), answer=AsyncMock())
    await handlers.cmd_list(msg, Pool(conn), CFG)
    text = msg.answer.await_args.args[0]
    assert text.startswith("Ждут решения (2):") and "1. Борщ ru · Demo" in text
    assert [b.callback_data for b in msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0]] == [
        f"ls:{first}", f"ls:{second}"]
    bot.calls.clear()
    cb = SimpleNamespace(data=f"ls:{first}", message=SimpleNamespace(chat=SimpleNamespace(id=CHAT)), answer=AsyncMock())
    await handlers.cb_list_pick(cb, Pool(conn), bot, CFG)
    assert bot.names()[0] == "send_photo" and bot.names().count("delete_message") == 1   # новая вниз, старая удалена
    assert bot.calls[0][1]["disable_notification"] is True


async def test_send_cards_quiet_urgent_loud_and_no_service_chatter(conn, tmp_path):
    bot = FakeBot()
    quiet = await story(conn, tmp_path, images=tmp_path)
    urgent = await story(conn, tmp_path, urgent=True, images=tmp_path)
    stale = await story(conn, tmp_path, images=tmp_path)
    await conn.execute("update stories set fresh_until = $2 where id = $1", stale, NOW - timedelta(hours=1))
    gone = await story(conn, tmp_path, status="discarded")
    await conn.execute("update stories set reason = 'не вышла: критик — неинтересно (2/5): скучно' where id = $1", gone)
    assert await send_cards(conn, bot, CFG, AsyncMock(), NOW) == 2
    photos = [c for n, c in bot.calls if n == "send_photo"]
    assert [c["disable_notification"] for c in photos] == [False, True]         # срочная первой и со звуком
    assert bot.names().count("send_photo") == 2 and "send_message" not in bot.names()   # «не вышла» — не в чат карточек
    assert await conn.fetchval("select status from stories where id = $1", stale) == "expired"
    queued = await conn.fetchval("select text from alert_queue where key = $1", f"not_out:{gone}")
    assert "не вышла ни в один канал" in queued and "критик — неинтересно" in queued
    assert quiet and urgent
    assert await send_cards(conn, bot, CFG, AsyncMock(), NOW) == 0              # повторно ничего не шлёт


async def test_one_bad_card_does_not_block_others(conn, tmp_path):
    """Пост длиннее 4096 — Telegram не принимает карточку: раньше send_cards падал на ней каждые 20 с и модерация
    вставала для всех тем. Теперь — метка, аварийный алерт, остальные карточки уходят."""
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendPhoto

    class Picky(FakeBot):
        async def send_photo(self, chat_id, photo, **kw):
            if "ЯЯЯ" in (kw.get("caption") or ""):
                raise TelegramBadRequest(method=SendPhoto(chat_id=chat_id, photo="x"), message="MESSAGE_TOO_LONG")
            return await super().send_photo(chat_id, photo, **kw)

        async def send_message(self, chat_id, text, **kw):
            if "ЯЯЯ" in text:
                raise TelegramBadRequest(method=SendPhoto(chat_id=chat_id, photo="x"), message="MESSAGE_TOO_LONG")
            return await super().send_message(chat_id, text, **kw)
    bot = Picky()
    bad = await story(conn, tmp_path, images=tmp_path)
    await conn.execute("update drafts set telegram_html = telegram_html || ' ЯЯЯ' where story_id = $1", bad)
    good = await story(conn, tmp_path, images=tmp_path)
    send = AsyncMock()
    assert await send_cards(conn, bot, CFG, send, NOW) == 1
    assert await conn.fetchval("select card_message_id from stories where id = $1", bad) == 0
    assert await conn.fetchval("select card_message_id from stories where id = $1", good) > 0
    assert f"Карточка истории {bad} не ушла" in send.await_args.args[0]
    assert alerts.is_emergency(f"card_failed:{bad}")
    assert await send_cards(conn, bot, CFG, send, NOW) == 0 and send.await_count == 1   # повторов нет


async def test_late_emergency_alert_goes_to_owner_at_once(conn):
    """Аварийный алерт, который не дошёл сразу, бот шлёт владельцу в ближайший проход — не в суточную сводку и
    не в чат служебных; Telegram снова недоступен — алерт ждёт следующего прохода."""
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage
    await alerts.queue_alert(conn, "pub_failed:7", "публикация 7 не ушла", emergency=True)
    await alerts.queue_alert(conn, "stuck:stories:written", "застряло")

    class Down(FakeBot):
        async def send_message(self, chat_id, text, **kw):
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="нет сети")
    with pytest.raises(TelegramNetworkError):
        await flush_alerts(conn, Down(), CFG, NOW)
    assert await conn.fetchval("select count(*) from alert_queue where sent_at is null") == 2
    bot = FakeBot()
    await flush_alerts(conn, bot, CFG, NOW)                                  # 07:00 по Киеву — до суточной сводки
    (name, kw), = bot.calls
    assert kw["chat_id"] == CFG.admin_ids[0] and "публикация 7 не ушла" in kw["text"] and "застряло" not in kw["text"]
    assert kw.get("disable_notification") is not True
    assert await conn.fetchval("select key from alert_queue where sent_at is null") == "stuck:stories:written"


@pytest.mark.parametrize("emergency, chat", [(True, None), (False, None), (False, -777)])
async def test_many_alerts_go_in_parts_and_each_marked_after_shown(conn, emergency, chat):
    """60 алертов не влезают в одно сообщение: раньше хвост «… и ещё N» помечался отправленным, не будучи показан.
    Теперь — несколько сообщений до 4000 знаков; строка помечена только после того, как её сообщение ушло."""
    for i in range(60):
        await alerts.queue_alert(conn, f"k:{i}", f"алерт номер {i}: " + "x" * 120, emergency=emergency)
    shown = []

    class Watching(FakeBot):
        async def send_message(self, chat_id, text, **kw):
            marked = {r["key"] for r in await conn.fetch("select key from alert_queue where sent_at is not null")}
            assert marked <= set(shown)                                # помечены только уже показанные
            shown.extend(f"k:{i}" for i in range(60) if f"алерт номер {i}: " in text)
            return await super().send_message(chat_id, text, **kw)
    bot = Watching()
    cfg = SimpleNamespace(**{**CFG.__dict__, "alerts_chat_id": chat})
    await flush_alerts(conn, bot, cfg, datetime(2026, 11, 2, 8, 0, tzinfo=UTC))   # 10:00 в Киеве — час сводки
    texts = [kw["text"] for _, kw in bot.calls]
    assert len(texts) > 1 and all(len(t) <= 4000 for t in texts) and sorted(shown) == sorted(f"k:{i}" for i in range(60))
    assert await conn.fetchval("select count(*) from alert_queue where sent_at is not null") == 60


async def test_alert_routing_and_flush(conn):
    sent = []

    async def send(text):
        sent.append(text)
    alerts.digest_mode = True
    try:
        assert await alerts.alert_once(conn, send, "budget100:2026-11", "стоп по бюджету", timedelta(hours=1), NOW)
        assert await alerts.alert_once(conn, send, "stuck:stories:written", "застряло", timedelta(hours=1), NOW)
        assert await alerts.alert_once(conn, send, "pub_failed:3", "не опубликовано", timedelta(hours=1), NOW)
    finally:
        alerts.digest_mode = False
    assert sent == ["стоп по бюджету", "не опубликовано"]                       # аварийные — сразу
    assert await conn.fetchval("select array_agg(key) from alert_queue where sent_at is null") == ["stuck:stories:written"]

    bot = FakeBot()
    morning = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)                           # 10:00 в Киеве — час сводки пришёл
    await flush_alerts(conn, bot, CFG, datetime(2026, 11, 2, 5, 0, tzinfo=UTC))   # 07:00 — рано
    assert not bot.calls
    await flush_alerts(conn, bot, CFG, morning)
    assert bot.names() == ["send_message"] and bot.calls[0][1]["disable_notification"] is True
    assert bot.calls[0][1]["chat_id"] == CHAT and "застряло" in bot.calls[0][1]["text"]
    await alerts.queue_alert(conn, "source:1:x", "источник упал")
    await flush_alerts(conn, bot, CFG, morning + timedelta(hours=1))            # сегодня сводка уже была
    assert bot.names() == ["send_message"]

    chat_cfg = SimpleNamespace(**{**CFG.__dict__, "alerts_chat_id": -777})
    await flush_alerts(conn, bot, chat_cfg, datetime(2026, 11, 2, 5, 0, tzinfo=UTC))   # есть чат алертов — сразу туда
    assert bot.calls[-1][1]["chat_id"] == -777 and "источник упал" in bot.calls[-1][1]["text"]
    assert await conn.fetchval("select count(*) from alert_queue where sent_at is null") == 0


async def test_text_without_waiting_gets_one_short_hint_and_cancel_restores_card(conn, tmp_path):
    sid = await story(conn, tmp_path, images=tmp_path)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    stray = SimpleNamespace(text="привет", from_user=SimpleNamespace(id=CHAT), delete=AsyncMock(), answer=AsyncMock())
    await handlers.on_text(stray, Pool(conn), bot, CFG)
    stray.answer.assert_awaited_once()
    cb = SimpleNamespace(data=f"ed:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(mid),
                         answer=AsyncMock())
    await handlers.cb_edit(cb, Pool(conn), bot, CFG)
    cb = SimpleNamespace(data=f"lg:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(mid),
                         answer=AsyncMock())
    await handlers.cb_lang(cb, Pool(conn), bot, CFG)                            # «Отмена» — ожидание снято, кнопки вернулись
    assert await handlers._wait_get(conn, CHAT) is None
    assert bot.calls[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data == f"ap:{sid}:ru"


async def test_sound_toggle_changes_card_and_schedule_follows_owner(conn, tmp_path):
    from app.schedule import schedule_story
    sid = await story(conn, tmp_path, images=tmp_path)
    await conn.execute("update stories set score = 7 where id = $1", sid)        # главред: тихо (ниже порога канала)
    bot = FakeBot()
    mid = await moderation.deliver(bot, conn, CHAT, sid, OWNER, False, NOW)
    first = bot.calls[0][1]
    assert first["reply_markup"].inline_keyboard[-1][0].text == "🔕 Тихо" and "· тихо" in first["caption"]
    bot.calls.clear()
    cb = SimpleNamespace(data=f"sd:{sid}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(mid),
                         answer=AsyncMock())
    await handlers.cb_sound(cb, Pool(conn), bot, CFG)                            # владелец включил звук
    call = bot.calls[0][1]
    assert call["reply_markup"].inline_keyboard[-1][0].text == "🔔 Со звуком" and "· со звуком" in call["caption"]
    assert await conn.fetchval("select loud_override from stories where id = $1", sid) is True
    await handlers.cb_sound(cb, Pool(conn), bot, CFG)                            # и обратно
    assert bot.calls[-1][1]["reply_markup"].inline_keyboard[-1][0].text == "🔕 Тихо"
    await handlers.cb_sound(cb, Pool(conn), bot, CFG)
    await conn.execute("update stories set approved_by = 'x', status = 'approved' where id = $1", sid)
    await conn.execute("update drafts set status = 'approved' where story_id = $1", sid)
    await schedule_story(conn, sid, NOW)
    loud = await conn.fetch("select p.loud from publications p join drafts d on d.id = p.draft_id"
                            " join channels c on c.id = p.channel_id where d.story_id = $1 and c.platform = 'telegram'",
                            sid)
    assert loud and all(r["loud"] for r in loud)                                 # расписание взяло выбор владельца
    urgent = await story(conn, tmp_path, urgent=True, images=tmp_path)
    bot.calls.clear()
    umid = await moderation.deliver(bot, conn, CHAT, urgent, OWNER, True, NOW)
    first = bot.calls[0][1]
    assert first["reply_markup"].inline_keyboard[-1][0].text == "🔔 Со звуком" and "срочно, со звуком" in first["caption"]
    bot.calls.clear()
    cb = SimpleNamespace(data=f"sd:{urgent}:ru", from_user=SimpleNamespace(id=CHAT), message=card_msg(umid),
                         answer=AsyncMock())
    await handlers.cb_sound(cb, Pool(conn), bot, CFG)                            # и у срочного звук решаем
    assert bot.calls[0][1]["reply_markup"].inline_keyboard[-1][0].text == "🔕 Тихо"
    assert "срочно, тихо" in bot.calls[0][1]["caption"]
    assert await conn.fetchval("select loud_override from stories where id = $1", urgent) is False


async def test_send_cards_autopilot_approves_without_card(conn, tmp_path):
    """Модуль moderation темы выключен («посты сразу в каналы») — история одобряется сама,
    карточка владельцу не уходит, публикации запланированы."""
    bot = FakeBot()
    sid = await story(conn, tmp_path, images=tmp_path)
    await conn.execute("update topics set passport = jsonb_set(passport, '{modules,moderation,enabled}', 'false')"
                       " where slug = 'demo'")
    assert await send_cards(conn, bot, CFG, AsyncMock(), NOW) == 0
    row = await conn.fetchrow("select status, approved_by from stories where id = $1", sid)
    assert (row["status"], row["approved_by"]) == ("approved", "autopilot")
    assert "send_photo" not in bot.names() and "send_message" not in bot.names()
    assert await conn.fetchval("select count(*) from publications p join drafts d on d.id = p.draft_id"
                               " where d.story_id = $1 and p.status = 'planned'", sid) > 0
