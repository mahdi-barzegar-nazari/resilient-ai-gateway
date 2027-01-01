"""``/pdf``: Persian comes out joined and in the right order, and only an admin gets a file."""
import io
from types import SimpleNamespace
from unittest import mock

from PIL import Image

import config
from bot import bale_handler as bh
from bot import telegram_handler as th
from core import download, pdf
from core.session import PLATFORM_TELEGRAM
from services import fetch_service, pdf_service
from tests.helpers import BaseTestCase, patch_bot, tg_call, tg_message
from utils import rtl

ADMIN, OTHER = 111, 222


def drawn(text, base=None):
    """A paragraph as it lands on the page, left to right."""
    shaped, levels, level = rtl.prepare(text)
    return rtl.visual(shaped, levels, level if base is None else base)


def picture(size=(40, 20), mode="RGB", kind="PNG", **options):
    buffer = io.BytesIO()
    Image.new(mode, size).save(buffer, kind, **options)
    return buffer.getvalue()


def pages(data):
    return data.count(b"/Type /Page\n")


class PersianLayoutTests(BaseTestCase):
    def test_letters_take_the_form_their_neighbours_ask_for(self):
        self.assertEqual(rtl.shape("سلام"), "\ufeb3\ufefc\ufee1")          # seen initial, lam-alef final, meem isolated
        self.assertEqual(rtl.shape("لا"), "\ufefb")
        self.assertEqual(rtl.shape("گچ"), "\ufb94\ufb7b")                  # Persian letters too
        self.assertEqual(rtl.shape("می\u200cروم"), "\ufee3\ufbfd\u200c\ufead\ufeed\ufee1")   # a half space cuts the join
        self.assertEqual(rtl.shape("بَب"), "\ufe91\u064e\ufe90")            # a vowel mark does not

    def test_a_form_the_font_lacks_leaves_the_plain_letter(self):
        self.assertEqual(rtl.shape("بب", lambda char: False), "بب")

    def test_right_to_left_order_with_numbers_latin_and_brackets(self):
        hebrew = {"אב 12 גד": "דג 12 בא", "אב (cd) ה": "ה (cd) בא", "hello אב, גד world": "hello דג ,בא world", "א 3.5% ב": "ב 3.5% א"}
        for logical, visual in hebrew.items():                              # Hebrew needs no joining: order alone
            self.assertEqual(drawn(logical), visual, logical)
        self.assertEqual(drawn("plain (text) 12."), "plain (text) 12.")

    def test_a_persian_paragraph_may_start_with_an_english_word(self):
        self.assertEqual(rtl.paragraph_level("Python یک زبان است"), 1)
        self.assertEqual(rtl.paragraph_level("The word سلام means hello"), 0)
        self.assertEqual(rtl.paragraph_level("123", default=1), 1)


