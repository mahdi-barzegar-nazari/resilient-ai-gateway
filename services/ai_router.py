"""Central LLM router: Groq <-> Gemini with automatic, transparent failover.

Routing rules
-------------
* Images and PDFs always go to Gemini (the only multimodal provider; no failover path).
* The user's selected model decides which provider is tried first.
* If the first provider fails (HTTP 429, timeout, empty answer ...) the same request is
  replayed on the other provider and a short note is appended to the answer.
* In exam mode the note is suppressed so the machine-readable answer-sheet line survives.
* Live web context is added to the prompt before the first provider is called, on the Groq-first and the Gemini-first path
  alike, and the same enriched prompt is replayed on failover: at most one search per user message. A search planner
  (``services/search_planner.py``) decides whether the message needs the web and writes the query from recent history.
* Every provider call has an output-token cap per mode (cost guard): Groq in ``call_groq``, Gemini through
  :func:`gemini_max_tokens`. An answer that stops at the cap is returned as the partial text it is; only a cap that was used up
  before any visible text (reasoning or "thinking" tokens count towards it) is a failure, and then the provider failover applies.
* Several keys per provider are rotated *below* this layer (``services/clients.py`` and
  ``services/key_pool.py``): a provider call either succeeds with some key or raises, and only then does
  the cross-provider failover above apply. When every key of a provider is cooling down the call raises
  at once, so failover is just as immediate as with a single key.
"""
import logging
from datetime import datetime

import config
from core import stats
from core.prompts import (
    BASE_SYSTEM_PROMPT, EXAM_SYSTEM_PROMPT, LONG_SYSTEM_PROMPT,
    FAILOVER_NOTE_TO_GEMINI, FAILOVER_NOTE_TO_GROQ,
)
from services import clients, truncation
from services.media_service import PDF_MIME
from services.search_planner import plan_search
from services.web_service import fetch_web_context
from utils.security import short_err

from google.genai import types

log = logging.getLogger(__name__)


def with_web_context(user_text, is_exam=False, use_web=True, history=None, sources=None):
    """Append live web data to the prompt when the question needs it (use_web=False disables it).

    The planner decides whether to search and with which query (``history`` lets follow-ups work). At most one search is made;
    its result links are appended to ``sources`` when a list is passed. Never raises: if anything in the search path breaks,
    the question goes on without web data.
    """
    if not use_web or is_exam:
        return user_text
    try:
        plan = plan_search(user_text, history)
        stats.count(f"decision_{plan.how}")
        if not plan.search:
            return user_text
        found = []
        web_info = fetch_web_context(plan.query, sources=found, cached=True, clean=False)
    except Exception as e:
        log.warning("Web enrichment skipped: %s", short_err(e))
        return user_text
    if not web_info:
        return user_text
    if sources is not None:
        sources.extend(found)
    return f"{user_text}\n\n[داده‌های زنده وب]:\n{web_info}"


def gemini_max_tokens(is_exam=False, is_long=False, media=False):
    """Output-token cap of one Gemini call, read from ``config`` at call time.

    Exam mode wins over long mode (as in the prompts and on the Groq path). A call with an image or PDF uses the larger of its
    mode's cap and ``GEMINI_MEDIA_MAX_TOKENS``, so a many-question exam photo or a long document is never cut shorter than a
    plain text answer would be.
    """
    if is_exam:
        cap = config.GEMINI_EXAM_MAX_TOKENS
    elif is_long:
        cap = config.GEMINI_LONG_MAX_TOKENS
    else:
        cap = config.GEMINI_NORMAL_MAX_TOKENS
    return max(cap, config.GEMINI_MEDIA_MAX_TOKENS) if media else cap


def call_gemini(user_text, sys_prompt, history, is_exam=False, is_long=False, image=None):
    """Call Gemini. ``image`` is ``{"data": bytes, "mime": str}`` (PDFs use the same shape).

    Raises on any error or empty answer so the router can fail over. An answer cut off at the output cap is returned as text.
    """
    if not clients.gemini_client:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    contents = []
    for item in history:
        role = "user" if item["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": item["content"]}]})

    parts = []
    if image:
        parts.append(types.Part.from_bytes(data=image["data"], mime_type=image["mime"]))
    parts.append(types.Part(text=user_text))
    contents.append(types.Content(role="user", parts=parts))

    # PDFs are heavy; they use the client with the longer timeout
    client = clients.gemini_pdf_client if (image and image.get("mime") == PDF_MIME) else clients.gemini_client
    max_tokens = gemini_max_tokens(is_exam, is_long, media=bool(image))
    resp = client.models.generate_content(
        model=config.MODEL_GEMINI,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=sys_prompt,
            temperature=0.1 if (is_exam or is_long) else 0.2,
            max_output_tokens=max_tokens
        )
    )
    text = (resp.text or "").strip()
    cut = truncation.gemini_hit_cap(resp)
    if not text:
        if cut:
            log.warning("Gemini used its whole %d-token output cap before any visible text; raise GEMINI_*_MAX_TOKENS", max_tokens)
            raise RuntimeError("پاسخ Gemini پیش از نوشتن متن به سقف خروجی رسید")
        raise RuntimeError("پاسخ خالی از Gemini")
    if cut:
        log.info("Gemini answer was cut at its %d-token output cap and is returned as is", max_tokens)
    return text


