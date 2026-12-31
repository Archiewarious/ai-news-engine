"""Сквозной прогон конвейера на поддельном ИИ.

Сырьё → склейка → фильтр → главред → автор → читатели и фактчекер → проверка ссылок → карточка в бот → одобрение →
расписание → публикация в dry_run → закрытие истории. Шаги — методы `Worker` из `TASKS` в порядке конвейера, на
соединении теста (транзакция откатывается); ИИ — `Brain`: отвечает на каждое задание по его виду через настоящие
`submit_batch`/`poll_batches`/`run_sync`, пакет завершается сразу; сеть — `LabFetcher`; Telegram — `LabSender`
(публикации) и `FakeBot` (карточки). Время — только параметр `now`, часы двигает тест. Ни одного запроса к API.

Тема — demo на четырёх языках (каналы Telegram, Threads выключен), главред и автор включены.
"""
import json
import shutil
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app import worker
from app.bot.main import send_cards
from app.http import FetchResult
from app.llm.jobs import ACTIVE, HardCap, request_params
from app.pipeline.story import approve_story
from app.publish.runner import PublishDeps
from tests.db.test_jobs import FakeAnthropic, ok_message
from tests.db.test_moderation import FakeBot, Pool
from tests.db.test_schedule_story import LANGS, topic_yaml
from tests.demo_topic import DEFAULTS, write_topic

T0 = datetime(2026, 11, 2, 2, 50, tzinfo=UTC)          # сырьё пришло; прошлый запуск главреда — вчера в 13:00 UTC
CHIEF_SLOT = datetime(2026, 11, 2, 3, 0, 30, tzinfo=UTC)
APPROVE = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)      # 07:00 в Киеве: до утренних слотов
TEST_CHAT = -100777
ADMIN = 555
CFG = SimpleNamespace(admin_ids=(ADMIN,), owner_langs=("ru", "uk"))
MODULES = "  chief: {enabled: true}\n  edit: {enabled: true}\n  publish_threads: {enabled: false}\n"
# Шаги одного прохода worker в порядке конвейера (sync_passports — при старте, poll_sources — сырьё кладёт тест).
STEPS = ("cluster", "select", "chief", "edits", "submit_batch", "poll_batches", "run_sync", "images", "publish",
         "heartbeat", "stuck")


@dataclass(frozen=True)
class Item:
    """Событие: страница первоисточника, цитата из неё и посты на четырёх языках; как ведёт себя ИИ на нём."""
    url: str
    title: str
    quote: str
    posts: dict[str, str]
    urgent: bool = False            # фильтр и главред считают срочным
    author: str = "posts"           # posts | skip | two_langs — ответ автора
    fake_quote: bool = False        # фактчекер приводит цитату, которой нет на странице

    def page(self) -> str:
        return (f"<html><head><title>{self.title}</title></head><body><article><h1>{self.title}</h1><p>"
                + (self.quote + " — so the trainer and the chef both say. ") * 20 + "</p></article></body></html>")

    def post(self, lang: str) -> str:
        return self.posts[lang].replace("{u}", self.url)


# Тексты — настоящие слова языка: детектор языка публикатора видит то же, что увидит в боевой работе.
WORKOUT = Item(
    "https://chef.example.com/workout", "Short workout plan", "Twenty minutes of squats and pushups three times a week",
    {"uk": "<b>20 хвилин замість години</b>\n\nДвадцять хвилин присідань і віджимань тричі на тиждень, і вже за "
           "місяць відчуєш себе сильнішим, каже тренер. Показуємо, як розкласти це на три підходи вдома, без "
           "обладнання та залу — <a href=\"{u}\">повний план на сайті</a>.",
     "ru": "<b>20 минут вместо часа</b>\n\nДвадцать минут приседаний и отжиманий три раза в неделю, и уже через "
           "месяц почувствуешь себя сильнее, говорит тренер. Показываем, как разложить это на три подхода дома, без "
           "оборудования и зала — <a href=\"{u}\">полный план на сайте</a>.",
     "es": "<b>20 minutos en lugar de una hora</b>\n\nVeinte minutos de sentadillas y flexiones tres veces por "
           "semana bastan para sentirte más fuerte en un mes, dice el entrenador. Te mostramos cómo repartirlo en "
           "tres series en casa, sin material ni gimnasio — <a href=\"{u}\">el plan completo en su web</a>.",
     "en": "<b>20 minutes instead of an hour</b>\n\nTwenty minutes of squats and pushups three times a week, and in a "
           "month you will feel stronger, the trainer says. Here is how to split it into three sets at home, with no "
           "equipment or gym — <a href=\"{u}\">the full plan on the site</a>."})
