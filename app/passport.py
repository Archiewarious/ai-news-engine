"""Паспорт темы: topics/_defaults.yaml → topics/<slug>/passport.yaml → запись канала.

Код не знает ни одной темы: типы постов, метки источников, каналы и источники приходят из паспорта. Каждый следующий уровень меняет только указанные поля: словари сливаются по ключам, списки и
значения заменяются целиком. Ошибка в паспорте — ValueError с путём к полю, тема не загружается.
"""
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg
import yaml
from lxml.cssselect import CSSSelector, SelectorError

from app.collectors import COLLECTORS
from app.config import LANGS
from app.llm.costs import PRICES
from app.textutil import canonical_url

KINDS = tuple(COLLECTORS)  # виды источников = реестр сборщиков: новый вид — файл в app/collectors/ и строка регистрации
TRUSTS = ("official", "primary", "secondary", "idea")
PLATFORMS = ("telegram", "threads")
FACTCHECK_MODES = ("strict", "relaxed", "off")
IMAGE_SOURCES = ("source", "card", "screenshot", "cover", "none")
FIRSTHAND = ("official", "primary")   # первоисточники: только у них fast и must_not_miss

_FREQ_KEYS = ("max_per_day", "max_loud_per_day", "max_silent_per_day", "min_loud_score")
_SCHEDULE_KEYS = {"timezone", "slots", "quiet"}
_TOP_KEYS = {"slug", "name", "languages", "channels", "post_types", "slot_preference", "entity_weight",
             "sources",                                                      # только паспорт
             "schedule", "frequency", "http", "health", "modules", "models"}  # и умолчания
_CHANNEL_KEYS = {"lang", "platform", "external_id", "username", "bot_key", "signature", "active", *_SCHEDULE_KEYS,
                 *_FREQ_KEYS}
_POST_TYPE_KEYS = ("fresh_hours", "tg_target_chars", "deadline_minutes")
# Необязательные ключи типа: description — что это за тип, одной-двумя фразами (видит автор);
# author_post_is_primary — пост человека о своём из ленты — первоисточник его слов; author_post_first_person — то же, но
# только если автор в заголовке или начале текста говорит о себе (интеграция: свой плагин — да, анонс продукта —
# нет, его первоисточник ищет репортёр); can_be_urgent — история этого типа может быть срочной (у
# остальных типов главред снимает urgent кодом); template — старое поле, не читается (убрать вместе с синонимами).
_POST_TYPE_FLAGS = ("author_post_is_primary", "author_post_first_person", "can_be_urgent")
_SOURCE_KEYS = {"kind", "name", "url", "trust", "entity", "poll_minutes", "fast", "must_not_miss",
                "post_type_hint", "config", "active"}
# Модули конвейера: модуль → его настройки сверх enabled (все обязательны, значения — из _defaults.yaml).
MODULES = {
    "collectors": ("kinds",),
    "cluster": ("window_hours", "dedup_days"),
    "select": (),
    # Главред: запуски по расписанию (UTC), окно кандидатов (ч), историй за запуск.
    "chief": ("times", "window_hours", "max_picks"),
    # Автор: политика первоисточника (strict, relaxed, off) и лимит несрочных историй в сутки (UTC).
    "edit": ("factcheck", "max_written_per_day"),
    "report": (),        # Репортёр перед редактором, если главред задал вопрос читателя
    "batch": (),         # задания через Batch; выключен — все обычными запросами
    "images": ("order", "cover", "card"),
    "moderation": ("autopilot_default", "urgent_remind_minutes", "urgent_escalate_minutes"),
    "schedule": (),
    "publish_telegram": (),
    "publish_threads": (),
    "metrics": (),
}
# Старые имена настроек — на один релиз: модуль и ключ → ключ modules.edit.
_RENAMED = {("card", "factcheck"): "factcheck", ("select", "max_written_per_day"): "max_written_per_day"}
_HEALTH_KEYS = ("empty_polls_alert", "empty_polls_alert_must_not_miss")
# Шаги конвейера, у которых своя модель (секция models); у каждого — model и effort.
MODEL_STEPS = ("select", "chief", "edit", "factcheck", "read", "report")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# CSS-селекторы в config источника по виду; у html_list `item` обязателен.
_SELECTORS = {"html_list": ("item", "link", "title", "date", "text"), "page_watch": ("selector",)}
_HHMM = re.compile(r"\d{2}:\d{2}")
_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
_COVER_KEYS = {"brand", "background", "text_color", "accent", "font", "logo"}
_CARD_KEYS = {"brand", "name", "logo", "font_bold", "font_medium", "font_mono", "background", "text_color", "accent"}
_SIGNATURE = re.compile(r"@[A-Za-z][A-Za-z0-9_]{3,31}")   # подпись канала: @username Telegram
_NAME = re.compile(r"[a-z][a-z0-9_]*")   # имена типов постов: в JSON-схемах и промптах


