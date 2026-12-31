"""Заводит тему AI News Engine в Telegram: на каждый язык публичный канал и чат обсуждения к нему.

    python tools/new_topic.py ai                          # проверка: план, ничего не меняет (по умолчанию)
    python tools/new_topic.py ai --apply                  # сделать: создать недостающее, дооформить остальное
    python tools/new_topic.py ai --apply --only discussion  # только чаты обсуждения к уже созданным каналам
    python tools/new_topic.py --login [--account owner]   # войти в аккаунт и сохранить сессию
    python tools/new_topic.py --list [--account owner]    # каналы и группы аккаунта, лимиты; только чтение

Тема — slug темы или имя папки бренда: данные из brand/<бренд>/channels.yaml (образец — brand/example/).
Каналы и группы бот создавать не умеет, поэтому работа идёт от аккаунта владельца (Telethon). Запускать
только вручную на ПК владельца; это не часть worker и bot. Зависимости: pip install -r tools/requirements.txt.

Секреты — вне репозитория, в ~/.ai-news-engine/ (или в каталоге из AI_NEWS_ENGINE_HOME):
  client.env           — TG_API_ID и TG_API_HASH с my.telegram.org (или те же переменные окружения),
                         по желанию TG_PHONE — номер для --login;
  <account>.session    — сессия аккаунта = полный доступ к его Telegram. Не копировать на сервер и в git.
Без сессии проверка смотрит каналы через Bot API (TELEGRAM_BOT_TOKEN из окружения или .env): что уже есть
и что поправить. Свободен ли username и сколько осталось публичных ссылок, видно только после --login.

Идемпотентно: найденный канал или чат не создаётся заново, а дооформляется. Канал, созданный прошлым
запуском без username, находится по названию; группа, не успевшая привязаться, — по названию среди групп,
которые можно привязать. Права бота только добавляются, лишние не снимаются.
"""
import argparse
import asyncio
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

try:
    from telethon import TelegramClient, errors
    from telethon.tl import functions, types
except ImportError:
    TelegramClient = errors = functions = types = None

ROOT = Path(__file__).resolve().parent.parent
BRAND_DIR = ROOT / "brand"
LANGS = ("uk", "ru", "es", "en")
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$")
# Права бота: в канале — публиковать, править, удалять, менять профиль; в чате обсуждения — модерация.
CHANNEL_RIGHTS = ("post_messages", "edit_messages", "delete_messages", "change_info")
GROUP_RIGHTS = ("delete_messages", "ban_users", "pin_messages")
# Обязательные админы-люди (brand/_defaults.yaml) — все права, кроме анонимности.
FULL_CHANNEL_RIGHTS = ("change_info", "post_messages", "edit_messages", "delete_messages", "invite_users",
                       "add_admins", "manage_call", "other", "post_stories", "edit_stories", "delete_stories")
FULL_GROUP_RIGHTS = ("change_info", "delete_messages", "ban_users", "invite_users", "pin_messages", "add_admins",
                     "manage_call", "other", "post_stories", "edit_stories", "delete_stories")
# Лимиты аккаунта, если help.getAppConfig их не вернул: публичные ссылки и каналы с группами, где он состоит.
LIMIT_FALLBACK = {"channels_public_limit_default": 10, "channels_public_limit_premium": 20,
                  "channels_limit_default": 500, "channels_limit_premium": 1000}
# FloodWait длиннее — не ждём, а останавливаемся: повторный запуск продолжит с того же места.
MAX_FLOOD_WAIT = 300


class SpecError(Exception):
    pass


class Problem(Exception):
    """Ошибка одного языка: остальные языки идут дальше."""


class Stop(Exception):
    """Остановить весь запуск."""


@dataclass(frozen=True)
class Channel:
    lang: str
    username: str
    title: str
    about: str
    chat_title: str


@dataclass(frozen=True)
class Brand:
    name: str
    topic: str
    account: str
    bot: str
    avatar: Path
    channels: tuple[Channel, ...]
    admins: tuple[int, ...] = ()


