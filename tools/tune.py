"""Прогон «до и после» текста поста вне конвейера: автор → читатели и фактчекер → правка → проверка ещё раз,
если правка изменила пост. Запросы те же, что строит конвейер (`app.llm.prompts`, тема из topics/), с заданием
главреда; ответы разбирает тот же код (`app.pipeline.check`); база и бот не нужны. Материалы — экспорт историй
tools/export_stories.py (story_<id>.json).

    docker compose run --rm -v "$PWD/tools:/srv/tools:ro" worker \
        python -m tools.tune /srv/logs/export /srv/logs/tune 581 692 --limit-usd=2 [--slug=ai]

Шаги — те же, что у конвейера, общим кодом: ссылки для поста (`edit.post_link_urls`), замечания проверки и к ссылкам
(`check.post_problems`, `check.link_remarks`), предел длины правки (`edit.length_limits`, `limits_note`; одна попытка
сократить), чистка ссылок перед владельцем (`edit.links_to_drop`, без сетевой проверки). Изменение страницы, которое
после пересборки не новость (экспорт: no_news), — «поста нет — верно», без запросов.

Истории — по одной, обычными запросами (по полной цене). Расход за прогон дошёл до --limit-usd — новых историй не
начинает (начатая доводится до конца). AI_PAUSED не смотрит: прогон запускает владелец сам. Пишет <результат>/<id>.json:
откуда материалы (materials_source), посты конвейера «до» (из экспорта) и прогона «после», пересказы читателей,
«не прошло», убранные ссылки, есть ли ссылка на первоисточник, факты без опоры «до» (проверка конвейера из экспорта)
и «после», объяснения, которые код отбросил за числа и имена латиницей, цену; <результат>/spent.json — расход прогона
(его продолжает tools/judge.py); печатает то же на языке, который владелец читает первым.
"""
import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

import anthropic

from app.llm.costs import cost_usd
from app.llm.pause import ai_paused
from app.llm.prompts import author_params, factcheck_params, reader_params
from app.passport import load_passport
from app.pipeline import check, edit
from app.pipeline.checks import drop_links, post_links
from app.textutil import canonical_url

ROOT = Path(__file__).resolve().parents[1]


class Run:
    """Запросы к API с учётом цены: `spent` — за весь прогон."""

    def __init__(self, client):
        self.client, self.spent = client, 0.0

    async def ask(self, params: dict) -> dict:
        async with self.client.messages.stream(**params) as s:
            msg = await s.get_final_message()
        self.spent += float(cost_usd(params["model"], msg.usage.model_dump(), batch=False))
        return json.loads(next(b.text for b in reversed(msg.content) if b.type == "text"))


def load_story(data: Path, sid: int) -> tuple[dict, date | None]:
    st = json.loads((data / f"story_{sid}.json").read_text(encoding="utf-8"))
    return st, date.fromisoformat(st["primary_date"]) if st.get("primary_date") else None


async def checks(run: Run, p, mats: str, day: date | None, posts: dict[str, str], primary_url: str, cards) -> dict:
    """Читатели и фактчекер; замечания — тем же кодом, что в конвейере (`check._store`)."""
    fc, rd = await asyncio.gather(run.ask(factcheck_params(p, mats, posts, day)), run.ask(reader_params(p, posts)))
    fact = {"factcheck": check.verified(fc, mats), "readers": rd, "card": cards}
    fact["links"] = check.link_remarks(p, posts, set(edit.link_sources(mats)), fact["factcheck"]["claims"])
    fact["problems"] = check.post_problems(p, fact, posts, primary_url) + fact["links"]
    return fact


def unresolved_facts(fc: dict | None) -> list[str] | None:
    """Факты без опоры после проверки кода (объяснения не в счёт); None — проверки нет (старая карточка, не проверяли)."""
    if not isinstance(fc, dict) or not isinstance(fc.get("claims"), list):
        return None
    return [str(c.get("claim")) for c in fc["claims"] if c.get("status") != "explanation" and not c.get("code_ok")]


