"""Central configuration: environment variables, model names and tunable limits.

Every other module reads values through ``config.NAME`` at call time (never
``from config import NAME``), so tests can override a value with
``mock.patch.object(config, "NAME", value)``.
"""
import math
import os


def _parse_user_ids(raw):
    return [int(uid.strip()) for uid in (raw or "").split(",") if uid.strip().isdigit()]


def parse_api_keys(*values):
    """Flatten comma-separated strings (or lists of them) into one de-duplicated key list.

    Spaces around a key and empty items are ignored. The first occurrence wins, so the order the
    operator wrote is the rotation order.
    """
    keys = []
    for value in values:
        items = value.split(",") if isinstance(value, str) else (value or [])
        for item in items:
            key = (item or "").strip()
            if key and key not in keys:
                keys.append(key)
    return keys


def _env_number(name, default, cast=float, minimum=0):
    """Numeric env var; anything missing, malformed, non-finite or below ``minimum`` gives ``default``."""
    try:
        value = cast(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


def _env_bool(name, default):
    """Boolean env var: 1/true/yes/on or 0/false/no/off in any case; anything else (or unset) gives ``default``."""
    value = os.environ.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return default


# ---------------------------------------------------------------- secrets / credentials
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
BALE_BOT_TOKEN = os.environ.get("BALE_BOT_TOKEN")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY")

# Optional extra keys, comma-separated, merged with the singular variables above. Use api_keys()
# for the effective list; these three hold only what the *_API_KEYS variables contained.
GROQ_API_KEYS = parse_api_keys(os.environ.get("GROQ_API_KEYS"))
GEMINI_API_KEYS = parse_api_keys(os.environ.get("GEMINI_API_KEYS"))
TAVILY_API_KEYS = parse_api_keys(os.environ.get("TAVILY_API_KEYS"))

# Third, last-resort text provider: any OpenAI-compatible chat API (default OpenRouter's free router). Used only when the two
# main providers both failed; see services/ai_router.py. Text only: images, PDFs and voice never go there.
FALLBACK_API_KEY = os.environ.get("FALLBACK_API_KEY")
FALLBACK_API_KEYS = parse_api_keys(os.environ.get("FALLBACK_API_KEYS"))


def api_keys(provider):
    """Effective keys of ``"groq"``, ``"gemini"``, ``"tavily"`` or ``"fallback"``: the singular variable first, then the list.

    Evaluated at call time, so tests can patch either variable.
    """
    singular, plural = {
        "groq": (GROQ_API_KEY, GROQ_API_KEYS),
        "gemini": (GEMINI_API_KEY, GEMINI_API_KEYS),
        "tavily": (TAVILY_API_KEY, TAVILY_API_KEYS),
        "fallback": (FALLBACK_API_KEY, FALLBACK_API_KEYS),
    }[provider]
    return parse_api_keys(singular, plural)


# Comma-separated numeric user IDs. Empty list = the bot is open to everyone.
ALLOWED_USERS = _parse_user_ids(os.environ.get("ALLOWED_USERS", ""))

# Admin panel (/admin, see core/admin.py): numeric user ids, comma-separated. The two platforms have separate id
# spaces, so each has its own list. Both empty = the panel is disabled for everyone.
ADMIN_TELEGRAM_IDS = _parse_user_ids(os.environ.get("ADMIN_TELEGRAM_IDS", ""))
ADMIN_BALE_IDS = _parse_user_ids(os.environ.get("ADMIN_BALE_IDS", ""))

# Port of the tiny health-check web server (Render, Railway, Fly... inject PORT).
PORT = int(os.environ.get("PORT", 8080))

# ---------------------------------------------------------------- models (overridable via env)
MODEL_FAST = os.environ.get("MODEL_FAST", "qwen/qwen3.8-27b")
MODEL_SMART = os.environ.get("MODEL_SMART", "openai/gpt-oss-120b")
MODEL_GEMINI = os.environ.get("MODEL_GEMINI", "gemini-3.5-flash-lite")
MODEL_WHISPER = os.environ.get("MODEL_WHISPER", "whisper-large-v3-turbo")
MODEL_TTS = os.environ.get("MODEL_TTS", "gemini-3.8-flash-tts")            # /say: Gemini text-to-speech model
TTS_VOICE = os.environ.get("TTS_VOICE", "Kore").strip() or "Kore"        # prebuilt Gemini voice name

# Voice language hint. Default Persian; set WHISPER_LANGUAGE to an empty string for auto-detect.
WHISPER_LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "fa").strip() or None

