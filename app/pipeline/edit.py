"""Автор: текст поста.

Тема с `modules.edit`: выбор главреда (`chief_picks`) переводит историю в `selected` (`take_chief_picks`); история
`selected` без `fact_card` (склеенные с ней — `duplicate` с `duplicate_of` на неё, их сырьё — в ней) получает одно
задание `edit` на все языки темы. Если главред задал вопрос читателя, сначала работает репортёр
(`app.pipeline.report`): автор ждёт его досье. Вход — короткая цель (prompts/author.md), канал и образцы темы, тип
поста (что это и длина), задание главреда (угол, чем интересно, опоздало ли — `chief_brief`), первоисточник (до
PRIMARY_MAX знаков), сырьё истории, проверенное досье репортёра. Ответ — пост и тексты картинки-карточки на каждом
языке; `skip` — интересного поста из материалов не выходит. Посты → строки `drafts` (`written`, с подписью канала).
Дальше проверка (`app.pipeline.check`): читатели пересказывают пост, не видя источника, фактчекер сверяет
утверждения с материалами; код только подтверждает цитаты фактчекера и технические пределы Telegram.

Этап — `fact_card.stage`:
- check — ждёт читателей и фактчекера; ответили оба → правка автора с их отзывом (revise).
- revise — ответ правки: посты не изменились — владельцу; изменились — проверка ещё раз (recheck). Правка не
  длиннее поста до неё и подписи к картинке (`fact_card.limits`, по языкам); вышла длиннее — одна попытка сократить,
  не вышло — на этих языках остаётся текст до правки, если он короче.
- owner — правка по комментарию владельца из бота → recheck. Предел длины — только подпись к картинке.
- recheck — ждёт читателей и фактчекера; ответили → владельцу, нерешённое — в `fact_card.failed` («не прошло»).
- links — проверка ссылок кодом перед ботом (`finish_links`): каждая ссылка поста — на прочитанную страницу
  (первоисточник или досье репортёра, `link_sources`), фактчекер нашёл на ней то, что сказано рядом со ссылкой,
  страница открывается (200 после редиректов, не главная сайта), ссылок не больше POST_LINKS_MAX. Не прошла — ссылка
  убрана, текст остался; ссылка на первоисточник без подтверждения фактчекера остаётся, в «не прошло» — пометка
  (`primary_unsupported`). Тот же факт, что у поста, который за двое суток ушёл владельцу или вышел, — «не прошло:
  уже было» (`already_out`).
- done — история у владельца (`checked`).
Первый ответ со `skip` — история `discarded`. Все языки выходят вместе или никто.

Первоисточник — сырьё official/primary истории (`primary_url` склейки); у совета и проекта (`author_post_is_primary`)
без такого сырья — пост самого человека о своём (`author_post`); иначе его ищет и читает репортёр
(`report.find_primary`), исходящие ссылки агрегатора первоисточником сами не становятся. Нет первоисточника — нет
поста. Заменяемое место: `primary_material` — как автор получает первоисточник.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import asyncpg

from app.config import LANGS
from app.db import transition
from app.http import HOME, Fetcher, LinkCheck, check_link, host_key
from app.llm.jobs import ACTIVE, HANDLERS, ON_ERROR, enqueue
from app.llm.prompts import author_params
from app.passport import TRUSTS, Passport
from app.pipeline import materials as mats, report
from app.pipeline.checks import (CAPTION_MAX, POST_LINKS_MAX, date_words, drop_links, link_issues, post_links,
                                 split_signature, tech_issues, with_signature)
from app.pipeline.story import NOT_OUT
from app.postcard import card_spec
from app.publish.runner import primary_gone_mark
from app.textutil import canonical_url, comparable, numbers_in, strip_html, visible_len

log = logging.getLogger(__name__)

KIND = "edit"
CHECK, REVISE, OWNER, RECHECK, LINKS, DONE = "check", "revise", "owner", "recheck", "links", "done"   # fact_card.stage
PRIMARY_MAX = 20_000     # знаков первоисточника в запросе (страница 51K — это ~13K токенов лишнего)
OTHERS_MAX = 8           # другого сырья истории и склеенных с ней
OTHER_CHARS = 2_000      # знаков одного сырья
LINKS_MAX = 10
PASSPORTS: dict[str, Passport] = {}   # slug → паспорт; обновляет enqueue_edits (обработчику нужны языки и подписи)
# Проверка поста, который написал автор (читатели и фактчекер): (conn, паспорт, история, now). Регистрирует
# app.pipeline.check.
CHECK_HOOK: Callable[[asyncpg.Connection, Passport, asyncpg.Record, datetime], Awaitable[None]] | None = None

_STORY = "SELECT s.*, t.slug FROM stories s JOIN topics t ON t.id = s.topic_id WHERE s.id = $1 FOR UPDATE OF s"
# Сырьё истории, первоисточники первыми. Сырьё склеенных с ней главред переносит в неё сам, а позднее сырьё склеенной
# склейка отдаёт основной (без OR по duplicate_of — полный проход по raw_items).
_ITEMS = """
SELECT src.id AS source_id, src.name AS source, src.kind, src.trust, src.url AS source_url,
       r.url, r.title, r.text, r.images, r.links, r.external_key