BORSCHT = Item(
    "https://chef.example.com/borscht", "Borscht in forty minutes", "Boil the beets separately for forty minutes",
    {"uk": "<b>Борщ за сорок хвилин</b>\n\nКухар варить буряк окремо сорок хвилин, тому колір лишається яскравим. "
           "Капусту він кладе в самому кінці, і вона не розварюється. Повний рецепт із фото кожного кроку — "
           "<a href=\"{u}\">на сайті кухаря</a>.",
     "ru": "<b>Борщ за сорок минут</b>\n\nПовар варит свёклу отдельно сорок минут, поэтому цвет остаётся ярким. "
           "Капусту он кладёт в самом конце, и она не разваривается. Полный рецепт с фото каждого шага — "
           "<a href=\"{u}\">на сайте повара</a>.",
     "es": "<b>Borscht en cuarenta minutos</b>\n\nEl cocinero hierve la remolacha aparte durante cuarenta minutos, "
           "así el color se mantiene vivo. La col va al final y no se deshace. La receta completa con una foto de "
           "cada paso está <a href=\"{u}\">en la web del cocinero</a>.",
     "en": "<b>Borscht in forty minutes</b>\n\nThe chef boils the beets on their own for forty minutes, so the colour "
           "stays bright. The cabbage goes in at the very end and keeps its bite. The full recipe with a photo of "
           "every step is <a href=\"{u}\">on the chef's site</a>."})


class LabFetcher:
    """Сеть-пустышка: страницы событий — 200, любой другой адрес — 404; хост никогда не на паузе."""

    def __init__(self, items):
        self.pages = {it.url: it.page() for it in items}
        self.intervals: dict[str, float] = {}

    def ready_in(self, url) -> float:
        return 0.0

    async def get(self, url, etag=None, last_modified=None, language=None):
        text = self.pages.get(url)
        return FetchResult(200 if text is not None else 404, text or "", url, None, None, (text or "").encode(),
                           "text/html")


class LabSender:
    """Вместо Telegram: что и куда ушло."""

    def __init__(self):
        self.sent: list[dict] = []

    async def __call__(self, chat_id, html, image, preview_url, loud) -> int:
        self.sent.append({"chat": chat_id, "html": html, "loud": loud})
        return 900 + len(self.sent)


class Alerts(list):
    async def __call__(self, text: str) -> None:
        self.append(text)


class Brain(FakeAnthropic):
    """ИИ цепочки: на задание отвечает `answers[вид](задание)`; пакет завершается сразу (его разберёт ближайший
    poll_batches), обычный запрос находит своё задание по параметрам. asked — (вид, история, режим) каждого ответа;
    usage — вид → input_tokens ответа (дорогой шаг для потолка расхода)."""

    def __init__(self, conn, answers):
        super().__init__()
        self.conn, self.answers = conn, answers
        self.asked: list[tuple[str, int | None, str]] = []
        self.usage: dict[str, int] = {}

    async def _reply(self, job):
        self.asked.append((job["kind"], job["story_id"], job["mode"]))
        msg = ok_message(json.dumps(await self.answers[job["kind"]](job), ensure_ascii=False))
        if job["kind"] in self.usage:
            msg = msg.model_copy(update={"usage": msg.usage.model_copy(
                update={"input_tokens": self.usage[job["kind"]]})})
        return msg

    async def _create(self, **params):
        self.created.append(params)
        for job in await self.conn.fetch("select * from llm_jobs where mode = 'sync' and status = any($1::text[])"
                                         " order by id", list(ACTIVE)):
            if request_params(job["request"]) == params:
                return await self._reply(job)
        raise AssertionError("обычный запрос, которому нет задания в базе")

    async def _b_create(self, *, requests):
        batch = await super()._b_create(requests=requests)
        self.finish(batch.id, {r["custom_id"]: await self._reply(
            await self.conn.fetchrow("select * from llm_jobs where id = $1", int(r["custom_id"]))) for r in requests})
        return batch


