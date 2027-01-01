"""A small expense book: ``/spent 45k food lunch`` saves, ``/report`` sums up, ``/spent_del`` deletes. No AI call.

``/spent <amount> [category] [note]``: the amount may be written ``45000``, ``45,000``, ``45k``, ``45 هزار``, ``1.5 میلیون``
(a currency word such as ``تومان`` after it is ignored); the first word after it is the category, the rest is the note. The currency
is only a label (``EXPENSE_CURRENCY``): amounts are whole numbers. ``/report`` sums the current Jalali month by category;
``/report today|week|1405/09`` choose another range. A row belongs to one chat of one platform. Without Supabase the book lives in
memory and every reply says so.
"""
import logging
import re
import time
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import config
from core.errors import ToolError
from services import reminder_time
from services.expense_store import StoreError, make_store
from utils import limits
from utils.security import redact_secrets

log = logging.getLogger(__name__)

COMMANDS = ("spent", "spent_del", "report")
# A menu button that asked for text: the pending tool name -> the command that handles the text that arrives.
PENDING_TOOLS = {"spent": "spent", "spent_del": "spent_del", "report_for": "report"}
STORE_DOWN_TEXT = "ذخیره‌سازی هزینه‌ها الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید."
NOT_PERSISTENT_NOTE = "⚠️ ذخیره‌سازی پایدار تنظیم نشده؛ هزینه‌ها با ری‌استارت ربات پاک می‌شوند."
SPENT_USAGE = "مبلغ، دسته و توضیح را بنویسید:\n`/spent 45k غذا ناهار با علی`\nمبلغ به شکل 45000 ،45,000 ،45k یا «45 هزار» هم درست است."
DEL_USAGE = "شماره‌ی هزینه را بنویسید:\n`/spent_del 12`\nیا آخرین مورد:\n`/spent_del last`"
NO_EXPENSES = "هنوز هزینه‌ای ثبت نکرده‌اید. برای ثبت:\n`/spent 45k غذا ناهار`"
DEFAULT_CATEGORY = "متفرقه"
CATEGORY_MAX_CHARS = 20
NOTE_MAX_CHARS = 120
AMOUNT_MAX = 10 ** 12
CATEGORIES_SHOWN = 8
LAST_SHOWN = 8
RANGE_USAGE = "بازه را این‌طور بنویسید:\n`/report`\n`/report today`\n`/report week`\n`/report 1405/09`"

_UNITS = {"k": 10 ** 3, "هزار": 10 ** 3, "m": 10 ** 6, "میلیون": 10 ** 6, "b": 10 ** 9, "میلیارد": 10 ** 9}
_AMOUNT = re.compile(r"^(\d+(?:\.\d+)?)(k|m|b|هزار|میلیون|میلیارد)?$", re.I)
_FILLER = ("تومان", "تومن", "toman", "tmn", "ریال")
_SEPARATORS = str.maketrans("", "", ",٬،_")


def _fold(text):
    return reminder_time.normalize(text.translate(_SEPARATORS))


def parse_spent(arg):
    """``(amount, category, note)`` from the text after ``/spent``; ``ToolError`` with a Persian reason when it cannot be read."""
    words = (arg or "").split()
    if not words:
        raise ToolError(SPENT_USAGE)
    first = _fold(words[0])
    match = _AMOUNT.match(first.lower() if first.isascii() else first)
    if not match:
        raise ToolError(SPENT_USAGE)
    rest = words[1:]
    unit = match.group(2)
    if unit is None and rest and _fold(rest[0]).lower() in _UNITS:
        unit, rest = _fold(rest[0]).lower(), rest[1:]
    if rest and _fold(rest[0]).lower() in _FILLER:
        rest = rest[1:]
    if unit is None and "." in match.group(1):
        raise ToolError("مبلغ اعشاری فقط با واحد درست است، مثلاً «1.5 میلیون» یا 1.5k؛ وگرنه عدد کامل بنویسید.")
    try:
        value = Decimal(match.group(1)) * (_UNITS[unit.lower()] if unit else 1)
    except (InvalidOperation, KeyError):
        raise ToolError(SPENT_USAGE) from None
    amount = int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if amount < 1:
        raise ToolError("مبلغ باید بیشتر از صفر باشد.")
    if amount > AMOUNT_MAX:
        raise ToolError("این مبلغ خیلی بزرگ است؛ دوباره بررسی کنید.")
    category = rest[0] if rest else DEFAULT_CATEGORY
    note = " ".join(rest[1:])
    if len(category) > CATEGORY_MAX_CHARS:
        raise ToolError(f"نام دسته بلند است (حداکثر {reminder_time.digits_fa(CATEGORY_MAX_CHARS)} نویسه). اول مبلغ، بعد یک کلمه برای دسته:\n"
                        "`/spent 45k غذا ناهار`")
    if len(note) > NOTE_MAX_CHARS:
        raise ToolError(f"توضیح بلند است (حداکثر {reminder_time.digits_fa(NOTE_MAX_CHARS)} نویسه).")
    return amount, category, note


