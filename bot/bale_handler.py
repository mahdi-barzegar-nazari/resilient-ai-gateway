"""Bale adapter.

Bale exposes a Telegram-compatible Bot API but offers no official Python SDK, so this
module talks to it directly with ``requests`` and runs its own long-polling loop
(meant to run on a background thread next to Telegram's polling).
"""
import logging
import time
from collections import OrderedDict
import json

import requests

import config
from bot import bridge_commands, menu, messages
from core import admin, bans, bridge, reminders, stats
from core.bridge import BridgeError, Item
from core.errors import ToolError
from core.pipeline import run_chat
from core.ratelimit import check_rate_limit, is_long_request, is_metered_tool
from core.session import PLATFORM_BALE, sessions
from services import clients, file_service, quiz_service, tts_service
from services.audio_service import audio_filename, transcribe_audio
from services.media_service import (
    IMAGE_NEEDS_GEMINI_TEXT, PDF_NEEDS_GEMINI_TEXT, UNSUPPORTED_FILE_TEXT,
    build_image_prompt, build_pdf_prompt, image_input, image_memory_text,
    pdf_input, pdf_memory_text, pdf_too_big_text,
)
from services.tools import TOOLS, run_tool, split_command
from utils.formatters import split_message, strip_code_spans
from utils import limits
from utils.security import is_authorized_bale, redact_secrets, short_err

log = logging.getLogger(__name__)


def bale_voice_seconds(voice):
    """Bale reports media duration in MILLISECONDS (Telegram: seconds); convert to seconds.

    Comparing the raw value with a limit expressed in seconds made a 3-second voice note
    (``duration == 3000``) look like 50 minutes.
    """
    return (voice.get("duration") or 0) / 1000


def bale_largest_photo(photos):
    return max(photos, key=lambda p: ((p.get("file_size") or 0), (p.get("width") or 0) * (p.get("height") or 0)))


def welcome_text(session):
    mem_state = "✅ روشن" if session.memory_on else "❌ خاموش"
    exam_state = "🎯 فعال" if session.exam_mode else "⚪️ غیرفعال"
    long_state = "📜 فعال" if session.long_mode else "⚪️ غیرفعال"
    tag_state = "🧠 روشن" if session.show_model else "⚪️ خاموش"
    voice_state = "🔊 روشن" if session.voice_replies else "⚪️ خاموش"
    return (
        f"سلام! دستیار هوش مصنوعی در بله آماده است.\n"
        f"موتور فعال: {session.model}\n"
        f"وضعیت حافظه: {mem_state}\n"
        f"حالت آزمون: {exam_state}\n"
        f"خروجی بلند: {long_state}\n"
        f"برچسب مدل: {tag_state}\n"
        f"پاسخ صوتی: {voice_state}\n\n"
        f"🎙️ ویس، 🖼️ عکس و 🔗 لینک هم بفرستید؛ پاسخ یا خلاصه‌ی تحلیلی می‌دهم.\n\n"
        f"دستورات:\n"
        f"{messages.command_list(telegram=False)}"
    )


