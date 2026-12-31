"""Запуск главреда темы сейчас, вне расписания (кандидаты — по обычным правилам, окно и лимиты из паспорта).

    python -m app.tools.chief_run <slug темы>
Ставит одно задание `chief` (Batch, срок 45 мин); дальше его ведёт worker. Если предыдущее задание главреда ещё не
завершено или кандидатов нет — ничего не ставит. DATABASE_URL, TOPICS_DIR — из окружения.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.db import create_pool
from app.passport import load_all
from app.pipeline.chief import enqueue_chief


async def main(slug: str) -> int:
    passports, errors = load_all(Path(os.environ.get("TOPICS_DIR", "").strip() or "topics"))
    p = next((p for p in passports if p.slug == slug), None)
    if p is None:
        sys.exit(f"темы {slug!r} нет или паспорт с ошибкой: {errors.get(slug)}")
    pool = await create_pool(os.environ["DATABASE_URL"])
    try:
        async with pool.acquire() as conn:
            n = await enqueue_chief(conn, p, datetime.now(timezone.utc), manual=True)
    finally:
        await pool.close()
    print("запуск поставлен" if n else "запуск не поставлен: нет кандидатов, модуль выключен или предыдущий запуск ещё идёт")
    return n


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1]))