class Chain:
    """Worker, бот и ИИ одной темы на соединении теста. history — статусы каждой истории по шагам (без повторов)."""

    def __init__(self, conn, w, brain, sender, bot, alerts, tid, items):
        self.conn, self.w, self.brain, self.sender, self.bot, self.alerts = conn, w, brain, sender, bot, alerts
        self.tid, self.items = tid, {it.url: it for it in items}
        self.history: dict[int, list[str]] = {}
        self.clock = T0

    # --- что делает ИИ ---
    async def item_of(self, sid: int) -> Item:
        return self.items[await self.conn.fetchval("select primary_url from stories where id = $1", sid)]

    async def filter(self, job) -> dict:
        return {"on_topic": True, "urgent": (await self.item_of(job["story_id"])).urgent, "why": "по теме"}

    async def chief(self, job) -> dict:
        """Главред берёт каждого кандидата; во внеочередном (срочном) запуске — только срочные."""
        run = await self.conn.fetchrow("select story_ids, trigger from chief_runs where job_id = $1", job["id"])
        picks = []
        for sid in run["story_ids"]:
            it = await self.item_of(sid)
            if run["trigger"] == "urgent" and not it.urgent:
                continue
            picks.append({"ids": [sid], "post_type": "recipe", "loud": True, "urgent": it.urgent,
                          "why": f"главное дня: {it.title}", "angle": "что это меняет", "primary_needed": "",
                          "research": ""})
        return {"picks": picks, "notable_skipped": []}

    async def edit(self, job) -> dict:
        it = await self.item_of(job["story_id"])
        if it.author == "skip":
            return {"skip": "ничего нового для читателя", "posts": {}, "card": {}}
        langs = LANGS[:2] if it.author == "two_langs" else LANGS
        return {"skip": "", "posts": {lang: it.post(lang) for lang in langs}, "card": {}}

    async def factcheck(self, job) -> dict:
        it = await self.item_of(job["story_id"])
        quote = "Sixty minutes of running every single day" if it.fake_quote else it.quote
        return {"claims": [{"claim": it.title, "status": "confirmed", "quote": quote, "url": it.url, "link": it.url,
                            "why": ""}], "mismatch": []}

    async def read(self, job) -> dict:
        return {lang: {"retell": "короткий пересказ поста", "stumbles": "нигде"} for lang in LANGS}

    # --- сырьё и часы ---
    async def seed(self, it: Item, *, trust: str = "official", key: str | None = None) -> int:
        src = await self.conn.fetchval("select id from sources where topic_id = $1 and trust = $2 order by id limit 1",
                                       self.tid, trust)
        return await self.conn.fetchval(
            "insert into raw_items (source_id, external_key, url, url_canonical, title, text, status, published_at)"
            " values ($1, $2, $3, $3, $4, $5, 'new', $6) returning id",
            src, key or it.url, it.url, it.title, it.quote + ".", self.clock - timedelta(hours=1))

    async def story(self, it: Item) -> int:
        return await self.conn.fetchval("select id from stories where topic_id = $1 and primary_url = $2"
                                        " and status <> 'duplicate'", self.tid, it.url)

    async def _snap(self) -> None:
        for r in await self.conn.fetch("select id, status from stories where topic_id = $1 order by id", self.tid):
            seen = self.history.setdefault(r["id"], [])
            if not seen or seen[-1] != r["status"]:
                seen.append(r["status"])

    async def tick(self, now: datetime) -> None:
        """Один проход worker (шаги в порядке конвейера) и фоновой задачи бота (карточки)."""
        self.clock = now
        for name in STEPS:
            await getattr(self.w, name)(now)
            await self._snap()
        await send_cards(self.conn, self.bot, CFG, self.alerts, now)
        await self._snap()

    async def _state(self) -> tuple:
        return (tuple(await self.conn.fetch("select id, status, fact_card->>'stage' from stories order by id")),
                tuple(await self.conn.fetch("select id, status, attempts from llm_jobs order by id")),
                tuple(await self.conn.fetch("select id, status, planned_at from publications order by id")),
                len(self.sender.sent), len(self.bot.calls))

    async def settle(self, now: datetime, max_ticks: int = 12) -> int:
        """Проходы в момент now, пока что-то меняется; сколько проходов понадобилось."""
        assert now >= self.clock, "часы назад не идут"
        before = await self._state()
        for n in range(1, max_ticks + 1):
            await self.tick(now)
            after = await self._state()
            if after == before:
                return n
            before = after
        raise AssertionError(f"за {max_ticks} проходов цепочка не успокоилась")

    async def approve(self, it: Item, now: datetime) -> int:
        sid = await self.story(it)
        assert await approve_story(self.conn, sid, str(ADMIN), now, send=self.alerts)
        await self._snap()
        return sid

    async def publish_all(self) -> None:
        """Часы — к каждой запланированной публикации (через 30 с после её времени), пока они есть."""
        while at := await self.conn.fetchval("select min(planned_at) from publications where status = 'planned'"):
            await self.settle(max(self.clock, at + timedelta(seconds=30)))

    async def pubs(self, it: Item) -> list:
        return await self.conn.fetch(
            "select c.lang, c.id as channel, p.status, p.sent_at, p.permalink, p.loud from publications p"
            " join channels c on c.id = p.channel_id join drafts d on d.id = p.draft_id where d.story_id = $1"
            " order by c.lang", await self.story(it))


