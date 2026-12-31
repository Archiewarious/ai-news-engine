"""Расписание по часовым поясам: когда и со звуком ли выходит одобренный черновик в каждом канале.

`plan_one` — правила для одного канала; «день» — местные сутки канала, слоты и тихие часы сравниваются
в местном времени через zoneinfo, поэтому переходы на летнее время учитываются сами. Слот занят, если в нём уже есть
публикация (тихое срочное тоже). Громкие несрочные считаются в лимит звука дня, все — в `max_per_day`.
Звук — по оценке: история с оценкой ниже `min_loud_score` канала идёт только тихо (сегодня или в следующие дни);
срочное — тоже по оценке, то есть по выбору главреда или владельца, но сразу и сверх лимитов дня: ни звук,
ни тихие обычных историй оно не тратит. Дня без истории с нужной оценкой громких постов нет.

`schedule_story` раскладывает по каналам темы: каналы, лимиты, слоты и тихие часы — из строки `channels`, модули и
`slot_preference` — из снимка паспорта в `topics.passport`. Очередь без вытеснения: уже запланированное не двигается.
"""
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg

SILENT_DELAY = timedelta(minutes=10)    # тихий пост — не раньше чем через 10 минут
SILENT_STEP = timedelta(minutes=30)     # поиск тихого времени шагом 30 минут
SLOT_GAP = timedelta(minutes=60)        # тихий пост не ближе 60 минут к слоту дня
SEARCH_DAYS = 366                       # дальше года слоты не ищем
LIVE = ("planned", "sending", "sent", "unknown")   # публикации, которые занимают место в дне канала
LOOKBACK = timedelta(days=2)            # старше — местные сутки канала уже прошли
LEAD_PLATFORM = "telegram"              # остальные площадки языка берут его planned_at
ALERT_TTL = timedelta(hours=6)          # для alert_once вызывающего (Scheduled.alerts)


@dataclass(frozen=True)
class ChannelPlan:
    tz: ZoneInfo
    slots: list[time]
    quiet_from: time
    quiet_to: time
    max_per_day: int
    max_loud: int
    max_silent: int


@dataclass(frozen=True)
class Planned:
    at: datetime          # UTC
    loud: bool
    urgent: bool = False


def _at(ch: ChannelPlan, d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ch.tz).astimezone(UTC)


def _date(ch: ChannelPlan, dt: datetime) -> date:
    return dt.astimezone(ch.tz).date()


def _quiet(ch: ChannelPlan, dt: datetime) -> bool:
    t = dt.astimezone(ch.tz).time()
    if ch.quiet_from < ch.quiet_to:
        return ch.quiet_from <= t < ch.quiet_to
    return t >= ch.quiet_from or t < ch.quiet_to


def _after_quiet(ch: ChannelPlan, dt: datetime) -> datetime:
    """Первый момент не раньше dt вне тихих часов."""
    if not _quiet(ch, dt):
        return dt
    end = _at(ch, _date(ch, dt), ch.quiet_to)
    return end if end > dt else _at(ch, _date(ch, dt) + timedelta(days=1), ch.quiet_to)


def _day(ch: ChannelPlan, existing: list[Planned], d: date) -> list[Planned]:
    return [p for p in existing if _date(ch, p.at) == d]


def _slot_free(ch: ChannelPlan, day: list[Planned], at: datetime) -> bool:
    return (len(day) < ch.max_per_day and sum(p.loud and not p.urgent for p in day) < ch.max_loud
            and not any(p.at == at for p in day))


def _near(at: datetime, day: list[Planned]) -> bool:
    """Ближе SILENT_STEP к публикации дня — две публикации канала в одну минуту не выходят."""
    return any(abs(at - p.at) < SILENT_STEP for p in day)


