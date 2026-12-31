"""Ссылки в постах без базы («в посте мало ссылок, и только проверенные»).

Случай 519: у истории про S-1 Anthropic первоисточником стал музыкальный клип — исходящая ссылка рассылки
на YouTube (хост официального источника). Случай 505: первоисточником стал чужой гайд claude.com про Google Cloud —
исходящая ссылка поста с Reddit. Теперь первоисточник без сырья official/primary ищет репортёр, код проверяет его
страницу, а в пост попадают только ссылки на прочитанные страницы, где написано то, что сказано рядом.
"""
import asyncio
import json
import socket
from datetime import date

import httpx
import pytest

from app.http import FetchResult, check_link
from app.llm.prompts import author_params, report_params
from app.llm.schemas import FACTCHECK_SCHEMA
from app.passport import load_passport
from app.pipeline import check, report
from app.pipeline.materials import real_text
from app.pipeline.checks import POST_LINKS_MAX, drop_links, link_issues, post_links
from app.pipeline.edit import link_fails, link_sources, links_to_drop, materials, primary_unsupported
from app.textutil import canonical_url
from tests.db.test_primary import FakeFetcher
from tests.demo_topic import DEFAULTS, DEMO_DIR

P = load_passport(DEMO_DIR, DEFAULTS)
YOUTUBE = "https://www.youtube.com/watch?v=ndkSzDT0rhY"
ZVI = "https://thezvi.substack.com/p/anthropic-files-its-s-1"
S1 = "https://www.sec.gov/Archives/edgar/data/2130357/000162828026067168/anthropicpbc-sx1.htm"
GUIDE = "https://claude.com/resources/articles/how-to-manage-costs-and-demonstrate-roi-for-claude-code-on-google-cloud"
REDDIT = "https://www.reddit.com/r/ClaudeCode/comments/1xhd8ek/four_ways_to_control_how_hard_claude_code_thinks/"
DOCS = "https://code.claude.com/docs/en/model-config"
# Подвал страницы YouTube — всё, что trafilatura достала из клипа (24 слова).
FOOTER = ("<html><body><footer><p>Info Presse Urheberrecht Kontakt Creator Werben Entwickler Impressum Verträge hier "
          "kündigen Nutzungsbedingungen Datenschutz Richtlinien &amp; Sicherheit Wie funktioniert YouTube? Neue "
          "Funktionen testen © 2026 Google LLC</p></footer></body></html>")
S1_QUOTE = "Anthropic, PBC filed a registration statement on Form S-1 with the U.S. Securities and Exchange Commission"
S1_PAGE = ("<html><body><article><p>" + "Prospectus summary and risk factors. " * 40 + f"Today, {S1_QUOTE} relating "
           "to its proposed initial public offering.</p></article></body></html>")
GUIDE_PAGE = ("<html><body><article><p>" + "Manage costs and demonstrate ROI for Claude Code on Google Cloud. " * 30
              + "</p></article></body></html>")


def test_real_text_rejects_footer_banner_and_player():
    assert not real_text("Info\nPresse\nUrheberrecht\nKontakt\nCreator\nWerben\nEntwickler\n© 2026 Google LLC")
    assert not real_text("You signed in with another tab or window. Reload to refresh your session. Dismiss alert")
    assert real_text("Anthropic filed a registration statement on Form S-1. " * 12)


def primary_page(fetcher, url, quote=S1_QUOTE, retold=frozenset({ZVI})):
    return asyncio.run(report._primary_page(fetcher, url, quote, set(retold)))


def test_519_youtube_from_aggregator_is_not_primary():
    """Клип с YouTube: страница открылась (200), но на ней подвал, а не документ; цитаты S-1 там нет."""
    f = FakeFetcher({YOUTUBE: FOOTER, S1: S1_PAGE, ZVI: S1_PAGE})
    got, why = primary_page(f, YOUTUBE)
    assert got is None and "нет статьи" in why
    got, why = primary_page(f, ZVI)                                   # сам пересказ — тоже не первоисточник
    assert got is None and "пересказ" in why
    got, why = primary_page(f, S1)                                    # S-1 на sec.gov, цитата на месте
    assert why == "" and got[0] == S1 and S1_QUOTE in got[1] and got[3] == S1_QUOTE


