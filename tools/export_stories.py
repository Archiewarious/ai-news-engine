"""Экспорт историй для прогона «до и после» (tools/tune.py): только чтение базы, ничего не пишет.

    docker compose run --rm -v "$PWD/tools:/srv/tools:ro" worker python -m tools.export_stories /srv/logs/export 581 692

Внутри контейнера приложения (DATABASE_URL, TOPICS_DIR; tools/ в образ не входит — монтируется), вывод — в
смонтированный logs/. На каждую историю — <OUT>/story_<id>.json:
- materials — собраны нынешним кодом конвейера, без записи (materials_source: "new"):
  - page_watch — элемент изменения пересобран по двум снимкам из external_key (`page_watch.rebuild_item`),
    первоисточник — через `materials._primary`; нового на странице нет — no_news: true (поста нет, и это верно);
  - остальные — как в `edit.enqueue_edits` (`edit.known_primary`: пост самого человека или сырьё official/primary;
    первоисточник, который нашёл и проверил репортёр, — его страница), с проверенным досье репортёра;
  не вышло (снимков нет, первоисточник не найден) — материалы из запроса последнего задания автора,
  materials_source: "old"; их нет — история пропускается;
- post_type, primary_url, primary_date (ISO, если знаем достоверно);
- brief — задание главреда: угол, «чем интересно читателю», «опоздало»;
- posts — текущие посты конвейера по языкам (без подписи канала): «до»;
- before_factcheck — последняя проверка фактчекера этих постов в конвейере (`fact_card.factcheck`), если есть.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import httpx

from app.collectors.page_watch import rebuild_item
from app.db import create_pool
from app.http import Fetcher, host_key
from app.passport import TRUSTS, Passport, load_all
from app.pipeline import edit, materials as mats, report
from app.textutil import canonical_url

_STORY = "SELECT s.*, t.slug FROM stories s JOIN topics t ON t.id = s.topic_id WHERE s.id = $1"


async def rebuilt_items(conn: asyncpg.Connection, items: list[dict]) -> list[dict] | None:
    """Сырьё истории, где элементы изменения page_watch пересобраны по снимкам; None — снимков какого-то нет."""
    out = []
    for it in items:
        if it["kind"] == "page_watch":
            got = await rebuild_item(conn, it["source_id"], it["source"], it["external_key"])
            if got is None:
                return None
            it = {**it, "title": got[0], "text": got[1]}
        out.append(it)
    return out


async def new_materials(conn: asyncpg.Connection, fetcher: Fetcher, p: Passport, s: asyncpg.Record,
                        items: list[dict]) -> tuple[str | None, str | None] | None:
    """(материалы, первоисточник) нынешним кодом или None — не вышло. Материалы None — нового на странице нет."""
    pt = p.post_types[s["post_type"]]
    if any(it["kind"] == "page_watch" for it in items):
        items = await rebuilt_items(conn, items)
        if items is None:
            return None
        if not any(it["text"] for it in items if it["kind"] == "page_watch"):
            return None, None
    quote, author_primary = None, pt.author_post_is_primary
    known = await edit.known_primary(conn, fetcher, p, s, items)
    if known is not None:
        primary, author_primary = known
    else:   # первоисточник нашёл и проверил репортёр: открыть его страницу заново, как edit.enqueue_edits
        d = report.load(s["dossier"])
        url, primary = (d.get("primary_check") or {}).get("url"), None
        if url:
            retold = {canonical_url(it["url"]) for it in items if it["url"] and it["trust"] not in mats.FIRST_HAND}
            got, _ = await report._primary_page(fetcher, url, d["primary"]["quote"], retold)
            if got:
                url, text, html, quote = got
                own = host_key(url) in await mats.first_hand_hosts(conn, p.slug)
                primary = url, text[:edit.PRIMARY_MAX], html if own else None, None
    if primary is None:
        return None
    url, text, _, unconfirmed = primary
    mat = edit.materials(s, url, text, items, unconfirmed, author_primary, quote)
    d = report.load(s["dossier"])
    return (report.with_dossier(mat, d["question"], d.get("kept") or []) if d.get("question") else mat), url


async def story_json(conn: asyncpg.Connection, fetcher: Fetcher, p: Passport, sid: int) -> dict | None:
    """Экспорт одной истории или None — экспортировать нечего (нет истории, её типа в паспорте или материалов)."""
    s = await conn.fetchrow(_STORY, sid)
    if s is None or s["post_type"] not in p.post_types:
        return None
    items = [dict(r) for r in await conn.fetch(edit._ITEMS, sid, list(TRUSTS))]
    got = await new_materials(conn, fetcher, p, s, items)
    fact = json.loads(s["fact_card"]) if s["fact_card"] else {}
    out = {"id": sid, "title": s["title"], "post_type": s["post_type"],
           "before_factcheck": fact.get("factcheck") if isinstance(fact, dict) else None}
    if got is not None and got[0] is None:
        return {**out, "materials_source": "new", "no_news": True, "materials": "", "primary_url": s["primary_url"],
                "primary_date": None, "brief": await edit.chief_brief(conn, sid),
                "posts": await edit.current_posts(conn, p, sid)}
    if got is not None:
        mat, url, source = *got, "new"
    else:
        mat, url, source = await edit.job_materials(conn, sid), s["primary_url"], "old"
        if not mat:
            return None
    day = await edit.primary_date(conn, {**dict(s), "primary_url": url})
    return {**out, "materials_source": source, "primary_url": url, "primary_date": day.isoformat() if day else None,
            "materials": mat, "brief": await edit.chief_brief(conn, sid),
            "posts": await edit.current_posts(conn, p, sid)}


async def main(out: Path, ids: list[int]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    passports, _ = load_all(Path(os.environ.get("TOPICS_DIR", "").strip() or "topics"))
    by_slug = {p.slug: p for p in passports}
    pool = await create_pool(os.environ["DATABASE_URL"])
    async with httpx.AsyncClient(timeout=60) as client, pool.acquire() as conn:
        fetcher = Fetcher(client, {}, user_agent=os.environ.get("HTTP_USER_AGENT", "").strip() or "AINewsEngine/1.0")
        for sid in ids:
            slug = await conn.fetchval("SELECT t.slug FROM stories s JOIN topics t ON t.id = s.topic_id"
                                       " WHERE s.id = $1", sid)
            data = await story_json(conn, fetcher, by_slug[slug], sid) if slug in by_slug else None
            if data is None:
                print(sid, "пропущена: нет истории, её типа в паспорте или материалов (ни новых, ни старых)")
                continue
            data["exported_at"] = datetime.now(timezone.utc).isoformat()
            (out / f"story_{sid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            print(sid, data["post_type"], data["materials_source"], "нового нет" if data.get("no_news") else
                  f"{len(data['materials'])} знаков", data["primary_url"])
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), [int(x) for x in sys.argv[2:]]))
