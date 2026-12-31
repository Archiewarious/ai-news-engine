"""Сборщик hn: Hacker News Firebase API. Адрес источника — корень API (`https://hacker-news.firebaseio.com/v0/`).

Ключи `config`:
- `lists` — какие списки читать, по умолчанию `["topstories", "showstories"]` (`<корень>/<список>.json`);
- `limit` — сколько первых id брать из каждого списка, по умолчанию 60; повторы между списками — один раз;
- `keywords` — слова (целиком, без учёта регистра) в заголовке или адресе; пусто — подходит всё;
- `min_score` — минимум очков, по умолчанию 0;
- `discussion_url` — шаблон страницы обсуждения с `{id}` (`https://news.ycombinator.com/item?id={id}`): она идёт
  первой в `links`, а у постов без внешней ссылки (Ask HN) или с негодной — в `url`; без шаблона вместо неё — адрес
  истории в API. Подставляется только `{id}`, прочие скобки остаются как есть.

Каждая история — `<корень>/item/<id>.json`; мёртвые, удалённые и не-истории отбрасываются. ETag не используется:
списки меняются постоянно, а очки историй нужны свежие. Ответ не 200 (429, 5xx) у списка или истории — опрос сразу
заканчивается: остальные запросы к хосту ушли бы в тот же лимит. Если историй уже получено — статус 200 с собранным
(и предупреждение в логе), иначе — статус ответа.
`found` — сколько историй получено (до отбора по словам и очкам).
"""
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.collectors.base import (ENTRY_ERRORS, CollectResult, RawItemIn, abs_http, element_links, element_text,
                                 parse_fragment, source_config)
from app.http import Fetcher

log = logging.getLogger(__name__)

_DEFAULT_LISTS = ("topstories", "showstories")
_DEFAULT_LIMIT = 60


def hn_matches(item: dict, config: dict) -> bool:
    if not item or item.get("type", "story") != "story" or item.get("dead") or item.get("deleted"):
        return False
    if (item.get("score") or 0) < int(config.get("min_score", 0)):
        return False
    keywords = config.get("keywords") or []
    if not keywords:
        return True
    hay = f"{item.get('title') or ''} {item.get('url') or ''}"
    return any(re.search(rf"(?<![\w]){re.escape(str(k))}(?![\w])", hay, re.IGNORECASE) for k in keywords)


def hn_item_to_raw(item: dict, config: dict, api_root: str = "") -> RawItemIn:
    template = config.get("discussion_url")
    discussion = (template.replace("{id}", str(item["id"])) if template
                  else f"{api_root.rstrip('/')}/item/{item['id']}.json")
    url = abs_http(item.get("url"), discussion) or discussion
    links, text = [], ""
    root = parse_fragment(item.get("text") or "")
    if root is not None:
        links = element_links(root, discussion, own_url=url)
        text = element_text(root)
    if url != discussion and template:
        links.insert(0, discussion)
    published = datetime.fromtimestamp(item["time"], timezone.utc) if item.get("time") else None
    return RawItemIn(
        external_key=str(item["id"]),
        url=url,
        title=" ".join((item.get("title") or "").split()),
        text=text,
        published_at=published,
        links=links,
    )


async def _json(fetcher: Fetcher, url: str):
    r = await fetcher.get(url)
    if r.status != 200:
        return r.status, None
    try:
        return r.status, json.loads(r.text)
    except ValueError:
        return r.status, None


async def collect(source: Any, fetcher: Fetcher) -> CollectResult:
    config = source_config(source)
    root = source["url"].rstrip("/")
    limit = int(config.get("limit", _DEFAULT_LIMIT))
    ids: list[int] = []
    for name in config.get("lists") or _DEFAULT_LISTS:
        status, data = await _json(fetcher, f"{root}/{name}.json")
        if status != 200:
            return CollectResult([], status, None, None)
        if not isinstance(data, list):
            return CollectResult([], 502, None, None)
        ids += [i for i in data[:limit] if i not in ids]
    items, found = [], 0
    for sid in ids:
        status, item = await _json(fetcher, f"{root}/item/{sid}.json")
        if status != 200:
            if not found:
                return CollectResult(items, status, None, None, found=found)
            # Собранное не теряем: опрос считается удачным, остальные истории — в следующий раз.
            log.warning("hn: HTTP %s на истории %r — опрос остановлен, собрано %d", status, sid, found)
            break
        if not isinstance(item, dict):
            continue
        found += 1
        try:
            if hn_matches(item, config):
                items.append(hn_item_to_raw(item, config, root))
        except ENTRY_ERRORS as e:
            log.warning("hn: история %r пропущена: %r", sid, e)
    return CollectResult(items, 200, None, None, found=found)
