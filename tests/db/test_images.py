"""Картинки с базой (тема demo, языки [uk, en]): карточка из ответа автора → файл на каждый язык в drafts.image_path,
официальная картинка → общий файл; правка, изменившая карточку, собирает картинку заново."""
import io
import json

import pytest
from PIL import Image

from app.http import FetchResult
from app.llm.jobs import apply_result
from app.passport import load_passport
from app.pipeline import edit
from app.pipeline.images import attach_images
from tests.db.test_edit import NOW, POST, URL, answer, checked, drafts, jobs, st, story, to_owner
from tests.db.test_primary import PAGE, FakeFetcher
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic
from tests.unit.test_screenshot import CARD_CFG, CARDS, COVER_CFG

YAML = DEMO_YAML.replace("modules:\n", f"modules:\n  edit: {{enabled: true}}\n  images: {{order: [source, card, cover],"
                         f" card: {CARD_CFG}, cover: {COVER_CFG}}}\n", 1)
HERO = "https://chef.example.com/hero.jpg"


class Bytes:
    """Fetcher для картинок: адрес → тело как есть (FakeFetcher из test_primary кодирует текст и портит файл)."""
    def __init__(self, pages: dict[str, bytes]):
        self.pages = pages

    async def get(self, url, etag=None, last_modified=None, language=None):
        body = self.pages.get(url)
        return FetchResult(200 if body is not None else 404, "", url, None, None, body or b"", None)


@pytest.fixture
def p(tmp_path):
    p = load_passport(write_topic(tmp_path / "t", YAML), DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


def with_card(**langs):
    """Ответ автора из tests.db.test_edit с полем card (по умолчанию CARDS)."""
    return answer(card={**CARDS, **langs})


async def written(conn, p, msg):
    sid = await story(conn, p)
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[0], msg)
    return sid


async def test_card_per_language_files(conn, p, tmp_path):
    sid = await written(conn, p, with_card())
    assert json.loads((await st(conn, sid))["fact_card"])["card"]["uk"]["big"] == "40 хв"
    assert await attach_images(conn, p, tmp_path / "img", FakeFetcher()) == 1
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert s["image_at"] is not None and s["image_path"] is None and s["image_url"] is None
    files = {lang: (tmp_path / "img" / f"{sid}_{lang}.png") for lang in ("uk", "en")}
    assert {lang: d[lang]["image_path"] for lang in files} == {lang: str(f) for lang, f in files.items()}
    assert all(Image.open(f).size == (1280, 720) for f in files.values())
    assert files["uk"].read_bytes() != files["en"].read_bytes()
    assert await attach_images(conn, p, tmp_path / "img", FakeFetcher()) == 0       # повторно не собирается


async def test_official_image_is_shared_and_card_is_fallback(conn, p, tmp_path):
    out = io.BytesIO()
    Image.effect_noise((1200, 630), 80).convert("RGB").save(out, "JPEG")
    sid = await written(conn, p, with_card())
    await conn.execute("update stories set image_url = $2 where id = $1", sid, HERO)
    await attach_images(conn, p, tmp_path / "img", Bytes({HERO: out.getvalue()}))
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert s["image_url"] == HERO and s["image_path"].endswith(f"{sid}.jpg") and d["uk"]["image_path"] is None
    await conn.execute("update stories set image_at = null, image_url = $2 where id = $1", sid, "https://chef.example.com/logo.png")
    await attach_images(conn, p, tmp_path / "img", Bytes({"https://chef.example.com/logo.png": out.getvalue()}))
    s, d = await st(conn, sid), await drafts(conn, sid)                                # в адресе «logo» — карточка
    assert s["image_url"] is None and s["image_path"] is None and d["uk"]["image_path"].endswith(f"{sid}_uk.png")


async def test_first_answer_of_a_reopened_story_resets_old_image_mark(conn, p, tmp_path):
    """Повторный проход истории (ручной выбор): прежняя отметка image_at не должна оставить её без новой картинки."""
    sid = await story(conn, p)
    await conn.execute("update stories set image_at = now() where id = $1", sid)
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[0], with_card())
    assert (await st(conn, sid))["image_at"] is None
    assert await attach_images(conn, p, tmp_path / "img", FakeFetcher()) == 1


async def test_rewrite_that_changes_card_rebuilds_images(conn, p, tmp_path):
    sid = await written(conn, p, with_card())
    await attach_images(conn, p, tmp_path / "img", FakeFetcher())
    await checked(conn, sid)
    new = {**CARDS["uk"], "big": "35 хв"}
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], with_card(uk=new))
    assert (await st(conn, sid))["image_at"] is None                                  # карточка изменилась
    await checked(conn, sid)
    await to_owner(conn, p)
    s = await st(conn, sid)
    assert s["status"] == "checked"
    assert json.loads(s["fact_card"])["card"]["uk"]["big"] == "35 хв"
    await attach_images(conn, p, tmp_path / "img", FakeFetcher())
    assert (await st(conn, sid))["image_at"] is not None


async def test_rewrite_without_card_change_keeps_images(conn, p, tmp_path):
    sid = await written(conn, p, with_card())
    await attach_images(conn, p, tmp_path / "img", FakeFetcher())
    await checked(conn, sid)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], with_card())         # правка без изменений
    await to_owner(conn, p)
    s = await st(conn, sid)
    assert s["status"] == "checked" and s["image_at"] is not None