def find_brand_dir(name: str, root: Path = BRAND_DIR) -> Path:
    if (root / name / "channels.yaml").is_file():
        return root / name
    for path in sorted(root.glob("*/channels.yaml")):
        if (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("topic") == name:
            return path.parent
    raise SpecError(f"нет brand/{name}/channels.yaml и бренда с topic: {name}")


def load_brand(name: str, root: Path = BRAND_DIR) -> Brand:
    folder = find_brand_dir(name, root)
    data = yaml.safe_load((folder / "channels.yaml").read_text(encoding="utf-8")) or {}
    problems = []
    for key in ("topic", "account", "bot", "avatar", "channels"):
        if not data.get(key):
            problems.append(f"нет поля {key}")
    avatar = folder / str(data.get("avatar", ""))
    if data.get("avatar") and not avatar.is_file():
        problems.append(f"нет файла аватарки {avatar}")
    channels, seen = [], set()
    for i, raw in enumerate(data.get("channels") or []):
        where = f"channels[{i}]"
        lang, username = raw.get("lang"), str(raw.get("username") or "").lstrip("@")
        title, about = str(raw.get("title") or ""), str(raw.get("about") or "")
        if lang not in LANGS:
            problems.append(f"{where}: язык {lang!r} не из {', '.join(LANGS)}")
        if lang in seen:
            problems.append(f"{where}: язык {lang} повторяется")
        seen.add(lang)
        if not USERNAME_RE.match(username):
            problems.append(f"{where}: username {username!r} — 5–32 знака: латиница, цифры, _; начало с буквы")
        if not 1 <= len(title) <= 128:
            problems.append(f"{where}: название — от 1 до 128 знаков")
        if len(about) > 255:
            problems.append(f"{where}: описание длиннее 255 знаков")
        chat_title = str(raw.get("chat_title") or f"{title} · chat")
        if len(chat_title) > 128:
            problems.append(f"{where}: chat_title длиннее 128 знаков")
        channels.append(Channel(lang, username, title, about, chat_title))
    # Общие для всех брендов админы — brand/_defaults.yaml; бренд может добавить своих.
    defaults_file = root / "_defaults.yaml"
    defaults = (yaml.safe_load(defaults_file.read_text(encoding="utf-8")) or {}) if defaults_file.is_file() else {}
    admins = []
    for uid in (defaults.get("admins") or []) + (data.get("admins") or []):
        if not isinstance(uid, int) or isinstance(uid, bool):
            problems.append(f"admins: {uid!r} — нужен числовой user id Telegram")
        elif uid not in admins:
            admins.append(uid)
    if problems:
        raise SpecError(f"{folder / 'channels.yaml'}:\n  " + "\n  ".join(problems))
    return Brand(folder.name, data["topic"], data["account"], str(data["bot"]).lstrip("@"), avatar,
                 tuple(channels), tuple(admins))


def missing_rights(have: dict, required: tuple[str, ...]) -> list[str]:
    return [name for name in required if not have.get(name)]


def say(text: str = "") -> None:
    print(text, flush=True)


# --- Секреты аккаунта ------------------------------------------------------------------------------------

def secrets_home() -> Path:
    return Path(os.environ.get("AI_NEWS_ENGINE_HOME") or Path.home() / ".ai-news-engine")


def read_env_file(path: Path) -> dict:
    if not path.is_file():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs}


def api_credentials(interactive: bool) -> tuple[int, str] | None:
    path = secrets_home() / "client.env"
    saved = read_env_file(path)
    api_id = os.environ.get("TG_API_ID") or saved.get("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH") or saved.get("TG_API_HASH")
    if api_id and api_hash:
        return int(api_id), api_hash
    if not interactive:
        return None
    say("Нужны api_id и api_hash приложения с https://my.telegram.org → API development tools.")
    api_id = input("api_id: ").strip()
    api_hash = getpass.getpass("api_hash (не отображается): ").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"TG_API_ID={api_id}\nTG_API_HASH={api_hash}\n", encoding="utf-8")
    os.chmod(path, 0o600)
    say(f"Сохранено в {path}")
    return int(api_id), api_hash


def session_file(account: str) -> Path:
    return secrets_home() / f"{account}.session"


# --- Работа от аккаунта (Telethon) -----------------------------------------------------------------------

