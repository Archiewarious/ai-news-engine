"""Сборка запросов к Claude: общая основа из prompts/*.md + файлы темы.

Постоянная часть (основа, промпт темы, типы постов) — в `system`, последний блок помечен для кэша на 1 ч (пакеты
обрабатываются в любом порядке); изменяемая (история, сырьё, недавние заголовки) — в сообщении пользователя.
"""
import json
from datetime import date, datetime, timezone
from pathlib import Path

from app.llm.schemas import (FACTCHECK_SCHEMA, author_schema, chief_schema, reader_schema, report_schema,
                              select_schema)
from app.passport import Passport, read_topic_file
from app.textutil import strip_html

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
CACHE_1H = {"type": "ephemeral", "ttl": "1h"}


def read_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


def urgent_types(p: Passport) -> str:
    """Для раздела темы: какие типы постов бывают срочными (can_be_urgent); остальным код всё равно снимет urgent."""
    names = [n for n, t in p.post_types.items() if t.can_be_urgent]
    if not names:
        return "Срочных историй в теме нет: urgent всегда false."
    return f"Срочными бывают только истории типов: {', '.join(names)}. У остальных типов urgent всегда false."


FILTER_EXCERPT_CHARS = 800   # выдержка одного сырья для фильтра: «по теме или шум» решается по началу текста


def select_params(p: Passport, story: dict, items: list[dict], *, today: date | None = None) -> dict:
    """Запрос фильтра (шаг `select`): по теме или шум. story: id, title; items: source, trust, url, title, text,
    published_at; today — сегодняшняя дата (UTC). Что по теме — в `prompts/interest.md` темы."""
    topic = read_topic_file(p, "prompts/interest.md").strip()
    today = today or datetime.now(timezone.utc).date()
    parts = [f"Сегодня: {today.isoformat()} (UTC)", f"Запись #{story['id']}: {story['title']}", "",
             "Выдержки из источников:"]
    for i, it in enumerate(items, 1):
        parts += ["", "<item>",
                  f"[{i}] {it['source']} (доверие: {it['trust']}, дата: {it.get('published_at') or 'нет'})",
                  f"Заголовок: {it.get('title') or ''}", (it.get("text") or "")[:FILTER_EXCERPT_CHARS], "</item>"]
    return {
        "model": p.models["select"]["model"],
        "max_tokens": 1024,
        "system": [{"type": "text", "text": read_prompt("select")},
                   {"type": "text", "text": topic, "cache_control": CACHE_1H}],
        "messages": [{"role": "user", "content": "\n".join(parts)}],
        "output_config": {"effort": p.models["select"]["effort"],
                          "format": {"type": "json_schema", "schema": select_schema()}},
    }


CHIEF_EXCERPT_CHARS = 260    # выдержка кандидата для главреда
CHIEF_SOURCES_MAX = 5        # источников кандидата в строке