@pytest.fixture
async def chain(conn, tmp_path, monkeypatch):
    """Цепочка по умолчанию — на двух событиях; тест подменяет их вариантами через make_chain."""
    return await make_chain(conn, tmp_path, monkeypatch, (WORKOUT, BORSCHT))


async def make_chain(conn, tmp_path, monkeypatch, items) -> Chain:
    topics = tmp_path / "topics"
    topics.mkdir()
    shutil.copy(DEFAULTS, topics / "_defaults.yaml")
    write_topic(topics, topic_yaml(modules=MODULES))
    monkeypatch.setenv("IMAGES_DIR", str(tmp_path / "images"))
    fetcher, sender, alerts = LabFetcher(items), LabSender(), Alerts()
    deps = PublishDeps(send=sender, fetcher=fetcher, alert=alerts, mode="dry_run", test_chat_id=TEST_CHAT)
    w = worker.Worker(Pool(conn), fetcher, topics, None, Decimal("40"), alerts, deps, HardCap())
    await w.sync_passports(T0)
    (tid,) = w.topics
    # Прошлый запуск главреда по расписанию — вчера в 13:00 UTC (иначе первый проход сожжёт его пустым).
    await conn.execute("insert into chief_runs (topic_id, run_key, trigger, created_at)"
                       " values ($1, 'slot:2026-11-01T13:00Z', 'slot', $2)", tid, T0 - timedelta(hours=13, minutes=50))
    c = Chain(conn, w, None, sender, FakeBot(), alerts, tid, items)
    c.brain = w.client = Brain(conn, {"filter": c.filter, "chief": c.chief, "edit": c.edit, "factcheck": c.factcheck,
                                      "read": c.read})
    return c


def test_steps_are_worker_tasks():
    assert set(STEPS) <= {name for name, _ in worker.TASKS}


