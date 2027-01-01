"""Where expenses are kept: the Supabase table ``expenses`` (survives restarts) or memory (does not).

Same rules as the notes store: every call is scoped to ``(platform, chat_id)`` (in Supabase the filter is part of every request),
and ``StoreError`` (shared with the reminder store) carries a message that never contains the key.
"""
import itertools
import logging
import threading
from datetime import date
from typing import NamedTuple

import requests

import config
from services.paging import fetch_all
from services.reminder_store import StoreError
from utils.security import redact_secrets

log = logging.getLogger(__name__)

TABLE = "expenses"
TIMEOUT_SECONDS = 10


class Expense(NamedTuple):
    id: int
    platform: str
    chat_id: int
    amount: int           # whole units of the currency (a label only)
    category: str
    note: str
    day: date             # the day it was spent, in the bot's time zone


class MemoryStore:
    persistent = False

    def __init__(self):
        self._rows, self._ids, self._lock = {}, itertools.count(1), threading.Lock()

    def add(self, platform, chat_id, amount, category, note, day):
        with self._lock:
            row = Expense(next(self._ids), platform, int(chat_id), int(amount), category, note, day)
            self._rows[row.id] = row
            return row

    def _mine(self, platform, chat_id):
        return [r for r in self._rows.values() if r.platform == platform and r.chat_id == int(chat_id)]

    def between(self, platform, chat_id, start, end, limit):
        """Rows with ``start <= day < end``, newest first (by day, then id), at most ``limit``."""
        with self._lock:
            mine = [r for r in self._mine(platform, chat_id) if start <= r.day < end]
        return sorted(mine, key=lambda r: (r.day, r.id), reverse=True)[:limit]

    def latest(self, platform, chat_id):
        with self._lock:
            mine = self._mine(platform, chat_id)
        return max(mine, key=lambda r: r.id) if mine else None

    def count(self, platform, chat_id, upto):
        with self._lock:
            return min(len(self._mine(platform, chat_id)), upto)

    def reached(self, platform, chat_id, number):
        """True when this chat has at least ``number`` expenses."""
        return self.count(platform, chat_id, number) >= number

    def delete(self, platform, chat_id, expense_id):
        with self._lock:
            row = self._rows.get(expense_id)
            if row and row.platform == platform and row.chat_id == int(chat_id):
                del self._rows[expense_id]
                return True
        return False

    def delete_all(self, platform, chat_id):
        with self._lock:
            ids = [r.id for r in self._mine(platform, chat_id)]
            for expense_id in ids:
                del self._rows[expense_id]
        return len(ids)


class SupabaseStore:
    """The ``expenses`` table of a Supabase project through its REST API (PostgREST). See docs/expenses.md for the table."""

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
        return Expense(int(data["id"]), data["platform"], int(data["chat_id"]), int(data["amount"]), data["category"],
                       data.get("note") or "", date.fromisoformat(str(data["spent_on"])[:10]))

    def _rows(self, resp):
        try:
            return [self._row(item) for item in resp.json()]
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def add(self, platform, chat_id, amount, category, note, day):
        body = {"platform": platform, "chat_id": int(chat_id), "amount": int(amount), "category": category, "note": note,
                "spent_on": day.isoformat()}
        rows = self._rows(self._call("POST", json=body, prefer="return=representation"))
        if not rows:
            raise StoreError("Unexpected Supabase answer: IndexError")
        return rows[0]

    def between(self, platform, chat_id, start, end, limit):
        window = f"(spent_on.gte.{start.isoformat()},spent_on.lt.{end.isoformat()})"

        def page(size, offset):
            params = self._scope(platform, chat_id, select="*", order="spent_on.desc,id.desc", limit=size, offset=offset,
                                 **{"and": window})
            return self._rows(self._call("GET", params=params))

        return fetch_all(page, int(limit))

    def latest(self, platform, chat_id):
        params = self._scope(platform, chat_id, select="*", order="id.desc", limit=1)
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
        """True when this chat has at least ``number`` expenses: one request, it asks for the ``number``-th row."""
        return bool(self._ids(platform, chat_id, 1, int(number) - 1))

    def delete(self, platform, chat_id, expense_id):
        """True when a row of THIS chat was deleted (the filter carries the chat, so another chat's id deletes nothing)."""
        params = self._scope(platform, chat_id, id=f"eq.{int(expense_id)}")
        return bool(self._rows(self._call("DELETE", params=params, prefer="return=representation")))

    def delete_all(self, platform, chat_id):
        return len(self._rows(self._call("DELETE", params=self._scope(platform, chat_id), prefer="return=representation")))


def make_store():
    """Supabase when ``SUPABASE_URL`` (https) and ``SUPABASE_KEY`` are set, else memory."""
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        if config.SUPABASE_URL.startswith("https://"):
            return SupabaseStore(config.SUPABASE_URL, config.SUPABASE_KEY)
        log.warning("SUPABASE_URL must start with https://; expenses are kept in memory only.")
    return MemoryStore()