class Ctx:
    def __init__(self, client, brand: Brand, *, apply: bool, pause: float, only: str | None, force_photo: bool):
        self.client, self.brand, self.apply, self.pause = client, brand, apply, pause
        self.only, self.force_photo = only, force_photo
        self.bot = None
        self.people = {}
        self.links_free = 0
        self.next_pause = 0.0
        self.changes = 0

    async def call(self, make):
        """Запрос с учётом FloodWait: короткое ожидание выжидаем, длинное — останавливаемся."""
        for _ in range(3):
            try:
                return await make()
            except errors.FloodWaitError as e:
                if e.seconds > MAX_FLOOD_WAIT:
                    raise Stop(f"Telegram просит подождать {e.seconds} с (до {time.strftime('%H:%M', time.localtime(time.time() + e.seconds))}); "
                               f"запустите снова позже — сделанное повторно не создастся") from e
                say(f"    … FloodWait {e.seconds} с, жду")
                await asyncio.sleep(e.seconds + 1)
        raise Stop("FloodWait три раза подряд — запустите позже")

    async def act(self, text: str, make, *, heavy: bool = False):
        """Изменение: в проверке только печатается, в --apply выполняется с паузой перед ним."""
        say(f"    [{'делаю' if self.apply else 'будет'}] {text}")
        self.changes += 1
        if not self.apply:
            return None
        await asyncio.sleep(self.next_pause)
        result = await self.call(make)
        # После создания канала или группы пауза длиннее: на создание у Telegram свой лимит.
        self.next_pause = self.pause * (3 if heavy else 1)
        return result

    def ok(self, text: str) -> None:
        say(f"    [ок]    {text}")


async def account_limit(ctx: Ctx, me, name: str) -> int:
    """Лимит из help.getAppConfig: <name>_premium или <name>_default; запасное — LIMIT_FALLBACK."""
    key = f"{name}_{'premium' if me.premium else 'default'}"
    config = await ctx.call(lambda: ctx.client(functions.help.GetAppConfigRequest(hash=0)))
    for item in getattr(getattr(config, "config", None), "value", []) or []:
        if item.key == key:
            return int(item.value.value)
    return LIMIT_FALLBACK[key]


async def admined_public(ctx: Ctx) -> list:
    res = await ctx.call(lambda: ctx.client(functions.channels.GetAdminedPublicChannelsRequest()))
    return res.chats


async def public_links(ctx: Ctx, me) -> tuple[int, int]:
    return len(await admined_public(ctx)), await account_limit(ctx, me, "channels_public_limit")


async def find_channel(ctx: Ctx, ch: Channel):
    try:
        entity = await ctx.call(lambda: ctx.client.get_entity(ch.username))
    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, ValueError):
        return None
    if not isinstance(entity, types.Channel) or not entity.broadcast:
        raise Problem(f"@{ch.username} занят, и это не канал")
    if not entity.creator:
        raise Problem(f"@{ch.username} — канал, но этот аккаунт не его создатель")
    return entity


async def find_orphan_channel(ctx: Ctx, ch: Channel):
    """Канал, который прошлый запуск создал, но не успел дать ему username."""
    async for dialog in ctx.client.iter_dialogs():
        e = dialog.entity
        if (isinstance(e, types.Channel) and e.broadcast and e.creator and not e.username
                and e.title == ch.title):
            return e
    return None


async def username_free(ctx: Ctx, username: str) -> tuple[bool, str]:
    try:
        free = await ctx.call(lambda: ctx.client(
            functions.channels.CheckUsernameRequest(channel=types.InputChannelEmpty(), username=username)))
    except errors.UsernameInvalidError:
        return False, "недопустимое имя"
    except errors.UsernameOccupiedError:
        return False, "занято"
    except errors.UsernamePurchaseAvailableError:
        return False, "занято (продаётся на Fragment)"
    return bool(free), "свободно" if free else "занято"


async def ensure_photo(ctx: Ctx, entity, what: str, *, new: bool) -> None:
    if not new and entity is not None and isinstance(getattr(entity, "photo", None), types.ChatPhoto) \
            and not ctx.force_photo:
        ctx.ok(f"аватарка {what}")
        return

    async def upload():
        file = await ctx.client.upload_file(str(ctx.brand.avatar))
        return await ctx.client(functions.channels.EditPhotoRequest(
            channel=entity, photo=types.InputChatUploadedPhoto(file=file)))
    await ctx.act(f"поставить аватарку {what}: {ctx.brand.avatar.name}", upload)


