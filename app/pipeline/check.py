"""Проверка поста: два задания на историю, со свежим
контекстом и параллельно.

- `read` — читатели: видят только посты (как в ленте, без разметки) и на каждом языке пересказывают их другу и
  говорят, где споткнулись. Источника не видят: так видно, понял ли бы пост тот, кто его не читал.
- `factcheck` — фактчекер: материалы, как у автора, и посты; утверждения с дословной цитатой-опорой и адресом. Код
  только подтверждает, что цитата есть в тексте источника (`code_ok`); расхождения версий на языках. Факт и
  объяснение раздельно: объяснение — одна фраза автора о том, что факт значит для
  читателя; его опора — цитата факта, из которого оно следует; новых фактов в нём нет, за слова источника оно не
  выдаётся. У утверждения со
  ссылкой поста (`link`) цитата ищется на странице этой ссылки, и каждая ссылка поста должна получить такое
  подтверждение: на странице по ссылке написано то, что сказано рядом с ней.

Ответы копятся в `fact_card` (`readers`, `factcheck`). Пришли оба — итог `problems` (факты без опоры, расхождения,
числа карточки, технические пределы Telegram: разметка, подпись к картинке до 1024 знаков, ссылка) и следующий шаг: после первой проверки — правка автора с отзывом
читателей и фактчекера (всегда: оставить пост как есть решает автор), после повторной — владельцу (`edit.finalize`),
нерешённое — «не прошло». Задание не ответило — проверка идёт дальше без него, с пометкой.
"""
import json
import re
from datetime import datetime, timedelta, timezone

import asyncpg

from app.llm.jobs import HANDLERS, ON_ERROR, RetrySync, enqueue
from app.llm.prompts import factcheck_params, read_prompt, reader_params
from app.passport import Passport
from app.pipeline import edit
from app.pipeline.checks import link_issues, post_links, tech_issues, with_signature
from app.textutil import canonical_url, comparable, numbers_in, phrase_in_text

READ, FACTCHECK = "read", "factcheck"
EXPLANATIONS_MAX = 1   # фраз о том, что новость значит для читателя: следует из фактов, не выдаётся за слова источника
_KEYS = {READ: "readers", FACTCHECK: "factcheck"}


async def enqueue_checks(conn: asyncpg.Connection, p: Passport, s: asyncpg.Record, now: datetime) -> None:
    """`edit.CHECK_HOOK`: читатели и фактчекер на все посты истории (без подписи канала). Задание этого вида у
    истории уже падало — проверка идёт без него, с пометкой."""
    posts = await edit.current_posts(conn, p, s["id"])
    fact = json.loads(await conn.fetchval("SELECT fact_card FROM stories WHERE id = $1", s["id"]) or "{}")
    kw = {"story_id": s["id"], "lang": None, **edit.job_mode(p, s, fact),
          "deadline_at": now + timedelta(minutes=p.post_types[s["post_type"]].deadline_minutes)}
    jobs = {FACTCHECK: factcheck_params(p, await edit.job_materials(conn, s["id"]), posts,
                                        await edit.primary_date(conn, s)),
            READ: reader_params(p, posts)}
    missing = [kind for kind, params in jobs.items() if await enqueue(conn, kind, params=params, **kw) is None]
    for kind in missing:
        await _store(conn, s["id"], _KEYS[kind], {"error": "задание у этой истории уже падало"})


SUPPORTED = ("confirmed", "explanation")   # статусы, которым нужна цитата-опора: факт и объяснение из факта


def verified(out: dict, materials: str) -> dict:
    """Ответ фактчекера с `code_ok` у каждого утверждения: confirmed или explanation (объяснение автора — его опора
    тоже цитата, факт, из которого оно следует) и цитата дословно есть в тексте источника по адресу утверждения
    (адреса нет среди источников — где угодно в материалах). У утверждения со ссылкой поста (`link`) — только на
    странице этой ссылки, и это страница, которую цепочка прочитала (`edit.link_sources`). Утверждения без текста —
    пустые заглушки — отброшены."""
    texts, linked = edit.source_texts(materials), edit.link_sources(materials)
    claims = []
    for c in out["claims"]:
        if not isinstance(c, dict) or not str(c.get("claim") or "").strip():
            continue
        c = dict(c)
        quote, link = str(c.get("quote") or ""), str(c.get("link") or "").strip()
        supported = c.get("status") in SUPPORTED
        if link:
            page = linked.get(canonical_url(link))
            c["code_ok"] = supported and page is not None and edit.quote_found(quote, page[1])
            if supported and not c["code_ok"]:
                c["why"] = c.get("why") or ("ссылка ведёт не на прочитанную страницу" if page is None
                                            else "на странице по ссылке код не нашёл цитату-опору")
        else:
            text = texts.get(canonical_url(str(c.get("url") or ""))) or materials
            c["code_ok"] = supported and edit.quote_found(quote, text)
        if c["code_ok"] and c.get("status") == "explanation" and (extra := not_in_materials(c["claim"], materials)):
            c["code_ok"] = False
            c["why"] = f"{NOT_IN_MATERIALS}: " + ", ".join(extra)
        claims.append(c)
    return {"claims": claims, "mismatch": [str(x) for x in out.get("mismatch") or []]}


