"""Worker — периодические задачи: синхронизация паспортов, опрос источников, склейка, фильтр, главред, автор,
задания ИИ, публикация в Telegram, сердцебиение и поиск застрявших. `Worker` держит пул, fetcher, клиент Claude
и паспорта по id темы; `TASKS` — что и как часто запускать: циклы `every(...)` в `main`.

    python -m app.worker   — DATABASE_URL, TOPICS_DIR, LOGS_DIR, HTTP_USER_AGENT, ANTHROPIC_API_KEY, BUDGET_USD,
                             DAILY_BUDGET_USD, TEST_BUDGET_USD, TEST_BUDGET_SINCE (жёсткий потолок),
                             DAILY_URGENT_RESERVE_USD (запас срочного внутри суток),
                             TELEGRAM_BOT_TOKEN, ADMIN_IDS, PUBLISH_MODE, TEST_CHAT_ID из окружения

Публикация: тем же токеном, aiogram `Bot` без polling (`sendPhoto`/`sendMessage`); PUBLISH_MODE не `live` — всё
в TEST_CHAT_ID. При старте все `sending` → `unknown`; раз в минуту — `sending` старше 5 минут. `unknown` worker
разбирает сам по публичной ленте канала (`resolve_unknown`, после отправки); не разобрал за 6 ч — алерт
«застряло» с id и командами /sent, /resend.

Алерты: есть TELEGRAM_BOT_TOKEN и ADMIN_IDS — `sendMessage` первому админу через Bot API (без getUpdates, поэтому
не мешает боту); нет — только в лог. Так уходят только аварийные (app/alerts.py: стоп по бюджету и потолок, воркер
лежит, ошибка публикации, источник must_not_miss); остальные ложатся в `alert_queue`, бот отдаёт их в
ALERTS_CHAT_ID или суточной сводкой.

Каждая задача крутится в своём цикле со своим интервалом и своим соединением из пула, поэтому долгий опрос
(паузы к Reddit) не задерживает остальные. Ошибка задачи логируется, цикл идёт дальше.

Пауза ИИ (`AI_PAUSED=1` в settings.env, снять — `0` и deploy/update.sh): к API Anthropic не уходит ни одного запроса
(обычного, Batch или с инструментами). Гарантия — в `app/llm/jobs.py` (`submit_batch`, `poll_batches`, `run_sync` при
паузе возвращаются сразу); воркер к тому же не создаёт клиента API и не планирует шаги ИИ (`@paused`: фильтр, главред,
автор, отправка и разбор заданий). Сбор, склейка, картинки, публикация, сердцебиение работают.
Истории, черновики и задания стоят в базе без изменений, «застрявшими» не считаются, напоминания «ждут решения» нет.
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal
from typing import Awaitable, Callable

import anthropic
import asyncpg
import httpx
from aiogram import Bot

from app import alerts
from app.alerts import alert_once
from app.collectors.ingest import PollPolicy, poll_due_sources
from app.db import create_pool, set_setting
from app.http import Fetcher, host_key
from app.llm.jobs import (OPEN, STOP, HardCap, budget_guard, cap_state, hold_queue, poll_batches, run_sync,
                          submit_batch)
from app.llm.pause import ai_paused
from app.logs import setup_logging
from app.passport import Passport, deactivate_missing_topics, load_all, sync_passport
from app.pipeline.images import attach_images
from app.pipeline.chief import enqueue_chief
from app.pipeline.cluster import cluster_new_items
from app.pipeline.select import enqueue_selection
from app.pipeline.edit import enqueue_edits
from app.pipeline import check  # noqa: F401 — регистрирует проверку поста (читатели и фактчекер)
from app.publish.runner import (SENDING_STUCK, PublishDeps, finish_stories, publish_due, recover_sending,
                                resolve_unknown)
from app.publish.telegram import send_telegram

log = logging.getLogger(__name__)

ALERT_TTL = timedelta(hours=6)
STUCK_AFTER = timedelta(hours=6)
IDS_MAX = 20                                      # id в алерте «застряло» о unknown: дальше — «…»
ALERT_ATTEMPTS = 3                                # отправка алерта в Telegram: сетевой сбой или 5xx/429 — повтор
RECOVER_EVERY = timedelta(minutes=1)              # проверка зависших `sending` в задаче publish
# Незавершённые статусы, которые не должны висеть часами. Не смотрим: конечные; `approved` (ждёт слота),
# `selected` (ждёт Batch до срока), `planned` у публикаций (ждёт слота). Ожидание решения владельца — не поломка:
# `checked` с отправленной карточкой в «застряло» не идёт (напоминаний владельцу нет). `collected` с `on_topic` —
# кандидат главреда: ждёт его запуска, а через сутки без выбора становится `expired`. Черновики не смотрим: их
# состояние — состояние истории, а `passed` закрытых историй давал ложное «застряло» каждые 6 часов.
NOT_WAITING_OWNER = {
    "stories": "AND NOT (status = 'checked' AND card_sent_at IS NOT NULL) AND NOT (status = 'collected' AND coalesce(on_topic, false))",
}
STUCK_STATUSES = {
    "stories": ("collected", "written", "checked"),
    "publications": ("sending", "unknown"),
}


async def send(text: str) -> None:
    """Алерт без Telegram — только в лог."""
    log.warning("алерт: %s", text)


class AlertNotSent(RuntimeError):
    """Алерт не дошёл до Telegram: аварийный `alert_once` кладёт в очередь (бот отправит позже), служебный не
    помечает отправленным — следующий вызов повторит."""


def telegram_sender(client: httpx.AsyncClient, token: str, chat_id: int) -> Callable[[str], Awaitable]:
    """Алерт в Telegram через Bot API. Токен — часть URL, поэтому в логи не попадают ни URL, ни текст исключения
    httpx. Не ушёл и после повторов — AlertNotSent (сбой молчал, а `alert_once` считал
    аварийный алерт отправленным, и разовый терялся)."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    async def send_tg(text: str) -> None:
        log.warning("алерт: %s", text)
        for attempt in range(ALERT_ATTEMPTS):
            if attempt:
                await asyncio.sleep(2 * attempt)
            try:
                r = await client.post(url, json={"chat_id": chat_id, "text": text[:4000]}, timeout=15)
                ok = r.status_code == 200
                why = "" if ok else r.json().get("description", r.status_code)
                retry = r.status_code >= 500 or r.status_code == 429
            except (httpx.HTTPError, ValueError) as e:
                ok, why, retry = False, type(e).__name__, isinstance(e, httpx.HTTPError)
            if ok or not retry:
                break
        if not ok:
            log.error("алерт в Telegram не ушёл: %s", why)
            raise AlertNotSent(str(why))
    return send_tg