async def ensure_admin(ctx: Ctx, entity, user, who: str, required: tuple[str, ...], what: str) -> None:
    have = {}
    if entity is not None and user is not None:
        try:
            part = await ctx.call(lambda: ctx.client(functions.channels.GetParticipantRequest(entity, user)))
            if isinstance(part.participant, types.ChannelParticipantCreator):
                ctx.ok(f"{who} — создатель {what}")
                return
            if isinstance(part.participant, types.ChannelParticipantAdmin):
                have = {k: v for k, v in part.participant.admin_rights.to_dict().items() if k != "_"}
        except errors.UserNotParticipantError:
            pass
    missing = missing_rights(have, required)
    if not missing:
        ctx.ok(f"{who} — админ {what}")
        return
    rights = types.ChatAdminRights(**{**have, **{name: True for name in required}})
    verb = "добавить права" if have else "сделать админом"
    await ctx.act(f"{who} {what}: {verb} {', '.join(missing)}",
                  lambda: ctx.client(functions.channels.EditAdminRequest(entity, user, rights, rank="")))


async def find_person(ctx: Ctx, uid: int, channel):
    """Пользователь по id. Без общего чата id не разрешается; админов канала ищем среди его админов."""
    if uid in ctx.people:
        return ctx.people[uid]
    try:
        ctx.people[uid] = await ctx.client.get_input_entity(uid)
    except ValueError:
        if channel is None:
            return None
        async for user in ctx.client.iter_participants(channel, filter=types.ChannelParticipantsAdmins()):
            if user.id == uid:
                ctx.people[uid] = user
                break
        else:
            raise Problem(f"пользователь {uid} не найден: сделайте его админом канала вручную или добавьте "
                          "в контакты, потом запустите снова")
    return ctx.people[uid]


async def ensure_people(ctx: Ctx, entity, channel, required: tuple[str, ...], what: str) -> None:
    """Обязательные админы из brand/_defaults.yaml — в каждом канале и чате."""
    for uid in ctx.brand.admins:
        user = await find_person(ctx, uid, channel)
        await ensure_admin(ctx, entity, user, f"админ {uid}", required, what)


async def ensure_channel(ctx: Ctx, ch: Channel, channel):
    c = ctx.client
    if channel is None:
        orphan = await find_orphan_channel(ctx, ch)
        free, why = await username_free(ctx, ch.username)
        if not free:
            raise Problem(f"username @{ch.username}: {why}")
        if ctx.links_free <= 0:
            raise Problem("у аккаунта не осталось публичных ссылок — заведите тему на другом аккаунте "
                          "(account в channels.yaml) или освободите ссылку")
        ctx.links_free -= 1
        say(f"    username @{ch.username}: {why}; публичных ссылок после него останется {ctx.links_free}")
        if orphan is not None:
            say(f"    канал «{ch.title}» без username найден — прошлый запуск не закончил, дооформляю его")
            channel = orphan
        else:
            res = await ctx.act(f"создать канал «{ch.title}»", lambda: c(functions.channels.CreateChannelRequest(
                title=ch.title, about=ch.about, broadcast=True)), heavy=True)
            channel = res.chats[0] if res else None
        await ctx.act(f"задать username @{ch.username}",
                      lambda: c(functions.channels.UpdateUsernameRequest(channel, ch.username)))
        await ensure_photo(ctx, channel, "канала", new=orphan is None)
    else:
        say(f"    канал найден: «{channel.title}», id -100{channel.id}")
        full = await ctx.call(lambda: c(functions.channels.GetFullChannelRequest(channel)))
        if channel.title == ch.title:
            ctx.ok("название")
        else:
            await ctx.act(f"название: «{channel.title}» → «{ch.title}»",
                          lambda: c(functions.channels.EditTitleRequest(channel, ch.title)))
        if full.full_chat.about == ch.about:
            ctx.ok("описание")
        else:
            await ctx.act(f"описание → «{ch.about}»",
                          lambda: c(functions.messages.EditChatAboutRequest(channel, ch.about)))
        await ensure_photo(ctx, channel, "канала", new=False)
    await ensure_admin(ctx, channel, ctx.bot, f"бот @{ctx.brand.bot}", CHANNEL_RIGHTS, "в канале")
    await ensure_people(ctx, channel, channel, FULL_CHANNEL_RIGHTS, "в канале")
    return channel


