"""/today and /today_daily: the day's page, and the morning nudge (a repeating reminder ending in the /today line)."""
import datetime as dt
import random
import unittest
from unittest import mock

import config
from core import notes, reminders, review, today
from core.errors import ToolError
from core.notes import NoteService
from core.reminders import ReminderService
from core.today import run_command
from services import note_store, reminder_store, reminder_time as rt
from tests.helpers import FakeClock, tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase
import tests.test_bale_menu as bm
from utils import limits

TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 24, 7, 30, tzinfo=TEHRAN)      # Thursday 3 Dey 1405


def at(hour, minute=0, day=24):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TEHRAN)


class TodayTestCase(unittest.TestCase):
    def setUp(self):
        self.notes = NoteService(note_store.MemoryStore())
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        patchers = [
            mock.patch.object(notes, "service", self.notes), mock.patch.object(reminders, "service", self.reminders),
            mock.patch.object(rt, "get_tz", return_value=TEHRAN), mock.patch.object(review, "rng", random.Random(1)),
            mock.patch.object(config, "NOTE_MAX_PER_CHAT", 100), mock.patch.object(config, "REMINDER_MAX_PENDING", 100),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(limits.set_unlimited, False)

    def run_cmd(self, cmd, arg="", chat=1, platform="tg"):
        runner = review.run_command if cmd in review.COMMANDS else run_command
        return runner(platform, chat, cmd, arg)

    def remind(self, due, text, chat=1, repeat=None):
        return self.reminders.add("tg", chat, due, text, repeat=repeat)


class TodayPageTests(TodayTestCase):
    def test_the_header_has_weekday_jalali_and_gregorian_date(self):
        out = self.run_cmd("today")
        self.assertTrue(out.startswith("☀️ امروز پنجشنبه ۱۴۰۵/۱۰/۰۳ (۲۰۲۶-۱۲-۲۴)\n"), out)

    def test_the_date_follows_the_configured_zone_not_utc(self):
        # 00:30 Tehran on the 24th is still the 23rd in UTC
        self.reminders.clock = FakeClock(at(0, 30).timestamp())
        self.assertIn("۱۴۰۵/۱۰/۰۳ (۲۰۲۶-۱۲-۲۴)", self.run_cmd("today"))

    def test_todays_reminders_are_listed_in_time_order_with_persian_digits(self):
        self.remind(at(18, 30), "جلسه")
        self.remind(at(9, 5), "قرص")
        out = self.run_cmd("today")
        self.assertIn("⏰ یادآورهای امروز (۲):\n۰۹:۰۵ · قرص\n۱۸:۳۰ · جلسه", out)

    def test_other_days_and_other_chats_are_left_out(self):
        self.remind(at(9), "برای امروز")
        self.remind(at(10, day=25), "برای فردا")
        self.remind(at(11), "مال دیگری", chat=2)
        out = self.run_cmd("today")
        self.assertIn("برای امروز", out)
        self.assertNotIn("برای فردا", out)
        self.assertNotIn("دیگری", out)

    def test_the_day_boundaries_in_the_local_zone(self):
        self.reminders.clock = FakeClock(at(0, 1).timestamp())
        self.remind(at(0, 2), "اول روز")
        self.remind(at(23, 59), "آخر روز")
        self.remind(at(0, 0, day=25), "فردا صبح")
        out = self.run_cmd("today")
        self.assertIn("اول روز", out)
        self.assertIn("آخر روز", out)
        self.assertNotIn("فردا صبح", out)

    def test_no_reminders_says_so(self):
        self.assertIn("⏰ امروز یادآوری ندارید.", self.run_cmd("today"))

    def test_a_long_reminder_is_cut_and_many_are_summarised(self):
        for i in range(10):
            self.remind(at(8, i), f"کار {i}")
        out = self.run_cmd("today")
        self.assertIn("(۱۰)", out)
        self.assertIn("کار 7", out)
        self.assertNotIn("کار 8", out)
        self.assertIn("و ۲ مورد دیگر:\n`/reminders`", out)

    def test_a_long_reminder_text_is_cut(self):
        self.remind(at(20), "ک" * 300)
        out = self.run_cmd("today")
        line = [ln for ln in out.splitlines() if "ک" in ln][0]
        self.assertTrue(line.endswith("…"))
        self.assertLess(len(line), 100)

    def test_the_nudges_themselves_are_not_listed(self):
        self.notes.add("tg", 1, "x")
        self.run_cmd("today_daily", "7:30")
        self.run_cmd("review_daily", "21:00")
        self.assertIn("امروز یادآوری ندارید", self.run_cmd("today"))

    def test_a_repeating_reminder_of_yours_is_listed_when_due_today(self):
        self.remind(at(20), "ورزش", repeat="d@20:00")
        self.assertIn("۲۰:۰۰ · ورزش", self.run_cmd("today"))

    def test_one_note_is_offered_and_without_notes_the_section_is_absent(self):
        self.assertNotIn("📝", self.run_cmd("today"))
        self.notes.add("tg", 1, "نکته‌ی تست")
        out = self.run_cmd("today")
        self.assertIn("📝 یک یادداشت برای مرور:\n۱ · ", out)
        self.assertIn("نکته‌ی تست", out)

    def test_the_note_is_random_and_cut(self):
        for i in range(20):
            self.notes.add("tg", 1, f"نکته {i}")
        picked = set()
        for seed in range(15):
            with mock.patch.object(review, "rng", random.Random(seed)):
                picked.add(self.run_cmd("today").split("نکته ")[1][:2])
        self.assertGreater(len(picked), 3)
        self.notes.add("tg", 1, "ک" * 1000)
        with mock.patch.object(review.rng, "choice", side_effect=lambda rows: rows[0]):
            body = [ln for ln in self.run_cmd("today").splitlines() if ln.startswith("ک")][0]
        self.assertEqual(len(body), today.NOTE_CHARS)
        self.assertTrue(body.endswith("…"))

    def test_a_note_of_another_chat_never_shows(self):
        self.notes.add("tg", 2, "راز دیگران")
        self.assertNotIn("راز", self.run_cmd("today"))

    def test_each_chat_sees_its_own_data_only(self):
        self.notes.add("tg", 1, "یادداشت اولی")
        self.remind(at(9), "یادآور اولی", chat=1)
        self.notes.add("tg", 2, "یادداشت دومی")
        self.remind(at(10), "یادآور دومی", chat=2)
        second = self.run_cmd("today", chat=2)
        self.assertIn("یادداشت دومی", second)
        self.assertIn("یادآور دومی", second)
        self.assertNotIn("اولی", second)
        first = self.run_cmd("today", chat=1)
        self.assertIn("اولی", first)
        self.assertNotIn("دومی", first)
        self.assertNotIn("اولی", self.run_cmd("today", chat=3))

    def test_the_page_ends_with_the_review_command_on_its_own_line(self):
        self.assertTrue(self.run_cmd("today").endswith("مرور بیشتر:\n`/review`"))

    def test_a_broken_part_becomes_one_line_not_a_broken_page(self):
        self.notes.add("tg", 1, "x")
        with mock.patch.object(self.reminders, "list", side_effect=ToolError("down")):
            out = self.run_cmd("today")
        self.assertIn("⏰ یادآورها الان در دسترس نیست.", out)
        self.assertIn("📝 یک یادداشت", out)
        with mock.patch.object(self.notes.store, "list", side_effect=note_store.StoreError("x")):
            out = self.run_cmd("today")
        self.assertIn("📝 یادداشت‌ها الان در دسترس نیست.", out)
        self.assertIn("⏰ امروز یادآوری ندارید.", out)

    def test_errors_never_escape(self):
        with mock.patch.object(self.reminders, "now", side_effect=RuntimeError("secret")), self.assertLogs("core.today", "ERROR"):
            self.assertEqual(self.run_cmd("today"), "خطا در ساختن برنامه‌ی امروز؛ دوباره امتحان کنید.")

    def test_commands_are_on_their_own_line_in_backticks(self):
        self.notes.add("tg", 1, "x")
        for out in (self.run_cmd("today"), self.run_cmd("today_daily", ""), self.run_cmd("today_daily", "9:99")):
            for line in out.splitlines():
                if "/today" in line or "/review" in line or "/reminders" in line:
                    self.assertTrue(line.startswith("`/") and line.endswith("`"), line)


class TodayDailyTests(TodayTestCase):
    def rows(self, chat=1):
        return self.reminders.list("tg", chat)

    def test_it_creates_a_daily_repeating_reminder_ending_in_the_command(self):
        out = self.run_cmd("today_daily", "7:30")
        self.assertIn("✅ یادآور ۱ ثبت شد", out)
        row, = self.rows()
        self.assertEqual(row.repeat, "d@07:30")
        self.assertTrue(row.text.endswith("\n`/today`"))

    def test_it_works_without_any_notes(self):
        self.run_cmd("today_daily", "7:30")
        self.assertEqual(len(self.rows()), 1)

    def test_bad_times_show_the_usage_and_create_nothing(self):
        for arg in ("", "24:00", "7:60", "7", "صبح"):
            with self.subTest(arg=arg):
                self.assertEqual(self.run_cmd("today_daily", arg), today.DAILY_USAGE)
        self.assertEqual(self.rows(), [])

    def test_a_new_time_replaces_and_off_removes_only_this_nudge(self):
        self.notes.add("tg", 1, "x")
        self.run_cmd("review_daily", "21:00")
        self.remind(at(15), "قرص")
        self.run_cmd("today_daily", "7:30")
        self.run_cmd("today_daily", "8:00")
        self.assertEqual(sorted(r.repeat or "" for r in self.rows()), ["", "d@08:00", "d@21:00"])
        self.assertEqual(self.run_cmd("today_daily", "off"), "🔕 پیام صبحگاهی خاموش شد.")
        self.assertEqual(sorted(r.repeat or "" for r in self.rows()), ["", "d@21:00"])
        self.assertEqual(self.run_cmd("today_daily", "off"), "پیام صبحگاهی روشن نبود.")

    def test_the_review_nudge_is_not_removed_by_the_morning_off_and_the_reverse(self):
        self.notes.add("tg", 1, "x")
        self.run_cmd("today_daily", "7:30")
        self.run_cmd("review_daily", "21:00")
        self.run_cmd("review_daily", "off")
        self.assertEqual([r.repeat for r in self.rows()], ["d@07:30"])

    def test_other_chats_are_untouched(self):
        self.run_cmd("today_daily", "7:30", chat=1)
        self.run_cmd("today_daily", "7:30", chat=2)
        self.run_cmd("today_daily", "off", chat=1)
        self.assertEqual(len(self.rows(chat=2)), 1)


class TelegramTodayTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.notes = NoteService(note_store.MemoryStore())
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(notes, "service", self.notes), mock.patch.object(reminders, "service", self.reminders),
                        mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_command_is_free_of_the_rate_limit_and_commands_are_copyable(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.app.on_today(tg_message(text="/today"))
        self.assertEqual(len(self.replies()), 3)
        self.assertIn("<code>/review</code>", self.replies()[0])

    def test_daily_through_the_adapter(self):
        self.app.on_today(tg_message(text="/today_daily 7:30"))
        self.assertEqual(self.reminders.list("tg", 1)[0].repeat, "d@07:30")

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_today(tg_message(user=111, text="/today"))
        self.assertEqual(self.replies(), [])

    def test_the_menu_buttons(self):
        from tests.test_menu import tg_call
        self.app.on_tool_callback(tg_call("t:today"))
        self.assertIn("☀️ امروز", self.replies()[-1])
        self.app.on_tool_callback(tg_call("t:today_daily"))
        self.assertEqual(self.app._session(1).pending_tool, "today_daily")
        self.app.on_text(tg_message(text="7:30"))
        self.assertEqual(self.app._session(1).pending_tool, "")
        self.assertEqual(self.reminders.list("tg", 1)[0].repeat, "d@07:30")

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertTrue({"today", "today_daily"} <= registered)


class BaleTodayTests(BaleTestCase):
    def setUp(self):
        super().setUp()
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(reminders, "service", self.reminders), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_today_through_handle_message_without_backticks(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/today"))
        self.assertIn("☀️ امروز", self.texts()[0])
        self.assertNotIn("`", self.texts()[0])


class BaleTodayMenuTests(bm.BaleMenuCase):
    def setUp(self):
        super().setUp()
        self.reminders = ReminderService(reminder_store.MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(reminders, "service", self.reminders), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_buttons(self):
        self.app.handle_callback(bm.cb("t:today"))
        self.assertIn("☀️ امروز", self.texts()[-1])
        self.app.handle_callback(bm.cb("t:today_daily"))
        self.assertEqual(self.session().pending_tool, "today_daily")
        self.app.handle_message(bm.msg("7:30"))
        self.assertEqual(self.reminders.list("bale", bm.CHAT)[0].repeat, "d@07:30")

    def test_the_reminders_page_has_the_buttons(self):
        self.app.handle_callback(bm.cb("m:rem"))
        buttons = [b["callback_data"] for b in self.buttons(self.of("editMessageText")[0]["reply_markup"])]
        self.assertIn("t:today", buttons)
        self.assertIn("t:today_daily", buttons)


if __name__ == "__main__":
    unittest.main()
