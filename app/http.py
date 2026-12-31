"""HTTP-клиент сборщиков: пауза между запросами к одному хосту, ETag/Last-Modified, Retry-After."""
import asyncio
import ipaddress
import math
import re
import socket
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx

_RETRY_AFTER_DEFAULT = 60.0          # 429 без понятного Retry-After
BODY_MAX = 30 * 1024 * 1024          # байт ответа: больше — ResponseTooLarge (S-1 — 14 МБ, картинка — до 8 МБ)
MAX_REDIRECTS = 10
# Язык страниц, если вызывающий не назвал свой (у сборщиков — http.accept_language паспорта и config источника): без
# заголовка сайты отдают язык по IP сервера (Gemini release notes — по-немецки, и даты «29. Okt.» не разбираются).
DEFAULT_LANGUAGE = "en"


class ResponseTooLarge(httpx.HTTPError):
    """Ответ длиннее BODY_MAX: дальше не читается (предела не было, у воркера 768 МБ)."""


class BlockedAddress(httpx.HTTPError):
    """Адрес ведёт не в интернет: localhost, частная сеть, служебные адреса облака (169.254.169.254) — запрос не
    уходит, в том числе после редиректа (адреса берутся из чужих страниц и ответов модели)."""


def public_ip(ip: str) -> bool:
    """IP — глобальный адрес интернета (IPv4 внутри IPv6 — по самому IPv4)."""
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


async def resolve(host: str) -> list[str]:
    """IP-адреса хоста (IPv4 и IPv6) по DNS."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


@dataclass(frozen=True)
class FetchResult:
    status: int
    text: str                    # тело, декодированное httpx (кодировка из Content-Type, иначе UTF-8)
    url: str
    etag: str | None
    last_modified: str | None
    content: bytes               # тело как есть: кодировку XML/HTML из самого документа определяет разборщик
    content_type: str | None


def host_key(host_or_url: str) -> str:
    """Ключ хоста для пауз: hostname в нижнем регистре без ведущего www."""
    host = urlsplit(host_or_url).hostname if "//" in host_or_url else host_or_url
    return (host or "").lower().removeprefix("www.")


def _retry_after_seconds(value: str | None) -> float | None:
    """Retry-After — секунды или HTTP-дата; нет заголовка, мусор, inf/nan — None; отрицательное — 0."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = when.timestamp() - time.time()
    if not math.isfinite(seconds):
        return None
    return max(seconds, 0.0)