def test_519_primary_page_checks():
    f = FakeFetcher({S1: S1_PAGE, "https://www.anthropic.com/": S1_PAGE})
    assert primary_page(f, "")[1] == "репортёр не нашёл первоисточник"
    assert "главная страница" in primary_page(f, "https://www.anthropic.com/")[1]
    assert "не открылась" in primary_page(f, "https://www.sec.gov/gone.htm")[1]
    assert "цитаты репортёра на странице нет" in primary_page(f, S1, quote="Anthropic will list on the NYSE")[1]

    class Redirect(FakeFetcher):   # документ переехал, сайт отправляет на главную
        async def get(self, url, etag=None, last_modified=None, language=None):
            return FetchResult(200, S1_PAGE, "https://www.sec.gov/", None, None, S1_PAGE.encode(), "text/html")
    assert "ведёт на главную" in primary_page(Redirect(), S1)[1]


def test_519_quote_far_in_long_document_reaches_author():
    """Цитата S-1 дальше начала, которое увидит автор (PRIMARY_MAX), — кусок вокруг неё идёт первым."""
    page = "<html><body><p>" + "Table of contents. " * 3000 + f"Today, {S1_QUOTE}.</p></body></html>"
    got, _ = primary_page(FakeFetcher({S1: page}), S1)
    assert S1_QUOTE in got[1][:report.BEFORE + len(S1_QUOTE) + report.AFTER + 10]


def test_reporter_asked_for_primary():
    req = report_params(P, "news", "", "МАТЕРИАЛЫ", today=date(2026, 10, 29), primary="S-1 filing на сайте SEC")
    user = req["messages"][0]["content"]
    assert "Вопрос главреда: нет — нужен только первоисточник" in user
    assert "Первоисточника в материалах нет — найди его (раздел «Первоисточник»). Главред просил: S-1 filing" in user
    assert "Первоисточника в материалах нет" not in report_params(
        P, "news", "Вопрос?", "М", today=date(2026, 10, 29))["messages"][0]["content"]
    assert "## Первоисточник" in req["system"][0]["text"]
    items = [{"source": "Zvi", "trust": "secondary", "url": ZVI, "title": "Anthropic Files Its S-1", "text": "пересказ",
              "links": json.dumps([YOUTUBE, S1])}]
    b = report.brief(materials({"id": 519, "title": "Anthropic Files Its S-1"}, None, "", items, None, False))
    assert b.startswith("История #519: Anthropic Files Its S-1\nПервоисточник: не найден")
    assert "Первоисточник (начало)" not in b and f"Ссылки в тексте: {YOUTUBE} {S1}" in b


def mat_505() -> str:
    """Материалы 505: пост Reddit со ссылкой на гайд (только ссылка в тексте) и досье репортёра с документацией."""
    items = [{"source": "r/ClaudeCode", "trust": "idea", "url": REDDIT, "title": "Four ways", "text": "effort levels",
              "links": json.dumps([GUIDE])}]
    m = materials({"id": 505, "title": "Four ways"}, DOCS, "Set the effort level with /effort: low, medium, high. "
                  * 20, items, None, True, "Set the effort level with /effort")
    return report.with_dossier(m, "Как effort влияет на лимиты?", [
        {"fact": "f", "who": "Anthropic docs", "url": "https://docs.claude.com/en/docs/build-with-claude/effort",
         "quote": "Higher effort uses more tokens", "rumor": False, "excerpt": "Higher effort uses more tokens."}])


def test_link_sources_only_primary_and_dossier():
    sources = link_sources(mat_505())
    assert [u for u, _ in sources.values()] == [DOCS, "https://docs.claude.com/en/docs/build-with-claude/effort"]
    assert GUIDE not in str(sources.keys()) and REDDIT not in str(sources.keys())   # агрегатор и его ссылки — нет
    assert "Higher effort uses more tokens" in list(sources.values())[1][1]