_NAME = re.compile(r"\b[A-Z][\w.+-]*[A-Za-z0-9]")   # имя латиницей: компания, продукт, сервис
NOT_IN_MATERIALS = "в объяснении то, чего нет в материалах"   # начало причины: объяснение отброшено за числа и имена


def not_in_materials(claim: str, materials: str) -> list[str]:
    """Числа и имена латиницей из объяснения, которых нет в материалах: объяснение новых фактов не добавляет."""
    text = comparable(materials).casefold()
    names = [m.group(0) for m in _NAME.finditer(comparable(claim)) if m.group(0).casefold() not in text]
    return sorted(numbers_in(claim) - numbers_in(materials)) + list(dict.fromkeys(names))


def key_phrase(claims: list[dict], primary_url: str | None, primary: str) -> str | None:
    """Подтверждённая цитата из первоисточника, которая дословно есть в его тексте, — для скриншота страницы."""
    return next((c["quote"] for c in claims if c.get("code_ok") and c.get("quote")
                 and canonical_url(str(c.get("url") or "")) == canonical_url(primary_url or "")
                 and phrase_in_text(c["quote"], primary)), None)


async def apply_factcheck(conn: asyncpg.Connection, job: asyncpg.Record, out: dict) -> None:
    if not isinstance(out.get("claims"), list):
        raise ValueError("фактчекер: нет claims")   # повтор задания
    fc = verified(out, await edit.job_materials(conn, job["story_id"]))
    if not fc["claims"]:   # пустой ответ (бывал в Batch): один повтор обычным запросом, дальше — без фактчекера
        if not job["attempts"]:
            raise RetrySync("фактчекер: ни одного утверждения")
        fc = {"error": "пустой ответ"}
    await _store(conn, job["story_id"], "factcheck", fc)


async def apply_read(conn: asyncpg.Connection, job: asyncpg.Record, out: dict) -> None:
    if not out or not all(isinstance(v, dict) and str(v.get("retell") or "").strip() for v in out.values()):
        raise ValueError("читатели: нет пересказа")   # повтор задания
    await _store(conn, job["story_id"], "readers", out)


async def _store(conn: asyncpg.Connection, story_id: int, key: str, value: dict) -> None:
    """Ответ проверки → `fact_card[key]`; есть оба ответа — следующий шаг. Опоздавший ответ (история уже ушла
    дальше) не применяется."""
    s = await conn.fetchrow(edit._STORY, story_id)
    fact = json.loads(s["fact_card"]) if s is not None and s["fact_card"] else {}
    if s is None or s["status"] != "written" or fact.get("stage") not in (edit.CHECK, edit.RECHECK):
        return
    p = edit.PASSPORTS.get(s["slug"])
    if p is None or s["post_type"] not in p.post_types:
        raise RuntimeError(f"тема {s['slug']}: паспорт ещё не загружен или нет типа {s['post_type']!r}")
    fact[key] = value
    if "factcheck" not in fact or "readers" not in fact:
        await conn.execute("UPDATE stories SET fact_card = $2::jsonb, updated_at = now() WHERE id = $1",
                           s["id"], json.dumps(fact, ensure_ascii=False))
        return
    materials = await edit.job_materials(conn, s["id"])
    primary = edit._PRIMARY.search(materials)
    fact["key_phrase"] = key_phrase(fact["factcheck"].get("claims") or [], s["primary_url"],
                                    primary.group(1) if primary else "")
    fact["links"] = await link_problems(conn, p, s["id"], fact)
    fact["problems"] = await problems(conn, p, s["id"], fact) + fact["links"]
    if fact["stage"] == edit.RECHECK:
        await edit.finalize(conn, s["id"], fact, [])
    elif await edit.revise(conn, p, s, {**fact, "stage": edit.REVISE}, feedback(p, fact),
                           datetime.now(timezone.utc)) is None:
        await edit.finalize(conn, s["id"], fact, ["правку поставить не удалось: задание автора уже падало"])