async def ensure_discussion(ctx: Ctx, ch: Channel, channel) -> None:
    c = ctx.client
    group = None
    if channel is not None:
        full = await ctx.call(lambda: c(functions.channels.GetFullChannelRequest(channel)))
        linked = full.full_chat.linked_chat_id
        group = next((x for x in full.chats if linked and x.id == linked), None)
    if group is not None:
        say(f"    чат обсуждения привязан: «{group.title}», id -100{group.id}")
        if group.title == ch.chat_title or not group.creator:
            ctx.ok("название чата" if group.title == ch.chat_title else "название чата (чат не ваш — не трогаю)")
        else:
            await ctx.act(f"название чата: «{group.title}» → «{ch.chat_title}»",
                          lambda: c(functions.channels.EditTitleRequest(group, ch.chat_title)))
        await ensure_photo(ctx, group, "чата", new=False)
    else:
        candidates = await ctx.call(lambda: c(functions.channels.GetGroupsForDiscussionRequest()))
        group = next((x for x in candidates.chats if getattr(x, "title", None) == ch.chat_title
                      and getattr(x, "megagroup", False) and getattr(x, "creator", False)), None)
        new = group is None
        if new:
            res = await ctx.act(f"создать чат обсуждения «{ch.chat_title}»", lambda: c(
                functions.channels.CreateChannelRequest(title=ch.chat_title, about="", megagroup=True)), heavy=True)
            group = res.chats[0] if res else None
        else:
            say(f"    свободный чат «{ch.chat_title}» найден — прошлый запуск не закончил, беру его")

        async def link():
            # Привязка не проходит, если новым участникам скрыта история группы.
            try:
                await c(functions.channels.TogglePreHistoryHiddenRequest(group, enabled=False))
            except errors.ChatNotModifiedError:
                pass
            return await c(functions.channels.SetDiscussionGroupRequest(broadcast=channel, group=group))
        await ctx.act(f"привязать чат к каналу @{ch.username}", link)
        await ensure_photo(ctx, group, "чата", new=new)
    await ensure_admin(ctx, group, ctx.bot, f"бот @{ctx.brand.bot}", GROUP_RIGHTS, "в чате")
    await ensure_people(ctx, group, channel, FULL_GROUP_RIGHTS, "в чате")
    await ensure_archived(ctx, group)


async def ensure_archived(ctx: Ctx, group) -> None:
    """Чат обсуждения владельцу не нужен: без звука и в архиве. Со звуком Telegram вернул бы его из архива."""
    muted = archived = False
    # Вложенные InputNotifyPeer / InputFolderPeer Telethon сам не преобразует — нужен готовый InputPeer.
    peer = await ctx.client.get_input_entity(group) if group is not None else None
    if group is not None:
        res = await ctx.call(lambda: ctx.client(functions.messages.GetPeerDialogsRequest(peers=[peer])))
        dialog = res.dialogs[0] if res.dialogs else None
        mute_until = getattr(getattr(dialog, "notify_settings", None), "mute_until", None)
        muted = bool(mute_until) and mute_until.timestamp() > time.time() + 365 * 86400
        archived = getattr(dialog, "folder_id", None) == 1
    if muted:
        ctx.ok("чат без звука")
    else:
        await ctx.act("выключить звук в чате", lambda: ctx.client(functions.account.UpdateNotifySettingsRequest(
            peer=types.InputNotifyPeer(peer), settings=types.InputPeerNotifySettings(mute_until=2**31 - 1))))
    if archived:
        ctx.ok("чат в архиве")
    else:
        await ctx.act("убрать чат в архив", lambda: ctx.client(functions.folders.EditPeerFoldersRequest(
            folder_peers=[types.InputFolderPeer(peer=peer, folder_id=1)])))


async def ensure_language(ctx: Ctx, ch: Channel) -> None:
    channel = await find_channel(ctx, ch)
    if ctx.only == "discussion":
        if channel is None:
            raise Problem(f"канала @{ch.username} нет, а с --only discussion каналы не создаются")
        say(f"    канал найден: «{channel.title}», id -100{channel.id}")
    else:
        channel = await ensure_channel(ctx, ch, channel)
    if ctx.only != "channels":
        await ensure_discussion(ctx, ch, channel)