def test_505_foreign_guide_link_flagged_and_dropped():
    body = (f'<b>Четыре режима</b>\n\nРежим задаёт <a href="{DOCS}">команда /effort</a>, а '
            f'<a href="{GUIDE}">гайд по Google Cloud</a> советует считать токены.')
    allowed = set(link_sources(mat_505()))
    assert link_issues(body, allowed) == [f"ссылка {GUIDE} — этой страницы нет среди прочитанных (первоисточник и "
                                          "досье репортёра): убери ссылку, текст оставь"]
    many = "".join(f'<a href="{DOCS}?p={i}">{i}</a> ' for i in range(POST_LINKS_MAX + 1))
    assert link_issues(many, {canonical_url(f"{DOCS}?p={i}") for i in range(POST_LINKS_MAX + 1)}) == [
        f"ссылок {POST_LINKS_MAX + 1} — нужно от одной до {POST_LINKS_MAX}, главная — первоисточник"]
    out = drop_links(body, {canonical_url(GUIDE)})
    assert out == (f'<b>Четыре режима</b>\n\nРежим задаёт <a href="{DOCS}">команда /effort</a>, а '
                   'гайд по Google Cloud советует считать токены.')
    assert post_links(out) == [DOCS] and post_links('<a href="https://a.example/?x=1&amp;y=2">a</a>') == [
        "https://a.example/?x=1&y=2"]


async def test_unconfirmed_claim_keeps_primary_link_drops_dossier_link():
    """Фактчекер не подтвердил сказанное рядом: ссылку на первоисточник не снимаем (пометка), на досье — снимаем.
    Первоисточник снимается, только если страницы нет среди прочитанных или она не открывается."""
    dossier = "https://docs.claude.com/en/docs/build-with-claude/effort"
    body = f'<a href="{DOCS}">первоисточник</a> и <a href="{dossier}">досье</a>'
    claims = [{"claim": "завышено", "code_ok": False, "link": DOCS}, {"claim": "мимо", "code_ok": False, "link": dossier}]
    allowed = set(link_sources(mat_505()))
    why, hrefs = await links_to_drop([body], DOCS, allowed, claims)
    assert set(why) == {canonical_url(dossier)}
    assert primary_unsupported(claims, DOCS, hrefs, why) == [
        "рядом со ссылкой на первоисточник утверждение без опоры: завышено"]

    async def dead(url):
        return "ответ 404"
    why, hrefs = await links_to_drop([body], DOCS, allowed, claims, dead)
    assert why[canonical_url(DOCS)] == "ответ 404" and primary_unsupported(claims, DOCS, hrefs, why) == []
    why, hrefs = await links_to_drop([body], DOCS, set(), claims)
    assert "среди прочитанных" in why[canonical_url(DOCS)] and primary_unsupported(claims, DOCS, hrefs, why) == []


def test_link_claim_quote_searched_on_that_link_page():
    """Утверждение со ссылкой: цитата — только со страницы этой ссылки. Цитата есть в материалах, но на другой
    странице — не подтверждено; ссылка не на прочитанную страницу — не подтверждено с причиной."""
    claims = [
        {"claim": "режим задаёт /effort", "status": "confirmed", "quote": "Set the effort level with /effort",
         "url": DOCS, "link": DOCS, "why": ""},
        {"claim": "больше токенов", "status": "confirmed", "quote": "Set the effort level with /effort",
         "url": DOCS, "link": "https://docs.claude.com/en/docs/build-with-claude/effort", "why": ""},
        {"claim": "гайд", "status": "confirmed", "quote": "effort levels", "url": REDDIT, "link": GUIDE, "why": ""},
        {"claim": "без ссылки", "status": "confirmed", "quote": "effort levels", "url": REDDIT, "link": "", "why": ""}]
    out = check.verified({"claims": claims}, mat_505())["claims"]
    assert [c["code_ok"] for c in out] == [True, False, False, True]
    assert out[1]["why"] == "на странице по ссылке код не нашёл цитату-опору"
    assert out[2]["why"] == "ссылка ведёт не на прочитанную страницу"
    assert FACTCHECK_SCHEMA["properties"]["claims"]["items"]["required"] == [
        "claim", "status", "quote", "url", "link", "why"]


def test_author_gets_allowed_links():
    user = author_params(P, "recipe", "<materials>М</materials>", None, links=[DOCS, S1])["messages"][0]["content"]
    assert user.endswith(f"первая — первоисточник:\n- {DOCS}\n- {S1}")
    assert "Ссылки для поста" not in author_params(P, "recipe", "М", None)["messages"][0]["content"]


class Answer:
    """Сайт отвечает одним и тем же: статусом или исключением."""
    def __init__(self, answer):
        self.answer = answer

    async def get(self, url, etag=None, last_modified=None, language=None):
        if isinstance(self.answer, Exception):
            raise self.answer
        return FetchResult(self.answer, "", url, None, None, b"", None)


