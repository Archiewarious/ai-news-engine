import asyncio
import inspect
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import worker
from app.http import Fetcher
from app.llm.pause import PAUSED_REPLY, ai_paused
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic


class FakePool:
    def acquire(self):
        pool = self

        class Ctx:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc):
                return False
        return Ctx()


def test_topic_with_collectors_off_is_not_polled(tmp_path, monkeypatch):
    shutil.copy(DEFAULTS, tmp_path / "_defaults.yaml")
    write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  collectors: {enabled: false}\n", 1))
    synced = []

    async def sync(conn, p):
        synced.append(p.slug)
        return 1

    async def deactivate(conn, slugs):
        return 0

    monkeypatch.setattr(worker, "sync_passport", sync)
    monkeypatch.setattr(worker, "deactivate_missing_topics", deactivate)
    w = worker.Worker(FakePool(), Fetcher(None, {}), tmp_path)
    asyncio.run(w.sync_passports(datetime.now(timezone.utc)))
    assert synced == ["demo"] and w.policies == {}       # паспорт синхронизирован, опроса нет
    (tmp_path / "demo" / "passport.yaml").write_text(DEMO_YAML, encoding="utf-8")
    asyncio.run(w.sync_passports(datetime.now(timezone.utc)))
    assert list(w.policies) == [1]                       # модуль включён — опрос есть


def test_failing_task_does_not_stop_others():
    calls = {"bad": 0, "good": 0}

    async def bad(now):
        calls["bad"] += 1
        raise RuntimeError("boom")

    async def good(now):
        calls["good"] += 1

    async def run():
        tasks = [asyncio.create_task(worker.every("bad", 0.01, bad)),
                 asyncio.create_task(worker.every("good", 0.01, good))]
        await asyncio.sleep(0.1)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert calls["bad"] >= 2 and calls["good"] >= 2      # упавшая задача повторяется, соседняя работает


def test_telegram_alert_retries_network_error(monkeypatch):
    import httpx

    async def no_sleep(_):
        return None

    monkeypatch.setattr(worker.asyncio, "sleep", no_sleep)
    calls = []

    class Client:
        async def post(self, url, **kw):
            calls.append(1)
            if len(calls) < 3:
                raise httpx.ConnectError("x")
            return httpx.Response(200, json={"ok": True})

    asyncio.run(worker.telegram_sender(Client(), "t", 1)("алерт"))
    assert len(calls) == 3


def test_telegram_alert_that_failed_raises(monkeypatch):
    """Алерт не ушёл и после повторов — исключение: `alert_once` не поставит метку «отправлено» и повторит
    (аварийный алерт терялся и 6 часов считался отправленным)."""
    import httpx

    async def no_sleep(_):
        return None

    monkeypatch.setattr(worker.asyncio, "sleep", no_sleep)

    class Client:
        async def post(self, url, **kw):
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})

    with pytest.raises(worker.AlertNotSent, match="chat not found"):
        asyncio.run(worker.telegram_sender(Client(), "t", 1)("алерт"))


class ModuleOff:
    """Паспорт-заглушка: все модули выключены, спрошенные имена запоминаются."""
    def __init__(self):
        self.asked = []

    def enabled(self, name):
        self.asked.append(name)
        return False


def test_ai_pause_flag():
    assert ai_paused({"AI_PAUSED": "1"}) and ai_paused({"AI_PAUSED": " true "})
    assert not ai_paused({"AI_PAUSED": "0"}) and not ai_paused({})


class Boom:
    """Клиент API: любое обращение — провал теста."""
    def __getattr__(self, name):
        raise AssertionError(f"при паузе ИИ тронут клиент API: {name}")


def test_ai_pause_no_api_call_from_any_step(monkeypatch):
    """AI_PAUSED=1: ни один шаг не ставит задание и не трогает клиент API; сбор, склейка, публикация идут."""
    monkeypatch.setenv("AI_PAUSED", "1")
    ai, run = [], []

    async def fake_ai(*a, **kw):
        ai.append(a)
        return True

    async def fake_run(*a, **kw):
        run.append(a)
        return 0

    for name in ("enqueue_selection", "enqueue_chief", "enqueue_edits", "budget_guard"):
        monkeypatch.setattr(worker, name, fake_ai)
    for name in ("poll_due_sources", "recover_sending", "publish_due", "finish_stories"):
        monkeypatch.setattr(worker, name, fake_run)
    now = datetime.now(timezone.utc)
    w = worker.Worker(FakePool(), Fetcher(None, {}), None, Boom(), publish=SimpleNamespace(mode="dry_run"))
    w.topics = {1: ModuleOff()}
    w.policies = {1: object()}
    for step in ("select", "chief", "edits", "submit_batch", "poll_batches", "run_sync"):
        asyncio.run(getattr(w, step)(now))
    assert ai == [] and w.topics[1].asked == []          # паспорт даже не спрашивают: шаг не запускается
    for step in ("poll_sources", "publish"):
        asyncio.run(getattr(w, step)(now))
    assert len(run) == 4                                   # опрос, зависшие sending, публикатор, закрытие историй


