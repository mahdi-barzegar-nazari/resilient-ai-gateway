"""Fixes found by an outside review: an unreadable allow-list, slow docx parsing, Bale downloads, local time, odd text."""
import inspect
import io
import logging
import time
import unittest
import zipfile
from unittest import mock

import config
from bot import bale_handler as bh
from services import ai_router, file_service, web_service
from tests.helpers import BaseTestCase, FakeResponse, ReloadedConfig
from utils import formatters, log, security


# ---------------------------------------------------------------- the allow-list
class AllowListParsingTests(unittest.TestCase):
    def parse(self, raw, **kwargs):
        return config._parse_user_ids(raw, **kwargs)

    def test_commas_spaces_and_semicolons_all_separate_ids(self):
        for raw in ("1,2,3", "1 2 3", "1;2;3", " 1 , 2;3 ", "1,\n2,\t3"):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw), [1, 2, 3])

    def test_what_is_not_a_number_is_skipped(self):
        self.assertEqual(self.parse("1, @name, 2, x3, 4.5, ²"), [1, 2])

    def test_negative_ids_only_where_a_chat_id_makes_sense(self):
        self.assertEqual(self.parse("-1001234567, 5"), [5])
        self.assertEqual(self.parse("-1001234567, 5", allow_negative=True), [-1001234567, 5])
        self.assertEqual(self.parse("--5, 5-, -", allow_negative=True), [])

    def test_persian_digits_still_work(self):
        self.assertEqual(self.parse("۱۲۳,456"), [123, 456])

    def test_bad_entries_are_counted(self):
        self.assertEqual(config._bad_user_ids("1, @a, 2, b"), ["@a", "b"])
        self.assertEqual(config._bad_user_ids("1 2"), [])
        self.assertEqual(config._bad_user_ids(""), [])
        self.assertEqual(config._bad_user_ids("-5", allow_negative=True), [])
        self.assertEqual(config._bad_user_ids("-5"), ["-5"])


class AllowListEnvironmentTests(unittest.TestCase):
    def load(self, value):
        env = {"ALLOWED_USERS": value}
        return ReloadedConfig(**env)

    def test_unset_or_blank_is_open_on_purpose(self):
        for value in (None, "", "   ", ",,"):
            with self.subTest(value=value), self.load(value) as cfg:
                self.assertEqual((cfg.ALLOWED_USERS, cfg.ALLOWED_USERS_LOCKED, cfg.ALLOWED_USERS_BAD_ENTRIES), ([], False, 0))

    def test_a_list_with_ids_is_not_locked(self):
        with self.load("12, 34") as cfg:
            self.assertEqual((cfg.ALLOWED_USERS, cfg.ALLOWED_USERS_LOCKED, cfg.ALLOWED_USERS_BAD_ENTRIES), ([12, 34], False, 0))

    def test_a_list_with_no_valid_id_is_locked_not_open(self):
        for value in ("@name", "abc", "12345x", "4.5", "@a,@b"):
            with self.subTest(value=value), self.load(value) as cfg:
                self.assertEqual(cfg.ALLOWED_USERS, [])
                self.assertTrue(cfg.ALLOWED_USERS_LOCKED)

    def test_a_group_id_alone_is_a_valid_list(self):
        with self.load("-1001234567") as cfg:
            self.assertEqual((cfg.ALLOWED_USERS, cfg.ALLOWED_USERS_LOCKED), ([-1001234567], False))

    def test_a_mixed_list_keeps_the_valid_ids_and_counts_the_rest(self):
        with self.load("12, @me, 34, oops") as cfg:
            self.assertEqual((cfg.ALLOWED_USERS, cfg.ALLOWED_USERS_LOCKED, cfg.ALLOWED_USERS_BAD_ENTRIES), ([12, 34], False, 2))


class LockedListTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("ALLOWED_USERS", []), ("ALLOWED_USERS_LOCKED", True), ("ADMIN_TELEGRAM_IDS", [7]), ("ADMIN_BALE_IDS", [8])):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_telegram_only_admins_get_in(self):
        self.assertTrue(security.is_authorized(7))
        self.assertFalse(security.is_authorized(8))
        self.assertFalse(security.is_authorized(999))

    def test_bale_only_admins_get_in_and_a_chat_id_is_not_enough(self):
        self.assertTrue(security.is_authorized_bale(8, 1))
        self.assertFalse(security.is_authorized_bale(999, 8))
        self.assertFalse(security.is_authorized_bale(999, 1))

    def test_an_unlocked_empty_list_is_still_open(self):
        with mock.patch.object(config, "ALLOWED_USERS_LOCKED", False):
            self.assertTrue(security.is_authorized(999))
            self.assertTrue(security.is_authorized_bale(999, 1))


