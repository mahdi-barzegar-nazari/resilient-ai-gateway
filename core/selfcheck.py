"""``/admin selfcheck``: really try every part of the bot once and report what works, as one short Persian message.

Why it exists: most of the bot was written and tested against stand-ins, because the place it was written in cannot reach
Telegram, Bale, Groq, Gemini, Tavily or Supabase. This module asks the *real* services, from the machine the bot runs on.

Two levels
----------
``/admin selfcheck``         free: nothing here spends model quota. Reads configuration, calls ``getMe`` / ``getWebhookInfo`` of both
                             bots, reads one row of each Supabase table (and the ``repeat_rule`` column), looks at ffmpeg, the
                             time zone, the worker threads, memory and the installed package versions.
``/admin selfcheck full``    the same, plus what costs a little quota: one tiny request per API key (the same as
                             ``/admin keys test``) and one real text-to-speech request ("سلام").

How a check is built
--------------------
Each check is a function without arguments that returns ``Check(group, name, status, detail, hint)``. Checks run in parallel
threads with a deadline, so a hung service costs one "timeout" line, not the whole report; a check that raises becomes a ❌ with
the exception's *type* only. Probes use plain ``requests`` with their own headers and never touch the bot's own state (key
cooldowns are only touched by the ``full`` key test, exactly like ``/admin keys test``).

Nothing secret can reach the report: a detail is built from status codes, counts and exception type names (never an exception
message or a URL, which would carry a token), and the final text passes through ``redact_secrets`` as well.
"""
import importlib.metadata
import logging
import platform as py_platform
import threading
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import requests

import config
from core import stats
from services import key_check, tts_service
from utils.security import redact_secrets

log = logging.getLogger(__name__)

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
ICONS = {OK: "✅", WARN: "⚠️", FAIL: "❌", SKIP: "⏭"}

Check = namedtuple("Check", "group name status detail hint")
Check.__new__.__defaults__ = ("", "")

PROBE_TIMEOUT_SECONDS = 8
CHECK_DEADLINE_SECONDS = 20        # free checks (a provider check makes two rounds of requests)
FULL_DEADLINE_SECONDS = 50         # key tests and text-to-speech can take longer
MEMORY_WARN_MB = 400               # Render's free plan has 512 MB
SUPABASE_TABLES = (                # (table, what is lost without it, required?)
    ("reminders", "یادآورها بعد از ری‌استارت پاک می‌شوند", True),
    ("bridge_links", "اتصال پل بعد از ری‌استارت پاک می‌شود", False),
    ("chat_settings", "تنظیمات گفتگوها بعد از ری‌استارت برمی‌گردد به پیش‌فرض", False),
    ("notes", "یادداشت‌ها بعد از ری‌استارت پاک می‌شوند", False),
    ("expenses", "هزینه‌ها بعد از ری‌استارت پاک می‌شوند", False),
)
PACKAGES = ("pyTelegramBotAPI", "requests", "Flask", "groq", "google-genai", "imageio-ffmpeg", "reportlab", "Pillow")
REPORT_MAX_CHARS = 3600           # Telegram's message limit is 4096
RLM = "\u200f"                    # invisible right-to-left mark: makes a line start right-to-left even when its first word is Latin
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
SENTINEL_PLATFORM = "selfcheck"   # the write test's row; the settings loader ignores unknown platforms, so a leftover is harmless
MODEL_LIST_HINT_ITEMS = 8


def _short_error(error):
    """What may be shown of an exception: its type only (the message of a network error carries the URL, and with it a token)."""
    return type(error).__name__


def _get(url, **kwargs):
    """One GET with the probe timeout; looked up through the module so tests can replace it."""
    return requests.get(url, timeout=PROBE_TIMEOUT_SECONDS, **kwargs)


def _send(method, url, **kwargs):
    """One POST/DELETE with the probe timeout; looked up through the module so tests can replace it."""
    return requests.request(method, url, timeout=PROBE_TIMEOUT_SECONDS, **kwargs)


