"""Материалы истории: текст страницы и выбор картинки — без базы."""
from app.pipeline.materials import extract_main_text, source_image


def test_extract_main_text_cuts_to_limit():
    paras = "".join(f"<p>Шаг {i}. " + f"Варить борщ {i} минут, помешивая. " * 40 + "</p>" for i in range(60))
    html = "<html><body><article><h1>Борщ</h1>" + paras + "</article></body></html>"
    text = extract_main_text(html)
    assert 50_000 < len(text) <= 60_000
    assert len(extract_main_text(html, limit=1000)) == 1000
    assert extract_main_text("") == ""


def _page(og: str | None) -> str:
    meta = f'<meta property="og:image" content="{og}">' if og else ""
    return f"<html><head>{meta}</head><body><p>текст</p></body></html>"


def test_source_image_og_of_primary():
    assert source_image(_page("/img/borsch.png"), "https://chef.example.com/borsch", [], None) \
        == "https://chef.example.com/img/borsch.png"


def test_source_image_skips_site_default_and_takes_first_hand_raw():
    raw = [("https://forum.example.org/a.jpg", "idea"), ("https://blog.example.net/b.jpg", "secondary"),
           ("https://chef.example.com/c.jpg", "primary")]
    got = source_image(_page("https://chef.example.com/logo.png"), "https://chef.example.com/borsch", raw,
                       "https://chef.example.com/logo.png")
    assert got == "https://chef.example.com/c.jpg"


def test_source_image_never_from_secondary_or_idea():
    raw = [("https://forum.example.org/a.jpg", "idea"), ("https://blog.example.net/b.jpg", "secondary")]
    assert source_image(None, None, raw, None) is None