async def run_account(brand: Brand, args) -> int | None:
    """None — входа нет и это проверка: тогда смотрим через Bot API."""
    creds = api_credentials(interactive=args.apply)
    session = session_file(args.account or brand.account)
    if creds is None or (not args.apply and not session.is_file()):
        return None
    client = TelegramClient(str(session), *creds, flood_sleep_threshold=0)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            if not args.apply:
                return None
            say(f"Нет входа в аккаунт — сначала --login --account {args.account or brand.account}")
            return 1
        me = await client.get_me()
        ctx = Ctx(client, brand, apply=args.apply, pause=args.pause, only=args.only, force_photo=args.force_photo)
        used, limit = await public_links(ctx, me)
        ctx.links_free = limit - used
        ctx.bot = await ctx.call(lambda: client.get_entity(brand.bot))
        say(f"Аккаунт: {me.first_name or ''} (@{me.username or '—'}, id {me.id}){' Premium' if me.premium else ''}; "
            f"публичных ссылок занято {used} из {limit}")
        if args.apply and not args.yes:
            if input("Делать изменения на этом аккаунте? Введите yes: ").strip().lower() != "yes":
                say("Отменено.")
                return 1
        failed = []
        for ch in brand.channels:
            say(f"\n== {ch.lang.upper()} @{ch.username} ==")
            try:
                await ensure_language(ctx, ch)
            except Problem as e:
                say(f"    [ПРОБЛЕМА] {e}")
                failed.append(ch.lang)
            except errors.RPCError as e:
                say(f"    [ОШИБКА TELEGRAM] {type(e).__name__}: {e}")
                failed.append(ch.lang)
        say()
        if failed:
            say(f"Не вышло для: {', '.join(failed)}. Исправьте и запустите снова — сделанное не повторится.")
        if args.apply:
            say(f"Готово: изменений {ctx.changes}.")
        else:
            say(f"Проверка: изменений в плане {ctx.changes}. Ничего не менялось; сделать — с --apply.")
        return 1 if failed else 0
    except Stop as e:
        say(f"\nОСТАНОВЛЕНО: {e}")
        return 1
    finally:
        await client.disconnect()


def code_destination(kind) -> str:
    """Куда Telegram отправил код входа: без этого непонятно, где его искать."""
    name = type(kind).__name__
    if name == "SentCodeTypeApp":
        return "в приложение Telegram — чат «Telegram» на другом устройстве, где вы уже вошли"
    if name == "SentCodeTypeEmailCode":
        return f"на почту {getattr(kind, 'email_pattern', '')}"
    if name in ("SentCodeTypeSms", "SentCodeTypeFirebaseSms", "SentCodeTypeSmsWord", "SentCodeTypeSmsPhrase"):
        return "по SMS"
    if name in ("SentCodeTypeCall", "SentCodeTypeFlashCall", "SentCodeTypeMissedCall", "CodeTypeCall",
                "CodeTypeFlashCall", "CodeTypeMissedCall"):
        return "звонком (код — последние цифры номера или голосом)"
    if name in ("SentCodeTypeFragmentSms", "CodeTypeFragmentSms"):
        return "через Fragment (номер куплен на fragment.com)"
    if name == "SentCodeTypeSetUpEmailRequired":
        return "никуда: Telegram требует сначала привязать почту для входа в настройках приложения"
    if name == "CodeTypeSms":
        return "по SMS"
    return name


async def qr_sign_in(client) -> None:
    """Вход по QR, как у Telegram Desktop: код не нужен. Для новых api_id Telegram часто не доставляет коды."""
    import qrcode  # только для --qr: pip install "qrcode[pil]"
    images = []
    login_qr = await client.qr_login()
    try:
        while True:
            # Каждый QR — новый файл: старый держит открытым просмотрщик картинок.
            image = secrets_home() / f"login-qr-{len(images) + 1}.png"
            images.append(image)
            qrcode.make(login_qr.url).save(image)
            if hasattr(os, "startfile"):
                os.startfile(image)
            left = max(5, int(login_qr.expires.timestamp() - time.time()))
            say(f"QR №{len(images)} открыт ({image}), действует {left} с. Телефон: Настройки → Устройства → "
                "Подключить устройство → наведите на QR. Истечёт — откроется следующий; старые окна закрывайте.")
            try:
                await login_qr.wait(timeout=left)
                return
            except asyncio.TimeoutError:
                await login_qr.recreate()
            except errors.SessionPasswordNeededError:
                await client.sign_in(password=getpass.getpass("Облачный пароль (не отображается): "))
                return
    finally:
        for image in images:
            try:
                image.unlink(missing_ok=True)
            except OSError:
                pass