class Fetcher:
    """Паузы к хостам приходят параметром intervals (http.host_intervals темы); ключ хоста — host_key,
    так что `www.x.com` и `X.com` — один хост. На 429 не спит, а запоминает Retry-After (не больше
    max_retry_after; без заголовка или с непонятным — 60 с): следующий запрос к хосту ждёт не меньше, а ждёт он вне
    замка хоста. Редиректы — по одному, у каждого хоста своя пауза. Адрес и каждый редирект — только в интернет
    (`public_ip`), иначе BlockedAddress. Тело ответа — не длиннее body_max байт."""

    def __init__(self, client, intervals: dict[str, float], default_interval: float = 2.0,
                 clock=time.monotonic, sleep=asyncio.sleep, user_agent: str = "AINewsEngine/1.0",
                 max_retry_after: float = 3600.0, body_max: int = BODY_MAX, resolve=None):
        self.client = client
        self.body_max = body_max
        self._resolve = resolve   # имя → IP; None — DNS (`resolve` модуля)
        self.intervals: dict[str, float] = {}
        for host, v in intervals.items():
            key = host_key(host)
            self.intervals[key] = max(float(v), self.intervals.get(key, 0.0))
        self.default_interval = default_interval
        self.clock = clock
        self.sleep = sleep
        self.user_agent = user_agent
        self.max_retry_after = max_retry_after
        self._ready_at: dict[str, float] = {}               # хост → когда можно следующий запрос
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def ready_in(self, url: str) -> float:
        """Через сколько секунд можно следующий запрос к хосту `url` (0 — уже можно)."""
        return max(0.0, self._ready_at.get(host_key(url), 0.0) - self.clock())

    def _hold(self, host: str, seconds: float) -> None:
        self._ready_at[host] = max(self._ready_at.get(host, 0.0), self.clock() + seconds)

    async def get(self, url: str, etag: str | None = None, last_modified: str | None = None,
                  language: str | None = None) -> FetchResult:
        """GET с паузой к хосту; language — Accept-Language (None — DEFAULT_LANGUAGE)."""
        headers = {"User-Agent": self.user_agent, "Accept-Language": language or DEFAULT_LANGUAGE}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        first = host_key(url)
        for _ in range(MAX_REDIRECTS + 1):   # редиректы — по одному: каждый адрес проверяется до запроса
            await self._check_public(url)
            resp, body = await self._request(url, headers)
            location = resp.headers.get("Location")
            if not (resp.is_redirect and location):
                break
            url = urljoin(str(resp.url), location)
        else:
            raise httpx.TooManyRedirects(f"больше {MAX_REDIRECTS} редиректов: {url}")
        if resp.status_code == 429:
            retry = _retry_after_seconds(resp.headers.get("Retry-After"))
            retry = _RETRY_AFTER_DEFAULT if retry is None else min(retry, self.max_retry_after)
            for h in {first, host_key(str(resp.url))}:
                self._hold(h, retry)

        content = bytes(body)
        return FetchResult(
            status=resp.status_code,
            text=content.decode(resp.encoding or "utf-8", errors="replace"),
            url=str(resp.url),
            etag=resp.headers.get("ETag"),
            last_modified=resp.headers.get("Last-Modified"),
            content=content,
            content_type=resp.headers.get("Content-Type"),
        )

    async def _request(self, url: str, headers: dict) -> tuple[httpx.Response, bytearray]:
        """Один запрос без редиректов: запросы к хосту — по очереди под его замком, пауза к хосту (и Retry-After) —
        вне замка, так что ожидание после 429 соседние запросы к хосту не держит."""
        host = host_key(url)
        slept_until = None
        while True:
            async with self._locks[host]:
                ready = self._ready_at.get(host, 0.0)
                wait = ready - self.clock()
                if wait <= 0 or ready == slept_until:   # дождались (или паузу с тех пор никто не сдвигал)
                    try:
                        async with self.client.stream("GET", url, headers=headers, follow_redirects=False) as resp:
                            body = bytearray()
                            async for chunk in resp.aiter_bytes():
                                body += chunk
                                if len(body) > self.body_max:
                                    raise ResponseTooLarge(f"ответ {url} длиннее {self.body_max} байт")
                    finally:
                        self._ready_at[host] = self.clock() + self.intervals.get(host, self.default_interval)
                    return resp, body
            await self.sleep(wait)
            slept_until = ready

    async def _check_public(self, url: str) -> None:
        """Адрес — http(s) в интернете: хост и все его IP — публичные (не локальные, не частные, не служебные). Иначе
        BlockedAddress; имя не разрешилось — httpx.ConnectError (причина — socket.gaierror)."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise BlockedAddress(f"не http(s) или нет хоста: {url}")
        try:
            ips = [str(ipaddress.ip_address(parts.hostname))]
        except ValueError:
            try:
                ips = await (self._resolve or resolve)(parts.hostname)
            except socket.gaierror as e:
                raise httpx.ConnectError(f"{parts.hostname}: getaddrinfo: {e}") from e
        if bad := [ip for ip in ips if not public_ip(ip)]:
            raise BlockedAddress(f"{parts.hostname} ведёт на непубличный адрес {bad[0]}: {url}")


# Правило мёртвой ссылки — одно для снятия ссылки из поста (app/pipeline/edit.py, link_fails) и для публикатора
# (app/publish/runner.py): страницы нет (404/410) или такого имени хоста нет в DNS. 401/403/429/5xx — сайт ответил,
# значит жив (часто это антибот); таймаут, обрыв, временный сбой DNS (EAI_AGAIN) — неизвестно, проверить позже.
# Мёртвая сегодня ссылка может ожить (свежая статья первые часы отдаёт 404), поэтому первоисточник ни то, ни другое
# не снимает и не проваливает; навсегда — только адрес, который не откроется никогда (never_opens).
DEAD_STATUSES = (404, 410)
HOME = "ведёт на главную страницу сайта"
SECTION = "ведёт на раздел сайта, а не на статью"
NOT_FOUND = "ведёт на страницу «не найдено»"
AWAY = (HOME, SECTION, NOT_FOUND)          # адрес статьи увёл туда, где статьи нет (ответ при этом бывает 200)
_LOCALE = re.compile(r"[a-z]{2}(?:[-_][a-z]{2,4})?")                       # en, en-us, pt_br, zh-hans
_SECTIONS = frozenset({"blog", "newsroom", "articles", "posts", "research", "press", "updates", "stories",
                       "engineering", "index", "home", "search"})
_NOT_FOUND = re.compile(r"(?:404|not[-_]?found|page[-_]?not[-_]?found)(?:\.html?)?")


@dataclass(frozen=True)
class LinkCheck:
    alive: bool | None           # True — сайт ответил; False — ссылка мёртвая; None — неизвестно, проверить позже
    why: str                     # «ответ 404», «нет такого хоста», имя ошибки
    url: str | None = None       # адрес после редиректов, если сайт ответил
    never_opens: bool = False    # не http(s), непубличный хост или битый адрес: проверять снова незачем
    status: int | None = None    # HTTP-статус ответа, если сайт ответил

    @property
    def gone(self) -> bool:
        """Статьи по адресу нет: 404/410, нет такого хоста или увод туда, где статьи нет (AWAY)."""
        return self.alive is False or self.why in AWAY


def no_such_host(e: BaseException | None) -> bool:
    """В цепочке причин — socket.gaierror «имя не существует» (EAI_NONAME). Прочие ошибки DNS, в том числе
    EAI_AGAIN «временный сбой», — не приговор: из-за такого сбоя публикатор хоронил живые посты."""
    for _ in range(10):
        if e is None:
            return False
        if isinstance(e, socket.gaierror):
            return e.errno == socket.EAI_NONAME
        e = e.__cause__ or e.__context__
    return False


def _away(asked: str, got: str) -> str | None:
    """Куда увёл адрес статьи, если не на статью (одно из AWAY): на главную, в том числе главную языка (/en-us/); в
    раздел — начало пути статьи (/news/x → /news) или страница-раздел (/blog/); на страницу «не найдено» (/404).
    None — увода нет или это другой адрес той же статьи (переезд, язык в пути, слэш на конце)."""
    a = [x for x in urlsplit(asked).path.lower().split("/") if x]
    g = [x for x in urlsplit(got).path.lower().split("/") if x]
    if not a or a == g:
        return None
    if g and _NOT_FOUND.fullmatch(g[-1]):
        return NOT_FOUND
    a, g = (p[1:] if p and _LOCALE.fullmatch(p[0]) else p for p in (a, g))
    if not g:
        return HOME
    if len(g) < len(a) and a[:len(g)] == g or len(g) == 1 and g[0] in _SECTIONS:
        return SECTION
    return None


async def check_link(fetcher: Fetcher, url: str) -> LinkCheck:
    """Жива ли ссылка по правилу DEAD_STATUSES. Адрес не http(s), с непубличным хостом или битый — мёртвый: он не
    откроется никогда. Адрес статьи увёл на главную, в раздел или на «не найдено» (`_away`) — неизвестно (статьи пока
    нет или её убрали)."""
    try:
        r = await fetcher.get(url)
    except ResponseTooLarge:     # страница есть, просто длиннее предела чтения
        return LinkCheck(True, "ответ длиннее предела")
    except (BlockedAddress, httpx.InvalidURL, httpx.UnsupportedProtocol, ValueError) as e:
        return LinkCheck(False, f"адрес не годится ({type(e).__name__})", never_opens=True)
    except Exception as e:
        if no_such_host(e):
            return LinkCheck(False, "нет такого хоста")
        return LinkCheck(None, f"не открылась ({type(e).__name__})")
    if r.status in DEAD_STATUSES:
        return LinkCheck(False, f"ответ {r.status}", status=r.status)
    if away := _away(url, r.url):
        return LinkCheck(None, away, r.url, status=r.status)
    return LinkCheck(True, f"ответ {r.status}", r.url, status=r.status)
