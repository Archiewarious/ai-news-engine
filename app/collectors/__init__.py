"""Сборщики сырья по виду источника (`sources.kind`). Реестр — `COLLECTORS` из base.py."""
from app.collectors import hn, html_list, page_watch, rss, tg_web
from app.collectors.base import COLLECTORS, CollectResult, RawItemIn

COLLECTORS.update({
    "rss": rss.collect,
    "html_list": html_list.collect,
    "tg_web": tg_web.collect,
    "hn": hn.collect,
    "page_watch": page_watch.collect,
})

__all__ = ["COLLECTORS", "CollectResult", "RawItemIn"]
