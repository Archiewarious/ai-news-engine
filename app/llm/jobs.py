"""Очередь заданий Claude (`llm_jobs`): Batch по умолчанию, быстрый путь по сроку, учёт стоимости.

Задание ставит шаг конвейера через `enqueue` (параметры запроса — целиком, как для `messages.create`) и
регистрирует обработчик ответа в `HANDLERS[kind]`, а реакцию на окончательную ошибку — в `ON_ERROR[kind]`.
Worker вызывает `submit_batch` (раз в минуту), `poll_batches` (раз в 2 мин) и `run_sync` (раз в 30 с); каждая
периодическая задача не перекрывает сама себя. Ответ применяется один раз: результат для задания, которое уже не
`queued`/`submitted` (например, пакет пришёл после быстрого пути), только прибавляет токены и стоимость — он оплачен.
"""
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Awaitable, Callable, Literal

import anthropic
import asyncpg

from app.alerts import alert_once, alert_quietly
from app.db import get_setting, transition
from app.llm.costs import PRICES, cost_usd
from app.llm.pause import ai_paused

log = logging.getLogger(__name__)

Handler = Callable[[asyncpg.Connection, asyncpg.Record, dict], Awaitable[None]]
ErrorHook = Callable[[asyncpg.Connection, asyncpg.Record, str], Awaitable]
Alert = Callable[[str], Awaitable]

HANDLERS: dict[str, Handler] = {}     # kind → обработчик готового JSON; регистрируют шаги конвейера
ON_ERROR: dict[str, ErrorHook] = {}   # kind → что сделать с историей/черновиком, когда задание ушло в error

MAX_ATTEMPTS = 3
MAX_TOKENS_CAP = 16_000               # потолок max_tokens при повторе после обрезки
SYNC_BEFORE_DEADLINE = timedelta(minutes=15)
ACTIVE = ("queued", "submitted")
ACCOUNT_ALERT_TTL = timedelta(hours=6)   # алерт «ключ или оплата» — не чаще
OPEN_BATCHES = "llm_open_batches"     # ключ settings: пакеты, результаты которых ещё не разобраны
_SAMPLING = frozenset({"temperature", "top_p", "top_k"})   # API отвечает на них 400


class RetrySync(Exception):
    """Обработчик: ответ не годится, повторить один раз обычным запросом (пустой ответ, который бывает в Batch)."""


def request_params(raw: str) -> dict:
    """Параметры запроса из `llm_jobs.request`. jsonb хранит ключи объекта в своём порядке (короткие раньше), а
    порядок полей схемы ответа — порядок, в котором модель их пишет: свойства схем снова в порядке `required` (его
    задаёт код, массивы jsonb не переставляет)."""
    params = json.loads(raw)
    _schema_order(params.get("output_config"))
    return params


def _schema_order(node) -> None:
    if isinstance(node, dict):
        props, required = node.get("properties"), node.get("required")
        if isinstance(props, dict) and isinstance(required, list):
            node["properties"] = {k: props[k] for k in required if k in props} | props
        for v in node.values():
            _schema_order(v)
    elif isinstance(node, list):
        for v in node:
            _schema_order(v)


async def enqueue(conn: asyncpg.Connection, kind: str, *, story_id: int | None, lang: str | None, params: dict,
                  mode: Literal["batch", "sync"], deadline_at: datetime, urgent: bool = False) -> int | None:
    """Ставит задание. None — у этой истории (и языка) задание вида `kind` уже в `error`: шаг не повторяем
    по кругу. Неизвестный kind/модель или параметры сэмплирования — ValueError."""
    if kind not in HANDLERS:
        raise ValueError(f"enqueue: нет обработчика для {kind!r}")
    if params.get("model") not in PRICES:
        raise ValueError(f"enqueue: модели {params.get('model')!r} нет в PRICES")
    if bad := _SAMPLING & params.keys():
        raise ValueError(f"enqueue: недопустимые параметры {sorted(bad)}")
    if story_id is not None and await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM llm_jobs WHERE kind = $1 AND story_id = $2"
            " AND lang IS NOT DISTINCT FROM $3 AND status = 'error')", kind, story_id, lang):
        log.info("задание %s для истории %s (%s) уже было в error — не ставим", kind, story_id, lang)
        return None
    return await conn.fetchval(
        "INSERT INTO llm_jobs (kind, story_id, lang, model, mode, urgent, deadline_at, request)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb) RETURNING id",
        kind, story_id, lang, params["model"], mode, urgent, deadline_at, json.dumps(params, ensure_ascii=False))


