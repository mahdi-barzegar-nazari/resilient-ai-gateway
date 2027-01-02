<div align="center">

<img src="./docs/assets/banner.svg" alt="Resilient Multimodal AI Gateway" width="100%"/>

<br/>

[![CI](https://github.com/mahdi-barzegar-nazari/resilient-ai-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/mahdi-barzegar-nazari/resilient-ai-gateway/actions/workflows/ci.yml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/github/license/mahdi-barzegar-nazari/resilient-ai-gateway?style=flat-square)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](./requirements.txt)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](./Dockerfile)
[![Platforms: Telegram · Bale](https://img.shields.io/badge/platforms-Telegram_%C2%B7_Bale-26A5E4?style=flat-square&logo=telegram&logoColor=white)](./bot)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen?style=flat-square)](./CONTRIBUTING.md)

**A Telegram + Bale AI assistant that keeps answering when a provider does not.**
Automatic Groq ⇄ Gemini failover · voice, image, PDF and link understanding · student toolbox

**[🇮🇷 فارسی (Persian)](./README.fa.md)** · **[Architecture notes](./docs/architecture.md)**

</div>

---

## Overview

A cross-platform **Telegram + Bale** AI assistant that keeps answering when a provider does not: automatic **Groq ⇄ Gemini failover**, voice / image / PDF / link understanding, and a student toolbox (debugging help, Wikipedia and ArXiv relay, quizzes).

It is designed as a **network-boundary gateway**: users on a restricted national network talk to a domestic messenger, and this server, running outside, talks to the international AI APIs and websites on their behalf.

The codebase is layered (`bot → core → services → utils`), every behaviour listed below is pinned by an offline regression test, and the whole suite of 2085 tests runs in a few seconds with no API keys.

## Features

- **One brain, two messengers.** Telegram (pyTelegramBotAPI) and Bale (hand-written polling client) share a
  single platform-agnostic pipeline, so a fix or feature lands on both at once.
- **Provider failover.** Groq rate-limit (429), timeout or empty answer → the same request is replayed on
  Gemini (and vice versa), with a short note appended to the answer.
- **Several API keys per provider.** `GROQ_API_KEYS`, `GEMINI_API_KEYS` and `TAVILY_API_KEYS` take comma-separated
  keys; requests rotate round-robin, and a key that is rate limited, times out or fails is skipped for a while.
  One key behaves exactly as before.
- **Per-user rate limiting.** Each user gets 20 slots per 60 seconds (`RATE_LIMIT_MAX`,
  `RATE_LIMIT_WINDOW_SECONDS`; `0` turns it off), counted separately on Telegram and Bale. A normal request takes one
  slot; a request made in long mode takes `LONG_MODE_COST` (3). Over the limit, the user gets one short notice with the
  seconds to wait; commands that cost no quota are never counted. Ids in `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` /
  `RATE_LIMIT_EXEMPT_BALE_IDS` skip the limiter (and only the limiter). Admins skip every usage limit (see below).
- **Cost guards for long outputs.** Every Gemini call has an output-token cap per mode (exam, normal, long, and one for
  images and PDFs), as Groq already had, and long mode costs more of the rate limit. An answer that stops at a cap is
  delivered as the partial text it is, never treated as an empty failure.
- **Operator admin panel.** A private, plain-text `/admin` command for the ids in `ADMIN_TELEGRAM_IDS` and
  `ADMIN_BALE_IDS` (off while both are empty): live counters, API-key status with a one-request-per-key test, top users,
  runtime switches for the search planner and the rate limit, temporary bans and a redacted error log. It changes things
  in memory only and never shows a key, a token or a message text. See [Admin panel](#admin-panel).
- **Multimodal input.** Voice notes (Whisper, Gemini as backup), images and PDFs (Gemini), links (Tavily Extract), and text, code, `.docx` and `.zip` documents (read inside the bot, so Groq can answer them too).
- **Smart web search.** A tiny planner call (fast Groq model, Gemini as backup) decides whether a message needs fresh
  web data and writes the search query from the last few messages, so a follow-up like "and the euro?" works. It serves
  every engine, identical queries are cached for 10 minutes, and an answer that used the web ends with up to three
  source links under «منابع:», with their dates when known. News, "latest" and "recent" questions are limited by date
  in code (searched again without the limit, and saying so, when that finds nothing), and technical or world topics
  are searched in English. If the planner fails, the old keyword heuristic takes over.
- **Message-safe output.** Code-fence-aware chunking, HTML escaping with plain-text fallback.
- **Privacy-first defaults.** Conversation memory is **off** until the user opts in; secrets are redacted from every log line.
- **Tested without the network.** 2085 unit tests run in a few seconds, with no API keys.

### Capabilities

| Capability | Telegram | Bale | Engine |
|---|:---:|:---:|---|
| Text chat with model switching (`/fast` `/smart` `/gemini`) | ✅ | ✅ | Groq (Qwen / GPT-OSS-120B) · Gemini |
| Automatic provider failover | ✅ | ✅ | `services/ai_router.py` |
| Voice → text → answer | ✅ | ✅ | Whisper via Groq, Gemini as backup |
| Image understanding | ✅ | ✅ | Gemini |
| PDF reading, summaries, exercise solving | ✅ | ✅ | Gemini (native `application/pdf`) |
| Text, code, `.docx`, `.zip` documents | ✅ | ✅ | Any provider (text is extracted in the bot; limits in `config.py`) |
| Reply to a message, photo, file or voice note with a question about it | ✅ | ✅ | the same engines as for what was replied to |
| Link summarisation (send a URL) | ✅ | ✅ | Tavily Extract + LLM |
| Live web context for fresh questions, with source links | ✅ | ✅ | Search planner (fast Groq model) → Tavily Search → Google News RSS fallback |
| `/read` (page text proxy), `/wiki`, `/arxiv`, `/arxiv_full` | ✅ | ✅ | Tavily · MediaWiki API · ArXiv API |
| `/debug` (error → root cause → fixed code) | ✅ | ✅ | Dedicated prompt, long-output mode |
| `/quiz` multiple-choice trainer with adaptive difficulty | ✅ buttons or typing | ✅ typing | LLM with a strict JSON contract |
| Exam mode (single-line answer-sheet output) | ✅ | ✅ | Dedicated prompt + low temperature |
| Two-level inline menu (model, settings, tools, reminders, notes, expenses) | ✅ | ✅ | Both also get the "/" command list, set at start-up |
| Allow-list access control | ✅ | ✅ | `ALLOWED_USERS` |
| Per-user rate limit (sliding window, long mode weighted, exempt ids) | ✅ | ✅ | `core/ratelimit.py` |
| Output-token caps per mode on Groq and Gemini | ✅ | ✅ | `services/ai_router.py` |

## Quickstart

### Run locally

```bash
git clone https://github.com/mahdi-barzegar-nazari/resilient-ai-gateway.git
cd resilient-ai-gateway
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # fill in your keys; .env is git-ignored
set -a && source .env && set +a
python main.py
```

You need at least one bot token (`TELEGRAM_BOT_TOKEN` from @BotFather, or `BALE_BOT_TOKEN` from Bale's BotFather)
and at least one AI key (`GROQ_API_KEY` and/or `GEMINI_API_KEY`). Configure both AI keys to enable failover.
Each provider also accepts several keys (`GROQ_API_KEYS`, `GEMINI_API_KEYS`, `TAVILY_API_KEYS`); see the table below.

### Configuration

| Variable | Required | Purpose |
|---|:---:|---|
| `TELEGRAM_BOT_TOKEN` / `BALE_BOT_TOKEN` | one of them | Bot credentials. With only one set, only that platform runs. |
| `GROQ_API_KEY` | one of the AI keys | Text models and Whisper (voice notes fall back to Gemini) |
| `GEMINI_API_KEY` | one of the AI keys | Fallback text, **images, PDFs** |
| `TAVILY_API_KEY` | optional | Web search, link summaries, `/read` |
| `FALLBACK_API_KEY` `FALLBACK_API_KEYS` | optional | A third, last-resort text provider, used only when Groq and Gemini both fail. Any OpenAI-compatible API; by default OpenRouter (free models: about 50 requests a day). `FALLBACK_BASE_URL` (https), `MODEL_FALLBACK` (`openrouter/free`), `FALLBACK_LABEL`, `FALLBACK_MAX_TOKENS` (1500) and `FALLBACK_TIMEOUT_SECONDS` (45) tune it. |
| `GROQ_API_KEYS` `GEMINI_API_KEYS` `TAVILY_API_KEYS` | optional | Extra keys, comma-separated, merged with the singular variables above (spaces and empty items are ignored, duplicates removed). With two or more keys per provider, requests rotate round-robin. |
| `KEY_MAX_ATTEMPTS` `KEY_RETRY_BUDGET_SECONDS` | optional | Rotation bounds: keys tried per request (default 3) and the time after which no further key is tried (default 90 s) |
| `KEY_COOLDOWN_RATE_LIMIT` `KEY_COOLDOWN_RATE_LIMIT_MAX` `KEY_COOLDOWN_TRANSIENT` `KEY_COOLDOWN_AUTH` | optional | Seconds a key is skipped after: a 429 without `Retry-After` (60), the cap for `Retry-After` (300), a timeout, connection error or 5xx (15), a 401/403 (3600) |
| `SEARCH_PLANNER_ENABLED` `SEARCH_PLANNER_TIMEOUT_SECONDS` `SEARCH_CACHE_TTL_SECONDS` | optional | Smart web search. The planner is on by default (`false` = keyword heuristic only); one planner call may take 4 s at most (minimum 0.5); identical search queries are reused for 600 s (`0` turns the cache off) |
| `ALLOWED_USERS` | recommended | Numeric ids separated by commas (spaces and `;` work too; a Bale group id is negative); unset or empty = open to everyone. If it is set but holds **no** valid id (a typo, an `@name`), the bot is **locked** (only admins get in) and the start-up log says so, instead of silently opening to everybody. An entry that is not a number is ignored and counted in the log. |
| `ADMIN_TELEGRAM_IDS` `ADMIN_BALE_IDS` | optional | Comma-separated numeric ids allowed to use the private `/admin` panel. The two platforms have separate id spaces. Both empty = panel disabled for everyone. See [Admin panel](#admin-panel). |
| `GET_MAX_BYTES` `GET_TIMEOUT_SECONDS` | optional | `/get`: largest file (20971520) and longest download in seconds (120) |
| `RATE_LIMIT_MAX` `RATE_LIMIT_WINDOW_SECONDS` | optional | Per-user rate limit: AI-consuming requests allowed per window, counted separately for each platform (defaults: 20 per 60 s). `RATE_LIMIT_MAX=0` turns it off. |
| `LONG_MODE_COST` | optional | Slots of the rate-limit window that one request made in long mode uses instead of one (default 3, at least 1, never more than `RATE_LIMIT_MAX`, so long mode always stays possible). `1` = no weighting. Exam mode and every command still cost one slot. Also changeable at runtime with `/admin long`. |
| `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` `RATE_LIMIT_EXEMPT_BALE_IDS` | optional | Comma-separated numeric ids that skip the rate limiter and nothing else: the allow-list and the ban list still apply, their usage is still counted for the admin panel, and the output caps still apply. Ids in `ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS` are always exempt as well, and admins are exempt from the other usage limits too (the next row). |
| `ADMIN_WARN_REQUESTS` `ADMIN_WARN_WINDOW_HOURS` `ADMIN_WARN_FILES` | optional | Admins have no usage limits: no rate limit, no daily bridge file quota, no reminder caps, no `/tr` and `/say` text caps, no voice-length cap and no size cap for text, code, `.docx` and `.zip` files. The only brake is one heads-up message, never blocking, after `ADMIN_WARN_REQUESTS` AI requests (default 300) within `ADMIN_WARN_WINDOW_HOURS` hours (1), or `ADMIN_WARN_FILES` bridge files (500) within a day; `0` turns a notice off. Limits that a platform, a model or security enforce stay for everyone: the 20 MB Bot API download, the PDF size Gemini accepts inline, the output-token caps, the zip-bomb guards, the text handed to the model. |
| `MAX_FILE_BYTES` `FILE_TEXT_MAX_CHARS` `ZIP_MAX_MEMBERS` `ZIP_MAX_MEMBER_BYTES` `ZIP_MAX_TOTAL_BYTES` | optional | Limits for text, code, `.docx` and `.zip` documents: download size (default 5 MB), characters handed to the model (20000), and for zips the number of files looked at (40), the uncompressed size of one member (1 MB) and of all members together (5 MB). |
| `SUPABASE_URL` `SUPABASE_KEY` | optional | Keep `/remind` reminders across restarts: the project URL (https) and the **secret** key of a free Supabase project. Without both they are kept in memory only. Setup in [docs/reminders.md](docs/reminders.md). The same project can also keep each chat's settings across restarts: [docs/settings.md](docs/settings.md). |
| `NOTE_MAX_CHARS` `NOTE_MAX_PER_CHAT` `NOTE_LIST_ITEMS` | optional | Notes: longest note (2000 characters), notes one chat may keep (500), notes shown by one `/notes` (15). Admins have no caps. |
| `EXPENSE_CURRENCY` `EXPENSE_MAX_PER_CHAT` `EXPENSE_REPORT_ROWS` | optional | Expenses: the word shown after amounts (`تومان`), rows one chat may keep (20000, admins no cap) and rows one report reads (5000) |
| `REVIEW_DEFAULT_COUNT` `REVIEW_MAX_COUNT` | optional | `/review`: random notes shown by default (3) and at most (8) |
| `REMINDER_MAX_REPEATING` `REMINDER_MIN_REPEAT_MINUTES` | optional | Repeating reminders (`/remind هر روز 8:00 text`): at most this many per chat (5, `0` = off) and the shortest interval in minutes (15) |
| `REMINDER_TZ` `REMINDER_MAX_PENDING` `REMINDER_MAX_DAYS` `REMINDER_MAX_CHARS` `REMINDER_CHECK_SECONDS` `REMINDER_KEEPALIVE_HOURS` | optional | Reminder time zone (`Asia/Tehran`), waiting reminders per chat (20), days ahead (366), text length (500), delivery check interval (20 s) and the Supabase keep-alive read interval (12 h, `0` = off) |
| `TRANSLATE_MAX_CHARS` | optional | Longest text `/tr` accepts (default 8000). |
| `MODEL_TTS` `TTS_VOICE` `TTS_MAX_CHARS` `TTS_TIMEOUT_MS` | optional | `/say` text to speech: Gemini TTS model (default `gemini-3.8-flash-tts`), voice name (`Kore`), longest text read aloud (1500 characters, the rest is cut at a sentence end) and the request timeout (90000 ms). Needs a Gemini key. |
| `LONG_MODE_MAX_TOKENS` | optional | Groq output cap in long mode (default 4096, at least 256). Also changeable at runtime with `/admin long`. |
| `GEMINI_EXAM_MAX_TOKENS` `GEMINI_NORMAL_MAX_TOKENS` `GEMINI_LONG_MAX_TOKENS` `GEMINI_MEDIA_MAX_TOKENS` | optional | Gemini output caps for exam, normal and long mode and for images and PDFs (defaults 4096, 8192, 16384 and 12288; at least 256 each; a media call uses the larger of its mode's cap and the media cap). Gemini counts its thinking tokens against the cap, so keep them generous. |
| `MODEL_FAST` `MODEL_SMART` `MODEL_GEMINI` `MODEL_WHISPER` | optional | Override the default model names |
| `WHISPER_LANGUAGE` | optional | Default `fa`; empty string = auto-detect |
| `PORT` | optional | Health-check server port (default 8080) |

### Deploy

**Watchdog (optional):** GitHub Actions redeploys the bot if it stays down: [docs/watchdog.md](docs/watchdog.md).

- **Render:** the included `render.yaml` is a Blueprint (free web service, `/healthz` health check). Add the secrets in the dashboard.
  Free instances sleep when idle; ping `/` from an uptime monitor to keep the bot responsive.
- **Docker:** `docker build -t resilient-ai-gateway . && docker run --env-file .env -p 8080:8080 resilient-ai-gateway`

### Develop and test

```bash
python -m unittest discover -s tests -t . -v      # pytest works too
```

The suite needs **no network and no API keys**. Provider SDKs are replaced by stubs only when they are not
installed (see `tests/stubs.py`), and every network-facing method of a stub raises, so a test that forgets to
mock a call fails loudly instead of hanging. CI runs the suite on Python 3.11 – 3.12.

## Architecture

```text
.
├── main.py                    # entry point: threads + wiring
├── config.py                  # environment, model names, limits
├── bot/
│   ├── telegram_handler.py    # TelegramApp: handlers, rendering
│   ├── menu.py       # Button menu shared by Telegram and Bale: pages, keyboards, tool prompts
│   ├── bale_handler.py        # BaleApp: polling client, media, routing
│   ├── messages.py            # user-facing texts
│   └── bridge_commands.py     # bridge commands shared by both messengers
├── core/
│   ├── session.py             # Session + SessionStore (per platform and chat)
│   ├── pipeline.py            # run_chat: links → router → memory
│   ├── reply_context.py       # a replied-to message as context
│   ├── ratelimit.py           # per-user rate limit (sliding window, long mode weighted, exempt ids)
│   ├── admin.py               # /admin panel: access check, commands, runtime settings (shared by both messengers)
│   ├── stats.py               # in-memory counters, per-user usage, error log (bounded, thread-safe)
│   ├── bans.py                # temporary in-memory bans set from the admin panel
│   ├── prompts.py             # system prompts, failover notes
│   ├── errors.py
│   ├── bridge.py              # Telegram ⇄ Bale bridge
│   ├── chat_settings.py       # per-chat settings kept in Supabase
│   ├── notes.py               # /note, /notes
│   ├── reminders.py           # /remind and the delivery loop
│   ├── review.py              # /review
│   ├── today.py               # /today
│   ├── daily_nudge.py         # the daily reminder behind /today and /review
│   ├── expenses.py            # /spent, /report
│   ├── export.py              # /export backup zip
│   ├── download.py            # /get (admins)
│   ├── pdf.py                 # /pdf (admins)
│   ├── selfcheck.py           # /admin selfcheck
│   └── usage_watch.py         # heavy-use notice for admins
├── services/
│   ├── ai_router.py           # Groq ⇄ Gemini routing and failover
│   ├── search_planner.py      # LLM search planner: needs the web? which query?
│   ├── clients.py             # SDK clients (incl. long-timeout PDF client)
│   ├── key_pool.py            # API-key rotation: round-robin, cooldowns
│   ├── key_check.py           # one tiny request per key, for /admin keys test
│   ├── truncation.py          # did a provider stop at its output cap? (shared by the router and the key pool)
│   ├── web_service.py         # search, result cache, sources, link extraction, /read
│   ├── audio_service.py       # speech to text: Whisper, Gemini backup
│   ├── media_service.py       # image and PDF prompts/metadata
│   ├── knowledge_service.py   # Wikipedia and ArXiv
│   ├── quiz_service.py        # JSON-contract quiz engine
│   ├── tools.py               # /debug and the tool registry
│   ├── health_server.py       # tiny Flask health endpoint
│   ├── freshness.py           # date limits for news and latest questions
│   ├── file_service.py        # text, code, .docx and .zip files
│   ├── fetch_service.py       # safe download of a link
│   ├── link_finder.py         # download links of a page
│   ├── pdf_service.py         # PDFs of text and pictures
│   ├── tts_service.py         # text to speech
│   ├── reminder_time.py       # reading reminder times
│   ├── paging.py              # Supabase reads past 1000 rows
│   ├── note_store.py          # notes storage
│   ├── reminder_store.py      # reminders storage
│   ├── expense_store.py       # expenses storage
│   ├── bridge_store.py        # bridge links storage
│   └── settings_store.py      # settings storage
├── utils/
│   ├── formatters.py          # chunking, HTML conversion, truncation
│   ├── security.py            # allow-list, secret redaction
│   ├── log.py                 # redacting log formatter
│   ├── limits.py              # the admin's no-limit switch
│   ├── lanes.py               # ordered worker lanes
│   └── rtl.py                 # Persian layout for PDFs
├── scripts/                   # watchdog (runs on GitHub, not in the bot)
├── tests/                     # 2085 offline unit tests
├── assets/fonts/              # DejaVu Sans, for /pdf
├── docs/                      # architecture and feature notes, banner
├── Dockerfile · render.yaml · .env.example
├── .github/                   # CI workflow, Dependabot
└── README.md · README.fa.md · CHANGELOG.md · CONTRIBUTING.md · SECURITY.md · LICENSE
```

```mermaid
flowchart TD
    TGU["Telegram user"] -->|"update (long polling)"| TG["TelegramApp"]
    BLU["Bale user"] -->|"getUpdates (own polling loop)"| BL["BaleApp"]

    TG --> AUTH["Allow-list check"]
    BL --> AUTH
    AUTH --> LIMIT["Per-user rate limit<br/>(AI-consuming actions only; long mode costs more, exempt ids skip it)"]
    LIMIT --> ROUTE{"Message type"}

    ROUTE -->|"voice"| STT["audio_service<br/>Whisper via Groq, Gemini backup"]
    ROUTE -->|"image or PDF"| MEDIA["media_service<br/>multimodal input"]
    ROUTE -->|"command"| TOOLS["tools, quiz, settings"]
    ROUTE -->|"text"| PIPE["core.pipeline.run_chat"]
    STT --> PIPE
    MEDIA --> PIPE

    PIPE --> LINK{"Contains a link?"}
    LINK -->|"yes"| EXTRACT["web_service<br/>Tavily Extract, bounded"]
    LINK -->|"no"| ROUTER["ai_router.process_ai_query"]
    EXTRACT --> ROUTER
    TOOLS --> ROUTER

    ROUTER --> PLAN{"Fresh web data needed?<br/>search planner, keyword fallback"}
    PLAN -->|"yes: at most one search"| SEARCH["web_service<br/>cached Tavily search"]
    PLAN -->|"no"| PROMPT["prompt"]
    SEARCH -->|"+ live data and sources"| PROMPT
    PROMPT -->|"primary"| P1["Groq"]
    PROMPT -->|"primary or failover"| P2["Gemini"]
    P1 -. "429, timeout, empty" .-> P2
    P2 -. "error" .-> P1

    P1 --> OUT["formatters<br/>escape, sources, fence-aware chunking"]
    P2 --> OUT
    LIMIT -. "over the limit: one notice, then silence" .-> OUT
    OUT --> TG
    OUT --> BL
```

### Layers and the dependency rule

| Layer | Package | Responsibility |
|---|---|---|
| Adapters | `bot/` | Receive updates, enforce the allow-list and the ban list, apply the per-user rate limit, download media, render replies (HTML, chunks, keyboards). They hand `/admin` to `core.admin` and send what it returns. **No decision logic.** |
| Core | `core/` | `Session` state per `(platform, chat)`, the shared `run_chat` pipeline, the per-user rate limiter, the admin panel with its counters and bans, system prompts. |
| Services | `services/` | AI router, API-key rotation, web search & link extraction, audio, media prompts, Wikipedia/ArXiv, quiz, tools. **Never import adapters.** |
| Utils | `utils/` | Pure helpers: chunking, HTML conversion, redaction, authorization, logging. |
| Config | `config.py` | Environment variables, model names, limits. Read as `config.X` at call time so tests can override. |

Dependencies point one way: `bot → core → services → utils / config`. The only edge back is `services → core.prompts`, `core.errors` and `core.stats`, three leaf modules that import nothing above `utils` and `config`, so there are no import cycles.

### Life of a message

1. The adapter (`bot/`) receives the update. `/id` (everyone) and `/admin` (admins only) are answered first; every other message is checked against the **allow-list** and then the temporary **ban list**, where a banned user is dropped silently.
2. Each request that can spend provider quota (free text, voice, images, PDFs and every command that calls Groq, Gemini or Tavily) is counted against the user's **rate limit**. Over the limit, the user gets one short notice and the request stops there: nothing is downloaded and no provider is called. A request made in long mode takes `LONG_MODE_COST` slots instead of one, and exempt ids skip the limiter (the allow-list and the ban list were applied before it).
3. Voice is transcribed, images and PDFs become multimodal input, and commands go to the tools.
4. `core.pipeline.run_chat` extracts and summarises links (not in exam mode, not for media).
5. `ai_router` asks the search planner whether the message needs fresh web data (never in exam mode, for link summaries, images or PDFs). If it does, one cached search is made and its results join the prompt.
6. The router sends that prompt to the selected provider and replays it, web data included, on the other one on failure. Every provider call carries an output-token cap for its mode; an answer that stops at the cap is returned as the partial text it is.
7. When web results were used, up to three source links are appended under the answer (never in exam mode, never stored in memory).
8. The output is escaped, split on line boundaries without breaking code fences, and sent.

The sequence diagram of a failover, the threading model, and how to extend the project are in [`docs/architecture.md`](./docs/architecture.md).

## Engineering Challenges Solved

Each item names where it lives and which tests pin the behaviour.

**1. Provider outages must not look like outages.**
`process_ai_query` tries the user's chosen provider first and replays the identical request on the other
one on any failure, including *empty* answers. The Groq client is created with `max_retries=0` whenever a
Gemini key exists, so failover is immediate instead of waiting out SDK back-off. In exam mode the
"answered by the other provider" note is suppressed, because the answer-sheet line must stay machine-readable.
Live web context reaches whichever provider answers: it is fetched once, before the first call, and replayed unchanged on failover. If both providers fail, the error names both causes.
→ `services/ai_router.py` · `tests/test_ai_router.py`

**2. Splitting long answers without breaking code blocks.**
Telegram and Bale cap messages at 4096 characters. `split_message` breaks on line boundaries while tracking
whether it is inside a ```` ``` ```` fence: a chunk that ends inside a block gets a closing fence and the next
chunk re-opens it, so syntax highlighting survives. Over-long single lines are hard-wrapped.
→ `utils/formatters.py` · `tests/test_formatters.py`

**3. Model output must never crash the message parser.**
Output is HTML-escaped *before* the light Markdown → Telegram-HTML conversion, and code spans are stashed
first so `**kwargs` inside code is not turned into bold. If Telegram still rejects a chunk, it is re-sent as
plain text instead of being lost. The inline keyboard is attached to the last chunk only.
→ `utils/formatters.py`, `bot/telegram_handler.py::reply`

**4. Secrets never reach logs or chat.**
File-download URLs embed the bot token, so ordinary exception messages leak it. Every user-visible error goes
through `redact_secrets`, and the log formatter scrubs the *final* line — tracebacks included.
→ `utils/security.py`, `utils/log.py` · `tests/test_security.py`

**5. A 3-second voice note was rejected as "longer than 5 minutes".**
Bale reports media duration in **milliseconds**, Telegram in seconds; comparing `3000` with a limit of `300`
rejected short messages. The adapter now normalises units (`bale_voice_seconds`), and a regression test pins
the boundary (exactly 5 minutes accepted, one millisecond more rejected).
→ `bot/bale_handler.py` · `tests/test_bale_handler.py::VoiceDurationTests`

**6. Link summaries with a bounded token budget and no prompt injection.**
A URL in a message is fetched through Tavily Extract; markdown noise and bare URLs are stripped and the text
is capped at `LINK_MAX_CHARS` (split across at most two links), cutting on sentence boundaries. The prompt
states that page content is *data, not instructions*. Long pasted text that merely contains a link is not
mistaken for a link request, and memory stores a short note instead of the page.
→ `services/web_service.py::prepare_link_prompt` · `tests/test_web_service.py`

**7. One pipeline, two platforms, isolated state.**
A `Session` dataclass per `(platform, chat_id)` replaces a dozen parallel dictionaries, so the same numeric
chat id on Telegram and Bale can never collide. `core.pipeline.run_chat` owns link handling, routing and the
memory rule ("remember only when memory is on and exam mode is off"), and passes the router a *copy* of the history.
→ `core/session.py`, `core/pipeline.py`

**8. An LLM quiz you can trust (JSON contract).**
The model must return a strict JSON object. The reply is stripped of `<think>` blocks and code fences, validated
(four options, answer in A–D, explanation present) and retried once. Every question has an id, so a stale inline
button of an earlier question can never be graded against a newer one, and grading consumes the question atomically
under a lock, so double taps are not scored twice. Difficulty adapts to the running score; recent questions are
passed back to avoid repeats.
→ `services/quiz_service.py` · `tests/test_quiz_and_tools.py`

**9. PDFs are heavy.**
Gemini receives the file inline as `application/pdf` through a dedicated client with a longer timeout (180 s vs 60 s).
The size cap (15 MB) accounts for the ~33 % base64 overhead, is checked before *and* after download, and is
enforced for ArXiv papers as well.
→ `services/clients.py`, `services/media_service.py`

**10. A polling loop that survives bad days.**
Bale has no official SDK, so `BaleApp.run` implements long polling by hand: the offset advances *before* an
update is handled (a poisoned update is skipped, not retried forever), one failing update never blocks the rest,
errors (no network or an error answer) back off from 2 s up to 30 s and are logged when they start or change, not on every retry.
→ `bot/bale_handler.py::poll_once/run` · `tests/test_bale_handler.py::PollingTests`

**11. Access control everywhere.**
The allow-list covers commands, free text, inline-keyboard presses, voice, photos and documents — nothing is
downloaded for an unauthorised user. An unauthorised Bale user is shown their numeric id so the owner knows
what to put in `ALLOWED_USERS`.

**12. Several API keys per provider, rotated without waiting.**
With two or more keys, `services/key_pool.py` hands them out round-robin and retries the *same* request on the
next key after a 429/quota (a capped `Retry-After` is honoured), timeout, connection error, 5xx or empty answer.
A 401/403 benches the key for an hour; a 400-class request error is never replayed, because another key cannot
fix it. Each key is tried at most once per request, attempts are capped by `KEY_MAX_ATTEMPTS` and a time budget,
and SDK-level retries are switched off, so the worst case stays bounded. When every key is cooling down the call
fails immediately, so the Groq ⇄ Gemini failover (challenge 1) takes over without any waiting. A single key
bypasses the pool and behaves exactly as before. Keys appear in logs only as provider and position, and every
key of every list is redacted.
→ `services/key_pool.py`, `services/clients.py` · `tests/test_key_pool.py`, `tests/test_key_rotation.py`

**13. Per-user rate limiting that both messengers share.**
`core/ratelimit.py` keeps a sliding-window log per `(platform, user id)`: 20 slots per 60 s by default, one lock,
an injectable clock, and only *accepted* requests recorded, so spamming never extends a block. The adapters call it
right after the allow-list and before any download or provider call, and only for actions that can spend quota:
free text, voice, photos, PDFs and the commands that call Groq, Gemini or Tavily. `/start`, the panel, settings,
`/clear`, quiz grading, `/quiz_stop`, `/wiki` and `/arxiv` are free. An over-limit user gets one Persian notice per
window with the seconds to wait, then silence. Entries are swept out once their window and notice cooldown are over,
so memory follows the users active in the last minute, not everyone ever seen.
A request made in long mode is *weighted*: it takes `LONG_MODE_COST` slots (3 by default, clamped to `RATE_LIMIT_MAX` so
long mode never becomes impossible) and stores that many timestamps, so expiry, the usage count and `retry_after` stay
exact without special cases. Exam mode and commands still take one slot. Exempt ids (`RATE_LIMIT_EXEMPT_*_IDS`) and admins
skip only this limiter; their requests are still counted for the admin panel.
→ `core/ratelimit.py`, `bot/telegram_handler.py` and `bot/bale_handler.py` (`_within_limit`) · `tests/test_ratelimit.py`, `tests/test_ratelimit_adapters.py`, `tests/test_long_cost.py`, `tests/test_rate_limit_exempt.py`

**14. Web search that decides for itself.**
A keyword list cannot tell "قیمت دلار" from "explain price theory", knows nothing about follow-ups, and used to run on
the Gemini path only. `services/search_planner.py` now makes one tiny call (fast Groq model, Gemini if Groq is missing
or fails; temperature 0, 4 s timeout, strict JSON `{"search": bool, "query": str}`) that sees the last few messages
of history, so "and the euro?" becomes a complete query. The reply is parsed defensively (code fences and `<think>`
blocks stripped, types validated), and any failure, timeout or invalid JSON falls back to the old keyword heuristic, so
the planner can never block an answer. Greetings, very short messages and explicit "search ..." phrases skip the call.
The search runs at most once per message, before the first provider is called, so Groq-first, Gemini-first and failover
all see the same web data; identical queries come from a bounded, thread-safe TTL cache (10 minutes, injectable clock).
An answer that used web data gets up to three plain-text source links under «منابع:», rendered identically on Telegram
(HTML) and Bale, never stored in memory and never shown in exam mode. The planner uses the normal key rotation and is
not counted as an extra request by the rate limiter.
→ `services/search_planner.py`, `services/web_service.py`, `services/ai_router.py`, `core/pipeline.py` · `tests/test_search_planner.py`, `tests/test_smart_search.py`

**15. Cost guards for long outputs.**
In long mode a user could ask for very large answers again and again: Groq had an output cap, Gemini had none, and the rate
limiter counted every request as one slot whatever its size. Now every Gemini call sends `max_output_tokens` for its mode
(defaults: exam 4096, normal 8192, long 16384, and at least 12288 for images and PDFs; each has an environment override),
and a request made in long mode takes `LONG_MODE_COST` slots of the rate-limit window (challenge 13).
Reasoning models count their thinking tokens against the cap. The default `gemini-3.5-flash-lite` thinks only a little by
default, but `MODEL_GEMINI` can name a model that thinks much more, so the defaults are generous: a cap that is too low
would be used up before the first word of the answer and look like an empty failure. An answer that stops at a cap
(`finish_reason` `length` on Groq, `MAX_TOKENS` on Gemini) is returned as the partial text it is, with no failover and no
note. Only a cap that was used up before any visible text is a failure; it gets its own clear error, the provider
failover takes over, and the key pool does not rotate keys on it because every other key would hit the same cap.
→ `services/ai_router.py`, `services/truncation.py`, `services/clients.py`, `config.py` · `tests/test_output_caps.py`

## Commands

| Command | What it does |
|---|---|
| `/start`, `/menu` (`/panel`) | Short welcome + two-level button menu: model, settings, tools, reminders, notes, expenses, help |
| `/fast` `/smart` `/gemini` | Choose the engine |
| `/memory_on` `/memory_off` `/clear` | Conversation memory (off by default) |
| `/exam_on` `/exam_off` | Single-line "answer sheet" output for language tests |
| `/long_on` `/long_off` | Long, complete output (full code files); each request in this mode costs `LONG_MODE_COST` rate-limit slots |
| `/tag_on` `/tag_off` | Optional last line naming the model that answered (e.g. `🧠 Gemini`); a fixed string, no extra tokens |
| `/debug <error or code>` | Root cause → step-by-step fix → corrected code → prevention |
| `/tr [language] <text>` | Translation only, no commentary. Without a language: Arabic-script text → English, anything else → Persian. `/tr de <text>` picks the target (en, fa, ar, tr, az, de, fr, es, it, pt, ru, uk, pl, nl, zh, ja, ko, hi, ur; English or Persian names work too). Max `TRANSLATE_MAX_CHARS` (8000) characters |
| `/bridge` `/link <code>` `/unlink` `/bridge_on` `/bridge_off` `/send` | Telegram ⇄ Bale bridge: link the two bots once with a one-time code, then send text, photos, videos, voice and files (up to 20 MB) from one app to the other. `/send` passes one text, link or replied-to message without the mode. Needs both bots; links survive restarts only with Supabase. See [docs/bridge.md](docs/bridge.md) |
| `/remind <when> <text>` `/reminders` `/remind_del <id\|all>` | Reminders: `/remind 30m call Ali`, `/remind 18:30 meeting`, `/remind فردا 9:00 text`, `/remind هر روز 8:00 text` (repeating), `/remind 1405/10/05 18:30 text`. Needs no AI. Survives restarts only with Supabase, see [docs/reminders.md](docs/reminders.md) |
| `/note <text>` `/notes [words\|id]` `/note_del <id\|all>` | Personal notes: save, list the latest, search by words, show one in full, delete. Needs no AI. Survives restarts only with Supabase, see [docs/notes.md](docs/notes.md) |
| `/review [n]` `/review_daily <HH:MM\|off>` | Go over a few random notes; a daily reminder to do it (an ordinary repeating reminder with a `/review` line). Needs no AI. See [docs/notes.md](docs/notes.md) |
| `/today` `/today_daily <HH:MM\|off>` | The day's page (date, reminders due today, one random note) and a daily morning prompt for it. Needs no AI. See [docs/notes.md](docs/notes.md) |
| `/spent <amount> [category] [note]` `/report [today\|week\|1405/09]` `/spent_del <id\|last\|all>` | Expense book: `/spent 45k food lunch`, a monthly report by category, delete. Needs no AI. Survives restarts only with Supabase, see [docs/expenses.md](docs/expenses.md) |
| `/export` | One zip backup of this chat's notes, expenses and reminders, sent as a file. No import. Needs no AI. See [docs/export.md](docs/export.md) |
| `/get <link>` | Admins only, private chat: the server fetches the link and sends it as a file (a web page as text, an arXiv abstract as its PDF). A page with download links, or a GitHub repository or release, gives a numbered list with buttons (`/get 2` also picks). Or Reply to a message with a link. Up to 20 MB (`GET_MAX_BYTES`, `GET_TIMEOUT_SECONDS`). Public http(s) addresses only. Needs `ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS`; not in the public help |
| `/pdf <text or link>` | Admins only, private chat: a PDF of the text, or of the web page. Also as a reply to a message, photo, text file or `.docx` (text only), or as the caption of a photo or file. |
| `/pdf` | Admins only, not a reply: a PDF of the whole last answer. |
| `/pdf start` | Admins only: the pictures sent next become one PDF, a page each (up to 30), made with the button or `/pdf done`; `/pdf cancel` drops them. |
| `/say [text]` | Reads the text aloud as a voice message (a bare `/say` reads the last answer). Code, links and emoji are skipped; at most `TTS_MAX_CHARS` (1500) characters. Needs a Gemini key; sent as an OGG/Opus voice message when ffmpeg is available, else as a WAV file |
| `/voice_on` `/voice_off` | Every answer also arrives as a voice message (same as `/say`; default off). The text is sent first; if the voice fails nothing else changes |
| `/read <url>` | Cleaned full text of a page (text proxy for blocked sites) |
| `/wiki <topic>` | Full Wikipedia article text (Persian or English) |
| `/arxiv <query or id>` | Search papers, or show an abstract |
| `/arxiv_full <id>` | Persian structured summary of the whole paper (Gemini reads the PDF) |
| `/quiz [topic]`, `/quiz_stop` | Multiple-choice trainer and final score |
| send a **URL** | Analytical summary of the page |
| send a **PDF** (caption = instruction) | Summary, key points or solved exercises |
| send a **voice note / photo** | Transcribed and answered / analysed |
| `/web <query>`, `/testweb` | Telegram only: force a live web answer / inspect raw search output |
| `/id` | Your own numeric id, for `ALLOWED_USERS` or the admin lists. Open to everyone, free, never counted |

Free-text questions search the web by themselves when they need fresh data; `/web` always does: Gemini answers, and Groq or the third provider take over when it fails. Free text, voice notes, images, PDFs and every command that calls Groq, Gemini or Tavily count towards the per-user rate limit. `/start`, `/panel`, the settings commands, `/clear`, quiz answers, `/quiz_stop`, `/wiki` and `/arxiv` do not. A request made while long mode is on takes `LONG_MODE_COST` slots instead of one; exam mode and the commands above take one (`/debug` always answers at long length but is charged one slot, see the roadmap).

### Admin panel

A small operator panel for whoever runs the bot. It is written once, in `core/admin.py`, and driven by plain-text commands, so Telegram and Bale behave identically; replies are Persian plain text. It is deliberately **not** listed in `/help`, the welcome text, the button panel or the table above.

**Who can use it.** Put numeric user ids in `ADMIN_TELEGRAM_IDS` and `ADMIN_BALE_IDS` (comma-separated; the two platforms have separate id spaces, and the public `/id` command shows anyone their own id). With both empty the panel is off for everyone. `/admin` is answered only in a **private chat** and only for an admin id of that platform. For anyone else it is silently ignored: no reply, nothing forwarded to the AI, nothing counted as a request. Admins do not have to be in `ALLOWED_USERS`, and admin commands are exempt from the rate limiter and the ban list. Admin ids also skip the rate limiter in their normal chats, like the ids in `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` / `RATE_LIMIT_EXEMPT_BALE_IDS`, but the allow-list and the ban list still apply there.

| Command | What it shows or does |
|---|---|
| `/admin` | Overview (uptime, running platforms, headline numbers) and the command list |
| `/admin stats` | Counters since the last restart: active chats and users per platform, AI requests, rate-limit blocks, failovers, searches, cache hits, search-planner decisions and fallbacks, errors |
| `/admin keys` | Per provider (Groq, Gemini, Tavily): total, available, cooling (seconds left and reason), rotations and failures. Keys appear by position only |
| `/admin selfcheck [full]` | Really tries each part once and answers with one ✅/⚠️/❌ report: both bot tokens (`getMe`, stray webhook), Supabase tables, the `repeat_rule` column and a write test, every API key and every model name (via the providers' free model lists), ffmpeg, time zone, background threads, memory, allow-list and admin ids, and the installed package versions. `full` also tests every API key and makes one real text-to-speech request (spends a little quota) |
| `/admin keys test [groq\|gemini\|tavily\|fallback]` | One tiny real request per key: OK, rate-limited or invalid, and the cooldown state is updated to match (this spends a little quota) |
| `/admin keys reset` | End every key cooldown |
| `/admin users [N]` | Top N users by request count (default 10, max 25) |
| `/admin user <tg\|bale> <id>` | Requests (total and slots used in the current window), blocks, last seen, whether the user is exempt from the rate limit, ban status, and that chat's model, memory and exam mode. Ids and counts only |
| `/admin settings` | Runtime values next to the environment defaults, and how many exempt ids are configured per platform (a count, never the ids) |
| `/admin search on\|off`, `/admin search clear` | Switch the search planner (`SEARCH_PLANNER_ENABLED`) / empty the search cache |
| `/admin limit <max> [window_seconds]` | Change `RATE_LIMIT_MAX` (0 to 1000, `0` = off) and `RATE_LIMIT_WINDOW_SECONDS` (1 to 86400) |
| `/admin long <max_tokens> [cost]` | Change `LONG_MODE_MAX_TOKENS` (256 to 65536, the Groq cap in long mode) and, optionally, `LONG_MODE_COST` (1 to 100 rate-limit slots per long-mode request) |
| `/admin reset` | Put every runtime setting back to its environment value |
| `/admin unlimit <tg\|bale> <id>` | Clear one user's rate-limit state |
| `/admin ban <tg\|bale> <id> [minutes]`, `/admin unban <tg\|bale> <id>`, `/admin bans` | Temporary ban (default 60, max 1440 minutes): the user's messages are dropped silently right after the allow-list and before the rate limiter. `bans` lists the active ones with minutes left |
| `/admin errors [N]` | The last N (default 10, max 20) errors and failovers: time, component, short redacted message. No user text |

**What it cannot do.** Every change is process-local and lost on restart, and every reply says so. Only five settings can be changed (a whitelist): `SEARCH_PLANNER_ENABLED`, `RATE_LIMIT_MAX`, `RATE_LIMIT_WINDOW_SECONDS`, `LONG_MODE_MAX_TOKENS` and `LONG_MODE_COST`. The Gemini caps and the exempt id lists are environment-only. The panel cannot show or change keys, tokens or the allow-list, cannot read any message text, cannot message users (no broadcast) and cannot ban permanently. Counters, per-user usage, bans and the error log are in memory and bounded (5000 users, 5000 chats, 100 errors, 1000 bans). Every admin action is logged with the admin's id, the action and its arguments, never a secret, and bad arguments get a short usage line. With a single key per provider there is nothing to rotate, so key cooldowns are informational. `/admin user` reads the settings of the private chat with that user. `keys test` takes a few seconds; on Bale it runs in the text lane, so only later text messages of that chat wait for it.

## Quality Gates

| Gate | Tool | Where it runs |
| :--- | :--- | :--- |
| 2085 offline unit tests, no network and no API keys | `unittest` (Python 3.11 to 3.12) | CI, local |
| Every module byte-compiles | `compileall` | CI |
| Lint for likely bugs: pycodestyle, Pyflakes and bugbear rules (`E`, `F`, `W`, `B`), no auto-formatting | [Ruff](https://docs.astral.sh/ruff/) (`ruff check .`) | CI (Python 3.12), local |
| Secret redaction in errors and logs | [`tests/test_security.py`](./tests/test_security.py) | CI |
| Dependency and base-image updates | Dependabot (pip, Docker, Actions) | Weekly |

Static type checking is not configured yet; see the roadmap.

## Trade-offs and Roadmap

- [ ] **Much state is in memory.** Conversation memory, quiz progress, rate-limit counters, and the admin panel's statistics, bans and runtime settings reset on restart (each chat's model and switches are kept when Supabase is configured). Next step: keep the rest behind the `SessionStore` interface.
- [ ] **Images and PDFs are Gemini-only**, so they have no failover. PDFs are uploaded inline (15 MB cap); the Files API would lift that.
- [ ] **Key cooldowns are in memory and per key, not per model.** They reset on restart, and a rate limit on one Groq model (or on Whisper) also rests the key for the others. Next step: track cooldowns per `(key, model)`, and share them between instances if the bot ever scales out.
- [ ] **Cost guards are coarse.** `/debug` always answers at long length but is charged one rate-limit slot (weighting it would change every existing `/debug` limit), the Gemini caps are environment-only (the panel changes the Groq long-mode cap), and an answer cut off at a cap carries no visible marker. Next step: charge `/debug` like long mode, expose the Gemini long cap in the panel, and mark a cut-off answer.
- [ ] **Static typing.** Add a static type checker to CI.

## Security

- Keep `.env` out of version control (it is in `.gitignore`); rotate any token that was ever committed.
- Set `ALLOWED_USERS` on any public deployment: every message costs provider quota. The per-user rate limit (on by default) caps how fast each user can spend it, but it does not replace the allow-list.
- The admin panel is off until you list admin ids, answers only those ids in a private chat, and is silent for everybody else. List only accounts you control. It never shows keys, tokens or message text; see [Admin panel](#admin-panel) and [`SECURITY.md`](./SECURITY.md).
- Exempt ids (`RATE_LIMIT_EXEMPT_*_IDS`) skip the rate limiter, so list only accounts you control. They are still bound by the allow-list, the ban list and the output-token caps, so every request they make has a bounded cost, but the number of requests is no longer limited.
- Page text fetched from links is treated as untrusted data in the prompt; it is still model input, so do not give this bot tools that can act on the outside world without further hardening.
- Report vulnerabilities privately, as described in [`SECURITY.md`](./SECURITY.md).

## Contributing

Bug reports and pull requests are welcome. Read [`CONTRIBUTING.md`](./CONTRIBUTING.md) for the setup, the testing rules, and the checklist.

## License

Released under the [MIT License](./LICENSE).

Maintained by [Mahdi Barzegar Nazari](https://github.com/mahdi-barzegar-nazari).
