"""Слепой судья прогона (tools/judge.py) без API: клиент «судит» по меткам внутри постов."""
import json
import random
import re

from tests.unit.test_tune import MATERIALS, P, message
from tools import judge


class Client:
    """messages.stream судьи: `prefer` — выбрать пост с одной из этих меток (согласованно в обоих порядках); None —
    всегда «A» (судья, которому важен только порядок)."""

    def __init__(self, prefer: tuple[str, ...] | None, tokens: int = 10_000):
        self.prefer, self.tokens, self.requests = prefer, tokens, []
        self.messages = self

    def stream(self, **params):
        self.requests.append(params)
        pair = params["messages"][0]["content"][1]["text"]
        a = re.search(r'<post id="A">\n(.*?)\n</post>', pair, re.S).group(1)
        side = "A" if self.prefer is None or any(x in a for x in self.prefer) else "B"
        msg = message({**{k: side for k in judge.FIELDS}, "why": "разница"}, self.tokens)

        class Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get_final_message(self):
                return msg
        return Stream()


NEW = ("новий", "new")


def tune_result(tune, sid: int, **kw) -> None:
    (tune / f"{sid}.json").write_text(json.dumps({
        "id": sid, "title": f"Борщ {sid}", "skip": "", "before": {"uk": f"<b>старий {sid}</b>", "en": f"old {sid}"},
        "after": {"uk": f"<b>новий {sid}</b>", "en": f"new {sid}"}, **kw}, ensure_ascii=False), encoding="utf-8")


def setup(tmp_path, tune_usd: float = 1.0):
    data, tune = tmp_path / "data", tmp_path / "tune"
    data.mkdir()
    tune.mkdir()
    for sid in (1, 2, 3):
        (data / f"story_{sid}.json").write_text(json.dumps({"id": sid, "materials": MATERIALS}), encoding="utf-8")
    tune_result(tune, 1)
    tune_result(tune, 2, no_news=True, verdict="поста нет — верно", before={}, after={})
    tune_result(tune, 3, before={"uk": "старий 3"})                      # «до» только по-украински
    (tune / "spent.json").write_text(json.dumps({"tune_usd": tune_usd}))
    return data, tune


async def test_both_orders_only_consistent_verdict_counts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OWNER_LANGS", "uk")
    data, tune = setup(tmp_path)
    client = Client(prefer=NEW)
    judged = await judge.run_all(client, P, data, tune, None, limit_usd=5, rng=random.Random(1))
    assert all(r["model"] == "claude-sonnet-5-5" for r in client.requests)
    assert len(client.requests) == 6                    # история 1: 2 языка × 2 порядка; 3: только uk; 2 — без запросов
    pairs = [r["messages"][0]["content"][1]["text"] for r in client.requests[:4]]
    assert sum(p.index("старий 1") < p.index("новий 1") for p in pairs if "старий 1" in p) == 1   # оба порядка
    assert all("до" not in p and "после" not in p for p in pairs)                                   # без меток
    assert client.requests[0]["messages"][0]["content"][0] == {"type": "text", "text": MATERIALS,
                                                               "cache_control": {"type": "ephemeral"}}
    one, no_news, three = judged
    assert {lang: v["verdict"]["overall"] for lang, v in one["langs"].items()} == {"uk": "после", "en": "после"}
    assert one["outcome"] == "после не хуже" and no_news["outcome"] == "поста нет — верно"
    assert list(three["langs"]) == ["uk"]
    spent = json.loads((tune / "spent.json").read_text())
    assert spent["tune_usd"] == 1.0 and spent["judge_usd"] > 0
    out = capsys.readouterr().out
    assert "Судья: «после» не хуже «до» (с «поста нет — верно») — 3 из 3" in out

    positional = await judge.run_all(Client(prefer=None), P, data, tune, [1], limit_usd=None, rng=random.Random(2))
    assert {v["verdict"]["overall"] for v in positional[0]["langs"].values()} == {judge.SPLIT}   # «A» в обоих — не в счёт
    assert positional[0]["outcome"] == "после не хуже"


async def test_owner_file_is_blind_with_separate_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_LANGS", "uk")
    data, tune = setup(tmp_path)
    await judge.run_all(Client(prefer=NEW), P, data, tune, None, limit_usd=5)
    text = (tune / "owner_uk.md").read_text("utf-8")
    key = json.loads((tune / "owner_uk_key.json").read_text("utf-8"))
    assert set(key) == {"1", "3"} and "## 2." not in text                           # поста нет — пары нет
    for sid, k in key.items():
        block = text.split(f"## {sid}. ")[1].split("Лучше:")[0]
        a, b = block.split("**A**")[1].split("**B**")
        assert ("старий" in a) == (k["A"] == "до") and ("новий" in b) == (k["B"] == "после")
    assert "<b>" not in text and "до" not in text.split("## 1.")[1].split("Лучше")[0]


async def test_limit_counts_tune_spend(tmp_path, monkeypatch, capsys):
    """Предел — на прогон и судью вместе: прогон уже потратил его — судья не начинает, файл владельца всё равно есть."""
    monkeypatch.setenv("OWNER_LANGS", "uk")
    data, tune = setup(tmp_path, tune_usd=4.4)
    client = Client(prefer=NEW)
    assert await judge.run_all(client, P, data, tune, None, limit_usd=4.4) == []
    assert client.requests == [] and (tune / "owner_uk.md").exists()
    assert "не судили [1, 2, 3]" in capsys.readouterr().out
    assert json.loads((tune / "spent.json").read_text()) == {"tune_usd": 4.4, "judge_usd": 0.0}


def test_summary_lists_unresolved_facts_missing_primary_links_and_dropped_explanations():
    judged = [{"id": 1, "langs": {"uk": {"verdict": {"overall": "после"}}}, "outcome": "после не хуже"},
              {"id": 2, "langs": {}, "outcome": "поста нет — верно"}]
    results = [{"id": 1, "unresolved": {"before": ["a", "b"], "after": []}, "has_primary_link": {"uk": True, "en": False},
                "explanations_dropped": [{"claim": "как в Amazon", "why": "в объяснении то, чего нет в материалах: Amazon"}]},
               {"id": 2, "no_news": True}, {"id": 3}]
    assert judge.summary(P, "uk", judged, results) == [
        "1: uk после → после не хуже; факты без опоры: до 2, после 0",
        "2: поста нет — верно",
        "Судья: «после» не хуже «до» (с «поста нет — верно») — 2 из 2; на uk: «до» не выиграл в 1 из 1; не судили "
        "(предел): 1",
        "Нет ссылки на первоисточник у «после»: 1",
        "Объяснения, отброшенные кодом за числа и имена латиницей: 1",
        "  1: «как в Amazon» — в объяснении то, чего нет в материалах: Amazon"]
