"""Проверка источников без базы: `python -m app.collectors.check [--topic <slug>]`.

Один проход по источникам паспортов (TOPICS_DIR, по умолчанию topics/), без ETag и без записи в базу. Печатает
`kind name status found items`; у page_watch вместо items — длина нормализованного текста.
"""
import argparse
import asyncio
import os
from pathlib import Path

import httpx

from app.collectors import COLLECTORS
from app.http import Fetcher, host_key
from app.passport import load_all


async def main(topic: str | None) -> int:
    passports, errors = load_all(Path(os.environ.get("TOPICS_DIR", "").strip() or "topics"))
    for slug, err in errors.items():
        print(f"тема {slug}: ошибка паспорта: {err}")
    intervals: dict[str, float] = {}
    for p in passports:                      # пауза к хосту — максимум по всем паспортам
        for host, v in p.host_intervals.items():
            intervals[host_key(host)] = max(v, intervals.get(host_key(host), 0.0))
    selected = [p for p in passports if topic is None or p.slug == topic]
    if not selected:
        print("нет тем для проверки")
        return 1
    async with httpx.AsyncClient(timeout=30) as client:
        fetcher = Fetcher(client, intervals, user_agent=os.environ.get("HTTP_USER_AGENT") or "ChannelWorks/1.0")
        for p in selected:
            for s in (s for s in p.sources if s.active):
                source = {"id": None, "url": s.url, "name": s.name, "etag": None, "last_modified": None,
                          "config": {**s.config, "accept_language": s.config.get("accept_language")
                                     or p.accept_language}}
                try:
                    r = await COLLECTORS[s.kind](source, fetcher)
                except Exception as e:
                    print(f"{s.kind}\t{s.name}\tERROR\t-\t{type(e).__name__}: {e}")
                    continue
                items = len(r.page_text or "") if s.kind == "page_watch" else len(r.items)
                print(f"{s.kind}\t{s.name}\t{r.status}\t{r.found}\t{items}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topic", help="slug темы; без него — все темы")
    raise SystemExit(asyncio.run(main(parser.parse_args().topic)))
