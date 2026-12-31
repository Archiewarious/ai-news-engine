"""Сервис скриншотов: POST /shot {"url": ..., "text": ...?} → PNG.

Без text — вьюпорт 1280×720. С text (дословная фраза из карточки) — первый видимый элемент с этим текстом,
прокрутка к нему и снимок ближайшего блока вокруг: поднимаемся по родителям, пока блок меньше MIN_W×MIN_H;
слишком высокий блок обрезается до вьюпорта вокруг фразы. Фраза не нашлась — обычный снимок вьюпорта.
Баннеры cookies прячутся CSS по общему списку селекторов из config.json; CSP страницы обходим (bypass_csp): иначе
строгая политика сайта не даёт вставить стиль, и снимок падает. С "smart": true снимок только если на блоке вокруг
фразы есть что показать (rules.shot_verdict) — иначе 422 с причиной; блок тогда — запись (rules.BLOCK_JS), снимок в
её границах. Запросы обрабатываются по одному:
синхронный Playwright не потокобезопасен, а нагрузка — единицы снимков в час. Слушает только сеть compose.
"""
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError, sync_playwright

import rules

log = logging.getLogger("screenshot")
CFG = json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8"))
W, H = CFG["viewport"]
MIN_W, MIN_H = CFG["min_block"]
MAX_H = CFG["max_block_height"]
TIMEOUT_MS = CFG["timeout_s"] * 1000
HIDE_CSS = ",".join(CFG["hide_selectors"]) + "{display:none!important;visibility:hidden!important}"

# Ближайший предок элемента не меньше MIN_W×MIN_H; прямоугольник — в координатах документа.
_BLOCK_JS = """([el, minW, minH]) => {
  const box = e => { const r = e.getBoundingClientRect();
    return {x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height}; };
  const target = box(el);
  let e = el;
  while (e.parentElement && e.parentElement !== document.body) {
    const b = box(e);
    if (b.w >= minW && b.h >= minH) break;
    e = e.parentElement;
  }
  return {block: box(e), target, pageW: document.documentElement.scrollWidth,
          pageH: document.documentElement.scrollHeight};
}"""

# Прилипшие шапки и плашки (position fixed/sticky) в снимке блока посреди страницы ложатся поверх него — прячем.
_HIDE_PINNED_JS = """() => { for (const e of document.querySelectorAll('body *')) {
  const p = getComputedStyle(e).position;
  if (p === 'fixed' || p === 'sticky') e.style.setProperty('visibility', 'hidden', 'important');
} }"""


def _clip(info: dict) -> dict:
    """Область снимка: блок, не меньше MIN_W×MIN_H, не выше MAX_H (тогда — вьюпорт вокруг фразы), в пределах страницы."""
    b, t = info["block"], info["target"]
    page_w, page_h = max(info["pageW"], W), max(info["pageH"], H)
    w, h = max(b["w"], MIN_W), max(b["h"], MIN_H)
    x, y = b["x"] - (w - b["w"]) / 2, b["y"] - (h - b["h"]) / 2
    if h > MAX_H:                     # блок во всю страницу — берём вьюпорт с фразой в верхней трети
        w, h = max(w, W), H
        x, y = b["x"] - (w - b["w"]) / 2, t["y"] - H / 3
    w, h = min(w, page_w), min(h, page_h)
    x = min(max(x, 0), page_w - w)
    y = min(max(y, 0), page_h - h)
    return {"x": x, "y": y, "width": w, "height": h}


class Refused(Exception):
    """Умный снимок не нужен: на блоке вокруг фразы нечего показать (текст — это то, что уже есть в посте)."""


SMART_PAD = 18   # поля вокруг записи, px


