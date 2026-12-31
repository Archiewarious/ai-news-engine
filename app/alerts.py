"""Алерты без повторов: по одному ключу — не чаще раза за ttl (метка — в таблице settings).

Аварийные (стоп по бюджету и потолок расхода, воркер лежит, ошибка публикации, отказ API ИИ, источник «нельзя
пропускать» пуст или с ошибкой, карточка модерации не ушла) уходят сразу владельцу; не ушёл (Telegram недоступен) —
ложится в очередь с пометкой emergency, и бот шлёт его, как только сможет. Остальные,
когда процесс включил `digest_mode`, не отправляются, а ложатся в таблицу `alert_queue`: бот отдаёт их в чат
ALERTS_CHAT_ID или одной тихой сводкой в день (app/bot/moderation.py).
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

import asyncpg

from app.db import get_setting, set_setting

log = logging.getLogger(__name__)

# Начала ключей аварийных алертов.
EMERGENCY = ("budget100:", "hardcap:", "worker_heartbeat", "pub_", "llm_api_account:", "must_not_miss:",
             "card_failed:")
digest_mode = False   # worker и bot включают при старте; в тестах выключен — тогда алерты идут прямо в send


def is_emergency(key: str) -> bool:
    return key.startswith(EMERGENCY)


async def queue_alert(conn: asyncpg.Connection, key: str, text: str, emergency: bool = False) -> None:
    await conn.execute("INSERT INTO alert_queue (key, text, emergency) VALUES ($1, $2, $3)", key, text, emergency)


async def alert_once(conn: asyncpg.Connection, send: Callable[[str], Awaitable], key: str, text: str,
                     ttl: timedelta, now: datetime | None = None) -> bool:
    """Шлёт `text` через `send` (в worker — сообщение в ADMIN_IDS), если по `key` не слали за `ttl`; неаварийный
    при `digest_mode` — в очередь. Аварийный, который не ушёл (Telegram недоступен), — в очередь с пометкой
    emergency: бот отправит его владельцу, как только сможет (разовый алерт терялся). Неаварийный, который не
    ушёл, — исключение без метки: следующий вызов повторит."""
    now = now or datetime.now(timezone.utc)
    mark = f"alert:{key}"
    last = await get_setting(conn, mark)
    if last is not None and datetime.fromisoformat(last) > now - ttl:
        return False
    if digest_mode and not is_emergency(key):
        await queue_alert(conn, key, text)
    else:
        try:
            await send(text)
        except Exception:
            if not is_emergency(key):
                raise
            log.exception("аварийный алерт %s не ушёл — в очередь, бот отправит позже", key)
            await queue_alert(conn, key, text, emergency=True)
    await set_setting(conn, mark, now.isoformat())
    return True


async def alert_quietly(conn: asyncpg.Connection, send: Callable[[str], Awaitable], key: str, text: str,
                        ttl: timedelta, now: datetime | None = None) -> bool:
    """`alert_once` для шага, который сбой отправки не должен останавливать (проверка бюджета перед запросами к API):
    не ушёл — в лог, метки нет, следующий вызов повторит. False — не отправлен."""
    try:
        return await alert_once(conn, send, key, text, ttl, now)
    except Exception:
        log.exception("алерт %s не ушёл", key)
        return False


MESSAGE_MAX = 4000   # знаков в одном сообщении сводки (у Telegram предел 4096)


def digest_parts(rows: list[tuple[int, str, str]], header: str = "", limit: int = MESSAGE_MAX
                 ) -> list[tuple[str, list[int]]]:
    """Сводка алертов (id, ключ, текст) сообщениями не длиннее limit: [(текст, id показанных в нём строк)]. Повторы
    по ключу — одной строкой с «(×N)» (последний текст), в порядке появления; заголовок — в первом сообщении, строка
    длиннее limit обрезается сама. Ни одна строка не теряется: что не влезло, уходит следующим сообщением (раньше
    хвост «… и ещё N» помечался отправленным, не будучи показан)."""
    groups: dict[str, list] = {}
    for rid, key, text in rows:
        g = groups.setdefault(key, ["", []])
        g[0] = text
        g[1].append(rid)
    out: list[tuple[str, list[int]]] = []
    text, ids = header, []
    for line_text, line_ids in groups.values():
        line = f"• {line_text}" + (f" (×{len(line_ids)})" if len(line_ids) > 1 else "")
        line = line if len(line) <= limit else line[:limit - 1] + "…"
        joined = f"{text}\n\n{line}" if text else line
        if ids and len(joined) > limit:
            out.append((text, ids))
            text, ids = line, []
        else:
            text = joined
        ids += line_ids
    if ids:
        out.append((text, ids))
    return out