def money(amount):
    """``۴۵٬۰۰۰ تومان``"""
    return reminder_time.digits_fa(f"{amount:,}").replace(",", "٬") + " " + config.EXPENSE_CURRENCY


def _jalali(day):
    jy, jm, jd = reminder_time.gregorian_to_jalali(day.year, day.month, day.day)
    return reminder_time.digits_fa(f"{jy}/{jm:02d}/{jd:02d}")


def parse_range(arg, today):
    """``(title, start, end)`` with ``start <= day < end`` for ``/report``'s argument; ``ToolError`` when it is not a range."""
    word = reminder_time.normalize(arg or "").lower().replace("-", "/")
    if word in ("today", "امروز"):
        return "امروز", today, today + timedelta(days=1)
    if word in ("week", "هفته"):
        return "۷ روز اخیر", today - timedelta(days=6), today + timedelta(days=1)
    jy, jm, _ = reminder_time.gregorian_to_jalali(today.year, today.month, today.day)
    if word:
        match = re.fullmatch(r"(?:(\d{4})/)?(\d{1,2})", word)
        if not match:
            raise ToolError(RANGE_USAGE)
        jy, jm = int(match.group(1) or jy), int(match.group(2))
        if not (1 <= jm <= 12 and 1300 <= jy <= 1600):
            raise ToolError(RANGE_USAGE)
    ny, nm = (jy + 1, 1) if jm == 12 else (jy, jm + 1)
    start, end = (date(*reminder_time.jalali_to_gregorian(y, m, 1)) for y, m in ((jy, jm), (ny, nm)))
    return reminder_time.digits_fa(f"{reminder_time.JALALI_MONTHS[jm - 1]} {jy}"), start, end


class ExpenseService:
    def __init__(self, store=None, clock=time.time):
        self.store = store if store is not None else make_store()
        self.clock = clock

    @property
    def persistent(self):
        return bool(getattr(self.store, "persistent", False))

    def today(self):
        return datetime.fromtimestamp(self.clock(), reminder_time.get_tz()).date()

    def _guard(self, call, *args):
        try:
            return call(*args)
        except StoreError as e:
            log.warning("Expense store: %s", redact_secrets(e))
            raise ToolError(STORE_DOWN_TEXT) from None

    def add(self, platform, chat_id, amount, category, note):
        if not limits.unlimited():
            if self._guard(self.store.reached, platform, chat_id, config.EXPENSE_MAX_PER_CHAT):
                raise ToolError(f"به سقف {reminder_time.digits_fa(config.EXPENSE_MAX_PER_CHAT)} هزینه رسیده‌اید؛ قدیمی‌ها را حذف کنید.")
        return self._guard(self.store.add, platform, chat_id, amount, category, note, self.today())

    def between(self, platform, chat_id, start, end):
        return self._guard(self.store.between, platform, chat_id, start, end, config.EXPENSE_REPORT_ROWS)

    def everything(self, platform, chat_id, limit):
        """Up to ``limit`` rows of this chat, whatever their day (newest first)."""
        return self._guard(self.store.between, platform, chat_id, date.min, date.max, limit)

    def latest(self, platform, chat_id):
        return self._guard(self.store.latest, platform, chat_id)

    def remove(self, platform, chat_id, expense_id):
        return bool(self._guard(self.store.delete, platform, chat_id, expense_id))

    def remove_all(self, platform, chat_id):
        return self._guard(self.store.delete_all, platform, chat_id)

    def total(self, platform, chat_id):
        return self._guard(self.store.count, platform, chat_id, 10 ** 9)


service = ExpenseService()


