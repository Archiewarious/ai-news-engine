"""Сборщик page_watch: следит за изменениями одной страницы (цены, планы, release notes).

Работа в два шага, чтобы сборщики оставались без базы:
- `collect(source, fetcher)` — сеть и нормализация: при ответе 200 кладёт текст страницы в `CollectResult.page_text`,
  элементов не даёт. 304 и ошибки — `page_text is None`. Пустой текст (селектор ничего не нашёл или текста короче
  `min_chars`) — `""`, `found` = 0 («пустой опрос»), без ETag и Last-Modified, чтобы следующий опрос снова получил
  страницу, а не 304. Иначе `found` = 1.
- `save_snapshot(conn, source, text, now)` — снимок в `page_snapshots` (только внутри транзакции приёма): первый
  снимок — без элемента; тот же текст — ничего; другой текст — элемент «<имя источника>: <первая правка или новая
  строка>», если на странице есть новое (`page_news`). Хранятся последние 10 снимков.

Новое на странице (правка ссылки в июньской записи release notes с двумя строками контекста про
MCP tunnels стала «новостью», а первоисточником — вся страница, и вышло три поста об одном) — только добавленные и
изменённые строки, без контекста, с датой своей записи (строка-дата выше: «October 29, 2026»). Строки сравниваются и
снимок хешируется после `textutil.comparable` со схлопнутыми пробелами: неразрывный, нулевой и хвостовой пробел —
не изменение и не новый снимок. Изменённая строка (похожа на прежнюю по знакам — SIMILAR, или одна почти целиком
входит в другую по словам — CONTAINED: добавили или убрали фразу, разбили строку) — изменение: сначала сама правка
«убрано: «…»; добавлено: «…»» (куски по словам, она же — заголовок элемента), потом «стало: …» и «(было: …)».
В свежей записи и на странице без дат (цены, лимиты, модели) — любое, дальше решает фильтр. В записи старше
STALE_ENTRY — с пометкой «Правка записи от …» и только если в строке изменились числа (цена, лимит, версия) или
добавлено либо убрано не меньше WORDS_CHANGED слов (снятое «off by default»); меньше и числа те же — правка
формулировки или ссылки, не новость. Строка, удалённая целиком, — не новость: страницы чистят старые записи.
Текст элемента — эти записи; он же первоисточник истории (`materials._primary`), а не снимок всей страницы.

Ключи `config`:
- `selector` — CSS-селектор основного текста (все совпадения по порядку); без него текст выделяет trafilatura.
  Страницам из карточек и таблиц (цены) нужен селектор: trafilatura теряет такие блоки.
- `exclude` — список CSS-селекторов блоков, которые удаляются из страницы до извлечения текста (баннеры, «похожие»).
- `volatile` — регулярные выражения; строка, где нашлось совпадение, выбрасывается (счётчики, баннеры).
- `min_chars` — минимум знаков текста (по умолчанию 200); короче — страница считается пустой.

Встроенно выбрасываются относительные даты вида «Updated 5 minutes ago», «Last updated yesterday», «3 days ago».
Строка таблицы — одна строка текста, ячейки через « | ».
"""
import difflib
import hashlib
import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import trafilatura

from app.collectors.base import (CollectResult, RawItemIn, element_text, fetch_source, parse_html, parse_html_text,
                                 source_config)
from app.collectors.html_list import parse_date
from app.http import DEFAULT_LANGUAGE, Fetcher
from app.textutil import comparable, numbers_in

KEEP_SNAPSHOTS = 10
NORMALIZE_VERSION = 3          # растёт при любой правке нормализации: хеши старых снимков перестают совпадать (3 — хеш по canon_text)
MIN_CHARS = 200
SNAPSHOT_MAX = 200_000         # знаков в снимке
NEWS_MAX = 50_000              # знаков в тексте элемента
TITLE_CHARS = 150              # знаков первой правки или новой строки в заголовке элемента
STALE_ENTRY = timedelta(days=7)   # правка записи старше — «правка записи от …», а не свежая запись
SIMILAR = 0.6                  # строка похожа на удалённую не меньше (SequenceMatcher.ratio) — это правка той строки
WORDS_CHANGED = 3              # добавлено или убрано слов в изменённой строке: столько и больше — изменение по сути
CONTAINED = 0.8                # доля слов короткой строки в длинной: столько и больше — та же строка с фразой больше/меньше
DATE_LINE_MAX = 40             # строка-дата записи короче
PAIRS_MAX = 2_500              # пар «удалённая × новая» строка в одном куске diff: больше — похожие не ищем

