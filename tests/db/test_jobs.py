import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from anthropic.types import Message

from app.llm import jobs
from app.llm.jobs import apply_result, budget_guard, enqueue, month_spend, poll_batches, run_sync, submit_batch

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)
P = {"model": "claude-haiku-5-5", "max_tokens": 256, "messages": [{"role": "user", "content": "оцени"}]}


def ok_message(text: str, *, stop_reason: str = "end_turn", stop_details=None) -> Message:
    return Message.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop_reason, "stop_details": stop_details, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0,
                  "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}}})


def api_error(status: int) -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        "ошибка", response=httpx2.Response(status, request=httpx2.Request("POST", "https://x/v1/messages")), body=None)


class FakeAnthropic:
    """messages.create и messages.batches.create/retrieve/results на заранее заданных ответах."""

    def __init__(self):
        self.created: list[dict] = []          # обычные запросы
        self.batches: dict[str, dict] = {}     # id → {"requests", "results" | None}
        self.options: list[dict] = []          # аргументы with_options
        self.sync_reply = ok_message('{"score": 8}')
        self.sync_error: Exception | None = None
        self.batch_error: Exception | None = None
        self.on_create = None                  # побочный эффект обычного запроса (гонки)
        self.messages = SimpleNamespace(
            create=self._create,
            batches=SimpleNamespace(create=self._b_create, retrieve=self._b_retrieve, results=self._b_results))

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    async def _create(self, **params):
        self.created.append(params)
        if self.on_create:
            await self.on_create()
        if self.sync_error:
            raise self.sync_error
        return self.sync_reply

    async def _b_create(self, *, requests):
        if self.batch_error:
            raise self.batch_error
        bid = f"msgbatch_{len(self.batches) + 1}"
        self.batches[bid] = {"requests": requests, "results": None}
        return SimpleNamespace(id=bid, processing_status="in_progress")

    async def _b_retrieve(self, bid):
        return SimpleNamespace(id=bid, processing_status="ended" if self.batches[bid]["results"] is not None
                               else "in_progress")

    async def _b_results(self, bid):
        items = list(self.batches[bid]["results"].items())

        async def gen():
            for cid, res in reversed(items):   # порядок любой
                yield SimpleNamespace(custom_id=cid, result=res)
        return gen()

    def finish(self, bid: str, results: dict):
        """results: custom_id → Message (succeeded), строка с типом ('errored', 'expired', 'canceled')
        или готовый SimpleNamespace результата."""
        self.batches[bid]["results"] = {
            cid: (SimpleNamespace(type="succeeded", message=r) if isinstance(r, Message)
                  else SimpleNamespace(type=r) if isinstance(r, str) else r)
            for cid, r in results.items()}


@pytest.fixture
def fake_client():
    return FakeAnthropic()


@pytest.fixture(autouse=True)
def handler_calls(monkeypatch):
    calls = []

    async def handler(conn, job, data):
        calls.append((job["id"], data))
    monkeypatch.setitem(jobs.HANDLERS, "filter", handler)
    return calls


async def job_row(conn, jid):
    return await conn.fetchrow("select * from llm_jobs where id=$1", jid)


