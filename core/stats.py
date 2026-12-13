"""In-memory counters, per-user usage and an error log: the data behind the admin panel (``core/admin.py``).

Everything here is process-local, thread-safe and bounded, and it holds ids and numbers only, never message text:

* ``COUNTERS``      a fixed set of named counters since the last restart.
* per-user usage    requests, rate-limit blocks and last-seen time for each ``(platform, user id)``, capped at
                    ``MAX_USERS`` entries; the least recently active user is evicted first.
* chats             the chats seen so far, capped at ``MAX_CHATS`` the same way.
* the error log     a ring buffer of the last ``MAX_ERRORS`` errors and failovers (time, component, short message).

Hooks elsewhere in the project call the module-level functions (``stats.count("failovers")``,
``stats.record_error("pipeline", exc)`` ...). They resolve the process-wide :data:`stats` instance at call time and never
raise, so a bug in the bookkeeping can never break a user's request. This module imports nothing above ``utils`` and
``config``, so ``services`` and ``bot`` may use it without creating an import cycle.

Time comes from an injectable clock (``Stats(clock=..., wall=...)``), so tests never sleep. Error messages are redacted
(every configured token and key), have URL query strings cut off (a search URL would carry the user's query), are squeezed
onto one line and are clipped to ``MESSAGE_CHARS``.
"""
import functools
import logging
import re
import threading
import time
from collections import OrderedDict, deque, namedtuple

from utils.security import redact_secrets

log = logging.getLogger(__name__)

COUNTERS = (
    "ai_requests",        # AI-consuming requests that passed the rate limiter
    "rate_limit_blocks",  # requests the rate limiter refused
    "failovers",          # Groq <-> Gemini failovers
    "searches",           # live web searches actually made
    "cache_hits",         # searches served from the cache
    "decision_obvious",   # search planner: decided by the skip rules (greeting, explicit search phrase)
    "decision_planner",   # search planner: decided by the model
    "decision_keywords",  # search planner: decided by the keyword heuristic
    "planner_fallbacks",  # the planner was tried and failed, so the keyword heuristic decided
    "errors",             # errors recorded in the error log
)

MAX_USERS = 5000
MAX_CHATS = 5000
MAX_ERRORS = 100
MESSAGE_CHARS = 120
COMPONENT_CHARS = 24

KIND_ERROR = "error"
KIND_FAILOVER = "failover"

ErrorEntry = namedtuple("ErrorEntry", "at kind component message")  # ``at``: wall-clock seconds since the epoch
UserUsage = namedtuple("UserUsage", "platform user_id requests blocks seen_ago")  # ``seen_ago``: seconds
Snapshot = namedtuple("Snapshot", "uptime counters users chats evicted_users evicted_chats")  # users/chats: {platform: n}

_URL_QUERY = re.compile(r"(?<=[\w/%.=:-])\?[^\s'\")\]>]*")