# ---------------------------------------------------------------- configuration (offline)
def _check_allow_list():
    if config.ALLOWED_USERS_LOCKED:
        return Check("پیکربندی", "فهرست مجاز", FAIL, "ربات قفل است (فقط ادمین‌ها)",
                     "ALLOWED_USERS مقدار دارد ولی هیچ شناسه‌ی عددی معتبری در آن نیست؛ فقط عدد بگذارید")
    if not config.ALLOWED_USERS:
        return Check("پیکربندی", "فهرست مجاز", WARN, "خالی است: ربات برای همه باز است",
                     "برای استفاده‌ی شخصی ALLOWED_USERS را با شناسه‌ی عددی خودتان پر کنید")
    bad = getattr(config, "ALLOWED_USERS_BAD_ENTRIES", 0)
    if bad:
        return Check("پیکربندی", "فهرست مجاز", WARN, f"{len(config.ALLOWED_USERS)} کاربر؛ {bad} مورد نامعتبر نادیده گرفته شد",
                     "در ALLOWED_USERS فقط شناسه‌ی عددی بگذارید")
    return Check("پیکربندی", "فهرست مجاز", OK, f"{len(config.ALLOWED_USERS)} کاربر")


def _check_admins():
    tg, bale = len(config.ADMIN_TELEGRAM_IDS), len(config.ADMIN_BALE_IDS)
    detail = f"تلگرام {tg}، بله {bale}"
    wanted = [(token, count, label) for token, count, label in (
        (config.TELEGRAM_BOT_TOKEN, tg, "ADMIN_TELEGRAM_IDS"), (config.BALE_BOT_TOKEN, bale, "ADMIN_BALE_IDS"))]
    missing = [label for token, count, label in wanted if token and not count]
    if missing:
        return Check("پیکربندی", "ادمین‌ها", WARN, detail, f"برای ربات روشن {' و '.join(missing)} خالی است")
    return Check("پیکربندی", "ادمین‌ها", OK, detail)


def _check_timezone():
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(config.REMINDER_TZ)
    except Exception as e:
        return Check("پیکربندی", "منطقه‌ی زمانی", FAIL, f"{config.REMINDER_TZ}: {_short_error(e)}",
                     "REMINDER_TZ را درست کنید (مثل Asia/Tehran)؛ اگر درست است بسته‌ی tzdata روی سرور نیست")
    return Check("پیکربندی", "منطقه‌ی زمانی", OK, config.REMINDER_TZ)


def _check_urls():
    problems = []
    if config.SUPABASE_URL and not config.SUPABASE_URL.startswith("https://"):
        problems.append("SUPABASE_URL باید https باشد")
    if key_check.pool_of("fallback").snapshot().total and not config.FALLBACK_BASE_URL.startswith("https://"):
        problems.append("FALLBACK_BASE_URL باید https باشد")
    if (config.SUPABASE_KEY or "").startswith("sb_publishable_"):
        problems.append("SUPABASE_KEY کلید publishable است؛ کلید secret لازم است")
    if problems:
        return Check("پیکربندی", "آدرس‌ها و کلید Supabase", FAIL, "؛ ".join(problems), "متغیرها را در Render اصلاح کنید")
    return Check("پیکربندی", "آدرس‌ها و کلید Supabase", OK, "https و نوع کلید درست")


def _check_keys_configured():
    counts = {"Groq": key_check.pool_of("groq").snapshot().total, "Gemini": key_check.pool_of("gemini").snapshot().total,
              "Tavily": key_check.pool_of("tavily").snapshot().total, "جایگزین": key_check.pool_of("fallback").snapshot().total}
    detail = "، ".join(f"{name} {count}" for name, count in counts.items())
    if not counts["Groq"] and not counts["Gemini"]:
        return Check("پیکربندی", "کلیدهای API", FAIL, detail, "حداقل یکی از Groq یا Gemini باید کلید داشته باشد")
    if not counts["Groq"] or not counts["Gemini"]:
        return Check("پیکربندی", "کلیدهای API", WARN, detail, "فقط یک سرویس اصلی دارید؛ در قطعی آن، جایگزینی نیست")
    return Check("پیکربندی", "کلیدهای API", OK, detail)