async def submit_batch(conn: asyncpg.Connection, client, now: datetime, *, urgent_only: bool = False) -> str | None:
    """Все `queued`+`batch` — одним пакетом. Задания, которым до срока меньше 15 минут, ждут `run_sync`.
    `urgent_only` — бюджет исчерпан, отправляются только срочные. Пауза ИИ (AI_PAUSED) — ничего не уходит."""
    if ai_paused():
        return None
    async with conn.transaction():
        rows = await conn.fetch(
            "SELECT id, request FROM llm_jobs WHERE status = 'queued' AND mode = 'batch' AND deadline_at >= $1"
            " AND (urgent OR NOT $2) ORDER BY id FOR UPDATE SKIP LOCKED",
            now + SYNC_BEFORE_DEADLINE, urgent_only)
        if not rows:
            return None
        # Без повторов SDK: повтор после таймаута мог бы создать второй оплаченный пакет.
        batch = await client.with_options(max_retries=0).messages.batches.create(
            requests=[{"custom_id": str(r["id"]), "params": request_params(r["request"])} for r in rows])
        try:
            await conn.execute(
                "UPDATE llm_jobs SET status = 'submitted', batch_id = $2, updated_at = now()"
                " WHERE id = ANY($1::bigint[]) AND status = 'queued'", [r["id"] for r in rows], batch.id)
            await conn.execute(
                "INSERT INTO settings (key, value) VALUES ($1, jsonb_build_array($2::text))"
                " ON CONFLICT (key) DO UPDATE SET value = settings.value || EXCLUDED.value, updated_at = now()",
                OPEN_BATCHES, batch.id)
        except Exception:
            log.error("пакет %s создан, но не записан в базу: его результаты никто не разберёт", batch.id)
            raise
    log.info("пакет %s: %d заданий", batch.id, len(rows))
    return batch.id


async def poll_batches(conn: asyncpg.Connection, client, *, alert: Alert | None = None) -> int:
    """Разбирает завершённые пакеты; возвращает, сколько заданий получили ответ (успех, повтор или ошибку).
    Ответ для задания, которое уже не ждёт этот пакет (сделано быстрым путём, повтор ушёл в другой пакет), только
    прибавляет токены и стоимость. Пауза ИИ (AI_PAUSED) — к API не обращаемся, открытые пакеты ждут в базе."""
    if ai_paused():
        return 0
    count = 0
    for bid in await get_setting(conn, OPEN_BATCHES, []):
        try:
            count += await _poll_batch(conn, client, bid, alert)
        except Exception:   # один сломанный пакет не держит остальные; повтор — в следующем цикле
            log.exception("пакет %s: разбор не удался", bid)
    return count


async def _poll_batch(conn: asyncpg.Connection, client, bid: str, alert: Alert | None) -> int:
    count = 0
    batch = await client.messages.batches.retrieve(bid)
    if batch.processing_status == "ended":
        async for item in await client.messages.batches.results(bid):
            try:
                jid = int(item.custom_id)
            except ValueError:
                continue
            job = await conn.fetchrow("SELECT * FROM llm_jobs WHERE id = $1", jid)
            if job is None:
                continue
            mine = job["status"] in ACTIVE and job["batch_id"] == bid
            res = item.result
            if res.type == "succeeded":
                if not mine:
                    # Уже применён из этого пакета (повторный разбор после сбоя) — usage учтён.
                    if not (job["mode"] == "batch" and job["batch_id"] == bid and job["status"] == "done"):
                        await _add_usage(conn, job, res.message, batch=True)
                    continue
                try:
                    count += await apply_result(conn, job, res.message, alert=alert, batch=True)
                except Exception as e:
                    log.exception("задание %s: ответ пакета не применён", jid)
                    count += await _retry(conn, job, f"apply_result: {e!r}", alert)
            elif mine:
                err = getattr(res, "error", None)
                if err is not None and _account_text(str(err)):
                    # баланс или лимит расходов: задание не виновато — ждёт следующего пакета без attempts+1
                    log.error("задание %s: пакет отказал из-за аккаунта: %s", jid, err)
                    count += await transition(conn, "llm_jobs", jid, ACTIVE, "queued", error=f"пакет: {err}",
                                              batch_id=None)
                    continue
                count += await _retry(conn, job, f"пакет: {res.type}" + (f": {err}" if err else ""), alert)
        for job in await conn.fetch("SELECT * FROM llm_jobs WHERE status = 'submitted' AND batch_id = $1", bid):
            count += await _retry(conn, job, "пакет завершён без результата", alert)
        await conn.execute("UPDATE settings SET value = value - $2::text, updated_at = now() WHERE key = $1",
                           OPEN_BATCHES, bid)
    return count


