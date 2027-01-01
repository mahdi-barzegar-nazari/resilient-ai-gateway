"""Reading and showing the time of a reminder: ``/remind 30m text``, ``/remind فردا 9:00 text``, ``/remind 1405/10/05 18:30 text``.

Pure functions, no network and no clock of their own: ``parse_when`` receives ``now`` (an aware datetime in the reminder time
zone) and returns an aware datetime plus the rest of the text. Jalali (Persian) dates are converted with the standard 33-year
arithmetic, which is exact for the years the bot will ever see (1300-1700).
"""
import logging
import re
from datetime import date as _date_cls, datetime, timedelta, timezone

import config
from utils import limits

log = logging.getLogger(__name__)

TEHRAN_OFFSET = timezone(timedelta(hours=3, minutes=30), "Asia/Tehran")  # Iran has had no daylight saving since 2022

USAGE = (
    "⏰ روش استفاده:\n"
    "`/remind 30m تماس با علی`\n"
    "`/remind 2 ساعت دیگه قرص`\n"
    "`/remind 18:30 جلسه`\n"
    "`/remind فردا 9:00 تحویل تمرین`\n"
    "`/remind 1405/10/05 18:30 تولد مامان`\n"
    "تکرارشونده:\n"
    "`/remind هر روز 8:00 قرص`\n"
    "`/remind هر شنبه 9:00 جلسه`\n"
    "`/remind هر 2 ساعت آب`\n"
    "واحدها: m (دقیقه)، h (ساعت)، d (روز)، w (هفته) یا فارسی. ساعت به وقت تهران است."
)

_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_LETTERS = str.maketrans({"ي": "ی", "ك": "ک", "‌": " ", "‏": "", "‎": ""})
_PERSIAN_OUT = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

_UNITS = {
    "دقیقه": 60, "دقیقه‌": 60, "دقایق": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "m": 60, "د": 60,
    "ساعت": 3600, "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "روز": 86400, "d": 86400, "day": 86400, "days": 86400,
    "هفته": 604800, "w": 604800, "week": 604800, "weeks": 604800,
}
_UNIT_ALTERNATIVES = "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True))
_REL_LEAD = re.compile(r"^(?:بعد\s+از\s+|in\s+|after\s+)", re.I)
_REL_PAIR = re.compile(rf"^\s*(?:و\s+|and\s+)?(\d+(?:\.\d+)?)\s*({_UNIT_ALTERNATIVES})(?![^\W\d_])", re.I)
_REL_TAIL = re.compile(r"^\s*(?:دیگه|دیگر|بعد|later|from\s+now)(?![^\W\d_])", re.I)

_DAY_WORDS = {"امروز": 0, "today": 0, "فردا": 1, "tomorrow": 1, "پس‌فردا": 2, "پس فردا": 2, "پسفردا": 2}
_DATE = re.compile(r"^\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)")
_DAY_WORD = re.compile(r"^\s*(امروز|today|فردا|tomorrow|پس\s*فردا|پسفردا)(?![^\W\d_])", re.I)
_CLOCK = re.compile(
    r"^\s*(?:(ساعت|at)\s*)?(\d{1,2})(?::(\d{2}))?"
    r"(?:\s*(صبح|ظهر|عصر|بعد\s*از\s*ظهر|بعدازظهر|شب|am|pm)(?![^\W\d_]))?", re.I,
)
_PM_WORDS = ("عصر", "بعد", "شب", "pm")

WEEKDAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")  # datetime.weekday(): Monday = 0
JALALI_MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")


class WhenError(ValueError):
    """The time part could not be read or is not allowed; the message is user-safe Persian."""


def normalize(text):
    return (text or "").translate(_PERSIAN_DIGITS).translate(_LETTERS).strip()


def digits_fa(text):
    return str(text).translate(_PERSIAN_OUT)


def get_tz():
    """The reminder time zone (``REMINDER_TZ``). Falls back to the fixed Tehran offset when tzdata is missing."""
    name = config.REMINDER_TZ
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        if name != "Asia/Tehran":
            log.warning("Time zone %r is not available here; reminders use Asia/Tehran", name)
        return TEHRAN_OFFSET


