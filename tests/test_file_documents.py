"""Text, code, .docx and .zip documents through the Telegram and Bale adapters and the chat pipeline."""
from types import SimpleNamespace
from unittest import mock

import config
from core import pipeline
from core.session import Session
from services import clients, file_service
from services.media_service import UNSUPPORTED_FILE_TEXT
from tests.helpers import tg_message
from tests.test_bale_handler import BaleTestCase, message
from tests.test_file_service import make_docx, make_zip
from tests.test_telegram_handler import TelegramTestCase


class TelegramFileTests(TelegramTestCase):
    def send(self, data, name="notes.txt", mime="text/plain", size=100, caption=None):
        msg = tg_message(
            text=None, caption=caption,
            document=SimpleNamespace(file_name=name, mime_type=mime, file_size=size, file_id="F1"),
        )
        with mock.patch.object(self.app.bot, "download_file", return_value=data), mock.patch.object(self.app, "answer") as answer:
            self.app.on_document(msg)
        return answer

    def test_text_file_becomes_a_fenced_prompt_and_skips_links_and_web(self):
        answer = self.send("def f():\n    return 1\n".encode(), name="m.py", caption="باگ دارد؟")
        args, kwargs = answer.call_args
        self.assertIn("باگ دارد؟", args[1])
        self.assertIn("def f():", args[1])
        self.assertTrue(kwargs["is_file"])
        self.assertNotIn("image", kwargs)
        self.assertEqual(kwargs["memory_text"], "[فایل: m.py] باگ دارد؟")

    def test_docx_and_zip_are_read(self):
        docx = self.send(make_docx(["پاراگراف اول"]), name="r.docx", mime=file_service.DOCX_MIME)
        self.assertIn("پاراگراف اول", docx.call_args.args[1])
        archive = self.send(make_zip({"a.py": "x = 1"}), name="src.zip", mime="application/zip")
        self.assertIn("### a.py\nx = 1", archive.call_args.args[1])

    def test_text_files_need_no_gemini_key(self):
        with mock.patch.object(clients, "gemini_client", None):
            answer = self.send(b"hello")
        answer.assert_called_once()

    def test_unsupported_type_is_refused_without_downloading(self):
        answer = self.send(b"MZ", name="a.exe", mime="application/octet-stream")
        answer.assert_not_called()
        self.assertEqual(self.replies(), [UNSUPPORTED_FILE_TEXT])

    def test_oversize_file_is_refused_before_and_after_download(self):
        self.assertEqual(self.send(b"x", size=config.MAX_FILE_BYTES + 1).call_count, 0)
        self.assertEqual(self.send(b"x" * (config.MAX_FILE_BYTES + 1), size=10).call_count, 0)
        self.assertEqual(self.replies(), [file_service.too_big_text()] * 2)

    def test_a_pdf_still_uses_its_own_limit(self):
        # a file larger than MAX_FILE_BYTES but below MAX_PDF_BYTES is fine as a PDF
        answer = self.send(b"%PDF-1.4", name="a.pdf", mime="application/pdf", size=config.MAX_FILE_BYTES + 1)
        self.assertEqual(answer.call_args.kwargs["image"]["mime"], "application/pdf")
        self.assertNotIn("is_file", answer.call_args.kwargs)

    def test_unreadable_file_gets_the_reason_not_a_crash(self):
        answer = self.send(b"\x00\x01\x02binary", name="x.txt")
        answer.assert_not_called()
        self.assertIn("متنی نیست", self.replies()[0])

    def test_broken_zip_gets_the_reason(self):
        answer = self.send(b"PK\x03\x04junk", name="x.zip", mime="application/zip")
        answer.assert_not_called()
        self.assertIn("خراب", self.replies()[0])

    def test_answer_passes_is_file_to_the_pipeline_only_when_set(self):
        message_obj = tg_message(text="hi")
        with mock.patch.object(self.app_module(), "run_chat", return_value="ok") as run:
            self.app.answer(message_obj, "q")
            self.app.answer(message_obj, "q", is_file=True)
        self.assertNotIn("is_file", run.call_args_list[0].kwargs)
        self.assertTrue(run.call_args_list[1].kwargs["is_file"])

    @staticmethod
    def app_module():
        from bot import telegram_handler
        return telegram_handler


