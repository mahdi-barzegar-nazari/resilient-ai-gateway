"""Per-user rate limit for requests that can spend provider quota (Groq, Gemini, Tavily).

Both platform adapters call :func:`check_rate_limit` and only react to the returned
:class:`Decision`; everything else lives here, so Telegram and Bale cannot drift apart.

Algorithm: a sliding-window log of *slots*. For every ``(platform, user_id)`` the limiter remembers the times of
its accepted requests; a new request is accepted while at most ``config.RATE_LIMIT_MAX`` slots would be in use
within ``config.RATE_LIMIT_WINDOW_SECONDS``. Rejected requests are not recorded, so spamming never extends a block, and
a user's entry holds at most ``RATE_LIMIT_MAX`` timestamps.

Weighted requests (cost guard): a request normally takes one slot, but a request that runs with the long-mode output cap
takes ``config.LONG_MODE_COST`` slots (see :func:`request_cost`; the slot count is clamped to ``RATE_LIMIT_MAX``, so such a
request is never impossible). An accepted request of cost ``n`` stores ``n`` timestamps, so expiry, ``window_count`` and
the "at most RATE_LIMIT_MAX timestamps" bound need no special cases, and ``retry_after`` is the time until enough of the
oldest slots have expired for *this* request to fit.

Exempt users (:func:`exemption`): ids in ``RATE_LIMIT_EXEMPT_TELEGRAM_IDS`` / ``RATE_LIMIT_EXEMPT_BALE_IDS`` and the admin
ids of the platform skip this limiter and nothing else. :func:`check_rate_limit` still reports their request to the admin
panel's usage numbers; the allow-list and the ban list are checked by the adapters before the limiter is ever reached.

A rejected request asks for a notice at most once per window per user (``Decision.notify``); the rest
are dropped silently. Entries nobody needs any more are swept out (at most once per window, from inside
``check``), so memory follows the number of users active in the last window, not the number ever seen.

Everything is in memory and guarded by one lock that is never held during I/O. The clock is injectable
(``RateLimiter(clock=...)``), so tests never sleep. Settings are read as ``config.NAME`` at call time.
"""
import math
import threading
import time
from collections import deque
from dataclasses import dataclass

import config
from core import stats, usage_watch
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM

# Tools that never reach Groq, Gemini or Tavily: they only call the free Wikipedia / ArXiv APIs, so they
# do not spend the quota this limit protects. Every other tool counts, which means a tool added later is
# limited until someone lists it here on purpose.
QUOTA_FREE_TOOLS = frozenset({"wiki", "arxiv"})


def is_metered_tool(cmd):
    """True when running the tool command ``cmd`` counts against the user's limit."""
    return cmd not in QUOTA_FREE_TOOLS


def is_long_request(session):
    """True when a request that goes through the chat pipeline will run with the long-mode output cap.

    ``session`` is the chat's session (``None`` when it has none yet). Long mode must be on and exam mode off, because exam mode
    wins over long mode everywhere (prompt, token caps). Tool commands never call this: they are charged one slot, even
    ``/debug``, which asks the router for long-length answers on its own (its output is still capped, it just is not weighted).
    """
    return bool(session is not None and session.long_mode and not session.exam_mode)


def request_cost(long_mode):
    """Slots one request uses before clamping: ``config.LONG_MODE_COST`` in long mode, otherwise 1."""
    return max(1, int(config.LONG_MODE_COST)) if long_mode else 1


# ---------------------------------------------------------------- exempt users
EXEMPT_ADMIN = "admin"    # the id is one of the platform's admin ids
EXEMPT_LISTED = "listed"  # the id is in RATE_LIMIT_EXEMPT_<PLATFORM>_IDS


def exempt_lists(platform):
    """``(listed ids, admin ids)`` of one platform, read at call time; empty for an unknown platform."""
    if platform == PLATFORM_TELEGRAM:
        return config.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, config.ADMIN_TELEGRAM_IDS
    if platform == PLATFORM_BALE:
        return config.RATE_LIMIT_EXEMPT_BALE_IDS, config.ADMIN_BALE_IDS
    return (), ()


def exemption(platform, user_id):
    """Why this user skips the rate limiter: ``EXEMPT_ADMIN``, ``EXEMPT_LISTED`` or ``None`` (not exempt)."""
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return None
    listed, admins = exempt_lists(platform)
    if user_id in admins:
        return EXEMPT_ADMIN
    return EXEMPT_LISTED if user_id in listed else None


def is_exempt(platform, user_id):
    return exemption(platform, user_id) is not None


@dataclass(frozen=True)
class Decision:
    """Outcome of one check.

    ``allowed``      the request may proceed (and was counted).
    ``notify``       only when not allowed: send the "wait N seconds" notice now. False means drop silently.
    ``retry_after``  only when not allowed: whole seconds until a request would be accepted again (>= 1).
    ``warning``      only for an admin who has used a lot (``core/usage_watch.py``): a notice to send *before* going on. The request
                     is allowed anyway.
    """
    allowed: bool
    notify: bool = False
    retry_after: int = 0
    warning: str = ""