# ---------------------------------------------------------------- Jalali <-> Gregorian
def gregorian_to_jalali(gy, gm, gd):
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    if gy > 1600:
        jy, gy = 979, gy - 1600
    else:
        jy, gy = 0, gy - 621
    gy2 = gy + 1 if gm > 2 else gy
    days = 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 - 80 + gd + g_d_m[gm - 1]
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def jalali_to_gregorian(jy, jm, jd):
    if jy > 979:
        gy, jy = 1600, jy - 979
    else:
        gy = 621
    days = (365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + 78 + jd
            + ((jm - 1) * 31 if jm < 7 else ((jm - 7) * 30 + 186)))
    gy += 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    month_days = (0, 31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    gm = 1
    while gm < 13 and gd > month_days[gm]:
        gd -= month_days[gm]
        gm += 1
    return gy, gm, gd


# ---------------------------------------------------------------- parsing
def _parse_relative(s):
    """``(seconds, rest)`` for "30m", "2 ساعت دیگه", "1h30m", "in 2 hours"; ``None`` when ``s`` does not start that way."""
    rest = _REL_LEAD.sub("", s, count=1)
    total, found = 0.0, False
    while True:
        m = _REL_PAIR.match(rest)
        if not m:
            break
        total += float(m.group(1)) * _UNITS[m.group(2).lower()]
        rest, found = rest[m.end():], True
    if not found:
        return None
    tail = _REL_TAIL.match(rest)
    if tail:
        rest = rest[tail.end():]
    return total, rest.strip()


def _read_clock(rest):
    """``(hour, minute, rest)`` for a clock time at the start of ``rest`` ("18:30", "ساعت 8 شب", "at 7 am"), else ``None``.

    A bare number is not a time: it needs a colon, "ساعت"/"at" or a period word. ``WhenError`` for an impossible time.
    """
    c = _CLOCK.match(rest)
    if not c or not (c.group(1) or c.group(3) or c.group(4)):
        return None
    hour, minute = int(c.group(2)), int(c.group(3) or 0)
    period = (c.group(4) or "").lower()
    if period:
        if hour > 12 or hour == 0 and not period.startswith(("am", "صبح")):
            raise WhenError("ساعت نامعتبر است.")
        if period.startswith(_PM_WORDS):
            hour = 0 if (hour == 12 and period.startswith("شب")) else (hour + 12 if hour < 12 else hour)
        elif period.startswith("ظهر"):
            hour = 12 if hour in (12, 0) else (hour + 12 if hour < 6 else hour)
        elif hour == 12:  # صبح / am
            hour = 0
    if hour > 23 or minute > 59:
        raise WhenError("ساعت نامعتبر است.")
    return hour, minute, rest[c.end():].strip()


def _parse_absolute(s, now):
    """``(datetime, rest)`` for "18:30", "فردا 9:00", "ساعت 8 شب", "1405/10/05 18:30"; ``None`` when it is not a clock time."""
    rest = s
    date, explicit = None, False  # explicit: the text names the day ("فردا", a date), so a passed time is an error, not "tomorrow"
    offset_days = 0
    m = _DATE.match(rest)
    if m:
        try:
            date = _date_from_parts(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            raise WhenError("تاریخ نامعتبر است.")
        rest, explicit = rest[m.end():], True
    else:
        m = _DAY_WORD.match(rest)
        if m:
            word = re.sub(r"\s+", " ", m.group(1).lower())
            offset_days = _DAY_WORDS.get(word, 2 if word.startswith("پس") else 0)
            rest, explicit = rest[m.end():], True
    clock = _read_clock(rest)
    if clock is None:
        return None  # "3 apples": a bare number is not a time
    hour, minute, rest = clock
    if date is None:
        date = now.date() + timedelta(days=offset_days)
    due = datetime(date.year, date.month, date.day, hour, minute, tzinfo=now.tzinfo)
    if due <= now:
        if explicit:
            raise WhenError("این زمان گذشته است.")
        due += timedelta(days=1)  # a bare "18:30" said after 18:30 means tomorrow
    return due, rest


def _date_from_parts(y, mo, d):
    """A ``date`` from "2026-12-26" (Gregorian) or "1405/10/05" (a year below 1700 is Jalali). ``ValueError`` when it does not exist."""
    if y < 1700:
        if not (1300 <= y and 1 <= mo <= 12 and 1 <= d <= (31 if mo <= 6 else 30)):
            raise ValueError("bad Jalali date")
        gy, gm, gd = jalali_to_gregorian(y, mo, d)
        if gregorian_to_jalali(gy, gm, gd) != (y, mo, d):  # 30 Esfand of a common year
            raise ValueError("bad Jalali date")
        return _date_cls(gy, gm, gd)
    return _date_cls(y, mo, d)


def parse_when(arg, now):
    """Split ``arg`` into the moment and the reminder text. Raises ``WhenError`` with a user-safe message."""
    s = normalize(arg)
    if not s:
        raise WhenError(USAGE)
    relative = _parse_relative(s)
    if relative is not None:
        seconds, text = relative
        if seconds < 60:
            raise WhenError("کمترین فاصله یک دقیقه است.")
        return now + timedelta(seconds=seconds), text
    absolute = _parse_absolute(s, now)
    if absolute is not None:
        return absolute
    raise WhenError("زمان را نفهمیدم.\n\n" + USAGE)


# ---------------------------------------------------------------- showing
def format_when(due):
    """"یکشنبه ۱۴۰۵/۱۰/۰۵ (۲۰۲۶-۱۲-۲۶) ساعت ۱۸:۳۰": the Jalali date first, the Gregorian one for checking."""
    jy, jm, jd = gregorian_to_jalali(due.year, due.month, due.day)
    text = f"{WEEKDAYS[due.weekday()]} {jy}/{jm:02d}/{jd:02d} ({due:%Y-%m-%d}) ساعت {due:%H:%M}"
    return digits_fa(text)


def format_delta(seconds):
    """"۲ ساعت و ۱۰ دقیقه" for a positive number of seconds (days, hours, minutes; at least one minute)."""
    minutes = max(1, int(seconds // 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{n} {name}" for n, name in ((days, "روز"), (hours, "ساعت"), (minutes, "دقیقه")) if n]
    return digits_fa(" و ".join(parts))


# ---------------------------------------------------------------- repeating reminders
# A rule is a short string kept next to the reminder:  "d@08:00" every day at 08:00 local time,  "w5@09:00" every week on
# weekday 5 (datetime.weekday(): Monday = 0, so 5 = Saturday) at 09:00,  "i@120" every 120 minutes from the previous due time.
_EVERY = re.compile(r"^\s*(?:هر|every|each)(?![^\W\d_])\s*", re.I)
_WEEKDAY_WORDS = (
    (r"سه\s*شنبه|tue(?:sday)?s?", 1), (r"چهار\s*شنبه|wed(?:nesday)?s?", 2), (r"پنج\s*شنبه|thu(?:rsday)?s?", 3),
    (r"یک\s*شنبه|sun(?:day)?s?", 6), (r"دو\s*شنبه|mon(?:day)?s?", 0), (r"جمعه|fri(?:day)?s?", 4), (r"شنبه|sat(?:urday)?s?", 5),
)
_WEEKDAY_RE = re.compile(r"^\s*(?:" + "|".join(f"({pattern})" for pattern, _ in _WEEKDAY_WORDS) + r")(?![^\W\d_])", re.I)
_PERIOD_WORD = re.compile(rf"^\s*({_UNIT_ALTERNATIVES}|daily|weekly|hourly)(?![^\W\d_])", re.I)
_PERIOD_SECONDS = {**_UNITS, "daily": 86400, "weekly": 604800, "hourly": 3600}


def describe_repeat(rule):
    """"هر روز ساعت ۰۸:۰۰", "هر شنبه ساعت ۰۹:۰۰", "هر ۲ ساعت": the rule in words."""
    kind, _, value = rule.partition("@")
    if kind == "d":
        return digits_fa(f"هر روز ساعت {value}")
    if kind.startswith("w"):
        return digits_fa(f"هر {WEEKDAYS[int(kind[1:])]} ساعت {value}")
    minutes = int(value)
    if minutes % 10080 == 0:
        return digits_fa("هر هفته" if minutes == 10080 else f"هر {minutes // 10080} هفته")
    if minutes % 1440 == 0:
        return digits_fa("هر روز" if minutes == 1440 else f"هر {minutes // 1440} روز")
    if minutes % 60 == 0:
        return digits_fa("هر ساعت" if minutes == 60 else f"هر {minutes // 60} ساعت")
    return digits_fa(f"هر {minutes} دقیقه")


def repeat_interval_minutes(rule):
    """The interval of an ``i@`` rule in minutes, else ``None`` (clock-based rules have no fixed length)."""
    kind, _, value = rule.partition("@")
    return int(value) if kind == "i" else None


def next_occurrence(rule, after, base=None):
    """The first moment strictly after ``after`` that ``rule`` names. ``after`` is aware; its zone is the zone of the clock rules.

    An interval rule counts from ``base`` (the previous due time, default ``after``) in whole steps, so a late delivery does not
    shift the schedule and a long outage does not produce a burst of missed reminders.
    """
    kind, _, value = rule.partition("@")
    if kind == "i":
        step = timedelta(minutes=int(value))
        base = base or after
        return base + step * (int((after - base) / step) + 1)
    hour, minute = (int(part) for part in value.split(":"))
    day = after.date()
    for _ in range(8):
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=after.tzinfo)
        if candidate > after and (kind == "d" or candidate.weekday() == int(kind[1:])):
            return candidate
        day += timedelta(days=1)
    raise ValueError(f"bad repeat rule {rule!r}")


def valid_rule(rule):
    """True for a well-formed rule string (what the store may hand back)."""
    try:
        next_occurrence(rule, datetime(2026, 1, 1, tzinfo=timezone.utc))
        return True
    except (ValueError, TypeError, IndexError):
        return False


def _repeat_clock(rest, kind):
    """The clock part of "هر روز 8:00" / "هر شنبه 9:00": the rule string and the rest of the text."""
    clock = _read_clock(rest)
    if clock is None:
        raise WhenError("ساعت را هم بنویسید؛ مثلاً:\n`/remind هر روز 8:00 قرص`")
    hour, minute, rest = clock
    return f"{kind}@{hour:02d}:{minute:02d}", rest


def parse_request(arg, now):
    """``(due, text, rule)``: like ``parse_when``, plus repeating requests ("هر روز 8:00 قرص", "هر 2 ساعت آب", "every sat 9:00 x").

    ``rule`` is ``None`` for a one-off reminder. For a repeating one ``due`` is its first occurrence. ``WhenError`` otherwise.
    """
    s = normalize(arg)
    every = _EVERY.match(s)
    if not every:
        due, text = parse_when(arg, now)
        return due, text, None
    rest = s[every.end():]
    minimum = 1 if limits.unlimited() else max(1, int(config.REMINDER_MIN_REPEAT_MINUTES))   # an admin may repeat every minute

    def interval(minutes, text):
        if minutes < minimum:
            raise WhenError(f"کمترین فاصله‌ی تکرار {digits_fa(minimum)} دقیقه است.")
        if minutes != int(minutes):
            raise WhenError("فاصله‌ی تکرار باید عدد صحیح دقیقه باشد.")
        minutes = int(minutes)
        return now + timedelta(minutes=minutes), text.strip(), f"i@{minutes}"

    # "هر 2 ساعت آب"
    m = _REL_PAIR.match(rest)
    if m:
        return interval(float(m.group(1)) * _UNITS[m.group(2).lower()] / 60, rest[m.end():])
    # "هر شنبه 9:00 جلسه"
    w = _WEEKDAY_RE.match(rest)
    if w:
        weekday = next(day for (_, day), group in zip(_WEEKDAY_WORDS, w.groups(), strict=True) if group)
        rule, text = _repeat_clock(rest[w.end():], f"w{weekday}")
        return next_occurrence(rule, now), text, rule
    # "هر روز 8:00 قرص", "هر هفته 9:00 x", "هر ساعت آب", "every day"
    p = _PERIOD_WORD.match(rest)
    if p:
        seconds = _PERIOD_SECONDS[p.group(1).lower()]
        after = rest[p.end():]
        has_clock = _read_clock(after) is not None
        if seconds == 86400 and has_clock:
            rule, text = _repeat_clock(after, "d")
            return next_occurrence(rule, now), text, rule
        if seconds == 604800 and has_clock:
            rule, text = _repeat_clock(after, f"w{now.weekday()}")
            return next_occurrence(rule, now), text, rule
        return interval(seconds / 60, after)
    raise WhenError("تکرار را نفهمیدم.\n\n" + USAGE)