class BaleFileTests(BaleTestCase):
    def send(self, data, name="notes.txt", mime="text/plain", size=100, caption=None):
        doc = {"file_id": "D", "file_name": name, "mime_type": mime, "file_size": size}
        with mock.patch.object(self.app, "download", return_value=(data, "f")) as download, \
                mock.patch.object(self.app, "answer") as answer:
            self.app.handle_message(message(caption=caption, document=doc))
        return answer, download

    def test_text_file_becomes_a_fenced_prompt(self):
        answer, _ = self.send("x = 1".encode(), name="a.py", caption="توضیح بده")
        args, kwargs = answer.call_args
        self.assertEqual(args[0], 60)
        self.assertIn("توضیح بده", args[1])
        self.assertIn("x = 1", args[1])
        self.assertTrue(kwargs["is_file"])
        self.assertEqual(kwargs["memory_text"], "[فایل: a.py] توضیح بده")

    def test_zip_and_docx(self):
        answer, _ = self.send(make_zip({"n.md": "# سلام"}), name="p.zip", mime="application/zip")
        self.assertIn("### n.md", answer.call_args.args[1])
        answer, _ = self.send(make_docx(["متن"]), name="p.docx")
        self.assertIn("متن", answer.call_args.args[1])

    def test_unsupported_and_oversize(self):
        answer, download = self.send(b"MZ", name="a.exe", mime="application/octet-stream")
        download.assert_not_called()
        answer.assert_not_called()
        answer, download = self.send(b"x", size=config.MAX_FILE_BYTES + 1)
        download.assert_not_called()
        self.assertEqual(self.texts(), [UNSUPPORTED_FILE_TEXT, file_service.too_big_text()])

    def test_unreadable_file_gets_the_reason(self):
        answer, _ = self.send(b"\x00\x01binary", name="x.txt")
        answer.assert_not_called()
        self.assertIn("متنی نیست", self.texts()[0])

    def test_pdf_flow_is_unchanged(self):
        answer, _ = self.send(b"%PDF-1.4", name="a.pdf", mime="application/pdf")
        self.assertEqual(answer.call_args.kwargs["image"]["mime"], "application/pdf")
        self.assertNotIn("is_file", answer.call_args.kwargs)

    def test_answer_passes_is_file_to_the_pipeline_only_when_set(self):
        from bot import bale_handler
        with mock.patch.object(bale_handler, "run_chat", return_value="ok") as run:
            self.app.answer(60, "q")
            self.app.answer(60, "q", is_file=True)
        self.assertNotIn("is_file", run.call_args_list[0].kwargs)
        self.assertTrue(run.call_args_list[1].kwargs["is_file"])


class PipelineFileTests(TelegramTestCase):
    def test_a_file_never_triggers_link_fetching_or_web_search(self):
        calls = {}

        def fake_process(text, **kwargs):
            calls.update(kwargs)
            return "ANSWER", ""

        text = "read https://example.com/x and tell me"
        with mock.patch.object(pipeline, "prepare_link_prompt", side_effect=AssertionError("links fetched")), \
                mock.patch.object(pipeline, "process_ai_query", fake_process):
            out = pipeline.run_chat(Session(), text, is_file=True)
        self.assertEqual(out, "ANSWER")
        self.assertFalse(calls["use_web"])

    def test_plain_chat_still_searches_and_fetches_links(self):
        calls = {}

        def fake_process(text, **kwargs):
            calls.update(kwargs)
            return "ANSWER", ""

        with mock.patch.object(pipeline, "prepare_link_prompt", return_value=(None, None, None)) as links, \
                mock.patch.object(pipeline, "process_ai_query", fake_process):
            pipeline.run_chat(Session(), "hi")
        links.assert_called_once()
        self.assertTrue(calls["use_web"])