async def test_enqueue_stores_request(conn, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["model"] == "claude-haiku-5-5" and json.loads(row["request"]) == P


async def test_batch_result_applied_once(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    assert bid and fake_client.batches[bid]["requests"] == [{"custom_id": str(jid), "params": P}]
    row = await job_row(conn, jid)
    assert row["status"] == "submitted" and row["batch_id"] == bid
    assert await poll_batches(conn, fake_client) == 0          # пакет ещё идёт
    fake_client.finish(bid, {str(jid): ok_message('{"score": 8, "why": "x"}')})
    assert await poll_batches(conn, fake_client) == 1 and await poll_batches(conn, fake_client) == 0
    assert handler_calls == [(jid, {"score": 8, "why": "x"})]
    row = await job_row(conn, jid)
    assert row["status"] == "done" and row["input_tokens"] == 1000 and row["output_tokens"] == 100
    assert row["cost_usd"] == Decimal("0.00008")               # (1000×0.10 + 100×0.50)/1e6 × 0.5 = 0.000075
    assert row["finished_at"] is not None


async def test_submit_batch_nothing_queued(conn, fake_client):
    assert await submit_batch(conn, fake_client, NOW) is None and fake_client.batches == {}


async def test_sync_job_runs_immediately(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync",
                        deadline_at=NOW + H, urgent=True)
    assert await submit_batch(conn, fake_client, NOW) is None   # sync в пакет не идёт
    assert await run_sync(conn, fake_client, NOW) == 1
    assert fake_client.created == [P] and handler_calls == [(jid, {"score": 8})]
    row = await job_row(conn, jid)
    assert row["status"] == "done" and row["cost_usd"] == Decimal("0.00015")   # полная цена


async def test_deadline_escalates_to_sync_and_late_batch_ignored(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch",
                        deadline_at=NOW + timedelta(minutes=40))
    bid = await submit_batch(conn, fake_client, NOW)
    assert await run_sync(conn, fake_client, NOW) == 0                         # до срока далеко
    assert await run_sync(conn, fake_client, NOW + timedelta(minutes=30)) == 1   # осталось 10 минут
    assert len(fake_client.created) == 1 and len(handler_calls) == 1
    fake_client.finish(bid, {str(jid): ok_message('{"score": 9}')})
    assert await poll_batches(conn, fake_client) == 0
    row = await job_row(conn, jid)
    assert len(handler_calls) == 1 and row["status"] == "done"
    # поздний ответ пакета оплачен: 0.00015 (sync) + 0.00008 (batch), токены — за оба ответа
    assert row["cost_usd"] == Decimal("0.00023") and row["input_tokens"] == 2000
    assert await month_spend(conn, datetime.now(timezone.utc)) == Decimal("0.00023")
    assert await poll_batches(conn, fake_client) == 0 and (await job_row(conn, jid))["cost_usd"] == Decimal("0.00023")


async def test_near_deadline_job_not_sent_to_batch(conn, fake_client, story_id):
    await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch",
                  deadline_at=NOW + timedelta(minutes=10))
    assert await submit_batch(conn, fake_client, NOW) is None


@pytest.mark.parametrize("message", [ok_message('{"score": 8', stop_reason="max_tokens"),
                                     ok_message('{"score": 8')])
async def test_truncated_output_is_retried(conn, fake_client, story_id, handler_calls, message):   # 
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {str(jid): message})
    assert await poll_batches(conn, fake_client) == 1
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["attempts"] == 1 and row["batch_id"] is None and row["error"]
    assert row["cost_usd"] > 0                                   # неудачная попытка тоже оплачена
    assert handler_calls == []
    assert await conn.fetchval("select status from stories where id=$1", story_id) == "collected"


async def test_errored_three_times_is_error_with_alert(conn, fake_client, story_id, handler_calls, monkeypatch):
    sent, hooked = [], []

    async def alert(text):
        sent.append(text)

    async def hook(conn, job, reason):
        hooked.append(reason)
    monkeypatch.setitem(jobs.ON_ERROR, "filter", hook)
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    for _ in range(3):
        bid = await submit_batch(conn, fake_client, NOW)
        fake_client.finish(bid, {str(jid): "errored"})
        assert await poll_batches(conn, fake_client, alert=alert) == 1
    row = await job_row(conn, jid)
    assert row["status"] == "error" and row["attempts"] == 3 and len(sent) == 1 and str(jid) in sent[0]
    assert hooked == ["пакет: errored"]                            # исчерпание попыток — тоже через хук


async def test_missing_result_in_ended_batch_is_retried(conn, fake_client, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {})
    await poll_batches(conn, fake_client)
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["attempts"] == 1


