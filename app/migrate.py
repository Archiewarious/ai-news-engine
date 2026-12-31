"""Применение migrations/NNN_*.sql по порядку имён; применённые записываются в schema_migrations.

    python -m app.migrate   — DATABASE_URL из окружения (сервис migrate в compose.yaml)

Каждый файл выполняется в своей транзакции вместе с записью о нём, поэтому в миграции нельзя
CREATE INDEX CONCURRENTLY, VACUUM и свои BEGIN/COMMIT. Два одновременных запуска не мешают друг другу:
на время применения берётся pg_advisory_lock(LOCK_KEY), второй ждёт первого.
"""
import asyncio
import logging
import os
from pathlib import Path

import asyncpg

from app.logs import setup_logging

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
LOCK_KEY = 1_001   # ключ замка миграций; другие замки проекта берут другие числа


async def apply_migrations(conn: asyncpg.Connection, migrations_dir: Path) -> list[str]:
    """Применяет ещё не применённые файлы; каждый — в своей транзакции вместе с записью о нём."""
    if not migrations_dir.is_dir():   # иначе забытый COPY в Dockerfile молча дал бы «0 миграций»
        raise FileNotFoundError(f"нет каталога миграций {migrations_dir}")
    await conn.execute("SELECT pg_advisory_lock($1)", LOCK_KEY)
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        applied = []
        for path in sorted(migrations_dir.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", path.name)
            log.info("миграция применена: %s", path.name)
            applied.append(path.name)
        return applied
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)


async def main() -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        applied = await apply_migrations(conn, MIGRATIONS_DIR)
    finally:
        await conn.close()
    log.info("применено миграций: %d", len(applied))


if __name__ == "__main__":
    setup_logging("migrate", Path(os.environ.get("LOGS_DIR", "").strip() or "logs"))
    asyncio.run(main())
