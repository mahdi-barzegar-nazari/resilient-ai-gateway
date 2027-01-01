"""Telegram <-> Bale bridge: link two chats once, then pass messages and files between them.

Linking uses a one-time code (``create_code`` on one side, ``redeem`` on the other, within ``BRIDGE_CODE_TTL_SECONDS``).
A link joins one Telegram chat to one Bale chat; it is written to the store first, so with Supabase it survives restarts.
The adapters register a *sink* per platform (a function that delivers an ``Item`` to a chat) and call ``relay`` for what a
user sends; this module never talks to a Bot API itself. Codes, attempt counters and quotas live in memory only.
"""
import logging
import secrets
import threading
import time
from dataclasses import dataclass, replace

import config
from core import usage_watch
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM
from services.bridge_store import MemoryLinkStore, StoreError, make_store
from utils import limits
from utils.security import redact_secrets

log = logging.getLogger(__name__)

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I: a code is often retyped
CODE_LENGTH = 8
MAX_OPEN_CODES = 50
CAPTION_LIMIT = 900            # Telegram's caption limit is 1024; the rest of a longer caption follows as a text message
DAY_SECONDS = 86400

KINDS = ("text", "photo", "video", "voice", "audio", "document")
LABELS = {PLATFORM_TELEGRAM: "تلگرام", PLATFORM_BALE: "بله"}

NOT_LINKED_TEXT = "این چت هنوز به جایی وصل نیست."
UNAVAILABLE_TEXT = "پل تلگرام ⇄ بله فقط وقتی هر دو ربات (تلگرام و بله) تنظیم و پل روشن باشد کار می‌کند."
STORE_DOWN_TEXT = "ذخیره‌سازی اتصال‌ها الان در دسترس نیست؛ کمی بعد دوباره امتحان کنید."

REDEEM_OK, REDEEM_BAD, REDEEM_SAME_SIDE, REDEEM_THROTTLED, REDEEM_STORE_DOWN = "ok", "bad", "same_side", "throttled", "store_down"


class BridgeError(Exception):
    """A relay was refused or failed; the message is Persian, short and safe to show the sender."""


@dataclass(frozen=True)
class Item:
    """One thing to pass over: a text, or a file (``data``) with its kind, name, mime type and caption."""
    kind: str
    text: str = ""
    data: bytes = b""
    filename: str = ""
    mime: str = ""
    caption: str = ""
    rich: bool = False    # a notice written by the bot (may carry code spans); relayed user text is never rich


def other(platform):
    return PLATFORM_BALE if platform == PLATFORM_TELEGRAM else PLATFORM_TELEGRAM


def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normalize_code(text):
    """The code inside what a user typed: ``/link abc-2345``, a deep-link payload ``T_ABC23456`` or the bare code."""
    code = (text or "").strip().upper().replace("-", "").replace(" ", "")
    if len(code) > CODE_LENGTH and code[:2] in ("T_", "B_"):
        code = code[2:]
    return code if len(code) == CODE_LENGTH and all(c in CODE_ALPHABET for c in code) else ""


