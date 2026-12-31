"""Промпты и схемы фильтра и главреда на тестовой теме demo."""
import json
from datetime import date, datetime, timezone
from pathlib import Path

from app.llm.jobs import request_params
from app.llm.prompts import chief_params, select_params
from app.llm.schemas import FACTCHECK_SCHEMA, chief_schema, select_schema
from app.passport import load_passport
from tests.demo_topic import DEFAULTS, DEMO_DIR, DEMO_YAML, write_topic

P = load_passport(DEMO_DIR, DEFAULTS)
DEMO_YAML_MODELS = DEMO_YAML + "models:\n  select: {model: claude-opus-5-5, effort: high}\n"
STORY = {"id": 5, "title": "Борщ за 20 минут", "primary_url": None}
ITEMS = [{"source": "Chef blog", "trust": "official", "url": "https://chef.example.com/borsch",
          "title": "Борщ за 20 минут", "text": "щ" * 5000, "published_at": None,
          "links": ["https://chef.example.com/video"]}]
CHIEF_YAML = DEMO_YAML.replace("modules:\n", "modules:\n  chief: {enabled: true}\n", 1)


def test_schema_filter_and_chief():
    s = select_schema()
    assert set(s["required"]) == {"on_topic", "urgent", "why"} and s["additionalProperties"] is False
    c = chief_schema(["recipe", "howto"])
    pick = c["properties"]["picks"]["items"]
    assert pick["properties"]["post_type"]["enum"] == ["recipe", "howto"]
    assert set(pick["required"]) == {"ids", "post_type", "loud", "urgent", "why", "angle", "primary_needed",
                                    "research"}
    assert set(c["required"]) == {"picks", "notable_skipped"} and c["additionalProperties"] is False