async def test_refusal_marks_error(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    fake_client.sync_reply = ok_message("", stop_reason="refusal",
                                        stop_details={"type": "refusal", "category": "frontier_llm",
                                                      "explanation": "x"})
    sent = []

    async def alert(text):
        sent.append(text)
    assert await run_sync(conn, fake_client, NOW, alert=alert) == 1
    row = await job_row(conn, jid)
    assert row["status"] == "error" and "frontier_llm" in row["error"] and handler_calls == [] and sent


def schema_failed(text: str) -> Message:
    """Ответ Opus 5.6 и Sonnet 5.6, который так и не совпал со схемой: 200 и свой stop_reason (SDK 2.3.0 его не знает
    и пропускает без проверки, как здесь model_copy)."""
    return ok_message(text).model_copy(update={"stop_reason": "schema_enforcement_failed"})


async def test_schema_enforcement_failed_is_retried_without_handler(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    fake_client.sync_reply = schema_failed('{"score": 8}')   # JSON читается, но схеме не обязан
    assert await run_sync(conn, fake_client, NOW) == 1
    row = await job_row(conn, jid)
    assert handler_calls == []
    assert row["status"] == "queued" and row["attempts"] == 1 and "schema_enforcement_failed" in row["error"]
    assert row["input_tokens"] == 1000                     # ответ оплачен — учтён


async def test_schema_enforcement_failed_in_batch(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {str(jid): schema_failed('{"score": 8')})
    await poll_batches(conn, fake_client)
    row = await job_row(conn, jid)
    assert handler_calls == [] and row["status"] == "queued" and row["attempts"] == 1
    assert "schema_enforcement_failed" in row["error"]


async def test_handler_failure_rolls_back_and_retries(conn, fake_client, story_id, monkeypatch):
    async def broken(conn, job, data):
        await conn.execute("update stories set title = 'испорчено' where id=$1", job["story_id"])
        raise RuntimeError("сломался")
    monkeypatch.setitem(jobs.HANDLERS, "filter", broken)
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await run_sync(conn, fake_client, NOW)
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["attempts"] == 1 and "сломался" in row["error"]
    assert await conn.fetchval("select title from stories where id=$1", story_id) == "История"


async def test_budget_blocks_non_urgent(conn, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await conn.execute("update llm_jobs set cost_usd = 40, updated_at = $2 where id = $1", jid, NOW)
    sent = []

    async def alert(text):
        sent.append(text)
    assert await month_spend(conn, NOW) == Decimal("40")
    assert await budget_guard(conn, NOW, Decimal("40"), alert) is False
    assert await budget_guard(conn, NOW, Decimal("40"), alert) is False
    assert len(sent) == 1                                          # алерт 100% — один раз
    assert await budget_guard(conn, NOW, Decimal("45"), alert) is True   # 89%: алерт 80% — тоже один
    assert len(sent) == 2
    assert await budget_guard(conn, NOW, Decimal("100"), alert) is True and len(sent) == 2
    assert await month_spend(conn, NOW + timedelta(days=10)) == 0  # новый месяц


REFUSAL = {"type": "refusal", "category": "cyber", "explanation": "x"}


async def test_error_runs_hook_and_blocks_same_kind(conn, fake_client, story_id, monkeypatch):
    seen = []

    async def hook(conn, job, reason):
        await conn.execute("update stories set title = 'сломано' where id=$1", job["story_id"])
        seen.append((job["id"], reason))
    monkeypatch.setitem(jobs.ON_ERROR, "filter", hook)
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    fake_client.sync_reply = ok_message("", stop_reason="refusal", stop_details=REFUSAL)
    await run_sync(conn, fake_client, NOW)
    assert seen == [(jid, "refusal: cyber")]
    assert await conn.fetchval("select title from stories where id=$1", story_id) == "сломано"
    # тот же вид для той же истории и языка не ставится; другой язык — можно
    assert await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync",
                         deadline_at=NOW + H) is None
    assert await enqueue(conn, "filter", story_id=story_id, lang="en", params=P, mode="sync",
                         deadline_at=NOW + H) is not None


async def test_urgent_only_sends_only_urgent(conn, fake_client, story_id):
    plain = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    urgent = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch",
                           deadline_at=NOW + H, urgent=True)
    await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW, urgent_only=True)
    assert [r["custom_id"] for r in fake_client.batches[bid]["requests"]] == [str(urgent)]
    assert await run_sync(conn, fake_client, NOW, urgent_only=True) == 0 and fake_client.created == []
    assert (await job_row(conn, plain))["status"] == "queued"


