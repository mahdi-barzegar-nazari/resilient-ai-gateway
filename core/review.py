"""Reviewing your own notes: ``/review`` shows a few random ones, ``/review_daily 20:00`` reminds you to do it every day.

No AI call and no new storage: the notes are the study material (``core/notes.py``) and the daily nudge is an ordinary repeating
reminder whose text carries the copyable ``/review`` command (``core/reminders.py``), so it survives restarts exactly when the
reminders do and is deleted with ``/remind_del`` like any other.
"""
import logging
import random

import config
from core import daily_nudge, notes
from core.errors import ToolError
from services import reminder_time
from utils.security import redact_secrets

log = logging.getLogger(__name__)

COMMANDS = ("review", "review_daily")
DAILY_TEXT = "📚 وقت مرور یادداشت‌هاست:\n`/review`"
DAILY_MARK = "`/review`"            # the end of DAILY_TEXT: how this chat's daily reminder is recognised (the parser reshapes spaces)
NOTE_CHARS = 300                    # one note is cut here (the whole text is one `/notes <number>` away)
SCAN_LIMIT = notes.SCAN_LIMIT
DAILY_USAGE = "ساعت مرور را بنویسید:\n`/review_daily 20:00`\nخاموش کردن:\n`/review_daily off`"
rng = random.Random()               # replaced in tests


def run_command(platform, chat_id, cmd, arg):
    """Answer ``/review`` or ``/review_daily`` with plain text. Never raises: errors become the reply."""
    try:
        if cmd == "review":
            return _review(platform, chat_id, arg)
        return _daily(platform, chat_id, arg)
    except ToolError as e:
        return str(e)
    except Exception as e:
        log.error("Review command failed: %s", redact_secrets(e))
        return "خطا در مرور یادداشت‌ها؛ دوباره امتحان کنید."


def _cut(text):
    text = text.strip()
    return text if len(text) <= NOTE_CHARS else text[:NOTE_CHARS - 1].rstrip() + "…"


def _review(platform, chat_id, arg):
    word = reminder_time.normalize(arg).strip()
    if word and not word.isdigit():
        return "تعداد را با عدد بنویسید:\n`/review 5`"
    count = min(int(word or config.REVIEW_DEFAULT_COUNT), config.REVIEW_MAX_COUNT)
    if count < 1:
        return "تعداد باید حداقل ۱ باشد:\n`/review 3`"
    rows = notes.service.latest(platform, chat_id, SCAN_LIMIT)
    if not rows:
        return notes.NO_NOTES
    picked = rng.sample(rows, min(count, len(rows)))
    lines = [f"📚 مرور امروز ({reminder_time.digits_fa(len(picked))} از {reminder_time.digits_fa(len(rows))} یادداشت):"]
    for row in picked:
        lines.append(f"\n{reminder_time.digits_fa(row.id)} · {notes.day_of(row.created)}\n{_cut(row.text)}")
    lines += ["\nمرور بعدی:", "`/review`"]
    return "\n".join(lines)


def _daily(platform, chat_id, arg):
    def need_notes():
        if not notes.service.latest(platform, chat_id, 1):
            return "اول چند یادداشت ذخیره کنید تا چیزی برای مرور باشد:\n`/note متن`"
        return None

    return daily_nudge.handle(platform, chat_id, arg, text=DAILY_TEXT, mark=DAILY_MARK, usage=DAILY_USAGE, precheck=need_notes,
                              off_done="🔕 مرور روزانه خاموش شد.", off_none="مرور روزانه روشن نبود.")
