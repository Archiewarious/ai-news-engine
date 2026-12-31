"""Годится ли официальная картинка источника как картинка поста.

`og_verdict` — чистая функция над числами `image_stats`: логотип на плашке, градиент заголовка-заглушки, шаблонная
карточка хостинга и текст на сплошном фоне — не картинка поста, а пустое место в ленте. `prepare` приводит файл к
JPEG/PNG до 8 МБ (Telegram других не принимает; WebP, AVIF и GIF — в JPEG) и отсеивает мелкие и вытянутые.
`readme_image` — первая картинка README репозитория GitHub: у репозитория это интерфейс программы, а не шаблон.
Пороги подобраны на реальных og:image.
"""
import io
import re
from urllib.parse import urljoin, urlsplit

from PIL import Image, ImageFilter

from app.publish.guard import IMAGE_MAX_BYTES, image_ok

MIN_W, MIN_H = 600, 300      # меньше — миниатюра, в ленте расплывается
MAX_WIDE, MAX_TALL = 3.0, 2.0   # ширина/высота и высота/ширина: баннер-полоса или афиша в колонку — нет
EDGE_MIN = 0.06              # доля контурных пикселей: меньше — градиент или заголовок на однотонном фоне
EDGE_TEXT = 0.12             # столько контуров при преобладании одного цвета — это крупный текст, а не изображение
DOMINANT_SOLID = 0.85        # столько занимает самый частый цвет — логотип на плашке
DOMINANT_TEXT = 0.60
TEMPLATE_HOSTS = ("opengraph.githubassets.com",)   # картинки-шаблоны хостинга: название и описание на белом фоне
_LOGO_NAME = re.compile(r"logo|favicon", re.I)
_BADGE_HOST = re.compile(r"shields\.io|badge|travis-ci|codecov|coveralls|buymeacoffee|ko-fi", re.I)


def image_stats(img: Image.Image) -> dict:
    """edge — доля «контурных» пикселей на миниатюре 320 px; dominant — доля самого частого из 16 цветов."""
    im = img.convert("RGB")
    im.thumbnail((320, 320))
    edges = im.convert("L").filter(ImageFilter.FIND_EDGES)
    edge = sum(1 for v in edges.tobytes() if v > 24) / (im.width * im.height)
    colors = im.quantize(16).convert("RGB").getcolors(16)   # (сколько пикселей, цвет)
    return {"edge": round(edge, 3), "dominant": round(max(n for n, _ in colors) / (im.width * im.height), 2)}


def og_verdict(stats: dict, url: str = "", is_site_default: bool = False) -> tuple[bool, str]:
    """(годится ли, почему нет или «есть содержание»)."""
    if is_site_default:
        return False, "картинка совпадает с og:image главной страницы сайта (заглушка)"
    if any(h in url for h in TEMPLATE_HOSTS):
        return False, "шаблонная карточка хостинга (название на белом фоне)"
    if _LOGO_NAME.search(urlsplit(url).path):
        return False, "в адресе картинки «logo»"
    if stats["dominant"] >= DOMINANT_SOLID:
        return False, f"сплошной фон ({stats['dominant']:.0%}), вероятно логотип на плашке"
    if stats["edge"] < EDGE_MIN:
        return False, f"нет деталей (контуров {stats['edge']:.3f}): градиент или заголовок-заглушка"
    if stats["edge"] >= EDGE_TEXT and stats["dominant"] >= DOMINANT_TEXT:
        return False, "текст на сплошном фоне: заголовок-картинка, а не изображение"
    return True, "есть содержание"


PIXELS_MAX = 40_000_000       # пикселей в картинке: больше — не распаковываем (бомба: 450 КБ файла — 1,1 ГБ памяти)


def _open(data: bytes) -> Image.Image | None:
    """Картинка из байтов, распакованная, или None — не картинка, битая или больше PIXELS_MAX пикселей. Размер
    читается из заголовка до распаковки (`load()` шёл раньше проверки размера, а у
    контейнера 768 МБ)."""
    try:
        im = Image.open(io.BytesIO(data))
        if im.width * im.height > PIXELS_MAX:
            return None
        im.load()
    except Exception:   # битый файл, не картинка, бомба декомпрессии
        return None
    return im


def as_jpeg(data: bytes, max_side: int = 2560) -> bytes | None:
    """Картинка любого формата как JPEG (прозрачность — на белом, длинная сторона не больше max_side); None — не
    картинка. Так перекодируем для Telegram: WebP и прочее он не принимает, а слишком большое фото — 400."""
    if (im := _open(data)) is None:
        return None
    rgba = im.convert("RGBA")
    flat = Image.new("RGB", im.size, "#FFFFFF")
    flat.paste(rgba, mask=rgba.getchannel("A"))
    flat.thumbnail((max_side, max_side))
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=90)
    return out.getvalue()


def telegram_bytes(data: bytes) -> bytes | None:
    """Файл, который Telegram примет как фото: JPEG/PNG до 8 МБ как есть, остальное — JPEG (`as_jpeg`); None — не
    картинка или после перекодирования всё ещё больше 8 МБ."""
    if image_ok(data):
        return data
    out = as_jpeg(data)
    return out if out is not None and image_ok(out) else None


def prepare(data: bytes) -> tuple[bytes, Image.Image] | None:
    """(файл JPEG/PNG до 8 МБ, картинка для `image_stats`) или None — не картинка, мала или вытянута. Не JPEG/PNG
    (WebP, AVIF, GIF) и слишком тяжёлые — перекодируются в JPEG."""
    if (im := _open(data)) is None:
        return None
    if im.width < MIN_W or im.height < MIN_H or im.width / im.height > MAX_WIDE or im.height / im.width > MAX_TALL:
        return None
    if im.format in ("JPEG", "PNG") and image_ok(data):
        return data, im
    flat = Image.new("RGB", im.size, "#FFFFFF")
    rgba = im.convert("RGBA")
    flat.paste(rgba, mask=rgba.getchannel("A"))
    for width in (None, 2560, 1600):
        pic = flat if width is None else flat.resize((width, max(int(flat.height * width / flat.width), 1)))
        out = io.BytesIO()
        pic.save(out, "JPEG", quality=90)
        if len(out.getvalue()) <= IMAGE_MAX_BYTES:
            return out.getvalue(), flat
    return None


_MD_IMG = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)")
_HTML_IMG = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.I)
_GITHUB_REPO = re.compile(r"^/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


async def readme_image(fetcher, url: str) -> str | None:
    """Первая картинка README (PNG/JPEG/WebP, не значок статуса) репозитория github.com/<владелец>/<имя>; адрес
    — не репозиторий или картинки нет — None. README берём с raw.githubusercontent.com, ветка по умолчанию — HEAD."""
    parts = urlsplit(url)
    m = _GITHUB_REPO.match(parts.path) if parts.hostname in ("github.com", "www.github.com") else None
    if m is None:
        return None
    base = f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/HEAD/"
    try:
        r = await fetcher.get(base + "README.md")
    except Exception:
        return None
    if r.status != 200:
        return None
    found = [(x.start(), x.group(1)) for x in _MD_IMG.finditer(r.text)] \
        + [(x.start(), x.group(1)) for x in _HTML_IMG.finditer(r.text)]
    for _, src in sorted(found):
        src = urljoin(base, src.strip())
        if not src.startswith(("http://", "https://")) or _BADGE_HOST.search(src):
            continue
        if urlsplit(src).path.lower().endswith((".svg", ".gif")):   # векторная и анимация: Telegram как фото не примет
            continue
        return src
    return None
