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
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

import config
from bot import messages
from core import admin, bans, stats
from core import reminders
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
from utils.formatters import split_message, to_telegram_html
from utils.security import is_authorized, redact_secrets, short_err

log = logging.getLogger(__name__)


def _admitted(user_id, chat_id):
    """Allow-list first, then the admin ban list: either drops the message silently, before the rate limiter.

    A message that gets through is noted for the admin panel's activity numbers.
    """
    if not is_authorized(user_id) or bans.is_banned(PLATFORM_TELEGRAM, user_id):
        return False
    stats.touch(PLATFORM_TELEGRAM, user_id, chat_id)
    return True


def _authorized(handler):
    """Silently ignore messages of users that are not on the allow-list or are banned."""
    @functools.wraps(handler)
    def wrapper(self, message):
        if not _admitted(message.from_user.id, message.chat.id):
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


def panel_keyboard(session):
    """Quick-access inline keyboard; the active option of every group is marked with ✅."""
    def btn(label, action, active):
        return InlineKeyboardButton(("✅ " if active else "") + label, callback_data=f"cmd:{action}")

    kb = InlineKeyboardMarkup()
    kb.row(
        btn("⚡️ سریع", "fast", session.model == config.MODEL_FAST),
        btn("🧠 هوشمند", "smart", session.model == config.MODEL_SMART),
        btn("🌐 Gemini", "gemini", session.model == config.MODEL_GEMINI),
    )
    kb.row(btn("💾 حافظه روشن", "memory_on", session.memory_on), btn("💾 حافظه خاموش", "memory_off", not session.memory_on))
    kb.row(btn("🎯 آزمون روشن", "exam_on", session.exam_mode), btn("🎯 آزمون خاموش", "exam_off", not session.exam_mode))
    kb.row(btn("📜 بلند روشن", "long_on", session.long_mode), btn("📜 بلند خاموش", "long_off", not session.long_mode))
    kb.row(btn("🧠 برچسب مدل روشن", "tag_on", session.show_model), btn("🧠 برچسب مدل خاموش", "tag_off", not session.show_model))
    kb.row(btn("🔊 پاسخ صوتی روشن", "voice_on", session.voice_replies), btn("🔊 پاسخ صوتی خاموش", "voice_off", not session.voice_replies))
    return kb


def welcome_text(session):
    mem_state = "✅ روشن" if session.memory_on else "❌ خاموش"
    exam_state = "🎯 فعال" if session.exam_mode else "⚪️ غیرفعال"
    long_state = "📜 فعال" if session.long_mode else "⚪️ غیرفعال"
    tag_state = "🧠 روشن" if session.show_model else "⚪️ خاموش"
    voice_state = "🔊 روشن" if session.voice_replies else "⚪️ خاموش"
    return (
        f"سلام! دستیار هوش مصنوعی در تلگرام آماده است.\n\n"
        f"⚙️ <b>موتور فعال:</b> <code>{session.model}</code>\n"
        f"💾 <b>وضعیت حافظه:</b> {mem_state}\n"
        f"🎯 <b>حالت آزمون:</b> {exam_state}\n"
        f"📜 <b>خروجی بلند:</b> {long_state}\n"
        f"🧠 <b>برچسب مدل:</b> {tag_state}\n"
        f"🔊 <b>پاسخ صوتی:</b> {voice_state}\n\n"
        f"👇 با دکمه‌های زیر می‌توانید بدون تایپ دستور، وضعیت‌ها را تغییر دهید.\n"
        f"🎙️ ویس، 🖼️ عکس و 🔗 لینک هم بفرستید؛ پاسخ یا خلاصه‌ی تحلیلی می‌دهم.\n\n"
        f"<b>دستورات:</b>\n"
        f"• /fast : فوق‌سریع Qwen\n"
        f"• /smart : فوق‌هوشمند (120B)\n"
        f"• /gemini : مدل Gemini متصل به وب\n"
        f"• /exam_on : فعال‌سازی حل آزمون زبان\n"
        f"• /exam_off : غیرفعال‌سازی آزمون زبان\n"
        f"• /long_on : فعال‌سازی خروجی بلند (کدنویسی کامل)\n"
        f"• /long_off : غیرفعال‌سازی خروجی بلند\n"
        f"• /tag_on : نوشتن نام مدل ته هر پاسخ\n"
        f"• /tag_off : خاموش کردن برچسب مدل\n"
        f"• /voice_on : هر پاسخ یک پیام صوتی هم داشته باشد\n"
        f"• /voice_off : فقط متن\n"
        f"• /memory_on : روشن کردن حافظه\n"
        f"• /memory_off : خاموش کردن حافظه\n"
        f"• /clear : پاکسازی سابقه مکالمه\n"
        f"• /id : نمایش شناسه‌ی عددی شما (برای فهرست دسترسی)\n"
        f"• /panel : نمایش دوباره‌ی این پنل\n\n"
        f"<b>ابزارهای دانشجویی:</b>\n"
        f"• /debug متن خطا : ریشه‌یابی باگ و کد اصلاح‌شده\n"
        f"• /tr متن : ترجمه (/tr de متن برای زبان دلخواه)\n"
        f"• /say متن : خواندن متن با صدا (فقط /say = خواندن آخرین پاسخ)\n"
        f"• /remind 30m متن : یادآوری (/reminders فهرست، /remind_del شماره حذف)\n"
        f"• /read لینک : متن کامل صفحه‌ی وب\n"
        f"• /wiki موضوع : متن مقاله‌ی ویکی‌پدیا\n"
        f"• /arxiv عبارت یا شناسه : جستجوی مقاله و چکیده\n"
        f"• /arxiv_full شناسه : خلاصه‌ی فارسی کل مقاله\n"
        f"• /quiz : آزمون چهارگزینه‌ای (پایان: /quiz_stop)\n"
        f"• 📄 فایل PDF بفرستید تا خوانده و تحلیل شود\n"
        f"• 📎 فایل متنی/کد (txt، md، csv، json، py، ...)، docx یا zip هم خوانده می‌شود"
    )


