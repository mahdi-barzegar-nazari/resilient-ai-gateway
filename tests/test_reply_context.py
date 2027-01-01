"""Replying to a message: its text, photo, file or voice goes along with the question (both bots)."""
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from bot import bale_handler as bh
from bot import telegram_handler as th
from core import pipeline, reply_context
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM, sessions
from services import ai_router, clients
from utils import limits

from tests.helpers import BaseTestCase, patch_bot, tg_message


class PromptTests(BaseTestCase):
    def test_quote_is_wrapped_as_data_before_the_question(self):
        prompt = reply_context.quoted_prompt("QUOTED", "QUESTION")
        self.assertIn(reply_context.QUOTE_RULE, prompt)
        self.assertLess(prompt.index("QUOTED"), prompt.index("QUESTION"))

    def test_long_quote_is_clipped_except_for_an_admin(self):
        with mock.patch.object(config, "REPLY_MAX_CHARS", 10):
            self.assertNotIn("x" * 11, reply_context.quoted_prompt("x" * 50, "q"))
            limits.set_unlimited(True)
            self.assertIn("x" * 50, reply_context.quoted_prompt("x" * 50, "q"))

    def test_links_are_borrowed_only_from_a_message_that_is_mostly_a_link(self):
        self.assertEqual(reply_context.quoted_links("خلاصه کن", "ببین https://a.example/x"), "https://a.example/x")
        self.assertEqual(reply_context.quoted_links("خلاصه کن", "متن " * 100 + "https://a.example/x"), "")
        self.assertEqual(reply_context.quoted_links("https://b.example", "https://a.example"), "")
        self.assertEqual(reply_context.quoted_links("خلاصه کن", None), "")


class PipelineTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.session = sessions.get(PLATFORM_TELEGRAM, 1)
        self.session.memory_on = True

    def test_quote_goes_to_the_router_and_a_short_note_to_memory(self):
        with mock.patch.object(pipeline, "process_ai_query", return_value=("ANS", "")) as ask:
            pipeline.run_chat(self.session, "یعنی چه؟", quoted="متن " * 200)
        self.assertEqual(ask.call_args.kwargs["quoted"], "متن " * 200)
        stored = self.session.history[-2]["content"]
        self.assertTrue(stored.startswith("[در پاسخ به: متن"))
        self.assertTrue(stored.endswith("یعنی چه؟"))
        self.assertLess(len(stored), 300)

    def test_reply_to_a_link_summarises_that_link(self):
        with mock.patch.object(pipeline, "prepare_link_prompt", return_value=("PAGE PROMPT", "[لینک] m", None)) as link, \
                mock.patch.object(pipeline, "process_ai_query", return_value=("ANS", "")) as ask:
            pipeline.run_chat(self.session, "خلاصه کن", quoted="https://a.example/x")
        self.assertIn("https://a.example/x", link.call_args.args[0])
        self.assertEqual(ask.call_args.args[0], "PAGE PROMPT")
        self.assertNotIn("quoted", ask.call_args.kwargs)

    def test_quote_is_kept_when_the_link_could_not_be_used(self):
        with mock.patch.object(pipeline, "prepare_link_prompt", return_value=(None, None, None)), \
                mock.patch.object(pipeline, "process_ai_query", return_value=("ANS", "")) as ask:
            pipeline.run_chat(self.session, "این چیه؟", quoted="https://a.example/x")
        self.assertEqual(ask.call_args.args[0], "این چیه؟")
        self.assertEqual(ask.call_args.kwargs["quoted"], "https://a.example/x")


class RouterTests(BaseTestCase):
    def ask(self, **kwargs):
        with mock.patch.object(ai_router, "with_web_context", side_effect=lambda text, *a, **k: text) as web, \
                mock.patch.object(ai_router, "call_groq", return_value="ANS") as groq, \
                mock.patch.object(ai_router, "call_gemini", return_value="ANS") as gemini, \
                mock.patch.object(clients, "groq_client", object()), mock.patch.object(clients, "gemini_client", object()):
            ai_router.process_ai_query("الان چنده؟", model_name=config.MODEL_FAST, **kwargs)
        return web, groq, gemini

    def test_the_planner_sees_the_quote_as_an_earlier_message_and_the_model_gets_it_wrapped(self):
        web, groq, _ = self.ask(quoted="قیمت دلار")
        self.assertEqual(web.call_args.args[0], "الان چنده؟")   # the quote itself never starts a search
        self.assertEqual(web.call_args.kwargs["history"], [{"role": "user", "content": "قیمت دلار"}])
        self.assertEqual(groq.call_args.args[0], reply_context.quoted_prompt("قیمت دلار", "الان چنده؟"))
        self.assertEqual(groq.call_args.args[3], [])   # not added to the model's history

    def test_images_get_the_quote_too(self):
        _, _, gemini = self.ask(quoted="کپشن", image={"data": b"x", "mime": "image/png"})
        self.assertIn("کپشن", gemini.call_args.args[0])


TG_EMPTY = dict(text=None, caption=None, photo=None, document=None, voice=None, audio=None, video=None, video_note=None, animation=None)


def tg_replied(**fields):
    return SimpleNamespace(**{**TG_EMPTY, **fields})


class TelegramReplyTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        self.rec = patch_bot(self, self.app, get_file=SimpleNamespace(file_path="photos/a.png"), download_file=b"DATA")
        p = mock.patch.object(th, "run_chat", return_value="ANS")
        self.run_chat = p.start()
        self.addCleanup(p.stop)

    def send(self, replied, text="این چیه؟", user=111):
        self.app.on_text(tg_message(user=user, text=text, reply_to_message=replied))

    def test_reply_to_text(self):
        self.send(tg_replied(text="متن اصلی"))
        self.assertEqual(self.run_chat.call_args.args[1], "این چیه؟")
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "متن اصلی")

    def test_reply_to_photo_reads_it_with_the_question(self):
        self.send(tg_replied(photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="big")], caption="کپشن قدیمی"))
        self.assertEqual(self.rec.of("get_file")[0][1], ("big",))
        kwargs = self.run_chat.call_args.kwargs
        self.assertEqual(self.run_chat.call_args.args[1], "این چیه؟")
        self.assertEqual(kwargs["image"]["mime"], "image/png")
        self.assertEqual(kwargs["quoted"], "کپشن قدیمی")

    def test_reply_to_pdf_and_text_file(self):
        self.send(tg_replied(document=SimpleNamespace(file_name="a.pdf", mime_type="application/pdf", file_size=10, file_id="F")))
        self.assertEqual(self.run_chat.call_args.kwargs["image"]["mime"], "application/pdf")
        self.send(tg_replied(document=SimpleNamespace(file_name="a.py", mime_type="text/x-python", file_size=4, file_id="F")))
        self.assertIn("این چیه؟", self.run_chat.call_args.args[1])
        self.assertIn("DATA", self.run_chat.call_args.args[1])
        self.assertTrue(self.run_chat.call_args.kwargs["is_file"])

    def test_reply_to_voice_uses_its_transcript(self):
        with mock.patch.object(th, "transcribe_audio", return_value="حرف‌های ویس"):
            self.send(tg_replied(voice=SimpleNamespace(duration=3, file_id="V")))
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "حرف‌های ویس")

    def test_reply_to_a_too_long_voice_is_refused(self):
        self.send(tg_replied(voice=SimpleNamespace(duration=config.MAX_AUDIO_SECONDS + 1, file_id="V")))
        self.run_chat.assert_not_called()

    def test_reply_to_a_video_without_caption_says_it_cannot_be_read(self):
        gif = SimpleNamespace(file_name="a.mp4", mime_type="video/mp4", file_size=10, file_id="F")
        self.send(tg_replied(animation=object(), document=gif))
        self.run_chat.assert_not_called()
        self.assertEqual(self.rec.texts("reply_to"), [reply_context.UNREADABLE_TEXT])

    def test_reply_to_a_video_with_caption_uses_the_caption(self):
        self.send(tg_replied(video=object(), caption="فیلم کلاس"))
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "فیلم کلاس")

    def test_reply_to_something_without_content_is_a_normal_question(self):
        self.send(tg_replied())   # sticker, forum topic header ...
        self.assertNotIn("quoted", self.run_chat.call_args.kwargs)

    def test_one_reply_counts_once_and_nothing_is_downloaded_over_the_limit(self):
        photo = tg_replied(photo=[SimpleNamespace(file_id="big")])
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            self.send(photo)
            self.send(photo)
        self.assertEqual(self.run_chat.call_count, 1)
        self.assertEqual(len(self.rec.of("get_file")), 1)

    def test_unauthorized_reply_is_ignored(self):
        with mock.patch.object(config, "ALLOWED_USERS", [111]):
            self.send(tg_replied(photo=[SimpleNamespace(file_id="big")]), user=999)
        self.assertEqual(self.rec.of("get_file"), [])


class BaleReplyTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.sent = []
        for name, value in (("send", lambda chat_id, text, reply_markup=None: self.sent.append(text) or True),
                            ("download", mock.Mock(return_value=(b"DATA", "photos/a.png")))):
            p = mock.patch.object(self.app, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(bh, "run_chat", return_value="ANS")
        self.run_chat = p.start()
        self.addCleanup(p.stop)

    def send(self, replied, text="این چیه؟"):
        self.app.handle_message({"chat": {"id": 60}, "from": {"id": 111}, "text": text, "reply_to_message": replied})

    def test_reply_to_text(self):
        self.send({"text": "متن اصلی"})
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "متن اصلی")

    def test_reply_to_photo_and_document(self):
        self.send({"photo": [{"file_id": "p"}], "caption": "کپشن"})
        self.assertEqual(self.run_chat.call_args.kwargs["image"]["mime"], "image/png")
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "کپشن")
        self.send({"document": {"file_id": "d", "file_name": "a.txt"}})
        self.assertIn("DATA", self.run_chat.call_args.args[1])

    def test_reply_to_voice(self):
        with mock.patch.object(bh, "transcribe_audio", return_value="حرف‌های ویس"):
            self.send({"voice": {"file_id": "v", "duration": 3000}})
        self.assertEqual(self.run_chat.call_args.kwargs["quoted"], "حرف‌های ویس")

    def test_reply_to_video(self):
        self.send({"video": {"file_id": "v"}})
        self.run_chat.assert_not_called()
        self.assertEqual(self.sent, [reply_context.UNREADABLE_TEXT])

    def test_commands_sent_as_a_reply_stay_commands(self):
        self.send({"text": "متن"}, text="/clear")
        self.run_chat.assert_not_called()
        self.assertEqual(sessions.get(PLATFORM_BALE, 60).history, [])


if __name__ == "__main__":
    unittest.main()