# ---------------------------------------------------------------- the two bots (free live calls)
def _bot_calls(label, base):
    """``getMe`` then ``getWebhookInfo`` on a Bot API at ``base`` -> list of checks."""
    checks = []
    try:
        response = _get(f"{base}/getMe")
    except Exception as e:
        return [Check("ربات‌ها", f"{label}: اتصال", FAIL, f"پاسخی نیامد ({_short_error(e)})",
                      "اگر مشکل دائمی است توکن یا دسترسی سرور به شبکه را بررسی کنید")]
    if response.status_code == 200:
        try:
            username = (response.json().get("result") or {}).get("username") or "?"
        except Exception:
            username = "?"
        checks.append(Check("ربات‌ها", f"{label}: اتصال", OK, f"@{username}"))
    elif response.status_code in (401, 404):
        return [Check("ربات‌ها", f"{label}: اتصال", FAIL, f"توکن رد شد (HTTP {response.status_code})",
                      "توکن را از BotFather بگیرید و در Render بگذارید")]
    else:
        return [Check("ربات‌ها", f"{label}: اتصال", FAIL, f"HTTP {response.status_code}", "")]
    try:
        info = _get(f"{base}/getWebhookInfo")
        url = (info.json().get("result") or {}).get("url") if info.status_code == 200 else None
    except Exception:
        return checks
    if url:
        checks.append(Check("ربات‌ها", f"{label}: webhook", FAIL, "یک webhook تنظیم است",
                            "ربات با polling کار می‌کند و webhook مانع می‌شود؛ webhook را با deleteWebhook پاک کنید"))
    return checks


def _check_telegram():
    if not config.TELEGRAM_BOT_TOKEN:
        return [Check("ربات‌ها", "تلگرام", SKIP, "توکن تنظیم نشده")]
    return _bot_calls("تلگرام", f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}")


def _check_bale():
    if not config.BALE_BOT_TOKEN:
        return [Check("ربات‌ها", "بله", SKIP, "توکن تنظیم نشده")]
    return _bot_calls("بله", f"{config.BALE_API_BASE}/bot{config.BALE_BOT_TOKEN}")


# ---------------------------------------------------------------- Supabase (free live reads)
def _supabase_headers():
    return {"apikey": config.SUPABASE_KEY, "Authorization": f"Bearer {config.SUPABASE_KEY}"}


def _table_read(table, select):
    response = _get(f"{config.SUPABASE_URL}/rest/v1/{table}", headers=_supabase_headers(), params={"select": select, "limit": "1"})
    code = ""
    if response.status_code != 200:
        try:
            code = str((response.json() or {}).get("code") or "")
        except Exception:
            code = ""
    return response.status_code, code


def _check_supabase_table(table, lost, required):
    name = f"Supabase: {table}"
    try:
        status, code = _table_read(table, "*")
    except Exception as e:
        return Check("ذخیره‌سازی", name, FAIL, f"پاسخی نیامد ({_short_error(e)})", "آدرس SUPABASE_URL را بررسی کنید")
    if status == 200:
        extra = ""
        if table == "reminders":
            try:
                column_status, _ = _table_read(table, "repeat_rule")
            except Exception:
                column_status = 200
            if column_status == 400:
                return Check("ذخیره‌سازی", name, WARN, "ستون repeat_rule نیست",
                             "یادآور تکراری کار نمی‌کند؛ دستور alter table در docs/reminders.md را اجرا کنید")
            extra = "، ستون تکرار هست"
        return Check("ذخیره‌سازی", name, OK, "خواندن موفق" + extra)
    if code == "42501":
        return Check("ذخیره‌سازی", name, FAIL, "دسترسی service_role به جدول نیست",
                     f"خط grant از SQL این جدول اجرا نشده؛ SQL در docs/{_doc_of(table)}.md است")
    if status in (401, 403):
        return Check("ذخیره‌سازی", name, FAIL, f"کلید پذیرفته نشد (HTTP {status})",
                     "SUPABASE_KEY باید کلید secret باشد (sb_secret_…)، نه publishable؛ و جدول باید دسترسی service_role داشته باشد")
    if status == 404 or code == "PGRST205":
        return Check("ذخیره‌سازی", name, FAIL if required else WARN, "جدول ساخته نشده", f"{lost}؛ SQL آن در docs/{_doc_of(table)}.md است")
    return Check("ذخیره‌سازی", name, FAIL, f"HTTP {status}", "")


