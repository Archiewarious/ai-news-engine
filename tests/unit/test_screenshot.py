"""Картинка поста (app/pipeline/images.py): порядок способов `modules.images.order`, официальная картинка с проверкой,
карточка и скриншот в рамке по языкам, обложка; клиент сервиса скриншотов."""
import io

import pytest
from PIL import Image

from app import screenshot as shots
from app.cover import cover
from app.passport import load_passport
from app.pipeline.images import official_image, pick_images
from tests.demo_topic import DEFAULTS, DEMO_YAML, ROOT, write_topic

BRAND = ROOT / "brand" / "example"
CARD_CFG = ("{brand: %s, name: Demo, logo: avatar.png, font_bold: fonts/Oswald-Bold.ttf,"
            " font_medium: fonts/Oswald-Medium.ttf, font_mono: fonts/IBMPlexMono-Medium.ttf,"
            " background: '#10243A', text_color: '#F7F7F2', accent: '#2EC4B6'}" % BRAND.as_posix())
COVER_CFG = ("{brand: %s, background: '#10243A', text_color: '#F7F7F2', accent: '#2EC4B6', font: fonts/Oswald-Bold.ttf,"
             " logo: avatar.png}" % BRAND.as_posix())
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
URL = "https://chef.example.com/borsch"
SRC = "https://chef.example.com/hero.jpg"
CARDS = {"uk": {"kicker": "Борщ", "big": "40 хв", "caption": "від буряка до тарілки", "sub": "", "source": "Кухар",
                "bars": []},
         "en": {"kicker": "Borscht", "big": "40 min", "caption": "from beet to bowl", "sub": "", "source": "Chef",
                "bars": [{"label": "before", "value": 90, "text": "90 min"}, {"label": "now", "value": 40, "text": "40 min"}]}}
DATES = {"uk": "26 жовтня", "en": "October 26"}


def passport(tmp_path, order):
    yaml = DEMO_YAML.replace("modules:\n", f"modules:\n  images: {{order: {order}, card: {CARD_CFG}, cover: {COVER_CFG}}}\n", 1)
    return load_passport(write_topic(tmp_path, yaml), DEFAULTS)


def image(size=(1200, 630), fmt="JPEG") -> bytes:
    out = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(out, fmt)   # шум: контуров много, фон не сплошной
    return out.getvalue()


class Fetch:
    def __init__(self, status=200, content=b""):
        self.status, self.content, self.calls = status, content, []

    async def get(self, url):
        self.calls.append(url)
        return type("R", (), {"status": self.status, "content": self.content, "text": ""})()


@pytest.fixture
def calls(monkeypatch):
    got = {"shot": []}

    async def shot(url, text=None, smart=True):
        got["shot"].append((url, text))
        return got.get("png")

    monkeypatch.setattr(shots, "screenshot", shot)
    return got


def pick(p, fetcher=None, **kw):
    args = dict(source=None, url=URL, confirmed=True, key_phrase="в API-кредитах", title="Борщ", cards=CARDS, dates=DATES)
    return pick_images(p, fetcher or Fetch(), **{**args, **kw})


async def test_official_image_wins_and_is_shared(tmp_path, calls):
    p = passport(tmp_path, "[source, card, screenshot]")
    got = await pick(p, Fetch(content=image()), source=SRC)
    assert (got.way, got.image_url, got.per_lang) == ("source", SRC, {}) and got.shared.startswith(b"\xff\xd8")
    assert calls["shot"] == []


async def test_bad_official_image_falls_to_card_per_language(tmp_path, calls):
    p = passport(tmp_path, "[source, card, screenshot]")
    got = await pick(p, Fetch(content=image((300, 150))), source=SRC)          # мала — не годится
    assert got.way == "card" and got.shared is None and set(got.per_lang) == {"uk", "en"}
    assert all(Image.open(io.BytesIO(b)).size == (1280, 720) for b in got.per_lang.values())
    assert got.per_lang["uk"] != got.per_lang["en"]                              # у каждого языка своя


async def test_card_needs_all_languages_else_screenshot_framed(tmp_path, calls):
    p = passport(tmp_path, "[card, screenshot, cover]")
    calls["png"] = image((1000, 500), "PNG")
    got = await pick(p, cards={"uk": CARDS["uk"], "en": {**CARDS["en"], "big": ""}})   # на en главного нет
    assert got.way == "screenshot" and set(got.per_lang) == {"uk", "en"} and calls["shot"] == [(URL, "в API-кредитах")]


async def test_screenshot_refused_or_unconfirmed_falls_to_cover(tmp_path, calls):
    p = passport(tmp_path, "[screenshot, cover]")
    calls["png"] = None                                                         # сервис: 422 или ошибка
    got = await pick(p)
    assert got.way == "cover" and got.shared.startswith(b"\x89PNG") and calls["shot"] == [(URL, "в API-кредитах")]
    calls["png"], calls["shot"] = PNG, []
    assert (await pick(p, confirmed=False)).way == "cover" and calls["shot"] == []   # чужая страница — не снимаем


async def test_none_stops_and_screenshot_needs_phrase(tmp_path, calls):
    assert (await pick(passport(tmp_path / "a", "[source, none, cover]"))).way == "none"
    got = await pick(passport(tmp_path / "b", "[screenshot]"), key_phrase=None)
    assert got.way == "none" and calls["shot"] == []


async def test_official_image_checks(monkeypatch):
    assert await official_image(Fetch(404, image()), SRC) is None
    assert await official_image(Fetch(content=b"not an image"), SRC) is None
    assert await official_image(Fetch(content=image((1200, 630))), "https://x.example/logo.png") is None   # в адресе logo
    flat = io.BytesIO()
    Image.new("RGB", (1200, 630), "#F4F1EA").save(flat, "PNG")
    assert await official_image(Fetch(content=flat.getvalue()), SRC) is None                    # логотип на плашке
    webp = io.BytesIO()
    Image.effect_noise((1200, 630), 80).convert("RGB").save(webp, "WEBP")
    got = await official_image(Fetch(content=webp.getvalue()), SRC)
    assert got is not None and got.startswith(b"\xff\xd8")                                       # WebP → JPEG


async def test_screenshot_client_returns_none_when_service_down(monkeypatch):
    monkeypatch.setenv("SCREENSHOT_URL", "http://127.0.0.1:9/shot")   # никто не слушает
    assert await shots.screenshot(URL, "фраза") is None


def test_cover_is_png_1280x720():
    long = "Компания подняла лимиты для тарифов Pro и Max — и добавила кредиты на API " * 2
    for title in ("Коротко", long):
        data = cover(title, BRAND, {"background": "#101418", "text_color": "#FFFFFF", "accent": "#2EC4B6",
                                    "font": "fonts/Oswald-Bold.ttf", "logo": "avatar.png"})
        img = Image.open(io.BytesIO(data))
        assert data.startswith(b"\x89PNG") and img.format == "PNG" and img.size == (1280, 720)
