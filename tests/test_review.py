"""/review and /review_daily: random notes to go over, and the daily nudge that is an ordinary repeating reminder."""
import datetime as dt
import random
import unittest
from unittest import mock

import config
from core import notes, reminders, review
from core.notes import NoteService
from core.reminders import ReminderService
from core.review import run_command
from services import note_store, reminder_store, reminder_time as rt
from tests.helpers import FakeClock, tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase
import tests.test_bale_menu as bm
from utils import limits

TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 24, 0, 30, tzinfo=TEHRAN)


class ReviewTestCase(unittest.TestCase):
    def setUp(self):
        self.notes = NoteService(note_store.MemoryStore())
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        patchers = [
            mock.patch.object(notes, "service", self.notes), mock.patch.object(reminders, "service", self.reminders),
            mock.patch.object(rt, "get_tz", return_value=TEHRAN), mock.patch.object(review, "rng", random.Random(1)),
            mock.patch.object(config, "REVIEW_DEFAULT_COUNT", 3), mock.patch.object(config, "REVIEW_MAX_COUNT", 5),
            mock.patch.object(config, "NOTE_MAX_PER_CHAT", 100),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(limits.set_unlimited, False)

    def fill(self, count, chat=1, platform="tg"):
        for i in range(count):
            self.notes.add(platform, chat, f"نکته شماره {i}")

    def run_cmd(self, cmd, arg="", chat=1, platform="tg"):
        return run_command(platform, chat, cmd, arg)

    def shown(self, out):
        return [line for line in out.splitlines() if line.startswith("نکته")]


class ReviewTests(ReviewTestCase):
    def test_default_count_and_header(self):
        self.fill(10)
        out = self.run_cmd("review")
        self.assertEqual(len(self.shown(out)), 3)
        self.assertIn("📚 مرور امروز (۳ از ۱۰ یادداشت):", out)
        self.assertIn("\n`/review`", out)

    def test_the_picked_notes_are_distinct_and_really_random(self):
        self.fill(20)
        seen, firsts = set(), set()
        for seed in range(20):
            with mock.patch.object(review, "rng", random.Random(seed)):
                lines = self.shown(self.run_cmd("review", "5"))
            self.assertEqual(len(set(lines)), 5)
            seen.update(lines)
            firsts.add(lines[0])
        self.assertGreater(len(seen), 10)
        self.assertGreater(len(firsts), 3)

    def test_a_number_asks_for_that_many_with_a_ceiling(self):
        self.fill(10)
        self.assertEqual(len(self.shown(self.run_cmd("review", "2"))), 2)
        self.assertEqual(len(self.shown(self.run_cmd("review", "۴"))), 4)
        self.assertEqual(len(self.shown(self.run_cmd("review", "5"))), 5)
        self.assertEqual(len(self.shown(self.run_cmd("review", "99"))), 5)

    def test_fewer_notes_than_asked_shows_them_all_once(self):
        self.fill(2)
        out = self.run_cmd("review", "5")
        self.assertEqual(len(self.shown(out)), 2)
        self.assertIn("(۲ از ۲ یادداشت)", out)

    def test_bad_counts_are_explained(self):
        self.fill(3)
        for arg in ("abc", "2x", "-1"):
            with self.subTest(arg=arg):
                self.assertIn("تعداد را با عدد", self.run_cmd("review", arg))
        self.assertIn("حداقل ۱", self.run_cmd("review", "0"))

    def test_without_notes_it_points_at_note(self):
        self.assertEqual(self.run_cmd("review"), notes.NO_NOTES)

    def test_each_note_shows_its_number_and_date_and_long_ones_are_cut(self):
        self.notes.add("tg", 1, "ک" * 1000)
        out = self.run_cmd("review", "1")
        self.assertRegex(out, r"۱ · ۱\d{3}/[۰-۹]{2}/[۰-۹]{2}\n")
        body = [ln for ln in out.splitlines() if ln.startswith("ک")][0]
        self.assertEqual(len(body), review.NOTE_CHARS)
        self.assertTrue(body.endswith("…"))

    def test_a_short_note_is_shown_whole(self):
        self.notes.add("tg", 1, "خط اول\nخط دوم")
        self.assertIn("خط اول\nخط دوم", self.run_cmd("review", "1"))

    def test_the_longest_review_fits_a_telegram_message(self):
        for _ in range(5):
            self.notes.add("tg", 1, "ک" * 2000)
        self.assertLess(len(self.run_cmd("review", "99")), 2500)

    def test_only_this_chats_notes_appear(self):
        self.notes.add("tg", 1, "مال من")
        self.notes.add("tg", 2, "مال دیگری")
        self.notes.add("bale", 1, "مال بله")
        out = self.run_cmd("review", "5")
        self.assertIn("مال من", out)
        self.assertNotIn("دیگری", out)
        self.assertNotIn("بله", out)

    def test_it_looks_through_the_newest_500_only(self):
        limits.set_unlimited(True)
        self.fill(3)
        with mock.patch.object(review, "SCAN_LIMIT", 2):
            self.assertIn("(۲ از ۲ یادداشت)", self.run_cmd("review", "5"))

    def test_the_command_is_on_its_own_line_in_backticks(self):
        self.fill(2)
        outputs = [self.run_cmd("review"), self.run_cmd("review", "x"), self.run_cmd("review_daily", ""),
                   self.run_cmd("review_daily", "25:00")]
        for out in outputs:
            for line in out.splitlines():
                if "/review" in line:
                    self.assertTrue(line.startswith("`/review") and line.endswith("`"), line)

    def test_errors_never_escape(self):
        with mock.patch.object(self.notes, "latest", side_effect=RuntimeError("secret")), self.assertLogs("core.review", "ERROR"):
            self.assertEqual(self.run_cmd("review"), "خطا در مرور یادداشت‌ها؛ دوباره امتحان کنید.")

    def test_a_down_store_gives_the_notes_text(self):
        with mock.patch.object(self.notes.store, "list", side_effect=note_store.StoreError("x")):
            self.assertEqual(self.run_cmd("review"), notes.STORE_DOWN_TEXT)


class DailyTests(ReviewTestCase):
    def rows(self, chat=1, platform="tg"):
        return self.reminders.list(platform, chat)

    def test_it_creates_a_daily_repeating_reminder_with_the_command(self):
        self.fill(1)
        out = self.run_cmd("review_daily", "20:00")
        self.assertIn("✅ یادآور ۱ ثبت شد", out)
        self.assertIn("\n`/remind_del ۱`", out)
        row, = self.rows()
        self.assertEqual(row.repeat, "d@20:00")
        self.assertTrue(row.text.endswith("\n`/review`"))
        self.assertEqual(row.due, dt.datetime(2026, 12, 24, 20, 0, tzinfo=TEHRAN).astimezone(dt.timezone.utc))

    def test_persian_digits_and_a_one_digit_hour(self):
        self.fill(1)
        self.run_cmd("review_daily", "۸:۰۵")
        self.assertEqual(self.rows()[0].repeat, "d@08:05")

    def test_the_edges_of_the_day_are_accepted(self):
        self.fill(1)
        for arg, rule in (("0:00", "d@00:00"), ("23:59", "d@23:59")):
            self.run_cmd("review_daily", arg)
            self.assertEqual(self.rows()[0].repeat, rule)

    def test_bad_times_show_the_usage(self):
        self.fill(1)
        for arg in ("", "24:00", "25:00", "20:60", "8", "8:5", "evening", "20:00 x"):
            with self.subTest(arg=arg):
                self.assertEqual(self.run_cmd("review_daily", arg), review.DAILY_USAGE)
        self.assertEqual(self.rows(), [])

    def test_without_notes_it_does_not_create_an_empty_habit(self):
        self.assertIn("`/note متن`", self.run_cmd("review_daily", "20:00"))
        self.assertEqual(self.rows(), [])

    def test_a_new_time_replaces_the_old_one(self):
        self.fill(1)
        self.run_cmd("review_daily", "20:00")
        self.run_cmd("review_daily", "21:30")
        row, = self.rows()
        self.assertEqual(row.repeat, "d@21:30")

    def test_off_removes_only_the_review_reminder(self):
        self.fill(1)
        self.reminders.add("tg", 1, NOW + dt.timedelta(hours=1), "قرص")
        self.reminders.add("tg", 1, NOW + dt.timedelta(hours=2), "هر روز /review نیست", repeat="d@09:00")
        self.run_cmd("review_daily", "20:00")
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.run_cmd("review_daily", "off"), "🔕 مرور روزانه خاموش شد.")
        self.assertEqual(sorted(r.text for r in self.rows()), ["قرص", "هر روز /review نیست"])
        self.assertEqual(self.run_cmd("review_daily", "OFF"), "مرور روزانه روشن نبود.")

    def test_off_in_persian(self):
        self.fill(1)
        self.run_cmd("review_daily", "20:00")
        self.assertIn("خاموش شد", self.run_cmd("review_daily", "خاموش"))
        self.assertEqual(self.rows(), [])

    def test_other_chats_are_untouched(self):
        self.fill(1, chat=1)
        self.fill(1, chat=2)
        self.run_cmd("review_daily", "20:00", chat=1)
        self.run_cmd("review_daily", "20:00", chat=2)
        self.run_cmd("review_daily", "off", chat=1)
        self.assertEqual(len(self.rows(chat=2)), 1)

    def test_the_reminder_caps_still_apply(self):
        self.fill(1)
        with mock.patch.object(config, "REMINDER_MAX_REPEATING", 1):
            self.reminders.add("tg", 1, NOW + dt.timedelta(hours=3), "تکراری دیگر", repeat="d@09:00")
            self.run_cmd("review_daily", "20:00")
            self.assertEqual([r.text for r in self.rows()], ["تکراری دیگر"])

    def test_the_delivered_text_has_a_copyable_command_on_its_own_line(self):
        self.assertEqual(review.DAILY_TEXT.splitlines()[-1], "`/review`")
        self.assertTrue(review.DAILY_TEXT.endswith(review.DAILY_MARK))


class TelegramReviewTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.notes = NoteService(note_store.MemoryStore())
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(notes, "service", self.notes), mock.patch.object(reminders, "service", self.reminders),
                        mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_work_and_are_free_of_the_rate_limit(self):
        self.notes.add("tg", 1, "رمز عبور فایل")
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.app.on_review(tg_message(text="/review"))
        self.assertTrue(all("رمز عبور فایل" in t for t in self.replies()))
        self.assertEqual(len(self.replies()), 3)

    def test_daily_through_the_adapter_and_copyable_command(self):
        self.notes.add("tg", 1, "x")
        self.app.on_review(tg_message(text="/review_daily 20:00"))
        self.assertIn("ثبت شد", self.replies()[-1])
        self.assertEqual(self.reminders.list("tg", 1)[0].repeat, "d@20:00")
        self.app.on_review(tg_message(text="/review_daily"))
        self.assertIn("<code>/review_daily 20:00</code>", self.replies()[-1])

    def test_the_allow_list_applies(self):
        self.notes.add("tg", 1, "x")
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_review(tg_message(user=111, text="/review"))
        self.assertEqual(self.replies(), [])

    def test_the_menu_buttons(self):
        from tests.test_menu import tg_call
        self.notes.add("tg", 1, "یادداشت دکمه")
        self.app.on_tool_callback(tg_call("t:review"))
        self.assertIn("یادداشت دکمه", self.replies()[-1])
        self.app.on_tool_callback(tg_call("t:review_daily"))
        self.assertEqual(self.app._session(1).pending_tool, "review_daily")
        self.app.on_text(tg_message(text="20:00"))
        self.assertEqual(self.app._session(1).pending_tool, "")
        self.assertEqual(self.reminders.list("tg", 1)[0].repeat, "d@20:00")

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertTrue({"review", "review_daily"} <= registered)


