"""Telegram adapter (pyTelegramBotAPI).

Responsibilities: receive updates, enforce the allow-list, download media, render replies
(HTML + chunking + inline keyboards). All decision logic lives in ``core`` and ``services``.
"""
import functools
import html
import io
import logging
import time

import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import BotCommand, InlineKeyboardMarkup, InlineKeyboardButton

import config
from bot import bridge_commands, menu, messages
from core import admin, bans, bridge, download, pdf, reply_context, stats
from core import expenses, export, notes, reminders, review, today
from core.bridge import BridgeError, Item
from core.errors import ToolError
from core.pipeline import run_chat
from core.ratelimit import check_rate_limit, is_long_request, is_metered_tool
from core.session import PLATFORM_TELEGRAM, SETTING_ACTIONS, sessions
from services import clients, file_service, quiz_service, tts_service
from services.ai_router import quick_web_answer
from services.audio_service import audio_filename, transcribe_audio
from services.media_service import (
    IMAGE_NEEDS_GEMINI_TEXT, PDF_NEEDS_GEMINI_TEXT, UNSUPPORTED_FILE_TEXT,
    build_image_prompt, build_pdf_prompt, image_input, image_memory_text,
    pdf_input, pdf_memory_text, pdf_too_big_text,
)
from services.tools import TOOLS, run_tool, split_command
from services.web_service import fetch_web_context
from utils.formatters import split_message, strip_code_spans, to_telegram_html
from utils import limits
from utils.log import drop_library_handlers
from utils.security import is_authorized, redact_secrets, short_err

log = logging.getLogger(__name__)


def _admitted(user_id, chat_id):
    """Allow-list first, then the admin ban list: either drops the message silently, before the rate limiter.

    A message that gets through is noted for the admin panel's activity numbers. Every update passes through here first, so this is
    also where the usage limits are lifted for an admin (and re-imposed for everybody else): see ``utils/limits.py``.
    """
    limits.set_unlimited(admin.is_admin(PLATFORM_TELEGRAM, user_id))
    if not is_authorized(user_id) or bans.is_banned(PLATFORM_TELEGRAM, user_id):
        return False
    stats.touch(PLATFORM_TELEGRAM, user_id, chat_id)
    return True


def _leave_input_mode(message):
    """A command or a file ends the "send me the text" state a menu button started; only plain text feeds the waiting tool."""
    text = getattr(message, "text", None)
    if text is None or text.startswith("/"):
        session = sessions.peek(PLATFORM_TELEGRAM, message.chat.id)
        if session is not None:
            session.clear_pending()


def _authorized(handler):
    """Silently ignore messages of users that are not on the allow-list or are banned."""
    @functools.wraps(handler)
    def wrapper(self, message):
        if not _admitted(message.from_user.id, message.chat.id):
            return None
        _leave_input_mode(message)
        return handler(self, message)
    return wrapper


def _bridgeable(handler):
    """In bridge mode a message goes to the linked Bale chat instead of the handler (a command never does).

    Stack it *under* ``_authorized`` and *above* the rate limit: bridging is not an AI request, so it is not counted there.
    """
    @functools.wraps(handler)
    def wrapper(self, message):
        if not (getattr(message, "text", None) or "").startswith("/") and bridge_commands.mode_on(PLATFORM_TELEGRAM, message.chat.id):
            self._bridge_send(message)
            return None
        return handler(self, message)
    return wrapper


def _rate_limiting(weighted):
    """Build a decorator that counts the message against the user's rate limit before the handler downloads or calls anything.

    ``weighted`` marks a handler that answers through the chat pipeline (``run_chat``): in long mode such a request costs
    ``LONG_MODE_COST`` slots instead of one. Stack the decorator *under* ``_authorized`` so that the allow-list is checked first.
    """
    def decorator(handler):
        @functools.wraps(handler)
        def wrapper(self, message):
            long_mode = weighted and self._chat_is_long(message.chat.id)
            if not self._within_limit(message.from_user.id, message, long_mode):
                return None
            return handler(self, message)
        return wrapper
    return decorator


_rate_limited = _rate_limiting(weighted=False)       # tools that never use the long-mode output cap
_rate_limited_chat = _rate_limiting(weighted=True)   # voice, photos, PDFs: they end in run_chat


def quiz_keyboard(quiz_id):
    kb = InlineKeyboardMarkup()
    kb.row(*[InlineKeyboardButton(letter, callback_data=f"quiz:{letter}:{quiz_id}") for letter in "ABCD"])
    return kb


def quiz_next_keyboard():
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("➡️ سؤال بعدی", callback_data="quiz:next"))
    return kb


welcome_text = menu.welcome_text