def _one_line(text: str, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def age_text(at: datetime | None, now: datetime) -> str:
    """Сколько прошло от `at` до `now`: «меньше часа», «5 ч», «3 дн»; нет времени — «нет»."""
    if at is None:
        return "нет"
    hours = max(0.0, (now - at).total_seconds() / 3600)
    return "меньше часа" if hours < 1 else f"{round(hours)} ч" if hours < 48 else f"{round(hours / 24)} дн"


def candidate_line(c: dict, now: datetime) -> str:
    """Кандидат главреда: `id | источники (доверие) | заголовок`, ниже выдержка и возраст события. c: id, title,
    sources — [(имя, доверие)] по убыванию доверия, excerpt, first_seen — когда о событии впервые заговорили в любом
    источнике, first_hand — когда вышел первоисточник (official/primary) или None; время считает код по сырью."""
    seen = list(dict.fromkeys(c["sources"]))
    shown = ", ".join(f"{name} ({trust})" for name, trust in seen[:CHIEF_SOURCES_MAX])
    if len(seen) > CHIEF_SOURCES_MAX:
        shown += f" и ещё {len(seen) - CHIEF_SOURCES_MAX}"
    if (n := len(c["sources"])) > 1:
        shown += f" — записей: {n}"
    first_hand = f"{age_text(c['first_hand'], now)} назад" if c.get("first_hand") else "нет"
    return (f"{c['id']} | {shown} | {_one_line(c['title'], 200)}\n   {_one_line(c['excerpt'], CHIEF_EXCERPT_CHARS)}\n"
            f"   возраст: впервые заговорили {age_text(c.get('first_seen'), now)} назад; первоисточник вышел {first_hand}")


ALREADY_LABELS = {"selected": "выбрано, ещё не написано", "written": "пишется", "checked": "у владельца",
                  "approved": "одобрено, ждёт слота", "published": "вышло"}


def already_line(r: dict) -> str:
    """Строка «уже вышло или в работе»: статус и время (вышло — время публикации, в работе — время выбора)."""
    return f"- {ALREADY_LABELS.get(r['status'], r['status'])} {r['at']:%d.%m %H:%M} UTC: {_one_line(r['line'], 160)}"


def capacity_line(p: Passport, capacity: int | None, now: datetime) -> str:
    """Ёмкость дня для главреда: сколько несрочных историй автор ещё напишет сегодня и сколько запусков впереди."""
    if capacity is None:
        return ""
    later = [t for t in p.module("chief")["times"] if t > f"{now.astimezone(timezone.utc):%H:%M}"]
    return (f"Автор пишет до {p.module('edit')['max_written_per_day']} несрочных историй в сутки (UTC); сегодня "
            f"напишет ещё {capacity}" + ("" if capacity else " — несрочное сегодня не выйдет, выбирай только срочное")
            + ". Несрочных выбирай не больше этого; что не выбрано, останется кандидатом. "
            + (f"Запуски сегодня ещё в {', '.join(later)} UTC: важное, что может выйти позже, тоже займёт место."
               if later else "Сегодня это последний запуск."))


def chief_params(p: Passport, candidates: list[dict], already: list[dict], picked: list[dict], *, now: datetime,
                 trigger: str, capacity: int | None = None) -> dict:
    """Запрос главреда. candidates — см. candidate_line; already — что уже вышло или в работе: line, status, at;
    picked — прошлые выборы главреда за окно: title, loud, at. trigger — `slot` (по расписанию) или `urgent`.
    capacity — ёмкость дня (`edit.capacity`), None — тема без автора.
    system = основа главреда + раздел темы (`prompts/chief.md`, кэш 1 ч); остальное — в сообщении."""
    cfg = p.module("chief")
    tg = [c for c in p.channels if c.platform == "telegram" and c.active] or p.channels
    topic = (read_topic_file(p, "prompts/chief.md").strip()
             + f"\n\n## Типы постов темы\n\n{', '.join(p.post_types)}.\n\n" + urgent_types(p))
    parts = [f"Сейчас: {now.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC. "
             + ("Запуск по расписанию." if trigger == "slot" else
                "Внеочередной запуск: среди кандидатов есть возможно срочная история из быстрого источника."),
             f"Канал выпускает за сутки: со звуком до {max(c.max_loud_per_day for c in tg)}, тихих до "
             f"{max(c.max_silent_per_day for c in tg)}, всего до {max(c.max_per_day for c in tg)}; срочное лимитом "
             f"не считается. В этом запуске выбери не больше {cfg['max_picks']} историй."]
    if line := capacity_line(p, capacity, now):
        parts.append(line)
    parts += ["", f"Уже выбрано главредом за последние {cfg['window_hours']} ч (повторно не выбирай):"]
    parts += [f"- {r['at']:%H:%M} UTC, {'со звуком' if r['loud'] else 'тихо'}: {_one_line(r['title'], 160)}"
              for r in picked] or ["нет"]
    parts += ["", "Уже вышло или в работе у конвейера за неделю (статус, время; «выбрано, ещё не написано» — "
              "ещё не вышло):"]
    parts += [already_line(r) for r in already] or ["нет"]
    parts += ["", f"Кандидаты за последние {cfg['window_hours']} ч, историй: {len(candidates)}",
              "(id | источники (доверие) | заголовок, ниже выдержка и возраст)", ""]
    parts += [candidate_line(c, now) for c in candidates]
    return {
        "model": p.models["chief"]["model"],
        "max_tokens": 8000,
        "system": [{"type": "text", "text": read_prompt("chief")},
                   {"type": "text", "text": topic, "cache_control": CACHE_1H}],
        "messages": [{"role": "user", "content": "\n".join(parts)}],
        "output_config": {"effort": p.models["chief"]["effort"],
                          "format": {"type": "json_schema", "schema": chief_schema(list(p.post_types))}},
    }


LANG_NAMES = {"uk": "украинский", "ru": "русский", "es": "испанский", "en": "английский"}


# --- Текст поста: автор пишет все языки темы, читатели пересказывают пост, не видя источника, фактчекер
# сверяет утверждения с материалами.

VOICE = "prompts/channel.md"     # канал и его читатели — у автора и репортёра
SAMPLES = "prompts/samples.md"   # посты, которые одобрил владелец, — образец уровня для автора


def channel_voice(p: Passport) -> str:
    """Раздел «Канал» темы. Одно место: если он переедет, меняется только здесь."""
    return read_topic_file(p, VOICE).strip() if (p.dir / VOICE).is_file() else ""


def _system(p: Passport, base: str) -> list[dict]:
    system = [{"type": "text", "text": read_prompt(base)}]
    if voice := channel_voice(p):
        system.append({"type": "text", "text": voice})
    system[-1]["cache_control"] = CACHE_1H
    return system


def _published(day: date | None) -> str:
    return f"Первоисточник опубликован: {day.isoformat() if day else 'дата неизвестна'}"


def type_line(p: Passport, post_type: str) -> str:
    """Тип поста для автора: имя, что это за тип (`description` паспорта; шаблоны автор не читает) и цель длины."""
    pt = p.post_types[post_type]
    return (f"Тип поста: {post_type}" + (f" — {pt.description}" if pt.description else "")
            + f" Длина — около {pt.tg_target_chars} знаков.")


def brief_lines(brief: dict | None) -> list[str]:
    """Задание главреда автору: угол, чем история интересна читателю, опоздало ли событие."""
    lines = [f"- {name}: {' '.join(str(brief.get(key) or '').split())}"
             for key, name in (("angle", "угол"), ("why", "чем интересно читателю")) if brief and brief.get(key)]
    if brief and brief.get("late"):
        lines.append("- опоздало: о событии говорят больше суток — подай его как разбор или «если пропустили», "
                     "с тем, что в нём нового")
    return ["Задание главреда:", *lines] if lines else []


def author_params(p: Passport, post_type: str, materials: str, published: date | None,
                  previous: dict | None = None, feedback: str = "", links: list[str] = (),
                  brief: dict | None = None) -> dict:
    """Запрос автора: все языки темы одним ответом. materials — блок <materials>, published — дата первоисточника,
    если знаем, links — адреса, на которые пост может ссылаться (первый — первоисточник), brief — задание главреда
    (angle, why, late). previous и feedback — прошлый ответ (посты без подписи и карточка) и что о нём сказали
    читатели, фактчекер или владелец: это правка, а не новый пост."""
    parts = [f"Языки: {', '.join(p.languages)}", type_line(p, post_type), *brief_lines(brief), _published(published),
             "", materials]
    if links:
        parts += ["", "Ссылки для поста — только эти страницы (их открыли и прочитали), первая — первоисточник:",
                  *[f"- {u}" for u in links]]
    if previous is not None:
        parts += ["", "Твой прошлый ответ:", "<previous>", json.dumps(previous, ensure_ascii=False), "</previous>",
                  "", feedback]
    m = p.models["edit"]
    system = _system(p, "author")
    if (p.dir / SAMPLES).is_file():
        system.append({"type": "text", "text": read_topic_file(p, SAMPLES).strip(), "cache_control": CACHE_1H})
    return {
        "model": m["model"],
        "max_tokens": 16000,
        "system": system,
        "messages": [{"role": "user", "content": "\n".join(parts)}],
        "output_config": {"effort": m["effort"], "format": {"type": "json_schema",
                                                             "schema": author_schema(p.languages)}},
    }


def _posts(p: Passport, posts: dict[str, str], plain: bool) -> list[str]:
    return [f'<post lang="{lang}">\n{strip_html(posts[lang]).strip() if plain else posts[lang]}\n</post>'
            for lang in p.languages if lang in posts]


def factcheck_params(p: Passport, materials: str, posts: dict[str, str], published: date | None) -> dict:
    """Запрос фактчекера: дата первоисточника и материалы, как у автора, и посты на всех языках (без подписи
    канала)."""
    m = p.models["factcheck"]
    return {
        "model": m["model"],
        "max_tokens": 16000,
        "system": [{"type": "text", "text": read_prompt("factcheck"), "cache_control": CACHE_1H}],
        "messages": [{"role": "user", "content": "\n".join([_published(published), "", materials, "", "Пост:"]
                                                             + _posts(p, posts, False))}],
        "output_config": {"effort": m["effort"], "format": {"type": "json_schema", "schema": FACTCHECK_SCHEMA}},
    }


def reader_params(p: Passport, posts: dict[str, str]) -> dict:
    """Запрос читателей: только посты, как их видно в ленте (без разметки), — источника читатели не видят."""
    m = p.models["read"]
    return {
        "model": m["model"],
        "max_tokens": 8000,
        "system": [{"type": "text", "text": read_prompt("reader"), "cache_control": CACHE_1H}],
        "messages": [{"role": "user", "content": "\n".join(_posts(p, posts, True))}],
        "output_config": {"effort": m["effort"], "format": {"type": "json_schema",
                                                             "schema": reader_schema([x for x in p.languages
                                                                                      if x in posts])}},
    }


# Серверные инструменты репортёра: прямые вызовы, без dynamic filtering — с ним
# Sonnet 5.5 падал на invalid_tool_input; страница до 30K токенов — иначе длинный документ (S-1) обрезается.
REPORT_TOOLS = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 4, "allowed_callers": ["direct"]},
                {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 3, "max_content_tokens": 30_000,
                 "allowed_callers": ["direct"]}]


