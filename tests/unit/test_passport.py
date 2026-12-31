import re
import shutil
from datetime import time

import pytest

from app.passport import MODULES, PostType, load_all, load_passport, read_topic_file
from tests.demo_topic import DEFAULTS, DEMO_YAML, ROOT, write_topic

MOTIVATION_DIR = ROOT / "tests" / "unit" / "fixtures" / "topics" / "motivation"


def channel(p, lang, platform="telegram"):
    return next(c for c in p.channels if c.lang == lang and c.platform == platform)


def test_passport_overrides_defaults_and_channel_overrides_passport(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    uk = channel(p, "uk"); en = channel(p, "en")
    assert uk.timezone == "Europe/Kyiv" and uk.slots == [time(9), time(19)]     # из умолчаний
    assert (uk.quiet_from, uk.quiet_to) == (time(23), time(8))
    assert uk.max_loud_per_day == 1 and uk.max_per_day == 5                     # паспорт поменял одно поле
    assert en.slots == [time(12)]                                                # запись канала
    assert en.timezone == "America/New_York" and en.max_loud_per_day == 1


def test_channel_fields(tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    uk = channel(p, "uk")
    assert (uk.external_id, uk.username, uk.bot_key, uk.active) == ("-1001", "demo_uk", "TELEGRAM_BOT_TOKEN", True)
    th = channel(p, "uk", "threads")
    assert th.username is None and th.bot_key is None and th.slots == [time(9), time(19)]


def test_post_types_come_only_from_passport(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    assert set(p.post_types) == {"recipe", "howto"}
    assert p.post_types["recipe"] == PostType(fresh_hours=720, deadline_minutes=240, tg_target_chars=600,
                                              can_be_urgent=True, description="Рецепт: блюдо, ингредиенты, шаги.")
    bare = load_passport(write_topic(tmp_path / "bare", DEMO_YAML.replace(
        'description: "Рецепт: блюдо, ингредиенты, шаги.", ', "")), DEFAULTS)
    assert bare.post_types["recipe"].description == ""                   # описание типа необязательно
    assert not p.post_types["howto"].can_be_urgent
    assert p.max_fresh_hours == 720


def test_author_post_is_primary_flag(tmp_path):
    yaml = DEMO_YAML.replace('кухне."}', 'кухне.", author_post_is_primary: true}')
    p = load_passport(write_topic(tmp_path, yaml), DEFAULTS)
    assert p.post_types["howto"].author_post_is_primary and not p.post_types["recipe"].author_post_is_primary
    with pytest.raises(ValueError, match="author_post_is_primary"):
        load_passport(write_topic(tmp_path / "x", yaml.replace("primary: true", "primary: 1")), DEFAULTS)


def test_template_is_optional_and_not_read(tmp_path):
    """Старое поле типа поста: принимается, файл шаблона не нужен."""
    yaml = DEMO_YAML.replace('кухне."}', 'кухне.", template: templates/missing.md}')
    assert not hasattr(load_passport(write_topic(tmp_path, yaml), DEFAULTS).post_types["howto"], "template")


def test_old_names_of_edit_settings(tmp_path):
    """card.factcheck и select.max_written_per_day — синонимы modules.edit на один релиз; перекрывают умолчания."""
    new = load_passport(write_topic(tmp_path / "new", with_modules(
        "  edit: {factcheck: relaxed, max_written_per_day: 3}\n")), DEFAULTS)
    old = load_passport(write_topic(tmp_path / "old", with_modules(
        "  card: {enabled: true, factcheck: relaxed}\n  select: {max_written_per_day: 3}\n")), DEFAULTS)
    assert old.module("edit") == new.module("edit") == {"enabled": False, "factcheck": "relaxed",
                                                        "max_written_per_day": 3}
    assert old.module("select") == {"enabled": True} and "card" not in old.modules
    with pytest.raises(ValueError, match=r"modules\.edit\.factcheck"):
        load_passport(write_topic(tmp_path / "bad", with_modules("  card: {factcheck: loose}\n")), DEFAULTS)


def test_channel_signature(tmp_path):
    import pytest
    yaml = DEMO_YAML.replace("username: demo_uk,", 'username: demo_uk, signature: "@demo_uk",')
    p = load_passport(write_topic(tmp_path, yaml), DEFAULTS)
    assert p.signature("uk") == "@demo_uk" and p.signature("en") is None
    with pytest.raises(ValueError, match="signature"):
        load_passport(write_topic(tmp_path / "x", DEMO_YAML.replace("username: demo_uk,", "username: demo_uk, "
                                                                    "signature: demo,")), DEFAULTS)


def test_defaults_and_topic_values(tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    assert (p.slug, p.name, p.languages) == ("demo", "Demo", ["uk", "en"])
    assert p.slot_preference == [["recipe", "howto"]]
    assert p.entity_weight == {"chef": 1.5, "other": 0.8}
    assert p.module("moderation") == {"enabled": True, "autopilot_default": {"howto": True},
                                      "urgent_remind_minutes": 15, "urgent_escalate_minutes": 30}   # слит по ключам
    assert p.module("cluster") == {"enabled": True, "window_hours": 72, "dedup_days": 7}
    assert p.module("select") == {"enabled": True}
    assert p.module("edit") == {"enabled": False, "factcheck": "strict", "max_written_per_day": 8}
    assert p.module("images")["order"] == ["source", "none"]
    assert set(p.modules) == set(MODULES) and all(p.enabled(m) for m in MODULES if m not in ("edit", "chief", "report"))
    assert p.module("chief") == {"enabled": False, "times": ["03:00", "09:00", "13:00"], "window_hours": 24,
                                 "max_picks": 3}                 # главред выключен, пока тему не включит паспорт
    assert p.models["chief"] == {"model": "claude-sonnet-5-5", "effort": "medium"}
    assert p.host_intervals["t.me"] == 10 and p.host_intervals["reddit.com"] == 60
    assert p.dir == tmp_path / "demo"


def test_passport_dict_merges_by_key_and_list_replaces(tmp_path):
    text = DEMO_YAML + 'http: {host_intervals: {chef.example.com: 5}}\nschedule: {uk: {slots: ["10:00"]}}\n'
    p = load_passport(write_topic(tmp_path, text), DEFAULTS)
    assert p.host_intervals["chef.example.com"] == 5 and p.host_intervals["t.me"] == 10
    uk = channel(p, "uk")
    assert uk.slots == [time(10)] and uk.timezone == "Europe/Kyiv"


def test_unknown_type_in_slot_preference_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="slot_preference"):
        load_passport(write_topic(tmp_path, DEMO_YAML.replace("[recipe, howto]", "[news]")), DEFAULTS)


def test_unknown_kind_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="kind"):
        load_passport(write_topic(tmp_path, DEMO_YAML.replace("kind: rss", "kind: magic")), DEFAULTS)


@pytest.mark.parametrize("old,new,match", [
    ("trust: official", "trust: gossip", "trust"),
    ("languages: [uk, en]", "languages: [uk, en, de]", "languages"),
    ("- {lang: en, platform: telegram", "- {lang: es, platform: telegram", "lang"),
    ("platform: threads", "platform: myspace", "platform"),
    ("url: https://forum.example.org/recipes", "url: https://www.chef.example.com/feed.xml/", "url"),
    ("post_type_hint: howto", "post_type_hint: news", "post_type_hint"),
    ("autopilot_default: {howto: true}", "autopilot_default: {news: true}", "autopilot_default"),
    ('slots: ["12:00"]', "slots: [12:00]", "slots"),            # без кавычек YAML читает 12:00 как число
    ('slots: ["12:00"]', 'slots: ["25:00"]', "slots"),
    ('slots: ["12:00"]', 'timezone: Mars/Base', "timezone"),
    ("poll_minutes: 30", "poll_minutes: 0", "poll_minutes"),
    ('external_id: "-1002"', "external_id: null", "external_id"),   # активный канал без id
    ("slug: demo", "slug: other", "slug"),
    ("entity_weight:", "entity_wieght:", "entity_wieght"),        # опечатка в ключе не проходит молча
    ("fast: true", "fats: true", "fats"),
    ("url: https://forum.example.org/recipes", "url: ftp://forum.example.org/recipes", "url"),
    ("url: https://forum.example.org/recipes", "url: https:///recipes", "url"),     # без хоста
    ("trust: official", "trust: secondary", "fast"),             # fast и must_not_miss — только official/primary
    ("poll_minutes: 60,", "poll_minutes: 60, must_not_miss: true,", "must_not_miss"),
    ("entity: other", "entity: stranger", "entity"),             # метки нет в entity_weight
    (", entity: other", "", "entity"),                           # entity_weight не пуст — метка обязательна
    ('slots: ["12:00"]', "slots: []", "slots"),
    ('slots: ["12:00"]', 'quiet: ["08:00", "08:00"]', "quiet"),
    ('slots: ["12:00"]', 'slots: ["06:30"]', "slots"),                              # тихие 23:00–07:00 через полночь
    ('slots: ["12:00"]', 'slots: ["12:00"], quiet: ["11:00", "13:00"]', "slots"),  # тихие внутри суток
    ("  howto: {fresh_hours", "  How-to: {fresh_hours", r"post_types.How-to"),
    ('{lang: uk, platform: threads, external_id: "1001"}',
     '{lang: uk, platform: threads, external_id: "1001", bot_key: TELEGRAM_BOT_TOKEN}', "bot_key"),
    ('external_id: "-1002"', 'external_id: "-1001"', "external_id"),   # один chat_id у двух каналов
    ("config: {item: a.topic}", "config: {}", r"sources\[1\]\.config\.item"),     # html_list без item
    ("config: {item: a.topic}", "config: {link: a}", r"sources\[1\]\.config\.item"),
    ("config: {item: a.topic}", "config: {item: 'a[['}", r"sources\[1\]\.config\.item"),
    ("config: {item: a.topic}", "config: {item: a.topic, title: 'h3::text'}", r"sources\[1\]\.config\.title"),
    ("config: {item: a.topic}", "config: {item: a.topic, date: 'time >'}", r"sources\[1\]\.config\.date"),
    ("config: {item: a.topic}", "config: {item: a.topic, text: 5}", r"sources\[1\]\.config\.text"),
    ("config: {item: a.topic}", "config: {item: a.topic, link: '#'}", r"sources\[1\]\.config\.link"),
])
def test_bad_passport_is_rejected(tmp_path, old, new, match):
    assert old in DEMO_YAML
    with pytest.raises(ValueError, match=match):
        load_passport(write_topic(tmp_path, DEMO_YAML.replace(old, new, 1)), DEFAULTS)


def test_slots_sorted_without_repeats(tmp_path):
    text = DEMO_YAML.replace('slots: ["12:00"]', 'slots: ["19:00", "12:00", "19:00"]')
    assert channel(load_passport(write_topic(tmp_path, text), DEFAULTS), "en").slots == [time(12), time(19)]


def test_username_without_at(tmp_path):
    text = DEMO_YAML.replace("username: demo_uk", 'username: "@demo_uk"')
    assert channel(load_passport(write_topic(tmp_path, text), DEFAULTS), "uk").username == "demo_uk"


def test_same_external_id_on_other_platform_is_ok(tmp_path):
    text = DEMO_YAML.replace('{lang: uk, platform: threads, external_id: "1001"}',
                             '{lang: uk, platform: threads, external_id: "-1001"}')
    load_passport(write_topic(tmp_path, text), DEFAULTS)


def test_entity_optional_without_weights(tmp_path):
    text = (DEMO_YAML.replace("entity_weight: {chef: 1.5, other: 0.8}\n", "")
            .replace(", entity: chef", "").replace(", entity: other", ""))
    p = load_passport(write_topic(tmp_path, text), DEFAULTS)
    assert p.entity_weight == {} and [s.entity for s in p.sources] == [None, None]


def with_modules(extra: str) -> str:
    """DEMO_YAML с добавкой в его секцию modules (строки с отступом 2)."""
    return DEMO_YAML.replace("modules:\n", "modules:\n" + extra, 1)


def test_chief_module(tmp_path):
    p = load_passport(write_topic(tmp_path, with_modules('  chief: {enabled: true, times: ["15:00", "05:00", "05:00"]}\n')),
                      DEFAULTS)
    assert p.enabled("chief") and p.module("chief")["times"] == ["05:00", "15:00"]      # по порядку, без повторов
    for i, (bad, match) in enumerate((("times: [5]", r"chief\.times\[0\]"), ("times: []", r"chief\.times"),
                                      ('times: ["25:00"]', r"chief\.times\[0\]"), ("max_picks: 0", r"chief\.max_picks"),
                                      ("window_hours: 0", r"chief\.window_hours"), ("mode: x", "mode"))):
        with pytest.raises(ValueError, match=match):
            load_passport(write_topic(tmp_path / f"bad{i}", with_modules("  chief: {enabled: true, %s}\n" % bad)),
                          DEFAULTS)


def test_chief_needs_topic_prompt(tmp_path):
    topic = write_topic(tmp_path, with_modules("  chief: {enabled: true}\n"))
    (topic / "prompts" / "chief.md").unlink()
    with pytest.raises(ValueError, match=r"modules\.chief.*chief\.md"):
        load_passport(topic, DEFAULTS)
    load_passport(write_topic(tmp_path / "off", DEMO_YAML), DEFAULTS)           # выключен — файл не нужен


def test_images_choices(tmp_path):
    p = load_passport(write_topic(tmp_path, with_modules("  images: {order: [screenshot, source, none]}\n")),
                      DEFAULTS)
    assert p.module("images") == {"enabled": True, "order": ["screenshot", "source", "none"], "cover": None,
                                    "card": None}
    with pytest.raises(ValueError, match=r"modules\.images\.order\[1\]"):
        load_passport(write_topic(tmp_path / "v2", with_modules("  images: {order: [source, magic]}\n")), DEFAULTS)
    with pytest.raises(ValueError, match=r"modules\.images\.cover: в order есть cover"):
        load_passport(write_topic(tmp_path / "v3", with_modules("  images: {order: [cover]}\n")), DEFAULTS)
    cover = ("  images: {order: [source, cover], cover: {brand: b, background: '#000000', text_color: '#FFFFFF',"
             " accent: '%s', font: f.ttf}}\n")
    p = load_passport(write_topic(tmp_path / "v4", with_modules(cover % "#2EC4B6")), DEFAULTS)
    assert p.module("images")["cover"] == {"brand": "b", "font": "f.ttf", "background": "#000000",
                                           "text_color": "#FFFFFF", "accent": "#2EC4B6", "logo": None}
    with pytest.raises(ValueError, match=r"modules\.images\.cover\.accent"):
        load_passport(write_topic(tmp_path / "v5", with_modules(cover % "red")), DEFAULTS)
    with pytest.raises(ValueError, match=r"modules\.images\.card: в order есть card"):
        load_passport(write_topic(tmp_path / "v6", with_modules("  images: {order: [card]}\n")), DEFAULTS)
    card = ("  images: {order: [source, card], card: {brand: b, name: N, font_bold: a.ttf, font_medium: m.ttf,"
            " font_mono: f.ttf, background: '#000000', text_color: '#FFFFFF', accent: '%s'}}\n")
    p = load_passport(write_topic(tmp_path / "v7", with_modules(card % "#2EC4B6")), DEFAULTS)
    assert p.module("images")["card"] == {"brand": "b", "name": "N", "font_bold": "a.ttf", "font_medium": "m.ttf",
                                          "font_mono": "f.ttf", "background": "#000000", "text_color": "#FFFFFF",
                                          "accent": "#2EC4B6", "logo": None}
    with pytest.raises(ValueError, match=r"modules\.images\.card\.accent"):
        load_passport(write_topic(tmp_path / "v8", with_modules(card % "red")), DEFAULTS)


def test_second_topic_configures_modules_without_code():
    """Тема «мотивация» другая по природе: свои модули и настройки — только паспортом."""
    p = load_passport(MOTIVATION_DIR, DEFAULTS)
    assert p.module("edit")["factcheck"] == "relaxed"
    assert not p.enabled("publish_threads") and not p.enabled("cluster") and not p.enabled("images")
    assert p.enabled("collectors") and p.enabled("publish_telegram") and p.enabled("select")
    assert p.module("collectors")["kinds"] == ["rss", "tg_web"]
    assert p.module("moderation")["autopilot_default"] == {"story": False}
    assert p.module("moderation")["urgent_remind_minutes"] == 15                     # из умолчаний
    assert set(p.post_types) == {"story"} and len(p.sources) == 3


@pytest.mark.parametrize("extra,match", [
    ("  telepathy: {enabled: true}\n", "telepathy"),                                # неизвестный модуль
    ("  edit: {factchek: strict}\n", "factchek"),                                   # неизвестный ключ модуля
    ("  edit: {factcheck: loose}\n", r"modules\.edit\.factcheck"),
    ("  report: {enabled: yes please}\n", r"modules\.report\.enabled"),
    ("  select: {min_score: 7}\n", "min_score"),                                    # старых настроек больше нет
    ("  write: {enabled: true}\n", "write"),
    ("  collectors: {kinds: [rss, magic]}\n", r"modules\.collectors\.kinds\[1\]"),
    ("  collectors: {kinds: [rss]}\n", r"sources\[1\]\.kind"),                       # html_list не разрешён темой
])
def test_bad_modules_rejected(tmp_path, extra, match):
    with pytest.raises(ValueError, match=match):
        load_passport(write_topic(tmp_path, with_modules(extra)), DEFAULTS)


def test_empty_post_types_rejected(tmp_path):
    text = re.sub(r"post_types:\n(  .*\n)+", "post_types: {}\n", DEMO_YAML)
    assert "recipe: {" not in text
    with pytest.raises(ValueError, match="post_types"):
        load_passport(write_topic(tmp_path, text), DEFAULTS)


@pytest.mark.parametrize("key", ["factcheck: strict", "images: [source]", "selection: {min_score: 7}"])
def test_old_top_level_module_keys_rejected(tmp_path, key):
    """Настройки модулей живут только в modules — второго источника правды нет."""
    with pytest.raises(ValueError, match=key.split(":")[0]):
        load_passport(write_topic(tmp_path, DEMO_YAML + key + "\n"), DEFAULTS)


def test_duplicate_channel_rejected(tmp_path):
    dup = '  - {lang: uk, platform: threads, external_id: "1002"}\n'
    text = DEMO_YAML.replace("post_types:", dup + "post_types:")
    with pytest.raises(ValueError, match="channels"):
        load_passport(write_topic(tmp_path, text), DEFAULTS)


def test_inactive_channel_may_have_no_id(tmp_path):
    text = DEMO_YAML.replace('external_id: "-1002"', "external_id: null, active: false")
    en = channel(load_passport(write_topic(tmp_path, text), DEFAULTS), "en")
    assert en.external_id is None and en.active is False


def test_must_not_miss_is_read(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    assert [s.must_not_miss for s in p.sources] == [True, False]
    rss, forum = p.sources
    assert (rss.kind, rss.trust, rss.entity, rss.poll_minutes, rss.fast, rss.post_type_hint, rss.config) == \
        ("rss", "official", "chef", 30, True, None, {})
    assert forum.post_type_hint == "howto" and forum.config == {"item": "a.topic"} and forum.fast is False


def test_hash_changes_when_prompt_or_defaults_change(tmp_path):
    defaults = tmp_path / "_defaults.yaml"
    shutil.copy(DEFAULTS, defaults)
    topic = write_topic(tmp_path)
    h1 = load_passport(topic, defaults).hash
    assert load_passport(topic, defaults).hash == h1
    (topic / "prompts" / "interest.md").write_text("другое", encoding="utf-8")
    h2 = load_passport(topic, defaults).hash
    assert h2 != h1
    defaults.write_text(defaults.read_text(encoding="utf-8") + "\n# правка\n", encoding="utf-8")
    assert load_passport(topic, defaults).hash != h2


def test_read_topic_file(tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    assert read_topic_file(p, "prompts/interest.md").strip()
    with pytest.raises(ValueError):
        read_topic_file(p, "../_defaults.yaml")


def test_load_all_skips_underscore_dirs(tmp_path):
    shutil.copy(DEFAULTS, tmp_path / "_defaults.yaml")
    write_topic(tmp_path)
    (tmp_path / "_drafts").mkdir()
    passports, errors = load_all(tmp_path)
    assert [p.slug for p in passports] == ["demo"] and errors == {}


def test_load_all_keeps_going_past_broken_topic(tmp_path):
    shutil.copy(DEFAULTS, tmp_path / "_defaults.yaml")
    write_topic(tmp_path)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "passport.yaml").write_text("slug: broken\nlanguages: [klingon]\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()                                                   # нет passport.yaml
    passports, errors = load_all(tmp_path)
    assert [p.slug for p in passports] == ["demo"]
    assert set(errors) == {"broken", "empty"} and "passport.yaml" in errors["empty"]


def test_html_list_selectors_that_compile_pass(tmp_path):
    text = DEMO_YAML.replace("config: {item: a.topic}",
                             "config: {item: 'li:not(.ad) > div[class*=\"x\"]', link: 'a[href]', title: h3, "
                             "date: time, text: 'p:nth-of-type(1)'}")
    forum = load_passport(write_topic(tmp_path, text), DEFAULTS).sources[1]
    assert forum.config["title"] == "h3"


@pytest.mark.parametrize("config,match", [
    ("{selector: 'main >'}", r"sources\[1\]\.config\.selector"),
    ("{selector: ''}", r"sources\[1\]\.config\.selector"),
    ("{exclude: ['.banner', 'div >']}", r"sources\[1\]\.config\.exclude\[1\]"),
    ("{exclude: '.banner'}", r"sources\[1\]\.config\.exclude"),
])
def test_page_watch_selector_must_compile(tmp_path, config, match):
    text = DEMO_YAML.replace("kind: html_list", "kind: page_watch").replace("config: {item: a.topic}",
                                                                          f"config: {config}")
    with pytest.raises(ValueError, match=match):
        load_passport(write_topic(tmp_path, text), DEFAULTS)


def test_page_watch_without_selector_is_ok(tmp_path):
    text = DEMO_YAML.replace("kind: html_list", "kind: page_watch").replace("config: {item: a.topic}",
                                                                          "config: {volatile: ['^x']}")
    assert load_passport(write_topic(tmp_path, text), DEFAULTS).sources[1].kind == "page_watch"


def test_health_thresholds_from_defaults_and_override(tmp_path):
    p = load_passport(write_topic(tmp_path), DEFAULTS)
    assert (p.empty_polls_alert, p.empty_polls_alert_must_not_miss) == (3, 1)
    p = load_passport(write_topic(tmp_path / "x", DEMO_YAML + "health: {empty_polls_alert: 5}\n"), DEFAULTS)
    assert (p.empty_polls_alert, p.empty_polls_alert_must_not_miss) == (5, 1)


@pytest.mark.parametrize("health,match", [
    ("{empty_polls_alert: 0}", "health.empty_polls_alert"),
    ("{empty_polls_alert_must_not_miss: two}", "health.empty_polls_alert_must_not_miss"),
    ("{empty_polls: 3}", "empty_polls"),
])
def test_bad_health_rejected(tmp_path, health, match):
    with pytest.raises(ValueError, match=match):
        load_passport(write_topic(tmp_path, DEMO_YAML + f"health: {health}\n"), DEFAULTS)


def test_pilot_host_intervals_merge_with_defaults():
    p = load_passport(ROOT / "topics" / "ai", DEFAULTS)
    assert p.host_intervals["hacker-news.firebaseio.com"] == 0.3
    assert p.host_intervals["reddit.com"] == 60 and p.host_intervals["t.me"] == 10


def test_real_topics_load():
    """Настоящие topics/ (умолчания и паспорта всех тем) проходят проверки."""
    passports, errors = load_all(ROOT / "topics")
    assert passports and errors == {}


def test_telegram_channels_match_brand_files():
    """username и подпись telegram-каналов темы совпадают с brand/<бренд>/channels.yaml (иначе посты ушли бы в чужой
    канал)."""
    import yaml
    checked = 0
    for brand_file in (ROOT / "brand").glob("*/channels.yaml"):
        brand = yaml.safe_load(brand_file.read_text(encoding="utf-8"))
        p = load_passport(ROOT / "topics" / brand["topic"], DEFAULTS)
        for rec in brand["channels"]:
            c = channel(p, rec["lang"])
            assert c.username == rec["username"], f"{brand_file.parent.name}/{rec['lang']}"
            assert c.external_id == "@" + rec["username"] and c.signature == "@" + rec["username"]
            checked += 1
    assert checked >= 4


def test_source_active_defaults_to_true_and_can_be_switched_off(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    assert [s.active for s in p.sources] == [True, True]
    text = DEMO_YAML.replace("kind: html_list,", "kind: html_list, active: false,")
    p = load_passport(write_topic(tmp_path / "off", text), DEFAULTS)
    assert [s.active for s in p.sources] == [True, False]


def test_source_active_must_be_bool(tmp_path):
    text = DEMO_YAML.replace("kind: html_list,", 'kind: html_list, active: "no",')
    with pytest.raises(ValueError, match=r"sources\[1\]\.active"):
        load_passport(write_topic(tmp_path, text), DEFAULTS)


def test_accept_language_defaults_topic_and_source(tmp_path):
    """Язык страниц: умолчания — en, тема переопределяет в http.accept_language, источник — в config.accept_language."""
    import pytest
    assert load_passport(write_topic(tmp_path / "a", DEMO_YAML), DEFAULTS).accept_language == "en"
    yaml = DEMO_YAML + "http: {accept_language: uk}\n"
    yaml = yaml.replace("post_type_hint: howto, config: {item: a.topic}",
                        "post_type_hint: howto, config: {item: a.topic, accept_language: ru}")
    p = load_passport(write_topic(tmp_path / "b", yaml), DEFAULTS)
    assert p.accept_language == "uk" and p.sources[1].config["accept_language"] == "ru"
    with pytest.raises(ValueError, match="accept_language"):
        load_passport(write_topic(tmp_path / "c", DEMO_YAML.replace("config: {item: a.topic}",
                                                                    "config: {item: a.topic, accept_language: 5}")),
                      DEFAULTS)

