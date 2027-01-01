"""Where reminders are kept: Supabase (survives restarts) or memory (does not).

Both stores speak the same three calls: ``load()`` every waiting reminder, ``add(...)`` one and get it back with its id, and
``delete(id)``. A failing store raises ``StoreError`` with a message that is safe to show: it never contains the key.
"""
import itertools
import logging
import threading
from datetime import datetime, timezone
from typing import NamedTuple

import requests

import config
from services import reminder_time
from services.paging import fetch_all
from utils.security import redact_secrets

log = logging.getLogger(__name__)

TABLE = "reminders"
TIMEOUT_SECONDS = 10
LOAD_LIMIT = 2000


class Reminder(NamedTuple):
    id: int
    platform: str
    chat_id: int
    due: datetime      # aware, UTC
    text: str
    repeat: str = None  # a repeat rule (see services/reminder_time.py) or None for a one-off reminder


class StoreError(Exception):
    """The store could not be reached or refused the request."""


class MemoryStore:
    persistent = False

    def __init__(self):
        self._rows, self._ids, self._lock = {}, itertools.count(1), threading.Lock()

    def load(self):
        with self._lock:
            return sorted(self._rows.values(), key=lambda r: r.due)

    def ping(self):
        pass

    def add(self, platform, chat_id, due, text, repeat=None):
        with self._lock:
            row = Reminder(next(self._ids), platform, int(chat_id), due, text, repeat)
            self._rows[row.id] = row
            return row

    def update_due(self, reminder_id, due):
        with self._lock:
            if reminder_id in self._rows:
                self._rows[reminder_id] = self._rows[reminder_id]._replace(due=due)

    def delete(self, reminder_id):
        with self._lock:
            self._rows.pop(reminder_id, None)


def _parse_time(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


class SupabaseStore:
    """The ``reminders`` table of a Supabase project through its REST API (PostgREST). See docs/reminders.md for the table."""

    persistent = True

    def __init__(self, url, key, session=None):
        self.base = f"{url}/rest/v1/{TABLE}"
        self.http = session or requests
        self.headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _call(self, method, params=None, json=None, prefer=None):
        headers = dict(self.headers, **({"Prefer": prefer} if prefer else {}))
        try:
            resp = self.http.request(method, self.base, params=params, json=json, headers=headers, timeout=TIMEOUT_SECONDS)
        except requests.RequestException as e:
            raise StoreError(redact_secrets(f"Supabase unreachable: {type(e).__name__}")) from None
        if resp.status_code >= 300:
            detail = redact_secrets((getattr(resp, "text", "") or "")[:200])
            raise StoreError(f"Supabase answered {resp.status_code}: {detail}")
        return resp

    @staticmethod
    def _row(data):
        rule = data.get("repeat_rule")
        return Reminder(int(data["id"]), data["platform"], int(data["chat_id"]), _parse_time(data["due_at"]), data["text"],
                        rule if rule and reminder_time.valid_rule(rule) else None)

    def load(self):
        def page(size, offset):
            params = {"select": "*", "order": "due_at.asc,id.asc", "limit": size, "offset": offset}
            try:
                return list(self._call("GET", params=params).json())
            except (TypeError, ValueError) as e:
                raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

        data = fetch_all(page, LOAD_LIMIT)
        try:
            return [self._row(item) for item in data]
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def add(self, platform, chat_id, due, text, repeat=None):
        body = {"platform": platform, "chat_id": int(chat_id), "due_at": due.astimezone(timezone.utc).isoformat(), "text": text}
        if repeat:  # sent only when set, so a table made before repeating reminders existed keeps working for one-off ones
            body["repeat_rule"] = repeat
        data = self._call("POST", json=body, prefer="return=representation").json()
        try:
            return self._row(data[0])
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def ping(self):
        """A one-row read: it counts as database activity, which keeps a free Supabase project from being paused."""
        self._call("GET", params={"select": "id", "limit": 1})

    def update_due(self, reminder_id, due):
        self._call("PATCH", params={"id": f"eq.{int(reminder_id)}"}, json={"due_at": due.astimezone(timezone.utc).isoformat()})

    def delete(self, reminder_id):
        self._call("DELETE", params={"id": f"eq.{int(reminder_id)}"})


def make_store():
    """Supabase when ``SUPABASE_URL`` (https) and ``SUPABASE_KEY`` are set, else memory."""
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        if config.SUPABASE_URL.startswith("https://"):
            return SupabaseStore(config.SUPABASE_URL, config.SUPABASE_KEY)
        log.warning("SUPABASE_URL must start with https://; reminders are kept in memory only.")
    return MemoryStore()