ALLOWED = Decision(allowed=True)


class _Entry:
    __slots__ = ("hits", "notified_at")

    def __init__(self):
        self.hits = deque()        # times of accepted requests, oldest first
        self.notified_at = None    # when the last notice was requested


class RateLimiter:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._entries = {}
        self._last_sweep = None

    # ------------------------------------------------------------ public API
    def check(self, platform, user_id, cost=1):
        """Count one request of ``(platform, user_id)`` and decide whether it may proceed.

        ``cost`` is the number of window slots the request uses (1 normally, ``request_cost(True)`` in long mode). It is clamped
        to ``[1, RATE_LIMIT_MAX]``, so a request is never impossible however large the cost is configured.

        The check and the counting are one atomic step, so concurrent requests of the same user can
        never both take the last free slots. Does nothing (and stores nothing) when the limit is disabled.
        """
        limit = config.RATE_LIMIT_MAX
        if limit <= 0:
            return ALLOWED
        cost = min(max(1, cost), limit)
        window = config.RATE_LIMIT_WINDOW_SECONDS
        key = (platform, user_id)
        with self._lock:
            now = self._clock()
            self._sweep_if_due(now, window)
            entry = self._entries.get(key)
            if entry is None:
                entry = self._entries[key] = _Entry()
            self._expire_hits(entry, now, window)
            if len(entry.hits) + cost <= limit:
                entry.hits.extend([now] * cost)
                return ALLOWED
            # The oldest ``needed`` slots must expire before this request fits; the last of them to expire decides.
            # (For cost 1 and a full window that is simply the oldest hit, as before.)
            needed = len(entry.hits) + cost - limit
            blocking_hit = entry.hits[needed - 1]
            retry_after = max(1, math.ceil(blocking_hit + window - now))
            notify = self._notice_due(entry, now, window)
            if notify:
                entry.notified_at = now
            return Decision(allowed=False, notify=notify, retry_after=retry_after)

    def sweep(self):
        """Drop entries that no longer matter and return how many were removed."""
        with self._lock:
            return self._sweep(self._clock(), config.RATE_LIMIT_WINDOW_SECONDS)

    def reset(self):
        """Forget every user (tests, or an operator hook)."""
        with self._lock:
            self._entries.clear()
            self._last_sweep = None

    def window_count(self, platform, user_id):
        """Slots one user has used inside the current window (a long-mode request is several). Read-only: it counts and stores nothing."""
        window = config.RATE_LIMIT_WINDOW_SECONDS
        with self._lock:
            entry = self._entries.get((platform, user_id))
            if entry is None:
                return 0
            now = self._clock()
            return sum(1 for hit in entry.hits if now - hit < window)

    def forget(self, platform, user_id):
        """Clear the rate-limit state of one user (admin panel). True when there was anything to clear."""
        with self._lock:
            return self._entries.pop((platform, user_id), None) is not None

    def __len__(self):
        """Number of users currently tracked."""
        with self._lock:
            return len(self._entries)

    # ------------------------------------------------------------ internals (lock held)
    @staticmethod
    def _expire_hits(entry, now, window):
        hits = entry.hits
        while hits and now - hits[0] >= window:
            hits.popleft()

    @staticmethod
    def _notice_due(entry, now, window):
        return entry.notified_at is None or now - entry.notified_at >= window

    def _sweep_if_due(self, now, window):
        if self._last_sweep is None:
            self._last_sweep = now
        elif now - self._last_sweep >= window:
            self._sweep(now, window)

    def _sweep(self, now, window):
        # An entry is stale once all its hits expired AND its notice cooldown is over. Dropping it earlier
        # would forget that a notice was just sent, and the user could get a second one within one window.
        stale = []
        for key, entry in self._entries.items():
            self._expire_hits(entry, now, window)
            if not entry.hits and self._notice_due(entry, now, window):
                stale.append(key)
        for key in stale:
            del self._entries[key]
        self._last_sweep = now
        return len(stale)


limiter = RateLimiter()


def check_rate_limit(platform, user_id, long_mode=False):
    """Count one AI-consuming request of a user. See :class:`Decision`.

    ``long_mode`` says the request runs with the long-mode output cap (:func:`is_long_request`), so it costs
    ``config.LONG_MODE_COST`` slots instead of one. An exempt user (:func:`exemption`) is always allowed and the limiter never
    sees the request; it is still counted for the admin panel. An admin who has used a lot gets ``Decision.warning`` too.
    """
    why = exemption(platform, user_id)
    if why is None:
        decision = limiter.check(platform, user_id, request_cost(long_mode))
    else:
        decision = ALLOWED
        warning = usage_watch.watch.note(usage_watch.REQUESTS, platform, user_id) if why == EXEMPT_ADMIN else None
        if warning:
            decision = Decision(allowed=True, warning=warning)
    stats.record_request(platform, user_id, decision.allowed)  # admin panel numbers; never raises
    return decision
