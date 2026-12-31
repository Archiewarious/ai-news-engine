"""Прогон «до и после» (tools/tune.py) без API: клиент отвечает заготовками по виду запроса."""
import json

import pytest
from anthropic.types import Message

from app.passport import load_passport
from tests.demo_topic import DEFAULTS, DEMO_DIR
from tools import tune

P = load_passport(DEMO_DIR, DEFAULTS)
POSTS = {"uk": "<b>Борщ</b>\n\nКухар варить буряк окремо.", "en": "<b>Borscht</b>\n\nThe chef boils beets apart."}


def message(data: dict, tokens: int) -> Message:
    return Message.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "stop_reason": "end_turn",
        "stop_sequence": None, "usage": {"input_tokens": tokens, "output_tokens": 0}})


class Client:
    """messages.stream: автор, фактчекер или читатели — по началу system; каждый запрос стоит одинаково."""

    def __init__(self, tokens: int = 100_000):
        self.requests: list[dict] = []
        self.tokens = tokens
        self.messages = self

    def answer(self, system: str) -> dict:
        readers = {lang: {"retell": "борщ", "stumbles": "нигде"} for lang in POSTS}
        return ({"claims": [], "mismatch": []} if system.startswith("Ты — фактчекер") else
                readers if system.startswith("Тебе показывают") else {"skip": "", "posts": POSTS, "card": {}})

    def stream(self, **params):
        self.requests.append(params)
        msg = message(self.answer(params["system"][0]["text"]), self.tokens)

        class Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get_final_message(self):
                return msg
        return Stream()


PRIMARY = "https://chef.example.com/b"
MATERIALS = (f'<materials>\nИстория: борщ\nПервоисточник: {PRIMARY}\n\n<primary url="{PRIMARY}">\n'
             "Свёклу варить 40 минут.\n</primary>\n\nДругие источники:\nнет\n</materials>")


def export(data_dir, sid: int, **kw) -> None:
    (data_dir / f"story_{sid}.json").write_text(json.dumps({
        "id": sid, "title": f"Борщ {sid}", "post_type": "recipe", "primary_url": PRIMARY,
        "primary_date": "2026-10-28", "materials": MATERIALS, "materials_source": "new",
        "brief": {"angle": "Когда это пригодится на практике", "why": "шеф поменял рецепт", "late": False},
        "posts": {"uk": f"старий пост {sid}"}, **kw}, ensure_ascii=False), encoding="utf-8")


async def test_brief_to_author_one_by_one_and_limit(tmp_path):
    """Автору — задание главреда (и в правке), истории по одной, расход дошёл до --limit-usd — новых не начинает."""
    data, out = tmp_path / "data", tmp_path / "out"
    data.mkdir()
    for sid in (1, 2, 3):
        export(data, sid)
    client = Client()
    results = await tune.run_all(client, P, data, out, [1, 2, 3], limit_usd=0.5)   # одна история — 4 запроса
    assert [r["id"] for r in results] == [1] and not (out / "2.json").exists()
    authors = [r["messages"][0]["content"] for r in client.requests
               if r["system"][0]["text"].startswith("Ты — журналист")]
    assert len(authors) == 2 and all("- угол: Когда это пригодится на практике" in a for a in authors)
    saved = json.loads((out / "1.json").read_text("utf-8"))
    assert saved["before"] == {"uk": "старий пост 1"} and saved["after"] == POSTS and saved["changed"] is False
    assert saved["cost_usd"] > 0 and saved["brief"]["angle"] == "Когда это пригодится на практике"
    everything = await tune.run_all(Client(), P, data, tmp_path / "all", [1, 2, 3], limit_usd=None)
    assert [r["id"] for r in everything] == [1, 2, 3]