class TelegramApp:
    def __init__(self, token):
        self.bot = telebot.TeleBot(token)
        self._register_handlers()

    def run(self):
        self.bot.infinity_polling()

    # ------------------------------------------------------------ wiring
    def _register_handlers(self):
        b = self.bot
        # /admin and /id are answered before the allow-list and the ban list: see on_admin and on_id.
        b.message_handler(commands=['admin'])(self.on_admin)
        b.message_handler(commands=['id'])(self.on_id)
        b.message_handler(commands=['start', 'panel', 'menu'])(self.on_start)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith("cmd:"))(self.on_panel_callback)
        b.message_handler(commands=['help'])(self.on_help)
        for action in SETTING_ACTIONS:
            b.message_handler(commands=[action])(self._make_setting_handler(action))
        b.message_handler(commands=['clear'])(self.on_clear)
        b.message_handler(commands=['testweb'])(self.on_testweb)
        b.message_handler(commands=['web', 'search'])(self.on_web)
        b.message_handler(commands=list(TOOLS))(self.on_tool)
        b.message_handler(commands=['say'])(self.on_say)
        b.message_handler(commands=list(reminders.COMMANDS))(self.on_reminder)
        b.message_handler(commands=['quiz'])(self.on_quiz)
        b.message_handler(commands=['quiz_stop'])(self.on_quiz_stop)
        b.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith("quiz:"))(self.on_quiz_callback)
        b.message_handler(content_types=['document'])(self.on_document)
        b.message_handler(content_types=['voice', 'audio'])(self.on_voice)
        b.message_handler(content_types=['photo'])(self.on_photo)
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

    def answer(self, message, user_text, image=None, memory_text=None, is_file=False):
        """Shared reply path for text, transcribed voice, images, PDFs and other documents."""
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'typing')
        extra = {"is_file": True} if is_file else {}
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
        session = self._session(message.chat.id)
        self.reply(message, welcome_text(session), reply_markup=panel_keyboard(session))

    def on_panel_callback(self, call):
        if call.message is None or not _admitted(call.from_user.id, call.message.chat.id):
            self._answer_callback(call)
            return
        chat_id = call.message.chat.id
        action = call.data[len("cmd:"):]
        session = self._session(chat_id)
        if not session.apply_action(action):
            self._answer_callback(call)
            return
        self._answer_callback(call, messages.PANEL_TOASTS.get(action, "انجام شد"))
        try:
            self.bot.edit_message_text(
                to_telegram_html(welcome_text(session)),
                chat_id,
                call.message.message_id,
                parse_mode='HTML',
                reply_markup=panel_keyboard(session)
            )
        except ApiTelegramException as e:
            # Pressing the already-active option leaves the text unchanged; Telegram answers with this error.
            if "message is not modified" not in str(e):
                log.warning("Panel update error: %s", short_err(e))

    @_authorized
    def on_help(self, message):
        self.reply(message, messages.TG_HELP_TEXT)

    def _make_setting_handler(self, action):
        """Build the handler of one settings command (/fast, /memory_on, ...)."""
        def handler(message):
            if not _admitted(message.from_user.id, message.chat.id):
                return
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
        # /wiki and /arxiv only call free public APIs, so they do not use the AI quota.
        if is_metered_tool(cmd) and not self._within_limit(message.from_user.id, message):
            return
        chat_id = message.chat.id
        self.bot.send_chat_action(chat_id, 'typing')
        self.reply(message, run_tool(cmd, arg, self._session(chat_id).model), escape=True)

    @_authorized
    def on_reminder(self, message):
        """/remind, /reminders, /remind_del: no AI call, so they are free of the rate limit; the pending cap protects the store."""
        cmd, arg = split_command(message.text)
        self.reply(message, reminders.run_command(PLATFORM_TELEGRAM, message.chat.id, cmd, arg), escape=True)

    def send_reminder(self, chat_id, text):
        """Delivery of a due reminder (called from the reminder thread). Plain text; raises when Telegram refuses."""
        self.bot.send_message(chat_id, text)

    @_authorized
    def on_say(self, message):
        """/say text (or the last answer when bare): speak it as a voice message (OGG/Opus), or a WAV file without ffmpeg."""
        _, arg = split_command(message.text)
        chat_id = message.chat.id
        text = arg or self._session(chat_id).last_answer
        if not text.strip():
            self.reply(message, messages.SAY_USAGE, escape=True)
            return
        if not self._within_limit(message.from_user.id, message):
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
            self._answer_callback(call, "این سؤال دیگر فعال نیست؛ /quiz بفرستید.")
            return
        correct, text = result
        self._answer_callback(call, "✅ درست" if correct else "❌ نادرست")
        self._clear_buttons(chat_id, call.message.message_id)
        self.reply(call.message, text, escape=True, reply_markup=quiz_next_keyboard())

    # ------------------------------------------------------------ media
    @_authorized
    @_rate_limited_chat
    def on_document(self, message):
        chat_id = message.chat.id
        doc = message.document
        kind = file_service.classify(doc.file_name, doc.mime_type)
        if kind is None:
            self.reply(message, UNSUPPORTED_FILE_TEXT)
            return
        is_pdf = kind == file_service.KIND_PDF
        if is_pdf and not clients.gemini_client:
            self.reply(message, PDF_NEEDS_GEMINI_TEXT)
            return
        limit = config.MAX_PDF_BYTES if is_pdf else config.MAX_FILE_BYTES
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

        caption = (message.caption or "").strip()
        is_exam = self._session(chat_id).exam_mode
        if is_pdf:
            self.answer(
                message,
                build_pdf_prompt(caption, is_exam),
                image=pdf_input(data),
                memory_text=pdf_memory_text(doc.file_name, caption)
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
        )

    @_authorized
    @_rate_limited_chat
    def on_voice(self, message):
        is_voice = message.voice is not None
        media = message.voice or message.audio
        if media.duration and media.duration > config.MAX_AUDIO_SECONDS:  # Telegram reports seconds
            self.reply(message, messages.voice_too_long_text(config.MAX_AUDIO_SECONDS))
            return

        self.bot.send_chat_action(message.chat.id, 'typing')
        try:
            file_info = self.bot.get_file(media.file_id)
            audio_bytes = self.bot.download_file(file_info.file_path)
            text = transcribe_audio(audio_bytes, audio_filename(file_info.file_path, "ogg" if is_voice else "mp3"))
        except Exception as e:
            self.reply(message, f"خطا در تبدیل صدا به متن: {redact_secrets(e)}", escape=True)
            return

        if not text:
            self.reply(message, "متنی از این پیام صوتی تشخیص داده نشد.")
            return

        self.reply(message, f"🎙️ <b>متن شنیده‌شده:</b>\n{html.escape(text, quote=False)}")
        self.answer(message, text)

    @_authorized
    @_rate_limited_chat
    def on_photo(self, message):
        chat_id = message.chat.id
        if not clients.gemini_client:
            self.reply(message, IMAGE_NEEDS_GEMINI_TEXT)
            return

        self.bot.send_chat_action(chat_id, 'typing')
        try:
            file_info = self.bot.get_file(message.photo[-1].file_id)
            image_bytes = self.bot.download_file(file_info.file_path)
        except Exception as e:
            self.reply(message, f"خطا در دریافت تصویر: {redact_secrets(e)}", escape=True)
            return

        caption = (message.caption or "").strip()
        is_exam = self._session(chat_id).exam_mode
        self.answer(
            message,
            build_image_prompt(caption, is_exam),
            image=image_input(image_bytes, file_info.file_path),
            memory_text=image_memory_text(caption)
        )

    # ------------------------------------------------------------ plain text
    @_authorized
    def on_text(self, message):
        session = self._session(message.chat.id)
        letter = quiz_service.parse_quiz_letter(message.text)
        if letter and quiz_service.has_active_quiz(session):
            result = quiz_service.grade_quiz(session, letter)
            if result is not None:
                self.reply(message, result[1], escape=True, reply_markup=quiz_next_keyboard())
                return
        # Grading a quiz answer is local and free, so it is decided above; everything else goes to the AI.
        if not self._within_limit(message.from_user.id, message, self._chat_is_long(message.chat.id)):
            return
        self.answer(message, message.text)
