"""Планирование одобренной истории по каналам на тестовой теме demo с четырьмя языками и Threads."""
import re
from datetime import UTC, datetime, timedelta

from app.passport import load_passport, sync_passport
from app.schedule import schedule_story
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic

LANGS = ("uk", "ru", "es", "en")
NOW = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)          # 07:00 в Киеве — до утреннего слота
KYIV_9 = datetime(2026, 11, 2, 7, 0, tzinfo=UTC)


def topic_yaml(modules: str = "", frequency: str = "{max_loud_per_day: 1}", inactive: tuple = ()) -> str:
    """demo на четырёх языках: канал Telegram и Threads на каждый язык; inactive — (lang, platform) выключены."""
    lines = []
    for i, lang in enumerate(LANGS, start=1):
        off = ", active: false" if (lang, "telegram") in inactive else ""
        lines.append(f'  - {{lang: {lang}, platform: telegram, external_id: "-100{i}", bot_key: TELEGRAM_BOT_TOKEN{off}}}')
        off = ", active: false" if (lang, "threads") in inactive else ""
        lines.append(f'  - {{lang: {lang}, platform: threads, external_id: "100{i}"{off}}}')
    text = DEMO_YAML.replace("languages: [uk, en]", "languages: [uk, ru, es, en]")
    text = text.replace("frequency: {max_loud_per_day: 1}", f"frequency: {frequency}")
    text = text.replace("modules:\n", f"modules:\n{modules}", 1)
    return re.sub(r"channels:\n(?:  - .*\n)+", "channels:\n" + "\n".join(lines) + "\n", text)


async def topic(conn, tmp_path, **kw) -> int:
    return await sync_passport(conn, load_passport(write_topic(tmp_path, topic_yaml(**kw)), DEFAULTS))


async def approved_story(conn, tid: int, *, post_type="recipe", urgent=False, score=8,
                         fresh_until=NOW + timedelta(days=3)) -> int:
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, urgent, score, fresh_until)"
        " values ($1, 'approved', 'Борщ', $2, $3, $4, $5) returning id", tid, post_type, urgent, score, fresh_until)
    await conn.executemany("insert into drafts (story_id, lang, status, telegram_html)"
                           " values ($1, $2, 'approved', 'текст')", [(sid, lang) for lang in LANGS])
    return sid


async def pubs(conn, sid: int) -> dict:
    rows = await conn.fetch(
        "select c.lang, c.platform, p.status, p.planned_at, p.loud from publications p"
        " join drafts d on d.id = p.draft_id join channels c on c.id = p.channel_id where d.story_id = $1", sid)
    return {(r["lang"], r["platform"]): r for r in rows}


async def test_eight_publications_threads_follow_telegram(conn, tmp_path):
    sid = await approved_story(conn, await topic(conn, tmp_path))
    assert (await schedule_story(conn, sid, NOW)).created == 8
    p = await pubs(conn, sid)
    assert len(p) == 8 and all(r["status"] == "planned" for r in p.values())
    for lang in LANGS:
        assert p[lang, "threads"]["planned_at"] == p[lang, "telegram"]["planned_at"]
    assert p["uk", "telegram"]["planned_at"] == KYIV_9 and p["uk", "telegram"]["loud"]
    assert p["en", "telegram"]["planned_at"] == datetime(2026, 11, 2, 13, 0, tzinfo=UTC)   # 08:00 в Нью-Йорке
    assert (await schedule_story(conn, sid, NOW)).created == 0                               # повтор ничего не создаёт


async def test_inactive_channels_skipped(conn, tmp_path):
    sid = await approved_story(conn, await topic(conn, tmp_path, inactive=(("es", "threads"), ("ru", "telegram"))))
    assert (await schedule_story(conn, sid, NOW)).created == 6
    p = await pubs(conn, sid)
    assert ("es", "threads") not in p and ("ru", "telegram") not in p and ("ru", "threads") in p


