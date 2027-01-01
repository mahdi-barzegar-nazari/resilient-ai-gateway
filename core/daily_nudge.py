"""A daily nudge is an ordinary repeating reminder whose text ends with a copyable command line (``/review``, ``/today``).

Tapping the command in the delivered reminder runs it. So the nudge needs no table and no scheduler of its own: it lives in the
reminder store (and survives a restart exactly when the reminders do), shows in ``/reminders`` and can be deleted with
``/remind_del``. It is recognised by that last line, so a reminder you wrote yourself is never touched by ``off``.
"""
import re

from core import reminders
from services import reminder_time

OFF_WORDS = ("off", "خاموش", "stop")


def rows(platform, chat_id, mark):
    """This chat's repeating reminders that are the nudge ending in ``mark``."""
    return [r for r in reminders.service.list(platform, chat_id) if r.repeat and r.text.endswith(mark)]


def handle(platform, chat_id, arg, *, text, mark, usage, off_done, off_none, precheck=None):
    """``HH:MM`` sets (or moves) the nudge, ``off`` removes it; ``precheck()`` may veto setting it with a reply text."""
    word = reminder_time.normalize(arg).strip().lower()
    if word in OFF_WORDS:
        found = rows(platform, chat_id, mark)
        for row in found:
            reminders.service.remove(platform, chat_id, row.id)
        return off_done if found else off_none
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", word)
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return usage
    if precheck is not None:
        veto = precheck()
        if veto:
            return veto
    for row in rows(platform, chat_id, mark):          # one nudge of a kind per chat: a new time replaces the old one
        reminders.service.remove(platform, chat_id, row.id)
    return reminders.run_command(platform, chat_id, "remind", f"هر روز {int(match.group(1))}:{match.group(2)} {text}")