@pytest.mark.parametrize("kind,params", [("unknown", P), ("filter", {**P, "model": "claude-x-1"}),
                                         ("filter", {**P, "temperature": 0}), ("filter", {**P, "top_k": 5})])
async def test_enqueue_rejects_bad_params(conn, story_id, kind, params):
    with pytest.raises(ValueError):
        await enqueue(conn, kind, story_id=story_id, lang=None, params=params, mode="sync", deadline_at=NOW + H)


async def test_apply_result_crash_is_retried(conn, fake_client, story_id, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("бум")
    monkeypatch.setattr(jobs, "apply_result", boom)
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    assert await run_sync(conn, fake_client, NOW) == 1
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["attempts"] == 1 and "бум" in row["error"]


async def test_submit_batch_without_sdk_retries_rolls_back(conn, fake_client, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    fake_client.batch_error = api_error(500)
    with pytest.raises(anthropic.APIStatusError):
        await submit_batch(conn, fake_client, NOW)
    assert fake_client.options == [{"max_retries": 0}]
    row = await job_row(conn, jid)
    assert row["status"] == "queued" and row["batch_id"] is None
    fake_client.batch_error = None
    bid = await submit_batch(conn, fake_client, NOW)
    assert (await job_row(conn, jid))["batch_id"] == bid


async def test_run_sync_skips_job_finished_meanwhile(conn, fake_client, story_id):
    await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    other = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)

    async def finish_other():   # второе задание тем временем завершил другой исполнитель
        await conn.execute("update llm_jobs set status = 'done' where id = $1", other)
    fake_client.on_create = finish_other
    assert await run_sync(conn, fake_client, NOW) == 1 and len(fake_client.created) == 1
    assert (await job_row(conn, other))["mode"] == "sync" and (await job_row(conn, other))["status"] == "done"


async def test_max_tokens_retry_doubles_up_to_cap(conn, fake_client, story_id):
    small = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    big = await enqueue(conn, "filter", story_id=story_id, lang=None, params={**P, "max_tokens": 10_000},
                        mode="sync", deadline_at=NOW + H)
    fake_client.sync_reply = ok_message('{"score', stop_reason="max_tokens")
    assert await run_sync(conn, fake_client, NOW) == 2
    assert json.loads((await job_row(conn, small))["request"])["max_tokens"] == 512
    assert json.loads((await job_row(conn, big))["request"])["max_tokens"] == 16_000


async def test_batch_error_text_saved(conn, fake_client, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {str(jid): SimpleNamespace(type="errored", error="overloaded_error: перегрузка")})
    await poll_batches(conn, fake_client)
    assert "overloaded_error" in (await job_row(conn, jid))["error"]


async def test_batch_usage_limit_waits_without_attempt(conn, fake_client, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {str(jid): SimpleNamespace(
        type="errored", error="invalid_request_error: You have reached your specified workspace API usage limits")})
    await poll_batches(conn, fake_client)
    row = await job_row(conn, jid)
    assert (row["status"], row["attempts"], row["batch_id"]) == ("queued", 0, None)


async def test_alert_failure_is_logged_not_raised(conn, fake_client, story_id, caplog):
    async def alert(text):
        raise RuntimeError("telegram недоступен")
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    fake_client.sync_reply = ok_message("", stop_reason="refusal", stop_details=REFUSAL)
    assert await run_sync(conn, fake_client, NOW, alert=alert) == 1
    assert (await job_row(conn, jid))["status"] == "error" and "алерт не отправлен" in caplog.text


async def test_poll_survives_broken_batch_and_repoll_no_double_usage(conn, fake_client, story_id, handler_calls):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="batch", deadline_at=NOW + H)
    bid = await submit_batch(conn, fake_client, NOW)
    fake_client.finish(bid, {str(jid): ok_message('{"score": 8}')})
    await conn.execute("update settings set value = '[\"msgbatch_gone\"]'::jsonb || value where key = $1",
                       jobs.OPEN_BATCHES)                     # retrieve этого пакета падает
    assert await poll_batches(conn, fake_client) == 1
    cost = (await job_row(conn, jid))["cost_usd"]
    await conn.execute("update settings set value = value || $2::jsonb where key = $1",
                       jobs.OPEN_BATCHES, json.dumps([bid]))   # повторный разбор того же пакета
    await poll_batches(conn, fake_client)
    row = await job_row(conn, jid)
    assert row["status"] == "done" and row["cost_usd"] == cost and len(handler_calls) == 1