# ---------------------------------------------------------------- limits
MAX_AUDIO_SECONDS = 300          # protects the free Whisper quota
MAX_HISTORY_MESSAGES = 10        # conversation memory window (messages, not turns)

# Telegram/Bale hard limit is 4096 chars. Telegram gets a larger safety margin because
# HTML tags are added after splitting and count towards the limit.
TG_CHUNK_SIZE = 3500
BALE_CHUNK_SIZE = 3800

# Link summarisation (Tavily Extract)
LINK_MAX_COUNT = 2           # max links processed per message
LINK_MAX_CHARS = 5000        # total page text handed to the model (keeps the token budget bounded)
LINK_MAX_EXTRA_TEXT = 600    # longer accompanying text => the message is pasted content, not a link request

# Student tools
MAX_PDF_BYTES = 15 * 1024 * 1024  # inline upload to Gemini; base64 adds ~33% on top of this
READ_MAX_CHARS = 12000            # /read output cap
TRANSLATE_MAX_CHARS = _env_number("TRANSLATE_MAX_CHARS", 8000, int, 100)  # longest text /tr accepts
TTS_MAX_CHARS = _env_number("TTS_MAX_CHARS", 1500, int, 50)                # /say reads at most this many characters
TTS_TIMEOUT_MS = _env_number("TTS_TIMEOUT_MS", 90000, int, 5000)          # one text-to-speech request
# Documents other than PDF (text, code, .docx, .zip): see services/file_service.py. Each can be overridden through an
# environment variable of the same name.
MAX_FILE_BYTES = _env_number("MAX_FILE_BYTES", 5 * 1024 * 1024, int, 1024)          # download cap of one such file
FILE_TEXT_MAX_CHARS = _env_number("FILE_TEXT_MAX_CHARS", 20000, int, 1000)            # text handed to the model; the rest is cut
ZIP_MAX_MEMBERS = _env_number("ZIP_MAX_MEMBERS", 40, int, 1)                          # files looked at inside one .zip
ZIP_MAX_MEMBER_BYTES = _env_number("ZIP_MAX_MEMBER_BYTES", 1024 * 1024, int, 1024)   # uncompressed size of one member
ZIP_MAX_TOTAL_BYTES = _env_number("ZIP_MAX_TOTAL_BYTES", 5 * 1024 * 1024, int, 1024)  # uncompressed bytes read from one .zip
WIKI_MAX_CHARS = 12000            # /wiki output cap
ARXIV_RESULTS = 5                 # /arxiv search results
QUIZ_DEFAULT_TOPIC = "IELTS vocabulary"

# ---------------------------------------------------------------- output-token caps (cost guards)
# Groq caps its answer per mode in services/ai_router.py (300 in exam mode, 800 or 1500 normally); in long mode the cap is
# LONG_MODE_MAX_TOKENS. Every Gemini call gets a cap too, per mode. On Gemini "thinking" models the cap also counts the
# thinking tokens, so the Gemini defaults are far above the Groq numbers: a cap that is too low is used up before the first
# word of the answer. An answer that stops at a cap is still delivered as text. Image and PDF calls use the larger of
# GEMINI_MEDIA_MAX_TOKENS and the cap of the active mode. All of these can be overridden through an environment variable of the
# same name; LONG_MODE_MAX_TOKENS can also be changed at runtime from the admin panel.
LONG_MODE_MAX_TOKENS = _env_number("LONG_MODE_MAX_TOKENS", 4096, int, 256)       # Groq, long mode
GEMINI_EXAM_MAX_TOKENS = _env_number("GEMINI_EXAM_MAX_TOKENS", 4096, int, 256)
GEMINI_NORMAL_MAX_TOKENS = _env_number("GEMINI_NORMAL_MAX_TOKENS", 8192, int, 256)
GEMINI_LONG_MAX_TOKENS = _env_number("GEMINI_LONG_MAX_TOKENS", 16384, int, 256)
GEMINI_MEDIA_MAX_TOKENS = _env_number("GEMINI_MEDIA_MAX_TOKENS", 12288, int, 256)  # images and PDFs