_DROP_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "nav")
_UNIT = r"(?:second|minute|hour|day|week|month|year)s?"
_AGO = rf"(?:(?:about|over|almost|less than)\s+)?(?:\d+|an?|one|a few)\s+{_UNIT}\s+ago"
_RELATIVE = rf"(?:{_AGO}|just now|today|yesterday|(?:this|last) (?:week|month|year))"
# Фраза «обновлено …» внутри строки вырезается; голая относительная дата — вся строка.
_UPDATED = re.compile(rf"\b(?:last\s+)?(?:updated|edited|modified)(?:\s+on)?:?\s+{_RELATIVE}\b\.?", re.IGNORECASE)
_BARE = re.compile(rf"{_AGO}\.?", re.IGNORECASE)


def _clean_lines(text: str, volatile: Sequence[str]) -> str:
    patterns = [re.compile(p) for p in volatile]
    out = []
    for line in text.splitlines():
        line = " ".join(_UPDATED.sub("", " ".join(line.split())).split())
        if not line or _BARE.fullmatch(line) or any(p.search(line) for p in patterns):
            continue
        out.append(line)
    return "\n".join(out)


def _drop(doc, selectors: Sequence[str]) -> None:
    for selector in selectors:
        for el in doc.cssselect(selector):
            if el.getparent() is not None:
                el.drop_tree()


def _flatten_rows(el) -> None:
    """Каждая строка таблицы — одна строка текста: ячейки td/th через « | » (иначе слова ячеек слипаются или
    разъезжаются по строкам и теряется, какое значение к какой ячейке относится)."""
    for tr in list(el.iter("tr")):
        cells = [" ".join(c.text_content().split()) for c in tr if c.tag in ("td", "th")]
        if not cells:
            continue
        tail = tr.tail
        tr.clear()
        tr.tail = tail
        tr.text = " | ".join(cells) if any(cells) else ""


def _selected_text(doc, selector: str) -> str:
    parts = []
    for el in doc.cssselect(selector):
        for bad in [e for e in el.iter(*_DROP_TAGS) if e is not el]:
            bad.drop_tree()
        _flatten_rows(el)
        parts.append(element_text(el))
    return "\n".join(parts)


def normalize_page(html: str | bytes, selector: str | None = None, volatile: Sequence[str] = (),
                   exclude: Sequence[str] = (), content_type: str | None = None) -> str:
    """Основной текст страницы: по `selector` или через trafilatura; из страницы заранее удалены блоки `exclude`;
    строки без лишних пробелов, без пустых, без относительных дат и без строк, совпавших с `volatile`.
    Байты декодируются как у остальных сборщиков (parse_html: BOM, Content-Type, meta charset).
    Пустая страница или нет основного текста — пустая строка."""
    doc = parse_html(html, content_type) if isinstance(html, bytes) else parse_html_text(html)
    if doc is None:
        return ""
    _drop(doc, exclude)
    if selector:
        text = _selected_text(doc, selector)
    else:
        text = trafilatura.extract(doc, include_comments=False, include_tables=True, include_links=False,
                                   include_images=False, deduplicate=False) or ""
    return _clean_lines(text, volatile)


def entry_date(line: str) -> date | None:
    """Дата записи, если строка — только дата («October 29, 2026», «2026-10-29»; иконка шрифта после даты не мешает)."""
    text = " ".join(comparable(line).split())
    got = parse_date(text) if 0 < len(text) <= DATE_LINE_MAX else None
    return got.date() if got else None


@dataclass(frozen=True)
class Change:
    line: str                  # новая строка
    entry: date | None         # дата записи, в которой она стоит; None — запись без даты (цены, таблицы)
    was: str | None            # строка, которую она заменила (похожая), или None — строка новая
    old_entry: bool = False    # запись старше STALE_ENTRY: правка истории страницы (ставит page_news)


def canon_line(line: str) -> str:
    """Строка для сравнения: `comparable` (NFKC, без невидимых символов) и схлопнутые пробелы."""
    return " ".join(comparable(line).split())


