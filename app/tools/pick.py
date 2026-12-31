"""Ручной выбор за главреда: истории — в работу одним событием, с вопросом читателя для репортёра.

    python -m app.tools.pick <slug темы> <тип поста> <id> [<id> ...] --why "чем интересно" [--research "вопрос"]
        [--angle "угол"] [--primary URL] [--loud]

Для живого прогона и вопроса владельца («передать через главреда»). Записывает запуск `manual-pick:<время>` и выбор
тем же кодом, что ответ главреда: склейка id в одну историю (основная — с лучшим доверием источника), `chief_picks`
с `research`. Истории `expired` и `discarded` сначала возвращаются в `collected` (старые карточка фактов, досье
и отметка об отправленной карточке стираются). `--primary` — адрес первоисточника (то, что главред называет в
`primary_needed`): без него редактор берёт ссылку отбора или сырьё official/primary. Дальше историю ведёт worker:
репортёр (если есть вопрос), редактор, критик, карточка в бот. DATABASE_URL, TOPICS_DIR — из окружения.
"""
import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import create_pool, transition
from app.passport import load_all
from app.pipeline import chief

REOPEN = ("expired", "discarded")


async def main(args: argparse.Namespace) -> int:
    passports, errors = load_all(Path(os.environ.get("TOPICS_DIR", "").strip() or "topics"))
    p = next((p for p in passports if p.slug == args.slug), None)
    if p is None:
        sys.exit(f"темы {args.slug!r} нет или паспорт с ошибкой: {errors.get(args.slug)}")
    if args.post_type not in p.post_types:
        sys.exit(f"типа {args.post_type!r} нет в паспорте темы: {', '.join(p.post_types)}")
    pool = await create_pool(os.environ["DATABASE_URL"])
    try:
        async with pool.acquire() as conn, conn.transaction():
            topic_id = await conn.fetchval("SELECT id FROM topics WHERE slug = $1", p.slug)
            for sid in args.ids:
                await transition(conn, "stories", sid, REOPEN, "collected", fact_card=None, duplicate_of=None,
                                 dossier=None, card_message_id=None, card_sent_at=None,
                                 reason="ручной выбор за главреда")
            now = datetime.now(timezone.utc)
            run = await conn.fetchrow(
                "INSERT INTO chief_runs (topic_id, run_key, trigger, story_ids, skipped) VALUES ($1, $2, 'slot', $3,"
                " '[]'::jsonb) RETURNING *", topic_id, f"manual-pick:{now:%Y-%m-%dT%H:%M:%SZ}", args.ids)
            pick = {"post_type": args.post_type, "loud": args.loud, "urgent": False, "why": args.why,
                    "angle": args.angle, "primary_needed": "", "research": args.research}
            pick_id = await chief._apply_pick(conn, run, args.ids, pick, False,
                                              timedelta(hours=p.module("chief")["window_hours"]))
            if pick_id and args.primary:
                await conn.execute("UPDATE stories SET primary_url = $2 WHERE id = (SELECT story_id FROM chief_picks"
                                   " WHERE id = $1)", pick_id, args.primary)
    finally:
        await pool.close()
    print(json.dumps({"pick": pick_id}) if pick_id else "не выбрано: ни одной истории в collected")
    return 0 if pick_id else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("slug")
    ap.add_argument("post_type")
    ap.add_argument("ids", nargs="+", type=int)
    ap.add_argument("--why", required=True)
    ap.add_argument("--research", default="")
    ap.add_argument("--angle", default="")
    ap.add_argument("--primary", default="")
    ap.add_argument("--loud", action="store_true")
    sys.exit(asyncio.run(main(ap.parse_args())))