@dataclass(frozen=True)
class PostType:
    fresh_hours: int
    deadline_minutes: int
    author_post_is_primary: bool = False   # пост автора о своём проекте — первоисточник
    author_post_first_person: bool = False # то же, только если автор говорит о себе (заголовок, начало текста)
    can_be_urgent: bool = False            # только такие типы бывают срочными
    tg_target_chars: int = 0               # цель длины для автора
    description: str = ""                  # что это за тип — автору


@dataclass(frozen=True)
class SourceSpec:
    kind: str
    name: str
    url: str
    trust: str
    entity: str | None       # метка для entity_weight; без весов у темы необязательна
    poll_minutes: int
    fast: bool = False
    must_not_miss: bool = False
    post_type_hint: str | None = None
    config: dict = field(default_factory=dict)
    active: bool = True      # false — источник оставлен в паспорте, но не опрашивается


@dataclass(frozen=True)
class ChannelSpec:
    """Канал со значениями после слияния уровней. external_id пуст только у неактивного канала."""
    lang: str
    platform: str
    external_id: str | None
    username: str | None
    bot_key: str | None
    timezone: str
    slots: list[time]
    quiet_from: time
    quiet_to: time
    max_per_day: int
    max_loud_per_day: int
    max_silent_per_day: int
    min_loud_score: int   # обычная история ниже этой оценки выходит только тихо
    active: bool
    signature: str | None = None   # подпись канала в конце поста (@username); ставит код, не автор


@dataclass(frozen=True)
class Passport:
    slug: str
    name: str
    languages: list[str]
    channels: list[ChannelSpec]
    post_types: dict[str, PostType]
    slot_preference: list[list[str]]
    entity_weight: dict[str, float]
    modules: dict[str, dict]                 # модуль → {enabled, его настройки} после слияния и проверки
    models: dict[str, dict]                  # шаг → {model, effort}
    host_intervals: dict[str, float]
    accept_language: str                     # язык страниц в запросах сборщиков (источник — config.accept_language)
    empty_polls_alert: int                   # пустых опросов подряд до алерта
    empty_polls_alert_must_not_miss: int     # то же у источника must_not_miss
    sources: list[SourceSpec]
    dir: Path
    hash: str

    @property
    def max_fresh_hours(self) -> int:
        return max(t.fresh_hours for t in self.post_types.values())

    def module(self, name: str) -> dict:
        """Настройки модуля: p.module("edit")["factcheck"]. Неизвестное имя — KeyError (опечатка в коде)."""
        return self.modules[name]

    def enabled(self, name: str) -> bool:
        return self.modules[name]["enabled"]

    def llm_mode(self, urgent: bool) -> str:
        """Режим задания ИИ: срочное или тема без `modules.batch` — обычный запрос, иначе Batch."""
        return "sync" if urgent or not self.enabled("batch") else "batch"

    def signature(self, lang: str) -> str | None:
        """Подпись канала Telegram на языке lang (из записи канала); нет — None."""
        return next((c.signature for c in self.channels if c.lang == lang and c.platform == "telegram"
                     and c.signature), None)


def merge(base: Any, over: Any) -> Any:
    """Словари сливаются по ключам (вглубь), всё остальное — в том числе списки — заменяется."""
    if isinstance(base, dict) and isinstance(over, dict):
        return {**base, **{k: merge(base[k], v) if k in base else v for k, v in over.items()}}
    return over


# --- проверки значений: where — путь к полю для текста ошибки ---

def _fail(where: str, msg: str):
    raise ValueError(f"{where}: {msg}")


def _dict(v: Any, where: str) -> dict:
    if not isinstance(v, dict):
        _fail(where, f"ожидается словарь, а не {v!r}")
    return v


def _list(v: Any, where: str) -> list:
    if not isinstance(v, list):
        _fail(where, f"ожидается список, а не {v!r}")
    return v


def _keys(d: dict, allowed, where: str) -> None:
    unknown = sorted(str(k) for k in set(d) - set(allowed))
    if unknown:
        _fail(where, f"неизвестный ключ {', '.join(map(repr, unknown))}; допустимо: {', '.join(sorted(allowed))}")


def _need(d: dict, keys, where: str) -> None:
    missing = [k for k in keys if k not in d]
    if missing:
        _fail(where, f"не задано: {', '.join(missing)}")


def _str(v: Any, where: str) -> str:
    if not isinstance(v, str) or not v.strip():
        _fail(where, f"ожидается непустая строка, а не {v!r}")
    return v.strip()


def _name(v: Any, where: str) -> str:
    if not isinstance(v, str) or not _NAME.fullmatch(v):
        _fail(where, f"{v!r} — имя из строчных латинских букв, цифр и «_», с буквы в начале")
    return v


def _opt_str(v: Any, where: str) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, int) and not isinstance(v, bool):   # chat_id без кавычек YAML читает числом
        return str(v)
    return _str(v, where)


