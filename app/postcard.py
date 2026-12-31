"""Фирменная картинка поста на языке канала (PNG 1280×720), рисуется кодом — не генерация.

Два вида: карточка (`card_png`: «что это», главное крупно, подпись, опционально две полосы «было / стало», внизу «кто и
когда» и имя канала) и рамка вокруг скриншота страницы (`framed_png`). Тексты карточки пишет редактор на каждом языке
темы (`fact_card.card`), код проверяет их форму (`card_spec`) и ставит дату. Всё фирменное — из паспорта темы
(`modules.images.card`): каталог бренда, название, логотип, три шрифта, три цвета; серые тона — смесь цвета текста
и фона.
"""
import io
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

W, H = 1280, 720
PAD = 80
LOGO = 76
BARS_MAX = 3
KICKER_MAX, BIG_MAX, CAPTION_MAX, SUB_MAX, SOURCE_MAX, LABEL_MAX, VALUE_MAX = 60, 24, 80, 140, 70, 24, 24


def card_spec(raw) -> dict | None:
    """Тексты карточки одного языка из ответа редактора, приведённые к виду для `card_png`; None — карточки нет
    (не объект или пустое главное). Полосы — не меньше двух с положительным значением, иначе их нет."""
    if not isinstance(raw, dict):
        return None
    s = {k: " ".join(str(raw.get(k) or "").split()) for k in ("kicker", "big", "caption", "sub", "source")}
    if not s["big"]:
        return None
    bars = []
    for b in raw.get("bars") if isinstance(raw.get("bars"), list) else []:
        try:
            value = float(b["value"])
        except (KeyError, TypeError, ValueError):
            continue
        label, text = " ".join(str(b.get("label") or "").split()), " ".join(str(b.get("text") or "").split())
        if value > 0 and label and text:
            bars.append({"label": label[:LABEL_MAX], "value": value, "text": text[:VALUE_MAX]})
    s["bars"] = bars[:BARS_MAX] if len(bars) >= 2 else []
    return {**s, "kicker": s["kicker"][:KICKER_MAX], "big": s["big"][:BIG_MAX], "caption": s["caption"][:CAPTION_MAX],
            "sub": s["sub"][:SUB_MAX], "source": s["source"][:SOURCE_MAX]}


def _mix(fg: str, bg: str, t: float) -> str:
    a, b = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in (fg, bg))
    return "#" + "".join(f"{round(y + (x - y) * t):02X}" for x, y in zip(a, b))


class _Style:
    """Шрифты, цвета и знак бренда из `modules.images.card` (пути — от каталога бренда)."""

    def __init__(self, cfg: dict, brand_dir: Path):
        self.cfg, self.dir = cfg, Path(brand_dir)
        self.bg, self.text, self.accent = cfg["background"], cfg["text_color"], cfg["accent"]
        self.muted, self.dim = _mix(self.text, self.bg, 0.8), _mix(self.text, self.bg, 0.55)
        self.line, self.track = _mix(self.text, self.bg, 0.12), _mix(self.text, self.bg, 0.2)

    def font(self, key: str, size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.truetype(str(self.dir / self.cfg[key]), size)

    def background(self) -> Image.Image:
        img = Image.new("RGB", (W, H), self.bg)
        # Тёплый отсвет акцентного цвета в правом нижнем углу; к краю квадрата гаснет ровно в ноль.
        glow = Image.radial_gradient("L").resize((1300, 1300), Image.LANCZOS)
        glow = glow.point(lambda v: int(max(0, 255 - v * 1.415) * 0.30))
        img.paste(Image.new("RGB", glow.size, self.accent), (W - 760, H - 820), glow)
        ImageDraw.Draw(img).rectangle((0, 0, 11, H), fill=self.accent)   # акцентная полоса слева
        return img

    def brand_mark(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        x = PAD
        if self.cfg.get("logo"):
            logo = Image.open(self.dir / self.cfg["logo"]).convert("RGBA").resize((LOGO, LOGO), Image.LANCZOS)
            mask = Image.new("L", (LOGO, LOGO), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, LOGO - 1, LOGO - 1), fill=255)
            img.paste(logo, (PAD, 48), ImageChops.multiply(mask, logo.getchannel("A")))
            x += LOGO + 22
        _spaced(draw, (x, 48 + 52), self.cfg["name"].upper(), self.font("font_bold", 38), self.text, 5)


def _spaced(draw, xy, text: str, font, fill, gap: float) -> None:
    """Текст с трекингом (Pillow его не умеет): символ за символом."""
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill, anchor="ls")
        x += draw.textlength(ch, font=font) + gap


def _fit(draw, text: str, make_font, max_w: int, start: int, stop: int, step: int):
    for size in range(start, stop - 1, -step):
        f = make_font(size)
        if draw.textlength(text, font=f) <= max_w:
            return f
    return make_font(stop)


