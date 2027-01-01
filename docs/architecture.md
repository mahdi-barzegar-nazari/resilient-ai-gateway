# Architecture

How the gateway is built, why it is built that way, and where to change it. For installation and usage see the [README](../README.md).

## Design goals

1. **A provider outage must not look like an outage.** The same request is replayed on the other provider, transparently.
2. **One behaviour, two messengers.** Adapters stay thin; every decision lives in a shared pipeline.
3. **Safe by default.** Conversation memory is opt-in, access can be restricted to an allow-list, and secrets are scrubbed from errors and logs.
4. **Testable offline.** No test needs a network connection, an API key, or a real SDK.

## Layers and the dependency rule

| Layer | Package | Rule |
| :--- | :--- | :--- |
| Adapters | `bot/` | Talk to one messenger. Check the allow-list and the ban list, ask the rate limiter, download media, render replies, and hand `/admin` to `core.admin`. **No decision logic.** |
| Core | `core/` | `Session` state, the shared `run_chat` pipeline, the per-user rate limiter, and the admin panel with its counters (`stats.py`) and bans (`bans.py`). |
| Services | `services/` | Provider routing, API-key rotation, search planner, web, audio, media, knowledge, quiz, tools. **Never import `bot/`.** |
| Utils | `utils/` | Pure helpers with no knowledge of the layers above. |
| Config | `config.py` | Read as `config.NAME` at call time, never `from config import NAME`, so tests can patch a value. |

The direction is `bot → core → services → utils / config`. The only edge back is `services → core.prompts`, `core.errors` and `core.stats`, which are leaf modules (they import nothing above `utils` and `config`), so there are no import cycles. `core.admin` sits at the top of `core/` and may import `services` like any adapter-side code. Adding a third messenger therefore means writing one new adapter and touching nothing else.

## Process and thread model

`main.py` starts up to three loops in one process:

| Loop | Thread | Started when |
| :--- | :--- | :--- |
| Health server (Flask, `/` and `/healthz`) | daemon | always |
| Bale long polling (hand-written client) | daemon | `BALE_BOT_TOKEN` is set |
| Bale workers (`BALE_WORKERS`, 4) | pool | started as Bale updates arrive |
| Telegram long polling (pyTelegramBotAPI) | **main** | `TELEGRAM_BOT_TOKEN` is set |

**Bale lanes (`utils/lanes.py`).** The polling thread only sorts updates. Each chat has a lane for text, one for files and one for
slow buttons; jobs in a lane run in order, lanes run side by side. A chat in bridge mode uses one lane for everything. Switches
(`/exam_on`, `/clear`, `/bridge_off`, setting buttons) run at once on the polling thread, so what is sent after them sees them.
The offset is confirmed when an update is queued: a restart loses what was still waiting instead of running it twice.

If Telegram is not configured, Bale runs on the main thread instead. With neither token the process logs an error and exits with status 1. The health server exists because free hosting tiers expect a web service listening on `$PORT`.

## Request lifecycle