def run_command(platform, chat_id, cmd, arg):
    """Answer ``/spent``, ``/report`` or ``/spent_del`` with plain text. Never raises: errors become the reply."""
    try:
        if cmd == "spent":
            return _save(service, platform, chat_id, arg)
        if cmd == "report":
            return _report(service, platform, chat_id, arg)
        return _delete(service, platform, chat_id, arg)
    except ToolError as e:
        return str(e)
    except Exception as e:
        log.error("Expense command failed: %s", redact_secrets(e))
        return "خطا در هزینه‌ها؛ دوباره امتحان کنید."


def _line(row):
    parts = [reminder_time.digits_fa(row.id), _jalali(row.day), money(row.amount), row.category]
    return " · ".join(parts + ([row.note] if row.note else []))


def _save(svc, platform, chat_id, arg):
    amount, category, note = parse_spent(arg)
    row = svc.add(platform, chat_id, amount, category, note)
    lines = [f"✅ هزینه {reminder_time.digits_fa(row.id)} ثبت شد:", _line(row)]
    try:
        today = svc.today()
        rows = svc.between(platform, chat_id, today, today + timedelta(days=1))
        lines.append(f"جمع امروز: {money(sum(r.amount for r in rows))}")
    except ToolError:
        pass                                    # the expense is saved; the daily total is only a courtesy
    lines += ["گزارش این ماه:", "`/report`"]
    if not svc.persistent:
        lines.append(NOT_PERSISTENT_NOTE)
    return "\n".join(lines)


def _percent(part, whole):
    return reminder_time.digits_fa(round(100 * part / whole)) + "٪"


def _report(svc, platform, chat_id, arg):
    title, start, end = parse_range(arg, svc.today())
    rows = svc.between(platform, chat_id, start, end)
    if not rows:
        return f"در «{title}» هزینه‌ای ثبت نشده.\n\nثبت:\n`/spent 45k غذا ناهار`"
    total = sum(r.amount for r in rows)
    by_category = {}
    for row in rows:
        by_category[row.category] = by_category.get(row.category, 0) + row.amount
    ranked = sorted(by_category.items(), key=lambda item: (-item[1], item[0]))
    lines = [f"📊 گزارش {title}", f"💰 جمع: {money(total)} در {reminder_time.digits_fa(len(rows))} مورد", "", "بر اساس دسته:"]
    lines += [f"{name} — {money(value)} ({_percent(value, total)})" for name, value in ranked[:CATEGORIES_SHOWN]]
    if len(ranked) > CATEGORIES_SHOWN:
        other = sum(value for _, value in ranked[CATEGORIES_SHOWN:])
        lines.append(f"سایر ({reminder_time.digits_fa(len(ranked) - CATEGORIES_SHOWN)} دسته) — {money(other)} ({_percent(other, total)})")
    lines += ["", "آخرین‌ها:"] + [_line(r) for r in rows[:LAST_SHOWN]]
    if len(rows) >= config.EXPENSE_REPORT_ROWS:
        lines.append(f"⚠️ فقط {reminder_time.digits_fa(config.EXPENSE_REPORT_ROWS)} مورد آخر این بازه خوانده شد.")
    lines += ["حذف یک مورد:", "`/spent_del شماره`"]
    return "\n".join(lines)


def _delete(svc, platform, chat_id, arg):
    words = reminder_time.normalize(arg).lstrip("#").split()
    if not words:
        return DEL_USAGE
    word = words[0].lower()
    if word == "last":
        row = svc.latest(platform, chat_id)
        if row is None:
            return NO_EXPENSES
        svc.remove(platform, chat_id, row.id)
        return f"🗑️ هزینه {reminder_time.digits_fa(row.id)} حذف شد:\n{_line(row)}"
    if word == "all":
        if len(words) > 1 and words[1].lower() in ("yes", "بله"):
            count = svc.remove_all(platform, chat_id)
            return f"🗑️ {reminder_time.digits_fa(count)} هزینه حذف شد." if count else NO_EXPENSES
        total = svc.total(platform, chat_id)
        if not total:
            return NO_EXPENSES
        return f"⚠️ {reminder_time.digits_fa(total)} هزینه حذف می‌شود و برنمی‌گردد. برای تأیید:\n`/spent_del all yes`"
    if not re.fullmatch(r"\d+", word):
        return DEL_USAGE
    if svc.remove(platform, chat_id, int(word)):
        return f"🗑️ هزینه {reminder_time.digits_fa(word)} حذف شد."
    return "هزینه‌ای با این شماره در این گفتگو نیست. شماره‌ها در گزارش‌اند:\n`/report`"