def dropped_explanations(*fcs: dict | None) -> list[dict]:
    """Объяснения, которые код отбросил за числа и имена латиницей, которых нет в материалах (`check.not_in_materials`)
    — владелец смотрит, законные ли."""
    out: dict[str, str] = {}
    for fc in fcs:
        for c in (fc or {}).get("claims") or []:
            if c.get("status") == "explanation" and str(c.get("why") or "").startswith(check.NOT_IN_MATERIALS):
                out.setdefault(str(c.get("claim")), c["why"])
    return [{"claim": k, "why": v} for k, v in out.items()]


def _posts(out: dict, p) -> dict[str, str]:
    return {lang: str(out["posts"][lang]).strip() for lang in p.languages}


async def story(run: Run, p, st: dict, day: date | None) -> dict:
    """Одна история так же, как в конвейере: автор с заданием главреда и ссылками для поста, проверка, правка с
    пределом длины (одна попытка сократить, не вышло — текст до правки, если он короче), проверка правки, чистка
    ссылок перед владельцем (без сетевой проверки)."""
    res = {"id": st["id"], "title": st["title"], "materials_source": st.get("materials_source", "old"),
           "brief": st.get("brief"), "before": st.get("posts") or {}}
    if st.get("no_news"):   # пересобранное изменение страницы — не новость: поста нет, и это верно
        return {**res, "skip": "", "no_news": True, "verdict": "поста нет — верно", "cost_usd": 0.0}
    spent, pt, mats, brief = run.spent, st["post_type"], st["materials"], st.get("brief")
    links, primary_url = edit.post_link_urls(mats), st["primary_url"]
    out = await run.ask(author_params(p, pt, mats, day, brief=brief, links=links))
    res["skip"] = out["skip"]
    if not out["skip"].strip():
        first = _posts(out, p)
        res["first"] = first
        fact = await checks(run, p, mats, day, first, primary_url, out["card"])
        res["first_check"] = fact
        limits = edit.length_limits(p, first, owner=False)
        again = await run.ask(author_params(p, pt, mats, day, {"posts": first, "card": out["card"]},
                                            check.feedback(p, fact) + edit.limits_note(limits), links=links,
                                            brief=brief))
        posts, cards = _posts(again, p), again["card"]
        if over := edit.over_limits(p, posts, limits):   # одна попытка сократить, как в edit.apply_edit
            short = await run.ask(author_params(p, pt, mats, day, {"posts": posts, "card": cards},
                                                edit.shorten_feedback(over, limits) + edit.limits_note(limits),
                                                links=links, brief=brief))
            posts, cards = _posts(short, p), short["card"]
            if over := edit.over_limits(p, posts, limits):
                posts = edit.keep_shorter(p, posts, first, over)
        res["changed"] = posts != first or cards != out["card"]
        res["after"] = posts if res["changed"] else first
        if res["changed"]:
            res["final_check"] = await checks(run, p, mats, day, posts, primary_url, cards)
        last = res.get("final_check") or fact
        why, hrefs = await edit.links_to_drop([res["after"][lang] for lang in p.languages], primary_url,
                                              set(edit.link_sources(mats)), last["factcheck"]["claims"])
        res["after"] = {lang: drop_links(body, set(why)) for lang, body in res["after"].items()}
        res["links_removed"] = [{"url": hrefs[k], "why": w} for k, w in why.items()]
        res["failed"] = [x for x in last["problems"] if x not in last["links"]] + (
            [f"ссылка на первоисточник убрана: {why[canonical_url(primary_url)]}"]
            if primary_url and canonical_url(primary_url) in why else []) + edit.primary_unsupported(
                last["factcheck"]["claims"], primary_url, hrefs, why)
        res["has_primary_link"] = {lang: bool(primary_url) and canonical_url(primary_url) in {
            canonical_url(h) for h in post_links(body)} for lang, body in res["after"].items()}
        res["unresolved"] = {"before": unresolved_facts(st.get("before_factcheck")),
                             "after": unresolved_facts(last["factcheck"])}
        res["explanations_dropped"] = dropped_explanations(fact["factcheck"],
                                                           (res.get("final_check") or {}).get("factcheck"))
    res["cost_usd"] = round(run.spent - spent, 4)
    return res