def _doc_of(table):
    return {"reminders": "reminders", "bridge_links": "bridge", "chat_settings": "settings", "notes": "notes", "expenses": "expenses"}[table]


def _supabase_checks():
    if not (config.SUPABASE_URL and config.SUPABASE_KEY):
        return [Check("ذخیره‌سازی", "Supabase", WARN, "تنظیم نشده؛ همه‌چیز فقط در حافظه است",
                      "SUPABASE_URL و SUPABASE_KEY را بگذارید تا یادآور و تنظیمات بعد از ری‌استارت بمانند")]
    if not config.SUPABASE_URL.startswith("https://"):
        return [Check("ذخیره‌سازی", "Supabase", FAIL, "آدرس https نیست", "SUPABASE_URL را اصلاح کنید")]
    bridge_needed = bool(config.BRIDGE_ENABLED and config.TELEGRAM_BOT_TOKEN and config.BALE_BOT_TOKEN)
    tables = [t for t in SUPABASE_TABLES if t[0] != "bridge_links" or bridge_needed]
    with ThreadPoolExecutor(max_workers=len(tables)) as pool:
        return list(pool.map(lambda item: _check_supabase_table(*item), tables))


def _check_supabase_write():
    """Write one throw-away row to ``chat_settings`` and delete it: proves the key may *write*, which a read cannot.

    The row's platform is ``selfcheck``; the settings loader skips unknown platforms, so even a failed delete changes nothing.
    """
    name = "Supabase: نوشتن و پاک‌کردن"
    if not (config.SUPABASE_URL.startswith("https://") and config.SUPABASE_KEY):
        return Check("ذخیره‌سازی", name, SKIP, "Supabase تنظیم نشده")
    url = f"{config.SUPABASE_URL}/rest/v1/chat_settings"
    headers = dict(_supabase_headers(), **{"Content-Type": "application/json"})
    row = {"platform": SENTINEL_PLATFORM, "chat_id": 0, "data": {}}
    try:
        written = _send("POST", url, headers=dict(headers, Prefer="resolution=merge-duplicates,return=minimal"),
                        params={"on_conflict": "platform,chat_id"}, json=row)
    except Exception as e:
        return Check("ذخیره‌سازی", name, FAIL, f"پاسخی نیامد ({_short_error(e)})", "")
    if written.status_code not in (200, 201, 204):
        if written.status_code == 404:
            return Check("ذخیره‌سازی", name, SKIP, "جدول chat_settings نیست (در بالا آمده)")
        try:
            code = str((written.json() or {}).get("code") or "")
        except Exception:
            code = ""
        hint = ("خط grant از SQL اجرا نشده؛ docs/settings.md" if code == "42501"
                else "SUPABASE_KEY باید کلید secret باشد و دسترسی نوشتن داشته باشد")
        return Check("ذخیره‌سازی", name, FAIL, f"نوشتن رد شد (HTTP {written.status_code})", hint)
    try:
        removed = _send("DELETE", url, headers=headers, params={"platform": f"eq.{SENTINEL_PLATFORM}", "chat_id": "eq.0"})
    except Exception as e:
        return Check("ذخیره‌سازی", name, WARN, f"نوشتن شد، پاک‌کردن پاسخ نداد ({_short_error(e)})", "ردیف آزمایشی بی‌ضرر است")
    if removed.status_code not in (200, 204):
        return Check("ذخیره‌سازی", name, WARN, f"نوشتن شد، پاک‌کردن رد شد (HTTP {removed.status_code})", "ردیف آزمایشی بی‌ضرر است")
    return Check("ذخیره‌سازی", name, OK, "نوشتن و پاک‌کردن موفق")