def factcheck_problems(fc: dict) -> list[str]:
    """Что не прошло у фактчекера (ответ после `verified`): не ответил, факты и объяснения без опоры, лишние
    объяснения, расхождения версий. Общая часть для конвейера и прогона tools/tune.py."""
    out = [f"фактчекер не ответил ({fc['error']})"] if "error" in fc else []
    explained = 0
    for c in fc.get("claims") or []:
        if c.get("status") == "explanation" and c["code_ok"]:
            explained += 1
            if explained > EXPLANATIONS_MAX:   # автору — одна фраза о том, что новость значит для читателя
                out.append(f"объяснение «{c.get('claim')}»: объяснений больше одного — оставь одно, это вычеркни")
            continue
        if not c["code_ok"]:
            why = c.get("why") or ("" if c.get("status") not in SUPPORTED else "цитату-опору код не нашёл в источнике")
            out.append(("объяснение" if c.get("status") == "explanation" else "факт") + f" «{c.get('claim')}»"
                       + (" — слух без пометки" if c.get("status") == "rumor" else "") + (f": {why}" if why else ""))
    return out + [f"версии расходятся: {m}" for m in fc.get("mismatch") or []]


def post_problems(p: Passport, fact: dict, posts: dict[str, str], primary_url: str | None) -> list[str]:
    """Что не прошло проверку (`fact`: factcheck, readers, card; posts — без подписи канала): ответов нет, факты без
    опоры, расхождения версий, числа карточки, пределы Telegram (с подписью канала). Общая часть конвейера и прогона
    tools/tune.py."""
    out = factcheck_problems(fact["factcheck"])
    if "error" in fact["readers"]:
        out.append(f"читатели не ответили ({fact['readers']['error']})")
    out += edit.card_issues(fact.get("card"), posts)
    for lang in (x for x in p.languages if x in posts):
        html = with_signature(posts[lang], p.signature(lang))
        out += [f"{lang.upper()}: {x}" for x in tech_issues(html, primary_url)]
    return out


def link_remarks(p: Passport, posts: dict[str, str], allowed: set[str], claims: list[dict]) -> list[str]:
    """Замечания к ссылкам: адрес не на прочитанную страницу или ссылок больше трёх (код, по каждому языку) и ссылки
    первой версии поста, для которых фактчекер не нашёл на их странице сказанного рядом. Правку автор получает с ними;
    после проверки их не помечают «не прошло» — плохие ссылки убирает `edit.finish_links`. Общая часть конвейера и
    прогона tools/tune.py."""
    out = [f"{lang.upper()}: {x}" for lang in p.languages if lang in posts for x in link_issues(posts[lang], allowed)]
    if (confirmed := edit.confirmed_links(claims)) is not None:   # фактчекер ответил, и в ответе есть поле link
        first = next((posts[lang] for lang in p.languages if lang in posts), "")
        out += [f"ссылка {h}: фактчекер не нашёл на её странице того, что сказано в посте рядом с ней — поставь ссылку "
                "на слова, которые там написаны, или убери её" for h in post_links(first)
                if canonical_url(h) not in confirmed]
    return out


async def problems(conn: asyncpg.Connection, p: Passport, story_id: int, fact: dict) -> list[str]:
    s = await conn.fetchrow("SELECT primary_url FROM stories WHERE id = $1", story_id)
    return post_problems(p, fact, await edit.current_posts(conn, p, story_id), s["primary_url"])


async def link_problems(conn: asyncpg.Connection, p: Passport, story_id: int, fact: dict) -> list[str]:
    allowed = set(edit.link_sources(await edit.job_materials(conn, story_id)))
    return link_remarks(p, await edit.current_posts(conn, p, story_id), allowed,
                        fact["factcheck"].get("claims") or [])


def feedback(p: Passport, fact: dict) -> str:
    """Отзыв для правки автора: пересказы и запинки читателей по языкам и что нашли фактчекер и код."""
    readers = fact["readers"]
    lines = ["Читатели (материалов не видели):"]
    if "error" in readers:
        lines.append("- не ответили")
    for lang in p.languages:
        if isinstance(r := readers.get(lang), dict):
            lines += [f"[{lang}] пересказ: {r.get('retell')}", f"[{lang}] споткнулся: {r.get('stumbles')}"]
    lines += ["", "Фактчекер и проверка кодом:"] + ([f"- {x}" for x in fact["problems"]] or ["- замечаний нет"])
    return "\n".join(lines + ["", read_prompt("revise")])


async def _on_error(conn: asyncpg.Connection, job: asyncpg.Record, error: str) -> None:
    """Задание проверки не ответило — проверка идёт дальше без него, с пометкой."""
    if job["story_id"] is not None:
        await _store(conn, job["story_id"], _KEYS[job["kind"]], {"error": error})


HANDLERS[FACTCHECK] = apply_factcheck
HANDLERS[READ] = apply_read
ON_ERROR[FACTCHECK] = _on_error
ON_ERROR[READ] = _on_error
edit.CHECK_HOOK = enqueue_checks