def test_ai_on_steps_run(monkeypatch):
    """Без паузы шаги ИИ работают: паспорт спрашивают."""
    w = worker.Worker(FakePool(), Fetcher(None, {}), None)
    w.topics = {1: ModuleOff()}
    now = datetime.now(timezone.utc)
    for step in ("select", "chief"):
        asyncio.run(getattr(w, step)(now))
    assert w.topics[1].asked == ["select", "chief"]


def test_llm_entry_points_are_closed_on_pause(monkeypatch):
    """Три входа в API (пакет, разбор пакета, обычный запрос) при паузе возвращаются, не тронув ни клиент, ни базу."""
    from app.llm.jobs import poll_batches, run_sync, submit_batch
    monkeypatch.setenv("AI_PAUSED", "1")
    now = datetime.now(timezone.utc)
    assert asyncio.run(submit_batch(None, Boom(), now)) is None
    assert asyncio.run(poll_batches(None, Boom())) == 0
    assert asyncio.run(run_sync(None, Boom(), now)) == 0


def test_edit_button_on_pause_answers_one_line(monkeypatch):
    """«Исправить» при паузе: ответ «ИИ выключен» одной строкой, ожидание правки не включается."""
    from app.bot import handlers
    monkeypatch.setenv("AI_PAUSED", "1")
    said = []

    async def answer(text, show_alert=False):
        said.append((text, show_alert))

    cb = SimpleNamespace(answer=answer, data="ed:1:ru")
    asyncio.run(handlers.cb_edit(cb, pool=Boom(), bot=Boom(), cfg=Boom()))
    assert said == [(PAUSED_REPLY, True)] and "выключен" in PAUSED_REPLY
    assert asyncio.run(handlers.instruct(Boom(), None, 1, "ru", "текст", datetime.now(timezone.utc))) == PAUSED_REPLY


ROOT = Path(__file__).resolve().parents[2]
STEPS = ("filter", "chief", "edit", "report", "factcheck", "read")   # виды заданий ИИ конвейера


def test_fresh_worker_process_registers_every_step():
    """Обработчики заданий и проверка поста регистрируются побочным эффектом импорта. Тесты
    сами импортируют app.pipeline.check, поэтому смотрим свежий процесс: только `import app.worker`."""
    code = ("import json, app.worker\nfrom app.llm.jobs import HANDLERS, ON_ERROR\nfrom app.pipeline import edit\n"
            "print(json.dumps({'hook': edit.CHECK_HOOK is not None, 'handlers': sorted(HANDLERS)}))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["hook"], "worker не регистрирует проверку поста (edit.CHECK_HOOK): посты застрянут в written"
    assert set(STEPS) <= set(got["handlers"]), f"нет обработчиков: {sorted(set(STEPS) - set(got['handlers']))}"


def worker_steps() -> set[str]:
    """Периодические шаги Worker: открытые async-методы, кроме разового recover_sending при старте."""
    return {name for name, fn in vars(worker.Worker).items()
            if not name.startswith("_") and inspect.iscoroutinefunction(fn)} - {"recover_sending"}


def test_tasks_cover_every_worker_step():
    """Забытый цикл (например, publish) молча останавливает шаг — TASKS = все шаги Worker."""
    names = [name for name, _ in worker.TASKS]
    assert len(names) == len(set(names)) == 13
    assert set(names) == worker_steps()
    assert all(interval > 0 for _, interval in worker.TASKS)


def test_main_starts_every_task(monkeypatch):
    """main() запускает каждый цикл из TASKS методом Worker с тем же именем и интервалом."""
    started = []

    async def every(name, interval, fn):
        started.append((name, interval, fn.__func__))

    async def nothing(self, now):
        pass

    async def pool(dsn):
        return FakePool()

    monkeypatch.setattr(worker.alerts, "digest_mode", False)   # main() включает его глобально — вернуть после теста
    monkeypatch.setattr(worker, "every", every)
    monkeypatch.setattr(worker, "create_pool", pool)
    monkeypatch.setattr(worker.Worker, "recover_sending", nothing)
    monkeypatch.setattr(worker.Worker, "sync_passports", nothing)
    monkeypatch.setenv("DATABASE_URL", "postgresql://x@127.0.0.1/none_test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    asyncio.run(worker.main())
    assert [(name, interval) for name, interval, _ in started] == list(worker.TASKS)
    assert {name for name, _, _ in started} == worker_steps()
    assert all(fn is getattr(worker.Worker, name) for name, _, fn in started)
