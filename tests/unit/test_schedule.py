"""Расписание по часовым поясам: Киев — слоты 09:00 и 19:00, тихие 23:00–08:00, лимиты 5/2/2."""
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from app.schedule import ChannelPlan, Planned, plan_now, plan_one

KYIV_TZ, MADRID_TZ = ZoneInfo("Europe/Kyiv"), ZoneInfo("Europe/Madrid")
KYIV = ChannelPlan(KYIV_TZ, [time(9), time(19)], time(23), time(8), 5, 2, 2)
MADRID = ChannelPlan(MADRID_TZ, [time(17), time(21)], time(0), time(9), 5, 2, 2)
FAR = datetime(2030, 1, 1, tzinfo=UTC)


def kyiv(*a) -> datetime:
    return datetime(*a, tzinfo=KYIV_TZ)


def madrid(*a) -> datetime:
    return datetime(*a, tzinfo=MADRID_TZ)


def test_morning_slot():        assert plan_one(KYIV, [], kyiv(2026, 11, 2, 7, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 9, 0), True)
def test_next_slot_same_day():  assert plan_one(KYIV, [], kyiv(2026, 11, 2, 10, 0), FAR, False).at == kyiv(2026, 11, 2, 19, 0)
def test_silent_today_before_tomorrow_slot():
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 10, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 10, 10), False)
def test_tomorrow_slot_when_silent_quota_used():
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True), Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 13, 0), FAR, False) == Planned(kyiv(2026, 11, 3, 9, 0), True)
def test_silent_keeps_away_from_slots():   # 18:30 — ближе 60 минут к слоту 19:00
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 18, 20), FAR, False).at == kyiv(2026, 11, 2, 20, 0)
def test_urgent_waits_for_quiet_end():
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 2, 0), FAR, True) == Planned(kyiv(2026, 11, 2, 8, 0), True, True)
def test_urgent_ignores_daily_cap():
    full = [Planned(kyiv(2026, 11, 2, h, 0), h in (9, 19)) for h in (9, 11, 14, 19, 21)]
    assert plan_one(KYIV, full, kyiv(2026, 11, 2, 22, 0), FAR, True).at == kyiv(2026, 11, 2, 22, 0)
def test_expires_when_no_room_before_fresh_until():
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True), Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 13, 0), kyiv(2026, 11, 2, 20, 0), False) is None
def test_dst_switch_kyiv():     # 28.03.2027 (последнее воскресенье марта) Киев переходит на UTC+3
    assert plan_one(KYIV, [], kyiv(2027, 3, 28, 7, 0), FAR, False).at == datetime(2027, 3, 28, 6, 0, tzinfo=UTC)
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 7, 0), FAR, False).at == datetime(2026, 11, 2, 7, 0, tzinfo=UTC)
def test_madrid_slots():        assert plan_one(MADRID, [], madrid(2026, 11, 2, 12, 0), FAR, False).at == madrid(2026, 11, 2, 17, 0)


def test_planned_at_is_utc():
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 7, 0), FAR, False).at.tzinfo == UTC


def test_urgent_after_fresh_until_expires():
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 2, 0), kyiv(2026, 11, 2, 7, 0), True) is None


def test_urgent_does_not_spend_loud_quota():   # срочное со звуком идёт сверх 2 уведомлений дня
    taken = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True, True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 11, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 19, 0), True)


def test_loud_quota_blocks_free_slot():      # слот 19:00 свободен, но звук дня потрачен двумя обычными
    taken = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 11, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 11, 10), False)


def test_without_slots_goes_now_within_limits():   # модуль schedule выключен
    assert plan_now(KYIV, [], kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 0), True)
    loud2 = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True)]
    assert plan_now(KYIV, loud2, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 0), False)
    full = [Planned(kyiv(2026, 11, 2, h, 0), h < 11) for h in (9, 10, 11, 12, 13)]
    assert plan_now(KYIV, full, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 3, 8, 0), True)   # после тихих
    assert plan_now(KYIV, [], kyiv(2026, 11, 2, 23, 30), FAR) == Planned(kyiv(2026, 11, 3, 8, 0), True)
    assert plan_now(KYIV, full, kyiv(2026, 11, 2, 14, 0), kyiv(2026, 11, 2, 20, 0)) is None


def test_silent_keeps_away_from_planned():   # тихий не ближе 30 минут к публикациям дня
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True), Planned(kyiv(2026, 11, 2, 10, 10), False)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 10, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 10, 40), False)
    taken = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True),
             Planned(kyiv(2026, 11, 2, 10, 5), True, True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 10, 0), FAR, False).at == kyiv(2026, 11, 2, 10, 40)


