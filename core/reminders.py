"""Reminders: ``/remind`` sets one, a background thread delivers it when it is due.

The waiting reminders are kept in memory (loaded from the store at start) so the delivery loop costs no database call while
nothing is due. Every change is written through to the store first; with Supabase a reminder therefore survives a restart, and
one that fell due while the bot was down is delivered at the next start (marked as late). A reminder is deleted from the store
only after it was sent: a crash between the two can send it twice, never lose it.

A failed send is retried with growing pauses (up to ``RETRY_MAX_SECONDS``). Only a chat that refuses for good (see
:func:`is_permanent`) costs a reminder after ``MAX_SEND_ATTEMPTS``. For any other failure (no network, Bale or Telegram down)
a repeating reminder is never deleted, and a one-off one is kept for ``REMINDER_RETRY_HOURS``.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import config
from core.errors import ToolError
from services import reminder_time
from services.reminder_store import StoreError, make_store
from utils import limits
from utils.security import redact_secrets

log = logging.getLogger(__name__)

LATE_SECONDS = 120        # a reminder delivered later than this gets a "late" note
MAX_SEND_ATTEMPTS = 5     # a chat that refuses for good is dropped after this many tries (never retried forever)
RETRY_MAX_SECONDS = 900   # the longest pause between two tries
# What a 400 answer says when the chat is gone or the message can never be delivered. A 403 is always permanent.
PERMANENT_PHRASES = ("chat not found", "user is deactivated", "bot was kicked", "bot was blocked", "message is too long")
STORE_DOWN_TEXT = "ذخیره‌سازی یادآور الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید."


def is_permanent(error):
    """True when sending again cannot help: the chat blocked or removed the bot, or the message itself is refused."""
    code = getattr(error, "error_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if code == 403:
        return True
    return code == 400 and any(phrase in str(error).lower() for phrase in PERMANENT_PHRASES)


class ReminderService:
    def __init__(self, store=None, clock=time.time):
        self.store = store if store is not None else make_store()
        self.clock = clock
        self._lock = threading.RLock()
        self._pending = {}      # id -> Reminder
        self._sent = set()      # ids delivered whose store delete is still to be retried
        self._attempts = {}     # id -> (failed sends, time of the first one, do not try before)
        self._unsynced = {}     # id -> next due of a repeating reminder whose store update is still to be retried
        self._senders = {}      # platform -> callable(chat_id, text) -> None (raises on failure)
        self._loaded = False
        self._last_ping = None
        self._stop = threading.Event()
        self._thread = None

    @property
    def persistent(self):
        return bool(getattr(self.store, "persistent", False))

    def now(self):
        return datetime.fromtimestamp(self.clock(), timezone.utc)

    # ------------------------------------------------------------ setup
    def register_sender(self, platform, send):
        self._senders[platform] = send

    def _load(self):
        """Fill the in-memory copy from the store (once). Returns False while the store cannot be read."""
        with self._lock:
            if self._loaded:
                return True
            try:
                rows = self.store.load()
            except StoreError as e:
                log.warning("Reminders could not be loaded: %s", e)
                return False
            self._pending = {r.id: r for r in rows}
            self._loaded = True
            log.info("Reminders loaded: %d waiting (%s)", len(rows), "supabase" if self.persistent else "memory only")
            return True

    def start(self):
        """Load the waiting reminders and start the delivery thread (idempotent)."""
        self._load()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="reminders", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(config.REMINDER_CHECK_SECONDS):
            try:
                self.tick()
            except Exception as e:  # the loop must never die
                log.error("Reminder loop error: %s", redact_secrets(e))

    # ------------------------------------------------------------ user operations
    def add(self, platform, chat_id, due, text, repeat=None):
        """Store one reminder (``due`` aware, any zone; ``repeat`` a rule). Raises ``ToolError`` with a user-safe message."""
        text = (text or "").strip()
        if not text:
            raise ToolError("متن یادآوری را هم بنویسید.\n\n" + reminder_time.USAGE)
        if repeat and not reminder_time.valid_rule(repeat):
            raise ToolError("قاعده‌ی تکرار نامعتبر است.")
        free = limits.unlimited()   # an admin has no caps on length, how far ahead, or how many
        if not free and len(text) > config.REMINDER_MAX_CHARS:
            raise ToolError(f"متن یادآوری بلند است (حداکثر {reminder_time.digits_fa(config.REMINDER_MAX_CHARS)} نویسه).")
        due = due.astimezone(timezone.utc)
        now = self.now()
        if due <= now:
            raise ToolError("این زمان گذشته است.")
        if not free and due > now + timedelta(days=config.REMINDER_MAX_DAYS):
            raise ToolError(f"یادآوری حداکثر {reminder_time.digits_fa(config.REMINDER_MAX_DAYS)} روز جلوتر ممکن است.")
        if not self._load():
            raise ToolError(STORE_DOWN_TEXT)
        with self._lock:
            if not free and len(self._mine(platform, chat_id)) >= config.REMINDER_MAX_PENDING:
                raise ToolError(
                    f"حداکثر {reminder_time.digits_fa(config.REMINDER_MAX_PENDING)} یادآور هم‌زمان ممکن است؛ "
                    "فهرست و حذف:\n`/reminders`\n`/remind_del شماره`"
                )
            if repeat and not free and sum(1 for r in self._mine(platform, chat_id) if r.repeat) >= config.REMINDER_MAX_REPEATING:
                raise ToolError(
                    f"حداکثر {reminder_time.digits_fa(config.REMINDER_MAX_REPEATING)} یادآور تکرارشونده ممکن است؛ "
                    "فهرست و حذف:\n`/reminders`\n`/remind_del شماره`"
                )
            try:
                row = self.store.add(platform, chat_id, due, text, repeat)
            except StoreError as e:
                log.warning("Reminder could not be stored: %s", e)
                raise ToolError(STORE_DOWN_TEXT) from None
            self._pending[row.id] = row
            return row

    def _mine(self, platform, chat_id):
        return sorted(
            (r for r in self._pending.values() if r.platform == platform and r.chat_id == int(chat_id) and r.id not in self._sent),
            key=lambda r: r.due,
        )

    def list(self, platform, chat_id):
        if not self._load():
            raise ToolError(STORE_DOWN_TEXT)
        with self._lock:
            return self._mine(platform, chat_id)

    def remove(self, platform, chat_id, reminder_id):
        """Delete one of this chat's reminders. Returns False when there is no such reminder (or it is someone else's)."""
        if not self._load():
            raise ToolError(STORE_DOWN_TEXT)
        with self._lock:
            row = self._pending.get(reminder_id)
            if row is None or row.platform != platform or row.chat_id != int(chat_id) or row.id in self._sent:
                return False
            try:
                self.store.delete(reminder_id)
            except StoreError as e:
                log.warning("Reminder could not be deleted: %s", e)
                raise ToolError(STORE_DOWN_TEXT) from None
            del self._pending[reminder_id]
            self._unsynced.pop(reminder_id, None)
            self._attempts.pop(reminder_id, None)
            return True

    def remove_all(self, platform, chat_id):
        count = 0
        for row in self.list(platform, chat_id):
            count += bool(self.remove(platform, chat_id, row.id))
        return count

    # ------------------------------------------------------------ delivery
    def tick(self):
        """One delivery pass: send what is due, retry store deletes. Safe to call from tests; returns the number sent."""
        self._keepalive()
        if not self._load():
            return 0
        with self._lock:
            now = self.now()
            stamp = self.clock()
            due = sorted(
                (r for r in self._pending.values()
                 if r.due <= now and r.id not in self._sent and self._attempts.get(r.id, (0, 0, 0))[2] <= stamp),
                key=lambda r: r.due,
            )
            retry_delete = [rid for rid in self._sent if rid in self._pending]
        for rid in retry_delete:
            self._forget(rid)
        self._sync_due()
        sent = 0
        for row in due:
            if self._deliver(row, now):
                sent += 1
        return sent

    def _keepalive(self):
        """Every ``REMINDER_KEEPALIVE_HOURS`` hours a tiny store read: a free Supabase project pauses after a week without activity."""
        hours = config.REMINDER_KEEPALIVE_HOURS
        if not hours or not self.persistent:
            return
        now = self.clock()
        if self._last_ping is not None and now - self._last_ping < hours * 3600:
            return
        self._last_ping = now
        try:
            self.store.ping()
        except StoreError as e:
            log.warning("Reminder store keep-alive failed: %s", e)

    def _deliver(self, row, now):
        send = self._senders.get(row.platform)
        late = (now - row.due).total_seconds()
        text = f"⏰ یادآوری: {row.text}"
        if late > LATE_SECONDS:
            why = "ارسال در زمان خودش ممکن نشد" if row.id in self._attempts else "ربات در آن زمان در دسترس نبود"
            text += f"\n(با {reminder_time.format_delta(late)} تأخیر؛ {why})"
        repeat = row.repeat if row.repeat and reminder_time.valid_rule(row.repeat) else None  # a bad rule makes it a one-off
        if repeat:
            text += f"\n🔁 {reminder_time.describe_repeat(repeat)}\nتوقف:\n`/remind_del {reminder_time.digits_fa(row.id)}`"
        try:
            if send is None:
                raise RuntimeError(f"no sender for platform {row.platform}")
            send(row.chat_id, text)
        except Exception as e:
            self._failed(row, repeat, e)
            return False
        if repeat:
            self._reschedule(row, now)
            return True
        with self._lock:
            self._sent.add(row.id)
        self._forget(row.id)
        return True

    def _failed(self, row, repeat, error):
        """Plan the next try of a reminder that could not be sent, or give it up."""
        stamp = self.clock()
        permanent = is_permanent(error)
        with self._lock:
            if row.id not in self._pending:   # deleted while it was being sent
                return
            count, first, _ = self._attempts.get(row.id, (0, stamp, 0))
            count += 1
            pause = min(config.REMINDER_CHECK_SECONDS * 2 ** min(count - 1, 20), RETRY_MAX_SECONDS)
            self._attempts[row.id] = (count, first, stamp + pause)
        if permanent:
            give_up = count >= MAX_SEND_ATTEMPTS
        else:
            give_up = not repeat and stamp - first >= config.REMINDER_RETRY_HOURS * 3600
        log.warning("Reminder %s not delivered (try %d, %s%s): %s", row.id, count, "refused" if permanent else "will retry",
                    ", given up" if give_up else "", redact_secrets(error))
        if give_up:
            self._forget(row.id, sent=False)

    def _reschedule(self, row, now):
        """A repeating reminder was delivered: move it to its next occurrence after now (missed ones are skipped, not replayed)."""
        tz = reminder_time.get_tz()
        base = row.due.astimezone(tz)
        try:
            nxt = reminder_time.next_occurrence(row.repeat, now.astimezone(tz), base=base).astimezone(timezone.utc)
        except ValueError:
            log.warning("Reminder %s has an unusable repeat rule; it is dropped", row.id)
            self._forget(row.id, sent=False)
            return
        with self._lock:
            self._pending[row.id] = row._replace(due=nxt)
            self._attempts.pop(row.id, None)
            self._unsynced[row.id] = nxt
        self._sync_due()

    def _sync_due(self):
        """Write the new due times of delivered repeating reminders to the store; whatever fails is retried at the next pass."""
        with self._lock:
            todo = list(self._unsynced.items())
        for rid, nxt in todo:
            try:
                self.store.update_due(rid, nxt)
            except StoreError as e:
                log.warning("Reminder %s rescheduled in memory only (store update failed): %s", rid, e)
                return
            with self._lock:
                if self._unsynced.get(rid) == nxt:
                    del self._unsynced[rid]

    def _forget(self, reminder_id, sent=True):
        """Remove a delivered (or given-up) reminder from the store and from memory; keep it marked while the store is down."""
        try:
            self.store.delete(reminder_id)
        except StoreError as e:
            log.warning("Reminder %s sent but not deleted from the store yet: %s", reminder_id, e)
            if not sent:
                with self._lock:
                    self._sent.add(reminder_id)
            return
        with self._lock:
            self._pending.pop(reminder_id, None)
            self._sent.discard(reminder_id)
            self._attempts.pop(reminder_id, None)


service = ReminderService()


# ---------------------------------------------------------------- the commands, shared by both adapters
COMMANDS = ("remind", "reminders", "remind_del")
NOT_PERSISTENT_NOTE = "⚠️ ذخیره‌سازی پایدار تنظیم نشده؛ این یادآور با ری‌استارت ربات پاک می‌شود."
NO_REMINDERS = "یادآور فعالی ندارید. برای ساختن:\n`/remind 30m متن`"
DEL_USAGE = "شماره‌ی یادآور را بنویسید:\n`/remind_del 12`\nیا برای حذف همه:\n`/remind_del all`\nفهرست:\n`/reminders`"
_LIST_TEXT_CHARS = 80


def _local(due):
    return due.astimezone(reminder_time.get_tz())


def _short(text):
    text = " ".join(text.split())
    return text if len(text) <= _LIST_TEXT_CHARS else text[:_LIST_TEXT_CHARS - 1] + "…"


def run_command(platform, chat_id, cmd, arg):
    """Answer ``/remind``, ``/reminders`` or ``/remind_del`` with plain text. Never raises: errors become the reply."""
    svc = service
    try:
        if cmd == "remind":
            return _set(svc, platform, chat_id, arg)
        if cmd == "reminders":
            return _list(svc, platform, chat_id)
        return _delete(svc, platform, chat_id, arg)
    except (ToolError, reminder_time.WhenError) as e:
        return str(e)
    except Exception as e:
        log.error("Reminder command failed: %s", redact_secrets(e))
        return "خطا در یادآور؛ دوباره امتحان کنید."


def _set(svc, platform, chat_id, arg):
    now = svc.now().astimezone(reminder_time.get_tz())
    due, text, rule = reminder_time.parse_request(arg, now)
    row = svc.add(platform, chat_id, due, text, repeat=rule)
    left = reminder_time.format_delta((row.due - svc.now()).total_seconds())
    lines = [f"✅ یادآور {reminder_time.digits_fa(row.id)} ثبت شد."]
    if rule:
        lines.append(f"🔁 {reminder_time.describe_repeat(rule)}")
    lines += [
        f"🕐 {'اولین بار: ' if rule else ''}{reminder_time.format_when(_local(row.due))} ({left} دیگر)",
        f"📝 {row.text}",
    ]
    if rule:
        lines += ["توقف:", f"`/remind_del {reminder_time.digits_fa(row.id)}`"]
    if not svc.persistent:
        lines.append(NOT_PERSISTENT_NOTE)
    return "\n".join(lines)


def _list(svc, platform, chat_id):
    rows = svc.list(platform, chat_id)
    if not rows:
        return NO_REMINDERS
    lines = [f"⏰ یادآورهای فعال ({reminder_time.digits_fa(len(rows))}):"]
    lines += [
        f"{reminder_time.digits_fa(r.id)} · {'🔁 ' + reminder_time.describe_repeat(r.repeat) + ' · بعدی: ' if r.repeat else ''}"
        f"{reminder_time.format_when(_local(r.due))}\n   {_short(r.text)}"
        for r in rows
    ]
    lines += ["حذف:", "`/remind_del شماره`"]
    return "\n".join(lines)


def _delete(svc, platform, chat_id, arg):
    word = reminder_time.normalize(arg).lstrip("#").strip()
    if word.lower() == "all":
        count = svc.remove_all(platform, chat_id)
        return f"{reminder_time.digits_fa(count)} یادآور حذف شد." if count else NO_REMINDERS
    if not word.isdigit():
        return DEL_USAGE
    if svc.remove(platform, chat_id, int(word)):
        return f"🗑️ یادآور {reminder_time.digits_fa(word)} حذف شد."
    return "یادآوری با این شماره در این گفتگو نیست. فهرست:\n`/reminders`"