class BaleReviewTests(BaleTestCase):
    def setUp(self):
        super().setUp()
        self.notes = NoteService(note_store.MemoryStore())
        for patcher in (mock.patch.object(notes, "service", self.notes), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_review_through_handle_message_without_backticks(self):
        from tests.test_bale_handler import message
        self.notes.add("bale", 60, "نکته بله")
        self.app.handle_message(message(text="/review"))
        self.assertIn("نکته بله", self.texts()[0])
        self.assertNotIn("`", self.texts()[0])
        self.assertTrue(self.texts()[0].endswith("مرور بعدی:\n/review"))


class BaleReviewMenuTests(bm.BaleMenuCase):
    def setUp(self):
        super().setUp()
        self.notes = NoteService(note_store.MemoryStore())
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(notes, "service", self.notes), mock.patch.object(reminders, "service", self.reminders),
                        mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_review_button_runs_at_once_and_the_daily_button_waits_for_a_time(self):
        self.notes.add("bale", bm.CHAT, "یادداشت بله")
        self.app.handle_callback(bm.cb("t:review"))
        self.assertIn("یادداشت بله", self.texts()[-1])
        self.app.handle_callback(bm.cb("t:review_daily"))
        self.assertEqual(self.session().pending_tool, "review_daily")
        self.app.handle_message(bm.msg("20:00"))
        self.assertEqual(self.session().pending_tool, "")
        self.assertEqual(self.reminders.list("bale", bm.CHAT)[0].repeat, "d@20:00")


if __name__ == "__main__":
    unittest.main()