class PdfServiceTests(BaseTestCase):
    def lines(self, text):
        with mock.patch.object(pdf_service, "_draw") as draw:
            data = pdf_service.text_to_pdf(text)
        return data, [(call.args[1], call.args[2], call.args[3]) for call in draw.call_args_list]

    def test_persian_lines_end_at_the_right_margin_and_english_ones_start_at_the_left(self):
        _, lines = self.lines("سلام دنیا\n\nhello world")
        (x_fa, y_fa, _), (x_en, y_en, english) = lines
        self.assertEqual((x_en, english), (pdf_service.MARGIN, "hello world"))
        self.assertGreater(x_fa, 400)
        self.assertGreater(y_fa, y_en)

    def test_long_text_is_wrapped_and_paged_without_losing_words(self):
        words = [f"w{n}" for n in range(2000)]
        data, lines = self.lines(" ".join(words) + "\n" + "x" * 500)
        self.assertEqual("".join(line for _, _, line in lines).replace(" ", ""), "".join(words) + "x" * 500)
        self.assertGreater(pages(data), 1)
        width = 595.3 - 2 * pdf_service.MARGIN
        self.assertTrue(all(pdf_service._width(line) <= width for _, _, line in lines))

    def test_a_real_file_is_made_and_what_the_font_lacks_does_not_break_it(self):
        self.assertTrue(pdf_service.text_to_pdf("مُعلِّم، 中文 \U0001f9ea \x01 ۀ").startswith(b"%PDF"))
        _, [(_, _, line)] = self.lines("a中b\U0001f9eac")
        self.assertEqual(line, "a□bc")

    def test_nothing_to_write_is_an_error(self):
        for text in ("", "  \n ", "\U0001f9ea"):
            with self.assertRaises(pdf_service.PdfError):
                pdf_service.text_to_pdf(text)

    def test_pictures_become_one_page(self):
        for data in (picture(), picture(mode="RGBA"), picture(mode="P", kind="GIF"), picture(kind="JPEG")):
            made = pdf_service.image_to_pdf(data)
            self.assertTrue(made.startswith(b"%PDF"))
            self.assertEqual(pages(made), 1)

    def test_photos_are_copied_into_the_file_without_being_unpacked_again(self):
        # unpacking them all kept about 950 MB for 30 photos, more than the server has
        with mock.patch.object(pdf_service.ImageReader, "getRGBData", side_effect=AssertionError("unpacked")):
            made = pdf_service.images_to_pdf([lambda n=n: picture((40, 20 + n), kind="JPEG") for n in range(3)])
        self.assertEqual((pages(made), made.count(b"/DCTDecode")), (3, 3))

    def test_a_picture_is_turned_the_way_the_phone_held_it(self):
        exif = Image.Exif()
        exif[274] = 6
        self.assertEqual(pdf_service._load(picture(kind="JPEG", exif=exif)).size, (20, 40))

    def test_broken_and_enormous_pictures_are_refused(self):
        with self.assertRaises(pdf_service.PdfError):
            pdf_service.image_to_pdf(b"not a picture")
        with mock.patch.object(pdf_service, "MAX_PIXELS", 100), self.assertRaisesRegex(pdf_service.PdfError, pdf_service.BIG_IMAGE):
            pdf_service.image_to_pdf(picture())


class CommandCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        pdf._collecting.clear()
        for name in ("ADMIN_TELEGRAM_IDS", "ADMIN_BALE_IDS"):
            patcher = mock.patch.object(config, name, frozenset({ADMIN}))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.said, self.items = [], []
        self.out = download.Out(self.items.append, self.said.append, lambda text, rows: self.said.append(text))
        page = mock.patch.object(fetch_service, "fetch")
        self.fetch = page.start()
        self.addCleanup(page.stop)

    def run_pdf(self, arg="", replied="", attached=None, user=ADMIN, chat_type="private", last=""):
        pdf.run_command(PLATFORM_TELEGRAM, 1, user, chat_type, arg, replied, attached, self.out, last)

    def attached(self, name, data, mime=None, size=None, order=0):
        return pdf.Attached(name, mime, len(data) if size is None else size, mock.Mock(return_value=data), order)