async def test_threads_module_off(conn, tmp_path):
    sid = await approved_story(conn, await topic(conn, tmp_path, modules="  publish_threads: {enabled: false}\n"))
    assert (await schedule_story(conn, sid, NOW)).created == 4
    assert {platform for _, platform in await pubs(conn, sid)} == {"telegram"}


async def test_no_room_before_fresh_until_expires(conn, tmp_path):
    sid = await approved_story(conn, await topic(conn, tmp_path), fresh_until=NOW + timedelta(hours=1))
    await schedule_story(conn, sid, NOW)
    p = await pubs(conn, sid)
    assert p["uk", "telegram"]["status"] == "expired" and p["uk", "threads"]["status"] == "expired"


async def test_urgent_over_daily_cap_alerts(conn, tmp_path):
    tid = await topic(conn, tmp_path, frequency="{max_per_day: 1, max_loud_per_day: 1}")
    first = await approved_story(conn, tid)
    await schedule_story(conn, first, NOW)
    sid = await approved_story(conn, tid, urgent=True)
    later = NOW + timedelta(hours=4)                    # 11:00 в Киеве: утренний пост уже в этом дне
    res = await schedule_story(conn, sid, later)
    assert res.created == 8
    p = await pubs(conn, sid)
    assert p["uk", "telegram"]["planned_at"] == later and p["uk", "telegram"]["loud"]
    [(key, text)] = res.alerts                          # один алерт на историю, каналы — в одном тексте
    assert key == f"urgent_over_limit:{sid}" and "сверх лимита" in text and "uk/telegram" in text


async def test_urgent_sound_follows_chief_and_owner(conn, tmp_path):   # звук срочного решает главред
    tid = await topic(conn, tmp_path)
    quiet = await approved_story(conn, tid, urgent=True, score=7)       # главред: срочно, но тихо
    later = NOW + timedelta(hours=4)
    await schedule_story(conn, quiet, later)
    p = await pubs(conn, quiet)
    assert p["uk", "telegram"]["planned_at"] == later and not p["uk", "telegram"]["loud"]   # сразу, без звука
    owner = await approved_story(conn, tid, urgent=True, score=7)
    await conn.execute("update stories set loud_override = true where id = $1", owner)  # владелец включил звук
    await schedule_story(conn, owner, later)
    assert (await pubs(conn, owner))["uk", "telegram"]["loud"]


async def test_silent_spaced_from_other_publications(conn, tmp_path):
    tid = await topic(conn, tmp_path)                   # max_loud_per_day: 1
    urgent = await approved_story(conn, tid, urgent=True)
    a, b = await approved_story(conn, tid), await approved_story(conn, tid)
    ten = NOW + timedelta(hours=3)                      # 10:00 в Киеве
    await schedule_story(conn, a, ten)                  # все три одобрены — раскладываются одним вызовом
    times = sorted([(await pubs(conn, s))["uk", "telegram"]["planned_at"] for s in (urgent, a, b)])
    assert times[0] == ten                              # срочное — сразу, звук дня потрачен, обе остальные — тихие
    assert all(y - x >= timedelta(minutes=30) for x, y in zip(times, times[1:]))


async def test_threads_planned_alone_when_lead_failed_or_past(conn, tmp_path):
    tid = await topic(conn, tmp_path)
    sid = await approved_story(conn, tid)
    await conn.execute("update channels set active = false where platform = 'threads'")
    await schedule_story(conn, sid, NOW)                # Telegram uk — 09:00 Киева
    await conn.execute("update channels set active = true where platform = 'threads'")
    await conn.execute("update publications p set status = 'failed', planned_at = $1 from channels c"
                       " where c.id = p.channel_id and c.lang = 'uk'", NOW + timedelta(hours=5))
    later = NOW + timedelta(hours=3)                    # 10:00 Киева: у ru/es/en Telegram время ещё впереди
    await schedule_story(conn, sid, later)
    p = await pubs(conn, sid)
    assert p["uk", "threads"]["status"] == "planned"
    assert p["uk", "threads"]["planned_at"] == datetime(2026, 11, 2, 17, 0, tzinfo=UTC)   # своё: 19:00 Киева
    assert p["es", "threads"]["planned_at"] == p["es", "telegram"]["planned_at"]