class BridgeService:
    def __init__(self, store=None, clock=time.time):
        self.store = store if store is not None else make_store()
        self.clock = clock
        self._lock = threading.RLock()
        self._tg_to_bale, self._bale_to_tg = {}, {}
        self._loaded = False
        self._sinks = {}          # platform -> callable(chat_id, Item), raises on failure
        self._names = {}          # platform -> callable() -> the bot's username (for deep links)
        self._usernames = {}      # platform -> username once it was learned
        self._codes = {}          # code -> (platform that made it, chat id, expiry)
        self._misses = {}         # (platform, chat) -> [wrong attempts, window end]
        self._quota = {}          # (platform, chat) -> [day number, files so far]

    # ------------------------------------------------------------ setup
    def reset(self, store=None):
        """Forget everything (links, codes, counters, sinks) and use ``store``; for tests, which share this process-wide object."""
        with self._lock:
            self.store = store if store is not None else MemoryLinkStore()
            self._tg_to_bale, self._bale_to_tg, self._loaded = {}, {}, False
            self._sinks, self._names, self._usernames = {}, {}, {}
            self._codes, self._misses, self._quota = {}, {}, {}

    @property
    def persistent(self):
        return bool(getattr(self.store, "persistent", False))

    def register_sink(self, platform, sink, username=None):
        self._sinks[platform] = sink
        if username is not None:
            self._names[platform] = username

    def username_of(self, platform):
        """The bot's username on ``platform`` (for a "open in the other app" link), or None when it cannot be learned."""
        if platform in self._usernames:
            return self._usernames[platform]
        try:
            name = (self._names[platform]() or "").strip().lstrip("@")
        except Exception as e:
            log.warning("Bot username of %s unknown: %s", platform, redact_secrets(e))
            return None
        if name:
            self._usernames[platform] = name
        return name or None

    def available(self):
        """True when the bridge is enabled and a delivery path exists on both platforms."""
        return config.BRIDGE_ENABLED and PLATFORM_TELEGRAM in self._sinks and PLATFORM_BALE in self._sinks

    def _load(self):
        """Fill the in-memory maps from the store (once). While the store cannot be read, links are simply not known yet."""
        with self._lock:
            if self._loaded:
                return
            try:
                rows = self.store.load()
            except StoreError as e:
                log.warning("Bridge links could not be loaded: %s", e)
                return
            self._tg_to_bale = {tg: bale for tg, bale in rows}
            self._bale_to_tg = {bale: tg for tg, bale in rows}
            self._loaded = True

    # ------------------------------------------------------------ links
    def partner(self, platform, chat_id):
        """``(other platform, other chat id)`` of a linked chat, else None."""
        if not self.available():
            return None
        self._load()
        with self._lock:
            table = self._tg_to_bale if platform == PLATFORM_TELEGRAM else self._bale_to_tg
            chat = table.get(chat_id)
        return None if chat is None else (other(platform), chat)

    def _purge(self, now):
        for code in [c for c, (_, _, expiry) in self._codes.items() if expiry <= now]:
            del self._codes[code]
        for key in [k for k, (_, end) in self._misses.items() if end <= now]:
            del self._misses[key]

    def create_code(self, platform, chat_id):
        """A fresh one-time code that the *other* platform can redeem. A chat has one open code at a time; None when too many are open."""
        now = self.clock()
        with self._lock:
            self._purge(now)
            for code, (made_on, chat, _) in list(self._codes.items()):
                if (made_on, chat) == (platform, chat_id):
                    del self._codes[code]
            if len(self._codes) >= MAX_OPEN_CODES:
                return None
            code = new_code()
            while code in self._codes:
                code = new_code()
            self._codes[code] = (platform, chat_id, now + config.BRIDGE_CODE_TTL_SECONDS)
            return code

    def redeem(self, platform, chat_id, text):
        """Use a code on ``platform``. Returns ``(status, partner_chat_id)``; the partner is set only for ``REDEEM_OK``."""
        now = self.clock()
        code = normalize_code(text)
        key = (platform, chat_id)
        with self._lock:
            self._purge(now)
            misses = self._misses.get(key)
            if misses and misses[0] >= config.BRIDGE_CODE_ATTEMPTS:
                return REDEEM_THROTTLED, None
            entry = self._codes.get(code) if code else None
            if entry is None:
                count = (misses[0] if misses else 0) + 1
                self._misses[key] = [count, misses[1] if misses else now + config.BRIDGE_CODE_TTL_SECONDS]
                return REDEEM_BAD, None
            made_on, made_by, _ = entry
            if made_on == platform:
                return REDEEM_SAME_SIDE, None
            tg_chat, bale_chat = (chat_id, made_by) if platform == PLATFORM_TELEGRAM else (made_by, chat_id)
            try:
                self.store.set_link(tg_chat, bale_chat)
            except StoreError as e:
                log.warning("Bridge link could not be saved: %s", redact_secrets(e))
                return REDEEM_STORE_DOWN, None
            del self._codes[code]
            self._misses.pop(key, None)
            self._load()
            for old in [t for t, b in self._tg_to_bale.items() if t == tg_chat or b == bale_chat]:
                self._bale_to_tg.pop(self._tg_to_bale.pop(old), None)
            self._tg_to_bale[tg_chat], self._bale_to_tg[bale_chat] = bale_chat, tg_chat
            return REDEEM_OK, made_by

    def unlink(self, platform, chat_id):
        """Cut the link of a chat. Returns the old partner ``(platform, chat)``, None when there was none, and raises on a store error."""
        found = self.partner(platform, chat_id)
        if found is None:
            return None
        tg_chat = chat_id if platform == PLATFORM_TELEGRAM else found[1]
        try:
            self.store.delete(tg_chat)
        except StoreError as e:
            log.warning("Bridge link could not be removed: %s", redact_secrets(e))
            raise BridgeError(STORE_DOWN_TEXT) from None
        with self._lock:
            bale_chat = self._tg_to_bale.pop(tg_chat, None)
            self._bale_to_tg.pop(bale_chat, None)
        return found

    # ------------------------------------------------------------ relaying
    def _take_quota(self, platform, chat_id):
        """Count one file against the day's quota. An admin has no quota; a heavy day returns a heads-up text instead (else None)."""
        if limits.unlimited():
            return usage_watch.watch.note(usage_watch.FILES, platform, chat_id)
        limit = config.BRIDGE_DAILY_FILES
        if not limit:
            return None
        day = int(self.clock() // DAY_SECONDS)
        with self._lock:
            used = self._quota.get((platform, chat_id))
            if used is None or used[0] != day:
                used = self._quota[(platform, chat_id)] = [day, 0]
            if used[1] >= limit:
                raise BridgeError(f"سهمیه‌ی امروز ({limit} فایل) تمام شد؛ فردا دوباره امتحان کنید.")
            used[1] += 1
        return None

    def check_size(self, size):
        """Refuse a file that is known to be too big, before it is downloaded (``size`` may be None)."""
        if size and size > config.BRIDGE_MAX_BYTES:
            raise BridgeError(too_big_text())

    def relay(self, platform, chat_id, item):
        """Deliver ``item`` to the partner of this chat. Raises ``BridgeError`` with a safe Persian text on any refusal or failure.

        Returns ``None``, or a heads-up text for an admin who has relayed a lot of files today (nothing was refused).
        """
        found = self.partner(platform, chat_id)
        if found is None:
            raise BridgeError(NOT_LINKED_TEXT)
        if item.kind not in KINDS:
            raise BridgeError("این نوع پیام را نمی‌توانم منتقل کنم.")
        target, target_chat = found
        origin = f"📨 از {LABELS[platform]}"
        if item.kind == "text":
            if not item.text.strip():
                raise BridgeError("پیام خالی است.")
            self._deliver(target, target_chat, replace(item, text=f"{origin}:\n{item.text}"))
            return None
        if not item.data:
            raise BridgeError("فایل خالی است.")
        self.check_size(len(item.data))
        warning = self._take_quota(platform, chat_id)
        caption, rest = item.caption.strip(), ""
        if len(caption) > CAPTION_LIMIT:
            caption, rest = caption[:CAPTION_LIMIT], caption[CAPTION_LIMIT:]
        self._deliver(target, target_chat, replace(item, caption=f"{origin}\n{caption}" if caption else origin))
        if rest:
            self._deliver(target, target_chat, Item("text", text="…" + rest))
        return warning

    def notify(self, platform, chat_id, text):
        """Send a plain notice (no origin line) to a chat; failures are only logged."""
        try:
            self._deliver(platform, chat_id, Item("text", text=text, rich=True))
        except BridgeError as e:
            log.warning("Bridge notice failed: %s", e)

    def _deliver(self, platform, chat_id, item):
        sink = self._sinks.get(platform)
        if sink is None:
            raise BridgeError(UNAVAILABLE_TEXT)
        try:
            sink(chat_id, item)
        except BridgeError:
            raise
        except Exception as e:
            log.warning("Bridge delivery to %s failed: %s", platform, redact_secrets(e))
            raise BridgeError(f"ارسال به {LABELS[platform]} انجام نشد؛ کمی بعد دوباره امتحان کنید.") from None


def too_big_text():
    return f"فایل بزرگ‌تر از {config.BRIDGE_MAX_BYTES // (1024 * 1024)} مگابایت است؛ ربات‌ها بیشتر از این نمی‌توانند دانلود کنند."


service = BridgeService()
