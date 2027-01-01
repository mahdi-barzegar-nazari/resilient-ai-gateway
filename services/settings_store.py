"""Where the per-chat settings are kept: Supabase (survive restarts) or nowhere (a restart resets them).

A row holds the settings of one chat as a small JSON object (the model choice and the on/off switches, never a message). Both
stores speak the same calls: ``load_all()`` every chat's settings as ``{(platform, chat_id): dict}`` and
``save(platform, chat_id, data)`` (insert or replace). A failing store raises ``StoreError`` with a message that is safe to show:
it never contains the key.
"""
import logging
from datetime import datetime, timezone

import requests

import config
from services.paging import fetch_all
from services.reminder_store import StoreError
from utils.security import redact_secrets

log = logging.getLogger(__name__)

TABLE = "chat_settings"
TIMEOUT_SECONDS = 10
LOAD_LIMIT = 5000
PLATFORMS = ("tg", "bale")

__all__ = ["MemorySettingsStore", "SupabaseSettingsStore", "StoreError", "make_store"]


class MemorySettingsStore:
    """Nothing is kept: without Supabase a session's settings live and die with the process, as they always did."""

    persistent = False

    def load_all(self):
        return {}

    def save(self, platform, chat_id, data):
        return None


class SupabaseSettingsStore:
    """The ``chat_settings`` table of a Supabase project through its REST API (PostgREST). See docs/settings.md for the table."""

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

    def load_all(self):
        def page(size, offset):
            params = {"select": "platform,chat_id,data", "order": "platform.asc,chat_id.asc", "limit": size, "offset": offset}
            got = self._call("GET", params=params).json()
            if not isinstance(got, list):
                raise StoreError("Unexpected Supabase answer: not a list")
            return got

        rows = fetch_all(page, LOAD_LIMIT)
        loaded = {}
        for row in rows:
            try:
                platform, chat_id, data = row["platform"], int(row["chat_id"]), row["data"]
            except (KeyError, TypeError, ValueError):
                continue     # one bad row must not cost every other chat its settings
            if platform in PLATFORMS and isinstance(data, dict):
                loaded[(platform, chat_id)] = data
        return loaded

    def save(self, platform, chat_id, data):
        row = {"platform": platform, "chat_id": int(chat_id), "data": data, "updated_at": datetime.now(timezone.utc).isoformat()}
        self._call("POST", params={"on_conflict": "platform,chat_id"}, json=row, prefer="resolution=merge-duplicates,return=minimal")


def make_store():
    """Supabase when ``SUPABASE_URL`` (https) and ``SUPABASE_KEY`` are set, else nothing is kept."""
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        if config.SUPABASE_URL.startswith("https://"):
            return SupabaseSettingsStore(config.SUPABASE_URL, config.SUPABASE_KEY)
        log.warning("SUPABASE_URL must start with https://; chat settings are not kept across restarts.")
    return MemorySettingsStore()