def billing_error() -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        "Your credit balance is too low to access the Anthropic API",
        response=httpx2.Response(400, request=httpx2.Request("POST", "https://x/v1/messages")), body=None)


def usage_limit_error() -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        "You have reached your specified workspace API usage limits. You will regain access on 2026-11-01",
        response=httpx2.Response(400, request=httpx2.Request("POST", "https://x/v1/messages")), body=None)


@pytest.mark.parametrize("make", [billing_error, usage_limit_error, lambda: api_error(401), lambda: api_error(403),
                                  lambda: api_error(429), lambda: api_error(529)])
async def test_sync_account_and_overload_errors_stop_cycle(conn, fake_client, story_id, make):
    ids = [await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
           for _ in range(2)]
    fake_client.sync_error = make()
    sent = []

    async def alert(text):
        sent.append(text)
    for _ in range(2):
        await run_sync(conn, fake_client, NOW, alert=alert)
    assert len(fake_client.created) == 2                       # по одному запросу за цикл
    assert [(await job_row(conn, j))["attempts"] for j in ids] == [0, 0]
    assert len(sent) == (0 if fake_client.sync_error.status_code in (429, 529) else 1)   # алерт — один раз


async def test_month_spend_by_updated_at(conn, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await conn.execute("update llm_jobs set cost_usd = 1, created_at = $2, updated_at = $3 where id = $1",
                       jid, NOW - timedelta(days=40), NOW)
    assert await month_spend(conn, NOW) == Decimal("1")


async def test_sync_transient_errors_keep_attempts(conn, fake_client, story_id):
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    for status in (429, 529, 503):
        fake_client.sync_error = api_error(status)
        await run_sync(conn, fake_client, NOW)
        row = await job_row(conn, jid)
        assert row["status"] == "queued" and row["attempts"] == 0, status
    fake_client.sync_error = api_error(400)
    await run_sync(conn, fake_client, NOW)
    assert (await job_row(conn, jid))["attempts"] == 1


async def test_hard_cap_daily_and_total(conn, story_id):
    """Жёсткий потолок тестовых дней: за сутки UTC и с начала теста, с запасом на отправленный пакет."""
    from app.llm.jobs import OPEN, STOP, HardCap, cap_state
    sent = []

    async def alert(text):
        sent.append(text)
    jid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await conn.execute("update llm_jobs set cost_usd = 2.4, updated_at = $2 where id = $1", jid, NOW)
    day = HardCap(Decimal("3"))
    assert await cap_state(conn, NOW, day, alert) == OPEN                     # 2.4 + 0.5 запаса < 3
    await conn.execute("update llm_jobs set cost_usd = 2.6, updated_at = $2 where id = $1", jid, NOW)
    assert await cap_state(conn, NOW, day, alert) == await cap_state(conn, NOW, day, alert) == STOP
    assert len(sent) == 1 and "сутки" in sent[0]                              # алерт — раз в сутки
    assert await cap_state(conn, NOW + timedelta(days=1), day, alert) == OPEN   # новые сутки — заново
    total = HardCap(Decimal("0"), Decimal("3"), NOW - timedelta(days=2))
    assert await cap_state(conn, NOW + timedelta(days=1), total, alert) == STOP   # за тест — с начала теста
    assert HardCap.from_env({"DAILY_BUDGET_USD": "3", "TEST_BUDGET_USD": "10", "DAILY_URGENT_RESERVE_USD": "0.75",
                             "TEST_BUDGET_SINCE": "2026-10-29T01:00Z"}) == HardCap(
        Decimal("3"), Decimal("10"), datetime(2026, 10, 29, 1, tzinfo=timezone.utc), Decimal("0.75"))
    assert HardCap.from_env({}) == HardCap()


async def test_daily_cap_keeps_reserve_for_urgent_and_holds_queue(conn, story_id):
    """Потолок не должен останавливать срочное, а хвост после полуночи — уходить обычными запросами по
    полной цене. Несрочное останавливается на $3 −
    запас $0.75, срочное идёт до прежнего жёсткого потолка, а пакетные несрочные задания ждут, не уходя в sync."""
    from app.alerts import is_emergency
    from app.llm.jobs import OPEN, STOP, URGENT_ONLY, HardCap, cap_state, hold_queue
    keys = []

    async def alert(text):
        keys.append(text)
    cap = HardCap(Decimal("3"), urgent_reserve=Decimal("0.75"))
    paid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await conn.execute("update llm_jobs set cost_usd = 1.70, status = 'done', updated_at = $2 where id = $1", paid, NOW)
    assert await cap_state(conn, NOW, cap, alert) == OPEN                      # 1.70 + 0.5 < 2.25
    await conn.execute("update llm_jobs set cost_usd = 1.80 where id = $1", paid)
    assert await cap_state(conn, NOW, cap, alert) == URGENT_ONLY               # 1.80 + 0.5 ≥ 3 − 0.75
    assert len(keys) == 1 and "запас $0.75 для срочного" in keys[0]
    assert is_emergency("hardcap:несрочное:2026-10-26")

    late = await enqueue(conn, "filter", story_id=story_id, lang="uk", params=P, mode="batch",
                         deadline_at=NOW + timedelta(minutes=5))
    urgent = await enqueue(conn, "filter", story_id=story_id, lang="en", params=P, mode="batch",
                           deadline_at=NOW + timedelta(minutes=5), urgent=True)
    assert await hold_queue(conn, NOW) == 1
    assert (await job_row(conn, late))["deadline_at"] == NOW + timedelta(minutes=45)   # уйдёт пакетом после стопа
    assert (await job_row(conn, urgent))["deadline_at"] == NOW + timedelta(minutes=5)   # срочное — как было

    await conn.execute("update llm_jobs set cost_usd = 2.50 where id = $1", paid)
    assert await cap_state(conn, NOW, cap, alert) == STOP                      # жёсткий потолок не ослаб


async def test_worker_sends_only_urgent_under_cap(conn, fake_client, story_id):
    """Воркер на потолке несрочного: обычным запросом уходит только срочное, несрочное с подошедшим сроком ждёт."""
    from app import worker
    from app.http import Fetcher
    from app.llm.jobs import HardCap
    from tests.db.test_stuck import Pool
    paid = await enqueue(conn, "filter", story_id=story_id, lang=None, params=P, mode="sync", deadline_at=NOW + H)
    await conn.execute("update llm_jobs set cost_usd = 2.0, status = 'done', updated_at = $2 where id = $1", paid, NOW)
    plain = await enqueue(conn, "filter", story_id=story_id, lang="uk", params=P, mode="batch",
                          deadline_at=NOW + timedelta(minutes=5))
    urgent = await enqueue(conn, "filter", story_id=story_id, lang="en", params=P, mode="sync", deadline_at=NOW + H,
                           urgent=True)
    sent = []

    async def alert(text):
        sent.append(text)
    w = worker.Worker(Pool(conn), Fetcher(None, {}), None, fake_client, send=alert,
                      cap=HardCap(Decimal("3"), urgent_reserve=Decimal("0.75")))
    await w.run_sync(NOW)
    assert len(fake_client.created) == 1 and (await job_row(conn, urgent))["response"] is not None   # ушло срочное
    row = await job_row(conn, plain)
    assert row["status"] == "queued" and row["mode"] == "batch" and row["deadline_at"] > NOW + timedelta(minutes=15)
    assert any("Потолок несрочного" in x for x in sent)