def _int(v: Any, where: str, min_value: int = 1) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < min_value:
        _fail(where, f"ожидается целое ≥ {min_value}, а не {v!r}")
    return v


def _num(v: Any, where: str) -> float:
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v < float("inf"):
        _fail(where, f"ожидается число ≥ 0, а не {v!r}")
    return float(v)


def _bool(v: Any, where: str) -> bool:
    if not isinstance(v, bool):
        _fail(where, f"ожидается true или false, а не {v!r}")
    return v


def _choice(v: Any, where: str, choices: tuple[str, ...]) -> str:
    if v not in choices:
        _fail(where, f"{v!r} — допустимо: {', '.join(choices)}")
    return v


def _time(v: Any, where: str) -> time:
    if isinstance(v, int):   # YAML 1.1: 09:00 без кавычек — число минут
        _fail(where, f"{v!r} — время пишется строкой в кавычках, например \"09:00\"")
    if not isinstance(v, str) or not _HHMM.fullmatch(v):
        _fail(where, f"{v!r} — ожидается время \"ЧЧ:ММ\"")
    try:
        return time.fromisoformat(v)
    except ValueError:
        _fail(where, f"{v!r} — нет такого времени")


def _inside(topic_dir: Path, rel: Any, where: str) -> Path:
    """Файл темы по относительному пути; вне каталога темы или отсутствует — ValueError."""
    rel = _str(rel, where)
    if "\\" in rel:   # на Windows нашёлся бы, на сервере — нет
        _fail(where, f"{rel!r} — путь пишется через /, а не \\")
    root = topic_dir.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root):
        _fail(where, f"{rel!r} — вне каталога темы")
    if not path.is_file():
        _fail(where, f"нет файла {rel!r} в каталоге темы")
    return path


def _read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"нет файла {path}") from None
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: ошибка YAML: {e}") from None
    return _dict({} if data is None else data, str(path))


def _hash(defaults_path: Path, topic_dir: Path) -> str:
    """sha256 по _defaults.yaml и всем файлам каталога темы (с их путями)."""
    h = hashlib.sha256(defaults_path.read_bytes())
    files = sorted((f.relative_to(topic_dir).as_posix(), f) for f in topic_dir.rglob("*")
                   if f.is_file() and "__pycache__" not in f.parts)
    for rel, f in files:
        h.update(b"\0" + rel.encode() + b"\0")
        h.update(f.read_bytes())
    return h.hexdigest()


# --- загрузка ---

def _channel(rec: Any, where: str, languages: list[str], schedule: dict, frequency: dict) -> ChannelSpec:
    rec = _dict(rec, where)
    _keys(rec, _CHANNEL_KEYS, where)
    _need(rec, ("lang", "platform"), where)
    lang = rec["lang"]
    if lang not in languages:
        _fail(f"{where}.lang", f"{lang!r} нет в languages ({', '.join(languages)})")
    platform = _choice(rec["platform"], f"{where}.platform", PLATFORMS)
    eff = merge(merge(schedule.get(lang, {}), frequency), rec)
    _need(eff, ("timezone", "slots", "quiet", *_FREQ_KEYS), f"{where} (с умолчаниями schedule.{lang} и frequency)")

    tz = _str(eff["timezone"], f"{where}.timezone")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        _fail(f"{where}.timezone", f"{tz!r} — неизвестный часовой пояс")
    slots = sorted({_time(s, f"{where}.slots[{i}]") for i, s in enumerate(_list(eff["slots"], f"{where}.slots"))})
    if not slots:
        _fail(f"{where}.slots", "нужен хотя бы один слот")
    quiet = _list(eff["quiet"], f"{where}.quiet")
    if len(quiet) != 2:
        _fail(f"{where}.quiet", f"ожидается [\"с\", \"до\"], а не {quiet!r}")
    quiet_from, quiet_to = _time(quiet[0], f"{where}.quiet[0]"), _time(quiet[1], f"{where}.quiet[1]")
    if quiet_from == quiet_to:
        _fail(f"{where}.quiet", f"{quiet!r} — начало и конец тихих часов совпадают")
    for s in slots:   # тихие часы [с, до), «с» > «до» — через полночь
        if (quiet_from <= s < quiet_to) if quiet_from < quiet_to else (s >= quiet_from or s < quiet_to):
            _fail(f"{where}.slots", f"слот {s:%H:%M} попадает в тихие часы {quiet[0]}–{quiet[1]}")

    active = _bool(eff.get("active", True), f"{where}.active")
    external_id = _opt_str(eff.get("external_id"), f"{where}.external_id")
    bot_key = _opt_str(eff.get("bot_key"), f"{where}.bot_key")
    if active and external_id is None:
        _fail(f"{where}.external_id", "у активного канала должен быть id (или active: false)")
    if active and platform == "telegram" and bot_key is None:
        _fail(f"{where}.bot_key", "у активного канала Telegram должно быть имя переменной с токеном бота")
    if platform == "threads" and bot_key is not None:
        _fail(f"{where}.bot_key", "у канала Threads бота нет — его токен лежит в platform_tokens")
    signature = _opt_str(eff.get("signature"), f"{where}.signature")
    if signature is not None:
        if platform != "telegram":
            _fail(f"{where}.signature", "подпись бывает только у канала Telegram")
        if not _SIGNATURE.fullmatch(signature):
            _fail(f"{where}.signature", f"{signature!r} — ожидается @имя канала, например \"@my_channel\"")
    username = _opt_str(eff.get("username"), f"{where}.username")
    if username is not None:
        username = username.removeprefix("@")
        if not username:
            _fail(f"{where}.username", "пустое имя после @")
    return ChannelSpec(
        lang=lang, platform=platform, external_id=external_id,
        username=username, bot_key=bot_key, timezone=tz, slots=slots, quiet_from=quiet_from, quiet_to=quiet_to,
        max_per_day=_int(eff["max_per_day"], f"{where}.max_per_day"),
        max_loud_per_day=_int(eff["max_loud_per_day"], f"{where}.max_loud_per_day", 0),
        max_silent_per_day=_int(eff["max_silent_per_day"], f"{where}.max_silent_per_day", 0),
        min_loud_score=_int(eff["min_loud_score"], f"{where}.min_loud_score", 0),
        active=active, signature=signature)