# ---------------------------------------------------------------- AI providers: free key and model-name checks
def _probe_keys(keys, request):
    """One request per key, in parallel -> ``[(status_code | exception type name, response | None)]``."""
    def one(key):
        try:
            response = request(key)
        except Exception as e:
            return _short_error(e), None
        return response.status_code, response

    with ThreadPoolExecutor(max_workers=max(1, len(keys))) as pool:
        return list(pool.map(one, keys))


def _keys_check(label, results, invalid_codes):
    """Summarise per-key probe results -> (Check, first good response or None). Keys are named by position only."""
    good = [r for status, r in results if status == 200]
    notes = []
    for index, (status, _) in enumerate(results, 1):
        if status == 200:
            continue
        if status in invalid_codes:
            what = "نامعتبر"
        elif status == 429:
            what = "محدودیت نرخ"
        else:
            what = f"HTTP {status}" if isinstance(status, int) else status
        notes.append(f"کلید {index}: {what}")
    detail = f"{len(good)} از {len(results)} کلید معتبر" + (f" ({'، '.join(notes)})" if notes else "")
    if not notes:
        return Check("هوش مصنوعی", f"{label}: کلیدها", OK, detail), good[0]
    status = WARN if good else FAIL
    hint = "کلید نامعتبر را از کنسول همان سرویس دوباره بسازید و جایگزین کنید" if any("نامعتبر" in n for n in notes) else ""
    return Check("هوش مصنوعی", f"{label}: کلیدها", status, detail, hint), (good[0] if good else None)


def _model_ids(response):
    try:
        data = response.json().get("data")
        return {item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)}
    except Exception:
        return set()


def _models_check(label, wanted, available, env_hint):
    """``wanted``: {ENV_NAME: model name}. Fails for a name the provider does not list, and shows some real names."""
    missing = [env for env, model in wanted.items() if model not in available]
    detail = "، ".join(f"{env} {'✓' if env not in missing else '✗ ' + wanted[env]}" for env in wanted)
    if not missing:
        return Check("هوش مصنوعی", f"{label}: نام مدل‌ها", OK, detail)
    sample = "، ".join(sorted(available)[:MODEL_LIST_HINT_ITEMS])
    return Check("هوش مصنوعی", f"{label}: نام مدل‌ها", FAIL, detail,
                 f"این نام در فهرست سرویس نیست؛ {env_hint} را اصلاح کنید. نمونه نام‌های موجود: {sample}")


def _check_groq():
    keys = config.api_keys("groq")
    if not keys:
        return [Check("هوش مصنوعی", "Groq", SKIP, "کلیدی تنظیم نشده")]
    results = _probe_keys(keys, lambda key: _get(GROQ_MODELS_URL, headers={"Authorization": f"Bearer {key}"}))
    check, good = _keys_check("Groq", results, (401, 403))
    checks = [check]
    if good is not None:
        ids = _model_ids(good)
        if ids:
            checks.append(_models_check("Groq", {"MODEL_FAST": config.MODEL_FAST, "MODEL_SMART": config.MODEL_SMART}, ids,
                                        "MODEL_FAST یا MODEL_SMART"))
    return checks


def _gemini_headers(key):
    return {"x-goog-api-key": key}


def _model_path_ok(name):
    return bool(name) and all(ch.isalnum() or ch in "._-" for ch in name)