def safe_text(value, limit=MESSAGE_CHARS):
    """One short, redacted line: secrets masked, URL query strings and fragments removed, whitespace squeezed."""
    text = _URL_QUERY.sub("?…", redact_secrets(value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def describe_error(error):
    """``TypeName: message`` for an exception (just ``TypeName`` when it has no message), or the text itself."""
    if isinstance(error, BaseException):
        message = str(error).strip()
        return f"{type(error).__name__}: {message}" if message else type(error).__name__
    return str(error)


class Stats:
    def __init__(self, clock=time.monotonic, wall=time.time, max_users=MAX_USERS, max_chats=MAX_CHATS, max_errors=MAX_ERRORS):
        self._clock = clock
        self._wall = wall
        self._max_users = max(1, max_users)
        self._max_chats = max(1, max_chats)
        self._lock = threading.Lock()
        self._max_errors = max(1, max_errors)
        self._reset_state()

    def _reset_state(self):
        self._started = self._clock()
        self._counters = dict.fromkeys(COUNTERS, 0)
        self._users = OrderedDict()   # (platform, user_id) -> [requests, blocks, last_seen]; least recent first
        self._chats = OrderedDict()   # (platform, chat_id) -> last_seen; least recent first
        self._evicted_users = 0
        self._evicted_chats = 0
        self._errors = deque(maxlen=self._max_errors)

    # ------------------------------------------------------------ writing (lock held for a few dict operations only)
    def count(self, name, amount=1):
        """Add to a counter of ``COUNTERS``. An unknown name is ignored (and returns False)."""
        with self._lock:
            if name not in self._counters:
                return False
            self._counters[name] += amount
            return True

    def touch(self, platform, user_id, chat_id=None):
        """Note that a user (and the chat it wrote in) was just seen."""
        now = self._clock()
        with self._lock:
            self._user(platform, user_id, now)
            if chat_id is not None:
                self._remember_chat(platform, chat_id, now)

    def record_request(self, platform, user_id, allowed):
        """One AI-consuming request of a user: counted when it was accepted, counted as a block when it was refused."""
        now = self._clock()
        with self._lock:
            user = self._user(platform, user_id, now)
            if allowed:
                user[0] += 1
                self._counters["ai_requests"] += 1
            else:
                user[1] += 1
                self._counters["rate_limit_blocks"] += 1

    def record_error(self, component, error):
        """Add an error to the log (and the ``errors`` counter). ``error`` is an exception or a short text."""
        self._append(KIND_ERROR, component, error)

    def record_failover(self, route, error):
        """Add a provider failover (``route`` like ``"groq→gemini"``) to the log (and the ``failovers`` counter)."""
        self._append(KIND_FAILOVER, route, error)

    def _append(self, kind, component, error):
        message = safe_text(describe_error(error))  # redaction and clipping happen before the lock is taken
        entry = ErrorEntry(self._wall(), kind, safe_text(component, COMPONENT_CHARS), message)
        with self._lock:
            self._errors.append(entry)
            self._counters["errors" if kind == KIND_ERROR else "failovers"] += 1

    def _user(self, platform, user_id, now):  # lock held
        key = (platform, user_id)
        user = self._users.get(key)
        if user is None:
            user = self._users[key] = [0, 0, now]
            while len(self._users) > self._max_users:
                self._users.popitem(last=False)
                self._evicted_users += 1
        else:
            user[2] = now
            self._users.move_to_end(key)
        return user

    def _remember_chat(self, platform, chat_id, now):  # lock held
        key = (platform, chat_id)
        self._chats[key] = now
        self._chats.move_to_end(key)
        while len(self._chats) > self._max_chats:
            self._chats.popitem(last=False)
            self._evicted_chats += 1

    def reset(self):
        """Forget everything and start counting again (tests, or an operator hook)."""
        with self._lock:
            self._reset_state()

    # ------------------------------------------------------------ reading (copies, never live references)
    def snapshot(self):
        with self._lock:
            users, chats = {}, {}
            for platform, _ in self._users:
                users[platform] = users.get(platform, 0) + 1
            for platform, _ in self._chats:
                chats[platform] = chats.get(platform, 0) + 1
            return Snapshot(self._clock() - self._started, dict(self._counters), users, chats,
                            self._evicted_users, self._evicted_chats)

    def user(self, platform, user_id):
        """Usage of one user, or ``None`` when the user was never seen (or was evicted)."""
        with self._lock:
            entry = self._users.get((platform, user_id))
            if entry is None:
                return None
            return UserUsage(platform, user_id, entry[0], entry[1], max(0.0, self._clock() - entry[2]))

    def top_users(self, limit):
        """The ``limit`` users with the most requests (ties: most recently seen first)."""
        with self._lock:
            now = self._clock()
            rows = [(key, entry[0], entry[1], entry[2]) for key, entry in self._users.items()]
        rows.sort(key=lambda row: (-row[1], -row[3]))
        return [UserUsage(key[0], key[1], requests, blocks, max(0.0, now - seen)) for key, requests, blocks, seen in rows[:limit]]

    def recent_errors(self, limit):
        """The last ``limit`` log entries, newest first."""
        with self._lock:
            entries = list(self._errors)
        return entries[::-1][:limit]


# ---------------------------------------------------------------- process-wide instance and the hooks
stats = Stats()


def _never_raises(function):
    """A bookkeeping hook must never be the reason a user's request fails."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as e:  # pragma: no cover - defensive
            log.debug("stats hook %s failed: %s", function.__name__, type(e).__name__)
            return None
    return wrapper


@_never_raises
def count(name, amount=1):
    return stats.count(name, amount)


@_never_raises
def touch(platform, user_id, chat_id=None):
    stats.touch(platform, user_id, chat_id)


@_never_raises
def record_request(platform, user_id, allowed):
    stats.record_request(platform, user_id, allowed)


@_never_raises
def record_error(component, error):
    stats.record_error(component, error)


@_never_raises
def record_failover(route, error):
    stats.record_failover(route, error)


def snapshot():
    return stats.snapshot()


def user_usage(platform, user_id):
    return stats.user(platform, user_id)


def top_users(limit):
    return stats.top_users(limit)


def recent_errors(limit):
    return stats.recent_errors(limit)


def reset():
    stats.reset()