async def run_sync(conn: asyncpg.Connection, client, now: datetime, *, alert: Alert | None = None,
                   urgent_only: bool = False) -> int:
    """Обычный запрос: задания `sync` и все, кому до срока меньше 15 минут (поздний ответ пакета — только учёт
    стоимости). 429/529/5xx и сеть — задание остаётся как есть до следующего цикла (на 429/5xx цикл прерывается);
    401/403 и 400 о балансе — тоже без attempts+1, алерт и прерывание цикла; прочие 4xx — повтор с attempts+1.
    Пауза ИИ (AI_PAUSED) — ни одного запроса, задания ждут в базе."""
    if ai_paused():
        return 0
    rows = await conn.fetch(
        "SELECT id FROM llm_jobs WHERE ((status = 'queued' AND mode = 'sync')"
        " OR (status = ANY($2::text[]) AND deadline_at < $1)) AND (urgent OR NOT $3)"
        " ORDER BY urgent DESC, deadline_at, id",
        now + SYNC_BEFORE_DEADLINE, list(ACTIVE), urgent_only)
    count = 0
    for r in rows:
        # Быстрый путь — по полной цене: стоимость считается по mode. Захват: задание могло уже завершиться.
        job = await conn.fetchrow(
            "UPDATE llm_jobs SET mode = 'sync' WHERE id = $1 AND status = ANY($2::text[]) RETURNING *",
            r["id"], list(ACTIVE))
        if job is None:
            continue
        try:
            message = await client.messages.create(**request_params(job["request"]))
        except anthropic.APIStatusError as e:
            if _account_problem(e):
                # Ключ или оплата: задание не виновато, попытку не тратим; остальные упадут так же — стоп цикла.
                log.error("задание %s: API %s — проблема ключа или оплаты: %s", job["id"], e.status_code, e)
                if alert is not None:
                    try:
                        await alert_once(conn, alert, f"llm_api_account:{e.status_code}",
                                         f"API ИИ отказывает ({e.status_code}): проверьте ключ и баланс. {e}",
                                         ACCOUNT_ALERT_TTL)
                    except Exception:
                        log.exception("алерт об ошибке API не отправлен")
                break
            if e.status_code == 429 or e.status_code >= 500:
                log.warning("задание %s: API %s, повтор в следующем цикле", job["id"], e.status_code)
                break
            else:
                log.warning("задание %s: ошибка API: %s", job["id"], e)
                await _retry(conn, job, f"API: {e}", alert)
        except anthropic.APIConnectionError as e:
            log.warning("задание %s: нет связи с API (%s), повтор в следующем цикле", job["id"], e)
        else:
            try:
                await apply_result(conn, job, message, alert=alert)
            except Exception as e:
                log.exception("задание %s: ответ не применён", job["id"])
                await _retry(conn, job, f"apply_result: {e!r}", alert)
        count += 1
    return count


def _account_text(text: str) -> bool:
    """Отказ из-за аккаунта, а не задания: баланс, оплата или лимит расходов workspace («You have reached your
    specified workspace API usage limits»)."""
    text = text.lower()
    return "credit balance" in text or "billing" in text or "usage limit" in text