def _check_gemini():
    keys = config.api_keys("gemini")
    if not keys:
        return [Check("هوش مصنوعی", "Gemini", SKIP, "کلیدی تنظیم نشده")]
    results = _probe_keys(keys, lambda key: _get(GEMINI_MODELS_URL, headers=_gemini_headers(key), params={"pageSize": "1"}))
    check, good = _keys_check("Gemini", results, (400, 401, 403))
    checks = [check]
    if good is None:
        return checks
    working_key = keys[[r is good for _, r in results].index(True)]
    wanted = {"MODEL_GEMINI": config.MODEL_GEMINI, "MODEL_TTS": config.MODEL_TTS}

    def exists(item):
        env, model = item
        name = model.removeprefix("models/")
        if not _model_path_ok(name):
            return env, "bad"
        try:
            return env, _get(f"{GEMINI_MODELS_URL}/{name}", headers=_gemini_headers(working_key)).status_code
        except Exception as e:
            return env, _short_error(e)

    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        answers = dict(pool.map(exists, wanted.items()))
    detail = "، ".join(f"{env} {'✓' if answers[env] == 200 else '✗ ' + wanted[env]}" for env in wanted)
    if all(answer == 200 for answer in answers.values()):
        checks.append(Check("هوش مصنوعی", "Gemini: نام مدل‌ها", OK, detail))
    else:
        hint = "این نام در فهرست گوگل نیست؛ متغیر را اصلاح کنید (نام دقیق را از ai.google.dev/gemini-api/docs/models ببینید)"
        status = FAIL
        if not any(answer in (404, "bad") for answer in answers.values()):      # nothing certain: a 5xx or a network error
            status, hint = WARN, "پاسخ قطعی نیامد؛ بعداً دوباره امتحان کنید"
        checks.append(Check("هوش مصنوعی", "Gemini: نام مدل‌ها", status, detail, hint))
    return checks


def _check_fallback():
    keys = config.api_keys("fallback")
    if not keys:
        return [Check("هوش مصنوعی", "سرویس جایگزین", SKIP, "کلیدی تنظیم نشده")]
    if not config.FALLBACK_BASE_URL.startswith("https://"):
        return [Check("هوش مصنوعی", "سرویس جایگزین", FAIL, "FALLBACK_BASE_URL https نیست", "آدرس را اصلاح کنید")]
    label = config.FALLBACK_LABEL or "جایگزین"
    results = _probe_keys(keys, lambda key: _get(f"{config.FALLBACK_BASE_URL.rstrip('/')}/models",
                                                 headers={"Authorization": f"Bearer {key}"}))
    if all(status in (404, 405) for status, _ in results):
        return [Check("هوش مصنوعی", f"{label}", SKIP, "این سرویس فهرست مدل‌ها را نمی‌دهد؛ فقط آزمایش کامل (full) آن را می‌سنجد")]
    check, good = _keys_check(label, results, (401, 403))
    checks = [check]
    if good is not None:
        ids = _model_ids(good)
        if ids and config.MODEL_FALLBACK not in ids:
            checks.append(Check("هوش مصنوعی", f"{label}: نام مدل", WARN, f"MODEL_FALLBACK ✗ {config.MODEL_FALLBACK}",
                                "در فهرست سرویس دیده نشد (بعضی سرویس‌ها نام‌های ویژه می‌پذیرند)؛ اگر خطا داد اصلاحش کنید"))
        elif ids:
            checks.append(Check("هوش مصنوعی", f"{label}: نام مدل", OK, "MODEL_FALLBACK ✓"))
    return checks


# ---------------------------------------------------------------- this machine
def _check_ffmpeg():
    path = tts_service.ffmpeg_path()
    if path:
        return Check("سرور", "ffmpeg", OK, "ویس به‌صورت پیام صوتی (OGG) فرستاده می‌شود")
    return Check("سرور", "ffmpeg", WARN, "پیدا نشد؛ صدا به‌صورت فایل WAV (حجیم‌تر) فرستاده می‌شود",
                 "بسته‌ی imageio-ffmpeg را در requirements نگه دارید")


def _rss_megabytes():
    with open("/proc/self/status", encoding="ascii", errors="replace") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    raise OSError("VmRSS not found")