class BaleApp:
    def __init__(self, token):
        self.token = token
        self.base_url = f"{config.BALE_API_BASE}/bot{token}"
        self.offset = 0
        self._shown = OrderedDict()   # (chat, message) -> what a menu message shows now, to skip edits that change nothing

    # ------------------------------------------------------------ transport
    @staticmethod
    def _accepted(resp):
        """True when Bale answered 200 with ``ok`` (a refused button or edit comes back as an error answer)."""
        try:
            return resp.status_code == 200 and bool(resp.json().get("ok", True))
        except Exception:
            return False

    def send(self, chat_id, text, reply_markup=None):
        """Send a message; long texts are split into several consecutive messages.

        ``reply_markup`` (an inline keyboard) goes on the last message. With a keyboard the result tells whether Bale accepted
        it; without one the result is always True, as sending never failed loudly.
        """
        if not text or not text.strip():
            text = messages.NO_RESPONSE
        chunks = split_message(text, config.BALE_CHUNK_SIZE)
        accepted = True
        for index, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            with_markup = reply_markup is not None and index == len(chunks) - 1
            if with_markup:
                payload["reply_markup"] = reply_markup
            try:
                resp = requests.post(f"{self.base_url}/sendMessage", json=payload, timeout=10)
                if with_markup:
                    accepted = self._accepted(resp)
            except Exception as e:
                log.error("Bale send error: %s", short_err(e))
                stats.record_error("bale-send", e)
                accepted = False
            if index < len(chunks) - 1:
                time.sleep(0.4)
        return accepted

    def _call(self, method, payload):
        """One Bot API call whose failure only matters to the caller (menu edits, callback answers). True when accepted."""
        try:
            return self._accepted(requests.post(f"{self.base_url}/{method}", json=payload, timeout=10))
        except Exception as e:
            log.warning("Bale %s error: %s", method, short_err(e))
            return False

    def send_reminder(self, chat_id, text):
        """Delivery of a due reminder (called from the reminder thread). Unlike ``send`` it raises, so a failure is retried."""
        resp = requests.post(f"{self.base_url}/sendMessage", json={"chat_id": chat_id, "text": strip_code_spans(text)}, timeout=10)
        resp.raise_for_status()
        try:
            ok = resp.json().get("ok", True)
        except ValueError:
            ok = True
        if not ok:
            raise RuntimeError("Bale refused the message")

    def send_voice(self, chat_id, voice):
        """Upload the audio (``sendVoice`` for OGG/Opus, else ``sendDocument``). Returns True when Bale accepted it."""
        method, field = ("sendVoice", "voice") if voice.kind == "voice" else ("sendDocument", "document")
        try:
            resp = requests.post(
                f"{self.base_url}/{method}", data={"chat_id": chat_id},
                files={field: (voice.filename, voice.data, voice.mime)}, timeout=60,
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            log.error("Bale voice send error: %s", short_err(e))
            stats.record_error("bale-voice", e)
            return False

    def download(self, file_id):
        """Download a file (getFile, then the file/bot URL). Returns ``(bytes, file_path)``."""
        meta = requests.get(f"{self.base_url}/getFile", params={"file_id": file_id}, timeout=15)
        meta.raise_for_status()
        file_path = (meta.json().get("result") or {}).get("file_path")
        if not file_path:
            raise RuntimeError("مسیر فایل از بله دریافت نشد.")
        if file_path.startswith("http"):
            file_url = file_path
        else:
            file_url = f"{config.BALE_API_BASE}/file/bot{self.token}/{file_path}"
        resp = requests.get(file_url, timeout=30)
        resp.raise_for_status()
        return resp.content, file_path

    # ------------------------------------------------------------ reply path
    def _session(self, chat_id):
        return sessions.get(PLATFORM_BALE, chat_id)

    def _chat_is_long(self, chat_id):
        """True when a chat-pipeline request of this chat would run with the long-mode output cap (never creates a session)."""
        return is_long_request(sessions.peek(PLATFORM_BALE, chat_id))

    def _within_limit(self, chat_id, user_id, long_mode=False):
        """True when this request may proceed. Otherwise it is dropped, with one notice per window."""
        decision = check_rate_limit(PLATFORM_BALE, user_id, long_mode=long_mode)
        if decision.notify:
            self.send(chat_id, messages.rate_limited_text(decision.retry_after))
        elif decision.warning:
            self.send(chat_id, strip_code_spans(decision.warning))   # an admin's heads-up; the request goes on
        return decision.allowed

    def answer(self, chat_id, user_text, image=None, memory_text=None, is_file=False):
        """Shared reply path for text, transcribed voice, images, PDFs and other documents."""
        extra = {"is_file": True} if is_file else {}
        session = self._session(chat_id)
        reply = run_chat(session, user_text, image=image, memory_text=memory_text, **extra)
        self.send(chat_id, reply)
        if session.voice_replies:
            # The text is already sent, so a missing voice (no key, quota, upload error) stays silent.
            voice = tts_service.reply_voice(session, reply)
            if voice is not None:
                self.send_voice(chat_id, voice)

    # ------------------------------------------------------------ media handlers
    def handle_voice(self, chat_id, voice):
        if bale_voice_seconds(voice) > limits.cap(config.MAX_AUDIO_SECONDS):
            self.send(chat_id, messages.voice_too_long_text(config.MAX_AUDIO_SECONDS))
            return
        try:
            audio_bytes, file_path = self.download(voice["file_id"])
            text = transcribe_audio(audio_bytes, audio_filename(file_path, "ogg"))
        except Exception as e:
            self.send(chat_id, f"خطا در تبدیل صدا به متن: {redact_secrets(e)}")
            return

        if not text:
            self.send(chat_id, "متنی از این پیام صوتی تشخیص داده نشد.")
            return

        self.send(chat_id, f"🎙️ متن شنیده‌شده:\n{text}")
        self.answer(chat_id, text)

    def handle_photo(self, chat_id, photos, caption):
        if not clients.gemini_client:
            self.send(chat_id, IMAGE_NEEDS_GEMINI_TEXT)
            return
        try:
            image_bytes, file_path = self.download(bale_largest_photo(photos)["file_id"])
        except Exception as e:
            self.send(chat_id, f"خطا در دریافت تصویر: {redact_secrets(e)}")
            return

        is_exam = self._session(chat_id).exam_mode
        self.answer(
            chat_id,
            build_image_prompt(caption, is_exam),
            image=image_input(image_bytes, file_path),
            memory_text=image_memory_text(caption)
        )

    def handle_document(self, chat_id, doc, caption):
        file_name = doc.get("file_name")
        kind = file_service.classify(file_name, doc.get("mime_type"))
        if kind is None:
            self.send(chat_id, UNSUPPORTED_FILE_TEXT)
            return
        is_pdf = kind == file_service.KIND_PDF
        if is_pdf and not clients.gemini_client:
            self.send(chat_id, PDF_NEEDS_GEMINI_TEXT)
            return
        limit = config.MAX_PDF_BYTES if is_pdf else limits.cap(config.MAX_FILE_BYTES)
        too_big = pdf_too_big_text() if is_pdf else file_service.too_big_text()
        if (doc.get("file_size") or 0) > limit:
            self.send(chat_id, too_big)
            return
        try:
            data, _ = self.download(doc["file_id"])
        except Exception as e:
            self.send(chat_id, f"خطا در دریافت فایل: {redact_secrets(e)}")
            return
        if len(data) > limit:
            self.send(chat_id, too_big)
            return

        is_exam = self._session(chat_id).exam_mode
        if is_pdf:
            self.answer(
                chat_id,
                build_pdf_prompt(caption, is_exam),
                image=pdf_input(data),
                memory_text=pdf_memory_text(file_name, caption)
            )
            return
        try:
            content = file_service.extract_text(kind, data)
        except file_service.FileError as e:
            self.send(chat_id, str(e))
            return
        self.answer(
            chat_id,
            file_service.build_file_prompt(file_name, content, caption, is_exam),
            memory_text=file_service.file_memory_text(file_name, caption),
            is_file=True,
        )

    # ------------------------------------------------------------ student tools
    def handle_tools(self, chat_id, user_text, user_id=None):
        """/debug /tr /say /read /wiki /arxiv /arxiv_full /quiz /quiz_stop and typed quiz answers (A-D).

        Returns True when the message was handled (a reply was sent, or the rate limit dropped it).
        ``user_id`` is the sender, used for the rate limit; it defaults to the chat, like in ``handle_message``.
        """
        session = self._session(chat_id)
        if user_id is None:
            user_id = chat_id

        letter = quiz_service.parse_quiz_letter(user_text)
        if letter and quiz_service.has_active_quiz(session):
            result = quiz_service.grade_quiz(session, letter)
            if result is not None:
                self.send(chat_id, result[1] + "\n\nسؤال بعدی:\n/quiz")
                return True

        if not user_text.startswith("/"):
            return False
        cmd, arg = split_command(user_text)

        if cmd in reminders.COMMANDS:
            self.send(chat_id, strip_code_spans(reminders.run_command(PLATFORM_BALE, chat_id, cmd, arg)))
            return True
        if cmd in TOOLS:
            # /wiki and /arxiv only call free public APIs, so they do not use the AI quota.
            if is_metered_tool(cmd) and not self._within_limit(chat_id, user_id):
                return True
            self.send(chat_id, strip_code_spans(run_tool(cmd, arg, session.model)))
            return True
        if cmd == "say":
            text = arg or session.last_answer
            if not text.strip():
                self.send(chat_id, strip_code_spans(messages.SAY_USAGE))
                return True
            if not self._within_limit(chat_id, user_id):
                return True
            try:
                voice = tts_service.make_voice(text)
            except ToolError as e:
                self.send(chat_id, strip_code_spans(str(e)))
                return True
            except Exception as e:
                stats.record_error("tts", e)
                self.send(chat_id, f"خطا: {redact_secrets(e)}")
                return True
            if not self.send_voice(chat_id, voice):
                self.send(chat_id, "ارسال صدا ناموفق بود.")
            elif voice.truncated:
                self.send(chat_id, messages.SAY_TRUNCATED)
            return True
        if cmd == "quiz":
            if not self._within_limit(chat_id, user_id):
                return True
            text, _ = quiz_service.start_quiz(session, arg, quiz_service.QUIZ_ANSWER_HINT_TEXT)
            self.send(chat_id, text)
            return True
        if cmd == "quiz_stop":
            self.send(chat_id, quiz_service.quiz_summary(session))
            return True
        return False

    # ------------------------------------------------------------ message router
    def handle_message(self, msg):
        chat_id = msg.get("chat", {}).get("id")
        from_user_id = msg.get("from", {}).get("id", chat_id)
        limits.set_unlimited(admin.is_admin(PLATFORM_BALE, from_user_id))   # lifted for an admin, re-imposed for everybody else
        user_text = (msg.get("text") or "").strip()
        voice = msg.get("voice") or msg.get("audio")
        photos = msg.get("photo")
        document = msg.get("document")
        caption = (msg.get("caption") or "").strip()
        other_media = msg.get("video") or msg.get("location") or msg.get("contact")   # only the bridge can use these

        if not chat_id or not (user_text or voice or photos or document or other_media):
            return

        # /id and /admin come first, before the allow-list: /id is open to everybody (free, not counted) and /admin must stay
        # completely silent for non-admins (no "unauthorized" reply, never forwarded to the AI). Both are exact commands.
        command = split_command(user_text)[0] if user_text.startswith("/") else ""
        if command == "id":
            self.send(chat_id, str(from_user_id))
            return
        if command == "admin":
            reply = admin.handle(PLATFORM_BALE, from_user_id, msg.get("chat", {}).get("type"), user_text)
            if reply is not None:
                self.send(chat_id, strip_code_spans(reply))
            return

        if not is_authorized_bale(from_user_id, chat_id):
            # The numeric id is shown on purpose: it is what the owner must put in ALLOWED_USERS.
            self.send(chat_id, f"⛔️ دسترسی غیرمجاز!\nشناسه عددی بله شما: {from_user_id}")
            return

        # Right after the allow-list and before the rate limiter: a banned user is dropped silently.
        if bans.is_banned(PLATFORM_BALE, from_user_id):
            return
        stats.touch(PLATFORM_BALE, from_user_id, chat_id)

        # Bridge mode: what is sent goes to the linked Telegram chat, not to the AI, so no AI rate limit is counted for it.
        if not user_text.startswith("/") and bridge_commands.mode_on(PLATFORM_BALE, chat_id):
            self.bridge_send(chat_id, msg, user_text)
            return

        # Voice, photos and documents all reach a provider: count them before anything is downloaded.
        if not user_text and (voice or photos or document) and not self._within_limit(chat_id, from_user_id, self._chat_is_long(chat_id)):
            return

        session = self._session(chat_id)
        if not user_text or user_text.startswith("/"):
            session.clear_pending()   # a command or a file ends the "send me the text" state of a menu button

        # Media (only when the message carries no text)
        if not user_text and voice:
            self.handle_voice(chat_id, voice)
            return
        if not user_text and photos:
            self.handle_photo(chat_id, photos, caption)
            return
        if not user_text and document:
            self.handle_document(chat_id, document, caption)
            return
        if not user_text and other_media:
            if self._bridge_state(chat_id, session) is not None:
                self.send(chat_id, strip_code_spans(messages.BRIDGE_UNSUPPORTED_HINT.format(peer=bridge_commands.peer_label(PLATFORM_BALE))))
            return

        # Bridge commands
        cmd, arg = split_command(user_text) if user_text.startswith("/") else ("", "")
        if cmd == "start" and arg and bridge_commands.looks_like_payload(arg):   # the "Start" of a bridge deep link
            self.send(chat_id, strip_code_spans(bridge_commands.redeem(PLATFORM_BALE, chat_id, arg)))
            return
        if cmd == "link":
            self.send(chat_id, strip_code_spans(bridge_commands.redeem(PLATFORM_BALE, chat_id, arg)))
            return
        if user_text == "/bridge":
            self.send_bridge_home(chat_id, session)
            return
        if user_text in ("/bridge_on", "/bridge_off"):
            self.send(chat_id, strip_code_spans(bridge_commands.set_mode(PLATFORM_BALE, chat_id, session, user_text == "/bridge_on")))
            return
        if user_text == "/unlink":
            self.send(chat_id, strip_code_spans(bridge_commands.unlink(PLATFORM_BALE, chat_id, session)))
            return

        # Settings commands (Bale matches them exactly, without arguments)
        if user_text in ('/start', '/menu', '/panel'):
            self.send_menu(chat_id, menu.PAGE_MAIN, session)
            return
        if user_text == '/help':
            self.send(chat_id, messages.BALE_HELP_TEXT)
            return
        if user_text == '/clear':
            session.clear_history()
            self.send(chat_id, messages.HISTORY_CLEARED)
            return
        if user_text.startswith('/') and user_text[1:] in messages.BALE_ACTION_REPLIES:
            action = user_text[1:]
            session.apply_action(action)
            self.send(chat_id, messages.BALE_ACTION_REPLIES[action])
            return

        waiting = session.take_pending() if not user_text.startswith("/") else ""
        if waiting:
            self.run_pending(chat_id, from_user_id, waiting, user_text)
            return

        if self.handle_tools(chat_id, user_text, from_user_id):
            return

        # Free text and unknown commands go to the AI. Quiz grading and the commands above are free.
        if not self._within_limit(chat_id, from_user_id, self._chat_is_long(chat_id)):
            return
        self.answer(chat_id, user_text)

    # ------------------------------------------------------------ button menu
    def send_menu(self, chat_id, page_name, session):
        """Send a menu page with its buttons. If Bale refuses the buttons, send the old text list so nobody is left without commands."""
        text, markup = menu.bale_page(page_name, session, self._bridge_state(chat_id, session))
        if not self.send(chat_id, text, reply_markup=markup):
            self.send(chat_id, welcome_text(session))

    @staticmethod
    def _bridge_state(chat_id, session):
        return bridge_commands.state(PLATFORM_BALE, chat_id, session)

    def _remember_shown(self, key, shown):
        self._shown[key] = shown
        self._shown.move_to_end(key)
        while len(self._shown) > 200:
            self._shown.popitem(last=False)

    def show_page(self, chat_id, message_id, page_name, session):
        """Turn the menu message into another page; when Bale cannot edit it, send the page as a new message."""
        text, markup = menu.bale_page(page_name, session, self._bridge_state(chat_id, session))
        shown = (text, json.dumps(markup, sort_keys=True))
        key = (chat_id, message_id)
        if message_id is not None and self._shown.get(key) == shown:
            return   # the same text and buttons are already there (pressing the active option)
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": markup}
        if message_id is not None and self._call("editMessageText", payload):
            self._remember_shown(key, shown)
        else:
            self.send(chat_id, text, reply_markup=markup)

    def _answer_callback(self, callback_id, text=None):
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        self._call("answerCallbackQuery", payload)

    def handle_callback(self, cb):
        """A pressed button: ``cmd:`` model and setting toggles, ``m:`` pages and actions, ``t:`` tools."""
        message = cb.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = (cb.get("from") or {}).get("id", chat_id)
        limits.set_unlimited(admin.is_admin(PLATFORM_BALE, user_id))
        message_id = message.get("message_id")
        data = cb.get("data") or ""
        callback_id = cb.get("id")
        if not chat_id or not data or not callback_id:
            return
        # Same gates as a message: the allow-list, then the ban list; a refused press is dropped silently.
        if not is_authorized_bale(user_id, chat_id) or bans.is_banned(PLATFORM_BALE, user_id):
            self._answer_callback(callback_id)
            return
        stats.touch(PLATFORM_BALE, user_id, chat_id)
        session = self._session(chat_id)
        session.clear_pending()

        if data.startswith(menu.ACTION_PREFIX):
            action = data[len(menu.ACTION_PREFIX):]
            if session.apply_action(action):
                self._answer_callback(callback_id, messages.PANEL_TOASTS.get(action, "انجام شد"))
                self.show_page(chat_id, message_id, menu.action_page(action), session)
            else:
                self._answer_callback(callback_id)
        elif data.startswith(menu.MENU_PREFIX):
            self._menu_press(callback_id, chat_id, message_id, data[len(menu.MENU_PREFIX):], session)
        elif data.startswith(menu.TOOL_PREFIX):
            self._answer_callback(callback_id)
            self._tool_press(chat_id, user_id, data[len(menu.TOOL_PREFIX):], session)
        elif data.startswith(menu.BRIDGE_PREFIX):
            self._bridge_press(callback_id, chat_id, message_id, data[len(menu.BRIDGE_PREFIX):], session)
        else:
            self._answer_callback(callback_id)

    def _menu_press(self, callback_id, chat_id, message_id, target, session):
        if target in menu.PAGES:
            self._answer_callback(callback_id)
            self.show_page(chat_id, message_id, target, session)
        elif target == "help":
            self._answer_callback(callback_id)
            self.send(chat_id, messages.BALE_HELP_TEXT)
        elif target == "clear":
            session.clear_history()
            self._answer_callback(callback_id, menu.HISTORY_CLEARED_TOAST)
        elif target == "cancel":
            self._answer_callback(callback_id, menu.CANCEL_TEXT)
            if message_id is not None:   # best effort: take the cancel button off the prompt
                self._call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})
        else:
            self._answer_callback(callback_id)

    def _tool_press(self, chat_id, user_id, tool, session):
        if tool in menu.PROMPTS and tool not in menu.TELEGRAM_ONLY_TOOLS:
            session.set_pending(tool)
            self.send(chat_id, menu.plain(menu.PROMPTS[tool]), reply_markup=menu.to_bale(menu.cancel_rows()))
        elif tool == "quiz":
            self.handle_tools(chat_id, "/quiz", user_id)
        elif tool == "say_last":
            if session.last_answer.strip():
                self.handle_tools(chat_id, "/say", user_id)
            else:
                self.send(chat_id, menu.NO_LAST_ANSWER)
        elif tool == "reminders":
            self.handle_tools(chat_id, "/reminders", user_id)

    # ------------------------------------------------------------ Telegram <-> Bale bridge
    def send_bridge_home(self, chat_id, session):
        """/bridge: a link code when this chat is not linked yet, else the bridge page."""
        state = self._bridge_state(chat_id, session)
        if state is None:
            self.send(chat_id, bridge.UNAVAILABLE_TEXT)
        elif state.linked:
            self.send_menu(chat_id, menu.PAGE_BRIDGE, session)
        else:
            self.send_link_code(chat_id)

    def send_link_code(self, chat_id):
        text, url = bridge_commands.issue(PLATFORM_BALE, chat_id)
        markup = menu.to_bale(menu.link_rows(url, telegram=False)) if url else None
        self.send(chat_id, strip_code_spans(text), reply_markup=markup)

    def _bridge_press(self, callback_id, chat_id, message_id, action, session):
        if action == "link":
            self._answer_callback(callback_id)
            self.send_link_code(chat_id)
        elif action in ("on", "off"):
            text = bridge_commands.set_mode(PLATFORM_BALE, chat_id, session, action == "on")
            self._answer_callback(callback_id, strip_code_spans(text).split("\n")[0])
            self.show_page(chat_id, message_id, menu.PAGE_BRIDGE, session)
        elif action == "unlink":
            self._answer_callback(callback_id, bridge_commands.unlink(PLATFORM_BALE, chat_id, session).split("\n")[0])
            self.show_page(chat_id, message_id, menu.PAGE_BRIDGE, session)
        else:
            self._answer_callback(callback_id)

    def bridge_item(self, msg, user_text):
        """What the user sent as a bridge ``Item`` (files are downloaded here, after the size check)."""
        if user_text:
            return Item("text", text=user_text)
        location, contact = msg.get("location"), msg.get("contact")
        if location:
            return Item("text", text=f"📍 موقعیت:\nhttps://maps.google.com/?q={location.get('latitude')},{location.get('longitude')}")
        if contact:
            name = " ".join(part for part in (contact.get("first_name"), contact.get("last_name")) if part)
            return Item("text", text=f"👤 {name}\n{contact.get('phone_number', '')}")
        photos = msg.get("photo")
        files = (   # (media dict, bridge kind, default file name, default mime type)
            (bale_largest_photo(photos) if photos else None, "photo", "photo.jpg", "image/jpeg"),
            (msg.get("video"), "video", "video.mp4", "video/mp4"),
            (msg.get("voice"), "voice", "voice.ogg", "audio/ogg"),
            (msg.get("audio"), "audio", "audio.mp3", "audio/mpeg"),
            (msg.get("document"), "document", "file", "application/octet-stream"),
        )
        media, kind, default_name, default_mime = next(((m, k, n, t) for m, k, n, t in files if m), (None, None, None, None))
        if not media or not media.get("file_id"):
            raise BridgeError("این نوع پیام را نمی‌توانم منتقل کنم.")
        bridge.service.check_size(media.get("file_size"))
        try:
            data, file_path = self.download(media["file_id"])
        except Exception as e:
            log.warning("Bridge download failed: %s", short_err(e))
            raise BridgeError("دریافت فایل از بله انجام نشد.") from None
        extension = file_path.rsplit(".", 1)[-1] if "." in file_path.rsplit("/", 1)[-1] else ""
        name = media.get("file_name") or (f"{default_name.rsplit('.', 1)[0]}.{extension}" if extension else default_name)
        return Item(kind, data=data, filename=name, mime=media.get("mime_type") or default_mime, caption=(msg.get("caption") or "").strip())

    def bridge_send(self, chat_id, msg, user_text):
        """Pass one message to the linked Telegram chat and say whether it arrived."""
        try:
            warning = bridge.service.relay(PLATFORM_BALE, chat_id, self.bridge_item(msg, user_text))
        except BridgeError as e:
            self.send(chat_id, f"❌ {e}")
            return
        except Exception as e:
            log.error("Bridge error: %s", short_err(e))
            stats.record_error("bridge", e)
            self.send(chat_id, "❌ انتقال انجام نشد؛ کمی بعد دوباره امتحان کنید.")
            return
        self.send(chat_id, messages.BRIDGE_SENT.format(peer=bridge_commands.peer_label(PLATFORM_BALE)))
        if warning:
            self.send(chat_id, warning)

    def send_bridge(self, chat_id, item):
        """Delivery of something that came from Telegram (called from the Telegram thread). Raises when Bale refuses."""
        if item.kind == "text":
            text = strip_code_spans(item.text) if item.rich else item.text
            for chunk in split_message(text, config.BALE_CHUNK_SIZE):
                if not self._accepted(requests.post(f"{self.base_url}/sendMessage", json={"chat_id": chat_id, "text": chunk}, timeout=10)):
                    raise RuntimeError("Bale refused the message")
            return
        methods = {"photo": ("sendPhoto", "photo"), "video": ("sendVideo", "video"), "voice": ("sendVoice", "voice"),
                   "audio": ("sendAudio", "audio"), "document": ("sendDocument", "document")}
        attempts = [methods[item.kind]] + ([methods["document"]] if item.kind != "document" else [])
        for method, field in attempts:   # a kind Bale will not take is sent once more as a plain file
            data = {"chat_id": chat_id}
            if item.caption:
                data["caption"] = item.caption
            files = {field: (item.filename or "file", item.data, item.mime or "application/octet-stream")}
            if self._accepted(requests.post(f"{self.base_url}/{method}", data=data, files=files, timeout=60)):
                return
        raise RuntimeError("Bale refused the file")

    def bot_username(self):
        resp = requests.get(f"{self.base_url}/getMe", timeout=10)
        resp.raise_for_status()
        return (resp.json().get("result") or {}).get("username")

    def run_pending(self, chat_id, user_id, tool, text):
        """The text a menu button asked for has arrived: run it as the typed command (same limits, same code)."""
        text = text.strip()
        if tool in TOOLS or tool in reminders.COMMANDS or tool == "say":
            self.handle_tools(chat_id, f"/{tool} {text}", user_id)

    # ------------------------------------------------------------ polling
    def poll_once(self):
        """One getUpdates round-trip; a failing update never blocks the ones after it."""
        resp = requests.get(
            f"{self.base_url}/getUpdates",
            params={"offset": self.offset, "timeout": 12},
            timeout=18
        )
        if resp.status_code != 200:
            return
        for update in resp.json().get("result", []):
            self.offset = update["update_id"] + 1
            try:
                if update.get("callback_query"):
                    self.handle_callback(update["callback_query"])
                else:
                    self.handle_message(update.get("message") or {})
            except Exception as e:
                log.error("Bale message error: %s", short_err(e))
                stats.record_error("bale", e)

    def run(self):
        """Long-polling loop (blocking). Network errors are retried forever."""
        try:
            requests.get(f"{self.base_url}/deleteWebhook", timeout=8)  # polling and webhooks are mutually exclusive
        except Exception:
            pass
        log.info("Bale bot background listener started...")

        failing = False
        while True:
            try:
                self.poll_once()
                if failing:
                    log.info("Bale polling recovered")
                    failing = False
                time.sleep(0.5)
            except Exception as e:
                if not failing:  # log once per outage, not every 2 seconds
                    log.warning("Bale polling error: %s", short_err(e))
                    stats.record_error("bale-poll", e)
                    failing = True
                time.sleep(2)
