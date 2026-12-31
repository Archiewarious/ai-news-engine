"""Фирменная карточка и рамка скриншота (app/postcard.py), проверка официальной картинки (app/imagecheck.py),
правило скриншота (screenshot/rules.py), поле `card` ответа редактора."""
import importlib.util
import io
from pathlib import Path

import pytest
from PIL import Image

from app.imagecheck import image_stats, og_verdict, prepare, readme_image
from app.llm.schemas import author_schema
from app.pipeline.edit import answer_errors, card_issues
from app.postcard import card_png, card_spec, framed_png
from tests.demo_topic import ROOT

BRAND = ROOT / "brand" / "example"
CFG = {"name": "Example", "logo": "avatar.png", "font_bold": "fonts/Oswald-Bold.ttf",
       "font_medium": "fonts/Oswald-Medium.ttf", "font_mono": "fonts/IBMPlexMono-Medium.ttf",
       "background": "#10243A", "text_color": "#F7F7F2", "accent": "#2EC4B6"}
RAW = {"kicker": "Выручка компании", "big": "$16,3 млрд", "caption": "за первые полгода 2026-го", "sub": "",
       "source": "Компания · отчёт",
       "bars": [{"label": "весь 2025", "value": 4.6, "text": "$4,6 млрд"}, {"label": "1-е пол. 2026", "value": 16.3,
                                                                          "text": "$16,3 млрд"}]}


def test_card_spec_cleans_and_drops():
    assert card_spec(None) is None and card_spec("x") is None and card_spec({**RAW, "big": "  "}) is None
    s = card_spec({**RAW, "big": "  $16,3   млрд ", "bars": RAW["bars"] + [{"label": "x", "value": -1, "text": "y"}]})
    assert s["big"] == "$16,3 млрд" and len(s["bars"]) == 2
    assert card_spec({**RAW, "bars": RAW["bars"][:1]})["bars"] == []                     # одна полоса — не сравнение
    assert card_spec({**RAW, "bars": [{"label": "a", "value": "много", "text": "b"}] * 2})["bars"] == []
    assert len(card_spec({**RAW, "big": "я" * 100})["big"]) == 24


@pytest.mark.parametrize("raw", [RAW, {**RAW, "bars": [], "sub": "Музыка и шумы создаются вместе с миром " * 4},
                                 {**RAW, "kicker": "", "caption": "", "big": "Ñandú ЩЮЯ " * 3, "source": "ж" * 200}])
def test_card_png_1280x720_even_with_long_texts(raw):
    data = card_png(card_spec(raw), "@demo_ru", "26 октября", CFG, BRAND)
    img = Image.open(io.BytesIO(data))
    assert data.startswith(b"\x89PNG") and img.size == (1280, 720)


def test_card_differs_by_language_and_framed_png():
    a = card_png(card_spec(RAW), "@demo_ru", "26 октября", CFG, BRAND)
    b = card_png(card_spec({**RAW, "big": "$16.3B"}), "@demo_en", "October 26", CFG, BRAND)
    assert a != b
    shot = io.BytesIO()
    Image.new("RGB", (1300, 400), "#FFFFFF").save(shot, "PNG")
    framed = framed_png(shot.getvalue(), "Компания · 26 октября", "@demo_ru", CFG, BRAND)
    assert Image.open(io.BytesIO(framed)).size == (1280, 720)


def test_og_verdict_rules():
    good = {"edge": 0.09, "dominant": 0.2}
    assert og_verdict(good, "https://e.com/a.jpg") == (True, "есть содержание")
    assert not og_verdict(good, "https://e.com/a.jpg", is_site_default=True)[0]
    assert not og_verdict(good, "https://opengraph.githubassets.com/x/y")[0]
    assert not og_verdict(good, "https://e.com/img/Brand-Logo.png")[0]
    assert not og_verdict({"edge": 0.046, "dominant": 0.94}, "https://e.com/a.jpg")[0]      # логотип на плашке
    assert not og_verdict({"edge": 0.033, "dominant": 0.11}, "https://e.com/a.jpg")[0]      # градиент
    assert not og_verdict({"edge": 0.146, "dominant": 0.79}, "https://e.com/a.jpg")[0]      # текст на сплошном фоне


def test_image_stats_flat_vs_noise():
    flat = Image.new("RGB", (800, 400), "#F4F1EA")
    noise = Image.effect_noise((800, 400), 80).convert("RGB")
    assert image_stats(flat)["dominant"] >= 0.85 and image_stats(noise)["edge"] > 0.12


def test_prepare_converts_limits_and_rejects():
    def enc(size, fmt):
        out = io.BytesIO()
        Image.new("RGB", size, "#336699").save(out, fmt)
        return out.getvalue()
    jpeg = enc((1200, 630), "JPEG")
    assert prepare(jpeg)[0] == jpeg                                                       # JPEG как есть
    data, _ = prepare(enc((1200, 630), "WEBP"))
    assert data.startswith(b"\xff\xd8")                                                   # WebP → JPEG
    assert prepare(enc((500, 250), "PNG")) is None                                        # мала
    assert prepare(enc((2000, 400), "PNG")) is None and prepare(enc((600, 1400), "PNG")) is None   # вытянуты
    assert prepare(b"<html>") is None