class StartupNoticeTests(BaseTestCase):
    def report(self, locked=False, bad=0):
        import main
        with mock.patch.object(config, "ALLOWED_USERS_LOCKED", locked), mock.patch.object(config, "ALLOWED_USERS_BAD_ENTRIES", bad), \
                self.assertLogs("gateway", level="DEBUG") as logs:
            logging.getLogger("gateway").debug("marker")      # assertLogs fails when nothing at all is logged
            main.report_allow_list()
        return [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]

    def test_a_locked_list_is_reported_loudly(self):
        errors = self.report(locked=True)
        self.assertEqual(len(errors), 1)
        self.assertIn("LOCKED", errors[0])
        self.assertIn("ALLOWED_USERS", errors[0])

    def test_ignored_entries_are_reported_by_count(self):
        self.assertIn("2 entries", self.report(bad=2)[0])
        self.assertIn("1 entry", self.report(bad=1)[0])

    def test_a_clean_list_reports_nothing(self):
        self.assertEqual(self.report(), [])

    def test_no_configured_id_is_ever_logged(self):
        with mock.patch.object(config, "ALLOWED_USERS", [515151]), mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [424242]):
            for message in self.report(locked=True) + self.report(bad=3):
                self.assertNotIn("515151", message)
                self.assertNotIn("424242", message)


# ---------------------------------------------------------------- telebot's own log handler
class LibraryLoggerTests(unittest.TestCase):
    def test_the_unredacted_handler_of_the_library_is_removed(self):
        library = logging.getLogger("TeleBot")
        library.addHandler(logging.StreamHandler())
        self.addCleanup(lambda: library.handlers.clear())
        log.drop_library_handlers()
        self.assertEqual(library.handlers, [])

    def test_the_record_still_reaches_the_redacting_root_handler(self):
        library = logging.getLogger("TeleBot")
        library.addHandler(logging.StreamHandler())
        self.addCleanup(lambda: library.handlers.clear())
        log.drop_library_handlers()
        self.assertTrue(library.propagate)

    def test_setup_logging_drops_it_too(self):
        library = logging.getLogger("TeleBot")
        library.addHandler(logging.StreamHandler())
        root_handlers = logging.getLogger().handlers[:]
        self.addCleanup(lambda: (library.handlers.clear(), logging.getLogger().handlers.__setitem__(slice(None), root_handlers)))
        log.setup_logging()
        self.assertEqual(library.handlers, [])


# ---------------------------------------------------------------- docx
def docx_with(xml):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


class DocxTests(unittest.TestCase):
    def test_a_normal_document_reads_as_before(self):
        xml = (
            '<w:document><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p>'
            '<w:p><w:r><w:instrText xml:space="preserve"> HYPERLINK "x" </w:instrText></w:r><w:r><w:t>world</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>a</w:t><w:tab/><w:t>b</w:t><w:br/><w:t>c</w:t></w:r></w:p></w:body></w:document>'
        )
        self.assertEqual(file_service.docx_text(docx_with(xml)), "Hello\nworld\na\tb\nc\n")

    def test_an_instruction_that_never_closes_does_not_stall_the_bot(self):
        xml = "<w:document>" + "<w:instrText>" * 40000 + "</w:document>"   # 520 KB: seconds with the old pattern
        data = docx_with(xml)
        self.assertLess(len(data), 5000)       # a tiny file on the wire
        started = time.perf_counter()
        file_service.docx_text(data)
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_a_large_but_normal_document_is_fast(self):
        xml = "<w:document><w:body>" + "<w:p><w:r><w:t>text</w:t></w:r></w:p>" * 50000 + "</w:body></w:document>"
        started = time.perf_counter()
        text = file_service.docx_text(docx_with(xml))
        self.assertLess(time.perf_counter() - started, 1.5)
        self.assertEqual(text.count("text"), 50000)


# ---------------------------------------------------------------- Bale download
class StreamedResponse(FakeResponse):
    def __init__(self, content, headers=None, status=200):
        super().__init__(content=content, headers=headers, status=status)
        self.chunks_read = 0

    def iter_content(self, chunk_size=1):
        for chunk in super().iter_content(chunk_size):
            self.chunks_read += 1
            yield chunk


class BaleDownloadTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp("TEST-BALE-TOKEN")
        meta = FakeResponse({"result": {"file_path": "docs/a.bin"}})
        self.meta = meta

    def download(self, body):
        with mock.patch("requests.get", side_effect=[self.meta, body]) as get, mock.patch.object(bh, "MAX_DOWNLOAD_BYTES", 100):
            try:
                return self.app.download("FID"), get
            finally:
                pass

    def test_a_normal_file_is_read_whole_and_the_connection_is_closed(self):
        body = StreamedResponse(b"x" * 90, headers={"Content-Length": "90"})
        (data, path), get = self.download(body)
        self.assertEqual((data, path), (b"x" * 90, "docs/a.bin"))
        self.assertTrue(get.call_args_list[1].kwargs["stream"])
        self.assertTrue(body.closed)

    def test_a_declared_size_over_the_ceiling_is_refused_before_reading(self):
        body = StreamedResponse(b"x" * 500, headers={"Content-Length": "500"})
        with self.assertRaises(RuntimeError):
            self.download(body)
        self.assertEqual(body.chunks_read, 0)
        self.assertTrue(body.closed)

    def test_a_lying_header_does_not_get_past_the_ceiling_either(self):
        body = StreamedResponse(b"x" * 500, headers={"Content-Length": "10"})
        with self.assertRaises(RuntimeError):
            self.download(body)
        self.assertTrue(body.closed)

    def test_a_missing_header_is_fine(self):
        (data, _), _ = self.download(StreamedResponse(b"x" * 50))
        self.assertEqual(len(data), 50)

    def test_an_http_error_still_raises_and_closes(self):
        body = StreamedResponse(b"", status=500)
        with self.assertRaises(RuntimeError):
            self.download(body)
        self.assertTrue(body.closed)

    def test_the_ceiling_is_above_the_platforms_own_20_mb(self):
        self.assertGreater(bh.MAX_DOWNLOAD_BYTES, 20 * 1024 * 1024)


# ---------------------------------------------------------------- local time
class LocalTimeTests(unittest.TestCase):
    def line(self, zone):
        import datetime as dt

        class Fixed(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                utc = dt.datetime(2026, 12, 16, 0, 0, tzinfo=dt.timezone.utc)
                return utc.astimezone(tz) if tz else utc

        with mock.patch.object(ai_router, "datetime", Fixed), mock.patch.object(config, "REMINDER_TZ", zone):
            return ai_router.current_time_line()

    def test_midnight_utc_is_half_past_three_in_tehran(self):
        self.assertEqual(self.line("Asia/Tehran"), "زمان فعلی (Asia/Tehran): 2026-12-16 03:30")

    def test_another_configured_zone_is_used(self):
        self.assertEqual(self.line("UTC"), "زمان فعلی (UTC): 2026-12-16 00:00")

    def test_the_system_prompt_uses_that_line(self):
        source = inspect.getsource(ai_router.process_ai_query)
        self.assertIn("current_time_line()", source)
        self.assertNotIn("سرور", source)


# ---------------------------------------------------------------- explicit search words
class SearchWordTests(unittest.TestCase):
    def decide(self, text):
        return web_service.obvious_search_decision(text)

    def test_search_inside_another_word_does_not_force_a_search(self):
        for text in ("please research the history of this long topic", "my researcher friend explained the whole problem",
                     "the research paper says something long enough"):
            with self.subTest(text=text):
                self.assertIsNone(self.decide(text))

    def test_real_search_requests_still_do(self):
        for text in ("search the latest python release please", "Search: best phones this year", "can you search for it?",
                     "searching for a good place to eat dinner", "سرچ کن قیمت دلار", "لطفا جستجو کن چی شده"):
            with self.subTest(text=text):
                self.assertTrue(self.decide(text))

    def test_persian_phrases_keep_matching_inside_text(self):
        self.assertTrue(self.decide("میشه این رو گوگل کن لطفا"))


# ---------------------------------------------------------------- formatter
class FormatterTests(unittest.TestCase):
    def test_text_that_looks_like_a_marker_no_longer_crashes(self):
        for text in ("\x000\x00", "a `b` \x005\x00 c", "\x00\x00", "**x** \x001\x00 `y`"):
            with self.subTest(text=text):
                formatters.to_telegram_html(text)
                formatters.to_telegram_html(text, escape=True)

    def test_normal_formatting_is_unchanged(self):
        self.assertEqual(formatters.to_telegram_html("**bold** and `code`"), "<b>bold</b> and <code>code</code>")
        self.assertEqual(formatters.to_telegram_html("```py\nx = 1\n```"), "<pre>x = 1\n</pre>")
        self.assertEqual(formatters.to_telegram_html("a < b", escape=True), "a &lt; b")

    def test_a_real_marker_in_the_text_is_dropped_not_expanded(self):
        self.assertEqual(formatters.to_telegram_html("a\x00b"), "ab")


if __name__ == "__main__":
    unittest.main()
