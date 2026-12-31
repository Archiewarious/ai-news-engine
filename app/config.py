"""Настройки из переменных окружения (compose: settings.env + .env)."""
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PUBLISH_MODES = ("dry_run", "live")
LANGS = ("uk", "ru", "es", "en")


@dataclass(frozen=True)
class Settings:
    # Секреты не попадают в repr: Settings может оказаться в логе или трейсбеке.
    database_url: str = field(repr=False)
    telegram_bot_token: str = field(repr=False)
    anthropic_api_key: str = field(repr=False)
    admin_ids: tuple[int, ...]   # первый — владелец (ему карточки), второй — эскалация срочного
    test_chat_id: int | None
    publish_mode: Literal["dry_run", "live"]
    threads_app_id: str | None
    threads_app_secret: str | None = field(repr=False)
    budget_usd: Decimal
    owner_langs: tuple[str, ...]  # языки, которые владелец читает сам; первый — целиком в карточке
    owner_tz: str
    topics_dir: Path
    logs_dir: Path
    alerts_chat_id: int | None = None   # чат служебных алертов; нет — тихая сводка раз в день владельцу


def _required(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ValueError(f"не задана переменная {key}")
    return value


def _optional(env: Mapping[str, str], key: str) -> str | None:
    return env.get(key, "").strip() or None


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    admin_ids = tuple(int(x) for x in _required(env, "ADMIN_IDS").split(",") if x.strip())
    if not admin_ids:
        raise ValueError("ADMIN_IDS пуст")

    publish_mode = env.get("PUBLISH_MODE", "").strip() or "dry_run"
    if publish_mode not in PUBLISH_MODES:
        raise ValueError(f"PUBLISH_MODE={publish_mode!r}, допустимо: {', '.join(PUBLISH_MODES)}")

    test_chat = _optional(env, "TEST_CHAT_ID")
    if publish_mode == "dry_run" and test_chat is None:
        raise ValueError("в режиме dry_run нужен TEST_CHAT_ID")

    alerts_chat = _optional(env, "ALERTS_CHAT_ID")

    budget_raw = _optional(env, "BUDGET_USD") or "40"
    try:
        budget_usd = Decimal(budget_raw)
    except InvalidOperation:
        raise ValueError(f"BUDGET_USD={budget_raw!r} — не число") from None
    if not budget_usd > 0:   # «not >» ловит и NaN
        raise ValueError(f"BUDGET_USD={budget_raw!r} — нужно больше нуля")

    owner_langs = tuple(x.strip() for x in (_optional(env, "OWNER_LANGS") or "uk,ru").split(",") if x.strip())
    if not owner_langs or not set(owner_langs) <= set(LANGS):
        raise ValueError(f"OWNER_LANGS={owner_langs!r}, допустимо: {', '.join(LANGS)}")

    owner_tz = _optional(env, "OWNER_TZ") or "Europe/Kyiv"
    try:
        ZoneInfo(owner_tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"OWNER_TZ={owner_tz!r} — неизвестный часовой пояс") from None

    # Относительные пути — от рабочего каталога; в контейнере это /srv (Dockerfile).
    return Settings(
        database_url=_required(env, "DATABASE_URL"),
        telegram_bot_token=_required(env, "TELEGRAM_BOT_TOKEN"),
        anthropic_api_key=_required(env, "ANTHROPIC_API_KEY"),
        admin_ids=admin_ids,
        test_chat_id=int(test_chat) if test_chat is not None else None,
        publish_mode=publish_mode,
        threads_app_id=_optional(env, "THREADS_APP_ID"),
        threads_app_secret=_optional(env, "THREADS_APP_SECRET"),
        budget_usd=budget_usd,
        owner_langs=owner_langs,
        owner_tz=owner_tz,
        topics_dir=Path(_optional(env, "TOPICS_DIR") or "topics"),
        logs_dir=Path(_optional(env, "LOGS_DIR") or "logs"),
        alerts_chat_id=int(alerts_chat) if alerts_chat is not None else None,
    )