def _selectors(kind: str, config: dict, where: str) -> None:
    """CSS-селекторы config компилируются так же, как в сборщиках (lxml el.cssselect, переводчик html):
    ошибка в селекторе видна при загрузке паспорта, а не тихим «пустым опросом» потом."""
    if kind == "html_list" and config.get("item") is None:
        _fail(f"{where}.item", "у html_list нужен CSS-селектор элемента списка")
    def check(value: Any, at: str) -> None:
        selector = _str(value, at)
        try:
            CSSSelector(selector, translator="html")
        except SelectorError as e:
            _fail(at, f"{selector!r} — не CSS-селектор: {e}")

    for key in _SELECTORS.get(kind, ()):
        if config.get(key) is not None:
            check(config[key], f"{where}.{key}")
    if kind == "page_watch" and config.get("exclude") is not None:
        for i, selector in enumerate(_list(config["exclude"], f"{where}.exclude")):
            check(selector, f"{where}.exclude[{i}]")


def _source(rec: Any, where: str, post_type, entity_weight: dict[str, float]) -> SourceSpec:
    rec = _dict(rec, where)
    _keys(rec, _SOURCE_KEYS, where)
    _need(rec, ("kind", "name", "url", "trust", "poll_minutes"), where)
    url = _str(rec["url"], f"{where}.url")
    try:
        parts = urlsplit(url)
        ok = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:   # кривой порт или IPv6
        ok = False
    if not ok:
        _fail(f"{where}.url", f"{url!r} — ожидается http(s)-адрес с хостом")
    trust = _choice(rec["trust"], f"{where}.trust", TRUSTS)
    fast = _bool(rec.get("fast", False), f"{where}.fast")
    must_not_miss = _bool(rec.get("must_not_miss", False), f"{where}.must_not_miss")
    for key, value in (("fast", fast), ("must_not_miss", must_not_miss)):
        if value and trust not in FIRSTHAND:
            _fail(f"{where}.{key}", f"только у первоисточника ({', '.join(FIRSTHAND)}), а здесь trust: {trust}")
    entity = rec.get("entity")
    if entity_weight:
        if not isinstance(entity, str) or entity not in entity_weight:
            _fail(f"{where}.entity", f"{entity!r} нет в entity_weight ({', '.join(entity_weight)})")
    elif entity is not None:
        entity = _str(entity, f"{where}.entity")
    hint = rec.get("post_type_hint")
    kind = _choice(rec["kind"], f"{where}.kind", KINDS)
    config = _dict(rec.get("config", {}), f"{where}.config")
    _selectors(kind, config, f"{where}.config")
    if "accept_language" in config:
        config["accept_language"] = _str(config["accept_language"], f"{where}.config.accept_language")
    return SourceSpec(
        kind=kind, name=_str(rec["name"], f"{where}.name"), url=url,
        trust=trust, entity=entity, poll_minutes=_int(rec["poll_minutes"], f"{where}.poll_minutes"),
        fast=fast, must_not_miss=must_not_miss,
        post_type_hint=None if hint is None else post_type(hint, f"{where}.post_type_hint"),
        config=config, active=_bool(rec.get("active", True), f"{where}.active"))


def _renamed(raw: dict) -> dict:
    """Старые имена настроек (`_RENAMED`) → modules.edit. Старое имя есть только в паспорте темы (в умолчаниях его нет),
    поэтому оно перекрывает значение из умолчаний. Модуля card больше нет: от него читается только factcheck."""
    edit = dict(raw.get("edit") or {})
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in raw.items()}
    for (module, key), new in _RENAMED.items():
        if isinstance(out.get(module), dict) and key in out[module]:
            edit[new] = out[module].pop(key)
    out.pop("card", None)
    return {**out, "edit": edit}