async def login(account: str, qr: bool = False) -> int:
    creds = api_credentials(interactive=True)
    session = session_file(account)
    session.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session), *creds)
    await client.connect()
    try:
        if not await client.is_user_authorized() and qr:
            await qr_sign_in(client)
        elif not await client.is_user_authorized():
            phone = os.environ.get("TG_PHONE") or read_env_file(secrets_home() / "client.env").get("TG_PHONE")
            if phone:
                say(f"Телефон из client.env: {phone}")
            else:
                phone = input("Телефон с кодом страны (+380…): ")
            phone = "+" + re.sub(r"\D", "", phone)
            try:
                sent = await client.send_code_request(phone)
            except errors.PhoneNumberInvalidError:
                say(f"Telegram не принял номер {phone}: нужен полный, с кодом страны, например +380…")
                return 1
            while True:
                say(f"Код отправлен: {code_destination(sent.type)}")
                if sent.next_type:
                    say(f"Не пришёл — нажмите Enter без кода, и Telegram отправит его иначе: "
                        f"{code_destination(sent.next_type)}")
                code = input("Код: ").strip()
                if code:
                    break
                sent = await client(functions.auth.ResendCodeRequest(phone, sent.phone_code_hash))
            try:
                await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
            except errors.SessionPasswordNeededError:
                await client.sign_in(password=getpass.getpass("Облачный пароль (не отображается): "))
        me = await client.get_me()
    finally:
        await client.disconnect()
    os.chmod(session, 0o600)
    say(f"Вошли: {me.first_name or ''} (@{me.username or '—'}). Сессия — {session}; не копируйте её никуда.")
    return 0


async def list_channels(account: str) -> int:
    """Каналы и группы аккаунта — только чтение."""
    creds = api_credentials(interactive=False)
    session = session_file(account)
    if creds is None or not session.is_file():
        say(f"Нет сессии аккаунта {account} — сначала --login --account {account}")
        return 1
    client = TelegramClient(str(session), *creds, flood_sleep_threshold=0)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            say(f"Сессия {session} не действует — войдите снова: --login --account {account}")
            return 1
        ctx = Ctx(client, None, apply=False, pause=0, only=None, force_photo=False)
        me = await client.get_me()
        say(f"Аккаунт: {me.first_name or ''} (@{me.username or '—'}, id {me.id}){' Premium' if me.premium else ''}")

        public = await admined_public(ctx)
        public_limit = await account_limit(ctx, me, "channels_public_limit")
        say(f"\nПубличные ссылки: занято {len(public)} из {public_limit}")
        for c in public:
            say(f"  @{c.username:<32} {'канал' if c.broadcast else 'группа'}  «{c.title}»")

        joined, mine = 0, []
        async for dialog in client.iter_dialogs():
            e = dialog.entity
            if isinstance(e, types.Channel):
                joined += 1
            if isinstance(e, (types.Channel, types.Chat)) and getattr(e, "creator", False):
                mine.append(e)
        say(f"\nСоздатель — вы ({len(mine)}; только те, где аккаунт ещё состоит):")
        for e in sorted(mine, key=lambda x: (not getattr(x, "broadcast", False), x.title.lower())):
            kind = "канал " if getattr(e, "broadcast", False) else "группа"
            where = f"публичный @{e.username}" if getattr(e, "username", None) else "частный"
            say(f"  {kind}  {where:<36} «{e.title}», id -100{e.id}" if isinstance(e, types.Channel)
                else f"  {kind}  {where:<36} «{e.title}», id -{e.id} (обычная группа)")
        limit = await account_limit(ctx, me, "channels_limit")
        say(f"\nКаналов и супергрупп, где аккаунт состоит: {joined} из {limit}")
        return 0
    except Stop as e:
        say(f"\nОСТАНОВЛЕНО: {e}")
        return 1
    finally:
        await client.disconnect()


# --- Проверка без входа (Bot API, только чтение) ----------------------------------------------------------

def bot_token() -> str | None:
    return os.environ.get("TELEGRAM_BOT_TOKEN") or read_env_file(ROOT / ".env").get("TELEGRAM_BOT_TOKEN")


def bot_api(token: str, method: str, **params):
    url = f"https://api.telegram.org/bot{token}/{method}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        data = json.load(e)
    time.sleep(0.3)
    return data.get("result") if data.get("ok") else None