def paused(fn: Callable[["Worker", datetime], Awaitable]) -> Callable[["Worker", datetime], Awaitable]:
    """Шаг ИИ: при паузе (AI_PAUSED) не выполняется."""
    async def step(self: "Worker", now: datetime) -> None:
        if not ai_paused():
            await fn(self, now)
    step.__doc__ = fn.__doc__
    return step


class Worker:
    def __init__(self, pool: asyncpg.Pool, fetcher: Fetcher, topics_dir: Path, client=None,
                 budget: Decimal = Decimal("40"), send: Callable[[str], Awaitable] = send,
                 publish: PublishDeps | None = None, cap: HardCap = HardCap()):
        self.pool = pool
        self.cap = cap                                # жёсткий потолок расхода тестовых дней
        self.publish_deps = publish                   # нет токена бота — публикации не отправляются
        self._recovered_at = datetime.min.replace(tzinfo=timezone.utc)
        self.send = send
        self.fetcher = fetcher
        self.client = client                          # AsyncAnthropic; при паузе ИИ — None
        self.budget = budget                          # месячный бюджет ИИ, $
        self.topics_dir = topics_dir
        self.policies: dict[int, PollPolicy] = {}     # id темы → что нужно опросу
        self.slugs: dict[int, str] = {}               # id темы → slug
        self.topics: dict[int, Passport] = {}         # id темы → паспорт (для шагов конвейера)

    async def sync_passports(self, now: datetime) -> None:
        passports, errors = load_all(self.topics_dir)
        for slug, err in errors.items():
            log.error("тема %s: ошибка паспорта, работает прошлая версия: %s", slug, err)
            async with self.pool.acquire() as conn:
                await alert_once(conn, self.send, f"passport:{slug}",
                                 f"Тема {slug}: ошибка паспорта, работает прошлая версия.\n{err}", ALERT_TTL)
        policies: dict[int, PollPolicy] = {}
        slugs: dict[int, str] = {}
        topics: dict[int, Passport] = {}
        # Пауза к хосту — максимум по паспортам; при ошибке паспорта старые паузы сохраняются (тема на прошлой версии).
        intervals: dict[str, float] = dict(self.fetcher.intervals) if errors else {}
        async with self.pool.acquire() as conn:
            for p in passports:
                for host, v in p.host_intervals.items():
                    intervals[host_key(host)] = max(float(v), intervals.get(host_key(host), 0.0))
                try:
                    tid = await sync_passport(conn, p)
                except Exception:
                    log.exception("тема %s: синхронизация не удалась, опрос — по прошлой версии", p.slug)
                    for tid, slug in self.slugs.items():
                        if slug == p.slug:
                            policies[tid], slugs[tid] = self.policies[tid], slug
                    topics.update({tid: old for tid, old in self.topics.items() if old.slug == p.slug})
                    continue
                topics[tid] = p
                if p.enabled("collectors"):   # модуль сбора выключен — источники темы не опрашиваются
                    policies[tid] = PollPolicy.from_passport(p)
                    slugs[tid] = p.slug
            # Тема с ошибкой паспорта остаётся на прошлой версии: её источники не выключаются, опрос идёт.
            for tid, slug in self.slugs.items():
                if slug in errors and tid not in policies:
                    policies[tid], slugs[tid] = self.policies[tid], slug
            topics.update({tid: old for tid, old in self.topics.items() if old.slug in errors})
            off = await deactivate_missing_topics(conn, [p.slug for p in passports] + list(errors))
        if off:
            log.info("выключено строк тем, которых нет в topics/: %d", off)
        self.fetcher.intervals = intervals
        self.policies, self.slugs, self.topics = policies, slugs, topics

    async def poll_sources(self, now: datetime) -> None:
        if not self.policies:
            return
        async with self.pool.acquire() as conn:
            async def alert(key: str, text: str) -> None:
                await alert_once(conn, self.send, key, text, ALERT_TTL)
            n = await poll_due_sources(conn, self.fetcher, now, alert, dict(self.policies))
        if n:
            log.info("опрошено источников: %d", n)

    async def cluster(self, now: datetime) -> None:
        """Склейка сырья в истории по темам; модуль cluster выключен — каждое сырьё становится своей историей."""
        for tid, p in list(self.topics.items()):
            try:
                async with self.pool.acquire() as conn:
                    n = await cluster_new_items(conn, tid, now, timedelta(hours=p.module("cluster")["window_hours"]),
                                                timedelta(hours=p.max_fresh_hours), merge=p.enabled("cluster"))
            except Exception:   # ошибка одной темы не останавливает остальные
                log.exception("тема %s: склейка упала", p.slug)
                continue
            if n:
                log.info("тема %s: склеено сырья: %d", p.slug, n)

    @paused
    async def select(self, now: datetime) -> None:
        """Задания фильтра («по теме или шум») на истории `collected` тем с включённым модулем select."""
        for p in list(self.topics.values()):
            if not p.enabled("select"):
                continue
            try:
                async with self.pool.acquire() as conn:
                    n = await enqueue_selection(conn, p, now)
            except Exception:   # ошибка одной темы не останавливает остальные
                log.exception("тема %s: постановка фильтра упала", p.slug)
                continue
            if n:
                log.info("тема %s: заданий фильтра: %d", p.slug, n)

    @paused
    async def chief(self, now: datetime) -> None:
        """Запуск главреда темы с включённым модулем chief: по расписанию и внепланово при возможно срочном."""
        for p in list(self.topics.values()):
            if not p.enabled("chief"):
                continue
            try:
                async with self.pool.acquire() as conn:
                    await enqueue_chief(conn, p, now)
            except Exception:   # ошибка одной темы не останавливает остальные
                log.exception("тема %s: постановка главреда упала", p.slug)


    async def images(self, now: datetime) -> None:
        """Картинка историям с готовой карточкой: источник, скриншот первоисточника или обложка."""
        images_dir = Path(os.environ.get("IMAGES_DIR", "").strip() or "data/images")
        for p in list(self.topics.values()):
            try:
                async with self.pool.acquire() as conn:
                    await attach_images(conn, p, images_dir, self.fetcher)
            except Exception:   # ошибка одной темы не останавливает остальные
                log.exception("тема %s: выбор картинок упал", p.slug)



    @paused
    async def edits(self, now: datetime) -> None:
        """Задания редактора на истории `selected` тем с включённым модулем edit (работает и при паузе)."""
        for p in list(self.topics.values()):
            try:
                async with self.pool.acquire() as conn:
                    n = await enqueue_edits(conn, p, self.fetcher, now)
            except Exception:   # ошибка одной темы не останавливает остальные
                log.exception("тема %s: постановка редактора упала", p.slug)
                continue
            if n:
                log.info("тема %s: заданий редактора: %d", p.slug, n)

    async def _limits(self, conn: asyncpg.Connection, now: datetime) -> bool | None:
        """None — потолок: ни одного запроса; True — только срочное (потолок несрочного или месячный бюджет; пакетные
        несрочные задания при этом ждут, не уходя в обычные запросы); False — можно всё."""
        state = await cap_state(conn, now, self.cap, self.send)
        urgent_only = state != OPEN or not await budget_guard(conn, now, self.budget, self.send)
        if urgent_only and (n := await hold_queue(conn, now)):
            log.info("несрочных заданий ждут конца стопа: %d", n)
        return None if state == STOP else urgent_only

    @paused
    async def submit_batch(self, now: datetime) -> None:
        async with self.pool.acquire() as conn:
            if (urgent_only := await self._limits(conn, now)) is None:
                return
            await submit_batch(conn, self.client, now, urgent_only=urgent_only)

    @paused
    async def poll_batches(self, now: datetime) -> None:
        async with self.pool.acquire() as conn:
            n = await poll_batches(conn, self.client, alert=self.send)
        if n:
            log.info("ответов из пакетов: %d", n)

    @paused
    async def run_sync(self, now: datetime) -> None:
        async with self.pool.acquire() as conn:
            if (urgent_only := await self._limits(conn, now)) is None:
                return
            n = await run_sync(conn, self.client, now, alert=self.send, urgent_only=urgent_only)
        if n:
            log.info("обычных запросов: %d", n)

    async def publish(self, now: datetime) -> None:
        """Созревшие публикации Telegram, затем закрытие историй, у которых все публикации завершены."""
        async with self.pool.acquire() as conn:
            if now - self._recovered_at >= RECOVER_EVERY:   # раз в минуту: зависшие `sending` → `unknown`
                self._recovered_at = now
                n = await recover_sending(conn, now, SENDING_STUCK)
                if n:
                    log.warning("публикаций sending → unknown (зависли): %d", n)
            if self.publish_deps is not None:
                n = await publish_due(conn, self.publish_deps, now)
                if n:
                    log.info("отправлено публикаций: %d", n)
                try:   # после отправки: чтение ленты не задерживает срочное, а его сбой — закрытие историй
                    if n := await resolve_unknown(conn, self.publish_deps, now):
                        log.info("разобрано unknown по ленте канала: %d", n)
                except Exception:
                    log.exception("разбор unknown по ленте канала упал")
            done = await finish_stories(conn, now)
        if done:
            log.info("закрыто историй: %d", done)

    async def recover_sending(self, now: datetime) -> None:
        """При старте: все `sending` — процесс упал посреди отправки → `unknown` (её разберёт `resolve_unknown`)."""
        async with self.pool.acquire() as conn:
            n = await recover_sending(conn, now)
        if n:
            log.warning("публикаций sending → unknown после перезапуска: %d", n)

    async def heartbeat(self, now: datetime) -> None:
        async with self.pool.acquire() as conn:
            await set_setting(conn, "worker_heartbeat", now.isoformat())

    async def stuck(self, now: datetime) -> None:
        """Строки, чей статус не менялся дольше STUCK_AFTER: один алерт на таблицу × статус раз в ALERT_TTL. При паузе
        ИИ истории и черновики стоят из-за неё — смотрим только публикации, без напоминания «ждут решения»."""
        async with self.pool.acquire() as conn:
            for table, statuses in STUCK_STATUSES.items():
                if ai_paused() and table != "publications":
                    continue
                rows = await conn.fetch(
                    f"SELECT status, count(*) AS n, min(id) AS first, (array_agg(id ORDER BY id))[:{IDS_MAX}] AS ids"
                    f" FROM {table}"
                    " WHERE status = ANY($1::text[]) AND updated_at < $2 "
                    + NOT_WAITING_OWNER.get(table, "") + " GROUP BY status",
                    list(statuses), now - STUCK_AFTER)
                for r in rows:
                    hours = f"{STUCK_AFTER.total_seconds() / 3600:.0f}"
                    if r["status"] == "unknown":
                        ids = ", ".join(map(str, r["ids"])) + (", …" if r["n"] > len(r["ids"]) else "")
                        text = (f"Застряло: publications в статусе unknown дольше {hours} ч — {r['n']} шт.: {ids}."
                                " Неизвестно, ушли ли они в канал: worker не смог сверить их с публичной лентой"
                                " t.me/s (лента не читается, отстаёт или не достаёт до времени попытки; в dry_run"
                                " ленты нет). Сам не шлю. Проверьте канал: /sent N — если пост в канале,"
                                " /resend N — если нет.")
                    else:
                        text = (f"Застряло: {table} в статусе {r['status']} дольше {hours} ч — {r['n']} шт."
                                f" (первая id {r['first']}).")
                    await alert_once(conn, self.send, f"stuck:{table}:{r['status']}", text, ALERT_TTL, now)