def _clip(draw, text: str, font, max_w: int) -> str:
    """Текст, обрезанный многоточием до ширины max_w (по символам)."""
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        if lines and draw.textlength(f"{lines[-1]} {word}", font=font) <= max_w:
            lines[-1] += f" {word}"
        else:
            lines.append(word)
    return lines


def _footer(draw, st: _Style, source: str, handle: str) -> None:
    draw.line((PAD, 640, W - PAD, 640), fill=st.line, width=2)
    f = st.font("font_mono", 22)
    handle_w = draw.textlength(handle, font=f)
    draw.text((PAD, 682), _clip(draw, source, f, int(W - 2 * PAD - handle_w - 30)), font=f, fill=st.dim, anchor="ls")
    draw.text((W - PAD, 682), handle, font=f, fill=st.accent, anchor="rs")


def _png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def card_png(spec: dict, handle: str, when: str | None, cfg: dict, brand_dir: Path) -> bytes:
    """Карточка поста; spec — результат `card_spec`, handle — «@имя» канала, when — дата первоисточника словами
    языка канала или None (строка «кто и когда» внизу: spec.source · when)."""
    st = _Style(cfg, brand_dir)
    img = st.background()
    d = ImageDraw.Draw(img)
    st.brand_mark(img, d)
    max_w = W - 2 * PAD
    mono = lambda size: st.font("font_mono", size)
    if spec["kicker"]:
        _spaced(d, (PAD, 196), _clip(d, spec["kicker"].upper(), mono(26), max_w), mono(26), st.accent, 2)
    d.text((PAD - 4, 405), spec["big"], font=_fit(d, spec["big"], lambda s: st.font("font_bold", s), max_w, 224, 90, 4),
           fill=st.text, anchor="ls")
    if spec["caption"]:
        cap = _fit(d, spec["caption"], lambda s: st.font("font_medium", s), max_w, 48, 30, 2)
        d.text((PAD, 496), _clip(d, spec["caption"], cap, max_w), font=cap, fill=st.muted, anchor="ls")
    if spec["bars"]:
        f = mono(24)
        label_w = max(d.textlength(b["label"], font=f) for b in spec["bars"]) + 28
        top = max(b["value"] for b in spec["bars"])
        track = max_w - label_w - 220
        for i, b in enumerate(spec["bars"]):
            y, last = 542 + i * 48, i == len(spec["bars"]) - 1
            d.text((PAD, y + 26), b["label"], font=f, fill=st.dim, anchor="ls")
            bar_w = max(int(track * b["value"] / top), 6)
            d.rounded_rectangle((PAD + label_w, y, PAD + label_w + bar_w, y + 32), 4,
                                fill=st.accent if last else st.track)
            d.text((PAD + label_w + bar_w + 16, y + 26), b["text"], font=f, fill=st.text if last else st.muted,
                   anchor="ls")
    elif spec["sub"]:
        f = mono(28)
        lines = _wrap(d, spec["sub"], f, max_w)
        if len(lines) > 2:
            lines = [lines[0], _clip(d, " ".join(lines[1:]), f, max_w)]
        for i, line in enumerate(lines):
            d.text((PAD, 560 + i * 40), line, font=f, fill=st.dim, anchor="ls")
    _footer(d, st, " · ".join(x for x in (spec["source"], when) if x), handle)
    return _png(img)


def framed_png(shot: bytes, source: str, handle: str, cfg: dict, brand_dir: Path) -> bytes:
    """Скриншот страницы в фирменной рамке: окно со скруглением и тенью на фоне бренда, знак бренда и строка
    «кто и когда» внизу."""
    st = _Style(cfg, brand_dir)
    img = st.background()
    d = ImageDraw.Draw(img)
    st.brand_mark(img, d)
    pic = Image.open(io.BytesIO(shot)).convert("RGB")
    box_w, box_h = W - 2 * PAD, 640 - 150 - 24
    scale = min(box_w / pic.width, box_h / pic.height)
    pic = pic.resize((max(int(pic.width * scale), 1), max(int(pic.height * scale), 1)), Image.LANCZOS)
    x, y = (W - pic.width) // 2, 150 + (box_h - pic.height) // 2
    shadow = Image.new("RGBA", (pic.width + 80, pic.height + 80), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((40, 48, pic.width + 40, pic.height + 48), 14, fill=(0, 0, 0, 170))
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    img.paste(shadow, (x - 40, y - 40), shadow)
    mask = Image.new("L", pic.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, pic.width - 1, pic.height - 1), 12, fill=255)
    img.paste(pic, (x, y), mask)
    _footer(d, st, source, handle)
    return _png(img)
