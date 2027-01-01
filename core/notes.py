"""Personal notes: ``/note`` saves, ``/notes`` lists, shows or searches, ``/note_del`` deletes. No AI call, so no quota is used.

A note belongs to one chat of one platform (the same number on Telegram and Bale are two different chats). With Supabase a note
survives a restart; without it notes live in memory and every reply says so. Admins have no caps on length or count.
"""
import logging
import re
import time

import config
from core.errors import ToolError
from services import reminder_time
from services.note_store import StoreError, make_store
from utils import limits
from utils.security import redact_secrets

log = logging.getLogger(__name__)

COMMANDS = ("note", "notes", "note_del")
# A menu button that asked for text: the pending tool name -> the command that handles the text that arrives.
PENDING_TOOLS = {"note": "note", "notes_find": "notes", "note_del": "note_del"}
STORE_DOWN_TEXT = "ذخیره‌سازی یادداشت‌ها الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید."
NOT_PERSISTENT_NOTE = "⚠️ ذخیره‌سازی پایدار تنظیم نشده؛ یادداشت‌ها با ری‌استارت ربات پاک می‌شوند."
NOTE_USAGE = "متن یادداشت را بعد از دستور بنویسید:\n`/note شماره‌ی استاد: 0912…`"
NO_NOTES = "هنوز یادداشتی ندارید. برای ذخیره:\n`/note متن`"
DEL_USAGE = "شماره‌ی یادداشت را بنویسید:\n`/note_del 12`\nفهرست:\n`/notes`"
SCAN_LIMIT = 500          # how many of the newest notes a search looks through
LIST_TEXT_CHARS = 90


def _fold(text):
    """For searching: Arabic ي/ك become Persian ی/ک, the half-space and letter case are ignored."""
    return text.replace("ي", "ی").replace("ك", "ک").replace("\u200c", "").casefold()


def day_of(created):
    local = created.astimezone(reminder_time.get_tz())
    jy, jm, jd = reminder_time.gregorian_to_jalali(local.year, local.month, local.day)
    return reminder_time.digits_fa(f"{jy}/{jm:02d}/{jd:02d}")


def _short(text):
    text = " ".join(text.split())
    return text if len(text) <= LIST_TEXT_CHARS else text[:LIST_TEXT_CHARS - 1] + "…"


class NoteService:
    def __init__(self, store=None, clock=time.time):
        self.store = store if store is not None else make_store()
        self.clock = clock

    @property
    def persistent(self):
        return bool(getattr(self.store, "persistent", False))

    def _guard(self, call, *args):
        try:
            return call(*args)
        except StoreError as e:
            log.warning("Notes store: %s", redact_secrets(e))
            raise ToolError(STORE_DOWN_TEXT) from None

    def add(self, platform, chat_id, text):
        text = (text or "").strip()
        if not text:
            raise ToolError(NOTE_USAGE)
        if len(text) > limits.cap(config.NOTE_MAX_CHARS):
            raise ToolError(f"یادداشت بلند است (حداکثر {reminder_time.digits_fa(config.NOTE_MAX_CHARS)} نویسه).")
        if not limits.unlimited():
            if self._guard(self.store.reached, platform, chat_id, config.NOTE_MAX_PER_CHAT):
                raise ToolError(f"به سقف {reminder_time.digits_fa(config.NOTE_MAX_PER_CHAT)} یادداشت رسیده‌اید؛ چند تا را حذف کنید:\n"
                                "`/note_del شماره`")
        return self._guard(self.store.add, platform, chat_id, text)

    def latest(self, platform, chat_id, limit):
        return self._guard(self.store.list, platform, chat_id, limit)

    def search(self, platform, chat_id, query, limit):
        """The newest notes (of the last ``SCAN_LIMIT``) that contain every word of ``query``."""
        words = _fold(query).split()
        rows = self._guard(self.store.list, platform, chat_id, SCAN_LIMIT)
        return [r for r in rows if all(w in _fold(r.text) for w in words)][:limit]

    def get(self, platform, chat_id, note_id):
        return self._guard(self.store.get, platform, chat_id, note_id)

    def remove(self, platform, chat_id, note_id):
        return bool(self._guard(self.store.delete, platform, chat_id, note_id))

    def remove_all(self, platform, chat_id):
        return self._guard(self.store.delete_all, platform, chat_id)

    def total(self, platform, chat_id):
        return self._guard(self.store.count, platform, chat_id, 100000)


service = NoteService()


def run_command(platform, chat_id, cmd, arg):
    """Answer ``/note``, ``/notes`` or ``/note_del`` with plain text. Never raises: errors become the reply."""
    try:
        if cmd == "note":
            return _save(service, platform, chat_id, arg)
        if cmd == "notes":
            return _show(service, platform, chat_id, arg)
        return _delete(service, platform, chat_id, arg)
    except ToolError as e:
        return str(e)
    except Exception as e:
        log.error("Note command failed: %s", redact_secrets(e))
        return "خطا در یادداشت‌ها؛ دوباره امتحان کنید."


def _save(svc, platform, chat_id, arg):
    row = svc.add(platform, chat_id, arg)
    lines = [f"✅ یادداشت {reminder_time.digits_fa(row.id)} ذخیره شد.", "دیدن فهرست:", "`/notes`"]
    if not svc.persistent:
        lines.append(NOT_PERSISTENT_NOTE)
    return "\n".join(lines)


def _show(svc, platform, chat_id, arg):
    word = reminder_time.normalize(arg).lstrip("#").strip()
    if word.isdigit():
        row = svc.get(platform, chat_id, int(word))
        if row is None:
            return "یادداشتی با این شماره در این گفتگو نیست. فهرست:\n`/notes`"
        return f"📝 یادداشت {reminder_time.digits_fa(row.id)} · {day_of(row.created)}\n\n{row.text}\n\nحذف:\n`/note_del {row.id}`"
    searching = bool(arg.strip())
    limit = config.NOTE_LIST_ITEMS
    rows = svc.search(platform, chat_id, arg, limit) if searching else svc.latest(platform, chat_id, limit)
    if not rows:
        return "یادداشتی با این عبارت پیدا نشد." if searching else NO_NOTES
    head = "🔎 نتیجه‌ی جستجو" if searching else "📝 آخرین یادداشت‌ها"
    lines = [f"{head} ({reminder_time.digits_fa(len(rows))}):"]
    lines += [f"{reminder_time.digits_fa(r.id)} · {day_of(r.created)}\n   {_short(r.text)}" for r in rows]
    lines += ["متن کامل یک یادداشت:", "`/notes شماره`"]
    return "\n".join(lines)


def _delete(svc, platform, chat_id, arg):
    words = reminder_time.normalize(arg).lstrip("#").split()
    if not words:
        return DEL_USAGE
    if words[0].lower() == "all":
        if len(words) > 1 and words[1].lower() in ("yes", "بله"):
            count = svc.remove_all(platform, chat_id)
            return f"🗑️ {reminder_time.digits_fa(count)} یادداشت حذف شد." if count else NO_NOTES
        total = svc.total(platform, chat_id)
        if not total:
            return NO_NOTES
        return f"⚠️ {reminder_time.digits_fa(total)} یادداشت حذف می‌شود و برنمی‌گردد. برای تأیید:\n`/note_del all yes`"
    if not re.fullmatch(r"\d+", words[0]):
        return DEL_USAGE
    if svc.remove(platform, chat_id, int(words[0])):
        return f"🗑️ یادداشت {reminder_time.digits_fa(words[0])} حذف شد."
    return "یادداشتی با این شماره در این گفتگو نیست. فهرست:\n`/notes`"