# Циклы worker: (имя метода Worker, интервал в секундах). main() запускает каждый в своём every(...); забытый
# здесь цикл молча останавливает свой шаг (без publish ничего не выходит) — тест сверяет
# список с методами Worker.
TASKS: tuple[tuple[str, float], ...] = (
    ("sync_passports", 300),
    ("poll_sources", 60),
    ("cluster", 60),
    ("select", 60),
    ("chief", 60),
    ("images", 60),
    ("edits", 60),
    ("submit_batch", 300),
    ("poll_batches", 120),
    ("run_sync", 30),
    ("heartbeat", 30),
    ("stuck", 600),
    ("publish", 30),
)


async def every(name: str, interval: float, fn: Callable[[datetime], Awaitable]) -> None:
    while True:
        started = time.monotonic()
        try:
            await fn(datetime.now(timezone.utc))
        except Exception:
            log.exception("задача %s упала", name)
        await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))


async def main() -> None:
    alerts.digest_mode = True   # неаварийные алерты — в очередь, их отдаёт бот
    pool = await create_pool(os.environ["DATABASE_URL"])
    topics_dir = Path(os.environ.get("TOPICS_DIR", "").strip() or "topics")
    user_agent = os.environ.get("HTTP_USER_AGENT", "").strip() or "ChannelWorks/1.0"
    budget = Decimal(os.environ.get("BUDGET_USD", "").strip() or "40")
    # Ключ — ANTHROPIC_API_KEY из окружения. При паузе ИИ клиента нет вовсе: запрос в API не из чего отправить.
    llm = None if ai_paused() else anthropic.AsyncAnthropic()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    admins = [x.strip() for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()]
    mode = os.environ.get("PUBLISH_MODE", "").strip() or "dry_run"
    test_chat = os.environ.get("TEST_CHAT_ID", "").strip()
    # Bot без polling: только sendPhoto/sendMessage, getUpdates остаётся сервису bot.
    bot = Bot(token) if token else None
    async with httpx.AsyncClient(timeout=30) as client:
        alert = telegram_sender(client, token, int(admins[0])) if token and admins else send
        fetcher = Fetcher(client, {}, user_agent=user_agent)
        deps = (PublishDeps(send=lambda *a: send_telegram(bot, *a), fetcher=fetcher, alert=alert, mode=mode,
                            test_chat_id=int(test_chat) if test_chat else None) if bot else None)
        w = Worker(pool, fetcher, topics_dir, llm, budget, alert, deps, HardCap.from_env())
        await w.recover_sending(datetime.now(timezone.utc))
        await w.sync_passports(datetime.now(timezone.utc))      # опрос стартует уже с паспортами
        log.info("публикация: режим %s%s", mode, "" if mode == "live" else f", всё в тестовый чат {test_chat}")
        if ai_paused():
            log.warning("ПАУЗА ИИ (AI_PAUSED): запросов к API нет, шаги ИИ не планируются; сбор и публикация идут")
        log.info("worker запущен, тем: %d", len(w.policies))
        await asyncio.gather(*(every(name, interval, getattr(w, name)) for name, interval in TASKS))


if __name__ == "__main__":
    setup_logging("worker", Path(os.environ.get("LOGS_DIR", "").strip() or "logs"))
    asyncio.run(main())
