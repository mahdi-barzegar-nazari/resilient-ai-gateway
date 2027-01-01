"""Admin panel: plain-text operator commands (``/admin ...``), shared by Telegram and Bale.

The adapters only pull the sender id, the chat type and the text out of an update, call :func:`handle` and send the reply it
returns (or nothing, when it returns ``None``). Everything else lives here, so the two platforms cannot drift apart.

Who may use it
--------------
Admins are numeric user ids from ``ADMIN_TELEGRAM_IDS`` and ``ADMIN_BALE_IDS`` (separate id spaces). Both empty = the panel is
off for everyone. ``/admin`` works only in a private chat and only for an admin id of that platform; for anybody else
:func:`handle` returns ``None``: no reply, nothing forwarded to the AI, nothing counted. The admin ids are checked *before* the
allow-list, so an admin does not have to be on ``ALLOWED_USERS``, and an outsider's ``/admin`` never produces the "unauthorized"
reply either. Admin commands are exempt from the rate limiter and from the ban list. The command is deliberately absent from
every public help text and command table.

What it can and cannot do
-------------------------
It *reads* in-memory state (``core/stats.py``, ``core/bans.py``, the rate limiter, the key pools) and *writes* only: a whitelist
of runtime settings (``SETTINGS`` below: assigned to ``config`` at runtime, originals remembered for ``/admin reset``), the
ban list, one user's rate-limit state, the search cache, and the key cooldowns. All of it is process-local and gone after a
restart; every reply that changes something says so. Keys are shown by position only, and no message text, key or token is
ever stored in, or printed by, the panel. Every admin action is logged (admin id, action, arguments), never a secret.

Reply format: Persian text, one fact per line. A command is never written inside a Persian sentence (the bidirectional
algorithm scrambles it): it sits alone on its own line between backticks. Telegram shows it as copyable ``<code>``; Bale
shows it plain (the adapter removes the backticks). Adapters escape the text like any other reply.
"""
import logging
import math
import threading
import time
from collections import namedtuple

import config
from core import bans, ratelimit, selfcheck, stats
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM, sessions
from services import key_check, web_service
from services.key_pool import AUTH_FAILED, EMPTY, RATE_LIMITED, TRANSIENT
from services.tools import split_command
from utils.security import redact_secrets

log = logging.getLogger(__name__)

PLATFORM_LABELS = {PLATFORM_TELEGRAM: "تلگرام", PLATFORM_BALE: "بله"}
PROVIDER_LABELS = {"groq": "Groq", "gemini": "Gemini", "tavily": "Tavily"}


def provider_label(provider):
    """Display name; the last-resort provider is shown under the name the operator gave it (``FALLBACK_LABEL``)."""
    if provider == "fallback":
        return f"{config.FALLBACK_LABEL} (جایگزین نهایی)"
    return PROVIDER_LABELS[provider]

TOP_USERS_DEFAULT, TOP_USERS_MAX = 10, 25
ERRORS_DEFAULT, ERRORS_MAX = 10, 20
BAN_MINUTES_DEFAULT, BAN_MINUTES_MAX = 60, 1440
MAX_ID_DIGITS = 18
LOG_ARGS_CHARS = 100

RESTART_NOTE = "فقط تا راه‌اندازی مجدد معتبر است."
GENERIC_FAILURE = "خطای داخلی در اجرای دستور؛ جزئیاتش در لاگ و در فهرست خطاها ثبت شد:\n`/admin errors`"


# ---------------------------------------------------------------- who is an admin
def admin_ids(platform):
    """The configured admin ids of one platform (read at call time)."""
    if platform == PLATFORM_TELEGRAM:
        return config.ADMIN_TELEGRAM_IDS
    if platform == PLATFORM_BALE:
        return config.ADMIN_BALE_IDS
    return ()


def is_admin(platform, user_id):
    return isinstance(user_id, int) and not isinstance(user_id, bool) and user_id in admin_ids(platform)


# ---------------------------------------------------------------- runtime settings
Setting = namedtuple("Setting", "name label kind low high")

# Ranges of the two long-mode settings, shared by ``SETTINGS`` and the ``/admin long`` argument check. The cost may exceed
# RATE_LIMIT_MAX: the limiter clamps it, so a request of any cost stays possible.
LONG_TOKENS_RANGE = (256, 65536)
LONG_COST_RANGE = (1, 100)