def _check_memory():
    try:
        megabytes = _rss_megabytes()
    except Exception:
        return Check("سرور", "حافظه", SKIP, "خواندنش ممکن نبود")
    if megabytes >= MEMORY_WARN_MB:
        return Check("سرور", "حافظه", WARN, f"{megabytes} مگابایت از ۵۱۲ (پلن رایگان)", "نزدیک سقف است؛ ربات ممکن است ری‌استارت شود")
    return Check("سرور", "حافظه", OK, f"{megabytes} مگابایت از ۵۱۲")


def _check_threads():
    names = {t.name for t in threading.enumerate() if t.is_alive()}
    missing = []
    if "reminders" not in names:
        missing.append("یادآور")
    if config.BALE_BOT_TOKEN and "bale-polling" not in names:
        missing.append("بله (polling)")
    if missing:
        return Check("سرور", "رشته‌های پس‌زمینه", FAIL, "متوقف: " + "، ".join(missing),
                     "ربات را ری‌استارت کنید و خطاها را ببینید:\n`/admin errors`")
    active = "یادآور" + ("، بله" if config.BALE_BOT_TOKEN else "")
    return Check("سرور", "رشته‌های پس‌زمینه", OK, active + " فعال")


def _duration(seconds):
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    return (f"{days} روز " if days else "") + (f"{hours} ساعت " if hours else "") + f"{minutes} دقیقه"


def _check_uptime():
    return Check("سرور", "زمان فعالیت", OK, _duration(stats.snapshot().uptime))


def _check_recent_errors():
    count = len(stats.recent_errors(100))
    if count:
        return Check("سرور", "خطاهای ثبت‌شده", WARN, f"{count} مورد از شروع", "جزئیات را ببینید:\n`/admin errors`")
    return Check("سرور", "خطاهای ثبت‌شده", OK, "هیچ")


def versions_line():
    parts = [f"python {py_platform.python_version()}"]
    for package in PACKAGES:
        try:
            parts.append(f"{package}=={importlib.metadata.version(package)}")
        except Exception:
            parts.append(f"{package}: ?")
    return "\n".join(parts)


# ---------------------------------------------------------------- the checks that spend a little quota
def _check_provider_keys(provider):
    from core.admin import provider_label    # late: core.admin imports this module
    label = provider_label(provider)
    results = key_check.check_keys(provider)
    if not results:
        return Check("کلیدها", label, SKIP, "کلیدی تنظیم نشده")
    good = [r for r in results if r.error is None and r.failure is None]
    bad = [r for r in results if r not in good]
    detail = f"{len(good)} از {len(results)} کلید سالم"
    if not bad:
        return Check("کلیدها", label, OK, detail)
    notes = []
    for result in bad:
        what = result.error or (result.failure.kind if result.failure else "?")
        notes.append(f"کلید {result.index + 1}: {what}")
    status = FAIL if not good else WARN
    return Check("کلیدها", label, status, detail + " (" + "، ".join(notes) + ")", "جزئیات:\n`/admin keys`")


def _check_speech():
    try:
        voice = tts_service.make_voice("سلام")
    except Exception as e:
        message = getattr(e, "args", [""])[0] if type(e).__name__ == "ToolError" else _short_error(e)
        return Check("کلیدها", "ساخت صدا (Gemini)", FAIL, str(message)[:120], "علت دقیق در لاگ Render با عبارت Gemini TTS failed پیدا می‌شود")
    kind = "پیام صوتی" if voice.kind == "voice" else "فایل WAV"
    return Check("کلیدها", "ساخت صدا (Gemini)", OK, f"{len(voice.data) // 1024} کیلوبایت، {kind}")


# ---------------------------------------------------------------- running them
def _free_jobs():
    return [_check_allow_list, _check_admins, _check_timezone, _check_urls, _check_keys_configured,
            _check_telegram, _check_bale, _supabase_checks, _check_supabase_write,
            _check_groq, _check_gemini, _check_fallback,
            _check_ffmpeg, _check_memory, _check_threads, _check_uptime, _check_recent_errors]