# ---------------------------------------------------------------- API key rotation (2+ keys per provider)
# All of these can be overridden through an environment variable of the same name. Seconds unless noted.
KEY_MAX_ATTEMPTS = _env_number("KEY_MAX_ATTEMPTS", 3, int, 1)            # keys tried for one request
KEY_RETRY_BUDGET_SECONDS = _env_number("KEY_RETRY_BUDGET_SECONDS", 90.0, float, 1)  # no new attempt after this
KEY_COOLDOWN_RATE_LIMIT = _env_number("KEY_COOLDOWN_RATE_LIMIT", 60.0)   # 429 without a Retry-After header
KEY_COOLDOWN_RATE_LIMIT_MAX = _env_number("KEY_COOLDOWN_RATE_LIMIT_MAX", 300.0)  # cap for Retry-After
KEY_COOLDOWN_TRANSIENT = _env_number("KEY_COOLDOWN_TRANSIENT", 15.0)     # timeout, connection error, 5xx
KEY_COOLDOWN_AUTH = _env_number("KEY_COOLDOWN_AUTH", 3600.0)             # 401 / 403: the key is probably dead

# ---------------------------------------------------------------- smart web search
# A tiny LLM "planner" call decides whether a message needs fresh web data and writes the search query from the last few
# messages. Any planner problem falls back to the keyword heuristic, so it can never block an answer. The first three can be
# overridden through an environment variable of the same name.
SEARCH_PLANNER_ENABLED = _env_bool("SEARCH_PLANNER_ENABLED", True)        # false = keyword heuristic only
SEARCH_PLANNER_TIMEOUT_SECONDS = _env_number("SEARCH_PLANNER_TIMEOUT_SECONDS", 4.0, float, 0.5)  # per planner call
SEARCH_CACHE_TTL_SECONDS = _env_number("SEARCH_CACHE_TTL_SECONDS", 600.0)  # identical queries; 0 = no cache
SEARCH_CACHE_MAX_ENTRIES = 128         # the cache never holds more queries than this (oldest dropped first)
SEARCH_PLANNER_HISTORY_MESSAGES = 4    # recent messages the planner sees (memory must be on for there to be any)
SEARCH_MAX_SOURCES = 3                 # links appended under an answer that used web results

# ---------------------------------------------------------------- per-user rate limit
# At most RATE_LIMIT_MAX AI-consuming requests per RATE_LIMIT_WINDOW_SECONDS, counted separately for every
# (platform, user id). RATE_LIMIT_MAX=0 switches the limit off. Both can be overridden through the environment.
RATE_LIMIT_MAX = _env_number("RATE_LIMIT_MAX", 20, int, 0)
RATE_LIMIT_WINDOW_SECONDS = _env_number("RATE_LIMIT_WINDOW_SECONDS", 60.0, float, 1)

# A request made while the chat's long mode (/long_on) is on can produce a very large answer, so it uses LONG_MODE_COST slots
# of the window instead of one. Exam mode wins over long mode and costs one slot, like every normal request. The cost is
# clamped to RATE_LIMIT_MAX, so long mode never becomes impossible; 1 means no weighting. Overridable through the environment,
# and from the admin panel.
LONG_MODE_COST = _env_number("LONG_MODE_COST", 3, int, 1)

# Numeric ids that skip the rate limiter (and only the rate limiter: the allow-list and the admin ban list still apply, the
# usage is still counted for the admin panel, and the output caps above still apply). Comma-separated, one list per platform
# because the two id spaces are separate. Ids in ADMIN_TELEGRAM_IDS / ADMIN_BALE_IDS are always exempt as well.
RATE_LIMIT_EXEMPT_TELEGRAM_IDS = _parse_user_ids(os.environ.get("RATE_LIMIT_EXEMPT_TELEGRAM_IDS", ""))
RATE_LIMIT_EXEMPT_BALE_IDS = _parse_user_ids(os.environ.get("RATE_LIMIT_EXEMPT_BALE_IDS", ""))