def _modules(raw: Any, where: str, post_type) -> dict[str, dict]:
    """modules после слияния: известные модули и ключи, у каждого enabled и все его настройки."""
    raw = _renamed(_dict(raw, where))
    _keys(raw, MODULES, where)
    out = {}
    for name, keys in MODULES.items():
        mw = f"{where}.{name}"
        m = _dict(raw.get(name), mw)
        _keys(m, {"enabled", *keys}, mw)
        _need(m, ("enabled", *keys), mw)
        out[name] = {"enabled": _bool(m["enabled"], f"{mw}.enabled")}
    c = raw["collectors"]
    out["collectors"]["kinds"] = [_choice(k, f"{where}.collectors.kinds[{i}]", KINDS)
                                  for i, k in enumerate(_list(c["kinds"], f"{where}.collectors.kinds"))]
    for name, key in (("cluster", "window_hours"), ("cluster", "dedup_days"), ("edit", "max_written_per_day"),
                      ("moderation", "urgent_remind_minutes"), ("moderation", "urgent_escalate_minutes")):
        out[name][key] = _int(raw[name][key], f"{where}.{name}.{key}")
    for key in ("window_hours", "max_picks"):
        out["chief"][key] = _int(raw["chief"][key], f"{where}.chief.{key}")
    times = _list(raw["chief"]["times"], f"{where}.chief.times")
    if not times:
        _fail(f"{where}.chief.times", "нужен хотя бы один запуск в сутки")
    parsed = {_time(t, f"{where}.chief.times[{i}]") for i, t in enumerate(times)}
    out["chief"]["times"] = [t.strftime("%H:%M") for t in sorted(parsed)]
    out["edit"]["factcheck"] = _choice(raw["edit"]["factcheck"], f"{where}.edit.factcheck", FACTCHECK_MODES)
    out["images"]["order"] = [_choice(x, f"{where}.images.order[{i}]", IMAGE_SOURCES)
                              for i, x in enumerate(_list(raw["images"]["order"], f"{where}.images.order"))]
    out["images"]["cover"] = _cover(raw["images"]["cover"], f"{where}.images.cover")
    if "cover" in out["images"]["order"] and out["images"]["cover"] is None:
        _fail(f"{where}.images.cover", "в order есть cover — нужны настройки обложки")
    out["images"]["card"] = _card_style(raw["images"]["card"], f"{where}.images.card")
    if "card" in out["images"]["order"] and out["images"]["card"] is None:
        _fail(f"{where}.images.card", "в order есть card — нужны настройки карточки")
    ap = f"{where}.moderation.autopilot_default"
    out["moderation"]["autopilot_default"] = {post_type(k, ap): _bool(v, f"{ap}.{k}")
                                              for k, v in _dict(raw["moderation"]["autopilot_default"], ap).items()}
    return out


def _cover(v: Any, where: str) -> dict | None:
    """Обложка (app/cover.py): None — нет; иначе каталог бренда (от каталога темы), цвета #RRGGBB, шрифт и
    логотип (от каталога бренда; логотип необязателен)."""
    if v is None:
        return None
    v = _dict(v, where)
    _keys(v, _COVER_KEYS, where)
    _need(v, _COVER_KEYS - {"logo"}, where)
    out = {k: _str(v[k], f"{where}.{k}") for k in ("brand", "font")}
    for k in ("background", "text_color", "accent"):
        if not isinstance(v[k], str) or not _COLOR.fullmatch(v[k]):
            _fail(f"{where}.{k}", f"{v[k]!r} — ожидается цвет #RRGGBB")
        out[k] = v[k]
    out["logo"] = _opt_str(v.get("logo"), f"{where}.logo")
    return out


def _card_style(v: Any, where: str) -> dict | None:
    """Карточка и рамка скриншота (app/postcard.py): None — нет; иначе каталог бренда (от каталога темы), название
    бренда на картинке, три шрифта и логотип (от каталога бренда; логотип необязателен), цвета #RRGGBB."""
    if v is None:
        return None
    v = _dict(v, where)
    _keys(v, _CARD_KEYS, where)
    _need(v, _CARD_KEYS - {"logo"}, where)
    out = {k: _str(v[k], f"{where}.{k}") for k in ("brand", "name", "font_bold", "font_medium", "font_mono")}
    for k in ("background", "text_color", "accent"):
        if not isinstance(v[k], str) or not _COLOR.fullmatch(v[k]):
            _fail(f"{where}.{k}", f"{v[k]!r} — ожидается цвет #RRGGBB")
        out[k] = v[k]
    out["logo"] = _opt_str(v.get("logo"), f"{where}.logo")
    return out


