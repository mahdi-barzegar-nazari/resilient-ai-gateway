"""Shared test utilities."""
import importlib
import os
import socket
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core import admin, bans, bridge, chat_settings, ratelimit, stats, usage_watch
from core.session import sessions
from services import clients, key_check, web_service
from services.settings_store import MemorySettingsStore
from utils import limits
from telebot.apihelper import ApiTelegramException


class FakeResponse:
    """Minimal ``requests.Response`` look-alike."""

    def __init__(self, data=None, status=200, content=b"", text="", headers=None):
        self._data, self.status_code, self.content, self.text = data, status, content, text
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


def make_api_error(description="Bad Request: can't parse entities"):
    return ApiTelegramException("sendMessage", None, {"description": description, "error_code": 400})


def tg_message(chat=1, user=111, text="hi", chat_type="private", **extra):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat, type=chat_type), from_user=SimpleNamespace(id=user), text=text, message_id=7, **extra
    )


def tg_call(data, chat=1, user=111, message_id=55):
    return SimpleNamespace(
        id="cb-1", data=data, from_user=SimpleNamespace(id=user),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=message_id),
    )


class BaseTestCase(unittest.TestCase):
    """Isolates every test: empty session store, open allow-list, no rate limit, no real sleeping."""

    def setUp(self):
        sessions._sessions.clear()
        ratelimit.limiter.reset()
        stats.reset()  # admin-panel numbers and bans are process-wide too
        bans.clear()
        bridge.service.reset()   # links, codes and delivery functions of the Telegram <-> Bale bridge
        self.addCleanup(bridge.service.reset)
        limits.set_unlimited(False)   # the admin switch is per thread and would otherwise leak from one test into the next
        self.addCleanup(limits.set_unlimited, False)
        usage_watch.watch.reset()
        chat_settings.service.reset(store=MemorySettingsStore(), background=False)   # nothing is kept across tests
        self.addCleanup(chat_settings.service.reset, MemorySettingsStore(), False)
        patches = [
            mock.patch.object(config, "ALLOWED_USERS", []),
            mock.patch.object(config, "RATE_LIMIT_MAX", 0),  # off, so only the rate-limit tests ever hit it
            mock.patch.object(config, "LONG_MODE_COST", 3),
            mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", []),
            mock.patch.object(config, "RATE_LIMIT_EXEMPT_BALE_IDS", []),
            mock.patch("time.sleep", lambda *_: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class Recorder:
    """Records calls made to patched methods and lets tests inspect them."""

    def __init__(self):
        self.calls = []

    def make(self, name, result=None):
        def function(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return result
        return function

    def of(self, name):
        return [c for c in self.calls if c[0] == name]

    def texts(self, name="reply_to"):
        """Texts of reply_to/send_message calls (the text is the 2nd/2nd positional argument)."""
        return [c[1][1] for c in self.of(name)]


TELEGRAM_BOT_METHODS = (
    "reply_to", "send_message", "send_chat_action", "answer_callback_query",
    "edit_message_text", "edit_message_reply_markup", "get_file", "download_file", "send_voice", "send_document", "set_my_commands",
    "send_photo", "send_video", "send_audio", "get_me",
)


def patch_bot(testcase, app, **results):
    """Replace every network-facing method of ``app.bot`` with a recorder; returns the Recorder."""
    recorder = Recorder()
    for name in TELEGRAM_BOT_METHODS:
        p = mock.patch.object(app.bot, name, recorder.make(name, results.get(name)))
        p.start()
        testcase.addCleanup(p.stop)
    return recorder


# ---------------------------------------------------------------- API key rotation helpers
class FakeClock:
    """Injectable clock: time only moves when a test calls ``advance``, so no test ever sleeps."""

    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def forbid_network(testcase):
    """Fail the test if it tries to resolve a host name: nothing in the admin tests may reach a provider, even by accident."""
    attempts = []

    def refuse(host, *args, **kwargs):
        attempts.append(host)
        raise OSError("the tests must not use the network")

    patcher = mock.patch.object(socket, "getaddrinfo", refuse)
    patcher.start()
    testcase.addCleanup(lambda: testcase.assertEqual(attempts, [], "the test tried to reach the network"))
    testcase.addCleanup(patcher.stop)


REAL_KEY_REQUESTS = dict(key_check.REQUESTS)  # the real tiny requests, for the tests that run them against mocked SDKs


def isolate_admin_state(testcase, telegram_admins=(), bale_admins=(), clock=None):
    """Fresh admin-panel state for one test; returns the FakeClock that drives every time-dependent part of it.

    Replaces the process-wide stats, ban list, runtime settings, rate limiter and search cache by new instances on the
    returned clock, pins the five runtime settings to known values (search planner on, 20 requests per 60 s, long mode capped
    at 4096 tokens and costing 3 slots), empties the rate-limit exempt lists and sets the admin ids. The three tiny requests
    behind ``/admin keys test`` are replaced by offline fakes that always succeed, so no test can reach a provider by accident.
    Everything is put back when the test ends, including any ``config`` attribute the panel assigned.
    """
    clock = clock or FakeClock()
    patches = [
        mock.patch.object(config, "ADMIN_TELEGRAM_IDS", list(telegram_admins)),
        mock.patch.object(config, "ADMIN_BALE_IDS", list(bale_admins)),
        mock.patch.object(config, "SEARCH_PLANNER_ENABLED", True),
        mock.patch.object(config, "RATE_LIMIT_MAX", 20),
        mock.patch.object(config, "RATE_LIMIT_WINDOW_SECONDS", 60.0),
        mock.patch.object(config, "LONG_MODE_MAX_TOKENS", 4096),
        mock.patch.object(config, "LONG_MODE_COST", 3),
        mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", []),
        mock.patch.object(config, "RATE_LIMIT_EXEMPT_BALE_IDS", []),
        mock.patch.object(stats, "stats", stats.Stats(clock=clock, wall=clock)),
        mock.patch.object(bans, "bans", bans.BanList(clock=clock)),
        mock.patch.object(ratelimit, "limiter", ratelimit.RateLimiter(clock=clock)),
        mock.patch.object(web_service, "search_cache", web_service.TTLCache(clock=clock)),
        mock.patch.dict(key_check.REQUESTS, {provider: (lambda key: "ok", None) for provider in key_check.PROVIDERS}),
    ]
    for patcher in patches:
        patcher.start()
        testcase.addCleanup(patcher.stop)
    forbid_network(testcase)
    # Created after the pins above, so the "env values" the panel resets to are exactly these.
    patcher = mock.patch.object(admin, "settings", admin.RuntimeSettings())
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return clock


class ReloadedConfig:
    """Re-import ``config`` under a patched environment and restore it afterwards (a value of ``None`` removes the variable)."""

    def __init__(self, **env):
        self._env = env
        self._patch = None

    def __enter__(self):
        base = {name: value for name, value in os.environ.items() if name not in self._env}
        base.update({name: value for name, value in self._env.items() if value is not None})
        self._patch = mock.patch.dict(os.environ, base, clear=True)
        self._patch.start()
        return importlib.reload(config)

    def __exit__(self, *exc_info):
        self._patch.stop()
        importlib.reload(config)


class FakeHttpError(Exception):
    """Shaped like ``groq.APIStatusError`` / ``requests.HTTPError``: ``status_code`` and ``response.headers``."""

    def __init__(self, status, headers=None, message=None):
        super().__init__(message or f"HTTP {status}")
        self.status_code = status
        self.response = SimpleNamespace(status_code=status, headers=headers or {})


def raise_error(error):
    """``raise`` as an expression, so a one-line fake provider can fail: ``lambda key: raise_error(ValueError("x"))``."""
    raise error


def raise_http(status, headers=None):
    raise_error(FakeHttpError(status, headers))


class FakeGenaiError(Exception):
    """Shaped like ``google.genai.errors.APIError``: ``code``, ``status`` (a string) and ``message``."""

    def __init__(self, code, status, message=""):
        super().__init__(f"{code} {status}. {message}")
        self.code, self.status, self.message = code, status, message


# Same class names as the real SDK errors: the pool recognises network failures by name, not by import.
class APITimeoutError(Exception):
    pass


class APIConnectionError(Exception):
    pass


ROTATION_DEFAULTS = {
    "KEY_MAX_ATTEMPTS": 3,
    "KEY_RETRY_BUDGET_SECONDS": 90.0,
    "KEY_COOLDOWN_RATE_LIMIT": 60.0,
    "KEY_COOLDOWN_RATE_LIMIT_MAX": 300.0,
    "KEY_COOLDOWN_TRANSIENT": 15.0,
    "KEY_COOLDOWN_AUTH": 3600.0,
}


def pin_rotation_settings(testcase):
    """Fix the rotation constants so a developer's environment variables cannot change test outcomes."""
    for name, value in ROTATION_DEFAULTS.items():
        patcher = mock.patch.object(config, name, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)


# ---------------------------------------------------------------- scripted provider clients (search planner, web enrichment)
class ScriptedProvider:
    """Records the keyword arguments of every call and plays back ``outcomes`` in order (the last one repeats).

    An outcome is an exception (raised), a callable (called with the request kwargs; its result is the answer) or the text
    of the answer itself.
    """

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or [""]
        self.calls = []

    def _answer(self, kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome(kwargs) if callable(outcome) else outcome


class FakeGroq(ScriptedProvider):
    """Stands in for ``clients.groq_client``."""

    def __init__(self, *outcomes):
        super().__init__(*outcomes)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        text = self._answer(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


class FakeGemini(ScriptedProvider):
    """Stands in for ``clients.gemini_client``."""

    def __init__(self, *outcomes):
        super().__init__(*outcomes)
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **kwargs):
        return SimpleNamespace(text=self._answer(kwargs))


def install_providers(testcase, groq=None, gemini=None):
    """Make ``clients`` hold exactly these fake providers (``None`` = key not configured) for one test."""
    for name, value in (("groq_client", groq), ("gemini_client", gemini), ("gemini_pdf_client", gemini)):
        patcher = mock.patch.object(clients, name, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)
