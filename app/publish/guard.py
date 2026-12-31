"""Проверка перед отправкой: чистые функции без сети и базы — данные собирает runner."""
from dataclasses import dataclass
from datetime import datetime

from app.textutil import detect_lang, strip_html

IMAGE_MAX_BYTES = 8 * 1024 * 1024
_JPEG = b"\xff\xd8\xff"
_PNG = b"\x89PNG"


@dataclass(frozen=True)
class GuardInput:
    paused: bool             # общая пауза (settings.paused)
    channel_paused: bool
    channel_active: bool     # канал выключен после планирования — публикация не уходит
    draft_lang: str
    channel_lang: str
    draft_topic: int
    channel_topic: int
    text: str                # telegram_html черновика
    now: datetime
    fresh_until: datetime
    link_ok: bool            # ссылка на первоисточник есть и может открыться (app.http.check_link)
    duplicate_recent: bool   # похожий пост в этом канале за 7 дней (pg_trgm)
    link_why: str = ""       # почему ссылка не годится (app.http.check_link)


def guard_reasons(g: GuardInput) -> list[str]:
    """Причины не отправлять; пусто — можно."""
    reasons = []
    if g.paused:
        reasons.append("общая пауза публикаций")
    if g.channel_paused:
        reasons.append("канал на паузе")
    if not g.channel_active:
        reasons.append("канал выключен")
    if g.draft_topic != g.channel_topic:
        reasons.append(f"тема черновика {g.draft_topic} не совпадает с темой канала {g.channel_topic}")
    plain = strip_html(g.text)
    if g.draft_lang != g.channel_lang:
        reasons.append(f"язык черновика {g.draft_lang} не совпадает с языком канала {g.channel_lang}")
    elif (found := detect_lang(plain)) is not None and found != g.channel_lang:
        reasons.append(f"текст по буквам — {found}, а канал {g.channel_lang}")
    if not plain.strip():
        reasons.append("пустой текст")
    if g.now >= g.fresh_until:
        reasons.append("окно свежести закончилось")
    if not g.link_ok:
        reasons.append(f"ссылка на первоисточник не годится: {g.link_why}" if g.link_why
                       else "ссылки на первоисточник нет или её адрес не откроется никогда")
    if g.duplicate_recent:
        reasons.append("похожий пост в этом канале за 7 дней")
    return reasons


def image_ok(data: bytes) -> bool:
    """JPEG или PNG по первым байтам и не больше 8 МБ."""
    return len(data) <= IMAGE_MAX_BYTES and (data.startswith(_JPEG) or data.startswith(_PNG))