def _models(raw: Any, where: str) -> dict[str, dict]:
    """models после слияния: все шаги MODEL_STEPS, модель — из PRICES, effort — из EFFORTS."""
    raw = _dict(raw, where)
    _keys(raw, MODEL_STEPS, where)
    _need(raw, MODEL_STEPS, where)
    out = {}
    for step in MODEL_STEPS:
        sw = f"{where}.{step}"
        m = _dict(raw[step], sw)
        _keys(m, {"model", "effort"}, sw)
        _need(m, ("model", "effort"), sw)
        out[step] = {"model": _choice(m["model"], f"{sw}.model", tuple(PRICES)),
                     "effort": _choice(m["effort"], f"{sw}.effort", EFFORTS)}
    return out


def load_passport(topic_dir: Path, defaults_path: Path) -> Passport:
    topic_dir = Path(topic_dir)
    defaults_path = Path(defaults_path)
    w = f"тема {topic_dir.name}"
    data = merge(_read_yaml(defaults_path), _read_yaml(topic_dir / "passport.yaml"))
    _keys(data, _TOP_KEYS, w)
    _need(data, ("slug", "name", "languages", "post_types", "schedule", "frequency", "http", "health", "modules",
                 "models"), w)

    slug = _str(data["slug"], f"{w}: slug")
    if slug != topic_dir.name:
        _fail(f"{w}: slug", f"{slug!r} не совпадает с именем каталога темы {topic_dir.name!r}")
    languages = [_choice(x, f"{w}: languages[{i}]", LANGS)
                 for i, x in enumerate(_list(data["languages"], f"{w}: languages"))]
    if not languages or len(set(languages)) != len(languages):
        _fail(f"{w}: languages", f"нужен непустой список без повторов, а не {languages!r}")

    raw_types = _dict(data["post_types"], f"{w}: post_types")
    if not raw_types:
        _fail(f"{w}: post_types", "пусто — типы постов задаёт паспорт темы")
    post_types = {}
    for tname, spec in raw_types.items():
        tw = f"{w}: post_types.{tname}"
        spec = _dict(spec, tw)
        _keys(spec, (*_POST_TYPE_KEYS, *_POST_TYPE_FLAGS, "description", "template"), tw)
        _need(spec, _POST_TYPE_KEYS, tw)
        post_types[_name(tname, tw)] = PostType(
            fresh_hours=_int(spec["fresh_hours"], f"{tw}.fresh_hours"),
            deadline_minutes=_int(spec["deadline_minutes"], f"{tw}.deadline_minutes"),
            tg_target_chars=_int(spec["tg_target_chars"], f"{tw}.tg_target_chars"),
            description=_str(spec["description"], f"{tw}.description") if "description" in spec else "",
            **{k: _bool(spec.get(k, False), f"{tw}.{k}") for k in _POST_TYPE_FLAGS})

    def post_type(v: Any, where: str) -> str:
        if not isinstance(v, str) or v not in post_types:
            _fail(where, f"тип {v!r} нет в post_types ({', '.join(post_types)})")
        return v

    slot_preference = [
        [post_type(t, f"{w}: slot_preference[{i}][{j}]") for j, t in enumerate(_list(row, f"{w}: slot_preference[{i}]"))]
        for i, row in enumerate(_list(data.get("slot_preference", []), f"{w}: slot_preference"))]
    entity_weight = {_str(k, f"{w}: entity_weight"): _num(v, f"{w}: entity_weight.{k}")
                     for k, v in _dict(data.get("entity_weight", {}), f"{w}: entity_weight").items()}

    modules = _modules(data["modules"], f"{w}: modules", post_type)
    if modules["chief"]["enabled"]:
        _inside(topic_dir, "prompts/chief.md", f"{w}: modules.chief")   # раздел темы в промпте главреда
    http = _dict(data["http"], f"{w}: http")
    _keys(http, {"host_intervals", "accept_language"}, f"{w}: http")
    _need(http, ("accept_language",), f"{w}: http")
    health = _dict(data["health"], f"{w}: health")
    _keys(health, _HEALTH_KEYS, f"{w}: health")
    _need(health, _HEALTH_KEYS, f"{w}: health")

    schedule = _dict(data["schedule"], f"{w}: schedule")
    for lang, entry in schedule.items():
        _choice(lang, f"{w}: schedule", LANGS)
        _keys(_dict(entry, f"{w}: schedule.{lang}"), _SCHEDULE_KEYS, f"{w}: schedule.{lang}")
    frequency = _dict(data["frequency"], f"{w}: frequency")
    _keys(frequency, _FREQ_KEYS, f"{w}: frequency")

    channels, seen, ids = [], set(), {}
    for i, rec in enumerate(_list(data.get("channels", []), f"{w}: channels")):
        ch = _channel(rec, f"{w}: channels[{i}]", languages, schedule, frequency)
        if (ch.lang, ch.platform) in seen:
            _fail(f"{w}: channels[{i}]", f"повтор канала {ch.lang}/{ch.platform}")
        seen.add((ch.lang, ch.platform))
        if ch.external_id is not None:
            if (ch.platform, ch.external_id) in ids:
                _fail(f"{w}: channels[{i}].external_id",
                      f"{ch.external_id!r} уже у channels[{ids[ch.platform, ch.external_id]}] ({ch.platform})")
            ids[ch.platform, ch.external_id] = i
        channels.append(ch)

    sources, urls = [], {}
    for i, rec in enumerate(_list(data.get("sources", []), f"{w}: sources")):
        src = _source(rec, f"{w}: sources[{i}]", post_type, entity_weight)
        if src.kind not in modules["collectors"]["kinds"]:
            _fail(f"{w}: sources[{i}].kind", f"{src.kind!r} нет в modules.collectors.kinds "
                                             f"({', '.join(modules['collectors']['kinds'])})")
        canon = canonical_url(src.url)
        if canon in urls:
            _fail(f"{w}: sources[{i}].url", f"{src.url!r} повторяет источник sources[{urls[canon]}]")
        urls[canon] = i
        sources.append(src)

    return Passport(
        slug=slug, name=_str(data["name"], f"{w}: name"), languages=languages, channels=channels,
        post_types=post_types, slot_preference=slot_preference, entity_weight=entity_weight,
        modules=modules, models=_models(data["models"], f"{w}: models"),
        host_intervals={_str(k, f"{w}: http.host_intervals"): _num(v, f"{w}: http.host_intervals.{k}")
                        for k, v in _dict(http.get("host_intervals", {}), f"{w}: http.host_intervals").items()},
        accept_language=_str(http["accept_language"], f"{w}: http.accept_language"),
        empty_polls_alert=_int(health["empty_polls_alert"], f"{w}: health.empty_polls_alert"),
        empty_polls_alert_must_not_miss=_int(health["empty_polls_alert_must_not_miss"],
                                             f"{w}: health.empty_polls_alert_must_not_miss"),
        sources=sources, dir=topic_dir, hash=_hash(defaults_path, topic_dir))