def _silent_at(ch: ChannelPlan, d: date, start: datetime, fresh_until: datetime,
               day: list[Planned]) -> datetime | None:
    """От start шагом 30 минут — вне тихих часов, не ближе 60 минут к слотам дня и 30 минут
    к публикациям дня, в сутки d."""
    slots = [_at(ch, d, t) for t in ch.slots]
    at = start
    while at < fresh_until and _date(ch, at) == d:
        if not _quiet(ch, at) and all(abs(at - s) >= SLOT_GAP for s in slots) and not _near(at, day):
            return at
        at += SILENT_STEP
    return None


def _room_silent(ch: ChannelPlan, day: list[Planned]) -> bool:
    return len(day) < ch.max_per_day and sum(not p.loud and not p.urgent for p in day) < ch.max_silent


def plan_one(ch: ChannelPlan, existing: list[Planned], now: datetime, fresh_until: datetime,
             urgent: bool, loud: bool = True) -> Planned | None:
    """Когда выходит публикация в канале; None — места до fresh_until нет (публикация `expired`).
    loud=False — оценка ниже min_loud_score: слоты со звуком не берёт, только тихое время сегодня или позже;
    у срочного — просто без звука."""
    now = now.astimezone(UTC)
    if urgent:   # п.1: сразу, ночью — после тихих часов; лимитом дня не блокируется
        at = _after_quiet(ch, now)
        return Planned(at, loud, True) if at < fresh_until else None
    today = _date(ch, now)
    if not loud:
        for k in range(SEARCH_DAYS + 1):
            d = today + timedelta(days=k)
            start = now + SILENT_DELAY if k == 0 else _at(ch, d, time(0))
            if start >= fresh_until:
                return None
            day = _day(ch, existing, d)
            if _room_silent(ch, day) and (at := _silent_at(ch, d, start, fresh_until, day)) is not None:
                return Planned(at, False)
        return None
    day = _day(ch, existing, today)
    for t in ch.slots:   # п.2: свободный слот сегодня
        at = _at(ch, today, t)
        if now <= at < fresh_until and _slot_free(ch, day, at):
            return Planned(at, True)
    if _room_silent(ch, day):   # п.3: тихий сегодня
        at = _silent_at(ch, today, now + SILENT_DELAY, fresh_until, day)
        if at is not None:
            return Planned(at, False)
    for k in range(1, SEARCH_DAYS + 1):   # п.4: ближайший свободный слот следующих дней
        d = today + timedelta(days=k)
        day = _day(ch, existing, d)
        for t in ch.slots:
            at = _at(ch, d, t)
            if at >= fresh_until:
                return None
            if _slot_free(ch, day, at):
                return Planned(at, True)
    return None


def plan_now(ch: ChannelPlan, existing: list[Planned], now: datetime, fresh_until: datetime,
             loud: bool = True) -> Planned | None:
    """Модуль schedule выключен: сразу, без слотов, вне тихих часов, не ближе SILENT_STEP к публикациям канала;
    звук — пока не исчерпан лимит звука дня (и только при loud), потом тихо до max_silent; день полон (max_per_day
    или звук и тихие исчерпаны) — следующие сутки после тихих часов."""
    can_loud = loud
    at = now.astimezone(UTC)
    for _ in range(SEARCH_DAYS * 48):
        at = _after_quiet(ch, at)
        if at >= fresh_until:
            return None
        d = _date(ch, at)
        day = _day(ch, existing, d)
        loud = can_loud and sum(p.loud and not p.urgent for p in day) < ch.max_loud
        if len(day) >= ch.max_per_day or not (loud or sum(not p.loud and not p.urgent for p in day) < ch.max_silent):
            at = _at(ch, d + timedelta(days=1), time(0))
        elif near := [p.at for p in existing if abs(at - p.at) < SILENT_STEP]:
            at = max(near) + SILENT_STEP
        else:
            return Planned(at, loud)
    return None


def channel_plan(row) -> ChannelPlan:
    return ChannelPlan(ZoneInfo(row["timezone"]), sorted(row["slots"]), row["quiet_from"], row["quiet_to"],
                       row["max_per_day"], row["max_loud_per_day"], row["max_silent_per_day"])