def dns_error(errno: int) -> httpx.ConnectError:
    """Как в app.http.Fetcher._check_public: socket.gaierror в причине httpx.ConnectError."""
    try:
        try:
            raise socket.gaierror(errno, "dns")
        except socket.gaierror as e:
            raise httpx.ConnectError(f"example.com: getaddrinfo: {e}") from e
    except httpx.ConnectError as e:
        return e


@pytest.mark.parametrize("answer", [403, 429], ids=["403", "429"])
async def test_link_fails_keeps_antibot_link(answer):
    """403/429 — сайт жив, это антибот (app.http.check_link): ссылка остаётся. Например, Reddit ответил 403, и
    пост ушёл к владельцу без ссылки на первоисточник."""
    assert await link_fails(Answer(answer), DOCS) is None


@pytest.mark.parametrize("answer, why", [(500, "ответ 500"), (503, "ответ 503"),
                                         (httpx.ReadTimeout("x"), "не открылась (ReadTimeout)"),
                                         (dns_error(socket.EAI_AGAIN), "не открылась (ConnectError)")],
                         ids=["500", "503", "timeout", "eai_again"])
async def test_link_fails_drops_link_to_server_that_is_down(answer, why):
    """Сервер лежит (5xx) или не ответил: ссылку не на первоисточник снимаем — публикатор её перед отправкой не
    проверяет. Первоисточник от этого защищает `finish_links` (тест в tests/db/test_edit.py)."""
    assert await link_fails(Answer(answer), DOCS) == why


@pytest.mark.parametrize("answer, why", [(404, "ответ 404"), (410, "ответ 410"),
                                         (dns_error(socket.EAI_NONAME), "нет такого хоста")],
                         ids=["404", "410", "nxdomain"])
async def test_link_fails_drops_dead_link(answer, why):
    assert await link_fails(Answer(answer), DOCS) == why


class Redirect:
    """Сайт отвечает 200 по адресу `final` (после редиректов)."""
    def __init__(self, final):
        self.final = final

    async def get(self, url, etag=None, last_modified=None, language=None):
        return FetchResult(200, "", self.final, None, None, b"", None)


async def test_check_link_redirect_to_home_is_unknown():
    """Статья уводит на главную — неизвестно, появится ли она: публикатор ждёт; ссылку не на первоисточник подготовка
    снимает, как раньше."""
    c = await check_link(Redirect("https://code.claude.com/"), DOCS)
    assert c.alive is None and c.why == "ведёт на главную страницу сайта" and c.status == 200
    assert await link_fails(Redirect("https://code.claude.com/"), DOCS) == "ведёт на главную страницу сайта"
    assert (await check_link(Redirect("https://code.claude.com/"), "https://code.claude.com/")).alive is True
    assert (await check_link(Answer(503), DOCS)).status == 503


ARTICLE = "https://www.anthropic.com/news/claude-fable-5-2"


@pytest.mark.parametrize("final", [
    "https://www.anthropic.com/en-us/", "https://www.anthropic.com/en-US", "https://www.anthropic.com/blog/",
    "https://www.anthropic.com/news", "https://www.anthropic.com/en-us/news/", "https://claude.com/blog",
    "https://www.anthropic.com/404", "https://www.anthropic.com/not-found", "https://www.anthropic.com/en/404.html",
    "https://www.anthropic.com/page-not-found"])
async def test_check_link_redirect_away_from_article_is_unknown(final):
    """Статья уводит с ответом 200 не на главную, а на главную языка (/en-us/), раздел
    (/blog/, начало пути статьи) или страницу «не найдено» (/404) — статьи нет, как при уводе на главную: публикатор
    ждёт, подготовка снимает такую ссылку."""
    c = await check_link(Redirect(final), ARTICLE)
    assert c.alive is None and c.gone and c.status == 200 and c.url == final
    assert await link_fails(Redirect(final), ARTICLE) == c.why


@pytest.mark.parametrize("final", [
    ARTICLE, ARTICLE + "/", "https://anthropic.com/news/claude-fable-5-2", ARTICLE + "-launch",
    "https://www.anthropic.com/en-us/news/claude-fable-5-2", "https://www.anthropic.com/research/claude-fable",
    "https://claude.com/blog/claude-fable-5-2"])
async def test_check_link_redirect_to_article_is_alive(final):
    """Статья переехала (другой адрес, язык в пути, слэш на конце) — это статья, ссылка жива."""
    assert (await check_link(Redirect(final), ARTICLE)).alive is True
