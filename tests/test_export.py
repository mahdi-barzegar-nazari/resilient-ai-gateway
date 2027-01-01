"""/export: the zip of one chat's notes, expenses and reminders, and how both adapters deliver it."""
import csv
import datetime as dt
import io
import json
import unittest
import zipfile
from datetime import date
from unittest import mock

import config
from bot import bale_handler as bh
from core import expenses, export, notes, reminders
from core.errors import ToolError
from core.expenses import ExpenseService
from core.notes import NoteService
from core.reminders import ReminderService
from services import expense_store, note_store, reminder_store, reminder_time as rt
from tests.helpers import FakeClock, FakeResponse, tg_call, tg_message
from tests.test_bale_handler import BaleTestCase, message
from tests.test_paging import expense_store as capped_expense_store
from tests.test_telegram_handler import TelegramTestCase
import tests.test_bale_menu as bm
from utils import limits

KEY = "sb_secret_KEY123"
TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=TEHRAN)


class Fixture:
    """Fresh in-memory services behind the three features /export reads."""

    def install(self):
        clock = FakeClock(NOW.timestamp())
        self.notes = NoteService(note_store.MemoryStore())
        self.expenses = ExpenseService(expense_store.MemoryStore(), clock)
        self.reminders = ReminderService(reminder_store.MemoryStore(), clock)
        patchers = [mock.patch.object(notes, "service", self.notes), mock.patch.object(expenses, "service", self.expenses),
                    mock.patch.object(reminders, "service", self.reminders), mock.patch.object(rt, "get_tz", return_value=TEHRAN),
                    mock.patch.object(config, "EXPENSE_CURRENCY", "تومان")]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def fill(self, chat=1, platform="tg", word="من"):
        self.notes.store.add(platform, chat, f"یادداشت {word}\nخط دوم")
        self.expenses.store.add(platform, chat, 45000, "غذا", f"ناهار {word}", date(2026, 12, 24))
        self.reminders.add(platform, chat, NOW + dt.timedelta(hours=2), f"جلسه {word}")