def _count(facts: list[str] | None) -> str:
    return "нет данных" if facts is None else str(len(facts))


def show(r: dict, lang: str) -> str:
    head = f"=== {r['id']} {r['title']} [материалы: {r['materials_source']}]"
    if r.get("no_news"):
        return f"{head}: нового на странице нет — {r['verdict']}"
    if r["skip"].strip():
        return f"{head}: отказ — {r['skip']} (${r['cost_usd']})"
    last = r.get("final_check") or r["first_check"]
    reader = last["readers"].get(lang) or {}
    revision = "изменила пост" if r["changed"] else "без изменений"
    return "\n".join([f"{head} (${r['cost_usd']}, правка {revision})",
                      "--- до:", r["before"].get(lang) or "(поста не было)", "--- после:", r["after"][lang],
                      "--- читатель понял: " + str(reader.get("retell")),
                      "--- споткнулся: " + str(reader.get("stumbles")),
                      "--- не прошло: " + ("; ".join(r["failed"]) or "ничего"),
                      "--- факты без опоры: до " + _count(r["unresolved"]["before"]) + ", после "
                      + _count(r["unresolved"]["after"]),
                      "--- убраны ссылки: " + ("; ".join(f"{x['url']} ({x['why']})" for x in r["links_removed"])
                                               or "нет")])


async def run_all(client, p, data: Path, out: Path, ids: list[int], limit_usd: float | None) -> list[dict]:
    """Истории по одной; расход дошёл до limit_usd — новых не начинает."""
    out.mkdir(parents=True, exist_ok=True)
    run, results = Run(client), []
    lang = next((x for x in os.environ.get("OWNER_LANGS", "").split(",") if x.strip() in p.languages), p.languages[0])
    spent = out / "spent.json"   # после каждой истории: прогон упал посреди — судья всё равно знает расход
    spent.write_text(json.dumps({"tune_usd": 0.0}), encoding="utf-8")
    for sid in ids:
        if limit_usd is not None and run.spent >= limit_usd:
            print(f"Расход ${run.spent:.4f} дошёл до --limit-usd={limit_usd}: не начаты {ids[ids.index(sid):]}")
            break
        if not (data / f"story_{sid}.json").exists():
            print(f"{sid}: экспорта нет — пропущена")
            continue
        st, day = load_story(data, sid)
        try:
            r = await story(run, p, st, day)
        finally:
            spent.write_text(json.dumps({"tune_usd": round(run.spent, 4)}), encoding="utf-8")
        (out / f"{sid}.json").write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
        print(show(r, lang.strip()), "\n")
        results.append(r)
    print(f"Итого: ${run.spent:.4f}")
    return results


def main(argv: list[str]) -> None:
    opts = dict(a[2:].split("=", 1) for a in argv if a.startswith("--") and "=" in a)
    args = [a for a in argv if not a.startswith("--")]
    p = load_passport(ROOT / "topics" / opts.get("slug", "ai"), ROOT / "topics" / "_defaults.yaml")
    if ai_paused():
        print("AI_PAUSED=1: конвейер на паузе, прогон всё равно идёт к API (его запускает владелец)")
    asyncio.run(run_all(anthropic.AsyncAnthropic(), p, Path(args[0]), Path(args[1]), [int(x) for x in args[2:]],
                        float(opts["limit-usd"]) if "limit-usd" in opts else None))


if __name__ == "__main__":
    main(sys.argv[1:])
