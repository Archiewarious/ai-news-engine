"""Клиент сервиса скриншотов (screenshot/server.py): PNG первоисточника или None.

Сервис живёт в сети compose (`SCREENSHOT_URL`, по умолчанию http://screenshot:8000/shot). С `text` сервис снимает
блок страницы вокруг этой фразы, без — верх страницы. С `smart` (по умолчанию) — только если на блоке есть что
показать (таблица, код, график, запись изменений; юридический и сплошной текст — нет): иначе сервис отвечает 422 с
причиной. Любая ошибка или отказ (сервис лежит, таймаут, 422, не PNG) — None: скриншот лишь запасная картинка, пост
от него не зависит.
"""
import logging
import os

import httpx

from app.publish.guard import image_ok

log = logging.getLogger(__name__)

TIMEOUT = 40.0   # сервис сам укладывается в 20 с на страницу; запас на очередь из нескольких снимков


def _endpoint() -> str:
    return os.environ.get("SCREENSHOT_URL", "").strip() or "http://screenshot:8000/shot"


async def screenshot(url: str, text: str | None = None, smart: bool = True) -> bytes | None:
    body = {"url": url, **({"text": text} if text else {}), **({"smart": True} if smart else {})}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(_endpoint(), json=body)
    except httpx.HTTPError as e:
        log.info("скриншот %s не снят: %s", url, type(e).__name__)
        return None
    if r.status_code == 200 and image_ok(r.content):
        return r.content
    if r.status_code == 422:
        log.info("скриншот %s не нужен: %s", url, r.text[:200])
        return None
    log.info("скриншот %s не снят: HTTP %s, %d байт", url, r.status_code, len(r.content))
    return None
