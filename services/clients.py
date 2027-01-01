"""Provider SDK clients, created once at import time from the configured keys.

A client is ``None`` when its API key is missing; callers must check before use.
Other modules access them as ``clients.groq_client`` (module attribute lookup at call
time) so tests can replace them.

Several keys per provider
-------------------------
With exactly one key the plain SDK client is returned, built exactly as before. With two or more keys
the client is a small facade exposing only the calls this project makes (``chat.completions.create``,
``audio.transcriptions.create``, ``models.generate_content``); each call runs through a
``services.key_pool.KeyPool``, which rotates to the next key on 429/quota, timeout, connection error,
5xx or an empty answer. Every key gets its own SDK client with **SDK-level retries disabled**, so the
SDK's back-off cannot multiply the bound set by ``config.KEY_MAX_ATTEMPTS``. Both Gemini clients (normal
and long-timeout PDF) share one pool, so a cooldown learned through one applies to the other.
"""
from types import SimpleNamespace

import requests

import config
from groq import Groq
from google import genai
from google.genai import types
from services import truncation
from services.key_pool import EMPTY_ANSWER, KeyPool


def _make_groq(key, max_retries):
    return Groq(api_key=key, max_retries=max_retries, timeout=60.0)


def _make_gemini(key, timeout_ms):
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=timeout_ms))


# Speech settings (``speechConfig``) exist only in the beta API: the SDK's default endpoint (``/v1``) answers 400
# "Unknown name speechConfig at generation_config". The audio client therefore asks for ``v1beta`` explicitly.
TTS_API_VERSION = "v1beta"


def _make_gemini_audio(key, timeout_ms):
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=timeout_ms, api_version=TTS_API_VERSION))


def _empty_groq_answer(resp):
    try:
        text = resp.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        return EMPTY_ANSWER
    # An empty answer that stopped at the output cap is not the key's fault: every other key would hit the same cap.
    return None if ((text or "").strip() or truncation.groq_hit_cap(resp)) else EMPTY_ANSWER


def _empty_gemini_answer(resp):
    return None if ((getattr(resp, "text", None) or "").strip() or truncation.gemini_hit_cap(resp)) else EMPTY_ANSWER


def _rotating(pool, by_key, invoke, check=None):
    """Build ``f(*args, **kwargs)`` that runs ``invoke(client_of_the_next_key, *args, **kwargs)``."""
    def run(*args, **kwargs):
        return pool.call(lambda key: invoke(by_key[key], *args, **kwargs), check)
    return run


def build_groq_client(keys, failover_available, make=_make_groq, pool=None):
    """One key: the plain SDK client (SDK retries off only when Gemini can take over, as before).

    Several keys: a rotating facade whose per-key clients never retry on their own (pass a ``pool`` to share its state).
    """
    if len(keys) == 1:
        return make(keys[0], 0 if failover_available else 2)
    pool = pool or KeyPool("groq", lambda: keys)
    by_key = {key: make(key, 0) for key in keys}  # key rotation replaces the SDK's own retries
    chat = _rotating(pool, by_key, lambda c, *a, **kw: c.chat.completions.create(*a, **kw), _empty_groq_answer)
    # An empty transcript is a legitimate answer for silence, so Whisper has no empty-answer check.
    audio = _rotating(pool, by_key, lambda c, *a, **kw: c.audio.transcriptions.create(*a, **kw))
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
        audio=SimpleNamespace(transcriptions=SimpleNamespace(create=audio)),
    )


def build_gemini_client(keys, timeout_ms, pool=None, make=_make_gemini):
    """One key: the plain SDK client. Several keys: a rotating facade (pass a shared ``pool``)."""
    if len(keys) == 1:
        return make(keys[0], timeout_ms)
    pool = pool or KeyPool("gemini", lambda: keys)
    by_key = {key: make(key, timeout_ms) for key in keys}
    generate = _rotating(pool, by_key, lambda c, *a, **kw: c.models.generate_content(*a, **kw), _empty_gemini_answer)
    return SimpleNamespace(models=SimpleNamespace(generate_content=generate))