async def test_a_happy_path_raw_to_published(chain):
    """A: одна история проходит всю цепочку, по сообщению на канал в тестовый чат, у каждого шага ИИ есть цена;
    второй проход (то же событие из другого источника, часы вперёд) ничего не дублирует."""
    await chain.seed(WORKOUT)
    await chain.settle(T0)
    await chain.settle(CHIEF_SLOT)
    sid = await chain.story(WORKOUT)
    assert chain.history[sid][-1] == "checked"
    cards = [c for c in chain.bot.calls if c[0] in ("send_message", "send_photo")]
    assert len(cards) == 1 and cards[0][1]["chat_id"] == ADMIN
    await chain.approve(WORKOUT, APPROVE)
    await chain.publish_all()

    assert chain.history[sid] == ["collected", "selected", "written", "checked", "approved", "published"]
    pubs = await chain.pubs(WORKOUT)
    channels = await chain.conn.fetch("select id, lang from channels where topic_id = $1 and platform = 'telegram'"
                                      " and active", chain.tid)
    assert sorted((p["lang"], p["channel"]) for p in pubs) == sorted((c["lang"], c["id"]) for c in channels)
    assert len(channels) == len(LANGS) and all(p["status"] == "sent" for p in pubs)
    assert all(p["permalink"].startswith("dryrun:") for p in pubs)
    assert len(chain.sender.sent) == len(LANGS) and {m["chat"] for m in chain.sender.sent} == {TEST_CHAT}
    assert sorted(m["html"] for m in chain.sender.sent) == sorted(WORKOUT.post(lang) for lang in LANGS)

    jobs = await chain.conn.fetch("select kind, status, cost_usd from llm_jobs order by id")
    assert [j["kind"] for j in jobs] == ["filter", "chief", "edit", "factcheck", "read", "edit"]
    assert all(j["status"] == "done" and j["cost_usd"] > 0 for j in jobs)

    counts = "select (select count(*) from stories), (select count(*) from drafts), (select count(*) from publications)," \
             " (select count(*) from llm_jobs)"
    before = tuple(await chain.conn.fetchrow(counts))
    raw = await chain.seed(WORKOUT, trust="idea", key="forum-copy")   # то же событие пересказал форум
    await chain.settle(chain.clock + timedelta(hours=1))
    assert tuple(await chain.conn.fetchrow(counts)) == before and len(chain.sender.sent) == len(LANGS)
    assert await chain.conn.fetchval("select story_id from raw_items where id = $1", raw) == sid
    assert chain.history[sid][-1] == "published"


async def test_b_urgent_overtakes_regular(chain):
    """B: срочное событие пришло позже обычного, но главред берёт его сразу, внеочередным запуском, всё идёт обычными
    запросами, и в каждом канале оно выходит раньше обычного."""
    await chain.seed(WORKOUT)
    await chain.seed(replace(BORSCHT, urgent=True))
    chain.items[BORSCHT.url] = replace(BORSCHT, urgent=True)
    await chain.settle(T0)
    regular, urgent = await chain.story(WORKOUT), await chain.story(BORSCHT)
    assert chain.history[urgent][-1] == "checked" and chain.history[regular] == ["collected"]
    assert {mode for kind, sid, mode in chain.brain.asked if kind != "filter" and sid in (urgent, None)} == {"sync"}
    await chain.settle(CHIEF_SLOT)
    assert chain.history[regular][-1] == "checked"
    assert {mode for kind, sid, mode in chain.brain.asked if sid == regular} == {"batch"}
    await chain.approve(WORKOUT, APPROVE)
    await chain.approve(BORSCHT, APPROVE)
    await chain.publish_all()
    first = {p["lang"]: p["sent_at"] for p in await chain.pubs(BORSCHT)}
    second = {p["lang"]: p["sent_at"] for p in await chain.pubs(WORKOUT)}
    assert set(first) == set(second) == set(LANGS)
    assert all(first[lang] < second[lang] for lang in LANGS)
    assert chain.history[urgent][-1] == chain.history[regular][-1] == "published"


