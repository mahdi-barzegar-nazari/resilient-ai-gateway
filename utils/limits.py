"""A per-request switch that lifts the usage limits for an admin.

The adapters call :func:`set_unlimited` once at the start of every update they handle (``True`` for an admin id of that
platform, ``False`` for everybody else). Code deeper down asks :func:`unlimited`, or wraps a configured cap in :func:`cap`,
instead of being handed the user id through every call. The flag lives in a ``ContextVar``, so one thread's request never
sees another thread's value, and a thread that starts without the adapters (the reminder loop, a worker pool) is limited.

What the switch lifts are *usage* limits: quotas and size caps that exist to protect the shared free quota. It does not touch
what a platform, a model or security enforces (the 20 MB Bot API download, Gemini's inline PDF size, the output-token caps,
zip-bomb guards, link-code guessing).
"""
import contextvars
import math

_unlimited = contextvars.ContextVar("usage_limits_lifted", default=False)


def set_unlimited(flag):
    """Remember, for the rest of this thread's current update, whether the sender is an admin."""
    _unlimited.set(bool(flag))


def unlimited():
    return _unlimited.get()


def cap(value):
    """``value`` for everybody, ``math.inf`` for an admin: ``size > limits.cap(config.X)`` is then never true."""
    return math.inf if _unlimited.get() else value
