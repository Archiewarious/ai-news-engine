"""Команды бота, которыми владелец управляет публикатором: /pause и /resume (аварийный выключатель), /sent и /resend
(разбор публикации `unknown`). Бот — вызовы обработчиков напрямую, публикатор — настоящий publish_due в dry_run."""
from types import SimpleNamespace

import pytest

from app.bot import handlers
from app.publish.runner import publish_due
from tests.db.test_moderation import Pool
from tests.db.test_runner import NOW, FakeSender, deps, make_pub, status, tid  # noqa: F401  (tid — фикстура)


class Msg:
    """Сообщение владельца: ответы бота копятся в answers."""

    def __init__(self):
        self.from_user = SimpleNamespace(id=1)
        self.answers: list[str] = []

    async def answer(self, text, **kw):
        self.answers.append(text)


def args(text: str | None) -> SimpleNamespace:
    return SimpleNamespace(args=text)


async def test_pause_stops_publisher_and_resume_returns(conn, tid):  # noqa: F811
    """/pause бота останавливает именно тот публикатор, что работает в worker."""
    pid, sender, pool = await make_pub(conn, tid), FakeSender(), Pool(conn)
    msg = Msg()
    await handlers.cmd_pause(msg, args(None), pool)
    assert msg.answers == ["Все публикации на паузе."]
    assert await publish_due(conn, deps(sender), NOW) == 0
    assert sender.calls == 0 and await status(conn, pid) == "planned"     # ждёт снятия паузы, не проваливается
    await handlers.cmd_resume(msg, args(None), pool)
    assert msg.answers[-1] == "Все публикации сняты с паузы."
    assert await publish_due(conn, deps(sender), NOW) == 1
    assert sender.calls == 1 and await status(conn, pid) == "sent"


@pytest.mark.parametrize("cmd, new", [("cmd_sent", "sent"), ("cmd_resend", "planned")])
async def test_sent_and_resend_change_only_unknown(conn, tid, cmd, new):  # noqa: F811
    """/sent и /resend разбирают только `unknown`; отправленную, запланированную или
    проваленную публикацию не трогают и отвечают «ничего не меняю»."""
    pool = Pool(conn)
    for old in ("sent", "planned", "failed"):
        pid = await make_pub(conn, tid, status=old)
        msg = Msg()
        await getattr(handlers, cmd)(msg, args(str(pid)), pool)
        assert await status(conn, pid) == old
        assert msg.answers == [f"Публикация {pid} не в статусе unknown — ничего не меняю."]
    pid = await make_pub(conn, tid, status="unknown")
    msg = Msg()
    await getattr(handlers, cmd)(msg, args(str(pid)), pool)
    assert await status(conn, pid) == new and "ничего не меняю" not in msg.answers[0]