class CommandTests(CommandCase):

    def test_typed_or_replied_text_becomes_a_pdf(self):
        self.run_pdf("سلام https://example.com را ببین")
        self.run_pdf(replied="متن پیام")
        self.assertEqual([item.filename for item in self.items], ["text.pdf"] * 2)
        self.assertEqual({item.mime for item in self.items}, {"application/pdf"})
        self.fetch.assert_not_called()

    def test_a_lone_link_means_the_page(self):
        self.fetch.return_value = fetch_service.Fetched("متن صفحه".encode(), "title.txt", "text/plain", True)
        self.run_pdf(replied="https://example.com/a")
        [item] = self.items
        self.assertEqual((item.filename, item.data[:4]), ("title.pdf", b"%PDF"))
        self.assertIn("example.com", item.caption)

    def test_a_link_to_a_pdf_is_passed_on_and_a_page_without_text_is_refused(self):
        self.fetch.return_value = fetch_service.Fetched(b"%PDF-own", "a.pdf", "application/pdf", False)
        self.run_pdf("https://example.com/a.pdf")
        self.assertEqual(self.items[0].data, b"%PDF-own")
        self.fetch.return_value = fetch_service.Fetched(b"<html></html>", "x.html", "text/html", False)
        self.run_pdf("https://example.com/app")
        self.assertEqual((self.said[-1], len(self.items)), (pdf.NO_PAGE_TEXT, 1))

    def test_pictures_text_files_and_docx_files(self):
        self.run_pdf(attached=self.attached("shot.PNG", picture()), arg="ignored")
        self.run_pdf(attached=self.attached("notes.md", "یادداشت".encode()))
        with mock.patch.object(pdf.file_service, "docx_text", return_value="متن ورد"):
            self.run_pdf(attached=self.attached("cv.docx", b"PK"))
        self.assertEqual([item.filename for item in self.items], ["shot.pdf", "notes.pdf", "cv.pdf"])
        self.assertIn(pdf.TEXT_ONLY, self.items[-1].caption)

    def test_files_that_cannot_be_converted_say_why(self):
        for name, data, reply in (("a.pdf", b"%PDF", pdf.ALREADY), ("a.zip", b"PK", pdf.UNSUPPORTED),
                                  ("a.exe", b"MZ", pdf.UNSUPPORTED), ("a.png", b"junk", f"⚠️ {pdf_service.BAD_IMAGE}")):
            self.run_pdf(attached=self.attached(name, data))
            self.assertEqual(self.said[-1], reply, name)
        self.assertEqual(self.items, [])

    def test_a_file_over_the_limit_is_not_even_downloaded(self):
        big = self.attached("a.txt", b"x", size=config.GET_MAX_BYTES + 1)
        self.run_pdf(attached=big)
        big.load.assert_not_called()
        self.assertEqual(self.items, [])

    def test_others_and_groups_get_nothing_at_all(self):
        file = self.attached("a.txt", b"x")
        for user, chat_type in ((OTHER, "private"), (ADMIN, "group"), (ADMIN, None)):
            self.run_pdf("متن", attached=file, user=user, chat_type=chat_type)
            self.assertFalse(pdf.claims(PLATFORM_TELEGRAM, 1, user, chat_type, "/pdf", file))
        self.assertEqual((self.said, self.items), ([], []))
        file.load.assert_not_called()

    def test_usage_failures_and_one_job_at_a_time(self):
        self.run_pdf()
        self.assertEqual(self.said, [pdf.USAGE])
        self.fetch.side_effect = RuntimeError("https://secret")
        with self.assertLogs(pdf.log, "WARNING") as logs:
            self.run_pdf("https://example.com/")
        self.assertEqual(self.said[-1], pdf.FAILED)
        self.assertNotIn("secret", logs.output[0])
        with download.busy:
            self.run_pdf("متن")
        self.assertEqual(self.said[-1], download.BUSY)
        self.run_pdf("متن")
        self.assertEqual(len(self.items), 1)

    def test_telegram_takes_a_command_a_reply_and_a_captioned_photo(self):
        app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        rec = patch_bot(self, app, get_file=SimpleNamespace(file_path="photos/p.jpg"))
        shot = [SimpleNamespace(file_id="p", file_size=10)]
        with mock.patch.object(app.bot, "download_file", return_value=picture()), mock.patch.object(app, "answer") as model:
            app.on_pdf(tg_message(text="/pdf سلام\nخط دوم", user=ADMIN))
            app.on_pdf(tg_message(text="/pdf", user=ADMIN, reply_to_message=tg_message(text=None, photo=shot, caption=None)))
            app.on_photo(tg_message(text=None, user=ADMIN, photo=shot, caption="/pdf"))
        self.assertEqual(len(rec.of("send_document")), 3)
        model.assert_not_called()
        self.assertIn("pdf", [c for h in app.bot.message_handlers for c in (h["filters"].get("commands") or [])])

    def test_bale_takes_a_command_and_a_captioned_file_and_never_asks_the_model(self):
        app = bh.BaleApp(config.BALE_BOT_TOKEN)
        chat = {"id": 60, "type": "private"}
        with mock.patch.object(app, "send_bridge") as deliver, mock.patch.object(app, "send"), \
                mock.patch.object(app, "download", return_value=("متن".encode(), "a")), mock.patch.object(app, "answer") as model:
            app.handle_message({"chat": chat, "from": {"id": ADMIN}, "text": "/pdf سلام"})
            app.handle_message({"chat": chat, "from": {"id": ADMIN}, "caption": "/pdf",
                                "document": {"file_id": "d", "file_name": "n.txt", "file_size": 6}})
            app.handle_message({"chat": chat, "from": {"id": ADMIN}, "text": "/pdf",
                                "reply_to_message": {"text": "پیام قبلی"}})
            app.handle_message({"chat": chat, "from": {"id": OTHER}, "text": "/pdf سلام"})
        self.assertEqual([call.args[1].filename for call in deliver.call_args_list], ["text.pdf", "n.pdf", "text.pdf"])
        model.assert_not_called()