def test_select_params_shape():
    params = select_params(P, STORY, ITEMS)
    assert params["model"] == "claude-haiku-5-5" and params["max_tokens"] == 1024
    assert not {"temperature", "top_p", "top_k"} & params.keys()
    assert params["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    system = "\n".join(b["text"] for b in params["system"])
    assert "Интересно: простые рецепты на каждый день." in system       # interest.md темы
    assert "Типы постов" not in system                                  # фильтр тип поста не выбирает
    assert params["output_config"]["effort"] == "low"
    assert params["output_config"]["format"] == {"type": "json_schema", "schema": select_schema()}
    user = params["messages"][0]["content"]
    assert "щ" * 800 in user and "щ" * 801 not in user                   # выдержка ≤ 800 знаков
    assert "Уже взятые" not in user                                      # дубли ищет главред, не фильтр
    user = select_params(P, STORY, ITEMS, today=date(2026, 10, 26))["messages"][0]["content"]
    assert user.startswith("Сегодня: 2026-10-26") and user.count("<item>") == user.count("</item>") == 1


def test_chief_params_shape(tmp_path):
    p = load_passport(write_topic(tmp_path, CHIEF_YAML), DEFAULTS)
    cands = [{"id": 7, "title": "Борщ " * 80, "sources": [("Chef blog", "official"), ("Forum", "idea")],
              "excerpt": "щ" * 500, "first_seen": datetime(2026, 10, 25, 5, 0, tzinfo=timezone.utc),
              "first_hand": datetime(2026, 10, 26, 9, 0, tzinfo=timezone.utc)},
             {"id": 8, "title": "Суп", "sources": [("Forum", "idea")], "excerpt": "",
              "first_seen": datetime(2026, 10, 27, 10, 30, tzinfo=timezone.utc), "first_hand": None}]
    at = datetime(2026, 10, 27, 5, 0, tzinfo=timezone.utc)
    already = [{"line": "Уже вышедший борщ", "status": "published", "at": at},
               {"line": "Борщ в очереди", "status": "selected", "at": datetime(2026, 10, 26, 13, 5, tzinfo=timezone.utc)}]
    r = chief_params(p, cands, already, [{"title": "Свой прошлый выбор", "loud": True, "at": at}],
                     now=datetime(2026, 10, 27, 11, 0, tzinfo=timezone.utc), trigger="slot")
    assert r["model"] == "claude-sonnet-5-5" and r["output_config"]["effort"] == "medium"
    assert not {"temperature", "top_p", "top_k"} & r.keys()
    assert r["output_config"]["format"] == {"type": "json_schema", "schema": chief_schema(["recipe", "howto"])}
    system = "\n".join(b["text"] for b in r["system"])
    assert "Главный редактор" in system and "Тема demo: рецепты" in system           # основа + раздел темы
    assert "recipe, howto" in system and "Срочными бывают только истории типов: recipe." in system
    assert r["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    msg = r["messages"][0]["content"]
    assert "2026-10-27 11:00 UTC" in msg and "Запуск по расписанию" in msg
    assert "со звуком до 1, тихих до 2, всего до 5" in msg and "не больше 3 историй" in msg   # frequency demo-темы
    assert "05:00 UTC, со звуком: Свой прошлый выбор" in msg
    assert "- вышло 27.10 05:00 UTC: Уже вышедший борщ" in msg                        # статус и время
    assert "- выбрано, ещё не написано 26.10 13:05 UTC: Борщ в очереди" in msg
    assert "Автор пишет" not in msg                                                   # тема без автора
    assert "историй: 2" in msg
    assert "7 | Chef blog (official), Forum (idea) — записей: 2 | " in msg
    assert "   " + "щ" * 260 + "\n" in msg and "щ" * 261 not in msg                   # выдержка ≤ 260
    assert "возраст: впервые заговорили 2 дн назад; первоисточник вышел 26 ч назад" in msg      # now = 11:00 27.10
    assert "возраст: впервые заговорили меньше часа назад; первоисточник вышел нет" in msg
    assert "Борщ " * 41 not in msg                                                     # заголовок ≤ 200
    urgent = chief_params(p, cands, [], [], now=at, trigger="urgent")["messages"][0]["content"]
    assert "Внеочередной запуск" in urgent and "ещё не вышло):\nнет" in urgent


def test_chief_knows_capacity(tmp_path):
    """Ёмкость дня: главред знает, сколько ещё напишет автор и сколько запусков впереди."""
    p = load_passport(write_topic(tmp_path, CHIEF_YAML), DEFAULTS)
    at = datetime(2026, 10, 27, 5, 0, tzinfo=timezone.utc)
    msg = chief_params(p, [], [], [], now=at, trigger="slot", capacity=2)["messages"][0]["content"]
    assert "Автор пишет до 8 несрочных историй в сутки (UTC); сегодня напишет ещё 2." in msg
    assert "Запуски сегодня ещё в 09:00, 13:00 UTC" in msg
    late = chief_params(p, [], [], [], now=at.replace(hour=14), trigger="slot", capacity=0)["messages"][0]["content"]
    assert "сегодня напишет ещё 0 — несрочное сегодня не выйдет, выбирай только срочное" in late
    assert "Сегодня это последний запуск." in late


def test_models_from_passport(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML_MODELS), DEFAULTS)
    assert p.models["select"] == {"model": "claude-opus-5-5", "effort": "high"}
    assert p.models["factcheck"] == {"model": "claude-opus-5-6", "effort": "medium"}     # из умолчаний
    r = select_params(p, STORY, ITEMS)
    assert (r["model"], r["output_config"]["effort"]) == ("claude-opus-5-5", "high")


def test_unknown_model_rejected(tmp_path):
    import pytest
    bad = DEMO_YAML + "models:\n  select: {model: claude-unknown-1, effort: low}\n"
    with pytest.raises(ValueError, match="models.select.model"):
        load_passport(write_topic(tmp_path, bad), DEFAULTS)


def test_request_params_restore_schema_order():
    """jsonb (llm_jobs.request) переставляет ключи — короткие раньше: у фактчекера модель писала url и why
    раньше самого утверждения. Порядок полей схемы восстанавливается по required."""
    stored = {"output_config": {"format": {"type": "json_schema", "schema": FACTCHECK_SCHEMA}}}
    item = FACTCHECK_SCHEMA["properties"]["claims"]["items"]
    scrambled = json.loads(json.dumps(stored))
    props = scrambled["output_config"]["format"]["schema"]["properties"]["claims"]["items"]["properties"]
    scrambled["output_config"]["format"]["schema"]["properties"]["claims"]["items"]["properties"] = dict(
        sorted(props.items(), key=lambda kv: (len(kv[0]), kv[0])))          # так хранит jsonb
    out = request_params(json.dumps(scrambled))
    got = out["output_config"]["format"]["schema"]["properties"]["claims"]["items"]["properties"]
    assert list(got) == list(item["properties"]) == ["claim", "status", "quote", "url", "link", "why"]


def test_urgent_any_major_event_and_sound_by_chief():   # срочным бывает любое крупное событие дня
    root = Path(__file__).resolve().parents[2]
    topic = (root / "topics/ai/prompts/chief.md").read_text(encoding="utf-8")
    urgent = topic.split("## Срочное", 1)[1]
    assert "только новость о самом запуске" not in urgent
    assert "рынка ИИ" in urgent and "регулятора" in urgent and "авария" in urgent    # не только Anthropic и модели
    assert "первоисточник" in urgent and "(`news`)" in urgent and "mini, flash" in urgent   # условия остались
    assert "редкость" in urgent and "не больше одной истории в запуске" in urgent    # планка редкости — без чисел
    assert "ноль" not in urgent and "в неделю" not in urgent and "за неделю" not in urgent
    assert "«рынок ИИ падает» — срочно" in urgent                                   # пример владельца прямо
    assert "Hacker News" in urgent and "`primary_needed`" in urgent                  # пересказ СМИ — повод
    assert "срочно всегда" in urgent                                                 # изменения Anthropic не снимаем
    assert "`urgent: true`, `loud: false`" in urgent                                  # звук — отдельно
    interest = (root / "topics/ai/prompts/interest.md").read_text(encoding="utf-8").split("## Срочное", 1)[1]
    assert "рынка ИИ" in interest.split("## Что выбрасывать", 1)[0]                   # фильтр зовёт главреда вне слота
    common = (root / "prompts/chief.md").read_text(encoding="utf-8")
    assert "срочное может быть и тихим" in common