# The only settings the panel may change. Modules read ``config.NAME`` at call time, so assigning the attribute is enough.
SETTINGS = (
    Setting("SEARCH_PLANNER_ENABLED", "برنامه‌ریز جستجو", bool, None, None),
    Setting("RATE_LIMIT_MAX", "سقف درخواست در هر بازه", int, 0, 1000),
    Setting("RATE_LIMIT_WINDOW_SECONDS", "بازه‌ی سقف نرخ (ثانیه)", float, 1, 86400),
    Setting("LONG_MODE_MAX_TOKENS", "سقف توکن خروجی Groq در حالت بلند", int, *LONG_TOKENS_RANGE),
    Setting("LONG_MODE_COST", "هزینه‌ی درخواست حالت بلند (جایگاه از سقف نرخ)", int, *LONG_COST_RANGE),
)


class RuntimeSettings:
    """Runtime values of the whitelisted settings, and the env values they go back to on ``reset``.

    The env values are the ones ``config`` held when this object was created (at import, in production).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._specs = {setting.name: setting for setting in SETTINGS}
        self._defaults = {setting.name: getattr(config, setting.name) for setting in SETTINGS}

    def default(self, name):
        return self._defaults[name]

    def current(self, name):
        return getattr(config, self._specs[name].name)

    def set(self, name, value):
        """Validate ``value`` against the setting's type and range and assign it. ``KeyError``: not whitelisted. ``ValueError``: bad value."""
        spec = self._specs[name]
        if spec.kind is bool:
            if not isinstance(value, bool):
                raise ValueError(f"{name} needs a boolean")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} needs a number")
            if not spec.low <= value <= spec.high:
                raise ValueError(f"{name} must be between {spec.low} and {spec.high}")
            value = spec.kind(value)
        with self._lock:
            setattr(config, name, value)

    def reset(self):
        """Restore every setting to its env value. Returns the names that had been changed."""
        with self._lock:
            changed = [name for name, default in self._defaults.items() if getattr(config, name) != default]
            for name, default in self._defaults.items():
                setattr(config, name, default)
        return changed

    def rows(self):
        """``[(Setting, current, default)]`` in display order."""
        return [(setting, self.current(setting.name), self._defaults[setting.name]) for setting in SETTINGS]


settings = RuntimeSettings()


# ---------------------------------------------------------------- formatting helpers
def _num(value):
    value = float(value)
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _on_off(value):
    return "روشن" if value else "خاموش"