def canon_text(text: str) -> str:
    """Текст снимка для хеша: строки `canon_line`, пустые выброшены."""
    return "\n".join(x for x in map(canon_line, text.splitlines()) if x)


def page_changes(old: str, new: str) -> list[Change]:
    """Добавленные и изменённые строки нового текста по порядку (строки-даты сами по себе — нет). Строки сравниваются
    после `canon_line`: одинаковые после неё — не изменение."""
    a = [x for x in map(canon_line, old.splitlines()) if x]
    b = [x for x in map(canon_line, new.splitlines()) if x]
    entries, current = [], None
    for line in b:
        current = entry_date(line) or current
        entries.append(current)
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag not in ("insert", "replace"):
            continue
        added = [j for j in range(j1, j2) if not entry_date(b[j])]
        removed = a[i1:i2] if (i2 - i1) * len(added) <= PAIRS_MAX else []   # перестройка страницы — строки новые
        out += [Change(b[j], entries[j], was) for j, was in zip(added, _previous(removed, [b[j] for j in added]))]
    return out


def words_changed(was: str, line: str) -> tuple[int, int]:
    """(добавлено слов, убрано слов) в изменённой строке."""
    old, new = Counter(re.findall(r"\w+", was.casefold())), Counter(re.findall(r"\w+", line.casefold()))
    return sum((new - old).values()), sum((old - new).values())


def wording_edit(c: Change) -> bool:
    """Правка формулировки или ссылки: строка похожа на прежнюю, числа те же, добавлено и убрано меньше
    WORDS_CHANGED слов («Compatibility section» → «API support section»). Отбрасывается только в старой записи
    (`page_news`)."""
    return (c.was is not None and numbers_in(c.was) == numbers_in(c.line)
            and max(words_changed(c.was, c.line)) < WORDS_CHANGED)


def _previous(removed: list[str], added: list[str]) -> list[str | None]:
    """Прежняя строка для каждой новой (None — строка новая). Сначала по знакам (не меньше SIMILAR): удалённая строка
    достаётся одной, самой похожей новой — строка таблицы, добавленная рядом с изменённой, остаётся новой. Оставшимся —
    по словам: короткая из двух почти целиком (CONTAINED) входит в длинную, то есть в строку добавили фразу, из неё
    убрали фразу («Memory is on by default for … and off by default for …») или её разбили на две."""
    pairs = []
    for i, x in enumerate(removed):
        for j, y in enumerate(added):
            m = difflib.SequenceMatcher(None, x, y)
            if m.real_quick_ratio() >= SIMILAR and m.quick_ratio() >= SIMILAR and (r := m.ratio()) >= SIMILAR:
                pairs.append((r, i, j))
    was: list[str | None] = [None] * len(added)
    used = set()
    for _, i, j in sorted(pairs, reverse=True):
        if i not in used and was[j] is None:
            used.add(i)
            was[j] = removed[i]
    for j, y in enumerate(added):
        if was[j] is None:
            r, x = max(((_contained(x, y), x) for x in removed), default=(0.0, None))
            was[j] = x if r >= CONTAINED else None
    return was


def _contained(a: str, b: str) -> float:
    """Доля слов короткой строки, которые по порядку есть в длинной (короче трёх слов — 0)."""
    wa, wb = re.findall(r"\w+", a.casefold()), re.findall(r"\w+", b.casefold())
    short = min(len(wa), len(wb))
    if short < 3:
        return 0.0
    m = difflib.SequenceMatcher(None, wa, wb, autojunk=False)
    return sum(block.size for block in m.get_matching_blocks()) / short


def page_news(changes: list[Change], today: date) -> list[Change]:
    """Новости из изменений. Запись старше STALE_ENTRY — с пометкой `old_entry` и без правок формулировок и ссылок
    (`wording_edit`: правка истории страницы по сути — снятое «off by default» — новость, решает фильтр). В свежей
    записи и на странице без дат (цены, лимиты, модели) любое изменение — новость: «in beta» → «generally available»
    — два слова."""
    out = []
    for c in changes:
        c = replace(c, old_entry=bool(c.entry and c.entry < today - STALE_ENTRY))
        if not (c.old_entry and wording_edit(c)):
            out.append(c)
    return out