def _preference(ch: ChannelPlan, pl: Planned, post_type: str | None, prefs: list[list[str]]) -> int:
    """Позиция типа в slot_preference[i], i — номер слота в дне; вне слота или без списка — без предпочтения."""
    local = pl.at.astimezone(ch.tz).time().replace(tzinfo=None)
    if not pl.loud or local not in ch.slots:
        return 0
    i = ch.slots.index(local)
    row = prefs[i] if i < len(prefs) else []
    return row.index(post_type) if post_type in row else len(row)


@dataclass
class Scheduled:
    """Итог schedule_story: сколько публикаций создано и алерты (ключ, текст) — вызывающий шлёт их через
    `alert_once(conn, send, key, text, ALERT_TTL, now)` после коммита, не внутри транзакции."""
    created: int = 0
    alerts: list[tuple[str, str]] = field(default_factory=list)


async def _insert(conn: asyncpg.Connection, draft_id: int, channel_id: int, pl: Planned | None) -> int:
    status = await conn.execute(
        "INSERT INTO publications (draft_id, channel_id, status, planned_at, loud) VALUES ($1, $2, $3, $4, $5)"
        " ON CONFLICT (draft_id, channel_id) DO NOTHING",
        draft_id, channel_id, "expired" if pl is None else "planned",
        None if pl is None else pl.at, False if pl is None else pl.loud)
    return int(status.split()[-1])   # «INSERT 0 <n>»


async def schedule_story(conn: asyncpg.Connection, story_id: int, now: datetime) -> Scheduled:
    """Публикации `planned`/`expired` для `approved` черновиков истории в активных каналах темы того же языка.
    Вместе с ней раскладываются и другие одобренные свежие истории темы, ещё не разложенные по каналу: за один слот
    спорят по urgent, затем slot_preference, затем score; звук — только при score ≥ min_loud_score канала или по выбору владельца (`loud_override`). Площадки, кроме LEAD_PLATFORM, берут planned_at
    публикации LEAD_PLATFORM того же черновика; если та `failed`/`expired` или её время уже прошло — планируются
    сами. Модуль publish_<площадка> выключен — публикаций этой площадки нет. Срочное сверх max_per_day → алерт
    `urgent_over_limit:<история>` в `Scheduled.alerts` (один на историю, каналы перечислены); внутри транзакции
    ничего не отправляется."""
    now = now.astimezone(UTC)
    res, over = Scheduled(), {}
    async with conn.transaction():
        topic = await conn.fetchrow("SELECT t.id, t.slug, t.passport FROM stories s JOIN topics t ON t.id = s.topic_id"
                                    " WHERE s.id = $1", story_id)
        if topic is None:
            return res
        passport = json.loads(topic["passport"])
        modules, prefs = passport["modules"], passport.get("slot_preference") or []
        platforms = [p for p in ("telegram", "threads") if modules[f"publish_{p}"]["enabled"]]
        # Строки каналов темы под замком: параллельные одобрения раскладываются по очереди.
        channels = await conn.fetch(
            "SELECT * FROM channels WHERE topic_id = $1 AND active AND platform = ANY($2::text[])"
            " ORDER BY platform <> $3, id FOR UPDATE", topic["id"], platforms, LEAD_PLATFORM)
        for chrow in channels:
            pending = await conn.fetch(
                "SELECT d.id AS draft_id, s.id AS story_id, s.urgent, s.score, s.loud_override, s.post_type, s.fresh_until"
                " FROM drafts d JOIN stories s ON s.id = d.story_id"
                " WHERE s.topic_id = $1 AND s.status = 'approved' AND d.status = 'approved' AND d.lang = $2"
                " AND (s.id = $3 OR s.fresh_until > $4)"
                " AND NOT EXISTS (SELECT 1 FROM publications p WHERE p.draft_id = d.id AND p.channel_id = $5)"
                " ORDER BY s.id", topic["id"], chrow["lang"], story_id, now, chrow["id"])
            if not pending:
                continue
            if chrow["platform"] != LEAD_PLATFORM:
                lead = {r["draft_id"]: r for r in await conn.fetch(
                    "SELECT p.draft_id, p.status, p.planned_at, p.loud FROM publications p"
                    " JOIN channels c ON c.id = p.channel_id"
                    " WHERE c.topic_id = $1 AND c.lang = $2 AND c.platform = $3 AND p.draft_id = ANY($4::bigint[])",
                    topic["id"], chrow["lang"], LEAD_PLATFORM, [r["draft_id"] for r in pending])}
                rest = []
                for r in pending:
                    lp = lead.get(r["draft_id"])
                    if (lp is None or lp["status"] in ("failed", "expired") or lp["planned_at"] is None
                            or lp["planned_at"] < now):
                        rest.append(r)
                    else:
                        res.created += await _insert(conn, r["draft_id"], chrow["id"],
                                                     Planned(lp["planned_at"], lp["loud"]))
                pending = rest
            res.created += await _plan_channel(conn, chrow, pending, prefs, modules["schedule"]["enabled"], now,
                                               over)
    for sid, where in over.items():
        res.alerts.append((f"urgent_over_limit:{sid}",
                           f"Срочное сверх лимита: история {sid}, тема {topic['slug']}, каналы: {', '.join(where)}."))
    return res