def _account_problem(e: anthropic.APIStatusError) -> bool:
    """401/403 или 400 о балансе, оплате или лимите расходов — дело в аккаунте, а не в задании."""
    return e.status_code in (401, 403) or e.status_code == 400 and _account_text(str(e))


async def apply_result(conn: asyncpg.Connection, job: asyncpg.Record, message, *,
                       alert: Alert | None = None, batch: bool | None = None) -> bool:
    """Ответ Claude → обработчик шага, всё в одной транзакции. False — задание уже не активно: ответ только
    учтён в токенах и стоимости. `batch` — цена пакета (по умолчанию — по `mode` задания).

    `refusal` — ошибка с категорией из `stop_details`; `max_tokens` (с удвоением max_tokens),
    `schema_enforcement_failed`, невалидный JSON или упавший обработчик — повтор. Токены и стоимость копятся по всем
    попыткам."""
    batch = job["mode"] == "batch" if batch is None else batch
    problem = None
    async with conn.transaction():
        status = await conn.fetchval("SELECT status FROM llm_jobs WHERE id = $1 FOR UPDATE", job["id"])
        await _add_usage(conn, job, message, batch=batch)
        if status not in ACTIVE:
            return False
        await conn.execute("UPDATE llm_jobs SET response = $2::jsonb WHERE id = $1",
                           job["id"], json.dumps(message.model_dump(mode="json"), ensure_ascii=False))

        if message.stop_reason == "refusal":
            details = message.stop_details
            category = getattr(details, "category", None) if details else None
            problem = f"refusal: {category}"
            await _fail(conn, job, problem)
        elif message.stop_reason == "max_tokens":
            await conn.execute(
                "UPDATE llm_jobs SET request = jsonb_set(request, '{max_tokens}',"
                " to_jsonb(LEAST($2::int, (request->>'max_tokens')::int * 2))) WHERE id = $1",
                job["id"], MAX_TOKENS_CAP)
            await _retry(conn, job, "ответ обрезан (max_tokens)", None)
        elif message.stop_reason == "schema_enforcement_failed":
            # Opus 5.6 и Sonnet 5.6: ответ не совпал со схемой, но JSON в нём может читаться — обработчику не отдаём
            await _retry(conn, job, "ответ не совпал со схемой (schema_enforcement_failed)", None)
        else:
            data = _json_from(message)
            if data is None:
                await _retry(conn, job, "невалидный JSON в ответе", None)
            else:
                try:
                    async with conn.transaction():
                        await HANDLERS[job["kind"]](conn, job, data)
                        await transition(conn, "llm_jobs", job["id"], ACTIVE, "done", error=None,
                                         finished_at=datetime.now(timezone.utc))
                except RetrySync as e:   # обработчик откатан, повтор — обычным запросом
                    log.warning("задание %s: %s — повтор обычным запросом", job["id"], e)
                    await _retry(conn, job, str(e), None, sync=True)
                except Exception as e:   # обработчик откатан целиком, задание — в повтор
                    log.exception("задание %s: обработчик %s упал", job["id"], job["kind"])
                    await _retry(conn, job, f"обработчик: {e!r}", None)
    final = await conn.fetchrow("SELECT status, error FROM llm_jobs WHERE id = $1", job["id"])
    if final["status"] == "error":
        await _alert(conn, job, final["error"] or problem or "", alert)
    return True


async def _add_usage(conn: asyncpg.Connection, job: asyncpg.Record, message, *, batch: bool) -> None:
    """Токены и стоимость ответа — к заданию (updated_at сдвигается: по нему считается расход месяца)."""
    usage = message.usage.model_dump()
    cw = usage.get("cache_creation") or {}
    await conn.execute(
        "UPDATE llm_jobs SET updated_at = now(),"
        " input_tokens = coalesce(input_tokens, 0) + $2, output_tokens = coalesce(output_tokens, 0) + $3,"
        " cache_read_tokens = coalesce(cache_read_tokens, 0) + $4,"
        " cache_write_tokens = coalesce(cache_write_tokens, 0) + $5, cost_usd = coalesce(cost_usd, 0) + $6"
        " WHERE id = $1",
        job["id"], usage.get("input_tokens") or 0, usage.get("output_tokens") or 0,
        usage.get("cache_read_input_tokens") or 0,
        (cw.get("ephemeral_5m_input_tokens") or 0) + (cw.get("ephemeral_1h_input_tokens") or 0)
        if cw else usage.get("cache_creation_input_tokens") or 0,
        cost_usd(job["model"], usage, batch=batch))