def _gemini_audio_bytes(resp):
    """The audio ``(bytes, mime)`` of a Gemini TTS response, or ``None``."""
    try:
        for part in resp.candidates[0].content.parts:
            inline = getattr(part, "inline_data", None)
            if inline is not None and getattr(inline, "data", None):
                return inline.data, (getattr(inline, "mime_type", None) or "")
    except (AttributeError, IndexError, TypeError):
        pass
    return None


def _empty_gemini_audio(resp):
    return None if _gemini_audio_bytes(resp) else EMPTY_ANSWER


def build_gemini_audio(keys, timeout_ms, pool=None, make=_make_gemini_audio):
    """``f(**kwargs)`` for ``models.generate_content`` calls whose answer is audio, with the same key rotation as text.

    The text facade cannot be used for speech: a response without text counts as an empty answer there and every key would
    be tried in vain. Here an answer counts as empty only when it carries no audio.
    """
    if len(keys) == 1:
        client = make(keys[0], timeout_ms)
        return lambda **kwargs: client.models.generate_content(**kwargs)
    pool = pool or KeyPool("gemini", lambda: keys)
    by_key = {key: make(key, timeout_ms) for key in keys}
    return _rotating(pool, by_key, lambda c, *a, **kw: c.models.generate_content(*a, **kw), _empty_gemini_audio)


class ProviderError(RuntimeError):
    """An error the third provider reported in the body of a 200 answer; ``status_code`` lets the key pool classify it."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _fallback_text(resp):
    """The answer text of an OpenAI-style chat response (a dict), or ``""``."""
    try:
        return (resp["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def fallback_hit_cap(resp):
    try:
        return str(resp["choices"][0]["finish_reason"]).lower() == "length"
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def _empty_fallback_answer(resp):
    return None if (_fallback_text(resp) or fallback_hit_cap(resp)) else EMPTY_ANSWER


def build_fallback_chat(keys, base_url, timeout, pool=None, http=requests):
    """``f(**payload)`` -> the parsed JSON of ``POST {base_url}/chat/completions`` on any OpenAI-compatible API.

    Keys rotate exactly like the other providers' (pass ``pool`` to share its state). An ``error`` object in a 200 answer (OpenRouter
    reports upstream failures this way) is raised as a ``ProviderError`` carrying the error's own status code.
    """
    pool = pool or KeyPool("fallback", lambda: keys)

    def post(key, payload):
        resp = http.post(
            f"{base_url}/chat/completions", json=payload, timeout=timeout,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error") and not data.get("choices"):
            error = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
            code = error.get("code")
            raise ProviderError(str(error.get("message") or "provider error")[:200], code if isinstance(code, int) else None)
        return data

    return lambda **payload: pool.call(lambda key: post(key, payload), _empty_fallback_answer)


_groq_keys = config.api_keys("groq")
_gemini_keys = config.api_keys("gemini")

# The pools are module attributes so the admin panel can read their state and test one key (``services/key_check.py``).
# With a single key they stay idle: that key is served by the plain SDK client.
groq_pool = KeyPool("groq", lambda: _groq_keys)
gemini_pool = KeyPool("gemini", lambda: _gemini_keys)

# With a Gemini fallback available, Groq must fail fast (no SDK-level retries) so the
# failover happens immediately instead of after several backoff rounds.
groq_client = build_groq_client(_groq_keys, failover_available=bool(_gemini_keys), pool=groq_pool) if _groq_keys else None

gemini_client = build_gemini_client(_gemini_keys, 60000, gemini_pool) if _gemini_keys else None

# Large PDFs can take well over 60 s to process, so they get a dedicated long-timeout client.
gemini_pdf_client = build_gemini_client(_gemini_keys, 180000, gemini_pool) if _gemini_keys else None
fallback_pool = KeyPool("fallback", lambda: config.api_keys("fallback"))
fallback_chat = (
    build_fallback_chat(config.api_keys("fallback"), config.FALLBACK_BASE_URL, config.FALLBACK_TIMEOUT_SECONDS, fallback_pool)
    if config.api_keys("fallback") and config.FALLBACK_BASE_URL.startswith("https://") else None
)
gemini_audio = build_gemini_audio(_gemini_keys, config.TTS_TIMEOUT_MS, gemini_pool) if _gemini_keys else None  # /say