def report_params(p: Passport, post_type: str, question: str, materials: str, *, today: date,
                  followup: str = "", primary: str | None = None) -> dict:
    """Запрос репортёра: вопрос главреда и материалы истории коротко (начало первоисточника, другие источники со
    ссылками). system = основа репортёра + голос канала (кто читатель), как у редактора. followup — второй шаг:
    прошлый ответ и фрагменты длинных документов, которые нашёл код; тогда без инструментов. primary — первоисточника
    нет, найди его (что просил главред, может быть пусто)."""
    parts = [f"Сегодня: {today.isoformat()}", f"Тип поста: {post_type}",
             f"Вопрос главреда: {question or 'нет — нужен только первоисточник'}"]
    if primary is not None:
        parts.append(f"Первоисточника в материалах нет — найди его (раздел «Первоисточник»). Главред просил: "
                     f"{primary or 'не назвал'}")
    parts += ["", materials]
    m = p.models["report"]
    params = {
        "model": m["model"],
        "max_tokens": 16000,
        "system": _system(p, "reporter"),
        "tools": REPORT_TOOLS,
        "messages": [{"role": "user", "content": "\n".join(parts + ([followup] if followup else []))}],
        "output_config": {"effort": m["effort"], "format": {"type": "json_schema", "schema": report_schema()}},
    }
    if followup:
        del params["tools"]
    return params