def _json_from(message) -> dict | None:
    """JSON-объект из последнего текстового блока (с серверными инструментами перед ответом бывают реплики модели);
    None — блока нет или он не объект JSON."""
    text = next((b.text for b in reversed(message.content) if b.type == "text"), None)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _fail(conn: asyncpg.Connection, job: asyncpg.Record, error: str, **fields) -> bool:
    """Задание → `error` и хук `ON_ERROR[kind]` в той же транзакции. False — задание уже не активно."""
    async with conn.transaction():
        done = await transition(conn, "llm_jobs", job["id"], ACTIVE, "error", error=error, batch_id=None,
                                finished_at=datetime.now(timezone.utc), **fields)
        if done and (hook := ON_ERROR.get(job["kind"])):
            await hook(conn, job, error)
    return done


async def _retry(conn: asyncpg.Connection, job: asyncpg.Record, error: str, alert: Alert | None, *,
                 sync: bool = False) -> bool:
    """Повтор: снова `queued` (attempts+1; `sync` — обычным запросом); после MAX_ATTEMPTS — `error` (с хуком) и
    алерт."""
    attempts = await conn.fetchval("SELECT attempts FROM llm_jobs WHERE id = $1", job["id"]) + 1
    if attempts >= MAX_ATTEMPTS:
        done = await _fail(conn, job, error, attempts=attempts)
        if done:
            await _alert(conn, job, error, alert)
        return done
    return await transition(conn, "llm_jobs", job["id"], ACTIVE, "queued", attempts=attempts, error=error,
                            batch_id=None, **({"mode": "sync"} if sync else {}))


async def _alert(conn: asyncpg.Connection, job: asyncpg.Record, error: str, alert: Alert | None) -> None:
    if alert is None:
        return
    try:
        await alert_once(conn, alert, f"llm_job:{job['id']}",
                         f"Задание ИИ #{job['id']} ({job['kind']}, история {job['story_id']}) не выполнено: {error}",
                         timedelta(days=1))
    except Exception:
        log.exception("задание %s: алерт не отправлен", job["id"])


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


async def month_spend(conn: asyncpg.Connection, now: datetime) -> Decimal:
    """Расход за месяц по `updated_at` — времени последнего ответа (поздние оплаченные ответы тоже сдвигают его)."""
    start, end = _month_bounds(now)
    return await conn.fetchval(
        "SELECT coalesce(sum(cost_usd), 0) FROM llm_jobs WHERE updated_at >= $1 AND updated_at < $2", start, end)


async def budget_guard(conn: asyncpg.Connection, now: datetime, budget: Decimal, alert: Alert) -> bool:
    """False — месячный бюджет исчерпан, несрочные задания не отправлять. Алерты на 80% и 100% — по разу в месяц."""
    spent = await month_spend(conn, now)
    month = now.astimezone(timezone.utc).strftime("%Y-%m")
    if spent >= budget:
        await alert_quietly(conn, alert, f"budget100:{month}",
                            f"Бюджет ИИ исчерпан: ${spent:.2f} из ${budget}. Несрочные задания остановлены.",
                            timedelta(days=40), now)
        return False
    if spent >= budget * Decimal("0.8"):
        await alert_quietly(conn, alert, f"budget80:{month}",
                            f"Бюджет ИИ: потрачено ${spent:.2f} из ${budget} (≥ 80%).", timedelta(days=40), now)
    return True


IN_FLIGHT_RESERVE = Decimal("0.5")   # запас на отправленный пакет: его цена придёт позже, вместе с ответами
HOLD = timedelta(minutes=30)          # несрочное на стопе: срок отодвигается — после стопа задание уйдёт в Batch


