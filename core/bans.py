"""Temporary, in-memory bans set from the admin panel (``/admin ban``).

A ban is addressed by ``(platform, user_id)`` and lasts a number of minutes; it is never permanent and it is gone after a
restart. The adapters ask :func:`is_banned` right after the allow-list and before the rate limiter, and silently drop the
message of a banned user.

The list is bounded: it never holds more than ``MAX_BANS`` active bans (expired ones are swept first); when it is full a
new ban is refused instead of silently lifting an old one. One lock, never held during I/O, and an injectable clock, so
tests never sleep. Everything here is ids and times; there is no message text.
"""
import threading
import time

MAX_BANS = 1000


class BanList:
    def __init__(self, clock=time.monotonic, max_entries=MAX_BANS):
        self._clock = clock
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._until = {}  # (platform, user_id) -> clock value at which the ban ends

    def ban(self, platform, user_id, minutes):
        """Ban for ``minutes`` (a new ban replaces the previous one). False when the list is full."""
        key = (platform, user_id)
        with self._lock:
            now = self._clock()
            if key not in self._until and len(self._until) >= self._max_entries:
                self._sweep(now)
                if len(self._until) >= self._max_entries:
                    return False
            self._until[key] = now + minutes * 60
            return True

    def unban(self, platform, user_id):
        """Lift a ban. True when the user really was banned."""
        with self._lock:
            until = self._until.pop((platform, user_id), None)
            return until is not None and until > self._clock()

    def is_banned(self, platform, user_id):
        key = (platform, user_id)
        with self._lock:
            until = self._until.get(key)
            if until is None:
                return False
            if until <= self._clock():
                del self._until[key]
                return False
            return True

    def remaining(self, platform, user_id):
        """Seconds left of a user's ban; 0 when the user is not banned."""
        with self._lock:
            return max(0.0, self._until.get((platform, user_id), 0.0) - self._clock())

    def active(self):
        """``[(platform, user_id, seconds_left)]`` of the bans in force, the ones ending soonest first."""
        with self._lock:
            now = self._clock()
            self._sweep(now)
            rows = [(platform, user_id, until - now) for (platform, user_id), until in self._until.items()]
        return sorted(rows, key=lambda row: row[2])

    def clear(self):
        with self._lock:
            self._until.clear()

    def __len__(self):
        with self._lock:
            self._sweep(self._clock())
            return len(self._until)

    def _sweep(self, now):  # lock held
        for key in [key for key, until in self._until.items() if until <= now]:
            del self._until[key]


# ---------------------------------------------------------------- process-wide instance
bans = BanList()


def ban(platform, user_id, minutes):
    return bans.ban(platform, user_id, minutes)


def unban(platform, user_id):
    return bans.unban(platform, user_id)


def is_banned(platform, user_id):
    return bans.is_banned(platform, user_id)


def remaining(platform, user_id):
    return bans.remaining(platform, user_id)


def active():
    return bans.active()


def clear():
    bans.clear()