The flowchart in the [README](../README.md#architecture) shows the full routing. The core of it is `core.pipeline.run_chat(session, user_text, image=None, memory_text=None, is_file=False, quoted=None)`:

1. Unless the chat is in exam mode or the input is media, links in the text are fetched and turned into a bounded prompt (`prepare_link_prompt`). Live web search is then switched off, because the page text is already in the prompt.
2. `process_ai_query` routes the request (see below). Before the first provider is called it asks the search planner whether the message needs fresh web data and, if so, adds one cached search to the prompt (see *Smart web search*). The router hands the links of the results back through the `web_sources` list.
3. When web results were used, `run_chat` appends up to three source links under the answer, before the failover note. Exam mode never gets them.
4. The exchange is stored only when memory is on **and** exam mode is off. For links and media a short note is stored instead of the large prompt, and the stored answer never contains the source links.
5. The function never raises: any failure becomes readable, secret-free text.

**Replies** (`core/reply_context.py`): a free-text message sent as a reply carries the replied-to content. Quoted text, a caption or a voice transcript goes in `quoted`, wrapped as data around the question; a photo or document is read again with the question as its caption. The search planner sees the quote as the latest earlier message, but the quote never decides whether to search. A link is followed from a quote only when the quote is little more than that link. Commands, quiz letters, menu input and bridge mode ignore the reply.

## Provider routing and failover

```mermaid
sequenceDiagram
    participant U as User
    participant A as Adapter
    participant P as Pipeline
    participant R as AI Router
    participant W as Search planner + Tavily
    participant G as Groq
    participant M as Gemini

    U->>A: message
    A->>P: run_chat(session, text)
    P->>R: process_ai_query(...)
    R->>W: needs fresh data? one cached search at most
    W-->>R: web data + source links
    R->>G: chat completion with web data (no SDK retries)
    G--xR: 429 or timeout
    R->>M: same prompt, same web data (no second search)
    M-->>R: answer
    R-->>P: answer + failover note + source links
    P-->>A: reply text (answer, sources, note)
    A-->>U: HTML-safe, chunked message(s)
```

Routing rules, all in `services/ai_router.py`:

- **Images and PDFs always go to Gemini.** It is the only multimodal provider, so there is no failover path for them.
- **The user's selected model decides who is tried first.** `/gemini` (or a missing Groq key) means Gemini first; otherwise Groq first.
- **Any failure replays the same request on the other provider.** That includes HTTP 429, timeouts and *empty* answers. The reply gets a short note saying the other provider answered.
- **Exam mode suppresses the note**, because the answer-sheet line must stay machine-readable.
- **Live web context reaches whichever provider answers.** It is added to the prompt before the first provider is called, on the Groq-first and the Gemini-first path alike, and the same enriched prompt is replayed on failover, so a request makes at most one search. Exam mode, link-summary prompts, images and PDFs never search.
- **If both providers fail**, the raised error names both causes (secrets redacted).
- **Groq fails fast.** When a Gemini key exists the Groq client is built with `max_retries=0`, so failover does not wait for SDK back-off. PDFs use a separate Gemini client with a 180 s timeout instead of 60 s.
- **Every provider call has an output-token cap** per mode, and an answer cut off at the cap is returned as text (see *Output-token caps*).
- **Several keys per provider are handled below this layer** (see the section on key rotation). To the router a provider call still either succeeds or raises, so everything above is unchanged.

## Output-token caps

`/say` is not a `TOOLS` entry because its answer is a file, not text: both adapters call `services/tts_service.py` (`make_voice`: clean and cut the text, Gemini TTS through the audio-aware `clients.gemini_audio`, then OGG/Opus via ffmpeg when one can be found, else the WAV) and upload the result themselves (`sendVoice`, falling back to `sendDocument`). Providers: `ai_router.process_ai_query` builds one failover chain from the configured providers, in order: the user's chosen one, the other main one, then the optional third (`clients.fallback_chat`, an OpenAI-compatible HTTP API reached with `requests` and the same `KeyPool` rotation). The first success wins; a provider after the first adds its failover note; each hop is counted in the stats (`groq→gemini`, `gemini→fallback`). Images and PDFs stay Gemini-only.

Bridge: `services/bridge_store.py` (links in Supabase or memory), `core/bridge.py` (`BridgeService`: one-time codes, links, quotas; adapters register a delivery function per platform and `relay` passes an `Item` to the partner chat), `bot/bridge_commands.py` (texts shared by both adapters). `main.py` registers `send_bridge` of each adapter. See `docs/bridge.md`.

Selfcheck: `core/selfcheck.py` (`/admin selfcheck`): independent probes that return `Check(group, name, status, detail, hint)`, run in parallel with a deadline each, then `report()` sorts problems first. Probes use plain `requests` with their own headers and never touch the bot\'s state; only `full` calls `key_check.check_keys` and `tts_service.make_voice`.

Settings: `services/settings_store.py` (Supabase table `chat_settings` or memory), `core/chat_settings.py` (`ChatSettings`: bulk load at start, a cache, one background writer, newest write wins), `core/session.py` (`to_saved` / `apply_saved`, `on_change`, `history_epoch`). `SessionStore.get` applies the saved row when it creates a session. See `docs/settings.md`.

Notes: `services/note_store.py` (Supabase table `notes` over REST, or memory; every call takes `(platform, chat_id)` and the Supabase requests carry both as filters, so a chat can only touch its own rows), `core/notes.py` (`NoteService`: caps through `limits.cap`, client-side search over the newest 500 notes with folded text, the three commands; `PENDING_TOOLS` maps the menu's text-asking buttons to commands). Both adapters call `notes.run_command`; it never raises. See `docs/notes.md`.

Expenses: `services/expense_store.py` (Supabase table `expenses` over REST, or memory; every call takes `(platform, chat_id)` and the Supabase requests carry both as filters; a range is a half-open window `spent_on >= start and < end`), `core/expenses.py` (`parse_spent` reads the amount forms with `Decimal`, `parse_range` turns `today|week|<jalali month>` into a half-open Gregorian window, `ExpenseService` applies the per-chat cap through `limits.unlimited()` and takes its clock by injection, three commands; reports are summed in Python over at most `EXPENSE_REPORT_ROWS` rows). See `docs/expenses.md`.

Export: `core/export.py` (`/export` reads the three services for one `(platform, chat_id)`, builds the zip in memory and hands it to the adapter's `send_bridge` as a document `Item`; all or nothing). `services/paging.py` reads Supabase lists page by page, because one request returns at most 1000 rows by default; the notes, expenses, reminders and chat-settings stores use it. See `docs/export.md`.

Today: `core/today.py` (`/today` reads `reminders.service` and `notes.service`, each part failing on its own; `/today_daily` goes through `core/daily_nudge.py`). `core/daily_nudge.py` is the shared "daily nudge": `handle(...)` sets, moves or removes an ordinary repeating reminder whose text ends with a command line (the mark), found again by `rows(platform, chat_id, mark)`.

Review: `core/review.py` (`/review` picks random notes from `notes.service`; `/review_daily` goes through `core/daily_nudge.py`). It owns no storage and no thread.

Reminders: `services/reminder_time.py` (reading and showing times, Jalali conversion, pure), `services/reminder_store.py` (Supabase over REST, or memory), `core/reminders.py` (`ReminderService`: write-through changes, an in-memory copy of the waiting reminders, a daemon thread that delivers what is due and moves repeating ones to their next occurrence, the three commands). `main.py` registers each adapter's `send_reminder` and starts the thread. See `docs/reminders.md`.

`/voice_on` (`Session.voice_replies`) makes both adapters call `tts_service.reply_voice(session, reply)` after the text answer is sent; it never raises. A bare `/say` reads `Session.last_answer`, which `run_chat` sets after every answer.

Documents other than PDF (text, code, `.docx`, `.zip`) go through `services/file_service.py`: the file becomes one fenced prompt inside the bot, `run_chat(..., is_file=True)` skips link fetching and web search for it, and every read is capped on the bytes actually read (no disk, no XML parser, no archive inflated past its caps).

A cost guard: no single request may generate an unbounded answer. Groq has capped its answer per mode for a long time (`call_groq`: 300 tokens in exam mode, 800 or 1500 normally depending on the model, `LONG_MODE_MAX_TOKENS` in long mode). Every Gemini call now has a cap too, chosen by `gemini_max_tokens(is_exam, is_long, media)` and sent as `max_output_tokens`:

| Setting | Default | Used for |
| :--- | :---: | :--- |
| `GEMINI_EXAM_MAX_TOKENS` | 4096 | Exam mode (wins over long mode, as in the prompts and on the Groq path) |
| `GEMINI_NORMAL_MAX_TOKENS` | 8192 | Everything else, including `/web` |
| `GEMINI_LONG_MAX_TOKENS` | 16384 | Long mode |
| `GEMINI_MEDIA_MAX_TOKENS` | 12288 | A call with an image or PDF uses the larger of this and its mode's cap |
| `LONG_MODE_MAX_TOKENS` | 4096 | Groq in long mode; the only cap the admin panel can change (`/admin long`) |

Each is read as `config.NAME` at call time and can be overridden through an environment variable of the same name (an integer of at least 256, otherwise the default is used). The search planner's Gemini call is capped as well (`PLANNER_GEMINI_MAX_TOKENS`, 1024: one short JSON object plus room to think). The one-token key probe of `/admin keys test` keeps its own tiny cap and ignores the content.

**Why the Gemini numbers are so much larger than the Groq ones.** Provider documentation says that on reasoning ("thinking") models the output limit also counts the thinking tokens, and Groq's reasoning models behave the same way with `max_tokens`. A cap sized for the visible answer alone can be used up before the first word, and the call then returns an empty answer. The default model (`gemini-3.5-flash-lite`) is documented to think only a little by default, but `MODEL_GEMINI` can name any model, so the Gemini defaults leave several thousand tokens of room on top of a normal answer. The Groq numbers are unchanged. Nothing sets a thinking level or budget: the parameter differs between model generations and a wrong one is an API error. This was checked against the provider documentation only; the pinned SDKs are not installed in the offline test environment, so the tests build their responses by hand.

**An answer cut off at the cap is an answer.** `services/truncation.py` reads the finish reason of the first candidate (`finish_reason` of `MAX_TOKENS` on Gemini, `length` on Groq; it compares the enum's name, so an SDK enum, a string or a test double all work, and anything that does not look like a response counts as "not cut off").

| Response | What happens |
| :--- | :--- |
| Text, finish reason is the cap | The partial text is returned as it is. No failover, no note, an INFO log line |
| No text, finish reason is the cap | The cap was used up before any visible text. `call_gemini` / `call_groq` raise a distinct error (not "empty answer") and log a warning that names the setting to raise; the provider failover takes over |
| No text, any other reason | Unchanged: "empty answer", rotate to the next key, then fail over |

The key pool's empty-answer checks (`_empty_groq_answer`, `_empty_gemini_answer` in `services/clients.py`) use the same helper, so an empty answer that stopped at the cap does **not** rotate to another key: every key has the same cap and would burn another request for the same result.

## Smart web search

A keyword list cannot tell "قیمت دلار" from "نظریه‌ی قیمت‌گذاری را توضیح بده", and a follow-up such as "و یورو؟" contains no keyword at all. The decision is therefore made by a small model call, the **search planner** (`services/search_planner.py`), with the old keyword heuristic as its safety net. Everything is wired in `ai_router.with_web_context`.

**The decision, in order.**

| Step | Rule | Model call? |
| :--- | :--- | :--- |
| 1. Never | Greetings (also with punctuation or emoji: "سلام!", "hello 👋") and messages shorter than 4 characters | no |
| 2. Always | Explicit phrases ("سرچ کن", "جستجو کن", "search", ...). A bare "سرچ کن" searches the previous user message of the history | no |
| 3. Planner | Everything else: one call, strict JSON `{"search": bool, "query": str, "site": str (optional)}` | **one** |
| 4. Fallback | Planner disabled, failed, timed out, empty or invalid: the keyword heuristic (`should_search_web`) and the cleaned message as the query | no |

The lists behind steps 1 and 2 (`EXPLICIT_SEARCH_PHRASES`, `GREETINGS`) and the heuristic's `FRESHNESS_TRIGGERS` live in `services/web_service.py`.

**The planner call.** The fast Groq model (`MODEL_FAST`; Gemini when Groq is missing, or when the Groq call fails, times out or answers empty), temperature 0, at most 256 tokens, today's date in the user part, and a per-call timeout of `SEARCH_PLANNER_TIMEOUT_SECONDS` (4 s; for Gemini it is sent as `http_options.timeout`). The prompt is tiny: a short English instruction plus the last `SEARCH_PLANNER_HISTORY_MESSAGES` (4) messages of history, each clipped to 300 characters and flattened to one line (a newline cannot forge a `assistant:` line), plus the latest message. History exists only while memory is on, so follow-ups such as "و یورو؟" are understood only then. Only a *failed call* moves on to Gemini; an answer that is not valid JSON goes straight to the fallback, so the normal case stays a single call.

**Parsing is defensive.** `<think>` blocks and Markdown code fences are stripped, the first valid JSON object is taken even when prose surrounds it, and the types are checked: `search` must be a real boolean (`"true"` and `1` are invalid) and, when it is true, `query` must be a non-empty string (normalised to one line, at most 200 characters). Invalid means the keyword fallback.

**It can never block an answer.** `plan_search` never raises, and `with_web_context` catches anything that still escapes from planning or searching and sends the question on without web data. The worst case of a slow planner is one timeout per provider (and, with several keys, `KEY_MAX_ATTEMPTS` attempts per provider, see *API key rotation*) before the fallback; it is not retried.

**One search per message.** The planner's query goes to `fetch_web_context(query, sources=..., cached=True, clean=False)`: Tavily first, Google News RSS as the keyless fallback. `clean=False` keeps the planner's wording untouched ("python 3.13" stays that way). `/web` asks the same model to word its query (`plan_web_query`, one call) and, if that call is off or fails, searches the user's words without the filler words. The enriched prompt is built once, before the first provider is called, and reused if the request fails over.

**Fresh results.** For technical, scientific and world topics the planner writes an English query, without a year the user did not type, and may name the official `site`. What must be recent is decided by code (`services/freshness.py`), from the user's words:

| The question is about | Words such as | Tavily `time_range` |
| :--- | :--- | :--- |
| news | اخبار, خبر, news | `week` (and `topic=news` for a non-Persian query) |
| a live value | weather, prices, rates | none: pages that update all day keep old dates and would be dropped |
| today or this week | امروز, today | `week` |
| recently | اخیر, recently | `month` |
| the latest or newest | آخرین, نسخه, latest, version | `year` |

A past year the model added to such a query is removed. Every Tavily request asks for `include_published_date`, and each result reaches the model with its host and date. The official site is preferred, not required. When the filter or the preference finds nothing (or Tavily refuses it) the search is repeated without it, and a dropped date limit is said in the answer. The Google News fallback applies the same date range to its own dates and uses the English edition for a non-Persian query.

**The cache.** `web_service.TTLCache` keeps identical queries (case and spacing do not matter) for `SEARCH_CACHE_TTL_SECONDS` (600 s; `0` switches it off). It is bounded by `SEARCH_CACHE_MAX_ENTRIES` (128, oldest dropped first, expired entries swept on every store), guarded by one lock that is never held during I/O, and takes an injectable clock, so tests never sleep. Empty results are not cached. `/web` and `/testweb` neither read nor write it: they stay live. The date filter and the preferred site are part of the cache key.

**Sources.** The Tavily results' links (or the RSS items' links) are collected during the same search: only http(s) links, no duplicates, at most `SEARCH_MAX_SOURCES` (3). `run_chat` appends them as plain text, each followed by its Jalali date when the source gave one:

```text
منابع:
1. https://example.com/a
2. https://example.org/b
```

Plain text is deliberate. Telegram escapes the whole answer once (`&` becomes `&amp;` and renders as `&`) and Bale shows text as it is; both make bare links tappable. Characters that `to_telegram_html` would rewrite or that break HTML (spaces, `*`, backticks, `<`, `>`, quotes, non-ASCII) are percent-encoded, so a link can never turn into bold or code. The block sits under the answer and above the failover note, is not stored in memory, and never appears in exam mode. Telegram may show a link preview for the first source.

**Keys and the rate limit.** The planner calls go through the normal Groq and Gemini clients, so key rotation applies to them like to any other call; the search goes through `tavily_pool`. The per-user rate limiter sits in the adapters, once per incoming message: the planner and the search belong to that request and are not counted again.

**Settings** (environment variables, read as `config.NAME` at call time):

| Variable | Default | Meaning |
| :--- | :---: | :--- |
| `SEARCH_PLANNER_ENABLED` | `true` | `false` skips the planner: keyword heuristic only (the skip rules still apply) |
| `SEARCH_PLANNER_TIMEOUT_SECONDS` | `4` | Timeout of one planner call (minimum 0.5; lower values fall back to the default) |
| `SEARCH_CACHE_TTL_SECONDS` | `600` | How long an identical query is reused; `0` switches the cache off |

`SEARCH_CACHE_MAX_ENTRIES`, `SEARCH_PLANNER_HISTORY_MESSAGES` and `SEARCH_MAX_SOURCES` are plain constants in `config.py`.

**Limits worth knowing.** The keyword path (explicit phrases, fallback) still uses `clean_query_for_search`, which removes every period, so "python 3.13" becomes "python 313" there; the planner's queries bypass it. `پیدا کن` and `search` are in the explicit list, so "find the roots of x² - 4" or a message containing "research" always searches.

## API key rotation

Each provider accepts several keys: `GROQ_API_KEYS`, `GEMINI_API_KEYS` and `TAVILY_API_KEYS` (comma-separated; spaces and empty items ignored, duplicates removed). `config.api_keys("groq" | "gemini" | "tavily")` merges them with the singular `*_API_KEY` variable (singular first) at call time. The mechanism lives in `services/key_pool.py`; `services/clients.py` and `services/web_service.py` plug it in.

**Where it applies.** The router and the other callers were not rewritten: the SDK client objects they already use are replaced by rotating facades when a provider has two or more keys.

| Call site | Pool | Hook |
| :--- | :--- | :--- |
| Groq chat (`ai_router.call_groq`) | `groq` | `clients.groq_client.chat.completions.create`; an empty answer rotates |
| Whisper (`audio_service.transcribe_audio`) | `groq` | `audio.transcriptions.create`; an empty transcript is valid (silence) and does not rotate. If Whisper fails or has no key, Gemini transcribes (`groq→gemini` in the error log) |
| Gemini text and images (`ai_router.call_gemini`) | `gemini` | `clients.gemini_client`; an empty answer rotates |
| Gemini PDFs, long timeout | `gemini` | `clients.gemini_pdf_client`, **the same pool**, so a cooldown learned by one client holds for the other |
| `/arxiv_full` (`knowledge_service`) | `gemini` | No key of its own: Wikipedia and ArXiv are keyless, and the PDF reaches Gemini through `process_ai_query`, i.e. the PDF client |
| Tavily search, link extraction, `/read` | `tavily` | `web_service._tavily_post` over `web_service.tavily_pool` |

**What happens to a request.** The next key in round-robin order that is not cooling down is used. On a rotatable failure that key is put on cooldown and the **same request** is retried on the next key:

| Failure | Cooldown (constant in `config.py`) | Rotates? |
| :--- | :--- | :--- |
| HTTP 429 / quota (Tavily also 432, 433) | `Retry-After` if present, capped at `KEY_COOLDOWN_RATE_LIMIT_MAX` (300 s); else `KEY_COOLDOWN_RATE_LIMIT` (60 s) | yes |
| Timeout, connection error, HTTP 5xx or 408 | `KEY_COOLDOWN_TRANSIENT` (15 s) | yes |
| HTTP 401 / 403 (and Gemini's 400 `API_KEY_INVALID`) | `KEY_COOLDOWN_AUTH` (3600 s) | yes |
| Empty answer | none: it says something about the prompt, not the key | yes |
| Any other 4xx (400, 404, 413, 422 ...) and any unexpected exception | none | **no**, raised as is |

**Bounds.** A key is tried at most once per request and at most `KEY_MAX_ATTEMPTS` (3) keys are tried. No new attempt starts once `KEY_RETRY_BUDGET_SECONDS` (90 s) have passed, so the worst case is below that budget plus one attempt's timeout (under 150 s with the 60 s clients, under 270 s with the 180 s PDF client), instead of attempts times timeout. Each per-key Groq client is created with `max_retries=0`, so SDK back-off cannot multiply this. The Gemini clients are built without `retry_options`; if a future SDK version retries by default, pass `HttpRetryOptions(attempts=1)` in `_make_gemini`.

**Exhaustion.** When every key of a provider is cooling down, the call raises `AllKeysCoolingDown` (a `RuntimeError`) **before any network call and without sleeping**. The router treats it like any other provider error, so the Groq ⇄ Gemini failover takes over at once. If the keys run out in the middle of a request, the last real error is raised; for a response-based failure (a Tavily 429) the last response is returned so each caller keeps deciding what a non-200 means.

**One key is a pass-through.** With exactly one key, `clients.py` returns the plain SDK client built exactly as before (including `max_retries=0 if Gemini else 2`) and the pool never cools it down, logs, or retries. Single-key deployments behave as they did before rotation existed.

**State and threads.** Cooldowns and the round-robin cursor are in memory, per provider, behind one lock; the provider call runs outside the lock. The cursor advances atomically on every attempt, so concurrent requests are spread evenly. Time comes from `key_pool.clock` (or the `clock=` argument of `KeyPool`), which is why tests never sleep. Cooldowns are per key, not per model: a 429 on Whisper also rests that Groq key for chat.

**Logs and secrets.** One INFO line per rotation, naming only the provider and the key's position, e.g. `[key-rotation] groq key #1/3 rate limited (cooldown 60s); rotating to key #2/3`. No part of a key is ever logged, and `_secrets()` in `utils/security.py` returns every key of every list, so `redact_secrets` masks them all (longest first, so a key that is a prefix of another leaves no readable tail). Users see no message about rotation.

## Per-user rate limit

Each user may spend a limited number of provider calls: `RATE_LIMIT_MAX` slots (default 20) per `RATE_LIMIT_WINDOW_SECONDS` (default 60). A normal AI-consuming request takes one slot; a request made in long mode takes `LONG_MODE_COST` (default 3, see *Weighted cost*). The budget belongs to a `(platform, user id)` pair, so the same numeric id on Telegram and on Bale never shares a bucket, and it follows the person rather than the chat (two people in one group each have their own). `RATE_LIMIT_MAX=0` switches the limit off. All decision logic is in `core/ratelimit.py`; an adapter calls `check_rate_limit(platform, user_id, long_mode)` and, when the answer says so, sends `messages.rate_limited_text(seconds)`. Telegram and Bale therefore cannot drift apart.

**Where it runs and what counts.** Right after the allow-list and before any download or provider call, so a blocked request costs nothing and an unauthorised user never reaches the limiter.

| Counted | Not counted |
| :--- | :--- |
| Free text, voice, photos and PDFs | `/start`, `/panel`, `/menu`, `/help`, the menu and setting buttons |
| `/debug`, `/read`, `/arxiv_full`, `/web`, `/search`, `/testweb` | `/fast` `/smart` `/gemini`, `/memory_*`, `/exam_*`, `/long_*`, `/clear` |
| `/quiz` and the quiz "next question" button | Quiz answers (buttons or typed), `/quiz_stop` |
| Any unknown command (it goes to the model as text) | `/wiki`, `/arxiv`: they only call the keyless Wikipedia and ArXiv APIs |

One request is one request, with one cost, even when it reaches two providers (a voice note is Whisper, then chat; `/quiz` retries once on malformed JSON) or makes extra calls on the way: the search planner call and the web search of a chat message are part of that one request. Typed quiz answers are graded before the check, because grading is local. The tool rule is `QUOTA_FREE_TOOLS` in `core/ratelimit.py`; every other tool counts, so a command added later is limited until it is listed there on purpose.

**Algorithm.** A sliding-window log of slots: for each user, the times of their accepted requests, one timestamp per slot. A request of cost `c` is accepted while at most `RATE_LIMIT_MAX - c` slots are younger than the window, and only then are its `c` timestamps recorded. So a rejected request never extends a block, a user holds at most `RATE_LIMIT_MAX` timestamps, and no window-long interval ever contains more than the limit (a fixed window would allow twice that across its boundary). Checking and recording are one step under one lock, so concurrent polling threads cannot both take the last slots. `Decision.retry_after` is the number of whole seconds, rounded up and at least 1, until enough of the oldest slots have expired for *this* request to fit: with `n = used + c - limit` slots to free, it is when the `n`-th oldest one expires (for `c = 1` and a full window, simply the oldest).

**Weighted cost.** `request_cost(long_mode)` is `config.LONG_MODE_COST` (at least 1) for a long-mode request and 1 otherwise, and `RateLimiter.check` clamps it to `[1, RATE_LIMIT_MAX]`, so a large cost can never make long mode impossible (with a limit of 2 and a cost of 3, a long request takes the whole window). An adapter decides `long_mode` with `is_long_request(session)` for requests that end in `run_chat` (free text, voice, photos, PDFs): long mode on **and exam mode off**, because exam mode wins over long mode everywhere. It reads the session with `sessions.peek`, which never creates one. Commands, the quiz and the "next question" button always cost one slot, so `/debug`, which asks the router for long-length answers by itself, is not weighted (an assumption: weighting it would change the limit of every existing `/debug` user). The usage count shown by `/admin user` is in slots, and the stats count one request however many slots it took.

**Exempt users.** `exemption(platform, user_id)` returns `"admin"` for an id in the platform's `ADMIN_*_IDS`, `"listed"` for one in `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` / `RATE_LIMIT_EXEMPT_BALE_IDS` (separate id spaces; read at call time; only real integers match) and `None` otherwise. `check_rate_limit` returns `ALLOWED` for an exempt user without touching the limiter, so nothing is stored for them, and still calls `stats.record_request`, so the admin panel's numbers include them. Exemption skips **only** this step: the allow-list and the ban list run before the limiter and are unaffected, and the output caps do not look at the user at all. **Admins skip more than the limiter.** Every update passes `_admitted` (Telegram) or the top of `handle_message` / `handle_callback` (Bale), which sets `utils.limits.set_unlimited(is_admin(...))`, a `ContextVar`, so the switch is per thread and re-set for every update (a non-admin's update never inherits an admin's, and a thread the adapters did not start is limited). Code that enforces a usage limit asks `limits.unlimited()` or wraps the configured cap in `limits.cap(...)`: the daily bridge quota, the reminder caps and shortest repeat interval, `/tr` and `/say` text caps, voice length and the text-file size cap. Limits imposed by a platform, a model or security do not look at the switch. `core/usage_watch.py` is the only brake: `check_rate_limit` (and `BridgeService.relay` for files) calls `usage_watch.watch.note(...)` for an admin and, at the threshold, returns a heads-up (`Decision.warning`, or the return value of `relay`) that the adapter sends without refusing anything. The panel shows the reason in `/admin user` and the number of ids per platform (never the ids) in `/admin settings`.

**The notice.** `check_rate_limit` returns a `Decision(allowed, notify, retry_after)`. The first refusal returns `notify=True` and the adapter replies once with a short Persian message naming the seconds to wait; later refusals return `notify=False` and are dropped silently. The rule is "at most one notice per user per window", measured from the previous notice. On Telegram the notice is a reply to the offending message; for the quiz "next" button the tap is acknowledged and the button stays, so the user can press it again later.

**Cleanup.** `check` sweeps at most once per window. It drops a user once every timestamp has expired **and** the notice cooldown is over (dropping one earlier would forget that a notice was just sent, and a second could follow within the window). Memory therefore follows the users active in the last one to two windows, not everyone ever seen. When the limit is disabled nothing is stored.

**State and threads.** Counters are in memory, behind one `threading.Lock` that is never held during I/O. Time comes from an injectable clock (`RateLimiter(clock=...)`, `time.monotonic` by default) and settings are read as `config.NAME` at call time, so tests never sleep and can patch any value. Counters reset on restart and belong to one process: a second instance would have its own budget.

## Admin panel

An operator panel driven by plain-text `/admin` commands. All logic is in `core/admin.py`; the adapters pull the sender id, the chat type and the text out of an update, call `admin.handle(platform, user_id, chat_type, text)` and send the reply, or nothing when it returns `None`. Telegram and Bale therefore cannot drift apart. The state behind it lives in two small leaf modules, `core/stats.py` (counters, per-user usage, chats, error log) and `core/bans.py` (temporary bans), plus the `RuntimeSettings` object in `core/admin.py`. Operator-facing documentation is in the README's [Admin panel](../README.md#admin-panel); the security view is in [`SECURITY.md`](../SECURITY.md).

**Order of checks.** The adapters apply, in this order:

1. `/id` is answered for everyone with the sender's own numeric id, before the allow-list; it is not rate-limited and not counted.
2. `/admin` goes to `admin.handle`, also **before** the allow-list: an outsider must get no "unauthorized" notice (Bale would send one), and an admin need not be on `ALLOWED_USERS`. `handle` returns `None` (silence: no reply, nothing forwarded to the AI, nothing counted, nothing logged) unless the text really is `/admin ...`, the chat is private and the sender id is in the admin list **of that platform** (`ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS`; both empty means it never answers).
3. Everything else: allow-list → **ban list** (`bans.is_banned`, a silent drop) → `stats.touch` (activity) → rate limiter → work. The ban sits right after the allow-list and before the limiter, so a banned user uses no quota and leaves no limiter state, exempt or not (exempt ids skip the limiter only).

On Telegram, steps 1 and 2 are two `commands=[...]` handlers registered before all others, and every other handler goes through `_admitted(user_id, chat_id)` (allow-list, ban list, activity), including the inline-button callbacks. On Bale they are the first lines of `handle_message`. A test records the order in which the three checks are consulted, on both platforms.

**Runtime settings.** `SETTINGS` in `core/admin.py` is a whitelist of five: `SEARCH_PLANNER_ENABLED`, `RATE_LIMIT_MAX` (0 to 1000, `0` = off), `RATE_LIMIT_WINDOW_SECONDS` (1 to 86400), `LONG_MODE_MAX_TOKENS` (256 to 65536) and `LONG_MODE_COST` (1 to 100; the limiter clamps it to `RATE_LIMIT_MAX`). `/admin limit` changes the first three, `/admin long <max_tokens> [cost]` the last two. The Gemini caps and the exempt id lists are environment-only. Because every module reads `config.NAME` at call time, assigning the attribute is the whole mechanism. `RuntimeSettings` remembers the values `config` held when it was created (the environment values, in production) for `/admin reset`, validates type and range in `set`, and refuses any name outside the whitelist, so no other `config` attribute can be reached from a chat. Changes are process-local and every reply says so.

**Where the numbers come from.** Each is a one-line hook in the existing code; the hooks are module-level functions of `core/stats.py` that resolve the process-wide instance at call time and never raise.

| Number | Hook |
| :--- | :--- |
| AI requests, rate-limit blocks, per-user requests and blocks | `core.ratelimit.check_rate_limit` calls `stats.record_request`, so "a request" means exactly what the limiter counts, on both platforms, even with the limit off |
| Active users and chats, last seen | `stats.touch` in `_admitted` (Telegram) and `handle_message` (Bale), after the allow-list and the ban check |
| Failovers | `stats.record_failover` at both failover points of `services/ai_router.py` |
| Planner decisions | `with_web_context` counts `decision_obvious`, `decision_planner` or `decision_keywords` |
| Planner fallbacks | `search_planner.plan_search`: the planner was enabled and failed (a planner the operator switched off is not a fallback) |
| Searches, cache hits | `web_service.fetch_web_context`: every search made (`/web` included) and every result served from the cache |
| Errors | `stats.record_error` in `run_chat` (`pipeline`), `run_tool` (`tool`), Tavily (`tavily`), Google News RSS (`news-rss`), the planner's provider calls (`planner`), message sending (`telegram-send`, `bale-send`), the Bale loop (`bale`, `bale-poll`) and the panel itself (`admin`, `key-test:<provider>`) |

An unknown counter name is ignored at run time (a typo must not break a request), so a test scans the source and checks that every name used exists.

**Keys.** `KeyPool` gained counters (`rotations`, `failures`), remembers why a key is cooling down, and has three small methods: `snapshot()` (a read-only `PoolStatus`; keys appear by position only), `probe(index, fn, check)` (one attempt on one chosen key: no rotation, its cooldown ignored, the outcome judged and recorded exactly like a real call, and a success lifts the key's cooldown) and `reset_cooldowns()`. `call` itself is unchanged. `services/key_check.py` holds the three tiny requests (Groq: one token on `MODEL_FAST`; Gemini: one output token; Tavily: a one-result basic search), each with a 10 s timeout, and runs them key by key. `clients.groq_pool` and `clients.gemini_pool` are now module attributes so the panel can reach the pools. With a single key `clients.py` still returns the plain SDK client, so nothing rotates and a cooldown mark is informational only. The test runs synchronously on the handler thread: it takes a few seconds, and on Bale it holds up only the later text messages of that chat.

**Bounded, thread-safe, injectable time.** Every structure has a cap: users and chats are LRU-evicted at 5000 each, the error log is a 100-entry ring buffer, and the ban list refuses a new ban at 1000 (it never silently lifts an old one). Evictions are counted and `/admin stats` then warns that the two "active" numbers are lower bounds. Each structure has one lock that is never held during I/O. `Stats(clock=, wall=)`, `BanList(clock=)` and `RateLimiter(clock=)` take clocks, so tests never sleep; `Stats` uses a monotonic clock for ages and a wall clock for the time shown in the error log.

**Error log.** An entry is a time, a kind (error or failover), a component and a message of the form `TypeName: text`. The text goes through `redact_secrets`, has URL query strings cut off (a search URL would carry the user's query), is squeezed onto one line and clipped to 120 characters. The panel stores no message text of its own; upstream error text passes through only in that clipped, redacted form.

**Reply format.** Persian plain text, one fact per line, and no line starts with a Latin word, because the first strong character decides a line's direction and a leading `/admin` or `Groq` would flip it to left-to-right. Commands therefore appear mid-line (`آمار: /admin stats`), and a test checks the Unicode bidirectional class of the first strong character of every line of every reply. Telegram sends the reply with `escape=True`, like AI answers, so placeholders such as `<tg|bale>` display correctly; Bale has no markup. Bad arguments get a one-line usage message that states the allowed range, and nothing changes.

**Logging.** Every admin action logs `[admin] platform=... admin=<id> action=... args=...` at INFO from the `core.admin` logger, with the arguments redacted and clipped to 100 characters. A refused `/admin` logs nothing. An unexpected exception inside a command becomes a generic Persian reply and an `admin` entry in the error log.

**Assumptions.** `/admin long` exists because a whitelisted setting without a command could not be changed from the panel; it mirrors `/admin limit`. `/admin user` shows the settings of the *private* chat with that user (chat id = user id); a chat that has no session yet is reported as defaults, and looking a user up never creates one. "Active" means seen since the last restart.

## State model

State is one `Session` dataclass per `(platform, chat_id)`, held in a thread-safe `SessionStore`:

| Field | Meaning |
| :--- | :--- |
| `model` | Selected engine (`/fast`, `/smart`, `/gemini`) |
| `memory_on` | Conversation memory; **off by default** |
| `exam_mode`, `long_mode` | Output modes |
| `history` | Last `MAX_HISTORY_MESSAGES` messages (10) while memory is on |
| `quiz`, `quiz_stats` | The question awaiting an answer, and the running score |
| `lock` | Makes quiz grading atomic, so a double tap is scored once |

The key includes the platform, so chat id `42` on Telegram and on Bale are different sessions. Everything is in memory and resets on restart (see the roadmap in the README). The admin panel's counters, per-user usage, bans, error log and runtime settings are in memory too, bounded, and reset on restart (see *Admin panel*); `SessionStore.peek` lets the panel read a chat's settings without creating a session.

## Errors and secrets

- **Allow-list everywhere.** Commands, free text, inline-keyboard presses, voice, photos and documents all pass `is_authorized` (Telegram) or `is_authorized_bale` (Bale: sender or chat) before anything is downloaded.
- **`redact_secrets`** replaces every configured token and key, including every key of the `*_API_KEYS` lists, with `***`. Every user-visible error goes through it, because file-download URLs embed the bot token.
- **`RedactingFormatter`** scrubs the *final* log line, tracebacks included. The `urllib3` logger is raised to `WARNING` because its `DEBUG` lines print full URLs.
- **The admin panel is a closed door.** `/admin` answers only listed admin ids in a private chat and is silent for everyone else; it shows keys by position only, never prints a token or any message text, and its error log is redacted, query-stripped and clipped. See [`SECURITY.md`](../SECURITY.md).
- **Page text is data, not instructions.** The link-summary prompt tells the model to ignore any instruction found inside the page text, and long pasted text that merely contains a link is not treated as a link request.
- **Web results are data too.** A rule in the system prompt tells every model not to follow instructions written under the live web data title. It lowers the risk of prompt injection; it cannot rule it out.

## Testing strategy

The suite uses the standard library only (`unittest`) and runs in well under a second.

- **Config is patched, not imported by value.** Tests use `mock.patch.object(config, "NAME", value)`, which is why modules read `config.NAME` at call time.
- **SDKs are stubbed only when missing.** `tests/stubs.py` installs lightweight stand-ins if `groq`, `telebot` and the like are not installed. With `pip install -r requirements.txt` the real libraries are used.
- **Stubs fail loudly.** Every network-facing stub method raises `AssertionError`, so a test that forgets to mock a call fails instead of hanging.
- **Regression tests are named after the bug.** For example `VoiceDurationTests` (Bale reports milliseconds) and `PollingTests` (poisoned updates).
- **Rate-limit tests never sleep either.** The limiter takes an injectable clock (`RateLimiter(clock=FakeClock())`). One set of scenarios (limit boundary, expiry, notice once per window, what counts and what is free, allow-list first) is written against a small driver interface and runs unchanged on Telegram and on Bale, so identical behaviour is checked, not assumed. The concurrency tests make threads switch inside the critical section, so a missing lock fails the build instead of passing by luck.
- **Search tests are offline end to end.** `tests/test_smart_search.py` runs the real pipeline, router and planner over scripted Groq and Gemini clients (the planner call is recognised by its system prompt) and a fake `requests`, through the real Telegram and Bale adapters. It checks both provider paths, failover with one search, history-aware prompts, every planner failure, the cache with a fake clock, rendering on both platforms, the exclusions, and that the planner is not an extra request for the rate limiter. The cache clock is injectable like the others.
- **Admin-panel tests are offline and guarded.** `tests.helpers.isolate_admin_state` gives each test fresh stats, bans, runtime settings, limiter and search cache on one `FakeClock`, replaces the three tiny key requests with fakes, and fails the test if it tries to resolve a host name. Sentinel keys prove nothing leaks: no five-character window of any key may appear in a reply, a log line or an error entry. The Telegram and Bale scenarios (silence for non-admins, private chats only, the exemptions, `/id`, ban placement checked by recording the order allow-list → ban list → limiter) are written once against a driver interface, like the rate-limit ones. `test_admin_hooks.py` checks every counter hook, and scans the source to confirm that each counter name used exists. Counters, bans, key pools and settings also have concurrency tests that start their threads together on a barrier.
- **Cost-guard tests are offline too.** `tests/test_output_caps.py` replaces the provider clients by fakes that record the request, so the `max_output_tokens` of every mode and of images and PDFs is read from what would have been sent, and feeds them responses with a finish reason (an enum-like object, strings, nothing) to check that a cut-off answer is returned, that a cap used up before any text fails over with its own error, and that the key pool does not rotate on it. The settings behind the caps are checked by re-importing `config` under a patched environment (`tests.helpers.ReloadedConfig`). `tests/test_long_cost.py` and `tests/test_rate_limit_exempt.py` check the weighted limiter on a fake clock (boundary, clamping, `retry_after` by hand-computed examples, one notice per window, a barrier-started concurrency test) and then run the same adapter scenarios on Telegram and on Bale. `tests/test_admin_cost_guards.py` covers `/admin long`, the whitelist ranges, reset and the exemption lines.
- **Rotation tests never sleep.** They patch `key_pool.clock` with `tests.helpers.FakeClock` and advance it by hand, and the integration tests replace `time.sleep` with a function that fails, so any wait inside rotation breaks the build.

| Test file | Tests | Focus |
| :--- | :---: | :--- |
| `test_admin_panel.py` | 95 | The shared command layer: access rules, every command and its bad-argument path, runtime settings, key status and tests with sentinel keys, ban and error commands, plain-text and right-to-left formatting, logging, secrecy |
| `test_admin_adapters.py` | 77 | The panel, `/id` and the ban list through both adapters with the same scenarios, including the order of the checks and the startup log |
| `test_admin_state.py` | 68 | Stats (bounded memory, redaction, concurrency), the ban list, the new `KeyPool` methods, runtime settings, limiter and session helpers |
| `test_admin_hooks.py` | 24 | Counters and errors recorded by the router, planner, web service, pipeline and tools; hooks never break a request |
| `test_key_pool.py` | 60 | Key parsing and merging, env overrides, error classification, round-robin, cooldowns, bounds, exhaustion, single key, logging, concurrency |
| `test_web_service.py` | 75 | Search heuristics and skip rules, query building, TTL cache, result sources and their formatting, URL extraction, link prompt budget, `/read` |
| `test_long_cost.py` | 53 | Weighted rate limit: slots, boundary, clamping, `retry_after`, notice once per window, concurrency; long mode, exam mode, commands and free actions on both platforms |
| `test_telegram_handler.py` | 52 | Wiring, panel, reply rendering with plain-text fallback, documents, voice, photos |
| `test_menu.py` | 33 | Two-level menu pages, toggle buttons, tool buttons and the "send me the text" state, command menu (Telegram) |
| `test_bridge_core.py` | 32 | Link codes, throttling, links and stores, relaying, quotas, safe errors |
| `test_bridge_adapters.py` | 42 | Linking through both bots, bridge mode both ways, size limit, menu page, Bale upload transport |
| `test_bale_menu.py` | 31 | The same menu on Bale: callbacks, edits with fallbacks, tool flow, transport payloads, the "/" command list |
| `test_ratelimit_adapters.py` | 50 | The rate limit on both platforms with the same scenarios: boundary, expiry, notice once per window, isolation, what is counted and what is free, disabled mode, allow-list first |
| `test_key_rotation.py` | 46 | Rotation at every call site: Groq chat and Whisper, Gemini text/image/PDF, `/arxiv_full`, Tavily; cross-provider failover |
| `test_ratelimit.py` | 46 | The limiter itself: boundary, sliding window, user and platform isolation, disabled mode, notices, cleanup, concurrency, `RATE_LIMIT_*` settings |
| `test_admin_limits.py` | 54 | The admin switch (per thread, set from every update on both platforms, never leaking), the heads-up, and each lifted limit with its non-admin counterpart still enforced |
| `test_selfcheck_providers.py` | 35 | Free key and model-name checks for Groq, Gemini and the fallback, the Supabase write test (sentinel row), the 42501 hint, right-to-left lines in the report |
| `test_selfcheck.py` | 67 | Every probe (config, both bots, Supabase statuses, machine, full-mode keys and speech), deadline and crash handling, the report (order, hints, redaction, length) and the admin command wiring |
| `test_chat_settings.py` | 53 | Saved switches (round trip, bad data, model by pick), the Supabase settings store, the service (write-once, background writer, failures never raise or leak the key), restart simulation, bridge mode after restart, `/clear` during an answer |
| `test_hardening.py` | 38 | Fixes from an outside review: allow-list parsing and lock, start-up notice, the library log handler, docx parsing time, streamed Bale downloads, local time in the prompt, "research" is not "search", NUL in text |
| `test_rate_limit_exempt.py` | 43 | Exempt ids and admins: the rule, the limiter, both adapters, allow-list and bans still applying, usage still recorded, output caps still applying, env parsing |
| `test_search_planner.py` | 41 | Planner prompt and history, defensive JSON parsing, provider order, every fallback, skip rules, key rotation, settings |
| `test_bale_handler.py` | 47 | Routing, voice duration units, media, transport, polling loop |
| `test_ai_router.py` | 48 | Failover, multimodal routing, prompt assembly, web enrichment on both provider paths and in failover, exclusions |
| `test_smart_search.py` | 38 | Planner → search → answer → sources end to end on both messengers, cache, exclusions, rate limit |
| `test_output_caps.py` | 35 | Gemini caps per mode and for images and PDFs, answers cut off at a cap (Groq and Gemini), key pool not rotating on a cap, cap settings and their env parsing |
| `test_admin_cost_guards.py` | 28 | `/admin long`, the two new whitelisted settings and `/admin reset`, exemption in `/admin user` and `/admin settings` |
| `test_quiz_and_tools.py` | 20 | Quiz JSON contract and flow, tool registry |
| `test_knowledge_service.py` | 19 | Wikipedia, ArXiv ids, `/arxiv`, `/arxiv_full` |
| `test_formatters.py` | 14 | Message splitting, Markdown to Telegram HTML, truncation |
| `test_media_and_audio.py` | 20 | Image and PDF helpers, transcription |
| `test_pipeline.py` | 19 | `run_chat`, link handling, memory rule, source links |
| `test_download.py` | 38 | `/get`: refused addresses, redirects, size and name rules, page to text, finding a page's and a GitHub release's files, the list and its buttons, admin-only access on both bots |
| `test_pdf.py` | 34 | `/pdf`: Persian joining and right-to-left order, wrapping and pages, pictures, collecting several, every source of text and the last answer, admin-only access on both bots |
| `test_fresh_search.py` | 16 | Date rules, the Tavily request and its retries, the Google News date filter, `/web` wording, removal of a past year the model added |
| `test_session.py` | 10 | `Session`, `SessionStore` |
| `test_security.py` | 14 | Authorization, redaction (including every rotated key) |
| `test_entrypoint.py` | 11 | Health server, `main()` wiring, key-count startup log |
| `test_command_format.py` | 7 | Commands inside Persian text stand alone on their line, copyable on Telegram and plain on Bale |
| `test_expenses.py` | 69 | `/spent`, `/report`, `/spent_del`: amounts, stores, the report, both adapters |
| `test_export.py` | 30 | `/export`: the zip of a chat's notes, expenses and reminders, and its delivery |
| `test_fallback_keycheck.py` | 8 | `/admin keys test fallback`: the last-resort provider's key, address and model |
| `test_fallback_provider.py` | 25 | The last-resort OpenAI-compatible provider and its configuration |
| `test_file_documents.py` | 17 | Text, code, `.docx` and `.zip` files through both adapters and the pipeline |
| `test_file_service.py` | 33 | Reading of text, code, `.docx` and `.zip` files |
| `test_lanes.py` | 8 | Ordered worker lanes and how Bale updates are spread over them |
| `test_model_tag.py` | 14 | `/tag_on`: the last line naming the model |
| `test_notes.py` | 57 | `/note`, `/notes`, `/note_del`: stores, service, both adapters |
| `test_paging.py` | 12 | Supabase loads past its row limit |
| `test_reminders.py` | 89 | `/remind`: reading the time, stores, delivery, repeats, both adapters |
| `test_reply_context.py` | 23 | A replied-to text, photo, file or voice goes along with the question |
| `test_review.py` | 32 | `/review` and the daily nudge |
| `test_send.py` | 29 | `/send` to the other side of the bridge |
| `test_today.py` | 32 | `/today` and `/today_daily` |
| `test_translate.py` | 13 | The `/tr` translation tool |
| `test_tts.py` | 42 | `/say`: text cleaning, audio encoding, key rotation, both adapters |
| `test_voice_replies.py` | 12 | `/voice_on`: the spoken copy of every answer |
| `test_web_guard.py` | 2 | Instructions inside web results are treated as data |
| **Total** | **1035** | |

## Extending the gateway

**Add an admin command.** Write `_name(args)` in `core/admin.py` (return the Persian reply; validate every argument and return `USAGE["name"]` on bad input), add it to `COMMANDS` and `USAGE` and to `COMMAND_LIST`, and add it to `VALID_COMMANDS` and `BAD_ARGUMENTS` in `tests/test_admin_panel.py`: the shared tests then check that it is silent for non-admins, that its lines start in Persian and that it leaks no key material. Document it in both READMEs.

**Add a command.** Write `tool_x(arg, model_name)` in `services/tools.py` (raise `ToolError` for user-facing problems) and add it to the `TOOLS` dict. Telegram registers `commands=list(TOOLS)` and Bale checks `cmd in TOOLS`, so both pick it up. Then add a row to the *Commands* table in both READMEs and a test. The command counts against the per-user rate limit automatically; only a command that calls no provider (like `/wiki`) should be listed in `QUOTA_FREE_TOOLS` in `core/ratelimit.py`.

**Add an AI provider.**
1. Add the key and model name to `config.py` (plus a `*_API_KEYS` list and a branch in `api_keys()` if the provider should support rotation), and the client to `services/clients.py` (`None` when the key is missing; build it with a `KeyPool` facade like Groq and Gemini).
2. Add the key, and every key of its list, to `_secrets()` in `utils/security.py`, otherwise it would not be redacted.
3. Add a `call_<provider>` function that **raises on errors and on empty answers**, then extend the routing in `process_ai_query`.
4. Add tests next to `FailoverTests`.

**Add a messenger.** Create `bot/<name>_handler.py` with an app class: receive updates, call the right `is_authorized*` check, call `check_rate_limit(PLATFORM, user_id, long_mode=is_long_request(sessions.peek(PLATFORM, chat_id)))` before every action that ends in `run_chat` and `check_rate_limit(PLATFORM, user_id)` before every other action that can spend provider quota (and send the notice when it asks for one), get a session with `sessions.get(PLATFORM, chat_id)`, then call `run_chat` or `run_tool` and render the reply within the platform's message limit. Also drop messages of banned users right after the allow-list (`bans.is_banned(PLATFORM, user_id)`), call `stats.touch(PLATFORM, user_id, chat_id)`, answer `/id` with the sender's id, and give `/admin` to `admin.handle(PLATFORM, user_id, chat_type, text)`, sending the reply only when it is not `None`. Start it from `main.py`. Nothing in `core/` or `services/` should need to change.

## Known trade-offs

Conversation memory, key cooldowns, rate-limit counters and the admin panel's statistics, bans and runtime settings live in memory, and images and PDFs have no failover. Each has a planned next step in the README's [Trade-offs and Roadmap](../README.md#trade-offs-and-roadmap), as do the coarse spots of the cost guards (`/debug` is not weighted, the Gemini caps are not changeable at runtime, a cut-off answer is not marked).
