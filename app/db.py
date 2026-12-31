"""Помощники базы: пул, смена статуса «только из ожидаемого», настройки в таблице settings.

Правила для всего кода:
- статус меняется только через transition (он же ставит updated_at), а не прямым UPDATE;
- jsonb-поля передаются строкой json.dumps(..., ensure_ascii=False) с $n::jsonb и читаются json.loads:
  кодека jsonb у пула нет.
"""
import json
import re
from typing import Any

import asyncpg

# Таблицы со статусами; в каждой есть id, status и updated_at.
STATUS_TABLES = frozenset({"stories", "drafts", "publications", "llm_jobs", "raw_items"})
_FIELD = re.compile(r"[a-z_][a-z0-9_]*")
_RESERVED = frozenset({"status", "updated_at"})   # id сюда не дойдёт: это имя параметра


async def create_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=10)


async def transition(conn: asyncpg.Connection, table: str, id: int, old: str | tuple[str, ...], new: str,
                     **fields: Any) -> bool:
    """status: old → new (и поля fields) одним UPDATE; False — строка уже не в old, работу сделал кто-то другой."""
    if table not in STATUS_TABLES:
        raise ValueError(f"transition: таблица {table!r} не из {sorted(STATUS_TABLES)}")
    for name in fields:
        # Имена полей попадают в текст SQL, поэтому — только простые идентификаторы, и ещё в кавычках.
        if not _FIELD.fullmatch(name) or name in _RESERVED:
            raise ValueError(f"transition: недопустимое имя поля {name!r}")
    olds = [old] if isinstance(old, str) else list(old)
    sets = "".join(f', "{name}" = ${i}' for i, name in enumerate(fields, start=4))
    result = await conn.execute(
        f"UPDATE {table} SET status = $2, updated_at = now(){sets} WHERE id = $1 AND status = ANY($3::text[])",
        id, new, olds, *fields.values())
    return result != "UPDATE 0"


async def get_setting(conn: asyncpg.Connection, key: str, default: Any = None) -> Any:
    raw = await conn.fetchval("SELECT value FROM settings WHERE key = $1", key)
    return default if raw is None else json.loads(raw)


async def set_setting(conn: asyncpg.Connection, key: str, value: Any) -> None:
    # jsonb без кодека asyncpg приходит и уходит строкой, поэтому JSON — явно.
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES ($1, $2::jsonb)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        key, json.dumps(value, ensure_ascii=False))