def _full_jobs():
    jobs = []
    for provider in key_check.PROVIDERS:
        jobs.append(lambda p=provider: _check_provider_keys(p))
    jobs.append(_check_speech)
    return jobs


def _flatten(value):
    return list(value) if isinstance(value, list) else [value]


def run(full=False):
    """Run every check -> list of ``Check`` (never raises). Each check has its own deadline, counted from the start."""
    jobs = [(job, CHECK_DEADLINE_SECONDS) for job in _free_jobs()]
    if full:
        jobs += [(job, FULL_DEADLINE_SECONDS) for job in _full_jobs()]
    results = []
    pool = ThreadPoolExecutor(max_workers=max(1, len(jobs)), thread_name_prefix="selfcheck")
    try:
        started = time.monotonic()
        futures = [(pool.submit(job), job, limit) for job, limit in jobs]
        for future, job, limit in futures:
            label = getattr(job, "__name__", "check").lstrip("_").replace("_", " ")
            try:
                results.extend(_flatten(future.result(timeout=max(0.0, started + limit - time.monotonic()))))
            except FutureTimeout:
                results.append(Check("خطا", label, FAIL, "پاسخ نداد (timeout)", "سرویس مربوط کند یا قطع است"))
            except Exception as e:
                log.warning("[selfcheck] %s failed: %s", label, _short_error(e))
                results.append(Check("خطا", label, FAIL, f"خطای داخلی ({_short_error(e)})", ""))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def _line(check):
    text = f"{ICONS[check.status]} {check.name}: {check.detail}"
    if check.hint and check.status in (WARN, FAIL):
        text += f"\n   ↳ {check.hint}"
    return text


def _rtl(text):
    """Start every Persian/mixed line with the right-to-left mark. A line whose first word is Latin (``ffmpeg: …``,
    ``Supabase: …``) would otherwise be laid out left-to-right and look scrambled. Command lines stay as they are: they
    are code to copy and must read left-to-right."""
    return "\n".join(line if (not line.strip() or line.startswith("`/")) else RLM + line for line in text.split("\n"))


def report(checks, full=False):
    """The Persian message: a summary, then problems (with what to do), then what is fine."""
    counts = {status: sum(1 for c in checks if c.status == status) for status in (OK, WARN, FAIL, SKIP)}
    head = f"نتیجه‌ی خودآزمایی{' (کامل)' if full else ''}: {counts[OK]} سالم"
    for status, word in ((WARN, "هشدار"), (FAIL, "خطا"), (SKIP, "ردشده")):
        if counts[status]:
            head += f"، {counts[status]} {word}"
    lines = [head]
    for status in (FAIL, WARN):
        for check in checks:
            if check.status == status:
                lines.append(_line(check))
    oks = [c for c in checks if c.status == OK]
    if oks:
        lines.append("")
        lines.extend(_line(c) for c in oks)
    skipped = [c for c in checks if c.status == SKIP]
    if skipped:
        lines.append("")
        lines.extend(_line(c) for c in skipped)
    if not full:
        lines.append("")
        lines.append("آزمایش واقعی با مصرف کمی سهمیه (هر کلید و ساخت صدا):\n`/admin selfcheck full`")
    body = _rtl("\n".join(lines))
    versions = "\n\n" + RLM + "نسخه‌ها:\n" + versions_line()      # package names and versions are data: left-to-right
    text = redact_secrets(body + versions)
    if len(text) > REPORT_MAX_CHARS:
        text = text[:REPORT_MAX_CHARS - 1].rstrip() + "…"
    return text


def handle(args):
    """``/admin selfcheck [full]`` -> reply text."""
    if args and (len(args) > 1 or args[0].lower() != "full"):
        return USAGE
    full = bool(args)
    return report(run(full=full), full=full)


USAGE = "طرز استفاده:\n`/admin selfcheck`\n`/admin selfcheck full`"