_TOKEN = re.compile(r"[$€£]?\d(?:[\d.,]*\d)?%?|\w+|[^\w\s]")   # слово, число с разделителями и валютой, знак
_EDGE = " ,.;:!?"


def edit_fragments(was: str, line: str) -> tuple[list[str], list[str]]:
    """(убрано, добавлено): куски прежней и новой строки, которые различаются, — difflib по словам (число с
    разделителями и знаком валюты — одно слово), без знаков препинания по краям."""
    a, b = list(_TOKEN.finditer(was)), list(_TOKEN.finditer(line))
    removed, added = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, [m.group() for m in a], [m.group() for m in b],
                                                       autojunk=False).get_opcodes():
        if tag in ("delete", "replace") and (x := was[a[i1].start():a[i2 - 1].end()].strip(_EDGE)):
            removed.append(x)
        if tag in ("insert", "replace") and (x := line[b[j1].start():b[j2 - 1].end()].strip(_EDGE)):
            added.append(x)
    return removed, added


def edit_summary(c: Change, colon: str = ":") -> str:
    """Что изменилось в строке: «убрано: «…»; добавлено: «…»» (в заголовке — без двоеточий); у новой строки или если
    изменились только знаки препинания — пусто."""
    if c.was is None:
        return ""
    removed, added = edit_fragments(c.was, c.line)
    return "; ".join(f"{what}{colon} " + ", ".join(f"«{x}»" for x in frags)
                     for what, frags in (("убрано", removed), ("добавлено", added)) if frags)


def news_text(news: list[Change], limit: int = NEWS_MAX) -> str:
    """Текст элемента: записи по датам («Правка записи от …» у старой), в каждой — новые строки. У изменённой сначала
    сама правка — «убрано: «…»; добавлено: «…»» (главред видит начало текста, фильтр — 800 знаков), потом «стало: …»
    и прежняя строка «(было: …)»."""
    parts, entry, was = [], ..., None
    for c in news:
        if c.entry != entry:
            entry, was = c.entry, None
            head = (f"Правка записи от {entry.isoformat()}:" if c.old_entry else f"Запись от {entry.isoformat()}:"
                    ) if entry else "Новое на странице:"
            parts += ([""] if parts else []) + [head]
        if c.was is None:
            parts.append(c.line)
        else:   # строку разбили на две — прежняя одна, её не повторяем
            parts += [x for x in (edit_summary(c), f"стало: {c.line}", f"(было: {c.was})" if c.was != was else "") if x]
        was = c.was
    text = "\n".join(parts)
    return text if len(text) <= limit else text[:limit].rstrip() + "\n… (обрезано)"


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _min_chars(config: dict) -> int:
    return int(config.get("min_chars", MIN_CHARS))