def _duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} ثانیه"
    if seconds < 3600:
        return f"{seconds // 60} دقیقه"
    if seconds < 86400:
        hours, minutes = divmod(seconds // 60, 60)
        return f"{hours} ساعت و {minutes} دقیقه"
    days, rest = divmod(seconds, 86400)
    return f"{days} روز و {rest // 3600} ساعت"


def _ago(seconds):
    return "همین الان" if seconds < 5 else f"{_duration(seconds)} پیش"


def _minutes_left(seconds):
    return max(1, math.ceil(seconds / 60))


def _per_platform(counts):
    return "، ".join(f"{label} {counts.get(platform, 0)}" for platform, label in PLATFORM_LABELS.items())


def _who(platform, user_id):
    return f"{PLATFORM_LABELS[platform]} {user_id}"


def _wall_time(seconds):
    return time.strftime("%H:%M:%S", time.gmtime(seconds))


# ---------------------------------------------------------------- argument parsing
def _int_in(token, low, high):
    """A plain ASCII non-negative integer within ``[low, high]``, else ``None``."""
    if len(token) > MAX_ID_DIGITS or not (token.isascii() and token.isdigit()):
        return None
    value = int(token)
    return value if low <= value <= high else None


def _target(args):
    """``(platform, user_id)`` from ``<tg|bale> <id>``, else ``None``."""
    if len(args) < 2:
        return None
    platform = args[0].lower()
    user_id = _int_in(args[1], 1, 2 ** 63 - 1)
    return (platform, user_id) if platform in PLATFORM_LABELS and user_id is not None else None


USAGE = {
    "stats": "طرز استفاده:\n`/admin stats`",
    "keys": "طرز استفاده:\n`/admin keys`\n`/admin keys test [groq|gemini|tavily|fallback]`\n`/admin keys reset`",
    "users": f"طرز استفاده:\n`/admin users [N]`\nمقدار N از 1 تا {TOP_USERS_MAX}، پیش‌فرض {TOP_USERS_DEFAULT}",
    "user": "طرز استفاده:\n`/admin user <tg|bale> <id>`\nمقدار id همان شناسه‌ی عددی است",
    "settings": "طرز استفاده:\n`/admin settings`",
    "search": "طرز استفاده:\n`/admin search on`\n`/admin search off`\n`/admin search clear`",
    "limit": "طرز استفاده:\n`/admin limit <max> [window_seconds]`\nمقدار max از 0 تا 1000 که 0 یعنی خاموش؛ window_seconds از 1 تا 86400",
    "long": (
        "طرز استفاده:\n`/admin long <max_tokens> [cost]`\n"
        f"مقدار max_tokens از {LONG_TOKENS_RANGE[0]} تا {LONG_TOKENS_RANGE[1]}؛ "
        f"مقدار cost از {LONG_COST_RANGE[0]} تا {LONG_COST_RANGE[1]} و یعنی هر درخواست حالت بلند چند جایگاه از سقف نرخ مصرف کند"
    ),
    "reset": "طرز استفاده:\n`/admin reset`",
    "unlimit": "طرز استفاده:\n`/admin unlimit <tg|bale> <id>`",
    "ban": f"طرز استفاده:\n`/admin ban <tg|bale> <id> [minutes]`\nمقدار minutes از 1 تا {BAN_MINUTES_MAX}، پیش‌فرض {BAN_MINUTES_DEFAULT}",
    "unban": "طرز استفاده:\n`/admin unban <tg|bale> <id>`",
    "bans": "طرز استفاده:\n`/admin bans`",
    "errors": f"طرز استفاده:\n`/admin errors [N]`\nمقدار N از 1 تا {ERRORS_MAX}، پیش‌فرض {ERRORS_DEFAULT}",
    "selfcheck": selfcheck.USAGE,
}
UNKNOWN_COMMAND = "دستور ناشناخته است؛ فهرست دستورها:\n`/admin`"


# ---------------------------------------------------------------- commands: overview and statistics
def _platforms_running():
    names = [label for platform, label, token in (
        (PLATFORM_TELEGRAM, PLATFORM_LABELS[PLATFORM_TELEGRAM], config.TELEGRAM_BOT_TOKEN),
        (PLATFORM_BALE, PLATFORM_LABELS[PLATFORM_BALE], config.BALE_BOT_TOKEN),
    ) if token]
    return "، ".join(names) or "هیچ‌کدام"


COMMAND_LIST = (
    "دستورها:",
    "نمای کلی و این فهرست:\n`/admin`",
    "آمار از شروع:\n`/admin stats`",
    "وضعیت کلیدها:\n`/admin keys`",
    "آزمایش کلیدها:\n`/admin keys test [groq|gemini|tavily|fallback]`",
    "پایان استراحت کلیدها:\n`/admin keys reset`",
    "پرکاربرترین‌ها:\n`/admin users [N]`",
    "جزئیات یک کاربر:\n`/admin user <tg|bale> <id>`",
    "تنظیمات اجرایی:\n`/admin settings`",
    "برنامه‌ریز جستجو و حافظه‌ی نهان:\n`/admin search on|off|clear`",
    "سقف نرخ:\n`/admin limit <max> [window_seconds]`",
    "سقف خروجی و هزینه‌ی حالت بلند:\n`/admin long <max_tokens> [cost]`",
    "بازگرداندن تنظیمات:\n`/admin reset`",
    "پاک‌کردن شمارنده‌ی نرخ یک کاربر:\n`/admin unlimit <tg|bale> <id>`",
    "مسدودسازی موقت:\n`/admin ban <tg|bale> <id> [minutes]`",
    "رفع مسدودی:\n`/admin unban <tg|bale> <id>`",
    "فهرست مسدودی‌ها:\n`/admin bans`",
    "خطاهای اخیر:\n`/admin errors [N]`",
    "آزمایش واقعی همه‌ی بخش‌ها (با full کمی سهمیه مصرف می‌شود):\n`/admin selfcheck [full]`",
)


def _overview(args):
    snap = stats.snapshot()
    counters = snap.counters
    lines = [
        "پنل مدیریت ربات",
        f"زمان فعالیت: {_duration(snap.uptime)}",
        f"پلتفرم‌های در حال اجرا: {_platforms_running()}",
        f"درخواست‌های هوش مصنوعی: {counters['ai_requests']}",
        f"درخواست‌های ردشده به‌خاطر سقف نرخ: {counters['rate_limit_blocks']}",
        f"خطاهای ثبت‌شده: {counters['errors']}",
        f"مسدودی‌های فعال: {len(bans.bans)}",
        "",
        *COMMAND_LIST,
        "",
        "یادآوری: همه‌ی تغییرها فقط در حافظه‌ی همین فرایند هستند و با راه‌اندازی مجدد به مقدار متغیرهای محیطی برمی‌گردند.",
    ]
    return "\n".join(lines)


def _stats(args):
    if args:
        return USAGE["stats"]
    snap = stats.snapshot()
    c = snap.counters
    lines = [
        f"آمار از آخرین راه‌اندازی (زمان فعالیت: {_duration(snap.uptime)})",
        f"گفت‌وگوهای فعال: {_per_platform(snap.chats)}",
        f"کاربران فعال: {_per_platform(snap.users)}",
        f"درخواست‌های هوش مصنوعی: {c['ai_requests']}",
        f"درخواست‌های ردشده به‌خاطر سقف نرخ: {c['rate_limit_blocks']}",
        f"تعویض خودکار سرویس (failover): {c['failovers']}",
        f"جستجوهای وب: {c['searches']}",
        f"پاسخ‌های آماده از حافظه‌ی نهان جستجو: {c['cache_hits']}",
        f"تصمیم‌های برنامه‌ریز جستجو: قواعد ساده {c['decision_obvious']}، مدل {c['decision_planner']}، کلیدواژه {c['decision_keywords']}",
        f"بازگشت برنامه‌ریز به کلیدواژه: {c['planner_fallbacks']}",
        f"خطاها: {c['errors']}",
        "فعال یعنی از آخرین راه‌اندازی دیده شده است.",
    ]
    if snap.evicted_users or snap.evicted_chats:
        lines.append("توجه: سقف ردیابی پر شده و بعضی کاربران یا گفت‌وگوهای قدیمی‌تر از شمارش بیرون افتاده‌اند؛ آن دو عدد حداقلی هستند.")
    return "\n".join(lines)


# ---------------------------------------------------------------- commands: keys
REASON_LABELS = {
    RATE_LIMITED: "محدودیت نرخ (rate limited)",
    AUTH_FAILED: "کلید نامعتبر (auth failed)",
    TRANSIENT: "خطای موقت (transient)",
    EMPTY: "پاسخ خالی (empty)",
}


def _keys_status():
    lines = ["وضعیت کلیدهای API (فقط با شماره؛ خود کلیدها هرگز نمایش داده نمی‌شوند)"]
    for provider in key_check.PROVIDERS:
        status = key_check.pool_of(provider).snapshot()
        label = provider_label(provider)
        if not status.total:
            lines.append(f"سرویس {label}: کلیدی تنظیم نشده است")
            continue
        lines.append(
            f"سرویس {label}: {status.total} کلید، {status.available} آماده، {len(status.cooling)} در استراحت؛ "
            f"چرخش‌ها {status.rotations}، شکست‌ها {status.failures}"
        )
        for index, left, reason in status.cooling:
            lines.append(f"کلید {index + 1} در استراحت: {math.ceil(left)} ثانیه مانده، دلیل: {REASON_LABELS.get(reason, reason)}")
    lines.append("چرخش و استراحت فقط وقتی کار می‌کند که یک سرویس دست‌کم دو کلید داشته باشد.")
    return "\n".join(lines)


ERROR_HINTS = {
    "ModelRejected": "مدل یا آدرس پذیرفته نشد؛ MODEL_FALLBACK و FALLBACK_BASE_URL را بررسی کنید",
    "BadBaseUrl": "FALLBACK_BASE_URL باید با https:// شروع شود",
}


def _key_result_text(result):
    if result.error:
        return ERROR_HINTS.get(result.error) or f"خطای نامشخص ({result.error})"
    if result.failure is None:
        return "سالم (OK)"
    return {
        RATE_LIMITED: "محدودیت نرخ (rate-limited)",
        AUTH_FAILED: "نامعتبر (invalid)",
        TRANSIENT: "خطای موقت (transient)",
    }.get(result.failure.kind, f"مشکل ({result.failure.kind})")


def _keys_test(provider):
    providers = (provider,) if provider else key_check.PROVIDERS
    lines = ["آزمایش کلیدها (برای هر کلید یک درخواست کوچک؛ کمی از سهمیه مصرف می‌شود)"]
    for name in providers:
        lines.append(f"سرویس {provider_label(name)}:")
        results = key_check.check_keys(name)
        if not results:
            lines.append("کلیدی تنظیم نشده است")
        for result in results:
            if result.error:
                stats.record_error(f"key-test:{name}", result.error)
            lines.append(f"کلید {result.index + 1}: {_key_result_text(result)}")
    lines.append("وضعیت استراحت کلیدها بر اساس نتیجه به‌روز شد.")
    return "\n".join(lines)


def _keys_reset():
    cleared = sum(key_check.pool_of(provider).reset_cooldowns() for provider in key_check.PROVIDERS)
    if not cleared:
        return "هیچ کلیدی در استراحت نبود."
    return f"استراحت {cleared} کلید برداشته شد؛ همه دوباره در چرخش‌اند."


def _keys(args):
    if not args:
        return _keys_status()
    action, rest = args[0].lower(), [a.lower() for a in args[1:]]
    if action == "test" and len(rest) <= 1 and (not rest or rest[0] in key_check.PROVIDERS):
        return _keys_test(rest[0] if rest else None)
    if action == "reset" and not rest:
        return _keys_reset()
    return USAGE["keys"]


# ---------------------------------------------------------------- commands: users
def _users(args):
    if len(args) > 1:
        return USAGE["users"]
    limit = TOP_USERS_DEFAULT
    if args:
        limit = _int_in(args[0], 1, TOP_USERS_MAX)
        if limit is None:
            return USAGE["users"]
    rows = stats.top_users(limit)
    if not rows:
        return "هنوز کاربری ثبت نشده است."
    lines = [f"پرکاربرترین کاربران (حداکثر {limit} نفر، بر اساس شمار درخواست؛ فقط شناسه و عدد)"]
    for rank, row in enumerate(rows, 1):
        lines.append(
            f"رتبه {rank}: {_who(row.platform, row.user_id)} — {row.requests} درخواست، "
            f"{row.blocks} مسدودی نرخ، آخرین فعالیت {_ago(row.seen_ago)}"
        )
    return "\n".join(lines)


def _user(args):
    target = _target(args) if len(args) == 2 else None
    if target is None:
        return USAGE["user"]
    platform, user_id = target
    usage = stats.user_usage(platform, user_id)
    lines = [f"کاربر {_who(platform, user_id)}"]
    if usage is None:
        lines.append("درخواست‌ها: 0 (از آخرین راه‌اندازی دیده نشده است)")
    else:
        lines.append(f"درخواست‌ها: {usage.requests}{_window_text(platform, user_id)}")
        lines.append(f"مسدودی‌های سقف نرخ: {usage.blocks}")
        lines.append(f"آخرین فعالیت: {_ago(usage.seen_ago)}")
    lines.append(f"معافیت از سقف نرخ: {EXEMPTION_LABELS.get(ratelimit.exemption(platform, user_id), 'معاف نیست')}")
    left = bans.remaining(platform, user_id)
    lines.append(f"وضعیت مسدودی: مسدود، {_minutes_left(left)} دقیقه باقی‌مانده" if left > 0 else "وضعیت مسدودی: مسدود نیست")
    session = sessions.peek(platform, user_id)  # in a private chat the chat id is the user id
    if session is None:
        lines.append("تنظیمات گفت‌وگو: هنوز ساخته نشده (پیش‌فرض‌ها)")
    else:
        lines.append(
            f"تنظیمات گفت‌وگو: مدل {session.model}، حافظه {_on_off(session.memory_on)}، حالت آزمون {_on_off(session.exam_mode)}"
        )
    return "\n".join(lines)


EXEMPTION_LABELS = {ratelimit.EXEMPT_ADMIN: "معاف (مدیر)", ratelimit.EXEMPT_LISTED: "معاف (فهرست معافیت)"}


def _window_text(platform, user_id):
    limit = config.RATE_LIMIT_MAX
    if limit <= 0:
        return " (سقف نرخ خاموش است)"
    return f" (در بازه‌ی فعلی: {ratelimit.limiter.window_count(platform, user_id)} از {limit})"


# ---------------------------------------------------------------- commands: settings
def _settings(args):
    if args:
        return USAGE["settings"]
    lines = ["تنظیمات اجرایی (مقدار فعلی و مقدار پیش‌فرض محیط)"]
    for setting, current, default in settings.rows():
        show = _on_off if setting.kind is bool else _num
        mark = " (تغییر کرده)" if current != default else ""
        lines.append(f"{setting.label} ({setting.name}): {show(current)}، پیش‌فرض: {show(default)}{mark}")
    lines.append(
        f"شناسه‌های معاف از سقف نرخ (RATE_LIMIT_EXEMPT_*_IDS): {_per_platform(_exempt_counts(ratelimit.EXEMPT_LISTED))}؛ "
        f"مدیران هم همیشه معاف‌اند ({_per_platform(_exempt_counts(ratelimit.EXEMPT_ADMIN))})؛ این‌ها فقط با متغیر محیطی عوض می‌شوند"
    )
    lines.append(f"تغییرها {RESTART_NOTE}")
    return "\n".join(lines)


def _exempt_counts(kind):
    """``{platform: distinct ids}`` of the exempt lists (``EXEMPT_LISTED``) or of the admin ids (``EXEMPT_ADMIN``)."""
    index = 0 if kind == ratelimit.EXEMPT_LISTED else 1
    return {platform: len(set(ratelimit.exempt_lists(platform)[index])) for platform in PLATFORM_LABELS}


def _search(args):
    action = args[0].lower() if len(args) == 1 else None
    if action in ("on", "off"):
        settings.set("SEARCH_PLANNER_ENABLED", action == "on")
        state = "روشن شد" if action == "on" else "خاموش شد؛ فقط روش کلیدواژه کار می‌کند"
        return f"برنامه‌ریز جستجو {state}. {RESTART_NOTE}"
    if action == "clear":
        size = len(web_service.search_cache)
        web_service.search_cache.clear()
        return f"حافظه‌ی نهان جستجو پاک شد ({size} مورد)."
    return USAGE["search"]


def _limit(args):
    if not 1 <= len(args) <= 2:
        return USAGE["limit"]
    maximum = _int_in(args[0], 0, 1000)
    window = _int_in(args[1], 1, 86400) if len(args) == 2 else int(config.RATE_LIMIT_WINDOW_SECONDS)
    if maximum is None or window is None:
        return USAGE["limit"]
    settings.set("RATE_LIMIT_MAX", maximum)
    if len(args) == 2:
        settings.set("RATE_LIMIT_WINDOW_SECONDS", window)
    if maximum == 0:
        return f"سقف نرخ خاموش شد. {RESTART_NOTE}"
    return f"سقف نرخ: {maximum} درخواست در هر {_num(config.RATE_LIMIT_WINDOW_SECONDS)} ثانیه. {RESTART_NOTE}"


def _long(args):
    if not 1 <= len(args) <= 2:
        return USAGE["long"]
    tokens = _int_in(args[0], *LONG_TOKENS_RANGE)
    cost = _int_in(args[1], *LONG_COST_RANGE) if len(args) == 2 else None
    if tokens is None or (len(args) == 2 and cost is None):
        return USAGE["long"]
    settings.set("LONG_MODE_MAX_TOKENS", tokens)
    if cost is not None:
        settings.set("LONG_MODE_COST", cost)
    return (
        f"حالت بلند: حداکثر {config.LONG_MODE_MAX_TOKENS} توکن خروجی در Groq، "
        f"هر درخواست {config.LONG_MODE_COST} جایگاه از سقف نرخ مصرف می‌کند. {RESTART_NOTE}"
    )


def _reset(args):
    if args:
        return USAGE["reset"]
    changed = settings.reset()
    if not changed:
        return "همه‌ی تنظیم‌ها از قبل برابر مقدار محیط بودند."
    return f"تنظیم‌های زیر به مقدار محیط برگشتند: {'، '.join(changed)}"


# ---------------------------------------------------------------- commands: limiter and bans
def _unlimit(args):
    target = _target(args) if len(args) == 2 else None
    if target is None:
        return USAGE["unlimit"]
    platform, user_id = target
    if ratelimit.limiter.forget(platform, user_id):
        return f"شمارنده‌ی نرخ کاربر {_who(platform, user_id)} پاک شد."
    return f"برای کاربر {_who(platform, user_id)} شمارنده‌ی نرخی ثبت نشده بود."


def _ban(args):
    target = _target(args) if len(args) in (2, 3) else None
    minutes = _int_in(args[2], 1, BAN_MINUTES_MAX) if len(args) == 3 else BAN_MINUTES_DEFAULT
    if target is None or minutes is None:
        return USAGE["ban"]
    platform, user_id = target
    if not bans.ban(platform, user_id, minutes):
        return "فهرست مسدودی‌ها پر است؛ ابتدا چند مورد را بردارید:\n`/admin unban <tg|bale> <id>`"
    return f"کاربر {_who(platform, user_id)} برای {minutes} دقیقه مسدود شد و پیام‌هایش بی‌صدا نادیده گرفته می‌شود. {RESTART_NOTE}"


def _unban(args):
    target = _target(args) if len(args) == 2 else None
    if target is None:
        return USAGE["unban"]
    platform, user_id = target
    if bans.unban(platform, user_id):
        return f"مسدودی کاربر {_who(platform, user_id)} برداشته شد."
    return f"کاربر {_who(platform, user_id)} مسدود نبود."


def _bans(args):
    if args:
        return USAGE["bans"]
    rows = bans.active()
    if not rows:
        return "هیچ مسدودی فعالی وجود ندارد."
    lines = [f"مسدودی‌های فعال ({len(rows)} مورد)"]
    lines += [f"{_who(platform, user_id)}: {_minutes_left(left)} دقیقه باقی‌مانده" for platform, user_id, left in rows]
    return "\n".join(lines)


# ---------------------------------------------------------------- commands: error log
KIND_LABELS = {stats.KIND_ERROR: "خطا", stats.KIND_FAILOVER: "تعویض سرویس"}


def _errors(args):
    if len(args) > 1:
        return USAGE["errors"]
    limit = ERRORS_DEFAULT
    if args:
        limit = _int_in(args[0], 1, ERRORS_MAX)
        if limit is None:
            return USAGE["errors"]
    entries = stats.recent_errors(limit)
    if not entries:
        return "خطایی ثبت نشده است."
    lines = [f"آخرین خطاها و تعویض‌های سرویس ({len(entries)} مورد؛ تازه‌ترین اول، فقط ساعت و بخش و پیام کوتاه، بدون متن کاربران)"]
    for entry in entries:
        lines.append(f"ساعت {_wall_time(entry.at)} UTC | {KIND_LABELS.get(entry.kind, entry.kind)} | {entry.component} | {entry.message}")
    return "\n".join(lines)


# ---------------------------------------------------------------- dispatch
COMMANDS = {
    "": _overview, "stats": _stats, "keys": _keys, "users": _users, "user": _user, "settings": _settings,
    "search": _search, "limit": _limit, "long": _long, "reset": _reset, "unlimit": _unlimit, "ban": _ban, "unban": _unban,
    "bans": _bans, "errors": _errors, "selfcheck": selfcheck.handle,
}


def handle(platform, user_id, chat_type, text):
    """Run one ``/admin`` message and return the Persian reply text, or ``None`` to stay completely silent.

    ``None`` for: a text that is not ``/admin``, a chat that is not private, a sender that is not an admin of ``platform`` and
    the panel being disabled. This function never raises.
    """
    if not isinstance(text, str) or not text.lstrip().startswith("/") or text.lstrip().startswith("//"):
        return None
    command, arg = split_command(text)
    if command != "admin" or chat_type != "private" or not is_admin(platform, user_id):
        return None
    tokens = arg.split()
    action = tokens[0].lower() if tokens else ""
    args = tokens[1:]
    function = COMMANDS.get(action)
    log.info(
        "[admin] platform=%s admin=%s action=%s args=%s",
        platform, user_id, (action or "overview") if function else "unknown",
        redact_secrets(" ".join(args) if function else arg)[:LOG_ARGS_CHARS],
    )
    if function is None:
        return UNKNOWN_COMMAND
    try:
        return function(args)
    except Exception as e:
        log.warning("[admin] %s failed: %s", action or "overview", type(e).__name__)
        stats.record_error("admin", e)
        return GENERIC_FAILURE
