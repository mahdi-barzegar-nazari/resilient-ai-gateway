"""Where the Telegram <-> Bale links are kept: Supabase (survive restarts) or memory (do not).

A link joins one Telegram chat to one Bale chat; each chat has at most one link. Both stores speak the same calls:
``load()`` every link as ``(tg_chat, bale_chat)``, ``set_link(tg_chat, bale_chat)`` (replacing any link of either chat) and
``delete(tg_chat)``. A failing store raises ``StoreError`` with a message that is safe to show: it never contains the key.
"""
import logging
import threading

import requests

import config
from services.reminder_store import StoreError
from utils.security import redact_secrets

log = logging.getLogger(__name__)

TABLE = "bridge_links"
TIMEOUT_SECONDS = 10
LOAD_LIMIT = 1000

__all__ = ["MemoryLinkStore", "SupabaseLinkStore", "StoreError", "make_store"]


class MemoryLinkStore:
    persistent = False

    def __init__(self):
        self._links, self._lock = {}, threading.Lock()

    def load(self):
        with self._lock:
            return sorted(self._links.items())

    def set_link(self, tg_chat, bale_chat):
        with self._lock:
            for old_tg in [tg for tg, bale in self._links.items() if tg == tg_chat or bale == bale_chat]:
                del self._links[old_tg]
            self._links[int(tg_chat)] = int(bale_chat)

    def delete(self, tg_chat):
        with self._lock:
            self._links.pop(int(tg_chat), None)


class SupabaseLinkStore:
    """The ``bridge_links`` table of a Supabase project through its REST API (PostgREST). See docs/bridge.md for the table."""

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

    def load(self):
        data = self._call("GET", params={"select": "tg_chat,bale_chat", "limit": LOAD_LIMIT}).json()
        try:
            return sorted((int(row["tg_chat"]), int(row["bale_chat"])) for row in data)
        except (KeyError, TypeError, ValueError) as e:
            raise StoreError(f"Unexpected Supabase answer: {type(e).__name__}") from None

    def set_link(self, tg_chat, bale_chat):
        tg_chat, bale_chat = int(tg_chat), int(bale_chat)
        # Both columns are unique, so the chat's old links go first; the insert then cannot collide with them.
        self._call("DELETE", params={"or": f"(tg_chat.eq.{tg_chat},bale_chat.eq.{bale_chat})"})
        self._call("POST", json={"tg_chat": tg_chat, "bale_chat": bale_chat})

    def delete(self, tg_chat):
        self._call("DELETE", params={"tg_chat": f"eq.{int(tg_chat)}"})


def make_store():
    """Supabase when ``SUPABASE_URL`` (https) and ``SUPABASE_KEY`` are set, else memory."""
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        if config.SUPABASE_URL.startswith("https://"):
            return SupabaseLinkStore(config.SUPABASE_URL, config.SUPABASE_KEY)
        log.warning("SUPABASE_URL must start with https://; bridge links are kept in memory only.")
    return MemoryLinkStore()
