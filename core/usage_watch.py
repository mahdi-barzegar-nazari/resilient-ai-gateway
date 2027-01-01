"""Heavy-use notice for admins. It never blocks anything.

Admins skip every usage limit (see ``utils/limits.py``), so this is the only brake there is: when an admin has made
``ADMIN_WARN_REQUESTS`` AI requests within ``ADMIN_WARN_WINDOW_HOURS``, or relayed ``ADMIN_WARN_FILES`` bridge files within a
day, :meth:`UsageWatch.note` returns a one-line Persian notice for the caller to send, at most once per window for each kind.
The request that triggered it still goes through. A threshold of 0 turns that notice off.

Everything is in memory (gone after a restart) and guarded by one lock that is never held during I/O. Each admin keeps at most
``limit`` timestamps per kind, so memory does not grow with heavy use. The clock is injectable, so tests never sleep.
"""
import threading
import time
from collections import deque

import config

REQUESTS = "requests"
FILES = "files"
DAY_SECONDS = 86400.0


def _rule(kind):
    """``(limit, window seconds)`` of one kind, read at call time."""
    if kind == REQUESTS:
        return int(config.ADMIN_WARN_REQUESTS), float(config.ADMIN_WARN_WINDOW_HOURS) * 3600.0
    if kind == FILES:
        return int(config.ADMIN_WARN_FILES), DAY_SECONDS
    return 0, 0.0


def _window_text(seconds):
    hours = seconds / 3600.0
    if hours >= 1:
        return f"{hours:g} ساعت"
    return f"{max(1, round(seconds / 60))} دقیقه"


def warning_text(kind, count, window):
    what = "درخواست هوش مصنوعی" if kind == REQUESTS else "فایل از طریق پل"
    return (
        f"⚠️ مصرف بالا: در {_window_text(window)} گذشته {count} {what} فرستاده‌اید.\n"
        "برای شما محدودیتی نیست و درخواست‌تان انجام می‌شود؛ این فقط یادآوری است، چون سهمیه‌ی رایگان سرویس‌ها محدود است."
    )


class UsageWatch:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._hits = {}      # (kind, platform, user_id) -> deque of times, newest last, at most ``limit`` long
        self._warned = {}    # same key -> time of the last notice

    def note(self, kind, platform, user_id):
        """Count one use. Returns the notice text when the threshold was just reached (and none was sent this window), else None."""
        limit, window = _rule(kind)
        if limit <= 0 or window <= 0:
            return None
        key = (kind, platform, user_id)
        with self._lock:
            now = self._clock()
            hits = self._hits.get(key)
            if hits is None or hits.maxlen != limit:
                hits = self._hits[key] = deque(hits or (), maxlen=limit)
            hits.append(now)
            if len(hits) < limit or now - hits[0] >= window:
                return None
            last = self._warned.get(key)
            if last is not None and now - last < window:
                return None
            self._warned[key] = now
            return warning_text(kind, limit, window)

    def reset(self):
        with self._lock:
            self._hits.clear()
            self._warned.clear()


watch = UsageWatch()