def files_of(item):
    with zipfile.ZipFile(io.BytesIO(item.data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def rows_of(data):
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


class ExportCase(Fixture, unittest.TestCase):
    def setUp(self):
        self.install()
        self.addCleanup(limits.set_unlimited, False)
        self.sent = []

    def run_export(self, chat=1, platform="tg"):
        return export.run_command(platform, chat, self.sent.append)


class ContentTests(ExportCase):
    def test_one_zip_document_with_every_part_and_the_counts(self):
        self.fill()
        self.assertIsNone(self.run_export())
        item, = self.sent
        self.assertEqual((item.kind, item.mime), ("document", "application/zip"))
        self.assertRegex(item.filename, r"^backup-\d{4}-\d\d-\d\d\.zip$")
        self.assertEqual(sorted(files_of(item)), ["backup.json", "expenses.csv", "notes.txt", "reminders.csv"])
        self.assertIn("۱ یادداشت، ۱ هزینه، ۱ یادآور", item.caption)

    def test_the_file_name_uses_the_local_day(self):
        self.fill()
        late = dt.datetime(2026, 12, 23, 21, 0, tzinfo=dt.timezone.utc)      # already 24 December in Tehran
        with mock.patch.object(export, "datetime") as fake:
            fake.now.return_value = late
            self.run_export()
        self.assertEqual(self.sent[0].filename, "backup-2026-12-24.zip")

    def test_notes_text_has_numbers_dates_and_the_whole_text(self):
        self.fill()
        self.run_export()
        data = files_of(self.sent[0])["notes.txt"]
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        text = data.decode("utf-8-sig")
        self.assertRegex(text, r"^#1  1405/\d\d/\d\d  \(\d{4}-\d\d-\d\d \d\d:\d\d\)\n")
        self.assertIn("یادداشت من\nخط دوم", text)

    def test_the_spreadsheets_have_a_bom_headers_and_values(self):
        self.fill()
        self.run_export()
        files = files_of(self.sent[0])
        for name in ("expenses.csv", "reminders.csv"):
            self.assertTrue(files[name].startswith(b"\xef\xbb\xbf"), name)
        self.assertEqual(rows_of(files["expenses.csv"]), [
            ["id", "date", "jalali_date", "amount", "currency", "category", "note"],
            ["1", "2026-12-24", "1405/10/03", "45000", "تومان", "غذا", "ناهار من"]])
        self.assertEqual(rows_of(files["reminders.csv"])[1], ["1", "2026-12-24 14:00", "1405/10/03", "", "جلسه من"])

    def test_backup_json_holds_everything_machine_readable(self):
        self.fill()
        self.reminders.add("tg", 1, NOW + dt.timedelta(days=1), "هر روز", repeat="d@09:00")
        self.run_export()
        body = json.loads(files_of(self.sent[0])["backup.json"].decode("utf-8"))
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["notes"][0]["text"], "یادداشت من\nخط دوم")
        self.assertEqual(body["expenses"][0], {"id": 1, "day": "2026-12-24", "amount": 45000, "category": "غذا", "note": "ناهار من"})
        self.assertEqual([r["repeat"] for r in body["reminders"]], [None, "d@09:00"])
        self.assertTrue(body["reminders"][0]["due"].endswith("+00:00"))

    def test_rows_are_oldest_first_and_reminders_by_due_time(self):
        for text in ("اول", "دوم"):
            self.notes.store.add("tg", 1, text)
        self.expenses.store.add("tg", 1, 1, "a", "", date(2026, 12, 1))
        self.expenses.store.add("tg", 1, 2, "b", "", date(2026, 11, 1))
        self.reminders.add("tg", 1, NOW + dt.timedelta(days=2), "دیرتر")
        self.reminders.add("tg", 1, NOW + dt.timedelta(hours=1), "زودتر")
        self.run_export()
        body = json.loads(files_of(self.sent[0])["backup.json"].decode("utf-8"))
        self.assertEqual([n["text"] for n in body["notes"]], ["اول", "دوم"])
        self.assertEqual([e["id"] for e in body["expenses"]], [1, 2])
        self.assertEqual([r["text"] for r in body["reminders"]], ["زودتر", "دیرتر"])

    def test_only_the_parts_that_have_something_are_in_the_zip(self):
        self.notes.store.add("tg", 1, "x")
        self.run_export()
        self.assertEqual(sorted(files_of(self.sent[0])), ["backup.json", "notes.txt"])
        self.assertIn("۱ یادداشت، ۰ هزینه، ۰ یادآور", self.sent[0].caption)

    def test_expenses_alone_bring_no_empty_notes_file(self):
        self.expenses.store.add("tg", 1, 5, "a", "", date(2026, 12, 24))
        self.run_export()
        self.assertEqual(sorted(files_of(self.sent[0])), ["backup.json", "expenses.csv"])

    def test_nothing_to_back_up_sends_nothing(self):
        self.assertEqual(self.run_export(), export.EMPTY_TEXT)
        self.assertEqual(self.sent, [])

    def test_other_chats_and_platforms_never_get_in(self):
        self.fill(1, "tg", "خودم")
        self.fill(2, "tg", "دیگری")
        self.fill(1, "bale", "بله‌ای")
        self.run_export()
        everything = b"".join(files_of(self.sent[0]).values()).decode("utf-8", "ignore")
        self.assertIn("خودم", everything)
        self.assertNotIn("دیگری", everything)
        self.assertNotIn("بله‌ای", everything)

    def test_text_that_looks_like_a_formula_is_quoted_in_the_spreadsheets_only(self):
        for start in ("=1+1", "+x", "-x", "@x", "\tx"):
            self.expenses.store.add("tg", 1, 5, start, start, date(2026, 12, 24))
        self.reminders.add("tg", 1, NOW + dt.timedelta(hours=1), "=HYPERLINK(1)")
        self.run_export()
        files = files_of(self.sent[0])
        for row, start in zip(rows_of(files["expenses.csv"])[1:], ("=1+1", "+x", "-x", "@x", "\tx"), strict=True):
            self.assertEqual((row[5], row[6]), ("'" + start, "'" + start))
            self.assertEqual(row[3], "5")
        self.assertEqual(rows_of(files["reminders.csv"])[1][4], "'=HYPERLINK(1)")
        body = json.loads(files["backup.json"].decode("utf-8"))
        self.assertEqual(body["expenses"][0]["category"], "=1+1")

    def test_old_expenses_and_more_than_one_report_worth_are_included(self):
        self.expenses.store.add("tg", 1, 1, "قدیمی", "", date(2001, 1, 1))
        for _ in range(3):
            self.expenses.store.add("tg", 1, 1, "نو", "", date(2026, 12, 24))
        with mock.patch.object(config, "EXPENSE_REPORT_ROWS", 1):
            self.run_export()
        self.assertEqual(len(rows_of(files_of(self.sent[0])["expenses.csv"])), 5)

    def test_more_rows_than_one_supabase_request_returns_are_all_exported(self):
        store, http = capped_expense_store(2300)
        with mock.patch.object(self.expenses, "store", store):
            self.run_export()
        self.assertEqual(len(rows_of(files_of(self.sent[0])["expenses.csv"])), 2301)
        self.assertGreater(len(http.calls), 1)

    def test_the_cap_is_announced(self):
        for i in range(3):
            self.notes.store.add("tg", 1, str(i))
        with mock.patch.object(export, "MAX_ROWS", 3):
            self.run_export()
        self.assertIn("⚠️ فقط ۳ مورد آخر", self.sent[0].caption)

    def test_the_memory_warning_follows_the_stores(self):
        self.fill()
        self.run_export()
        self.assertIn("ری‌استارت", self.sent[0].caption)
        with mock.patch.object(note_store.MemoryStore, "persistent", True), \
                mock.patch.object(expense_store.MemoryStore, "persistent", True), \
                mock.patch.object(reminder_store.MemoryStore, "persistent", True):
            self.run_export()
        self.assertNotIn("ری‌استارت", self.sent[1].caption)

    def test_one_memory_only_store_is_enough_for_the_warning(self):
        self.fill()
        stores = (note_store.MemoryStore, expense_store.MemoryStore, reminder_store.MemoryStore)
        for volatile in stores:
            patches = [mock.patch.object(store, "persistent", store is not volatile) for store in stores]
            with self.subTest(store=volatile.__module__), patches[0], patches[1], patches[2]:
                self.run_export()
                self.assertIn("ری‌استارت", self.sent[-1].caption)


class FailureTests(ExportCase):
    def test_a_part_that_cannot_be_read_means_no_file_at_all(self):
        self.fill()
        boom = note_store.StoreError(f"Supabase answered 500: {KEY}")
        cases = [("یادداشت‌ها", self.notes.store, "list"), ("هزینه‌ها", self.expenses.store, "between")]
        for label, store, method in cases:
            with self.subTest(part=label), mock.patch.object(store, method, side_effect=boom), \
                    mock.patch.object(config, "SUPABASE_KEY", KEY), self.assertLogs("core", "WARNING") as logs:
                out = self.run_export()
                self.assertIn(f"{label} خوانده نشد", out)
                self.assertNotIn(KEY, out + "\n".join(logs.output))
        with mock.patch.object(self.reminders, "list", side_effect=ToolError("down")):
            self.assertIn("یادآورها خوانده نشد", self.run_export())
        self.assertEqual(self.sent, [])

    def test_a_delivery_failure_is_reported_with_a_redacted_log(self):
        self.fill()
        deliver = mock.Mock(side_effect=RuntimeError(f"upload failed {KEY}"))
        with mock.patch.object(config, "SUPABASE_KEY", KEY), self.assertLogs("core.export", "WARNING") as logs:
            self.assertEqual(export.run_command("tg", 1, deliver), export.SEND_FAILED_TEXT)
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_an_unexpected_error_never_escapes(self):
        self.fill()
        with mock.patch.object(export, "_json", side_effect=RuntimeError(f"x {KEY}")), mock.patch.object(config, "SUPABASE_KEY", KEY), \
                self.assertLogs("core.export", "ERROR") as logs:
            self.assertEqual(self.run_export(), export.FAILED_TEXT)
        self.assertNotIn(KEY, "\n".join(logs.output))
        self.assertEqual(self.sent, [])

    def test_a_file_too_big_to_upload_is_refused(self):
        self.fill()
        with mock.patch.object(export, "MAX_BYTES", 10):
            self.assertIn("بزرگ‌تر", self.run_export())
        self.assertEqual(self.sent, [])


class TelegramExportTests(Fixture, TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.install()

    def documents(self):
        return self.rec.of("send_document")

    def test_the_command_sends_the_zip_and_no_extra_message(self):
        self.fill()
        self.app.on_export(tg_message(text="/export"))
        (_, args, kwargs), = self.documents()
        self.assertEqual(args[0], 1)
        self.assertTrue(args[1].name.endswith(".zip"))
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(args[1].getvalue())))
        self.assertIn("پشتیبان", kwargs["caption"])
        self.assertEqual(self.rec.texts("reply_to"), [])

    def test_nothing_to_export_is_a_reply(self):
        self.app.on_export(tg_message(text="/export"))
        self.assertEqual(self.documents(), [])
        self.assertEqual(self.rec.texts("reply_to"), [export.EMPTY_TEXT])

    def test_the_allow_list_applies(self):
        self.fill()
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_export(tg_message(user=111, text="/export"))
        self.assertEqual(self.documents(), [])

    def test_it_is_free_of_the_ai_rate_limit(self):
        self.fill()
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.app.on_export(tg_message(text="/export"))
        self.assertEqual(len(self.documents()), 3)

    def test_the_menu_button_sends_it_at_once(self):
        self.fill()
        self.app.on_tool_callback(tg_call("t:export"))
        self.assertEqual(len(self.documents()), 1)
        self.assertEqual(self.session(1).pending_tool, "")

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertIn("export", registered)