def call_groq(user_text, sys_prompt, model_name, history, is_exam=False, is_long=False):
    """Call Groq. Raises on any error or empty answer so the router can fail over. An answer cut off at ``max_tokens`` is returned."""
    if not clients.groq_client:
        raise RuntimeError("GROQ_API_KEY is not configured")

    if is_exam:
        max_tok = 300
    elif is_long:
        max_tok = config.LONG_MODE_MAX_TOKENS
    else:
        max_tok = 1500 if model_name == config.MODEL_SMART else 800

    messages = [{"role": "system", "content": sys_prompt}] + list(history) + [{"role": "user", "content": user_text}]
    resp = clients.groq_client.chat.completions.create(
        model=model_name,
        messages=messages,
        temperature=0.1 if (is_exam or is_long) else 0.2,
        max_tokens=max_tok
    )
    text = (resp.choices[0].message.content or "").strip()
    cut = truncation.groq_hit_cap(resp)
    if not text:
        if cut:
            log.warning("Groq used its whole %d-token output cap before any visible text (reasoning tokens count towards it)", max_tok)
            raise RuntimeError("پاسخ Groq پیش از نوشتن متن به سقف خروجی رسید")
        raise RuntimeError("پاسخ خالی از Groq")
    if cut:
        log.info("Groq answer was cut at its %d-token output cap and is returned as is", max_tok)
    return text


GEMINI_LABEL = "Gemini"


def groq_label(model_name):
    """Short name of a Groq model for the answer tag: the part after the vendor prefix (``openai/gpt-oss-120b`` -> ``gpt-oss-120b``)."""
    return str(model_name).rsplit("/", 1)[-1]


def _mark(served_by, label):
    if served_by is not None:
        served_by.append(label)


def process_ai_query(user_text, model_name=None, use_memory=False, history_list=None,
                     is_exam=False, is_long=False, image=None, use_web=True, task_prompt=None, web_sources=None, served_by=None):
    """Answer a prompt. Returns ``(answer, note)``.

    ``note`` is non-empty only when a failover happened (and never in exam mode).

    - use_memory/history_list: prior messages are sent only when memory is on and not in exam mode; the search planner reads
      the last few of them, so follow-up questions get a complete search query.
    - use_web=False: skip automatic web enrichment (used for link-summary prompts). Exam mode, images and PDFs never search.
    - web_sources: an optional list that receives the links of the web results the answer is based on (empty when no search
      was made); the caller decides how to show them.
    - served_by: an optional list that receives one short label (``Gemini`` or the Groq model name) of the model that wrote the
      answer, after a failover the model that took over. The label is a fixed string: showing it costs no tokens.
    - task_prompt: extra system instructions of a tool (/debug, /quiz ...).
    - image: image or PDF as ``{"data": bytes, "mime": str}``; always handled by Gemini.
    """
    model_name = model_name or config.MODEL_FAST
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M")
    sys_prompt = BASE_SYSTEM_PROMPT
    if is_exam:
        sys_prompt += f"\n\n{EXAM_SYSTEM_PROMPT}"
    elif is_long:
        sys_prompt += f"\n{LONG_SYSTEM_PROMPT}"
    if task_prompt:
        sys_prompt += f"\n{task_prompt}"
    sys_prompt += f"\nزمان فعلی سرور: {current_time}"

    history = list(history_list) if (use_memory and history_list and not is_exam) else []

    if not clients.gemini_client and not clients.groq_client:
        return "سرویس‌های هوش مصنوعی پیکربندی نشده‌اند.", ""

    # Multimodal input: Gemini only
    if image is not None:
        if not clients.gemini_client:
            return "تحلیل تصویر به GEMINI_API_KEY نیاز دارد.", ""
        text = call_gemini(user_text, sys_prompt, history, is_exam, is_long, image=image)
        _mark(served_by, GEMINI_LABEL)
        return text, ""

    groq_model = model_name if model_name != config.MODEL_GEMINI else config.MODEL_FAST
    gemini_first = bool(clients.gemini_client) and (model_name == config.MODEL_GEMINI or not clients.groq_client)

    # One search at most, made before the first provider is called and reused if the request fails over.
    enriched = with_web_context(user_text, is_exam, use_web, history=history, sources=web_sources)

    if gemini_first:
        try:
            text = call_gemini(enriched, sys_prompt, history, is_exam, is_long)
            _mark(served_by, GEMINI_LABEL)
            return text, ""
        except Exception as e1:
            log.warning("[failover] Gemini failed: %s", short_err(e1))
            if not clients.groq_client:
                raise
            stats.record_failover("gemini→groq", e1)
            try:
                text = call_groq(enriched, sys_prompt, groq_model, history, is_exam, is_long)
            except Exception as e2:
                raise RuntimeError(f"Gemini ({short_err(e1)}) | Groq ({short_err(e2)})")
            _mark(served_by, groq_label(groq_model))
            return text, ("" if is_exam else FAILOVER_NOTE_TO_GROQ)

    try:
        text = call_groq(enriched, sys_prompt, groq_model, history, is_exam, is_long)
        _mark(served_by, groq_label(groq_model))
        return text, ""
    except Exception as e1:
        log.warning("[failover] Groq failed: %s", short_err(e1))
        if not clients.gemini_client:
            raise
        stats.record_failover("groq→gemini", e1)
        try:
            text = call_gemini(enriched, sys_prompt, history, is_exam, is_long)
        except Exception as e2:
            raise RuntimeError(f"Groq ({short_err(e1)}) | Gemini ({short_err(e2)})")
        _mark(served_by, GEMINI_LABEL)
        return text, ("" if is_exam else FAILOVER_NOTE_TO_GEMINI)


def quick_web_answer(query):
    """/web: always fetch live context and answer with Gemini (the web-grounded engine)."""
    web_data = fetch_web_context(query)
    prompt = f"پرسش کاربر: {query}\n\n[داده‌های زنده وب]:\n{web_data}" if web_data else query
    return call_gemini(prompt, BASE_SYSTEM_PROMPT, [])
