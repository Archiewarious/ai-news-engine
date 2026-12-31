"""Картинка поста: выбор по `modules.images.order` темы и сохранение.

Способы по порядку, берём первый подошедший:
- source — официальная картинка первоисточника (og:image или картинка README репозитория), если прошла проверку
  `app.imagecheck.og_verdict`; одна на все языки. WebP и прочее перекодируется в JPEG;
- card — фирменная карточка на языке канала из `fact_card.card` (тексты пишет редактор), по файлу на язык;
- screenshot — блок страницы вокруг цитаты, только если сервис скриншотов нашёл на нём что показать (таблица, код,
  график, запись изменений; юридический и сплошной текст — нет); в рамке бренда, по файлу на язык;
- cover — заголовок истории на фирменном фоне (запасной), none — остановиться без картинки.
Файлы лежат в `images_dir`: `<история>.<png|jpg>` — общий (`stories.image_path`), `<история>_<язык>.png` — по языку
(`drafts.image_path`; публикатор и бот берут его раньше общего). Правка редактором меняет карточку — `image_at`
сбрасывается и картинка собирается заново.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

import asyncpg

from app import screenshot as shots
from app.cover import cover
from app.http import Fetcher, host_key
from app.imagecheck import image_stats, og_verdict, prepare
from app.passport import TRUSTS, Passport
from app.pipeline import materials as mats
from app.pipeline.edit import date_text, primary_date
from app.postcard import card_png, card_spec, framed_png
from app.publish.guard import image_ok

log = logging.getLogger(__name__)

IMAGES_PER_PASS = 5   # историй за проход attach_images (скриншот — до 40 с)
LIVE_STORY = ("selected", "written", "checked", "approved")
PNG = b"\x89PNG"


@dataclass
class Picked:
    way: str                                        # source | card | screenshot | cover | none
    shared: bytes | None = None                     # файл на все языки
    per_lang: dict[str, bytes] = field(default_factory=dict)   # файл на каждый язык
    image_url: str | None = None                    # адрес официальной картинки, если взята она


async def official_image(fetcher: Fetcher, url: str) -> bytes | None:
    """Файл официальной картинки (JPEG/PNG до 8 МБ) или None: не скачалась, мала или вытянута, не прошла `og_verdict`."""
    try:
        r = await fetcher.get(url)
    except Exception as e:
        log.info("официальная картинка %s не скачалась: %s", url, type(e).__name__)
        return None
    got = prepare(r.content) if r.status == 200 else None
    if got is None:
        log.info("официальная картинка %s не подходит (HTTP %s, не картинка, мала или вытянута)", url, r.status)
        return None
    data, pic = got
    ok, why = og_verdict(image_stats(pic), url)
    if not ok:
        log.info("официальная картинка %s отброшена: %s", url, why)
    return data if ok else None


def _label(raw, url: str | None) -> str:
    """Строка «кто» внизу рамки скриншота: источник из карточки редактора, иначе хост первоисточника."""
    text = " ".join(str((raw or {}).get("source") or "").split())
    return text or host_key(url or "")


async def pick_images(p: Passport, fetcher: Fetcher, *, source: str | None, url: str | None, confirmed: bool,
                      key_phrase: str | None, title: str, cards: dict, dates: dict[str, str | None]) -> Picked:
    """Картинка истории по порядку `modules.images.order`. source — адрес официальной картинки (только у
    подтверждённого первоисточника), cards — `fact_card.card` (язык → тексты), dates — язык → дата первоисточника
    словами или None."""
    m = p.module("images")
    card_cfg = m["card"]
    brand_dir = p.dir / card_cfg["brand"] if card_cfg else None
    cards = cards if isinstance(cards, dict) else {}
    for way in m["order"]:
        if way == "none":
            break
        if way == "source" and source:
            if data := await official_image(fetcher, source):
                return Picked("source", shared=data, image_url=source)
        elif way == "card" and card_cfg:
            specs = {lang: card_spec(cards.get(lang)) for lang in p.languages}
            if all(specs.values()):   # карточка — на всех языках или ни на одном: канал не должен выбиваться из ряда
                png = await asyncio.to_thread(lambda: {lang: card_png(spec, p.signature(lang) or "", dates.get(lang),
                                                                      card_cfg, brand_dir)
                                                       for lang, spec in specs.items()})
                return Picked("card", per_lang=png)
        elif way == "screenshot" and confirmed and url and key_phrase:
            if shot := await shots.screenshot(url, key_phrase):
                if not card_cfg:
                    return Picked("screenshot", shared=shot)
                png = await asyncio.to_thread(lambda: {
                    lang: framed_png(shot, " · ".join(x for x in (_label(cards.get(lang), url), dates.get(lang)) if x),
                                     p.signature(lang) or "", card_cfg, brand_dir) for lang in p.languages})
                return Picked("screenshot", per_lang=png)
        elif way == "cover" and m["cover"]:
            try:
                return Picked("cover", shared=cover(title, p.dir / m["cover"]["brand"], m["cover"]))
            except Exception:   # нет шрифта или логотипа — пост без картинки, но не без поста
                log.exception("обложка не нарисовалась")
    return Picked("none")


def _write(images_dir: Path, name: str, data: bytes) -> str | None:
    """Файл в images_dir; не JPEG/PNG до 8 МБ — не пишем (путь None)."""
    if not image_ok(data):
        return None
    images_dir.mkdir(parents=True, exist_ok=True)
    file = images_dir / name
    file.write_bytes(data)
    return str(file)


async def attach_images(conn: asyncpg.Connection, p: Passport, images_dir: Path, fetcher: Fetcher) -> int:
    """Картинка историям с готовой карточкой фактов (`image_at` пуст): `pick_images`, файлы — в images_dir, пути —
    в `stories.image_path` (общий) и `drafts.image_path` (по языку); адрес официальной картинки остаётся в
    `image_url`, только если взята она. Неподтверждённый первоисточник — без официальной картинки и скриншота.
    Возвращает число историй."""
    if not p.enabled("images"):
        return 0
    rows = await conn.fetch(
        "SELECT s.id, s.title, s.primary_url, s.image_url, s.fact_card, s.topic_id, s.status FROM stories s"
        " JOIN topics t ON t.id = s.topic_id WHERE t.slug = $1 AND s.fact_card IS NOT NULL AND s.image_at IS NULL"
        " AND s.status = ANY($2::text[]) ORDER BY s.urgent DESC, s.id LIMIT $3", p.slug, list(LIVE_STORY),
        IMAGES_PER_PASS)
    for s in rows:
        items = [dict(r) for r in await conn.fetch(mats._ITEMS, s["id"], list(TRUSTS))]
        url = s["primary_url"]
        confirmed = bool(url) and await mats._unconfirmed(conn, p.slug, url, items) is None
        fact = json.loads(s["fact_card"])
        day = await primary_date(conn, s)
        picked = await pick_images(
            p, fetcher, source=s["image_url"] if confirmed else None, url=url, confirmed=confirmed,
            key_phrase=str(fact.get("key_phrase") or "").strip() or None, title=s["title"], cards=fact.get("card"),
            dates={lang: date_text(day, lang) for lang in p.languages})
        path = None
        if picked.shared is not None:
            ext = "png" if picked.shared.startswith(PNG) else "jpg"
            path = _write(images_dir, f"{s['id']}.{ext}", picked.shared)
        by_lang = {lang: _write(images_dir, f"{s['id']}_{lang}.png", data) for lang, data in picked.per_lang.items()}
        async with conn.transaction():
            await conn.execute("UPDATE drafts SET image_path = NULL WHERE story_id = $1 AND image_path IS NOT NULL",
                               s["id"])
            for lang, file in by_lang.items():
                await conn.execute("UPDATE drafts SET image_path = $3 WHERE story_id = $1 AND lang = $2",
                                   s["id"], lang, file)
            await conn.execute("UPDATE stories SET image_url = $2, image_path = $3, image_at = now(), updated_at = now()"
                               " WHERE id = $1", s["id"], picked.image_url if path else None, path)
        log.info("история %s: картинка — %s", s["id"], picked.way if (path or any(by_lang.values())) else "нет")
    return len(rows)
