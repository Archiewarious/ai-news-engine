"""Фирменная обложка поста: PNG 1280×720, рисуется кодом — не генерация.

Последний запасной вариант картинки, когда нет ни картинки источника, ни скриншота. Всё фирменное — из паспорта
темы (`modules.images.cover`): каталог бренда, цвета фона, текста и акцента, шрифт, логотип. Пути шрифта и
логотипа — от каталога бренда; абсолютный путь шрифта (системный шрифт) тоже годится.
"""
import io
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

W, H = 1280, 720
PAD = 80                 # поля
LOGO = 120               # сторона логотипа
STRIPE = 12              # акцентная полоса слева
SIZES = range(88, 31, -4)  # кегли заголовка от крупного к мелкому
MAX_LINES = 5
LINE = 1.18              # межстрочный интервал в кеглях


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Перенос по словам в ширину width; слово длиннее строки остаётся на своей строке целиком."""
    lines: list[str] = []
    for word in text.split():
        if lines and draw.textlength(f"{lines[-1]} {word}", font=font) <= width:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    return lines


def _fit(draw: ImageDraw.ImageDraw, text: str, font_path: Path, width: int, height: int):
    """Самый крупный кегль, при котором заголовок помещается в width×height не больше чем в MAX_LINES строк."""
    for size in SIZES:
        font = ImageFont.truetype(str(font_path), size)
        lines = _wrap(draw, text, font, width)
        fits = all(draw.textlength(s, font=font) <= width for s in lines)
        if fits and len(lines) <= MAX_LINES and len(lines) * size * LINE <= height:
            return font, size, lines
    font = ImageFont.truetype(str(font_path), SIZES[-1])   # не влезло и в мелкий — обрезаем строки
    lines = _wrap(draw, text, font, width)[:MAX_LINES]
    return font, SIZES[-1], lines


def cover(title: str, brand_dir: Path, cfg: dict) -> bytes:
    """PNG W×H: фон, акцентная полоса, логотип бренда сверху слева, заголовок крупно снизу."""
    img = Image.new("RGB", (W, H), cfg["background"])
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, STRIPE - 1, H), fill=cfg["accent"])
    if cfg.get("logo"):
        logo = Image.open(brand_dir / cfg["logo"]).convert("RGBA").resize((LOGO, LOGO), Image.LANCZOS)
        mask = Image.new("L", (LOGO, LOGO), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, LOGO - 1, LOGO - 1), fill=255)   # аватарка — круг
        mask = ImageChops.multiply(mask, logo.getchannel("A"))
        img.paste(logo, (PAD, PAD), mask)
    top = PAD + LOGO + 40
    box_w, box_h = W - 2 * PAD, H - top - PAD
    font, size, lines = _fit(draw, " ".join(title.split()), brand_dir / cfg["font"], box_w, box_h)
    y = H - PAD - int(len(lines) * size * LINE) + int(size * (LINE - 1))   # блок прижат к низу
    for line in lines:
        draw.text((PAD, y), line, font=font, fill=cfg["text_color"])
        y += int(size * LINE)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
