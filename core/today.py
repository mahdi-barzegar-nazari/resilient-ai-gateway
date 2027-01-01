"""``/today``: one short page for the day (date, the reminders due today, one note to go over); ``/today_daily 7:30`` sends the
prompt for it every morning.

No AI call and no storage of its own: it reads the reminders (``core/reminders.py``) and the notes (``core/notes.py``). The morning
nudge is an ordinary repeating reminder ending in a copyable ``/today`` line (``core/daily_nudge.py``). A part that cannot be read
(a store that is down) is replaced by one line, never the whole page.
"""
import logging

from core import daily_nudge, notes, reminders, review
from core.errors import ToolError
from services import reminder_time
from utils.security import redact_secrets

log = logging.getLogger(__name__)

COMMANDS = ("today", "today_daily")
DAILY_TEXT = "☀️ صبح بخیر! برنامه‌ی امروز:\n`/today`"
DAILY_MARK = "`/today`"
DAILY_USAGE = "ساعت را بنویسید:\n`/today_daily 7:30`\nخاموش کردن:\n`/today_daily off`"
MAX_REMINDERS_SHOWN = 8
TEXT_CHARS = 80
NOTE_CHARS = 200
_NUDGE_MARKS = (review.DAILY_MARK, DAILY_MARK)


def run_command(platform, chat_id, cmd, arg):
    """Answer ``/today`` or ``/today_daily`` with plain text. Never raises: errors become the reply."""
    try:
        if cmd == "today":
            return _today(platform, chat_id)
        return daily_nudge.handle(platform, chat_id, arg, text=DAILY_TEXT, mark=DAILY_MARK, usage=DAILY_USAGE,
                                  off_done="🔕 پیام صبحگاهی خاموش شد.", off_none="پیام صبحگاهی روشن نبود.")
    except ToolError as e:
        return str(e)
    except Exception as e:
        log.error("Today command failed: %s", redact_secrets(e))
        return "خطا در ساختن برنامه‌ی امروز؛ دوباره امتحان کنید."


def _short(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _reminder_lines(platform, chat_id, today, tz):
    try:
        rows = reminders.service.list(platform, chat_id)
    except ToolError:
        return ["⏰ یادآورها الان در دسترس نیست."]
    mine = [r for r in rows if r.due.astimezone(tz).date() == today and not r.text.endswith(_NUDGE_MARKS)]
    if not mine:
        return ["⏰ امروز یادآوری ندارید."]
    lines = [f"⏰ یادآورهای امروز ({reminder_time.digits_fa(len(mine))}):"]
    lines += [reminder_time.digits_fa(f"{r.due.astimezone(tz):%H:%M}") + f" · {_short(r.text, TEXT_CHARS)}"
              for r in mine[:MAX_REMINDERS_SHOWN]]
    if len(mine) > MAX_REMINDERS_SHOWN:
        lines.append(f"و {reminder_time.digits_fa(len(mine) - MAX_REMINDERS_SHOWN)} مورد دیگر:\n`/reminders`")
    return lines


def _note_lines(platform, chat_id):
    try:
        rows = notes.service.latest(platform, chat_id, review.SCAN_LIMIT)
    except ToolError:
        return ["📝 یادداشت‌ها الان در دسترس نیست."]
    if not rows:
        return []
    row = review.rng.choice(rows)
    return ["📝 یک یادداشت برای مرور:", f"{reminder_time.digits_fa(row.id)} · {notes.day_of(row.created)}\n{_short(row.text, NOTE_CHARS)}"]


def _today(platform, chat_id):
    tz = reminder_time.get_tz()
    now = reminders.service.now().astimezone(tz)
    jy, jm, jd = reminder_time.gregorian_to_jalali(now.year, now.month, now.day)
    head = reminder_time.digits_fa(f"{reminder_time.WEEKDAYS[now.weekday()]} {jy}/{jm:02d}/{jd:02d} ({now:%Y-%m-%d})")
    parts = ["\n".join([f"☀️ امروز {head}"]), "\n".join(_reminder_lines(platform, chat_id, now.date(), tz))]
    note = _note_lines(platform, chat_id)
    if note:
        parts.append("\n".join(note))
    parts.append("مرور بیشتر:\n`/review`")
    return "\n\n".join(parts)