@dataclass(frozen=True)
class HardCap:
    """Потолок расхода (тестовые дни): за сутки UTC — `daily`, за всё время с `since` — `total`;
    0 — без потолка. Жёсткий: достигнут (с запасом IN_FLIGHT_RESERVE) — ни одного нового запроса, и срочного тоже.
    Внутри суток несрочное останавливается раньше, на `daily - urgent_reserve`: остаток — запас для срочного (потолок
    останавливал срочное на полдня)."""
    daily: Decimal = Decimal(0)
    total: Decimal = Decimal(0)
    since: datetime | None = None
    urgent_reserve: Decimal = Decimal(0)

    @classmethod
    def from_env(cls, env: dict | None = None) -> "HardCap":
        """DAILY_BUDGET_USD, TEST_BUDGET_USD, TEST_BUDGET_SINCE (ISO, UTC) и DAILY_URGENT_RESERVE_USD из окружения."""
        env = env if env is not None else os.environ
        since = (env.get("TEST_BUDGET_SINCE") or "").strip()
        return cls(Decimal((env.get("DAILY_BUDGET_USD") or "").strip() or "0"),
                   Decimal((env.get("TEST_BUDGET_USD") or "").strip() or "0"),
                   datetime.fromisoformat(since.replace("Z", "+00:00")) if since else None,
                   Decimal((env.get("DAILY_URGENT_RESERVE_USD") or "").strip() or "0"))


async def spend_since(conn: asyncpg.Connection, since: datetime) -> Decimal:
    return await conn.fetchval("SELECT coalesce(sum(cost_usd), 0) FROM llm_jobs WHERE updated_at >= $1", since)


OPEN, URGENT_ONLY, STOP = "open", "urgent_only", "stop"   # состояние потолка


async def cap_state(conn: asyncpg.Connection, now: datetime, cap: HardCap, alert: Alert) -> str:
    """STOP — жёсткий потолок (сутки или тестовые дни) достигнут с запасом IN_FLIGHT_RESERVE: ни одного нового
    запроса к API, и срочного тоже (разбор уже отправленных пакетов идёт — они оплачены). URGENT_ONLY — достигнут
    потолок несрочного (`daily - urgent_reserve`): уходит только срочное. OPEN — можно всё. Алерты аварийные, раз в
    сутки на каждый потолок."""
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for name, limit, since in (("сутки", cap.daily, day), ("тестовые дни", cap.total, cap.since)):
        if not limit or since is None:
            continue
        spent = await spend_since(conn, since)
        if spent + IN_FLIGHT_RESERVE >= limit:
            await alert_quietly(conn, alert, f"hardcap:{name}:{day:%Y-%m-%d}",
                                f"Потолок расхода ИИ ({name}): ${spent:.2f} из ${limit}. Новые запросы остановлены, "
                                "и срочные тоже.", timedelta(days=1), now)
            return STOP
    if cap.daily and cap.urgent_reserve:
        spent = await spend_since(conn, day)
        if spent + IN_FLIGHT_RESERVE >= cap.daily - cap.urgent_reserve:
            await alert_quietly(conn, alert, f"hardcap:несрочное:{day:%Y-%m-%d}",
                                f"Потолок несрочного ИИ за сутки: ${spent:.2f} из ${cap.daily - cap.urgent_reserve} "
                                f"(${cap.daily} минус запас ${cap.urgent_reserve} для срочного). Несрочные задания "
                                "ждут 00:00 UTC и уйдут пакетом, срочные — идут.", timedelta(days=1), now)
            return URGENT_ONLY
    return OPEN


async def hold_queue(conn: asyncpg.Connection, now: datetime) -> int:
    """Несрочное на стопе (потолок, бюджет) не «протухает» в обычные запросы: пакетным заданиям, чей срок подошёл,
    срок отодвигается на HOLD. После стопа они уйдут пакетом за полцены, а не обычными запросами по полной.
    Сколько заданий отодвинуто."""
    held = await conn.fetch(
        "UPDATE llm_jobs SET deadline_at = $1 WHERE status = 'queued' AND mode = 'batch' AND NOT urgent"
        " AND deadline_at < $2 RETURNING id", now + SYNC_BEFORE_DEADLINE + HOLD, now + SYNC_BEFORE_DEADLINE)
    return len(held)