# Admins (ADMIN_TELEGRAM_IDS / ADMIN_BALE_IDS) skip every usage limit: the rate limiter, the daily bridge file quota, the reminder
# caps, the /tr and /say text caps, the voice length and the document size cap (see utils/limits.py for what stays). The only
# brake is a heads-up message, sent at most once per window and never blocking anything: after ADMIN_WARN_REQUESTS AI requests
# within ADMIN_WARN_WINDOW_HOURS, or ADMIN_WARN_FILES bridge files within a day. 0 turns a notice off.
ADMIN_WARN_REQUESTS = _env_number("ADMIN_WARN_REQUESTS", 300, int, 0)
ADMIN_WARN_WINDOW_HOURS = _env_number("ADMIN_WARN_WINDOW_HOURS", 1.0, float, 0.1)
ADMIN_WARN_FILES = _env_number("ADMIN_WARN_FILES", 500, int, 0)

# ---------------------------------------------------------------- endpoints
BALE_API_BASE = "https://tapi.bale.ai"


# ---------------------------------------------------------------- reminders (/remind)
# Reminders survive a restart only with Supabase (a free project; see docs/reminders.md). Without both values they live in memory.
# SUPABASE_KEY is the server-side secret key (sb_secret_..., or the legacy service_role key): never the publishable/anon key.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
REMINDER_TZ = os.environ.get("REMINDER_TZ", "").strip() or "Asia/Tehran"
REMINDER_MAX_PENDING = _env_number("REMINDER_MAX_PENDING", 20, int, 1)   # waiting reminders per chat
REMINDER_MAX_DAYS = _env_number("REMINDER_MAX_DAYS", 366, int, 1)        # how far ahead a reminder may be set
REMINDER_MAX_REPEATING = _env_number("REMINDER_MAX_REPEATING", 5, int, 0)    # repeating reminders per chat
REMINDER_MIN_REPEAT_MINUTES = _env_number("REMINDER_MIN_REPEAT_MINUTES", 15, int, 1)  # shortest repeat interval
REMINDER_MAX_CHARS = _env_number("REMINDER_MAX_CHARS", 500, int, 20)     # longest reminder text
# A tiny Supabase read every this many hours counts as activity, so a free project is not paused after a quiet week. 0 = off.
REMINDER_KEEPALIVE_HOURS = _env_number("REMINDER_KEEPALIVE_HOURS", 12.0, float, 0)
REMINDER_CHECK_SECONDS = _env_number("REMINDER_CHECK_SECONDS", 20.0, float, 1)  # how often due reminders are looked for

# Telegram <-> Bale bridge (/bridge): a file or text sent to one bot is passed to the linked chat of the other. Active only when both
# bot tokens are set. Both Bot APIs let a bot download at most 20 MB, so that is the ceiling of one file.
BRIDGE_ENABLED = _env_bool("BRIDGE_ENABLED", True)
BRIDGE_MAX_BYTES = _env_number("BRIDGE_MAX_BYTES", 20 * 1024 * 1024, int, 1024)    # largest file passed over
BRIDGE_DAILY_FILES = _env_number("BRIDGE_DAILY_FILES", 200, int, 0)               # files per chat and day (UTC); 0 = no cap
BRIDGE_CODE_TTL_SECONDS = _env_number("BRIDGE_CODE_TTL_SECONDS", 900, int, 60)    # how long a link code works
BRIDGE_CODE_ATTEMPTS = _env_number("BRIDGE_CODE_ATTEMPTS", 5, int, 1)             # wrong codes per chat in one code lifetime


# ---------------------------------------------------------------- third provider (last resort)
# FALLBACK_BASE_URL must be https (the key travels with every request). MODEL_FALLBACK defaults to OpenRouter's free router,
# which picks a free model per request, so the setting does not go stale when a free model is retired. Free OpenRouter models
# allow about 50 requests per day per account, which is enough for a last resort and not for the main path.
FALLBACK_BASE_URL = (os.environ.get("FALLBACK_BASE_URL", "").strip() or "https://openrouter.ai/api/v1").rstrip("/")
MODEL_FALLBACK = os.environ.get("MODEL_FALLBACK", "").strip() or "openrouter/free"
FALLBACK_LABEL = os.environ.get("FALLBACK_LABEL", "").strip() or "OpenRouter"   # shown in the model tag and the failover note
FALLBACK_MAX_TOKENS = _env_number("FALLBACK_MAX_TOKENS", 1500, int, 100)       # normal answers; long mode uses LONG_MODE_MAX_TOKENS
FALLBACK_TIMEOUT_SECONDS = _env_number("FALLBACK_TIMEOUT_SECONDS", 45.0, float, 5)