async def test_tune_repeats_pipeline_links_limits_and_link_cleanup(tmp_path):
    """Как конвейер: автору — ссылки для поста (первоисточник), правке — предел длины; перед владельцем ссылки не на
    прочитанные страницы убираются, у поста есть ссылка на первоисточник; изменение страницы без нового — «поста
    нет — верно» без запросов."""
    data = tmp_path / "data"
    data.mkdir()
    export(data, 1)
    export(data, 2, no_news=True)
    linked = {lang: f'{body}\n\n<a href="{PRIMARY}">Рецепт</a> і <a href="https://other.example/x">ще</a>'
              for lang, body in POSTS.items()}

    class Linking(Client):
        def answer(self, system):
            return {"skip": "", "posts": linked, "card": {}} if system.startswith("Ты — журналист") else \
                super().answer(system)
    client = Linking()
    r1, r2 = await tune.run_all(client, P, data, tmp_path / "out", [1, 2], limit_usd=None)
    authors = [r["messages"][0]["content"] for r in client.requests
               if r["system"][0]["text"].startswith("Ты — журналист")]
    assert all(f"Ссылки для поста — только эти страницы (их открыли и прочитали), первая — первоисточник:\n- {PRIMARY}"
               in a for a in authors)
    assert "<previous>" not in authors[0]
    assert "Длина после правки (знаков, как в ленте, с подписью канала) — не больше:" in authors[1] and "ссылка https://other.example/x — этой страницы нет среди прочитанных" in authors[1]
    assert all("other.example" not in body and PRIMARY in body for body in r1["after"].values())
    assert r1["has_primary_link"] == {"uk": True, "en": True} and r1["materials_source"] == "new"
    assert [x["url"] for x in r1["links_removed"]] == ["https://other.example/x"]
    assert (r2["no_news"], r2["verdict"], r2["cost_usd"]) == (True, "поста нет — верно", 0.0)
    assert len(client.requests) == 4                                     # у второй истории запросов нет
    assert json.loads((tmp_path / "out" / "spent.json").read_text())["tune_usd"] > 0



async def test_unresolved_facts_before_and_after_and_dropped_explanations(tmp_path, capsys):
    """Факты без опоры: «до» — из проверки конвейера (экспорт), «после» — из проверки прогона; объяснение с именем
    латиницей, которого нет в материалах, код отбрасывает — оно в списке для владельца."""
    data = tmp_path / "data"
    data.mkdir()
    export(data, 1, before_factcheck={"claims": [
        {"claim": "борщ варят 2 часа", "status": "unconfirmed", "code_ok": False},
        {"claim": "свёклу варят 40 минут", "status": "confirmed", "code_ok": True}]})
    export(data, 2)
    claim = {"quote": "Свёклу варить 40 минут.", "url": PRIMARY, "link": "", "why": ""}

    class Checking(Client):
        def answer(self, system):
            return {"mismatch": [], "claims": [
                {**claim, "claim": "Свёклу варят 40 минут", "status": "confirmed"},
                {**claim, "claim": "Так варят и в Amazon", "status": "explanation"},
                {**claim, "claim": "Шеф получил премию", "status": "unconfirmed", "quote": ""}]} \
                if system.startswith("Ты — фактчекер") else super().answer(system)
    one, two = await tune.run_all(Checking(), P, data, tmp_path / "out", [1, 2], limit_usd=None)
    assert one["unresolved"] == {"before": ["борщ варят 2 часа"], "after": ["Шеф получил премию"]}
    assert two["unresolved"]["before"] is None
    assert one["explanations_dropped"] == [{"claim": "Так варят и в Amazon",
                                            "why": "в объяснении то, чего нет в материалах: Amazon"}]
    assert "--- факты без опоры: до 1, после 1" in capsys.readouterr().out


async def test_missing_export_skipped_and_spend_saved_when_run_fails(tmp_path):
    """Экспорта нет — история пропущена; запрос упал посреди истории — расход до падения уже в spent.json (его
    продолжает судья)."""
    data, out = tmp_path / "data", tmp_path / "out"
    data.mkdir()
    export(data, 1)
    export(data, 3)

    class Failing(Client):
        def answer(self, system):
            if len(self.requests) > 5:
                raise RuntimeError("API недоступен")
            return super().answer(system)
    with pytest.raises(RuntimeError):
        await tune.run_all(Failing(), P, data, out, [1, 2, 3], limit_usd=None)
    assert (out / "1.json").exists() and not (out / "3.json").exists()
    assert json.loads((out / "spent.json").read_text())["tune_usd"] > float(json.loads((out / "1.json").read_text())
                                                                              ["cost_usd"])
