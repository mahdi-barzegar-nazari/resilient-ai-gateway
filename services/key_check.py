"""Tiny live checks of the API keys, for ``/admin keys test``.

For every key of a provider one minimal request is sent *with that key only* (``KeyPool.probe``: no rotation, the key's
cooldown is ignored). The pool then judges the outcome the way it judges a real call: a working key has its cooldown lifted,
a rate-limited, invalid or flaky one is put on the cooldown that failure earns. Per key this reports one of:

* ``Result.failure is None``                 the key works
* ``Result.failure.kind``                    ``RATE_LIMITED``, ``AUTH_FAILED`` or ``TRANSIENT`` (see ``services/key_pool.py``)
* ``Result.error``                           the name of an exception that is not the key's fault (a bug, a 400-class error)

Keys are identified by their position only. Each request has a short timeout and uses at most a few tokens, but it is a
real request and spends a little quota.
"""
from collections import namedtuple

import requests

import config
from groq import Groq
from google import genai
from google.genai import types
from services import clients, web_service
from services.key_pool import RATE_LIMITED, Failure, classify_status, retry_after_seconds

PROVIDERS = ("groq", "gemini", "tavily")

TEST_TIMEOUT_SECONDS = 10
TEST_PROMPT = "ping"
TAVILY_SEARCH_URL = "https://api.tavily.com/search"

Result = namedtuple("Result", "index failure error")  # index: 0-based position of the key


def pool_of(provider):
    """The :class:`KeyPool` of ``"groq"``, ``"gemini"`` or ``"tavily"`` (looked up at call time, so tests can swap them)."""
    return {"groq": clients.groq_pool, "gemini": clients.gemini_pool, "tavily": web_service.tavily_pool}[provider]


# ---------------------------------------------------------------- the three tiny requests: ``fn(key)``
def _groq_request(key):
    client = Groq(api_key=key, max_retries=0, timeout=TEST_TIMEOUT_SECONDS)
    return client.chat.completions.create(
        model=config.MODEL_FAST,
        messages=[{"role": "user", "content": TEST_PROMPT}],
        max_tokens=1,
    )


def _gemini_request(key):
    client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=TEST_TIMEOUT_SECONDS * 1000))
    return client.models.generate_content(
        model=config.MODEL_GEMINI,
        contents=TEST_PROMPT,
        config=types.GenerateContentConfig(max_output_tokens=1),
    )


def _tavily_request(key):
    payload = {"api_key": key, "query": TEST_PROMPT, "search_depth": "basic", "max_results": 1}
    res = requests.post(TAVILY_SEARCH_URL, json=payload, timeout=TEST_TIMEOUT_SECONDS)
    if _tavily_failure(res) is None and res.status_code != 200:
        raise RuntimeError(f"Tavily answered HTTP {res.status_code}")  # not the key's fault: reported as an error
    return res


def _tavily_failure(res):
    """Tavily answers with a status instead of raising: 429 and the quota statuses 432/433 are rate limits."""
    status = getattr(res, "status_code", None)
    if status in web_service.TAVILY_QUOTA_STATUSES:
        return Failure(RATE_LIMITED)
    return classify_status(status, retry_after_seconds(getattr(res, "headers", None)))


REQUESTS = {"groq": (_groq_request, None), "gemini": (_gemini_request, None), "tavily": (_tavily_request, _tavily_failure)}


# ---------------------------------------------------------------- public
def check_keys(provider):
    """Check every key of ``provider`` one after the other -> ``[Result]`` (empty when no key is configured)."""
    pool = pool_of(provider)
    fn, check = REQUESTS[provider]
    results = []
    for index in range(pool.snapshot().total):
        try:
            results.append(Result(index, pool.probe(index, fn, check), None))
        except Exception as e:
            results.append(Result(index, None, type(e).__name__))
    return results