async def test_threads_planned_alone_when_lead_time_passed(conn, tmp_path):
    tid = await topic(conn, tmp_path)
    sid = await approved_story(conn, tid)
    await conn.execute("update channels set active = false where platform = 'threads'")
    await schedule_story(conn, sid, NOW)
    await conn.execute("update channels set active = true where platform = 'threads'")
    later = NOW + timedelta(hours=3)                    # 09:00 Киева прошло
    await schedule_story(conn, sid, later)
    p = await pubs(conn, sid)
    assert p["uk", "telegram"]["planned_at"] == KYIV_9 < later
    assert p["uk", "threads"]["planned_at"] == datetime(2026, 11, 2, 17, 0, tzinfo=UTC)


async def test_slot_goes_by_slot_preference_then_score(conn, tmp_path):
    tid = await topic(conn, tmp_path)                    # slot_preference: утренний слот — recipe, потом howto
    howto = await approved_story(conn, tid, post_type="howto", score=9)
    recipe = await approved_story(conn, tid, post_type="recipe", score=8)   # ниже — тихо, в слот не идёт
    await schedule_story(conn, howto, NOW)               # обе одобрены и ждут планирования
    assert (await pubs(conn, recipe))["uk", "telegram"]["planned_at"] == KYIV_9
    assert (await pubs(conn, howto))["uk", "telegram"]["planned_at"] != KYIV_9
    assert len(await pubs(conn, howto)) == len(await pubs(conn, recipe)) == 8


async def test_score_decides_without_preference(conn, tmp_path):
    tid = await topic(conn, tmp_path)
    weak = await approved_story(conn, tid, post_type="howto", score=5)
    strong = await approved_story(conn, tid, post_type="howto", score=9)
    await schedule_story(conn, weak, NOW)
    assert (await pubs(conn, strong))["uk", "telegram"]["planned_at"] == KYIV_9


async def test_score_below_min_loud_goes_silent(conn, tmp_path):   # звук только у оценки ≥ 8
    tid = await topic(conn, tmp_path, frequency="{max_loud_per_day: 1, min_loud_score: 8}")
    weak, strong = await approved_story(conn, tid, score=7), await approved_story(conn, tid, score=8)
    await schedule_story(conn, weak, NOW)               # 07:00 Киева: слот 09:00 свободен, но берёт его только 8
    w, s = (await pubs(conn, weak))["uk", "telegram"], (await pubs(conn, strong))["uk", "telegram"]
    assert s["planned_at"] == KYIV_9 and s["loud"]
    assert not w["loud"] and w["planned_at"] != KYIV_9
    assert not (await pubs(conn, weak))["uk", "threads"]["loud"]    # Threads идёт за Telegram


async def test_dry_run_sends_do_not_take_slots(conn, tmp_path):
    """Отправка в тестовый чат (permalink `dryrun:`) не занимает слот и звук дня канала."""
    tid = await topic(conn, tmp_path, modules="  publish_threads: {enabled: false}\n")
    old = await approved_story(conn, tid)
    await conn.execute(
        "insert into publications (draft_id, channel_id, status, planned_at, sent_at, loud, permalink)"
        " select d.id, c.id, 'sent', $2, $2, true, 'dryrun:chat:-1/7' from drafts d join channels c"
        " on c.topic_id = $3 and c.lang = d.lang and c.platform = 'telegram' where d.story_id = $1",
        old, NOW - timedelta(hours=1), tid)
    sid = await approved_story(conn, tid)
    await schedule_story(conn, sid, NOW)
    p = await pubs(conn, sid)
    assert p["uk", "telegram"]["planned_at"] == KYIV_9 and p["uk", "telegram"]["loud"]
