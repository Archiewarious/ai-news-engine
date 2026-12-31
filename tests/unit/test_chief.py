"""Расписание главреда: последний запуск не позже «сейчас», сегодняшний или вчерашний."""
from datetime import datetime, timezone

from app.pipeline.chief import last_slot

TIMES = ["05:00", "11:00", "15:00"]


def at(day: int, h: int, m: int = 0) -> datetime:
    return datetime(2026, 10, day, h, m, tzinfo=timezone.utc)


def test_last_slot_today():
    assert last_slot(TIMES, at(27, 6)) == at(27, 5)
    assert last_slot(TIMES, at(27, 11)) == at(27, 11)            # ровно в слот — он уже наступил
    assert last_slot(TIMES, at(27, 23, 59)) == at(27, 15)


def test_last_slot_before_first_is_yesterdays_last():
    assert last_slot(TIMES, at(27, 4, 59)) == at(26, 15)
    assert last_slot(["12:00"], at(1, 3)) == datetime(2026, 9, 30, 12, tzinfo=timezone.utc)   # через границу месяца


def test_last_slot_other_zone_is_converted():
    from datetime import timedelta
    kyiv = timezone(timedelta(hours=2))
    assert last_slot(TIMES, datetime(2026, 10, 27, 8, 0, tzinfo=kyiv)) == at(27, 5)    # 06:00 UTC
