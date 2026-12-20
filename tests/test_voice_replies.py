"""/voice_on: every chat answer is followed by a voice message; the text answer never depends on it."""
from unittest import mock

from core import pipeline
from core.errors import ToolError
from core.session import Session
from services import clients, tts_service
from services.tts_service import Voice
from tests.helpers import tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase

VOICE = Voice(b"OggS-data", "audio/ogg", "say.ogg", "voice", False)


def session(**kwargs):
    s = Session(voice_replies=True, **kwargs)
    s.last_answer = "پاسخ"
    return s


class ReplyVoiceTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(clients, "gemini_audio", mock.Mock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_off_by_default(self):
        self.assertFalse(Session().voice_replies)
        s = Session()
        s.last_answer = "پاسخ"
        with mock.patch.object(tts_service, "make_voice") as make:
            self.assertIsNone(tts_service.reply_voice(s, "پاسخ"))
        make.assert_not_called()

    def test_the_answer_is_spoken_without_sources_or_tag(self):
        with mock.patch.object(tts_service, "make_voice", return_value=VOICE) as make:
            out = tts_service.reply_voice(session(), "پاسخ\n\nمنابع: http://a\n\n🧠 Gemini")
        self.assertIs(out, VOICE)
        make.assert_called_once_with("پاسخ")

    def test_an_error_text_is_not_spoken(self):
        # run_chat did not set last_answer for this reply, so it is an older answer that no longer matches
        with mock.patch.object(tts_service, "make_voice") as make:
            self.assertIsNone(tts_service.reply_voice(session(), "خطا در پردازش: boom"))
        make.assert_not_called()

    def test_exam_mode_and_missing_key_are_skipped(self):
        with mock.patch.object(tts_service, "make_voice") as make:
            self.assertIsNone(tts_service.reply_voice(session(exam_mode=True), "پاسخ"))
            with mock.patch.object(clients, "gemini_audio", None):
                self.assertIsNone(tts_service.reply_voice(session(), "پاسخ"))
        make.assert_not_called()

    def test_failures_never_raise(self):
        for error in (ToolError("نشد"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__), mock.patch.object(tts_service, "make_voice", side_effect=error):
                self.assertIsNone(tts_service.reply_voice(session(), "پاسخ"))

    def test_real_pipeline_answer_is_the_one_that_is_spoken(self):
        s = Session(voice_replies=True)
        with mock.patch.object(pipeline, "process_ai_query", return_value=("جواب", "")), \
                mock.patch.object(tts_service, "make_voice", return_value=VOICE) as make:
            reply = pipeline.run_chat(s, "سوال")
            self.assertIs(tts_service.reply_voice(s, reply), VOICE)
        make.assert_called_once_with("جواب")


class TelegramVoiceReplyTests(TelegramTestCase):
    def answer(self, voice_on=True, voice=VOICE):
        self.session().voice_replies = voice_on
        with mock.patch("bot.telegram_handler.run_chat", return_value="متن پاسخ"), \
                mock.patch.object(tts_service, "reply_voice", return_value=voice) as reply_voice:
            self.app.answer(tg_message(text="سلام"), "سلام")
        return reply_voice

    def test_text_then_voice(self):
        self.answer()
        self.assertEqual(self.replies(), ["متن پاسخ"])
        self.assertEqual(len(self.rec.of("send_voice")), 1)
        self.assertIn("record_voice", [c[1][1] for c in self.rec.of("send_chat_action")])

    def test_nothing_extra_when_off(self):
        reply_voice = self.answer(voice_on=False)
        reply_voice.assert_not_called()
        self.assertEqual(self.rec.of("send_voice"), [])
        self.assertNotIn("record_voice", [c[1][1] for c in self.rec.of("send_chat_action")])

    def test_no_voice_means_text_only(self):
        self.answer(voice=None)
        self.assertEqual(self.replies(), ["متن پاسخ"])
        self.assertEqual(self.rec.of("send_voice") + self.rec.of("send_document"), [])

    def test_an_upload_error_leaves_the_text_answer_alone(self):
        with mock.patch.object(self.app, "_send_voice", side_effect=RuntimeError("down")):
            self.answer()
        self.assertEqual(self.replies(), ["متن پاسخ"])


class BaleVoiceReplyTests(BaleTestCase):
    def answer(self, voice_on=True, voice=VOICE):
        self.session().voice_replies = voice_on
        with mock.patch("bot.bale_handler.run_chat", return_value="متن پاسخ"), \
                mock.patch.object(tts_service, "reply_voice", return_value=voice), \
                mock.patch.object(self.app, "send_voice") as send_voice:
            self.app.answer(60, "سلام")
        return send_voice

    def test_text_then_voice(self):
        send_voice = self.answer()
        self.assertEqual(self.texts(), ["متن پاسخ"])
        send_voice.assert_called_once_with(60, VOICE)

    def test_nothing_extra_when_off_or_without_a_voice(self):
        self.answer(voice_on=False).assert_not_called()
        self.answer(voice=None).assert_not_called()
        self.assertEqual(self.texts(), ["متن پاسخ", "متن پاسخ"])