def _config_tag(config: dict) -> str:
    """`<версия нормализации>:<хеш настроек>`: всё, что меняет текст при той же странице, — настройки источника и язык
    запроса (`accept_language` источника, по умолчанию DEFAULT_LANGUAGE: после его смены первый снимок — новый
    первый, а не «изменение» всей страницы)."""
    relevant = {"selector": config.get("selector"), "volatile": list(config.get("volatile") or []),
                "exclude": list(config.get("exclude") or []), "min_chars": _min_chars(config),
                "accept_language": config.get("accept_language") or DEFAULT_LANGUAGE}
    cfg8 = hashlib.sha256(json.dumps(relevant, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
    return f"{NORMALIZE_VERSION}:{cfg8}"


async def collect(source: Any, fetcher: Fetcher) -> CollectResult:
    config = source_config(source)
    r, done = await fetch_source(source, fetcher)
    if done:
        return done
    text = normalize_page(r.content, config.get("selector"), config.get("volatile") or (), config.get("exclude") or (),
                          r.content_type)
    if not text or len(text) < _min_chars(config):
        return CollectResult([], r.status, None, None, page_text="", found=0)
    return CollectResult([], r.status, r.etag, r.last_modified, page_text=text, found=1)


async def save_snapshot(conn, source: Any, text: str, now: datetime | None = None,
                        keep: int = KEEP_SNAPSHOTS) -> list[RawItemIn]:
    """Снимок страницы источника; вызывать в транзакции приёма (вместе с записью элементов). Пустой текст снимком
    не считается; текст длиннее SNAPSHOT_MAX обрезается. Элемент — только если на странице есть новое (`page_news`
    на дату `now`).

    В `content_hash` хранится `<версия нормализации>:<хеш настроек>:<sha256 текста после canon_text>`. Элемент изменения не создаётся, если
    предыдущий снимок получен с другой нормализацией или настройками (сменили селектор — это не новость страницы:
    новый снимок становится первым) и если новый текст уже есть среди хранимых снимков (возврат к недавней версии,
    A→B→A: снимок сохраняется, элемента нет). `external_key` изменения — хеши старой и новой версии и id предыдущего
    снимка: пара хешей повторяется, когда версия вышла из окна снимков (A→B→A→B при keep=1), и второе A→B иначе
    отсеклось бы `ON CONFLICT`."""
    if not conn.is_in_transaction():
        raise RuntimeError("save_snapshot: вызывать внутри транзакции приёма")
    if not text:
        return []
    text = text[:SNAPSHOT_MAX]
    source_id = source["id"]
    tag = _config_tag(source_config(source))
    new_hash = f"{tag}:{content_hash(canon_text(text))}"   # пробелы и невидимые символы — не изменение
    rows = await conn.fetch(
        "select id, content_hash from page_snapshots where source_id = $1 order by id desc", source_id)
    last = rows[0] if rows else None
    if last is not None and last["content_hash"] == new_hash:
        return []
    returned = any(r["content_hash"] == new_hash for r in rows)
    old_text = None
    if last is not None and last["content_hash"].startswith(f"{tag}:") and not returned:
        old_text = await conn.fetchval("select text from page_snapshots where id = $1", last["id"])
    await conn.execute("insert into page_snapshots (source_id, content_hash, text) values ($1, $2, $3)",
                       source_id, new_hash, text)
    await conn.execute(
        "delete from page_snapshots where source_id = $1 and id not in"
        " (select id from page_snapshots where source_id = $1 order by id desc limit $2)", source_id, keep)
    if old_text is None:
        return []
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    if not (news := page_news(page_changes(old_text, text), today)):
        return []
    old_sha, new_sha = last["content_hash"].rsplit(":", 1)[-1], new_hash.rsplit(":", 1)[-1]
    return [RawItemIn(
        external_key=f"{old_sha[:16]}-{new_sha[:16]}-{last['id']}",
        url=source["url"],
        title=news_title(source["name"], news),
        text=news_text(news),
        published_at=None,
    )]


def news_title(name: str, news: list[Change]) -> str:
    """Заголовок элемента изменения: имя источника и первая правка — «убрано «…»; добавлено «…»» у изменённой строки,
    сама строка у новой; до TITLE_CHARS знаков."""
    head = edit_summary(news[0], colon="") or " ".join(news[0].line.split())
    return f"{name}: {head if len(head) <= TITLE_CHARS else head[:TITLE_CHARS - 1].rstrip() + '…'}"


async def rebuild_item(conn, source_id: int, name: str, external_key: str) -> tuple[str, str] | None:
    """Элемент изменения, пересобранный нынешним кодом по двум снимкам: (заголовок, текст); текст "" — нового на
    странице нет. Прежний снимок — третья часть `external_key` (`<old_sha16>-<new_sha16>-<id прежнего снимка>`), новый
    — следующий снимок того же источника с хешем new_sha; «сегодня» для старых записей — день нового снимка. None —
    ключ не того вида или снимка уже нет. Пересобирает экспорт историй (tools/export_stories.py)."""
    parts = (external_key or "").split("-")
    if len(parts) != 3 or not parts[2].isdigit():
        return None
    old16, new16, old_id = parts[0], parts[1], int(parts[2])
    old = await conn.fetchrow("select text from page_snapshots where id = $1 and source_id = $2"
                              " and split_part(content_hash, ':', 3) like $3", old_id, source_id, old16 + "%")
    new = await conn.fetchrow("select text, fetched_at from page_snapshots where source_id = $1 and id > $2"
                              " and split_part(content_hash, ':', 3) like $3 order by id limit 1",
                              source_id, old_id, new16 + "%")
    if old is None or new is None:
        return None
    news = page_news(page_changes(old["text"], new["text"]), new["fetched_at"].astimezone(timezone.utc).date())
    return (news_title(name, news), news_text(news)) if news else (f"{name}: нового нет", "")