def probe_bot_api(brand: Brand, args) -> int:
    token = bot_token()
    if not token:
        say("Нет сессии аккаунта и TELEGRAM_BOT_TOKEN — проверить состояние Telegram нечем. Войдите: --login")
        return 1
    say("Сессии аккаунта нет — смотрю каналы через Bot API (только чтение). Свободен ли username и лимит "
        "публичных ссылок станут видны после --login.")
    me = bot_api(token, "getMe")
    if me is None or me["username"].lower() != brand.bot.lower():
        say(f"Токен не от @{brand.bot}")
        return 1
    plan = 0

    def todo(text):
        nonlocal plan
        plan += 1
        say(f"    [будет] {text}")

    for ch in brand.channels:
        say(f"\n== {ch.lang.upper()} @{ch.username} ==")
        chat = bot_api(token, "getChat", chat_id=f"@{ch.username}")
        if chat is None or chat.get("type") != "channel":
            if args.only == "discussion":
                say(f"    [ПРОБЛЕМА] канала @{ch.username} нет или бот его не видит")
                continue
            todo(f"проверить username @{ch.username} и лимит ссылок, создать канал «{ch.title}», "
                 "поставить аватарку, сделать бота админом")
            if args.only != "channels":
                todo(f"создать чат обсуждения «{ch.chat_title}», привязать, аватарка, бот — модератор")
            continue
        say(f"    канал найден: «{chat['title']}», id {chat['id']}")
        if args.only != "discussion":
            for field, want, label in (("title", ch.title, "название"), ("description", ch.about, "описание")):
                if chat.get(field) == want:
                    say(f"    [ок]    {label}")
                else:
                    todo(f"{label}: «{chat.get(field)}» → «{want}»")
            if chat.get("photo"):
                say("    [ок]    аватарка канала")
            else:
                todo(f"поставить аватарку канала: {brand.avatar.name}")
            member = bot_api(token, "getChatMember", chat_id=chat["id"], user_id=me["id"]) or {}
            missing = [r for r in CHANNEL_RIGHTS if not member.get(f"can_{r}")]
            if member.get("status") == "administrator" and not missing:
                say(f"    [ок]    бот @{brand.bot} — админ в канале")
            else:
                todo(f"бот @{brand.bot} в канале: добавить права {', '.join(missing)}")
        if args.only == "channels":
            continue
        if chat.get("linked_chat_id"):
            say(f"    [ок]    чат обсуждения привязан, id {chat['linked_chat_id']} (оформление проверит --login)")
        else:
            todo(f"создать чат обсуждения «{ch.chat_title}» и привязать к каналу")
            todo(f"поставить аватарку чата: {brand.avatar.name}")
            todo(f"бот @{brand.bot} в чате: сделать админом {', '.join(GROUP_RIGHTS)}")
    say(f"\nПроверка: изменений в плане {plan}. Ничего не менялось.")
    return 0


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Завести тему AI News Engine в Telegram: каналы и чаты обсуждения.")
    p.add_argument("topic", nargs="?", help="slug темы или папка бренда в brand/")
    p.add_argument("--apply", action="store_true", help="сделать изменения (без него — только проверка)")
    p.add_argument("--only", choices=["channels", "discussion"], help="только каналы или только чаты обсуждения")
    p.add_argument("--account", help="аккаунт-владелец вместо account из channels.yaml")
    p.add_argument("--login", action="store_true", help="войти в аккаунт и сохранить сессию")
    p.add_argument("--qr", action="store_true", help="с --login: вход по QR вместо кода")
    p.add_argument("--list",action="store_true", help="каналы и группы аккаунта и лимиты (только чтение)")
    p.add_argument("--force-photo", action="store_true", help="поставить аватарку, даже если она уже есть")
    p.add_argument("--pause", type=float, default=5.0, help="пауза между изменениями, с (по умолчанию 5)")
    p.add_argument("--yes", action="store_true", help="не спрашивать подтверждение перед --apply")
    args = p.parse_args(argv)
    if TelegramClient is None and (args.login or args.apply or args.list):
        say("Нет Telethon: pip install -r tools/requirements.txt")
        return 1
    if args.login:
        return asyncio.run(login(args.account or "owner", args.qr))
    if args.list:
        return asyncio.run(list_channels(args.account or "owner"))
    if not args.topic:
        p.error("укажите тему")
    try:
        brand = load_brand(args.topic)
    except SpecError as e:
        say(f"Ошибка в данных бренда: {e}")
        return 1
    say(f"Бренд {brand.name} (тема {brand.topic}), аккаунт {args.account or brand.account}, бот @{brand.bot}, "
        f"языков {len(brand.channels)}")
    say("Режим: ИЗМЕНЕНИЯ" if args.apply else "Режим: ПРОВЕРКА — ничего не создаётся и не меняется")
    if TelegramClient is not None:
        result = asyncio.run(run_account(brand, args))
        if result is not None:
            return result
    return probe_bot_api(brand, args)


if __name__ == "__main__":
    sys.exit(main())