class TelegramApp:
    def __init__(self, token):
        self.bot = telebot.TeleBot(token)
        drop_library_handlers()   # telebot adds an unredacted handler of its own when it is imported
        self._register_handlers()

    def run(self):
        self._register_command_menu()
        self.bot.infinity_polling()

    def _register_command_menu(self):
        """Publish the "/" command menu of Telegram. A failure only costs the menu, never the bot."""
        try:
            self.bot.set_my_commands([BotCommand(name, description) for name, description in messages.BOT_COMMANDS])
        except Exception as e:
            log.warning("Could not set the command menu: %s", short_err(e))

    # ------------------------------------------------------------ wiring
    def _register_handlers(self):
        b = self.bot
        # /admin and /id are answered before the allow-list and the ban list: see on_admin and on_id.
        b.message_handler(commands=['admin'])(self.on_admin)
        b.message_handler(commands=['id'])(self.on_id)
        b.message_handler(commands=['start', 'panel', 'menu'])(self.on_start)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(menu.ACTION_PREFIX))(
            self.on_panel_callback)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(menu.MENU_PREFIX))(
            self.on_menu_callback)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(menu.TOOL_PREFIX))(
            self.on_tool_callback)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(menu.BRIDGE_PREFIX))(
            self.on_bridge_callback)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(download.PREFIX))(self.on_get_callback)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(pdf.PREFIX))(self.on_pdf_callback)
        b.message_handler(commands=['help'])(self.on_help)
        b.message_handler(commands=['bridge'])(self.on_bridge)
        b.message_handler(commands=['bridge_on', 'bridge_off'])(self.on_bridge_mode)
        b.message_handler(commands=['link'])(self.on_link)
        b.message_handler(commands=['send'])(self.on_send)
        b.message_handler(commands=['unlink'])(self.on_unlink)
        for action in SETTING_ACTIONS:
            b.message_handler(commands=[action])(self._make_setting_handler(action))
        b.message_handler(commands=['clear'])(self.on_clear)
        b.message_handler(commands=['testweb'])(self.on_testweb)
        b.message_handler(commands=['web', 'search'])(self.on_web)
        b.message_handler(commands=list(TOOLS))(self.on_tool)
        b.message_handler(commands=['say'])(self.on_say)
        b.message_handler(commands=[download.COMMAND])(self.on_get)
        b.message_handler(commands=[pdf.COMMAND])(self.on_pdf)
        b.message_handler(commands=list(reminders.COMMANDS))(self.on_reminder)
        b.message_handler(commands=list(notes.COMMANDS))(self.on_note)
        b.message_handler(commands=list(review.COMMANDS))(self.on_review)
        b.message_handler(commands=list(today.COMMANDS))(self.on_today)
        b.message_handler(commands=list(expenses.COMMANDS))(self.on_expense)
        b.message_handler(commands=list(export.COMMANDS))(self.on_export)
        b.message_handler(commands=['quiz'])(self.on_quiz)
        b.message_handler(commands=['quiz_stop'])(self.on_quiz_stop)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith("quiz:"))(self.on_quiz_callback)
        b.message_handler(content_types=['document'])(self.on_document)
        b.message_handler(content_types=['voice', 'audio'])(self.on_voice)
        b.message_handler(content_types=['photo'])(self.on_photo)
        b.message_handler(content_types=['video', 'animation', 'video_note', 'location', 'contact'])(self.on_other_media)
        # Catch-all: telebot uses the first matching handler, so this must stay LAST.
        b.message_handler(func=lambda message: True)(self.on_text)

    def _session(self, chat_id):
        return sessions.get(PLATFORM_TELEGRAM, chat_id)

    def _chat_is_long(self, chat_id):
        """True when a chat-pipeline request of this chat would run with the long-mode output cap (never creates a session)."""
        return is_long_request(sessions.peek(PLATFORM_TELEGRAM, chat_id))

    def _within_limit(self, user_id, message, long_mode=False):
        """True when this request may proceed. Otherwise it is dropped, with one notice per window."""
        decision = check_rate_limit(PLATFORM_TELEGRAM, user_id, long_mode=long_mode)
        if decision.notify:
            self.reply(message, messages.rate_limited_text(decision.retry_after))
        elif decision.warning:
            self.reply(message, decision.warning, escape=True)   # an admin's heads-up; the request goes on
        return decision.allowed

    # ------------------------------------------------------------ sending
    def _send(self, message, text, first, **kwargs):
        # first chunk as a reply, the rest as plain follow-up messages
        if first:
            return self.bot.reply_to(message, text, **kwargs)
        return self.bot.send_message(message.chat.id, text, **kwargs)

    def reply(self, message, text, escape=False, reply_markup=None):
        """Send text as one or more messages: HTML formatting, chunking, plain-text fallback.

        The inline keyboard is attached to the last chunk only.
        """
        if not text or not text.strip():
            self.bot.reply_to(message, messages.NO_RESPONSE)
            return

        chunks = split_message(text, config.TG_CHUNK_SIZE)
        for index, chunk in enumerate(chunks):
            formatted = to_telegram_html(chunk, escape=escape)
            extra = {"reply_markup": reply_markup} if (reply_markup and index == len(chunks) - 1) else {}
            try:
                self._send(message, formatted, index == 0, parse_mode='HTML', **extra)
            except ApiTelegramException:
                # Telegram's HTML parser rejected the text: resend it as plain text
                try:
                    self._send(message, chunk, index == 0, **extra)
                except ApiTelegramException as e:
                    log.error("Telegram send error: %s", short_err(e))
                    stats.record_error("telegram-send", e)
            if index < len(chunks) - 1:
                time.sleep(0.4)

    def answer(self, message, user_text, image=None, memory_text=None, is_file=False, quoted=None):
        """Shared reply path for text, transcribed voice, images, PDFs and other documents."""
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'typing')
        extra = {"is_file": True} if is_file else {}
        if quoted:
            extra["quoted"] = quoted
        session = self._session(chat_id)
        reply = run_chat(session, user_text, image=image, memory_text=memory_text, **extra)
        self.reply(message, reply, escape=True)
        self._voice_reply(message, session, reply)

    def _voice_reply(self, message, session, reply):
        """With /voice_on, follow the text answer with a voice message. The text is already sent, so a failure stays silent."""
        if not session.voice_replies:
            return
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'record_voice')
        voice = tts_service.reply_voice(session, reply)
        if voice is None:
            return
        try:
            self._send_voice(chat_id, voice, message.message_id)
        except Exception as e:
            log.error("Telegram voice reply error: %s", short_err(e))
            stats.record_error("tg-voice", e)

    def _answer_callback(self, call, text=None):
        try:
            self.bot.answer_callback_query(call.id, text)
        except ApiTelegramException as e:
            log.warning("Callback answer error: %s", short_err(e))

    def _clear_buttons(self, chat_id, message_id):
        try:
            self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except ApiTelegramException as e:
            log.warning("Clear buttons error: %s", short_err(e))

    # ------------------------------------------------------------ admin panel and /id (no allow-list, no rate limit)
    def on_admin(self, message):
        """/admin: everything is decided in ``core.admin``; it answers only an admin of this platform in a private chat."""
        user = message.from_user
        reply = admin.handle(PLATFORM_TELEGRAM, user.id if user else None, message.chat.type, message.text)
        if reply is not None:
            self.reply(message, reply, escape=True)

    def on_id(self, message):
        """/id: the sender's own numeric id and nothing else. Open to everyone, free, and not counted anywhere."""
        if message.from_user is not None:
            self.reply(message, str(message.from_user.id))

    # ------------------------------------------------------------ start / panel / help / settings
    @_authorized
    def on_start(self, message):
        _, payload = split_command(message.text)
        if payload and bridge_commands.looks_like_payload(payload):   # the "Start" of a bridge deep link
            self.reply(message, bridge_commands.redeem(PLATFORM_TELEGRAM, message.chat.id, payload), escape=True)
            return
        self._send_page(message, menu.PAGE_MAIN)

    def _bridge_state(self, chat_id):
        return bridge_commands.state(PLATFORM_TELEGRAM, chat_id, self._session(chat_id))

    def _send_page(self, message, page_name):
        session = self._session(message.chat.id)
        text, markup = menu.page(page_name, session, self._bridge_state(message.chat.id))
        self.reply(message, text, reply_markup=markup)

    def _show_page(self, call, page_name):
        """Edit the menu message in place into another page."""
        text, markup = menu.page(page_name, self._session(call.message.chat.id), self._bridge_state(call.message.chat.id))
        try:
            self.bot.edit_message_text(
                to_telegram_html(text), call.message.chat.id, call.message.message_id, parse_mode='HTML', reply_markup=markup
            )
        except ApiTelegramException as e:
            # Pressing the already-active option leaves the text unchanged; Telegram answers with this error.
            if "message is not modified" not in str(e):
                log.warning("Menu update error: %s", short_err(e))

    def on_panel_callback(self, call):
        """A model or toggle button (``cmd:<action>``): apply it and redraw the page that holds the button."""
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        action = call.data[len(menu.ACTION_PREFIX):]
        session = self._session(call.message.chat.id)
        if not session.apply_action(action):
            self._answer_callback(call)
            return
        self._answer_callback(call, messages.PANEL_TOASTS.get(action, "انجام شد"))
        self._show_page(call, menu.action_page(action))

    def on_menu_callback(self, call):
        """``m:<page>`` opens a page; ``m:help``, ``m:clear`` and ``m:cancel`` are actions. Opening any of them ends a waiting input."""
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        chat_id = call.message.chat.id
        target = call.data[len(menu.MENU_PREFIX):]
        session = self._session(chat_id)
        session.clear_pending()
        if target in menu.PAGES:
            self._answer_callback(call)
            self._show_page(call, target)
        elif target == "help":
            self._answer_callback(call)
            self.reply(call.message, messages.TG_HELP_TEXT)
        elif target == "clear":
            session.clear_history()
            self._answer_callback(call, menu.HISTORY_CLEARED_TOAST)
        elif target == "cancel":
            self._answer_callback(call, menu.CANCEL_TEXT)
            self._clear_buttons(chat_id, call.message.message_id)
        else:
            self._answer_callback(call)

    def on_tool_callback(self, call):
        """``t:<tool>``: ask for the text the tool needs, or run it at once."""
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        message, user_id = call.message, call.from_user.id
        session = self._session(message.chat.id)
        tool = call.data[len(menu.TOOL_PREFIX):]
        session.clear_pending()
        self._answer_callback(call)
        if tool in menu.PROMPTS:
            session.set_pending(tool)
            self.reply(message, menu.PROMPTS[tool], escape=True, reply_markup=menu.cancel_keyboard())
        elif tool == "quiz":
            if self._within_limit(user_id, message):
                self._send_quiz(message)
        elif tool == "say_last":
            if session.last_answer.strip():
                self._say(message, session.last_answer, user_id)
            else:
                self.reply(message, menu.NO_LAST_ANSWER)
        elif tool == "reminders":
            self._remind(message, "reminders", "")
        elif tool == "notes":
            self._note(message, "notes", "")
        elif tool == "review":
            self._review(message, "review", "")
        elif tool == "today":
            self._today(message, "today", "")
        elif tool == "report":
            self._expense(message, "report", "")
        elif tool == "export":
            self._export(message)

    @_authorized
    def on_help(self, message):
        self.reply(message, messages.TG_HELP_TEXT)

    def _make_setting_handler(self, action):
        """Build the handler of one settings command (/fast, /memory_on, ...)."""
        def handler(message):
            if not _admitted(message.from_user.id, message.chat.id):
                return
            _leave_input_mode(message)
            self._session(message.chat.id).apply_action(action)
            self.reply(message, messages.TG_ACTION_REPLIES[action])
        return handler

    @_authorized
    def on_clear(self, message):
        self._session(message.chat.id).clear_history()
        self.reply(message, messages.HISTORY_CLEARED)

    # ------------------------------------------------------------ web tools
    @_authorized
    @_rate_limited
    def on_testweb(self, message):
        _, arg = split_command(message.text)
        query = arg or "قیمت دلار"
        self.bot.send_chat_action(message.chat.id, 'typing')
        data = fetch_web_context(query)
        if data:
            safe_data = html.escape(data[:2000], quote=False)
            self.reply(message, f"🔍 <b>داده‌های وب:</b>\n\n{safe_data}")
        else:
            self.reply(message, "❌ موتور وب‌سرچ پاسخی برنگرداند.")

    @_authorized
    @_rate_limited
    def on_web(self, message):
        _, query = split_command(message.text)
        self._web(message, query)

    def _web(self, message, query):
        """The rate limit is counted by the caller."""
        if not query:
            self.reply(message, "لطفاً عبارت مد نظر را بنویسید.")
            return
        self.bot.send_chat_action(message.chat.id, 'typing')
        try:
            self.reply(message, quick_web_answer(query), escape=True)
        except Exception as e:
            self.reply(message, f"خطا: {redact_secrets(e)}", escape=True)

    # ------------------------------------------------------------ student tools
    @_authorized
    def on_tool(self, message):
        cmd, arg = split_command(message.text)
        self._run_tool(message, cmd, arg, message.from_user.id)

    def _run_tool(self, message, cmd, arg, user_id):
        """One of TOOLS, from its typed command or from a menu button."""
        # /wiki and /arxiv only call free public APIs, so they do not use the AI quota.
        if is_metered_tool(cmd) and not self._within_limit(user_id, message):
            return
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'typing')
        self.reply(message, run_tool(cmd, arg, self._session(chat_id).model), escape=True)

    @_authorized
    def on_reminder(self, message):
        """/remind, /reminders, /remind_del: no AI call, so they are free of the rate limit; the pending cap protects the store."""
        cmd, arg = split_command(message.text)
        self._remind(message, cmd, arg)

    def _remind(self, message, cmd, arg):
        self.reply(message, reminders.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    @_authorized
    def on_note(self, message):
        """/note, /notes, /note_del: no AI call, so they are free of the rate limit; the per-chat cap protects the store."""
        cmd, arg = split_command(message.text)
        self._note(message, cmd, arg)

    def _note(self, message, cmd, arg):
        self.reply(message, notes.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    @_authorized
    def on_review(self, message):
        """/review, /review_daily: no AI call (random notes, and an ordinary repeating reminder)."""
        cmd, arg = split_command(message.text)
        self._review(message, cmd, arg)

    def _review(self, message, cmd, arg):
        self.reply(message, review.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    @_authorized
    def on_today(self, message):
        """/today, /today_daily: no AI call (date, today's reminders, a random note)."""
        cmd, arg = split_command(message.text)
        self._today(message, cmd, arg)

    def _today(self, message, cmd, arg):
        self.reply(message, today.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    @_authorized
    def on_expense(self, message):
        """/spent, /report, /spent_del: no AI call, so they are free of the rate limit; the per-chat cap protects the store."""
        cmd, arg = split_command(message.text)
        self._expense(message, cmd, arg)

    def _expense(self, message, cmd, arg):
        self.reply(message, expenses.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    @_authorized
    def on_export(self, message):
        """/export: this chat's notes, expenses and reminders as one zip file. No AI call."""
        self._export(message)

    def _export(self, message):
        chat_id = message.chat.id
        text = export.run_command(PLATFORM_TELEGRAM, chat_id, lambda item: self.send_bridge(chat_id, item))
        if text:
            self.reply(message, text, escape=True)

    def send_reminder(self, chat_id, text):
        """Delivery of a due reminder (called from the reminder thread). Raises when Telegram refuses.

        The stop command is sent as a copyable code span; if Telegram's HTML parser rejects it, the plain text goes out.
        """
        try:
            self.bot.send_message(chat_id, to_telegram_html(text, escape=True), parse_mode='HTML')
        except ApiTelegramException:
            self.bot.send_message(chat_id, strip_code_spans(text))

    @_authorized
    def on_get(self, message):
        """/get link (admins only): the server fetches it and sends it here. A Reply means the link in that message."""
        _, arg = split_command(message.text)
        replied = getattr(message, "reply_to_message", None)
        quoted = (getattr(replied, "text", None) or getattr(replied, "caption", None) or "") if replied else ""
        download.run_command(PLATFORM_TELEGRAM, message.chat.id, message.from_user.id, message.chat.type, arg, quoted,
                             self._download_out(message))

    def on_get_callback(self, call):
        """A button of the file list of /get."""
        self._answer_callback(call)
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            return
        download.press(PLATFORM_TELEGRAM, call.message.chat.id, call.from_user.id, call.data, self._download_out(call.message))

    def _download_out(self, message):
        chat_id = message.chat.id
        return download.Out(lambda item: self.send_bridge(chat_id, item),
                            lambda text: self.reply(message, text, escape=True),
                            lambda text, rows: self.bot.send_message(chat_id, text, reply_markup=menu.to_telegram(rows)))

    @_authorized
    def on_pdf(self, message):
        """/pdf text or link (admins only), or as a Reply to a message, photo or file."""
        _, arg = split_command(message.text)
        replied = getattr(message, "reply_to_message", None)
        quoted = (getattr(replied, "text", None) or getattr(replied, "caption", None) or "") if replied else ""
        # a bare command that is not a reply means the last answer
        self._pdf(message, arg, quoted, replied, "" if replied else self._session(message.chat.id).last_answer)

    def _pdf_attached(self, source):
        """The photo or file of the message ``source`` for /pdf, or ``None``."""
        photos, doc = getattr(source, "photo", None), getattr(source, "document", None)
        if not photos and not doc:
            return None
        media = photos[-1] if photos else doc
        return pdf.Attached(
            "photo.jpg" if photos else getattr(doc, "file_name", None),
            "image/jpeg" if photos else getattr(doc, "mime_type", None), getattr(media, "file_size", 0),
            lambda: self.bot.download_file(self.bot.get_file(media.file_id).file_path), getattr(source, "message_id", 0))

    def _pdf(self, message, arg, quoted, source, last_answer=""):
        """``source`` is the message whose photo or file is meant, if it has one."""
        pdf.run_command(PLATFORM_TELEGRAM, message.chat.id, message.from_user.id, message.chat.type, arg, quoted,
                        self._pdf_attached(source), self._download_out(message), last_answer)

    def on_pdf_callback(self, call):
        """A button shown while /pdf collects pictures."""
        self._answer_callback(call)
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            return
        pdf.press(PLATFORM_TELEGRAM, call.message.chat.id, call.from_user.id, call.data, self._download_out(call.message))

    def _pdf_caption(self, message):
        """A photo or file that is for ``/pdf`` (``pdf.claims``): handled here instead of being read by the model."""
        caption = (getattr(message, "caption", None) or "").strip()
        if not pdf.claims(PLATFORM_TELEGRAM, message.chat.id, message.from_user.id, getattr(message.chat, "type", None), caption,
                          self._pdf_attached(message)):
            return False
        self._pdf(message, "", "", message)
        return True

    @_authorized
    def on_say(self, message):
        """/say text (or the last answer when bare): speak it as a voice message (OGG/Opus), or a WAV file without ffmpeg."""
        _, arg = split_command(message.text)
        self._say(message, arg or self._session(message.chat.id).last_answer, message.from_user.id)

    def _say(self, message, text, user_id):
        """Speak ``text`` (typed command, last answer or menu input)."""
        chat_id = message.chat.id
        if not text.strip():
            self.reply(message, messages.SAY_USAGE, escape=True)
            return
        if not self._within_limit(user_id, message):
            return
        self.bot.send_chat_action(chat_id, 'record_voice')
        try:
            voice = tts_service.make_voice(text)
        except ToolError as e:
            self.reply(message, str(e), escape=True)
            return
        except Exception as e:
            stats.record_error("tts", e)
            self.reply(message, f"خطا: {redact_secrets(e)}", escape=True)
            return
        try:
            self._send_voice(chat_id, voice, message.message_id)
        except Exception as e:
            log.error("Telegram voice send error: %s", short_err(e))
            stats.record_error("tg-voice", e)
            self.reply(message, "ارسال صدا ناموفق بود.", escape=True)
            return
        if voice.truncated:
            self.reply(message, messages.SAY_TRUNCATED, escape=True)

    def _send_voice(self, chat_id, voice, reply_to_id=None):
        """Voice messages go out as ``sendVoice``; when Telegram refuses the format the file is sent as a document."""
        def fresh():
            f = io.BytesIO(voice.data)
            f.name = voice.filename
            return f
        if voice.kind == "voice":
            try:
                self.bot.send_voice(chat_id, fresh(), reply_to_message_id=reply_to_id)
                return
            except ApiTelegramException as e:
                log.warning("sendVoice refused, sending a document: %s", short_err(e))
        self.bot.send_document(chat_id, fresh(), reply_to_message_id=reply_to_id)

    def _send_quiz(self, message, topic_arg=""):
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'typing')
        text, quiz_id = quiz_service.start_quiz(
            self._session(chat_id), topic_arg, quiz_service.QUIZ_ANSWER_HINT_BUTTONS
        )
        self.reply(
            message, text, escape=True,
            reply_markup=quiz_keyboard(quiz_id) if quiz_id is not None else None
        )

    @_authorized
    @_rate_limited
    def on_quiz(self, message):
        _, arg = split_command(message.text)
        self._send_quiz(message, arg)

    @_authorized
    def on_quiz_stop(self, message):
        self.reply(message, quiz_service.quiz_summary(self._session(message.chat.id)), escape=True)

    def on_quiz_callback(self, call):
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        chat_id = call.message.chat.id
        parts = call.data.split(":")

        if parts[1] == "next":
            self._answer_callback(call)
            # The new question is an AI call. Over the limit, the buttons stay so the user can tap again later.
            if not self._within_limit(call.from_user.id, call.message):
                return
            self._clear_buttons(chat_id, call.message.message_id)
            self._send_quiz(call.message)
            return

        if len(parts) != 3 or parts[1] not in ("A", "B", "C", "D") or not parts[2].isdigit():
            self._answer_callback(call)
            return
        result = quiz_service.grade_quiz(self._session(chat_id), parts[1], int(parts[2]))
        if result is None:
            self._answer_callback(call, "این سؤال دیگر فعال نیست؛ این دستور را بفرستید:\n/quiz")
            return
        correct, text = result
        self._answer_callback(call, "✅ درست" if correct else "❌ نادرست")
        self._clear_buttons(chat_id, call.message.message_id)
        self.reply(call.message, text, escape=True, reply_markup=quiz_next_keyboard())

    # ------------------------------------------------------------ Telegram <-> Bale bridge
    @_authorized
    def on_bridge(self, message):
        """/bridge: a link code when this chat is not linked yet, else the bridge page."""
        state = self._bridge_state(message.chat.id)
        if state is None:
            self.reply(message, bridge.UNAVAILABLE_TEXT)
        elif state.linked:
            self._send_page(message, menu.PAGE_BRIDGE)
        else:
            self._send_link_code(message)

    def _send_link_code(self, message):
        text, url = bridge_commands.issue(PLATFORM_TELEGRAM, message.chat.id)
        markup = menu.to_telegram(menu.link_rows(url)) if url else None
        self.reply(message, text, escape=True, reply_markup=markup)

    @_authorized
    def on_link(self, message):
        _, arg = split_command(message.text)
        self.reply(message, bridge_commands.redeem(PLATFORM_TELEGRAM, message.chat.id, arg), escape=True)

    @_authorized
    def on_unlink(self, message):
        chat_id = message.chat.id
        self.reply(message, bridge_commands.unlink(PLATFORM_TELEGRAM, chat_id, self._session(chat_id)), escape=True)

    @_authorized
    def on_send(self, message):
        """/send: one message to the linked Bale chat, without bridge mode. A Reply means "that message" (a forwarded channel
        post, a photo, a file, the bot's own answer); otherwise the text after the command goes. Not an AI request: no rate limit."""
        _, arg = split_command(message.text)
        replied = getattr(message, "reply_to_message", None)
        if replied is not None:
            self._bridge_send(message, source=replied)
        elif arg.strip():
            self._bridge_send(message, text=arg)
        else:
            self.reply(message, messages.BRIDGE_SEND_USAGE.format(peer=bridge_commands.peer_label(PLATFORM_TELEGRAM)), escape=True)

    @_authorized
    def on_bridge_mode(self, message):
        cmd, _ = split_command(message.text)
        chat_id = message.chat.id
        text = bridge_commands.set_mode(PLATFORM_TELEGRAM, chat_id, self._session(chat_id), cmd == "bridge_on")
        self.reply(message, text, escape=True)

    def on_bridge_callback(self, call):
        """``b:<action>`` of the bridge page: make a code, switch the mode, cut the link."""
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        message, chat_id = call.message, call.message.chat.id
        session = self._session(chat_id)
        action = call.data[len(menu.BRIDGE_PREFIX):]
        session.clear_pending()
        if action == "link":
            self._answer_callback(call)
            self._send_link_code(message)
        elif action in ("on", "off"):
            self._answer_callback(call, bridge_commands.set_mode(PLATFORM_TELEGRAM, chat_id, session, action == "on").split("\n")[0])
            self._show_page(call, menu.PAGE_BRIDGE)
        elif action == "unlink":
            self._answer_callback(call, bridge_commands.unlink(PLATFORM_TELEGRAM, chat_id, session).split("\n")[0])
            self._show_page(call, menu.PAGE_BRIDGE)
        else:
            self._answer_callback(call)

    @_authorized
    @_bridgeable
    def on_other_media(self, message):
        """Videos, locations and contacts: only the bridge can use them."""
        if self._bridge_state(message.chat.id) is None:
            return
        peer = bridge_commands.peer_label(PLATFORM_TELEGRAM)
        self.reply(message, messages.BRIDGE_UNSUPPORTED_HINT.format(peer=peer), escape=True)

    def _bridge_item(self, message):
        """What the user sent, as a bridge ``Item`` (files are downloaded here, after the size check)."""
        kind = message.content_type
        if kind == "text":
            return Item("text", text=message.text)
        if kind == "location":
            return Item("text", text=f"📍 موقعیت:\nhttps://maps.google.com/?q={message.location.latitude},{message.location.longitude}")
        if kind == "contact":
            contact = message.contact
            name = " ".join(part for part in (contact.first_name, getattr(contact, "last_name", None)) if part)
            return Item("text", text=f"👤 {name}\n{contact.phone_number}")
        def media_of(attr):
            return getattr(message, attr, None)

        files = {   # content type -> (media object, bridge kind, default file name, default mime type)
            "photo": ((media_of("photo") or [None])[-1], "photo", "photo.jpg", "image/jpeg"),
            "video": (media_of("video"), "video", "video.mp4", "video/mp4"),
            "animation": (media_of("animation"), "video", "animation.mp4", "video/mp4"),
            "video_note": (media_of("video_note"), "video", "video_note.mp4", "video/mp4"),
            "voice": (media_of("voice"), "voice", "voice.ogg", "audio/ogg"),
            "audio": (media_of("audio"), "audio", "audio.mp3", "audio/mpeg"),
            "document": (media_of("document"), "document", "file", "application/octet-stream"),
        }
        media, item_kind, default_name, default_mime = files.get(kind, (None, None, None, None))
        if media is None:
            raise BridgeError("این نوع پیام را نمی‌توانم منتقل کنم.")
        bridge.service.check_size(getattr(media, "file_size", None))
        try:
            data = self.bot.download_file(self.bot.get_file(media.file_id).file_path)
        except Exception as e:
            log.warning("Bridge download failed: %s", short_err(e))
            raise BridgeError("دریافت فایل از تلگرام انجام نشد.") from None
        return Item(
            item_kind, data=data, filename=getattr(media, "file_name", None) or default_name,
            mime=getattr(media, "mime_type", None) or default_mime, caption=getattr(message, "caption", None) or "",
        )

    def _bridge_send(self, message, source=None, text=None):
        """Pass one message to the linked Bale chat and say whether it arrived.

        ``source`` is the message to pass when it is not ``message`` itself (the one a ``/send`` replies to); ``text`` passes
        that text instead of any message.
        """
        chat_id = message.chat.id
        peer = bridge_commands.peer_label(PLATFORM_TELEGRAM)
        source = source or message
        try:
            if text is None and source.content_type != "text":
                self.bot.send_chat_action(chat_id, 'upload_document')
            item = Item("text", text=text) if text is not None else self._bridge_item(source)
            warning = bridge.service.relay(PLATFORM_TELEGRAM, chat_id, item)
        except BridgeError as e:
            self.reply(message, f"❌ {e}", escape=True)
            return
        except Exception as e:
            log.error("Bridge error: %s", short_err(e))
            stats.record_error("bridge", e)
            self.reply(message, "❌ انتقال انجام نشد؛ کمی بعد دوباره امتحان کنید.")
            return
        self.reply(message, messages.BRIDGE_SENT.format(peer=peer))
        if warning:
            self.reply(message, warning, escape=True)

    def send_bridge(self, chat_id, item):
        """Delivery of something that came from Bale (called from the Bale thread). Raises when Telegram refuses."""
        if item.kind == "text":
            if not item.rich:
                self.bot.send_message(chat_id, item.text)
                return
            try:
                self.bot.send_message(chat_id, to_telegram_html(item.text, escape=True), parse_mode='HTML')
            except ApiTelegramException:
                self.bot.send_message(chat_id, strip_code_spans(item.text))
            return
        senders = {"photo": self.bot.send_photo, "video": self.bot.send_video, "voice": self.bot.send_voice,
                   "audio": self.bot.send_audio, "document": self.bot.send_document}

        def fresh():
            stream = io.BytesIO(item.data)
            stream.name = item.filename or "file"
            return stream

        try:
            senders[item.kind](chat_id, fresh(), caption=item.caption or None)
        except ApiTelegramException:
            if item.kind == "document":
                raise
            self.bot.send_document(chat_id, fresh(), caption=item.caption or None)   # e.g. a voice format Telegram will not play

    def bot_username(self):
        return self.bot.get_me().username

    # ------------------------------------------------------------ media
    @_authorized
    @_bridgeable
    @_rate_limited_chat
    def on_document(self, message):
        if not self._pdf_caption(message):
            self._read_document(message, message.document, (message.caption or "").strip())

    def _read_document(self, message, doc, caption, quoted=None):
        """Read a file the user sent (``caption`` is its caption) or replied to (``caption`` is the question about it)."""
        chat_id = message.chat.id
        kind = file_service.classify(doc.file_name, doc.mime_type)
        if kind is None:
            self.reply(message, UNSUPPORTED_FILE_TEXT)
            return
        is_pdf = kind == file_service.KIND_PDF
        if is_pdf and not clients.gemini_client:
            self.reply(message, PDF_NEEDS_GEMINI_TEXT)
            return
        limit = config.MAX_PDF_BYTES if is_pdf else limits.cap(config.MAX_FILE_BYTES)
        too_big = pdf_too_big_text() if is_pdf else file_service.too_big_text()
        if (doc.file_size or 0) > limit:
            self.reply(message, too_big)
            return

        self.bot.send_chat_action(chat_id, 'typing')
        try:
            file_info = self.bot.get_file(doc.file_id)
            data = self.bot.download_file(file_info.file_path)
        except Exception as e:
            self.reply(message, f"خطا در دریافت فایل: {redact_secrets(e)}", escape=True)
            return
        if len(data) > limit:
            self.reply(message, too_big)
            return

        is_exam = self._session(chat_id).exam_mode
        if is_pdf:
            self.answer(
                message,
                build_pdf_prompt(caption, is_exam),
                image=pdf_input(data),
                memory_text=pdf_memory_text(doc.file_name, caption),
                quoted=quoted,
            )
            return
        try:
            content = file_service.extract_text(kind, data)
        except file_service.FileError as e:
            self.reply(message, str(e), escape=True)
            return
        self.answer(
            message,
            file_service.build_file_prompt(doc.file_name, content, caption, is_exam),
            memory_text=file_service.file_memory_text(doc.file_name, caption),
            is_file=True,
            quoted=quoted,
        )

    @_authorized
    @_bridgeable
    @_rate_limited_chat
    def on_voice(self, message):
        is_voice = message.voice is not None
        text = self._hear(message, message.voice or message.audio, is_voice)
        if text is None:
            return
        self.reply(message, f"🎙️ <b>متن شنیده‌شده:</b>\n{html.escape(text, quote=False)}")
        self.answer(message, text)

    def _hear(self, message, media, is_voice):
        """The transcript of a voice or audio file, or ``None`` after telling the user why there is none."""
        if media.duration and media.duration > limits.cap(config.MAX_AUDIO_SECONDS):  # Telegram reports seconds
            self.reply(message, messages.voice_too_long_text(config.MAX_AUDIO_SECONDS))
            return None

        self.bot.send_chat_action(message.chat.id, 'typing')
        try:
            file_info = self.bot.get_file(media.file_id)
            audio_bytes = self.bot.download_file(file_info.file_path)
            text = transcribe_audio(audio_bytes, audio_filename(file_info.file_path, "ogg" if is_voice else "mp3"))
        except Exception as e:
            self.reply(message, f"خطا در تبدیل صدا به متن: {redact_secrets(e)}", escape=True)
            return None

        if not text:
            self.reply(message, "متنی از این پیام صوتی تشخیص داده نشد.")
            return None
        return text

    @_authorized
    @_bridgeable
    @_rate_limited_chat
    def on_photo(self, message):
        if not self._pdf_caption(message):
            self._read_photo(message, message.photo, (getattr(message, "caption", None) or "").strip())

    def _read_photo(self, message, photos, caption, quoted=None):
        """Read a photo the user sent (``caption`` is its caption) or replied to (``caption`` is the question about it)."""
        chat_id = message.chat.id
        if not clients.gemini_client:
            self.reply(message, IMAGE_NEEDS_GEMINI_TEXT)
            return

        self.bot.send_chat_action(chat_id, 'typing')
        try:
            file_info = self.bot.get_file(photos[-1].file_id)
            image_bytes = self.bot.download_file(file_info.file_path)
        except Exception as e:
            self.reply(message, f"خطا در دریافت تصویر: {redact_secrets(e)}", escape=True)
            return

        is_exam = self._session(chat_id).exam_mode
        self.answer(
            message,
            build_image_prompt(caption, is_exam),
            image=image_input(image_bytes, file_info.file_path),
            memory_text=image_memory_text(caption),
            quoted=quoted,
        )

    # ------------------------------------------------------------ plain text
    @_authorized
    @_bridgeable
    def on_text(self, message):
        if not message.text:   # a sticker or another type nothing else handles
            return
        session = self._session(message.chat.id)
        waiting = session.take_pending()
        if waiting:
            self._run_pending(message, waiting)
            return
        letter = quiz_service.parse_quiz_letter(message.text)
        if letter and quiz_service.has_active_quiz(session):
            result = quiz_service.grade_quiz(session, letter)
            if result is not None:
                self.reply(message, result[1], escape=True, reply_markup=quiz_next_keyboard())
                return
        # Grading a quiz answer is local and free, so it is decided above; everything else goes to the AI.
        if not self._within_limit(message.from_user.id, message, self._chat_is_long(message.chat.id)):
            return
        replied = getattr(message, "reply_to_message", None)
        if replied is not None and not message.text.startswith("/"):
            self._answer_reply(message, replied)
        else:
            self.answer(message, message.text)

    def _answer_reply(self, message, replied):
        """A question sent as a reply: what it points at is read again (text, photo, file, voice) and goes along.

        The rate limit was already counted for the question; reading the replied message is part of the same request.
        """
        question = message.text
        caption = (getattr(replied, "caption", None) or "").strip()
        photos, doc = getattr(replied, "photo", None), getattr(replied, "document", None)
        voice, audio = getattr(replied, "voice", None), getattr(replied, "audio", None)
        moving = any(getattr(replied, kind, None) for kind in ("video", "video_note", "animation"))   # before document: a GIF has both
        if moving and not caption:
            self.reply(message, reply_context.UNREADABLE_TEXT)
        elif photos and not moving:
            self._read_photo(message, photos, question, quoted=caption)
        elif doc and not moving:
            self._read_document(message, doc, question, quoted=caption)
        elif voice or audio:
            heard = self._hear(message, voice or audio, voice is not None)
            if heard is not None:
                self.answer(message, question, quoted=heard)
        else:   # a text message, or one with nothing to read (sticker, topic header ...): then this is None
            self.answer(message, question, quoted=(getattr(replied, "text", None) or caption or None))

    def _run_pending(self, message, tool):
        """The text that a menu button asked for has arrived: handle it exactly like the typed command (same limits)."""
        text, user_id = (message.text or "").strip(), message.from_user.id
        if tool in TOOLS:
            self._run_tool(message, tool, text, user_id)
        elif tool == "web":
            if self._within_limit(user_id, message):
                self._web(message, text)
        elif tool == "say":
            self._say(message, text, user_id)
        elif tool in reminders.COMMANDS:
            self._remind(message, tool, text)
        elif tool in notes.PENDING_TOOLS:
            self._note(message, notes.PENDING_TOOLS[tool], text)
        elif tool in review.COMMANDS:
            self._review(message, tool, text)
        elif tool == "send":
            self._bridge_send(message, text=text)
        elif tool in today.COMMANDS:
            self._today(message, tool, text)
        elif tool in expenses.PENDING_TOOLS:
            self._expense(message, expenses.PENDING_TOOLS[tool], text)
