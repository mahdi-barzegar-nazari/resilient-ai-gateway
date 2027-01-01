"""Where personal notes are kept: the Supabase table ``notes`` (survives restarts) or memory (does not).

Both stores speak the same calls and every one of them is scoped to ``(platform, chat_id)``: a chat can only ever read, count or
delete its own notes, whatever id it types. ``StoreError`` (shared with the reminder store) carries a message that is safe to
show: it never contains the key.
"""
import itertools
import logging
import threading
from datetime import datetime, timezone
from typing import NamedTuple

import requests

import config
from services.paging import fetch_all
from services.reminder_store import StoreError
from utils.security import redact_secrets

log = logging.getLogger(__name__)

TABLE = "notes"
TIMEOUT_SECONDS = 10


class Note(NamedTuple):
    id: int
    platform: str
    chat_id: int
    text: str
    created: datetime      # aware, UTC


class MemoryStore:
    persistent = False

    def __init__(self):
        self._rows, self._ids, self._lock = {}, itertools.count(1), threading.Lock()

    def add(self, platform, chat_id, text):
        with self._lock:
            row = Note(next(self._ids), platform, int(chat_id), text, datetime.now(timezone.utc))
            self._rows[row.id] = row
            return row

    def list(self, platform, chat_id, limit):
        with self._lock:
            mine = [r for r in self._rows.values() if r.platform == platform and r.chat_id == int(chat_id)]
        return sorted(mine, key=lambda r: r.id, reverse=True)[:limit]

    def get(self, platform, chat_id, note_id):
        with self._lock:
            row = self._rows.get(note_id)
        return row if row and row.platform == platform and row.chat_id == int(chat_id) else None

    def count(self, platform, chat_id, upto):
        return len(self.list(platform, chat_id, upto))

    def reached(self, platform, chat_id, number):
        """True when this chat has at least ``number`` notes."""
        return self.count(platform, chat_id, number) >= number

    def delete(self, platform, chat_id, note_id):
        with self._lock:
            row = self._rows.get(note_id)
            if row and row.platform == platform and row.chat_id == int(chat_id):
                del self._rows[note_id]
                return True
        return False

    def delete_all(self, platform, chat_id):
        with self._lock:
            ids = [r.id for r in self._rows.values() if r.platform == platform and r.chat_id == int(chat_id)]
            for note_id in ids:
                del self._rows[note_id]
        return len(ids)


def _parse_time(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


class SupabaseStore:
    """The ``notes`` table of a Supabase project through its REST API (PostgREST). See docs/notes.md for the table."""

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
    def _scope(platform, chat_id, **extra):
        return dict({"platform": f"eq.{platform}", "chat_id": f"eq.{int(chat_id)}"}, **extra)

    @staticmethod
    def _row(data):
        return Note(int(data["id"]), data["platform"], int(data["chat_id"]), data["text"], _parse_time(data["created_at"]))

    def _rows(self, resp):
        try:
            return [self._row(item) for item in resp.json()]
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def add(self, platform, chat_id, text):
        body = {"platform": platform, "chat_id": int(chat_id), "text": text}
        rows = self._rows(self._call("POST", json=body, prefer="return=representation"))
        if not rows:
            raise StoreError("Unexpected Supabase answer: IndexError")
        return rows[0]

    def list(self, platform, chat_id, limit):
        def page(size, offset):
            params = self._scope(platform, chat_id, select="*", order="id.desc", limit=size, offset=offset)
            return self._rows(self._call("GET", params=params))

        return fetch_all(page, int(limit))

    def get(self, platform, chat_id, note_id):
        params = self._scope(platform, chat_id, select="*", id=f"eq.{int(note_id)}", limit=1)
        rows = self._rows(self._call("GET", params=params))
        return rows[0] if rows else None

    def _ids(self, platform, chat_id, size, offset):
        params = self._scope(platform, chat_id, select="id", order="id.desc", limit=size, offset=offset)
        try:
            return list(self._call("GET", params=params).json())
        except (TypeError, ValueError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def count(self, platform, chat_id, upto):
        return len(fetch_all(lambda size, offset: self._ids(platform, chat_id, size, offset), int(upto)))

    def reached(self, platform, chat_id, number):
        """True when this chat has at least ``number`` notes: one request, it asks for the ``number``-th row."""
        return bool(self._ids(platform, chat_id, 1, int(number) - 1))

    def delete(self, platform, chat_id, note_id):
        """True when a row of THIS chat was deleted (the filter carries the chat, so another chat's id deletes nothing)."""
        params = self._scope(platform, chat_id, id=f"eq.{int(note_id)}")
        return bool(self._rows(self._call("DELETE", params=params, prefer="return=representation")))

    def delete_all(self, platform, chat_id):
        return len(self._rows(self._call("DELETE", params=self._scope(platform, chat_id), prefer="return=representation")))


def make_store():
    """Supabase when ``SUPABASE_URL`` (https) and ``SUPABASE_KEY`` are set, else memory."""
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        if config.SUPABASE_URL.startswith("https://"):
            return SupabaseStore(config.SUPABASE_URL, config.SUPABASE_KEY)
        log.warning("SUPABASE_URL must start with https://; notes are kept in memory only.")
    return MemoryStore()