FROM raw_items r JOIN sources src ON src.id = r.source_id
WHERE r.story_id = $1
ORDER BY array_position($2::text[], src.trust), r.id
"""
_MATERIALS = re.compile(r"<materials>.*</materials>", re.S)
_PRIMARY = re.compile(r'<primary url="[^"]*">\n(.*?)\n</primary>', re.S)


async def known_primary(conn: asyncpg.Connection, fetcher: Fetcher, p: Passport, s: asyncpg.Record | dict,
                        items: list[dict]) -> tuple[tuple | None, bool] | None:
    """Первоисточник, известный без репортёра: (первоисточник как у `primary_material` или None — нет его, пост ли
    это самого человека). Совет, проект, интеграция без сырья official/primary — пост самого человека о своём
    (`author_post`); иначе — сырьё official/primary истории (`primary_url`). None — первоисточник ищет репортёр. Только
    чтение: так же собирает материалы экспорт историй (tools/export_stories.py)."""
    pt = p.post_types[s["post_type"]]
    if report.searching_primary(s):
        return None
    if ((pt.author_post_is_primary or pt.author_post_first_person)
            and not any(it["trust"] in mats.FIRST_HAND for it in items)
            and (own := await author_post(fetcher, items, pt.author_post_first_person)) is not None):
        return own, True
    if s["primary_url"]:
        return await primary_material(conn, fetcher, p, s, items), pt.author_post_is_primary
    return None


async def primary_material(conn: asyncpg.Connection, fetcher: Fetcher, p: Passport, s: asyncpg.Record,
                           items: list[dict]) -> tuple[str, str, str | None, str | None] | None:
    """(ссылка, текст первоисточника, html для картинки, имя источника неподтверждённой ссылки) или None — нет
    первоисточника. Сейчас текст достаёт наш сборщик; если редактор будет открывать страницу сам (web fetch), меняется
    только это место."""
    got = await mats._primary(conn, fetcher, s, items, p.module(KIND)["factcheck"], p.slug)
    if got is None:
        return None
    url, text, html, unconfirmed = got
    return url, text[:PRIMARY_MAX], html, unconfirmed


OWN_POST_KINDS = ("rss", "html_list")   # ленты постов (блог, форум); hn и tg_web — ссылки и пересказы других
# Автор пишет о себе — в заголовке «я», «мой», «мы»: так у блога (secondary — пересказ, по паспорту) отличается свой
# проект или приём («Game Boy Color on My Conference Badge») от пересказа чужого («Quoting …», «GitHub Octoverse»).
_FIRST_PERSON = re.compile(r"(?<![\w'’])(i|i'm|i’m|i've|i’ve|i'd|i’d|my|me|we|we've|we’ve|our|я|мой|моя|моё|мои|мне|"
                           r"меня|мы|наш|наша|наше|наши|нам|мій|моє|мої|ми|наш|наші)(?![\w'’])", re.I)
_TRANSLATED = re.compile(r"^\s*\[(перевод|переклад|translation|traducción)\]", re.I)   # перевод чужого — пересказ


FIRST_PERSON_CHARS = 300   # начала текста, где автор интеграции говорит о себе («I’m an engineer… building …»)


def own_post(it: dict, first_person: bool = False) -> bool:
    """Сырьё — пост человека о своём (совет, проект), а не пересказ чужого. Сообщество (idea: Reddit, форум) — пост
    пишет сам автор, кроме перевода; блог и СМИ (secondary — по паспорту пересказ) — только если автор в заголовке
    говорит о себе. Агрегаторы (hn) и каналы-пересказчики (tg_web) — никогда. `first_person` (интеграция) — и
    сообщество, и блог только если автор говорит о себе в заголовке или первых FIRST_PERSON_CHARS знаках текста:
    свой плагин — его пост, анонс продукта — нет."""
    title = it["title"] or ""
    if it["kind"] not in OWN_POST_KINDS or not it["url"] or _TRANSLATED.search(title):
        return False
    if first_person:
        start = f"{title}\n{(it['text'] or '')[:FIRST_PERSON_CHARS]}"
        return it["trust"] in ("idea", "secondary") and bool(_FIRST_PERSON.search(start))
    return it["trust"] == "idea" or it["trust"] == "secondary" and bool(_FIRST_PERSON.search(title))


async def author_post(fetcher: Fetcher, items: list[dict], first_person: bool = False
                      ) -> tuple[str, str, str | None, None] | None:
    """Пост самого человека — первоисточник его слов у типов с `author_post_is_primary` (совет и проект:
    иначе совет из поста на Reddit вышел как «пишет Anthropic» со ссылкой на чужую документацию). Первое
    сырьё истории, где человек пишет о своём (`own_post`): (адрес, текст, html, None). Текст — из ленты, если там пост
    целиком, иначе со страницы поста; None — такого сырья нет или текста нет: первоисточник ищет репортёр."""
    it = next((i for i in items if own_post(i, first_person)), None)
    if it is None:
        return None
    text, html = it["text"] or "", None
    if not mats.real_text(text):   # в ленте только начало поста
        page = await mats._download(fetcher, it["url"])
        if mats.real_text(full := mats.extract_main_text(page or "")):
            text, html = full, page
    return (it["url"], text[:PRIMARY_MAX], html, None) if text.strip() else None


def materials(s: asyncpg.Record | dict, url: str | None, text: str, items: list[dict], unconfirmed: str | None,
              author_primary: bool, reporter_quote: str | None = None) -> str:
    """Блок <materials>: его же видят критик и переписывание (берётся из запроса первого задания `edit`). url None —
    первоисточника пока нет (материалы для репортёра, который его ищет)."""
    parts = ["<materials>", f"История #{s['id']}: {s['title']}", f"Первоисточник: {url or 'не найден'}"]
    if unconfirmed is not None:
        parts.append(f"Доверие первоисточника: не подтверждено (ссылка из текста {unconfirmed})")
    if reporter_quote:
        parts.append(f"Первоисточник нашёл репортёр; код открыл страницу и нашёл на ней его цитату: «{reporter_quote}»")
    if author_primary:
        parts.append("Первоисточник — пост того, чей это совет, проект или разработка: это его слова. Назови его в "
                     "тексте, ссылка — на его пост; документация и сайт компании — не его слова")
    parts += [""] + ([f'<primary url="{url}">', text, "</primary>", ""] if url else []) + ["Другие источники:"]
    for i, it in enumerate(items[:OTHERS_MAX], 1):
        parts += ["", "<item>", f"[{i}] {it['source']} (доверие: {it['trust']})", f"Ссылка: {it['url'] or 'нет'}",
                  f"Заголовок: {it['title'] or ''}", (it["text"] or "")[:OTHER_CHARS]]
        if links := json.loads(it["links"] or "[]")[:LINKS_MAX]:
            parts.append("Ссылки в тексте: " + " ".join(links))
        parts.append("</item>")
    if not items:
        parts.append("нет")
    return "\n".join(parts + ["</materials>"])


async def job_materials(conn: asyncpg.Connection, story_id: int) -> str:
    """Материалы истории из запроса её последнего задания `edit` — критик и правка видят ровно то, что редактор. Правка
    берёт материалы отсюда же, так что последнее задание — всегда материалы текущего прохода (история могла пройти
    редактора повторно: ручной выбор, новое досье)."""
    req = await conn.fetchval("SELECT request FROM llm_jobs WHERE story_id = $1 AND kind = $2 ORDER BY id DESC LIMIT 1",
                              story_id, KIND)
    m = _MATERIALS.search(json.loads(req)["messages"][0]["content"]) if req else None
    return m.group(0) if m else ""


def _deadline(p: Passport, s: asyncpg.Record, now: datetime) -> datetime:
    return now + timedelta(minutes=p.post_types[s["post_type"]].deadline_minutes)


PICK_HOURS = 24                 # выбор главреда старше — не берём (событие ушло)
LOUD_SCORE, QUIET_SCORE = 10, 7  # громкость главреда → score: звук решает прежний min_loud_score (8) каналов


async def take_chief_picks(conn: asyncpg.Connection, p: Passport, now: datetime) -> int:
    """Выбор главреда (`chief_picks`) за PICK_HOURS → история `selected` с его типом, срочностью и громкостью
    (`score`), свежесть — от момента выбора по типу поста (опоздавшее событие не «устаревает» сразу), вопрос читателя
    — в досье для репортёра. Возвращает, сколько историй взято."""
    rows = await conn.fetch(
        "SELECT DISTINCT ON (s.id) s.id, c.created_at AS picked_at, c.post_type, c.urgent, c.loud, c.research"
        " FROM chief_picks c"
        " JOIN stories s ON s.id = c.story_id JOIN topics t ON t.id = s.topic_id"
        " WHERE t.slug = $1 AND s.status = 'collected' AND c.created_at >= $2 ORDER BY s.id, c.id DESC",
        p.slug, now - timedelta(hours=PICK_HOURS))
    n = 0
    for r in rows:
        pt = p.post_types.get(r["post_type"])
        if pt is None:
            continue
        n += await transition(conn, "stories", r["id"], "collected", "selected", post_type=r["post_type"],
                              urgent=r["urgent"] and pt.can_be_urgent, score=LOUD_SCORE if r["loud"] else QUIET_SCORE,
                              fresh_until=r["picked_at"] + timedelta(hours=pt.fresh_hours),
                              dossier=json.dumps({"question": r["research"]}, ensure_ascii=False)
                              if r["research"] else None)
    if n:
        log.info("тема %s: из выбора главреда взято историй: %d", p.slug, n)
    return n


def _day(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


async def written_today(conn: asyncpg.Connection, slug: str, now: datetime) -> int:
    """Несрочных историй темы, которые автор начал писать сегодня (UTC): первое задание `edit` — сегодня. Срочные и
    правки историй прошлых дней (владельца, автора) лимит не тратят."""
    return await conn.fetchval(
        "SELECT count(DISTINCT j.story_id) FROM llm_jobs j JOIN stories s ON s.id = j.story_id"
        " JOIN topics t ON t.id = s.topic_id WHERE t.slug = $1 AND j.kind = $2 AND j.status <> 'error'"
        " AND j.created_at >= $3 AND NOT s.urgent AND NOT EXISTS (SELECT 1 FROM llm_jobs e"
        "   WHERE e.story_id = j.story_id AND e.kind = $2 AND e.created_at < $3)", slug, KIND, _day(now))


async def capacity(conn: asyncpg.Connection, slug: str, limit: int, now: datetime) -> int:
    """Ёмкость дня: сколько ещё несрочных историй автор напишет сегодня (UTC) — `limit`
    (`edit.max_written_per_day`) минус начатые сегодня и ждущие очереди (свежие `selected` без текста и без задания
    автора). Её знают главред (выбирает не больше), репортёр и автор (берут только столько историй). Срочное — сверх."""
    queued = await conn.fetchval(
        "SELECT count(*) FROM stories s JOIN topics t ON t.id = s.topic_id WHERE t.slug = $1 AND s.status = 'selected'"
        " AND NOT s.urgent AND s.fact_card IS NULL AND (s.fresh_until IS NULL OR s.fresh_until > $2)"
        " AND NOT EXISTS (SELECT 1 FROM llm_jobs j WHERE j.story_id = s.id AND j.kind = $3 AND j.status <> 'error')",
        slug, now, KIND)
    return max(0, limit - await written_today(conn, slug, now) - queued)


async def expire_selected(conn: asyncpg.Connection, slug: str, now: datetime) -> int:
    """Выбранные истории, чья свежесть прошла до текста (нет ответа и задания автора), → `expired`: старое не
    пишется вперёд нового и не съедает ёмкость и репортёра."""
    rows = await conn.fetch(
        "SELECT s.id FROM stories s JOIN topics t ON t.id = s.topic_id WHERE t.slug = $1 AND s.status = 'selected'"
        " AND s.fact_card IS NULL AND s.fresh_until <= $2 AND NOT EXISTS (SELECT 1 FROM llm_jobs j"
        "   WHERE j.story_id = s.id AND j.kind = $3 AND j.status = ANY($4::text[]))", slug, now, KIND, list(ACTIVE))
    n = sum([await transition(conn, "stories", r["id"], "selected", "expired",
                              reason="автор: свежесть прошла, пока история ждала очереди") for r in rows])
    if n:
        log.info("тема %s: выбранных историй устарело до текста: %d", slug, n)
    return n


async def enqueue_edits(conn: asyncpg.Connection, p: Passport, fetcher: Fetcher, now: datetime) -> int:
    """Задания `edit` на истории `selected` без `fact_card`. Устаревшие до текста — `expired`. Несрочные — в пределах
    ёмкости дня: `edit.max_written_per_day` минус начатые сегодня (UTC); место занимает и история, у которой работает
    репортёр, — репортёр и поиск первоисточника идут только в этих пределах. Очередь: срочные, затем те, у кого
    репортёр уже был, громкие, новые выборы главреда. Срочные — всегда и обычным запросом. Нет первоисточника —
    `discarded`. Модуль edit выключен — ничего."""
    PASSPORTS[p.slug] = p
    if not p.enabled(KIND):
        return 0
    await finish_links(conn, p, fetcher)
    await take_chief_picks(conn, p, now)
    await expire_selected(conn, p.slug, now)
    slots = p.module(KIND)["max_written_per_day"] - await written_today(conn, p.slug, now)
    stories = await conn.fetch(
        "SELECT s.*, t.slug FROM stories s JOIN topics t ON t.id = s.topic_id WHERE t.slug = $1"
        " AND s.status = 'selected' AND s.fact_card IS NULL AND NOT EXISTS (SELECT 1 FROM llm_jobs j"
        "   WHERE j.story_id = s.id AND j.kind = $2 AND j.status = ANY($3::text[]))"
        " ORDER BY s.urgent DESC, EXISTS (SELECT 1 FROM llm_jobs r WHERE r.story_id = s.id AND r.kind = $4) DESC,"
        " s.score DESC NULLS LAST,"
        " (SELECT max(c.created_at) FROM chief_picks c WHERE c.story_id = s.id) DESC NULLS LAST, s.id",
        p.slug, KIND, list(ACTIVE), report.KIND)
    n = 0
    for s in stories:
        if not s["urgent"]:
            if slots <= 0:
                continue
            slots -= 1   # место — за историей и пока работает её репортёр
        pt = p.post_types.get(s["post_type"])
        if pt is None:
            await transition(conn, "stories", s["id"], "selected", "failed",
                             reason=f"редактор: типа {s['post_type']!r} нет в паспорте")
            continue
        if await report.waiting(conn, p, s):
            continue
        items = [dict(r) for r in await conn.fetch(_ITEMS, s["id"], list(TRUSTS))]
        needed, quote, why = "", None, ""
        known = await known_primary(conn, fetcher, p, s, items)
        if known is not None:
            primary, author_primary = known
        else:   # сырья official/primary нет: первоисточник ищет и читает репортёр
            author_primary = pt.author_post_is_primary
            needed = await conn.fetchval("SELECT primary_needed FROM chief_picks WHERE story_id = $1"
                                         " ORDER BY id DESC LIMIT 1", s["id"]) or ""
            retold = {canonical_url(it["url"]) for it in items if it["url"] and it["trust"] not in mats.FIRST_HAND}
            got = await report.find_primary(conn, fetcher, p, s, needed,
                                            materials(s, None, "", items, None, pt.author_post_is_primary), retold,
                                            _deadline(p, s, now))
            if got is report.WAIT:
                continue
            found, why = got
            primary = None
            if found:
                url, text, html, quote = found
                confirmed = host_key(url) in await mats.first_hand_hosts(conn, p.slug)   # картинка — только своя
                primary = url, text[:PRIMARY_MAX], html if confirmed else None, None
            s = {**dict(s), "dossier": await conn.fetchval("SELECT dossier FROM stories WHERE id = $1", s["id"])}
        if primary is None:
            detail = "; ".join(x for x in (f"главред просил: {needed}" if needed else "", why) if x)
            reason = "редактор: нет первоисточника" + (f" ({detail})" if detail else "")
            log.info("история %s: %s", s["id"], reason)
            await transition(conn, "stories", s["id"], "selected", "discarded", reason=reason)
            continue
        url, text, html, unconfirmed = primary
        image = await mats.first_hand_image(conn, fetcher, p, items, url, html, unconfirmed)
        await transition(conn, "stories", s["id"], "selected", "selected", primary_url=url, image_url=image)
        mat = await report.add_dossier(conn, fetcher, p, s,
                                       materials(s, url, text, items, unconfirmed, author_primary, quote),
                                       _deadline(p, s, now))
        if mat is None:
            continue   # поставлен репортёр: автор — по его досье
        params = author_params(p, s["post_type"], mat, await primary_date(conn, {**dict(s), "primary_url": url}),
                               links=post_link_urls(mat), brief=await chief_brief(conn, s["id"]))
        if await enqueue(conn, KIND, story_id=s["id"], lang=None, params=params,
                         mode=p.llm_mode(s["urgent"]), urgent=s["urgent"],
                         deadline_at=_deadline(p, s, now)) is not None:
            n += 1
    return n


async def chief_brief(conn: asyncpg.Connection, story_id: int) -> dict | None:
    """Задание главреда автору — из его последнего выбора истории: угол, чем интересно читателю, опоздало ли событие.
    История не от главреда — None."""
    row = await conn.fetchrow("SELECT angle, why, late FROM chief_picks WHERE story_id = $1 ORDER BY id DESC LIMIT 1",
                              story_id)
    return dict(row) if row else None


def answer_errors(p: Passport, out: dict) -> list[str]:
    """Чего не хватает в ответе автора (пусто — ответ годится): пост на каждом языке темы, если это не отказ
    (`skip`); главное картинки-карточки — на всех языках или ни на одном."""
    if " ".join(str(out.get("skip") or "").split()):
        return []
    posts = out.get("posts") if isinstance(out.get("posts"), dict) else {}
    errors = [f"нет поста {lang}" for lang in p.languages if not str(posts.get(lang) or "").strip()]
    cards = out.get("card") if isinstance(out.get("card"), dict) else {}
    if 0 < sum(1 for lang in p.languages if card_spec(cards.get(lang))) < len(p.languages):
        errors.append("карточка: главное (big) заполнено не на всех языках")
    return errors


def card_issues(cards, bodies: dict[str, str]) -> list[str]:
    """Числа карточки (главное и подписи полос), которых нет в тексте поста на этом же языке: фактчекер карточку не
    видит, поэтому её числа сверяет код."""
    out = []
    for lang, body in bodies.items():
        spec = card_spec((cards or {}).get(lang) if isinstance(cards, dict) else None)
        if spec is None:
            continue
        shown = " ".join([spec["big"]] + [b["text"] for b in spec["bars"]])
        if extra := numbers_in(shown) - numbers_in(strip_html(body)):
            out.append(f"карточка {lang.upper()}: числа {', '.join(sorted(extra))} нет в тексте поста")
    return out


_QUOTE_MARKS = str.maketrans({c: None for c in "\"'«»„“”‘’`"} | {c: "-" for c in "—–‑"})
_ELLIPSIS = re.compile(r"…|\.\.\.")


def _norm(text: str) -> str:
    return " ".join(comparable(text).translate(_QUOTE_MARKS).split()).casefold()


def quote_found(quote: str, materials_text: str) -> bool:
    """Цитата дословно есть в материалах: регистр, пробелы, кавычки, вид тире, форма Unicode и невидимые символы
    (`textutil.comparable`) не важны; пропуск «…» внутри цитаты — каждая часть должна найтись."""
    text = _norm(materials_text)
    parts = [_norm(x) for x in _ELLIPSIS.split(quote)]
    return any(parts) and all(x in text for x in parts if x)


_SOURCE_BLOCK = re.compile(r'<primary url="([^"]*)">\n(.*?)\n</primary>|<item>\n(.*?)\n</item>', re.S)
_ITEM_URL = re.compile(r"^Ссылка: (\S+)$", re.M)


def source_texts(materials_text: str) -> dict[str, str]:
    """Тексты источников из блока <materials> по каноническому адресу: первоисточник и другие источники со ссылкой."""
    out: dict[str, str] = {}
    for m in _SOURCE_BLOCK.finditer(materials_text):
        url, text = (m.group(1), m.group(2)) if m.group(1) is not None else (None, m.group(3))
        if url is None:
            found = _ITEM_URL.search(text)
            url = found.group(1) if found else None
        if url and url != "нет":
            key = canonical_url(url)
            out[key] = out.get(key, "") + "\n" + text
    return out


def link_sources(materials_text: str) -> dict[str, tuple[str, str]]:
    """Страницы, на которые пост может ссылаться, — канонический адрес → (адрес, текст): первоисточник и пункты
    досье репортёра. Обе цепочка для этой истории открыла и прочитала (первоисточник — проверка страницы, досье —
    цитата на странице); сырьё агрегаторов и их исходящие ссылки сюда не входят."""
    out: dict[str, tuple[str, str]] = {}
    for m in _SOURCE_BLOCK.finditer(materials_text):
        if m.group(1) is not None:
            url, text = m.group(1), m.group(2)
        elif m.group(3).startswith(report.DOSSIER_MARK):
            text = m.group(3)
            found = _ITEM_URL.search(text)
            url = found.group(1) if found else None
        else:
            continue
        if url:
            first, before = out.get(canonical_url(url), (url, ""))
            out[canonical_url(url)] = (first, before + "\n" + text)
    return out


def post_link_urls(materials_text: str) -> list[str]:
    """Адреса, на которые пост может ссылаться (первый — первоисточник): их видит автор во входе."""
    return [u for u, _ in link_sources(materials_text).values()]


async def primary_date(conn: asyncpg.Connection, s: asyncpg.Record) -> date | None:
    """Дата публикации первоисточника, если знаем её достоверно: самое раннее `published_at` сырья official/primary
    истории с тем же адресом, что у первоисточника. page_watch не в счёт — у снимка страницы дата
    находки изменения, а не публикации."""
    rows = await conn.fetch(
        "SELECT r.url, r.published_at FROM raw_items r JOIN sources src ON src.id = r.source_id"
        " WHERE r.story_id = $1"
        " AND r.published_at IS NOT NULL AND src.kind <> 'page_watch' AND src.trust = ANY($2::text[])",
        s["id"], list(mats.FIRST_HAND))
    days = [r["published_at"].astimezone(timezone.utc).date() for r in rows
            if r["url"] and s["primary_url"] and canonical_url(r["url"]) == canonical_url(s["primary_url"])]
    return min(days, default=None)


def date_text(day: date | None, lang: str) -> str | None:
    return date_words(day, lang, datetime.now(timezone.utc).date()) if day else None


async def current_posts(conn: asyncpg.Connection, p: Passport, story_id: int) -> dict[str, str]:
    """Посты истории по языкам темы (в их порядке) без подписи канала — как их написал автор."""
    rows = {d["lang"]: d["telegram_html"] or ""
            for d in await conn.fetch("SELECT lang, telegram_html FROM drafts WHERE story_id = $1", story_id)}
    return {lang: split_signature(rows[lang], p.signature(lang))[0] for lang in p.languages if lang in rows}


async def apply_edit(conn: asyncpg.Connection, job: asyncpg.Record, out: dict) -> None:
    """Ответ автора → черновики на все языки и проверка (читатели и фактчекер). Ответ правки без изменений — сразу
    владельцу."""
    s = await conn.fetchrow(_STORY, job["story_id"])
    if s is None:
        return
    old = json.loads(s["fact_card"]) if s["fact_card"] else None
    first = old is None
    if (s["status"] != "selected") if first else (s["status"] != "written" or old.get("stage") not in (REVISE, OWNER)):
        return   # опоздавший ответ: история уже ушла дальше
    p = PASSPORTS.get(s["slug"])
    if p is None or s["post_type"] not in p.post_types:
        raise RuntimeError(f"тема {s['slug']}: паспорт ещё не загружен или нет типа {s['post_type']!r}")
    if errors := answer_errors(p, out):
        raise ValueError("автор: неполный ответ — " + ", ".join(errors))   # повтор задания
    if skip := " ".join(str(out.get("skip") or "").split()):
        if first:   # интересного поста не выходит — честный отказ, проверять нечего
            await transition(conn, "stories", s["id"], "selected", "discarded",
                             fact_card=json.dumps({"skip": skip}, ensure_ascii=False),
                             reason=f"{NOT_OUT}: автор — {skip}")
        else:
            await finalize(conn, s["id"], old, [f"на правке автор отказался от поста: {skip}"])
        return
    posts = {lang: str(out["posts"][lang]).strip() for lang in p.languages}
    cards = out["card"] if isinstance(out.get("card"), dict) else (old or {}).get("card")
    limits = (old or {}).get("limits") or {}
    if over := over_limits(p, posts, limits):
        if not old.get("shortened") and await revise(
                conn, p, s, {**old, "shortened": True}, shorten_feedback(over, limits), datetime.now(timezone.utc),
                previous={"posts": posts, "card": cards}) is not None:
            return   # одна попытка сократить
        posts = keep_shorter(p, posts, await current_posts(conn, p, s["id"]), over)   # не сократил
        log.info("история %s: правка длиннее предела (%s) — где текст до правки короче, остаётся он", s["id"],
                 ", ".join(f"{lang} {n}" for lang, n in over.items()))
    if (old and old.get("stage") == REVISE and cards == old.get("card")
            and posts == await current_posts(conn, p, s["id"])):
        await finalize(conn, s["id"], old, [])   # автор оставил пост как есть: нерешённое из проверки — «не прошло»
        return
    allowed = set(link_sources(await job_materials(conn, s["id"])))
    for lang in p.languages:
        html = with_signature(posts[lang], p.signature(lang))
        await conn.execute(
            "INSERT INTO drafts (story_id, lang, status, model, telegram_html, check_report)"
            " VALUES ($1, $2, 'written', $3, $4, $5::jsonb) ON CONFLICT (story_id, lang) DO UPDATE"
            " SET status = 'written', model = $3, telegram_html = $4, check_report = $5::jsonb, updated_at = now()",
            s["id"], lang, job["model"], html,
            json.dumps({"code_checks": tech_issues(html, s["primary_url"]),
                        "link_checks": link_issues(posts[lang], allowed)}, ensure_ascii=False))
    # прошлая проверка — про прошлый текст
    keep = {k: v for k, v in (old or {}).items()
            if k not in ("factcheck", "readers", "problems", "links", "key_phrase", "limits", "shortened")}
    fact = {**keep, "card": cards, "stage": CHECK if first else RECHECK}
    if first:
        await transition(conn, "stories", s["id"], "selected", "written", image_at=None,   # картинка — по карточке
                         fact_card=json.dumps(fact, ensure_ascii=False))
    else:
        await conn.execute("UPDATE stories SET fact_card = $2::jsonb, updated_at = now()"
                           + (", image_at = NULL" if cards != old.get("card") else "") + " WHERE id = $1",
                           s["id"], json.dumps(fact, ensure_ascii=False))
    if CHECK_HOOK is not None:
        await CHECK_HOOK(conn, p, s, datetime.now(timezone.utc))


async def finalize(conn: asyncpg.Connection, story_id: int, fact: dict, extra: list[str]) -> None:
    """Проверка закончена: extra и нерешённое из проверки (`fact_card.problems`) — в `fact_card.failed`, карточка
    покажет «не прошло»; замечания к ссылкам (`fact_card.links`) — нет: плохие ссылки уберёт `finish_links`, следующий
    шаг перед ботом (этап links)."""
    links = set(fact.get("links") or [])
    failed = list(extra) + [x for x in fact.get("problems") or [] if x not in links]
    await conn.execute("UPDATE stories SET fact_card = $2::jsonb, updated_at = now() WHERE id = $1", story_id,
                       json.dumps({**fact, "stage": LINKS, "failed": failed}, ensure_ascii=False))


async def link_fails(fetcher: Fetcher, url: str) -> str | None:
    """Почему ссылка не годится для поста (None — годится): по `app.http.check_link` не жива (мёртвая или не
    ответила), сервер лежит (5xx) или ведёт на главную страницу сайта, а не на статью. 403/429 — антибот, ссылка
    остаётся. Публикатор перед отправкой проверяет только первоисточник, его ссылку от снятия бережёт `finish_links`."""
    return link_why(await check_link(fetcher, url))


def link_why(c: LinkCheck) -> str | None:
    """Почему ссылка не годится для поста по готовой проверке (см. `link_fails`)."""
    if c.alive is not True or (c.status or 0) >= 500:
        return c.why
    if c.url is not None and not urlsplit(c.url).path.strip("/"):
        return HOME
    return None


def confirmed_links(claims: list[dict]) -> set[str] | None:
    """Канонические адреса ссылок, для которых фактчекер нашёл на странице сказанное рядом (`code_ok`). None —
    фактчекер не ответил или ответил без поля link (старая запись): его подтверждение не требуется."""
    if not any("link" in c for c in claims):
        return None
    return {canonical_url(c["link"]) for c in claims if c.get("code_ok") and c.get("link")}


async def links_to_drop(bodies: list[str], primary_url: str | None, allowed: set[str], claims: list[dict],
                        fails: Callable[[str], Awaitable[str | None]] | None = None
                        ) -> tuple[dict[str, str], dict[str, str]]:
    """Какие ссылки постов убрать перед владельцем: (канонический адрес → почему, канонический адрес → адрес).
    Остаётся ссылка на прочитанную страницу (`allowed`), подтверждённая фактчекером (`confirmed_links`; первоисточнику
    подтверждение не нужно, см. `primary_unsupported`), из первых POST_LINKS_MAX (первоисточник — первым) и открывшаяся
    (`fails` — сетевая проверка; None — без неё, как в прогоне tools/tune.py). Общая часть `finish_links` и прогона."""
    confirmed = confirmed_links(claims)
    hrefs = {canonical_url(h): h for b in reversed(bodies) for h in post_links(b)}
    primary = canonical_url(primary_url or "")
    order = sorted(dict.fromkeys(canonical_url(h) for b in bodies for h in post_links(b)), key=lambda k: k != primary)
    why: dict[str, str] = {}
    kept = 0
    for k in order:
        if k not in allowed:
            why[k] = "страницы нет среди прочитанных (первоисточник и досье репортёра)"
        elif confirmed is not None and k not in confirmed and k != primary:
            why[k] = "фактчекер не нашёл на странице того, что сказано рядом со ссылкой"
        elif kept >= POST_LINKS_MAX:
            why[k] = f"ссылок больше {POST_LINKS_MAX}"
        elif fails is not None and (fail := await fails(hrefs[k])):
            why[k] = fail
        else:
            kept += 1
    return why, hrefs


def primary_unsupported(claims: list[dict], primary_url: str | None, hrefs: dict[str, str],
                        why: dict[str, str]) -> list[str]:
    """Пометки для «не прошло»: ссылка на первоисточник осталась в посте (`links_to_drop`), но фактчекер не нашёл на её
    странице того, что сказано рядом. Общая часть `finish_links` и прогона."""
    primary = canonical_url(primary_url or "")
    confirmed = confirmed_links(claims)
    if confirmed is None or primary not in hrefs or primary in why or primary in confirmed:
        return []
    said = [c.get("claim") for c in claims if c.get("link") and canonical_url(c["link"]) == primary]
    return ([f"рядом со ссылкой на первоисточник утверждение без опоры: {x}" for x in said]
            or ["рядом со ссылкой на первоисточник утверждение без опоры (какое — фактчекер не назвал)"])


async def finish_links(conn: asyncpg.Connection, p: Passport, fetcher: Fetcher) -> int:
    """Этап links → владельцу (`checked`): ссылки постов проверяет код. Ссылка остаётся, если её страница — среди
    прочитанных (`link_sources`), фактчекер нашёл на ней цитату для утверждения рядом со ссылкой (если фактчекер
    ответил), она открывается (`link_fails`) и входит в первые POST_LINKS_MAX (первоисточник — первой). Остальные
    убираются, текст остаётся; убрана ссылка на первоисточник — «не прошло». Первоисточник без подтверждения
    фактчекера или не открывшийся остаётся с пометкой в «не прошло». Черновики `written` → `passed`. Сколько историй
    отдано владельцу."""
    rows = await conn.fetch(
        "SELECT s.id, s.primary_url, s.fact_card FROM stories s JOIN topics t ON t.id = s.topic_id"
        " WHERE t.slug = $1 AND s.status = 'written' AND s.fact_card ->> 'stage' = $2 ORDER BY s.id", p.slug, LINKS)
    n = 0
    for s in rows:
        fact = json.loads(s["fact_card"])
        allowed = link_sources(await job_materials(conn, s["id"]))
        claims = (fact.get("factcheck") or {}).get("claims") or []
        drafts = await conn.fetch("SELECT id, lang, telegram_html FROM drafts WHERE story_id = $1 AND status = 'written'"
                                  " ORDER BY array_position($2::text[], lang)", s["id"], list(LANGS))
        bodies = {d["id"]: split_signature(d["telegram_html"] or "", p.signature(d["lang"]))[0] for d in drafts}
        primary = canonical_url(s["primary_url"] or "")
        primary_fail: list[str] = []
        primary_gone: list[bool] = []

        async def fails(url: str) -> str | None:
            # Ссылку на первоисточник не снимает ни один ответ сайта: свежая статья первые часы бывает 404, а перед
            # отправкой её перепроверит публикатор. Владельцу — пометка в «не прошло».
            c = await check_link(fetcher, url)
            why = link_why(c)
            if why and canonical_url(url) == primary:
                primary_fail.append(why)
                primary_gone.append(c.gone)
                return None
            return why
        why, hrefs = await links_to_drop(list(bodies.values()), s["primary_url"], set(allowed), claims, fails)
        if any(primary_gone):   # статьи не было — публикатор отправит пост только при 2xx (app/publish/runner.py)
            await primary_gone_mark(conn, s["id"], datetime.now(timezone.utc))
        for d in drafts:
            body = drop_links(bodies[d["id"]], set(why))
            if body != bodies[d["id"]]:
                await conn.execute("UPDATE drafts SET telegram_html = $2, updated_at = now() WHERE id = $1",
                                   d["id"], with_signature(body, p.signature(d["lang"])))
            await transition(conn, "drafts", d["id"], "written", "passed")
        failed = list(fact.get("failed") or [])
        if primary in why:
            failed.append(f"ссылка на первоисточник убрана: {why[primary]}")
        failed += [f"первоисточник не открылся при проверке: {x}" for x in primary_fail]
        failed += primary_unsupported(claims, s["primary_url"], hrefs, why)
        if seen := await already_out(conn, p.slug, s["id"], claims):
            failed.append(seen)
        removed = [{"url": hrefs[k], "why": w} for k, w in why.items()]
        if await transition(conn, "stories", s["id"], "written", "checked", fact_card=json.dumps(
                {**fact, "stage": DONE, "failed": failed, "links_removed": removed}, ensure_ascii=False)):
            n += 1
        if removed:
            log.info("история %s: убраны ссылки — %s", s["id"], "; ".join(f"{x['url']}: {x['why']}" for x in removed))
        if failed:
            log.info("история %s — владельцу с пометкой «не прошло»: %s", s["id"], "; ".join(failed))
    return n


ALREADY_HOURS = 48       # «это уже было»: за сколько часов смотреть вышедшее и отданное владельцу
ALREADY_STATUSES = ("checked", "approved", "published")
SHINGLE = 6              # слов в куске цитаты
SAME_FACT = 0.6          # доля кусков цитаты, которые есть в цитатах другой истории: тот же факт


def _shingles(quote: str) -> set[tuple[str, ...]]:
    words = _norm(quote).split()
    return {tuple(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def same_fact(claims: list[dict], other: list[dict]) -> str | None:
    """Цитата фактчекера из `claims`, которая почти целиком (SAME_FACT кусков по SHINGLE слов) есть в цитатах `other`:
    оба поста говорят об одном месте источника. None — общих фактов нет."""
    theirs = set().union(*(_shingles(str(c.get("quote") or "")) for c in other if isinstance(c, dict)))
    for c in claims:
        mine = _shingles(str(c.get("quote") or ""))
        if mine and len(mine & theirs) >= SAME_FACT * len(mine):
            return str(c["quote"])
    return None


async def already_out(conn: asyncpg.Connection, slug: str, story_id: int, claims: list[dict]) -> str | None:
    """«Это уже было» (иначе за полчаса выходят три поста об одном): факт поста — тот же,
    что у истории темы, которая за ALREADY_HOURS ушла владельцу, одобрена или вышла (фактчекеры обеих цитировали
    одно место источника). Строка для «не прошло» или None. В dry_run работает так же: сравниваются истории, а не
    отправки."""
    rows = await conn.fetch(
        "SELECT s.id, coalesce(nullif(btrim(s.why), ''), s.title) AS title, s.status,"
        " s.fact_card -> 'factcheck' -> 'claims' AS claims FROM stories s JOIN topics t ON t.id = s.topic_id"
        " WHERE t.slug = $1 AND s.id <> $2 AND s.status = ANY($3::text[])"
        " AND s.updated_at >= now() - make_interval(hours => $4) ORDER BY s.id",
        slug, story_id, list(ALREADY_STATUSES), ALREADY_HOURS)
    for r in rows:
        if quote := same_fact(claims, json.loads(r["claims"] or "[]")):
            return (f"уже было: история {r['id']} ({r['status']}) «{' '.join(r['title'].split())[:120]}» — тот же "
                    f"факт: «{' '.join(quote.split())[:160]}»")
    return None


def post_len(p: Passport, lang: str, body: str) -> int:
    """Длина поста, как в ленте, с подписью канала: её ограничивает подпись к картинке (CAPTION_MAX)."""
    return visible_len(with_signature(body, p.signature(lang)))


def length_limits(p: Passport, posts: dict[str, str], owner: bool) -> dict[str, int]:
    """Предел длины правки по языкам: не длиннее поста до правки и не длиннее подписи к картинке. Правке по
    комментарию владельца можно дописать то, что он просит, — ей только предел подписи."""
    return {lang: CAPTION_MAX if owner else min(post_len(p, lang, body), CAPTION_MAX) for lang, body in posts.items()}


def limits_note(limits: dict[str, int]) -> str:
    """Предел длины в отзыве правки: его называет автору и конвейер (`revise`), и прогон tools/tune.py."""
    return ("\n\nДлина после правки (знаков, как в ленте, с подписью канала) — не больше: "
            + ", ".join(f"{lang} {n}" for lang, n in limits.items()) + ". Длиннее код не пропустит.")


def over_limits(p: Passport, posts: dict[str, str], limits: dict[str, int]) -> dict[str, int]:
    """Языки, где правка вышла длиннее предела: язык → длина."""
    return {lang: n for lang in p.languages if (n := post_len(p, lang, posts[lang])) > limits.get(lang, 10**9)}


def keep_shorter(p: Passport, posts: dict[str, str], before: dict[str, str], over: dict[str, int]) -> dict[str, str]:
    """Правка длиннее предела и не сократилась: на этих языках — текст до правки, если он короче."""
    return {lang: before[lang] if lang in over and lang in before and post_len(p, lang, before[lang]) < over[lang]
            else body for lang, body in posts.items()}


def shorten_feedback(over: dict[str, int], limits: dict[str, int]) -> str:
    """Отзыв для второй попытки, когда правка вышла длиннее предела."""
    return ("Правка вышла длиннее, чем можно: "
            + ", ".join(f"{lang} {n} при пределе {limits[lang]}" for lang, n in over.items())
            + ". Сократи эти языки до предела: вычеркни повтор или второстепенное, длинную фразу замени короткой. "
            "Смысл и другие языки не меняй, верни ответ целиком.")


async def revise(conn: asyncpg.Connection, p: Passport, s: asyncpg.Record, fact: dict, feedback: str,
                 now: datetime, previous: dict | None = None) -> int | None:
    """Правка тем же автором: его прошлый ответ и отзыв (читатели и фактчекер или владелец); `fact` (с этапом revise
    или owner) — в `fact_card`, с пределом длины по языкам (`limits`; его называет и отзыв). previous — ответ, который
    правим, если это не нынешние посты (вторая попытка — сократить). None — задание `edit` у истории уже падало,
    правка не поставлена."""
    if previous is None:
        previous = {"posts": await current_posts(conn, p, s["id"]), "card": fact.get("card")}
        fact = {**fact, "limits": length_limits(p, previous["posts"], fact.get("stage") == OWNER)}
    feedback += limits_note(fact["limits"])
    await conn.execute("UPDATE stories SET fact_card = $2::jsonb, updated_at = now() WHERE id = $1",
                       s["id"], json.dumps(fact, ensure_ascii=False))
    mat = await job_materials(conn, s["id"])
    params = author_params(p, s["post_type"], mat, await primary_date(conn, s), previous, feedback,
                           links=post_link_urls(mat), brief=await chief_brief(conn, s["id"]))
    return await enqueue(conn, KIND, story_id=s["id"], lang=None, params=params, deadline_at=_deadline(p, s, now),
                         **job_mode(p, s, fact))


def job_mode(p: Passport, s: asyncpg.Record | dict, fact: dict) -> dict:
    """Как ставить задание истории: правка по «Исправить» владельца и её проверка — обычным запросом и как срочное
    (владелец ждёт: потолок несрочного их не держит, только жёсткий), остальное — по
    срочности истории."""
    if fact.get("by_owner"):
        return {"mode": "sync", "urgent": True}
    return {"mode": p.llm_mode(s["urgent"]), "urgent": s["urgent"]}


class _NoJob(Exception):
    pass


async def instruct(conn: asyncpg.Connection, p: Passport, sid: int, lang: str, text: str, now: datetime) -> str | None:
    """Комментарий владельца из бота: история `checked` → `written` без отметки карточки, черновики → `written`,
    правка автора на всех языках сразу (посты одинаковые). None — поставлено, иначе — почему нет."""
    try:
        async with conn.transaction():
            s = await conn.fetchrow(_STORY, sid)
            if s is None or not s["fact_card"] or s["post_type"] not in p.post_types or not await transition(
                    conn, "stories", sid, "checked", "written", card_message_id=None, card_sent_at=None):
                return "история уже не на модерации"
            await conn.execute("UPDATE drafts SET status = 'written', updated_at = now() WHERE story_id = $1"
                               " AND status = 'passed'", sid)
            fact = {**json.loads(s["fact_card"]), "stage": OWNER, "by_owner": True}
            feedback = (f"Владелец канала прочитал пост на {lang.upper()} и написал: «{text}». Учти это целиком: "
                        "если замечание ко всему посту — перепиши пост. Правь одинаково на всех языках и верни ответ "
                        "целиком.")
            if await revise(conn, p, s, fact, feedback, now) is None:
                raise _NoJob
            await conn.execute("INSERT INTO feedback (story_id, lang, reason_code, text) VALUES ($1, $2, 'edit', $3)",
                               sid, lang, text)
    except _NoJob:
        return "правка автора у этой истории уже падала"
    return None


async def _on_error(conn: asyncpg.Connection, job: asyncpg.Record, error: str) -> None:
    """Первый ответ не получен — история `failed`; правка не получена — владельцу прошлый текст с пометкой."""
    s = await conn.fetchrow(_STORY, job["story_id"]) if job["story_id"] is not None else None
    if s is None:
        return
    if s["fact_card"] is None:
        await transition(conn, "stories", s["id"], "selected", "failed", reason=f"автор: {error}")
        return
    fact = json.loads(s["fact_card"])
    if s["status"] == "written" and fact.get("stage") in (REVISE, OWNER):
        await finalize(conn, s["id"], fact, [f"правка автора не удалась ({error}), текст — до правки"])


HANDLERS[KIND] = apply_edit
ON_ERROR[KIND] = _on_error
