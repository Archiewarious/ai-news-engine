"""Тесты данных бренда для new_topic.py; Telegram не нужен.  python -m pytest tools"""
import pytest

from tools.new_topic import CHANNEL_RIGHTS, SpecError, load_brand, missing_rights

GOOD = """
topic: demo
account: owner
bot: "@some_bot"
avatar: a.png
channels:
  - {lang: uk, username: demo_ua, title: "Demo | UA", about: "Опис"}
  - {lang: en, username: demo_en, title: "Demo | EN", about: "About", chat_title: "Demo chat"}
"""


def brand_dir(tmp_path, text, name="demo-brand"):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "channels.yaml").write_text(text, encoding="utf-8")
    (folder / "a.png").write_bytes(b"png")
    return tmp_path


def test_load_by_folder_and_by_topic(tmp_path):
    root = brand_dir(tmp_path, GOOD)
    by_folder, by_topic = load_brand("demo-brand", root), load_brand("demo", root)
    assert by_folder == by_topic
    assert by_folder.bot == "some_bot"
    assert [c.chat_title for c in by_folder.channels] == ["Demo | UA · chat", "Demo chat"]


def test_bad_spec_lists_every_problem(tmp_path):
    text = GOOD.replace("demo_ua", "1bad").replace("lang: en", "lang: uk").replace("a.png", "none.png")
    with pytest.raises(SpecError) as e:
        load_brand("demo", brand_dir(tmp_path, text))
    msg = str(e.value)
    assert "1bad" in msg and "повторяется" in msg and "аватарки" in msg


def test_admins_from_defaults_and_brand(tmp_path):
    root = brand_dir(tmp_path, GOOD + "admins: [7, 5]\n")
    assert load_brand("demo", root).admins == (7, 5)
    (root / "_defaults.yaml").write_text("admins: [5, 6]\n", encoding="utf-8")
    assert load_brand("demo", root).admins == (5, 6, 7)
    (root / "_defaults.yaml").write_text("admins: ['@nick']\n", encoding="utf-8")
    with pytest.raises(SpecError):
        load_brand("demo", root)


def test_unknown_topic(tmp_path):
    with pytest.raises(SpecError):
        load_brand("nope", brand_dir(tmp_path, GOOD))


def test_missing_rights_ignores_extra():
    have = {"post_messages": True, "edit_messages": True, "change_info": True, "add_admins": True}
    assert missing_rights(have, CHANNEL_RIGHTS) == ["delete_messages"]
    assert missing_rights({}, CHANNEL_RIGHTS) == list(CHANNEL_RIGHTS)