def load_all(topics_dir: Path) -> tuple[list[Passport], dict[str, str]]:
    """Все темы из topics/: каталоги, кроме начинающихся с «_» (и скрытых); умолчания — topics/_defaults.yaml.

    Сломанная тема не мешает остальным: возвращает (паспорта, {имя каталога темы: текст ошибки})."""
    topics_dir = Path(topics_dir)
    defaults = topics_dir / "_defaults.yaml"
    passports, errors = [], {}
    for d in sorted(topics_dir.iterdir()):
        if not d.is_dir() or d.name.startswith(("_", ".")):
            continue
        try:
            passports.append(load_passport(d, defaults))
        except (ValueError, OSError) as e:
            errors[d.name] = str(e)
    return passports, errors


def read_topic_file(p: Passport, rel: str) -> str:
    """Файл темы (промпт) по пути от её каталога; выйти за каталог нельзя."""
    return _inside(p.dir, rel, f"тема {p.slug}").read_text(encoding="utf-8")


# --- синхронизация с базой ---

async def sync_passport(conn: asyncpg.Connection, p: Passport) -> int:
    """Тема, каналы и источники из паспорта → база (upsert); возвращает id темы.

    Новый канал получает autopilot = modules.moderation.autopilot_default; у существующего autopilot и paused не трогаются
    (их меняет бот). Состояние опроса источника (etag, fail_count …) не трогается; только у источника, который снова
    стал активным, last_ok_at сбрасывается — первый опрос после перерыва идёт базовой линией. Источник опознаётся по
    URL: смена URL — новая строка (с базовой линией), старая выключается. Каналы и источники, которых нет в паспорте,
    — active = false (раньше вставки: освободившийся id канала можно сразу отдать другому). Строки без изменений не
    переписываются, updated_at — время последней настоящей правки."""
    snapshot = {k: v for k, v in asdict(p).items() if k != "dir"}
    async with conn.transaction():
        topic_id = await conn.fetchval(
            "INSERT INTO topics (slug, name, passport, passport_hash) VALUES ($1, $2, $3::jsonb, $4)"
            " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name, passport = EXCLUDED.passport,"
            " passport_hash = EXCLUDED.passport_hash, updated_at = now()"
            " WHERE (topics.name, topics.passport, topics.passport_hash)"
            " IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.passport, EXCLUDED.passport_hash)"
            " RETURNING id",
            p.slug, p.name, json.dumps(snapshot, ensure_ascii=False, default=str), p.hash)
        if topic_id is None:   # тема не менялась — RETURNING пуст
            topic_id = await conn.fetchval("SELECT id FROM topics WHERE slug = $1", p.slug)

        await conn.execute(
            "UPDATE channels SET active = false, updated_at = now()"
            " WHERE topic_id = $1 AND active AND NOT (lang || '/' || platform = ANY($2::text[]))",
            topic_id, [f"{c.lang}/{c.platform}" for c in p.channels])
        await conn.executemany(
            "INSERT INTO channels (topic_id, lang, platform, external_id, username, bot_key, timezone, slots,"
            " quiet_from, quiet_to, max_per_day, max_loud_per_day, max_silent_per_day, min_loud_score, active,"
            " autopilot)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8::time[], $9, $10, $11, $12, $13, $14, $15, $16::jsonb)"
            " ON CONFLICT (topic_id, lang, platform) DO UPDATE SET external_id = EXCLUDED.external_id,"
            " username = EXCLUDED.username, bot_key = EXCLUDED.bot_key, timezone = EXCLUDED.timezone,"
            " slots = EXCLUDED.slots, quiet_from = EXCLUDED.quiet_from, quiet_to = EXCLUDED.quiet_to,"
            " max_per_day = EXCLUDED.max_per_day, max_loud_per_day = EXCLUDED.max_loud_per_day,"
            " max_silent_per_day = EXCLUDED.max_silent_per_day, min_loud_score = EXCLUDED.min_loud_score,"
            " active = EXCLUDED.active, updated_at = now()"
            " WHERE (channels.external_id, channels.username, channels.bot_key, channels.timezone, channels.slots,"
            " channels.quiet_from, channels.quiet_to, channels.max_per_day, channels.max_loud_per_day,"
            " channels.max_silent_per_day, channels.min_loud_score, channels.active) IS DISTINCT FROM"
            " (EXCLUDED.external_id, EXCLUDED.username, EXCLUDED.bot_key, EXCLUDED.timezone, EXCLUDED.slots,"
            " EXCLUDED.quiet_from, EXCLUDED.quiet_to, EXCLUDED.max_per_day, EXCLUDED.max_loud_per_day,"
            " EXCLUDED.max_silent_per_day, EXCLUDED.min_loud_score, EXCLUDED.active)",
            [(topic_id, c.lang, c.platform, c.external_id, c.username, c.bot_key, c.timezone, c.slots,
              c.quiet_from, c.quiet_to, c.max_per_day, c.max_loud_per_day, c.max_silent_per_day, c.min_loud_score,
              c.active, json.dumps(p.module("moderation")["autopilot_default"])) for c in p.channels])

        await conn.execute(
            "UPDATE sources SET active = false, updated_at = now()"
            " WHERE topic_id = $1 AND active AND NOT (url = ANY($2::text[]))",
            topic_id, [s.url for s in p.sources])
        await conn.executemany(
            "INSERT INTO sources (topic_id, kind, url, name, trust, entity, post_type_hint, fast, must_not_miss,"
            " poll_minutes, config, active)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12)"
            " ON CONFLICT (topic_id, url) DO UPDATE SET kind = EXCLUDED.kind, name = EXCLUDED.name,"
            " trust = EXCLUDED.trust, entity = EXCLUDED.entity, post_type_hint = EXCLUDED.post_type_hint,"
            " fast = EXCLUDED.fast, must_not_miss = EXCLUDED.must_not_miss, poll_minutes = EXCLUDED.poll_minutes,"
            " config = EXCLUDED.config, active = EXCLUDED.active, updated_at = now(),"
            " last_ok_at = CASE WHEN sources.active THEN sources.last_ok_at END"
            " WHERE (sources.kind, sources.name, sources.trust, sources.entity, sources.post_type_hint, sources.fast,"
            " sources.must_not_miss, sources.poll_minutes, sources.config, sources.active) IS DISTINCT FROM"
            " (EXCLUDED.kind, EXCLUDED.name, EXCLUDED.trust, EXCLUDED.entity, EXCLUDED.post_type_hint, EXCLUDED.fast,"
            " EXCLUDED.must_not_miss, EXCLUDED.poll_minutes, EXCLUDED.config, EXCLUDED.active)",
            [(topic_id, s.kind, s.url, s.name, s.trust, s.entity, s.post_type_hint, s.fast, s.must_not_miss,
              s.poll_minutes, json.dumps(s.config, ensure_ascii=False), s.active) for s in p.sources])
    return topic_id


async def deactivate_missing_topics(conn: asyncpg.Connection, slugs: list[str]) -> int:
    """Каналы и источники тем, которых нет в slugs (каталог темы удалён), → active = false; сколько строк выключено.

    Worker передаёт slug всех каталогов из load_all — и загруженных, и с ошибкой: сломанная тема продолжает работать
    на прошлой версии. Сама строка topics остаётся: на неё ссылаются истории."""
    n = 0
    async with conn.transaction():
        for table in ("channels", "sources"):
            status = await conn.execute(
                f"UPDATE {table} SET active = false, updated_at = now()"
                " WHERE active AND topic_id IN (SELECT id FROM topics WHERE NOT (slug = ANY($1::text[])))",
                list(slugs))
            n += int(status.split()[-1])   # «UPDATE <n>»
    return n