class BaleExportTests(Fixture, BaleTestCase):
    def setUp(self):
        super().setUp()
        self.install()

    def test_the_command_uploads_the_zip_to_bale(self):
        self.fill(60, "bale")
        with mock.patch.object(bh.requests, "post", return_value=FakeResponse({"ok": True})) as post:
            self.app.handle_message(message(text="/export"))
        call, = post.call_args_list
        self.assertTrue(call.args[0].endswith("/sendDocument"))
        self.assertEqual(call.kwargs["data"]["chat_id"], 60)
        name, data, mime = call.kwargs["files"]["document"]
        self.assertTrue(name.endswith(".zip"))
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(data)))
        self.assertEqual(mime, "application/zip")
        self.assertEqual(self.sent, [])

    def test_a_refusal_by_bale_is_said(self):
        self.fill(60, "bale")
        with mock.patch.object(bh.requests, "post", return_value=FakeResponse({"ok": False})), self.assertLogs("core.export", "WARNING"):
            self.app.handle_message(message(text="/export"))
        self.assertEqual(self.texts(), [export.SEND_FAILED_TEXT])

    def test_nothing_to_export_is_a_message(self):
        self.app.handle_message(message(text="/export"))
        self.assertEqual(self.texts(), [export.EMPTY_TEXT])


class BaleExportMenuTests(Fixture, bm.BaleMenuCase):
    def setUp(self):
        super().setUp()
        self.install()

    def test_the_menu_button_sends_it_at_once(self):
        self.fill(bm.CHAT, "bale")
        with mock.patch.object(self.app, "send_bridge") as deliver:
            self.app.handle_callback(bm.cb("t:export"))
        deliver.assert_called_once()
        self.assertEqual(deliver.call_args.args[0], bm.CHAT)


if __name__ == "__main__":
    unittest.main()