class CollectTests(CommandCase):
    def photo(self, order=0, size=(40, 20), data=None):
        return self.attached("photo.jpg", picture(size) if data is None else data, "image/jpeg", order=order)

    def claims(self, attached, caption="", chat_id=1):
        return pdf.claims(PLATFORM_TELEGRAM, chat_id, ADMIN, "private", caption, attached)

    def press(self, action, user=ADMIN):
        pdf.press(PLATFORM_TELEGRAM, 1, user, pdf.PREFIX + action, self.out)

    def test_pictures_become_pages_in_the_order_they_were_sent(self):
        self.assertFalse(self.claims(self.photo()))
        self.run_pdf("start")
        self.assertTrue(self.claims(self.photo()))
        self.assertFalse(self.claims(self.photo(), chat_id=2))
        self.assertFalse(self.claims(self.photo(), caption="/send"))
        self.assertFalse(self.claims(self.attached("a.txt", b"x")))
        calls = mock.Mock()
        second, first = self.photo(order=2), self.photo(order=1)
        calls.attach_mock(second.load, "second")
        calls.attach_mock(first.load, "first")
        for photo in (second, first):
            self.run_pdf(attached=photo)
        self.assertEqual((first.load.call_count, self.said[-1]), (0, pdf.ADDED.format(number=2)))
        self.press(pdf.DONE)
        [item] = self.items
        self.assertEqual((item.filename, pages(item.data)), ("photos.pdf", 2))
        self.assertEqual([call[0] for call in calls.mock_calls], ["first", "second"])
        self.assertFalse(self.claims(self.photo()))

    def test_done_and_cancel_typed_or_pressed(self):
        self.run_pdf("done")
        self.run_pdf("cancel")
        self.assertEqual(self.said, [pdf.NOT_COLLECTING] * 2)
        self.run_pdf("Start", attached=self.photo())
        self.run_pdf("start")                                   # a second start keeps the picture
        self.run_pdf("done")
        self.assertEqual(pages(self.items[0].data), 1)
        self.run_pdf("start")
        self.press(pdf.DONE)
        self.assertEqual(self.said[-1], pdf.NONE_YET)
        self.press(pdf.CANCEL)
        self.assertEqual(self.said[-1], pdf.CANCELLED)
        self.assertFalse(self.claims(self.photo()))

    def test_another_person_cannot_press(self):
        self.run_pdf("start", attached=self.photo())
        self.press(pdf.DONE, user=OTHER)
        self.press(pdf.CANCEL, user=OTHER)
        self.assertEqual(self.items, [])
        self.assertTrue(self.claims(self.photo()))

    def test_limits_on_number_and_size(self):
        self.run_pdf("start")
        with mock.patch.object(pdf, "MAX_PAGES", 1):
            self.run_pdf(attached=self.photo())
            self.run_pdf(attached=self.photo())
        self.assertEqual(self.said[-1], pdf.FULL.format(limit=1))
        with mock.patch.object(config, "GET_MAX_BYTES", 1):
            self.run_pdf(attached=self.photo())
        self.assertIn("اضافه نشد", self.said[-1])
        self.press(pdf.DONE)
        self.assertEqual(pages(self.items[0].data), 1)

    def test_a_broken_picture_is_set_aside_and_a_failed_download_loses_nothing(self):
        self.run_pdf("start")
        self.run_pdf(attached=self.photo(order=1))
        self.run_pdf(attached=self.photo(order=2, data=b"junk"))
        self.press(pdf.DONE)
        self.assertEqual(self.said[-1], pdf.DROPPED.format(number=2, reason=pdf_service.BAD_IMAGE))
        flaky = self.photo(order=3)
        flaky.load.side_effect = [OSError("secret"), picture()]
        self.run_pdf(attached=flaky)
        with self.assertLogs(pdf.log, "WARNING"):
            self.press(pdf.DONE)
        self.assertEqual((self.said[-1], self.items), (pdf.FAILED, []))
        self.press(pdf.DONE)
        self.assertEqual(pages(self.items[0].data), 2)

    def test_a_refused_upload_keeps_the_pictures(self):
        self.run_pdf("start", attached=self.photo())
        out = download.Out(mock.Mock(side_effect=RuntimeError), self.said.append, lambda text, rows: self.said.append(text))
        with self.assertLogs(pdf.log, "WARNING"):
            pdf.press(PLATFORM_TELEGRAM, 1, ADMIN, pdf.PREFIX + pdf.DONE, out)
        self.assertEqual(self.said[-1], pdf.NOT_SENT)
        self.press(pdf.DONE)
        self.assertEqual(len(self.items), 1)

    def test_a_forgotten_collection_expires(self):
        with mock.patch.object(pdf.time, "monotonic", return_value=1000.0):
            self.run_pdf("start")
        with mock.patch.object(pdf.time, "monotonic", return_value=1001.0 + pdf.IDLE_SECONDS):
            self.assertFalse(self.claims(self.photo()))

    def test_both_bots_collect_captionless_photos_instead_of_reading_them(self):
        app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        rec = patch_bot(self, app, get_file=SimpleNamespace(file_path="photos/p.jpg"))
        shot = [SimpleNamespace(file_id="p", file_size=10)]
        with mock.patch.object(app.bot, "download_file", return_value=picture()), mock.patch.object(app, "answer") as model:
            app.on_pdf(tg_message(text="/pdf start", user=ADMIN, chat=ADMIN))
            app.on_photo(tg_message(text=None, user=ADMIN, chat=ADMIN, photo=shot, caption=None))
            app.on_pdf_callback(tg_call(pdf.PREFIX + pdf.DONE, user=ADMIN, chat=ADMIN))
        self.assertEqual(len(rec.of("send_document")), 1)
        model.assert_not_called()

        bale = bh.BaleApp(config.BALE_BOT_TOKEN)
        chat = {"id": 60, "type": "private"}
        with mock.patch.object(bale, "send_bridge") as deliver, mock.patch.object(bale, "send"), \
                mock.patch.object(bale, "download", return_value=(picture(), "a")), \
                mock.patch.object(bale, "answer") as model, mock.patch.object(bale, "_answer_callback"):
            bale.handle_message({"chat": chat, "from": {"id": ADMIN}, "text": "/pdf start", "message_id": 1})
            bale.handle_message({"chat": chat, "from": {"id": ADMIN}, "photo": [{"file_id": "p", "file_size": 10}], "message_id": 2})
            bale.handle_callback({"id": "c", "data": pdf.PREFIX + pdf.DONE, "from": {"id": ADMIN},
                                  "message": {"chat": chat, "message_id": 3}})
        self.assertEqual(deliver.call_args.args[1].filename, "photos.pdf")
        model.assert_not_called()


