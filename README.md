# AI News Engine

[![tests](https://github.com/Archiewarious/ai-news-engine/actions/workflows/tests.yml/badge.svg)](https://github.com/Archiewarious/ai-news-engine/actions/workflows/tests.yml)

[Русская версия](README.ru.md)

AI News Engine runs topic-based Telegram channels. It collects news from sites and feeds, lets Claude pick and write
the stories, checks every fact against the source page, and publishes on schedule. One topic can have up to four
language versions (Ukrainian, Russian, Spanish, English), each written for its own readers instead of translated.

This is the open version of the engine I run for my own channels. Real channels, their posts, server details and
internal notes are not included.

Python 3.12 · PostgreSQL 17 · aiogram 3 · Claude API · Docker Compose

## How a post is made

```
sources ─► stories ─► filter ─► chief editor ─► reporter ─► author ─► readers + fact-checker ─► one revision
(RSS, HTML,  (merged     (on topic   (picks 2–3     (finds the    (all languages   (retell the post,      │
 watched      by URL)     or noise)   a run, sound   primary       in one call)     match quotes)          ▼
 pages, HN,                           or silent)     source)                                         link check
 t.me)                                                                                                   │
                                                             channel ◄─ time slots ◄─ your approval ◄─ image
```

1. **Collect.** Collectors read RSS and Atom, HTML lists, Hacker News and public `t.me/s/` pages. `page_watch` compares
   versions of a page such as pricing or release notes and reports only what is new.
2. **Choose.** A cheap model drops noise. The chief editor compares everything left from the last 24 hours, merges
   reports of the same event and picks the best few.
3. **Source.** If a story has no primary source, the reporter searches the web for one. Code opens the page and looks
   for the exact quote. No primary source means no post.
4. **Write and check.** The author writes all languages in one call. A "reader" that never sees the source retells the
   post, which shows whether it makes sense. The fact-checker backs each claim with a quote, and code confirms that the
   quote is on the page.
5. **Publish.** The story arrives as a card in your bot: publish, fix, reject, sound on or off. Approved posts go out in
   the time slots of each channel.

## What the code guarantees

- **A post is sent at most once.** The queue lives in Postgres. If the connection breaks while sending, the worker
  reads the public channel page to see whether the post is there, and only then decides to retry.
- **Links are checked by code.** A post links only to pages the pipeline has read. A page that is temporarily down
  delays the post.
- **Spending has limits.** There is a monthly stop, a daily hard cap with a reserve for urgent stories, and a switch that
  stops all AI calls (`AI_PAUSED=1`). Non-urgent work goes through the Batch API at half price.
- **Breakage is visible.** A source that suddenly returns nothing, a stuck story or a failed send produces an alert.

## Quick start

You need a Linux server or PC with Docker, a [Claude API key](https://platform.claude.com) and a bot from
[@BotFather](https://t.me/BotFather).

```bash
git clone https://github.com/Archiewarious/ai-news-engine.git
cd ai-news-engine
cp .env.example .env && chmod 600 .env    # database password, bot token, Claude API key
mkdir -p data/postgres data/images backups logs
sudo chown 10001:"$(id -gn)" logs data/images && sudo chmod 2775 logs data/images
```

Fill in three places:

| File | What to set |
|---|---|
| `.env` | `POSTGRES_PASSWORD`, `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY` |
| `settings.env` | `ADMIN_IDS` (your Telegram user id), `TEST_CHAT_ID` (a private chat where the bot is an admin) |
| `topics/ai/passport.yaml` | usernames of your channels instead of `your_channel_…` |

Open your bot in Telegram and press Start, otherwise it cannot write to you. Then:

```bash
docker compose up -d --build
docker compose logs -f worker bot
```

The first cards take a while. The first poll of a source only records what is already there, and the chief editor runs at
03:00, 09:00 and 13:00 UTC (`modules.chief.times`).

The defaults are safe: `PUBLISH_MODE=dry_run` sends everything to the test chat, and each story waits for your approval.
Switch to `PUBLISH_MODE=live` when you like the result.

Bot commands: `/list`, `/queue`, `/pause`, `/resume`, `/budget`, `/sent`, `/resend`, `/cancel`.

## Your own topic

A topic is a folder in `topics/`. The code in `app/` knows nothing about the subject, and a test enforces that.

- `passport.yaml`: channels, languages, post types, sources, limits, image style
- `prompts/channel.md`: who reads the channel
- `prompts/interest.md` and `prompts/chief.md`: what is on topic and what matters most
- `prompts/samples.md`: posts you like, used as the quality bar (the two included are made up, replace them)

Shared defaults (schedule, models, limits) are in `topics/_defaults.yaml`. Logo and fonts live in `brand/`.
`python -m app.collectors.check` shows what each source returns. `tools/new_topic.py` can create the channels and
discussion groups from `brand/<name>/channels.yaml` through your own Telegram account.

## Before you go live

- **Autopilot.** With `modules.moderation.enabled: false` in the passport, checked posts are published without a human
  looking at them. The checks reduce mistakes but do not rule them out.
- **AI labels.** Posts are written by a model, and the code adds no label. Check the platform rules and the law in your
  country.
- **Sources.** You are responsible for following the terms of the sites you collect from. The selectors in the example
  topic will break when those sites change.
- **Cost.** It depends on the number of sources and posts. Set a spend limit in the Claude Console as well.

## Limits of this version

- Languages are fixed to `uk`, `ru`, `es`, `en`.
- The bot interface, prompts, code comments and test names are in Russian.
- Threads is present in the database and settings, but there is no code that posts to it.

## Tests

```bash
pip install --require-hashes -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/ai_news_engine_test python -m pytest
```

Tests need no network and no API key. Those that use the database run only against a database named `*_test`, because its
`public` schema is dropped at the start. Without `TEST_DATABASE_URL` they are skipped. The pages in
`tests/unit/fixtures/` are invented and copy only the markup of real sites; `hn_item.json` is the sample from the Hacker
News API docs. Numbers such as "case 581" in tests refer to real incidents that the test now covers.

## Layout

```
app/         worker, bot, collectors, pipeline steps, publisher, Claude job queue
topics/      defaults and the example topic
prompts/     shared prompts of the pipeline roles
brand/       logo, fonts and channel texts of the example brand
migrations/  SQL, applied in order
screenshot/  separate service that takes screenshots of source pages
deploy/      update, backup, restore check, watchdog
tools/       channel setup, before/after comparison of prompts with a blind judge
```

## More

- [The newsroom that runs on this engine](https://arcwlab.com/work/ai-bunker/)
- [Why a Telegram bot posts twice](https://arcwlab.com/notes/telegram-bot-duplicate-posts/)
- [Telegram Bot API errors and what to do about each](https://arcwlab.com/notes/telegram-bot-api-errors/)

## License

Free for any noncommercial use under the [PolyForm Noncommercial License 1.0.0](LICENSE): use it, change it, share it. For commercial use, [open an issue](../../issues) to agree on terms. Versions published before 2 January 2027 remain under the MIT License.

Fonts in `brand/example/fonts` (Oswald, IBM Plex Mono) are under the
[SIL Open Font License](brand/example/fonts/OFL.txt).