def test_without_slots_respects_silent_limit():   # звук 2 и тихие 2 исчерпаны → следующие сутки после тихих
    used = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True),
            Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False)]
    assert plan_now(KYIV, used, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 3, 8, 0), True)


def test_without_slots_spaced_from_planned():     # не в ту же минуту и не ближе 30 минут
    taken = [Planned(kyiv(2026, 11, 2, 14, 0), True, True)]
    assert plan_now(KYIV, taken, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 30), True)
    taken = [Planned(kyiv(2026, 11, 2, 13, 50), False), Planned(kyiv(2026, 11, 2, 14, 15), False)]
    assert plan_now(KYIV, taken, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 45), True)


# Звук по оценке: история ниже min_loud_score идёт только тихо — loud=False.
def test_quiet_only_skips_free_slot():       # утро, слоты свободны — но звука нет, тихо через 10 минут вне слотов
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 10, 0), FAR, False, False) == Planned(kyiv(2026, 11, 2, 10, 10), False)


def test_quiet_only_next_day_when_silent_quota_used():   # тихие сегодня исчерпаны → тихо завтра, не в слот
    taken = [Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False)]
    pl = plan_one(KYIV, taken, kyiv(2026, 11, 2, 13, 0), FAR, False, False)
    assert pl == Planned(kyiv(2026, 11, 3, 8, 0), False)    # 08:00 — конец тихих часов, ровно 60 минут до слота 09:00


def test_quiet_only_expires_without_silent_room():
    taken = [Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 13, 0), kyiv(2026, 11, 2, 23, 30), False, False) is None


def test_urgent_quiet_goes_now_without_sound():   # звук срочного решает главред, выходит сразу
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 10, 0), FAR, True, False) == Planned(kyiv(2026, 11, 2, 10, 0), False, True)
    assert plan_one(KYIV, [], kyiv(2026, 11, 2, 10, 0), FAR, True) == Planned(kyiv(2026, 11, 2, 10, 0), True, True)


def test_urgent_quiet_ignores_daily_and_silent_caps():   # день полон (5 из 5, тихие 2 из 2) — тихое срочное сразу
    full = [Planned(kyiv(2026, 11, 2, h, 0), h in (9, 19)) for h in (9, 11, 14, 19, 21)]
    assert plan_one(KYIV, full, kyiv(2026, 11, 2, 22, 0), FAR, True, False) == Planned(kyiv(2026, 11, 2, 22, 0), False, True)


def test_quiet_urgent_takes_its_slot():   # тихое срочное в момент слота — громкий обычный не выходит в ту же минуту
    dawn = ChannelPlan(KYIV_TZ, [time(9), time(19)], time(23), time(9), 5, 2, 2)   # тихие часы кончаются в 09:00
    urgent = plan_one(dawn, [], kyiv(2026, 11, 2, 3, 0), FAR, True, False)
    assert urgent == Planned(kyiv(2026, 11, 2, 9, 0), False, True)
    assert plan_one(dawn, [urgent], kyiv(2026, 11, 2, 3, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 19, 0), True)


def test_urgent_quiet_does_not_spend_silent_quota():   # как со звуком: срочное не съедает тихие дня у обычных
    taken = [Planned(kyiv(2026, 11, 2, 19, 0), True), Planned(kyiv(2026, 11, 2, 9, 0), False),
             Planned(kyiv(2026, 11, 2, 9, 30), False, True)]
    assert plan_one(KYIV, taken, kyiv(2026, 11, 2, 10, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 10, 10), False)
    loud2 = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), True),
             Planned(kyiv(2026, 11, 2, 11, 0), False), Planned(kyiv(2026, 11, 2, 12, 0), False, True)]
    assert plan_now(KYIV, loud2, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 0), False)


def test_without_slots_quiet_only():
    assert plan_now(KYIV, [], kyiv(2026, 11, 2, 14, 0), FAR, False) == Planned(kyiv(2026, 11, 2, 14, 0), False)


def test_without_slots_day_full_at_max_per_day():   # ровно max_per_day — день полон
    small = ChannelPlan(KYIV_TZ, [time(9), time(19)], time(23), time(8), 3, 2, 2)
    day = [Planned(kyiv(2026, 11, 2, 9, 0), True), Planned(kyiv(2026, 11, 2, 10, 0), False),
           Planned(kyiv(2026, 11, 2, 11, 0), False)]
    assert plan_now(small, day[:2], kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 2, 14, 0), True)
    assert plan_now(small, day, kyiv(2026, 11, 2, 14, 0), FAR) == Planned(kyiv(2026, 11, 3, 8, 0), True)