async def _plan_channel(conn, chrow, pending: list, prefs: list[list[str]], slots: bool, now: datetime,
                        over: dict[int, list[str]]) -> int:
    ch = channel_plan(chrow)
    existing = [Planned(r["at"], r["loud"], r["urgent"]) for r in await conn.fetch(
        "SELECT coalesce(p.sent_at, p.planned_at) AS at, p.loud, s.urgent FROM publications p"
        " JOIN drafts d ON d.id = p.draft_id JOIN stories s ON s.id = d.story_id"
        " WHERE p.channel_id = $1 AND p.status = ANY($2::text[]) AND coalesce(p.sent_at, p.planned_at) >= $3"
        " AND coalesce(p.permalink, '') NOT LIKE 'dryrun:%'", chrow["id"], list(LIVE), now - LOOKBACK)]
    loud = {r["draft_id"]: (r["loud_override"] if r["loud_override"] is not None   # выбор владельца важнее оценки
                            else (r["score"] or 0) >= chrow["min_loud_score"]) for r in pending}
    created = 0
    for r in sorted((r for r in pending if r["urgent"]), key=lambda r: (-(r["score"] or 0), r["story_id"])):
        pl = plan_one(ch, existing, now, r["fresh_until"] or now, True, loud[r["draft_id"]])
        if pl is not None:
            n = len(_day(ch, existing, _date(ch, pl.at)))
            if n >= ch.max_per_day:
                over.setdefault(r["story_id"], []).append(
                    f"{chrow['lang']}/{chrow['platform']} ({n + 1}-я за день при лимите {ch.max_per_day})")
            existing.append(pl)
        created += await _insert(conn, r["draft_id"], chrow["id"], pl)
    pending = [r for r in pending if not r["urgent"]]
    while pending:   # без вытеснения: самый ранний свободный момент получает лучшая из претендующих историй
        options = []
        for r in pending:
            fresh = r["fresh_until"] or now
            pl = (plan_one(ch, existing, now, fresh, False, loud[r["draft_id"]]) if slots
                  else plan_now(ch, existing, now, fresh, loud[r["draft_id"]]))
            if pl is None:
                created += await _insert(conn, r["draft_id"], chrow["id"], None)
            else:
                options.append((pl, r))
        if not options:
            break
        first = min(pl.at for pl, _ in options)
        pl, r = min(((pl, r) for pl, r in options if pl.at == first),
                    key=lambda o: (_preference(ch, o[0], o[1]["post_type"], prefs), -(o[1]["score"] or 0),
                                   o[1]["story_id"]))
        created += await _insert(conn, r["draft_id"], chrow["id"], pl)
        existing.append(pl)
        pending = [o[1] for o in options if o[1] is not r]
    return created
