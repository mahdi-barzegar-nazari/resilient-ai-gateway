"""Did a provider stop at the output-token cap? Tiny, tolerant checks shared by ``ai_router`` and ``clients``.

Both providers report it in the first choice of the response: Groq as ``finish_reason == "length"``, Gemini as
``finish_reason == MAX_TOKENS`` (an enum in the SDK, so the name is compared, not the object). An answer that was cut off is
still an answer: the router returns its text. The reason matters in one more case: when the cap was used up before any
visible text (reasoning or "thinking" tokens count towards it), the answer is empty *because of the cap*, which no other key
can fix, so the key pool must not rotate on it. The router raises a clear error instead and the provider failover takes over.

Both functions return ``False`` for anything that does not look like a response (missing attributes, ``None``, a test double),
so they can never be the reason a request fails.
"""


def _reason_name(reason):
    """``"MAX_TOKENS"`` from an SDK enum, a plain string or ``"FinishReason.MAX_TOKENS"``; upper-case, ``""`` when unknown."""
    name = getattr(reason, "name", None) or reason
    return str(name or "").rsplit(".", 1)[-1].strip().upper()


def groq_hit_cap(resp):
    """True when Groq stopped because ``max_tokens`` was reached (``finish_reason == "length"``)."""
    try:
        return _reason_name(resp.choices[0].finish_reason) == "LENGTH"
    except (AttributeError, IndexError, TypeError):
        return False


def gemini_hit_cap(resp):
    """True when Gemini stopped because ``max_output_tokens`` was reached (``finish_reason == MAX_TOKENS``)."""
    try:
        return _reason_name(resp.candidates[0].finish_reason) == "MAX_TOKENS"
    except (AttributeError, IndexError, TypeError):
        return False
