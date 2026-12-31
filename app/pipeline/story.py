"""Решение владельца об истории: одобрение и отказ."""
import logging
from datetime import datetime
from typing import Awaitable, Callable

import asyncpg

from app.alerts import alert_once
from app.db import transition
from app.schedule import ALERT_TTL, schedule_story

log = logging.getLogger(__name__)

NOT_OUT = "не вышла"   # начало reason истории, от поста которой отказался автор: служебный алерт «не вышла»


async def approve_story(conn: asyncpg.Connection, story_id: int, by: str, now: datetime,
                        send: Callable[[str], Awaitable] | None = None) -> bool:
    """Одобрение: только из `checked`, иначе False. Черновики `passed` → `approved`, история
    `approved` с `approved_by`, затем `schedule_story` — одной транзакцией READ COMMITTED: замок каналов темы внутри
    `schedule_story` выстраивает параллельные одобрения в очередь, второе видит публикации первого. История, которая
    устарела до одобрения, → `expired`, False. После коммита алерты планировщика уходят через `alert_once`."""
    async with conn.transaction(isolation="read_committed"):
        row = await conn.fetchrow("SELECT status, fresh_until FROM stories WHERE id = $1 FOR UPDATE", story_id)
        if row is None or row["status"] != "checked":
            return False
        if row["fresh_until"] is not None and row["fresh_until"] <= now:
            await transition(conn, "stories", story_id, "checked", "expired", reason="устарела до одобрения")
            return False
        for d in await conn.fetch("SELECT id FROM drafts WHERE story_id = $1 AND status = 'passed'", story_id):
            await transition(conn, "drafts", d["id"], "passed", "approved")
        await transition(conn, "stories", story_id, "checked", "approved", approved_by=by)
        scheduled = await schedule_story(conn, story_id, now)
    if send is not None:
        for key, text in scheduled.alerts:
            await alert_once(conn, send, key, text, ALERT_TTL, now)
    return True


async def reject_story(conn: asyncpg.Connection, story_id: int, by: str, reason_code: str, text: str | None) -> bool:
    """Отказ: из `checked` → `rejected` (черновики `passed` → `rejected`), причина — в `feedback`. Не `checked` — False."""
    async with conn.transaction():
        if not await transition(conn, "stories", story_id, "checked", "rejected",
                                reason=f"{reason_code}: {text}" if text else reason_code):
            return False
        for d in await conn.fetch("SELECT id FROM drafts WHERE story_id = $1 AND status = 'passed'", story_id):
            await transition(conn, "drafts", d["id"], "passed", "rejected")
        await conn.execute("INSERT INTO feedback (story_id, reason_code, text) VALUES ($1, $2, $3)",
                           story_id, reason_code, text)
    log.info("история %s отклонена (%s), отклонил %s", story_id, reason_code, by)
    return True