class Fx:
    def __init__(self, text="", status=200):
        self.text, self.status, self.got = text, status, []

    async def get(self, url):
        self.got.append(url)
        return type("R", (), {"status": self.status, "text": self.text})()


async def test_readme_image_first_real_picture():
    readme = ("[![build](https://img.shields.io/x.svg)](u)\n![logo](docs/logo.svg)\n"
              '<img src="https://github.com/user-attachments/assets/abc" width=600>\n![ui](docs/ui.png)')
    f = Fx(readme)
    assert await readme_image(f, "https://github.com/me/tool") == "https://github.com/user-attachments/assets/abc"
    assert f.got == ["https://raw.githubusercontent.com/me/tool/HEAD/README.md"]
    assert await readme_image(Fx("![ui](docs/ui.png)"), "https://github.com/me/tool/") \
        == "https://raw.githubusercontent.com/me/tool/HEAD/docs/ui.png"
    assert await readme_image(Fx("текст"), "https://github.com/me/tool") is None
    assert await readme_image(Fx(readme, 404), "https://github.com/me/tool") is None
    assert await readme_image(Fx(readme), "https://github.com/me/tool/releases/tag/v1") is None   # не корень репозитория
    f = Fx(readme)
    assert await readme_image(f, "https://example.com/me/tool") is None and f.got == []


def _rules():
    spec = importlib.util.spec_from_file_location("shot_rules", ROOT / "screenshot" / "rules.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_shot_verdict_rules():
    verdict = _rules().shot_verdict
    base = {"words_prose": 20, "chips": 0, "tables": 0, "code": 0, "media": 0, "video": 0, "text": "Released a model"}
    assert not verdict({**base, "text": "This prospectus relates to securities", "tables": 2})[0]   # юридика — всегда нет
    assert not verdict({**base, "words_prose": 680, "tables": 1})[0]                                # сплошной текст
    assert verdict({**base, "tables": 1})[0] and verdict({**base, "code": 1})[0] and verdict({**base, "media": 1})[0]
    assert verdict({**base, "chips": 3})[0] and not verdict({**base, "chips": 3, "words_prose": 50})[0]
    ok, why = verdict({**base, "video": 1})
    assert not ok and "видео" in why


def test_author_schema_has_card_per_language():
    s = author_schema(["ru", "en"])
    assert "card" in s["required"] and set(s["properties"]["card"]["properties"]) == {"ru", "en"}
    one = s["properties"]["card"]["properties"]["ru"]
    assert set(one["required"]) == {"kicker", "big", "caption", "sub", "source", "bars"}


class P:
    languages = ["uk", "en"]


def test_answer_errors_card_all_or_nothing():
    posts = {"uk": "x", "en": "y"}
    good = {"verdict": "quiet", "facts": [{}], "posts": posts, "card": {"uk": RAW, "en": RAW}}
    assert answer_errors(P, good) == []
    assert answer_errors(P, {**good, "card": {"uk": RAW, "en": {**RAW, "big": ""}}}) \
        == ["карточка: главное (big) заполнено не на всех языках"]
    assert answer_errors(P, {**good, "card": {"uk": {**RAW, "big": ""}, "en": {**RAW, "big": ""}}}) == []   # без карточки
    assert answer_errors(P, {k: v for k, v in good.items() if k != "card"}) == []                          # старое задание


def test_card_issues_numbers_must_be_in_post():
    cards = {"ru": RAW}
    assert card_issues(cards, {"ru": "<b>Выручка выросла до $16,3 млрд</b>, в 2025 было 4,6 млрд"}) == []
    issues = card_issues(cards, {"ru": "<b>Выручка выросла до $16,3 млрд</b>"})
    assert len(issues) == 1 and issues[0].startswith("карточка RU: числа ") and issues[0].endswith("нет в тексте поста")
    assert card_issues(None, {"ru": "x"}) == [] and card_issues({"ru": {"big": ""}}, {"ru": "x"}) == []


def test_decompression_bomb_is_not_unpacked():
    """Картинка-бомба: маленький файл, огромное полотно. Размер — из заголовка, до распаковки (450 КБ занимали 1,1 ГБ
    при пределе контейнера 768 МБ)."""
    from app.imagecheck import PIXELS_MAX, as_jpeg
    out = io.BytesIO()
    Image.new("1", (8000, 6000)).save(out, "PNG")                   # 48 млн пикселей, файл — килобайты
    bomb = out.getvalue()
    assert len(bomb) < 100_000 and 8000 * 6000 > PIXELS_MAX
    assert prepare(bomb) is None and as_jpeg(bomb) is None