async def test_b_spend_cap_mid_chain_holds_then_goes_on(chain):
    """B: потолок расхода достигнут посреди цепочки (дорогой ответ автора): проверка поста к ИИ не уходит, история
    ждёт в `written`; потолок подняли — цепочка идёт дальше."""
    chain.w.cap = HardCap(daily=Decimal("0.9"))
    chain.brain.usage["edit"] = 250_000                 # ≈ $0.5 в Batch: с запасом на пакеты в полёте — потолок
    await chain.seed(WORKOUT)
    await chain.settle(T0)
    await chain.settle(CHIEF_SLOT)
    sid = await chain.story(WORKOUT)
    asked = len(chain.brain.asked)
    assert chain.history[sid][-1] == "written"
    assert [r["status"] for r in await chain.conn.fetch(
        "select status from llm_jobs where story_id = $1 and kind in ('factcheck', 'read')", sid)] == ["queued"] * 2
    assert any(a.startswith("Потолок расхода ИИ") for a in chain.alerts)
    await chain.settle(CHIEF_SLOT + timedelta(minutes=30))
    assert len(chain.brain.asked) == asked and chain.history[sid][-1] == "written"
    chain.w.cap = HardCap(daily=Decimal("5"))
    await chain.settle(CHIEF_SLOT + timedelta(hours=1))
    assert chain.history[sid][-1] == "checked"


async def test_c_author_skip_discards(chain):
    """C: автор отвечает «интересного поста нет» — история `discarded`, проверки и карточки нет, служебная строка."""
    chain.items[WORKOUT.url] = replace(WORKOUT, author="skip")
    await chain.seed(WORKOUT)
    await chain.settle(T0)
    await chain.settle(CHIEF_SLOT)
    sid = await chain.story(WORKOUT)
    s = await chain.conn.fetchrow("select status, reason from stories where id = $1", sid)
    assert s["status"] == "discarded" and s["reason"] == "не вышла: автор — ничего нового для читателя"
    assert {kind for kind, _, _ in chain.brain.asked} == {"filter", "chief", "edit"}
    assert await chain.conn.fetchval("select count(*) from drafts") == 0 and chain.bot.calls == []
    assert await chain.conn.fetchval("select count(*) from alert_queue where key = $1", f"not_out:{sid}") == 1


async def test_c_author_answers_two_languages_of_four(chain):
    """C: автор вернул посты на 2 языках из 4 — повторы, потом задание в `error`, обработчик ошибки закрывает
    историю (`failed`), алерт ушёл."""
    chain.items[WORKOUT.url] = replace(WORKOUT, author="two_langs")
    await chain.seed(WORKOUT)
    await chain.settle(T0)
    await chain.settle(CHIEF_SLOT)
    sid = await chain.story(WORKOUT)
    job = await chain.conn.fetchrow("select status, attempts, error from llm_jobs where kind = 'edit'")
    assert (job["status"], job["attempts"]) == ("error", 3) and "es" in job["error"]
    assert [kind for kind, _, _ in chain.brain.asked].count("edit") == 3
    assert chain.history[sid][-1] == "failed" and await chain.conn.fetchval("select count(*) from drafts") == 0
    assert any(a.startswith("Задание ИИ #") and "(edit," in a for a in chain.alerts)


async def test_c_invented_quote_marked_but_checked(chain):
    """C: фактчекер привёл цитату, которой нет на странице: в `fact_card.failed` пометка, история всё равно у
    владельца (`checked`)."""
    chain.items[WORKOUT.url] = replace(WORKOUT, fake_quote=True)
    await chain.seed(WORKOUT)
    await chain.settle(T0)
    await chain.settle(CHIEF_SLOT)
    sid = await chain.story(WORKOUT)
    fact = json.loads(await chain.conn.fetchval("select fact_card from stories where id = $1", sid))
    assert chain.history[sid][-1] == "checked"
    assert any(x.startswith(f"факт «{WORKOUT.title}»") for x in fact["failed"]), fact["failed"]
