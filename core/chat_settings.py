"""Per-chat settings that survive a restart (Supabase), written in the background.

``Session`` holds a few switches a person sets from the menu or with a command: the model choice, memory, exam and long mode, the
model tag, voice replies and bridge mode. On the free Render plan the process restarts now and then, and every chat used to fall
back to the defaults. This module keeps those switches (never a message, a history or a file) in the ``chat_settings`` table:

* ``load()`` reads every row once at start-up into a cache; a session created later starts from its cached row.
* ``changed()`` runs whenever a session's switches change. It updates the cache and queues one write. Writes go through a single
  daemon thread, newest value per chat wins, so a click never waits for the network and two quick clicks cannot land out of order.
* Without Supabase the store keeps nothing and ``changed()`` does no work: nothing here can make the bot worse than before.
* A failing store is logged (redacted) and skipped. The settings stay in memory, and the next change of that chat writes them all.
"""
import logging
import threading

from services import settings_store
from utils.security import redact_secrets

log = logging.getLogger(__name__)


class ChatSettings:
    def __init__(self, store=None, background=True):
        self._store = store if store is not None else settings_store.MemorySettingsStore()
        self._background = background
        self._cache = {}
        self._pending = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._worker = None

    @property
    def persistent(self):
        return bool(getattr(self._store, "persistent", False))

    def load(self):
        """Read every saved row into the cache. Returns how many chats were loaded; a failing store is logged and gives 0."""
        try:
            rows = self._store.load_all()
        except Exception as e:
            log.warning("Could not load the chat settings (using defaults): %s", redact_secrets(e))
            return 0
        with self._lock:
            self._cache = {key: dict(value) for key, value in rows.items()}
        return len(rows)

    def saved(self, platform, chat_id):
        """A copy of the saved settings of a chat; empty when there are none."""
        with self._lock:
            return dict(self._cache.get((platform, int(chat_id)), {}))

    def changed(self, platform, chat_id, data):
        """The switches of a chat are now ``data``: remember them and, when they differ from what is saved, queue one write."""
        if not self.persistent:
            return
        key = (platform, int(chat_id))
        with self._lock:
            if self._cache.get(key) == data:
                return
            self._cache[key] = dict(data)
            self._pending[key] = dict(data)
            self._idle.clear()
            if self._background:
                self._ensure_worker()
        if self._background:
            self._wake.set()
        else:
            self._drain()

    def flush(self, timeout=10.0):
        """Wait until every queued write was tried (shutdown and tests). True when nothing is left."""
        if not self._background:
            self._drain()
            return True
        self._wake.set()
        return self._idle.wait(timeout)

    def reset(self, store=None, background=None):
        """Forget everything (tests); optionally with another store."""
        self.flush(1.0)
        with self._lock:
            self._cache.clear()
            self._pending.clear()
            if store is not None:
                self._store = store
            if background is not None:
                self._background = background
            self._idle.set()

    # ------------------------------------------------------------ the writer
    def _ensure_worker(self):
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name="chat-settings-writer", daemon=True)
            self._worker.start()

    def _run(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            self._drain()

    def _drain(self):
        while True:
            with self._lock:
                if not self._pending:
                    self._idle.set()
                    return
                key, data = self._pending.popitem()
            try:
                self._store.save(key[0], key[1], data)
            except Exception as e:     # a store problem must never reach a handler or stop the writer
                log.warning("Could not save the settings of a chat (kept in memory): %s", redact_secrets(e))


service = ChatSettings(settings_store.make_store())