class Shooter:
    def __init__(self):
        self.pw = sync_playwright().start()
        self.browser = None

    def _browser(self):
        if self.browser is None or not self.browser.is_connected():
            # --disable-dev-shm-usage: /dev/shm в контейнере 64 МБ, Chromium падает на тяжёлых страницах.
            self.browser = self.pw.chromium.launch(args=["--disable-dev-shm-usage"])
        return self.browser

    def shot(self, url: str, text: str | None, smart: bool = False) -> bytes:
        ctx = self._browser().new_context(viewport={"width": W, "height": H}, device_scale_factor=2 if smart else 1,
                                          locale="en-US", user_agent=CFG["user_agent"] or None, bypass_csp=True)
        try:
            page = ctx.new_page()
            page.set_default_timeout(TIMEOUT_MS)
            deadline = time.monotonic() + CFG["timeout_s"]
            page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            try:   # дождаться догрузки, но не дольше settle_s
                page.wait_for_load_state("networkidle", timeout=CFG["settle_s"] * 1000)
            except PlaywrightError:
                pass
            page.add_style_tag(content=HIDE_CSS)
            left = lambda: max(int((deadline - time.monotonic()) * 1000), 1000)
            if smart:
                return self._smart(page, text, left)
            if text:
                loc = page.get_by_text(text).filter(visible=True).first
                try:
                    loc.scroll_into_view_if_needed(timeout=min(left(), CFG["find_s"] * 1000))
                    page.evaluate(_HIDE_PINNED_JS)
                    info = loc.evaluate("(el, a) => (" + _BLOCK_JS + ")([el, ...a])", [MIN_W, MIN_H])
                    return page.screenshot(type="png", full_page=True, clip=_clip(info), timeout=left(),
                                           animations="disabled")
                except PlaywrightError as e:
                    log.info("фраза %r на %s не найдена: %s — снимок вьюпорта", text, url, str(e).splitlines()[0])
                    page.evaluate("scrollTo(0, 0)")
            return page.screenshot(type="png", timeout=left(), animations="disabled")
        finally:
            ctx.close()

    def _smart(self, page, text: str | None, left) -> bytes:
        """Запись вокруг фразы по правилу rules.shot_verdict; Refused — снимать нечего или фраза не найдена."""
        if not text:
            raise Refused("нет фразы, вокруг которой снимать")
        loc = page.get_by_text(text).filter(visible=True).first
        try:
            loc.scroll_into_view_if_needed(timeout=min(left(), CFG["find_s"] * 1000))
        except PlaywrightError:
            raise Refused("фраза не найдена на странице") from None
        page.evaluate(_HIDE_PINNED_JS)
        block = loc.evaluate_handle(rules.BLOCK_JS).as_element()
        stats = block.evaluate(rules.STATS_JS)
        ok, why = rules.shot_verdict(stats)
        if not ok:
            raise Refused(why)
        b = stats["box"]
        clip = {"x": max(b["x"] - SMART_PAD, 0), "y": max(b["y"] - SMART_PAD, 0),
                "width": b["w"] + 2 * SMART_PAD, "height": b["h"] + 2 * SMART_PAD}
        return page.screenshot(type="png", full_page=True, clip=clip, timeout=left(), animations="disabled")


SHOOTER: Shooter | None = None


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):   # healthcheck
        self._reply(200 if self.path == "/health" else 404, b"ok", "text/plain")

    def do_POST(self):
        if self.path != "/shot":
            return self._reply(404, b"not found", "text/plain")
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            url, text = str(req.get("url") or ""), (str(req.get("text") or "").strip() or None)
            smart = bool(req.get("smart"))
        except (ValueError, TypeError):
            return self._reply(400, b"bad json", "text/plain")
        if not url.startswith(("http://", "https://")):
            return self._reply(400, b"url must be http(s)", "text/plain")
        t0 = time.monotonic()
        try:
            png = SHOOTER.shot(url, text, smart)
        except Refused as e:   # не ошибка страницы: снимать нечего
            log.info("%s: снимок не нужен — %s", url, e)
            return self._reply(422, str(e).encode("utf-8"), "text/plain; charset=utf-8")
        except Exception as e:   # любая ошибка страницы — 502, сервис живёт дальше
            log.warning("%s: %s", url, str(e).splitlines()[0] if str(e) else type(e).__name__)
            try:
                SHOOTER.browser and SHOOTER.browser.close()
            except Exception:
                pass
            SHOOTER.browser = None
            return self._reply(502, str(type(e).__name__).encode(), "text/plain")
        log.info("%s: %d байт за %.1f с", url, len(png), time.monotonic() - t0)
        self._reply(200, png, "image/png")

    def log_message(self, *args):   # своя строка лога в do_POST
        pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    SHOOTER = Shooter()
    HTTPServer(("0.0.0.0", CFG["port"]), Handler).serve_forever()