class LastAnswerTests(CommandCase):
    ANSWER = "## عنوان\n- **مهم** و `کد`\n```python\n# comment\ndef f(**kwargs):\n```\na < b"

    def test_markdown_marks_are_removed_but_code_is_not_touched(self):
        self.assertEqual(pdf._readable(self.ANSWER), "عنوان\n• مهم و کد\n# comment\ndef f(**kwargs):\na < b")

    def test_a_bare_command_takes_the_last_answer_and_anything_else_wins_over_it(self):
        with mock.patch.object(pdf_service, "text_to_pdf", return_value=b"%PDF") as make:
            self.run_pdf(last="https://example.com")
            self.run_pdf("متن", last="جواب")
            self.run_pdf(replied="پیام", last="جواب")
        self.assertEqual([call.args[0] for call in make.call_args_list], ["https://example.com", "متن", "پیام"])
        self.assertEqual([item.filename for item in self.items], ["answer.pdf", "text.pdf", "text.pdf"])
        self.fetch.assert_not_called()                      # an answer that is only a link is still an answer

    def test_with_no_answer_yet_the_usage_is_shown(self):
        self.run_pdf()
        self.assertEqual(self.said, [pdf.USAGE])

    def test_both_bots_use_the_answer_of_that_chat_unless_the_command_is_a_reply(self):
        app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        rec = patch_bot(self, app)
        app._session(ADMIN).last_answer = "جواب تلگرام"
        with mock.patch.object(pdf_service, "text_to_pdf", return_value=b"%PDF") as make:
            app.on_pdf(tg_message(text="/pdf", user=ADMIN, chat=ADMIN))
            app.on_pdf(tg_message(text="/pdf", user=ADMIN, chat=ADMIN, reply_to_message=tg_message(text=None, caption=None)))
            bale = bh.BaleApp(config.BALE_BOT_TOKEN)
            bale._session(60).last_answer = "جواب بله"
            with mock.patch.object(bale, "send_bridge"), mock.patch.object(bale, "send"):
                bale.handle_message({"chat": {"id": 60, "type": "private"}, "from": {"id": ADMIN}, "text": "/pdf"})
        self.assertEqual([call.args[0] for call in make.call_args_list], ["جواب تلگرام", "جواب بله"])
        self.assertEqual(len(rec.of("send_document")), 1)
