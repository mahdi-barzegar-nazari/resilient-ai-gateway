"""Platform-agnostic chat pipeline: link handling -> model routing -> memory update.

Telegram and Bale adapters only differ in how they receive and send messages; the
decision logic below is shared, so a behaviour fix lands on both platforms at once.
"""
from core import reply_context, stats
from core.session import Session
from services.ai_router import process_ai_query
from services.web_service import format_sources, prepare_link_prompt
from utils.security import redact_secrets


def _model_tag(session, served_by):
    """The optional last line naming the model that answered (``/tag_on``). A fixed string, never an extra model call."""
    if not session.show_model or session.exam_mode or not served_by:
        return ""
    return f"\n\n🧠 {served_by[-1]}"


def run_chat(session: Session, user_text, image=None, memory_text=None, is_file=False, quoted=None):
    """Produce the reply text for one user turn. Never raises; failures become readable text.

    - Links in the message are fetched and summarised (skipped in exam mode and for media input).
    - The router may add live web data to the prompt (never in exam mode, for link summaries, images or PDFs). When it did,
      up to 3 source links are appended under the answer, before the failover note, and never in exam mode.
    - ``is_file=True`` (a text/docx/zip document turned into a prompt): links inside it are not fetched and no web search is
      made; the file is data, not a request to browse.
    - ``quoted``: text of the message the user replied to. It goes along as context (see ``core.reply_context``).
    - With ``session.show_model`` on (and exam mode off) the last line names the model that answered; it is never stored in memory.
    - The exchange is stored in memory only when memory is on and exam mode is off. For links and
      media a short note is stored instead of the (large) prompt. The stored answer has no source links.
    """
    sources = []
    served_by = []
    epoch = session.history_epoch   # a /clear while the model is thinking must not get this exchange written back
    try:
        use_web = not is_file
        if image is None and not is_file and not session.exam_mode:
            borrowed = reply_context.quoted_links(user_text, quoted)   # "summarise this" as a reply to a link
            link_prompt, link_memory, link_error = prepare_link_prompt(f"{user_text}\n{borrowed}" if borrowed else user_text)
            if link_error:
                return link_error
            if link_prompt:
                # The prompt already carries the page text, so live web search is switched off.
                user_text, memory_text, use_web = link_prompt, (memory_text or link_memory), False
                if borrowed:
                    quoted = None   # its link is in the prompt now

        if quoted and not memory_text:
            memory_text = reply_context.memory_note(quoted, user_text)
        answer, note = process_ai_query(
            user_text,
            model_name=session.model,
            use_memory=session.memory_on,
            history_list=list(session.history),  # a copy: the router must never mutate session state
            is_exam=session.exam_mode,
            is_long=session.long_mode,
            image=image,
            use_web=use_web,
            web_sources=sources,
            served_by=served_by,
            **({"quoted": quoted} if quoted else {}),
        )
    except Exception as e:
        stats.record_error("pipeline", e)
        return f"خطا در پردازش: {redact_secrets(e)}"

    if session.history_epoch == epoch:
        session.last_answer = answer
    if session.memory_on and not session.exam_mode:
        session.remember(memory_text or user_text, answer, epoch=epoch)
    return answer + ("" if session.exam_mode else format_sources(sources)) + note + _model_tag(session, served_by)
