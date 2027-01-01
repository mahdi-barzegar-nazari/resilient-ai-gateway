"""/remind: reading the time, the stores, the delivery loop and both adapters."""
import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

import config
from core import reminders
from core.errors import ToolError
from core.reminders import ReminderService, run_command
from services import reminder_store, reminder_time as rt
from services.reminder_store import MemoryStore, StoreError, SupabaseStore, make_store
from tests.helpers import FakeClock, make_api_error, tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase

TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 13, 15, 16, tzinfo=TEHRAN)  # Sunday 22 Azar 1405, 15:16 in Tehran


def at(*args):
    return dt.datetime(*args, tzinfo=TEHRAN)


class Refused(RuntimeError):
    def __init__(self, error_code, description):
        super().__init__(description)
        self.error_code = error_code


class JalaliTests(unittest.TestCase):
    def test_known_dates(self):
        cases = {
            (2026, 3, 21): (1405, 1, 1), (2026, 12, 22): (1405, 10, 1), (2026, 12, 13): (1405, 9, 22),
            (2025, 3, 21): (1404, 1, 1), (2025, 3, 20): (1403, 12, 30), (2024, 3, 20): (1403, 1, 1),
        }
        for gregorian, jalali in cases.items():
            with self.subTest(gregorian=gregorian):
                self.assertEqual(rt.gregorian_to_jalali(*gregorian), jalali)
                self.assertEqual(rt.jalali_to_gregorian(*jalali), gregorian)

    def test_every_day_for_a_century_round_trips(self):
        day = dt.date(1990, 1, 1)
        while day < dt.date(2090, 1, 1):
            self.assertEqual(rt.jalali_to_gregorian(*rt.gregorian_to_jalali(day.year, day.month, day.day)), (day.year, day.month, day.day))
            day += dt.timedelta(days=1)


class ParseTests(unittest.TestCase):
    def parse(self, arg, now=NOW):
        return rt.parse_when(arg, now)

    def test_relative_times(self):
        cases = {
            "30m تماس": (30, "تماس"), "2h قرص": (120, "قرص"), "1d x": (1440, "x"), "1w x": (10080, "x"),
            "10 دقیقه دیگه آب": (10, "آب"), "2 ساعت دیگر جلسه": (120, "جلسه"), "۵ دقیقه بعد چای": (5, "چای"),
            "1h30m نهار": (90, "نهار"), "2 ساعت و 30 دقیقه نهار": (150, "نهار"), "in 2 hours call": (120, "call"),
            "after 15 min tea": (15, "tea"), "بعد از 3 روز بیمه": (3 * 1440, "بیمه"), "1.5h x": (90, "x"),
        }
        for arg, (minutes, text) in cases.items():
            with self.subTest(arg=arg):
                due, rest = self.parse(arg)
                self.assertEqual(due, NOW + dt.timedelta(minutes=minutes))
                self.assertEqual(rest, text)

    def test_a_clock_time_later_today_or_tomorrow(self):
        self.assertEqual(self.parse("18:30 جلسه"), (at(2026, 12, 13, 18, 30), "جلسه"))
        self.assertEqual(self.parse("ساعت 9:00 صبحانه"), (at(2026, 12, 14, 9, 0), "صبحانه"))  # already past today: tomorrow
        self.assertEqual(self.parse("۱۸:۳۰ جلسه")[0], at(2026, 12, 13, 18, 30))

    def test_day_words(self):
        self.assertEqual(self.parse("فردا 9:00 تحویل")[0], at(2026, 12, 14, 9, 0))
        self.assertEqual(self.parse("پس فردا 8:15 x")[0], at(2026, 12, 15, 8, 15))
        self.assertEqual(self.parse("tomorrow 07:00 x")[0], at(2026, 12, 14, 7, 0))
        self.assertEqual(self.parse("امروز 23:00 x")[0], at(2026, 12, 13, 23, 0))

    def test_period_words(self):
        cases = {"ساعت 8 شب x": (20, 0), "ساعت 8 صبح x": (8, 0), "ساعت 5 عصر x": (17, 0), "ساعت 12 ظهر x": (12, 0),
                 "ساعت 1 ظهر x": (13, 0), "ساعت 11 pm x": (23, 0), "ساعت 12 شب x": (0, 0), "at 7:30 am x": (7, 30)}
        for arg, (hour, minute) in cases.items():
            with self.subTest(arg=arg):
                due = self.parse(arg)[0]
                self.assertEqual((due.hour, due.minute), (hour, minute))
                self.assertGreater(due, NOW)

    def test_dates_gregorian_and_jalali(self):
        self.assertEqual(self.parse("2026-12-26 18:30 تولد"), (at(2026, 12, 26, 18, 30), "تولد"))
        self.assertEqual(self.parse("1405/10/05 18:30 تولد"), (at(2026, 12, 26, 18, 30), "تولد"))
        self.assertEqual(self.parse("۱۴۰۵/۱۰/۰۵ ۱۸:۳۰ تولد")[0], at(2026, 12, 26, 18, 30))

    def test_bad_input_has_a_message(self):
        for arg in ("", "   ", "سلام دنیا", "3 سیب بخر", "25:00 x", "ساعت 13 شب x", "ساعت 0 عصر x", "18:75 x", "1405/13/01 18:30 x",
                    "1405/07/31 18:30 x", "1404/12/30 10:00 x", "2026-02-30 10:00 x", "30s x", "0m x"):
            with self.subTest(arg=arg), self.assertRaises(rt.WhenError):
                self.parse(arg)

    def test_a_time_in_the_past_is_refused(self):
        for arg in ("2026-12-01 10:00 x", "امروز 10:00 x"):
            with self.subTest(arg=arg), self.assertRaises(rt.WhenError):
                self.parse(arg)

    def test_the_text_may_be_empty_here_and_is_checked_later(self):
        self.assertEqual(self.parse("30m")[1], "")

    def test_formatting(self):
        self.assertEqual(rt.format_when(at(2026, 12, 26, 18, 30)), "شنبه ۱۴۰۵/۱۰/۰۵ (۲۰۲۶-۱۲-۲۶) ساعت ۱۸:۳۰")
        self.assertEqual(rt.format_delta(30), "۱ دقیقه")
        self.assertEqual(rt.format_delta(2 * 3600 + 10 * 60), "۲ ساعت و ۱۰ دقیقه")
        self.assertEqual(rt.format_delta(86400 + 3600), "۱ روز و ۱ ساعت")

    def test_the_time_zone_falls_back_to_tehran(self):
        with mock.patch.object(config, "REMINDER_TZ", "Nowhere/Land"):
            self.assertEqual(rt.get_tz(), TEHRAN)


class FakeHttp:
    """Stands in for ``requests``: records calls and answers from a queue."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def reply(data=None, status=200, text=""):
    return SimpleNamespace(status_code=status, json=lambda: data, text=text)


ROW = {"id": 7, "platform": "tg", "chat_id": 1, "due_at": "2026-12-14T08:00:00+00:00", "text": "x"}


class SupabaseStoreTests(unittest.TestCase):
    def store(self, *answers):
        self.http = FakeHttp(*answers)
        return SupabaseStore("https://p.supabase.co", "sb_secret_KEY123", session=self.http)

    def test_load_reads_the_rows(self):
        rows = self.store(reply([ROW, dict(ROW, id=8, due_at="2026-12-14T08:00:00Z")])).load()
        self.assertEqual([r.id for r in rows], [7, 8])
        self.assertEqual(rows[0].due, dt.datetime(2026, 12, 14, 8, 0, tzinfo=dt.timezone.utc))
        method, url, kwargs = self.http.calls[0]
        self.assertEqual((method, url), ("GET", "https://p.supabase.co/rest/v1/reminders"))
        self.assertEqual(kwargs["headers"]["apikey"], "sb_secret_KEY123")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sb_secret_KEY123")
        self.assertIn("timeout", kwargs)

    def test_add_posts_utc_and_returns_the_row_with_its_id(self):
        row = self.store(reply([ROW], status=201)).add("tg", 1, at(2026, 12, 14, 11, 30), "x")
        self.assertEqual(row.id, 7)
        _, _, kwargs = self.http.calls[0]
        self.assertEqual(kwargs["json"], {"platform": "tg", "chat_id": 1, "due_at": "2026-12-14T08:00:00+00:00", "text": "x"})
        self.assertEqual(kwargs["headers"]["Prefer"], "return=representation")

    def test_delete_filters_by_id(self):
        self.store(reply(status=204)).delete(7)
        method, _, kwargs = self.http.calls[0]
        self.assertEqual((method, kwargs["params"]), ("DELETE", {"id": "eq.7"}))

    def test_errors_never_carry_the_key(self):
        cases = [requests.ConnectionError("boom sb_secret_KEY123"), reply(status=401, text="bad key sb_secret_KEY123"), reply({"x": 1})]
        for answer in cases:
            with self.subTest(answer=type(answer).__name__), mock.patch.object(config, "SUPABASE_KEY", "sb_secret_KEY123"):
                with self.assertRaises(StoreError) as ctx:
                    self.store(answer).load()
                self.assertNotIn("sb_secret_KEY123", str(ctx.exception))

    def test_a_row_without_an_id_is_an_error(self):
        with self.assertRaises(StoreError):
            self.store(reply([{"platform": "tg"}], status=201)).add("tg", 1, at(2026, 12, 14, 11, 30), "x")


class MakeStoreTests(unittest.TestCase):
    def test_memory_without_both_values(self):
        for url, key in (("", ""), ("https://p.supabase.co", ""), ("", "k")):
            with mock.patch.object(config, "SUPABASE_URL", url), mock.patch.object(config, "SUPABASE_KEY", key):
                self.assertIsInstance(make_store(), MemoryStore)

    def test_supabase_with_both(self):
        with mock.patch.object(config, "SUPABASE_URL", "https://p.supabase.co"), mock.patch.object(config, "SUPABASE_KEY", "k"):
            self.assertIsInstance(make_store(), SupabaseStore)

    def test_a_plain_http_url_is_never_used_with_the_key(self):
        with mock.patch.object(config, "SUPABASE_URL", "http://p.supabase.co"), mock.patch.object(config, "SUPABASE_KEY", "k"):
            self.assertIsInstance(make_store(), MemoryStore)

    def test_the_key_is_redacted_from_logs_and_errors(self):
        from utils.security import redact_secrets
        with mock.patch.object(config, "SUPABASE_KEY", "sb_secret_KEY123"):
            self.assertEqual(redact_secrets("x sb_secret_KEY123 y"), "x *** y")


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(NOW.timestamp())
        self.store = MemoryStore()
        self.svc = ReminderService(self.store, self.clock)
        self.sent = []
        self.svc.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        for patcher in (mock.patch.object(rt, "get_tz", return_value=TEHRAN),
                        mock.patch.object(config, "REMINDER_MAX_PENDING", 3)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, minutes=10, text="x", chat=1, platform="tg"):
        return self.svc.add(platform, chat, NOW + dt.timedelta(minutes=minutes), text)


class ServiceTests(ServiceTestCase):
    def test_add_list_remove(self):
        a, b = self.add(30, "b"), self.add(10, "a")
        self.assertEqual([r.text for r in self.svc.list("tg", 1)], ["a", "b"])
        self.assertTrue(self.svc.remove("tg", 1, a.id))
        self.assertFalse(self.svc.remove("tg", 1, a.id))
        self.assertEqual([r.id for r in self.svc.list("tg", 1)], [b.id])

    def test_a_chat_sees_and_removes_only_its_own(self):
        mine, other = self.add(chat=1), self.add(chat=2)
        self.assertEqual(self.svc.list("tg", 2), [other])
        self.assertFalse(self.svc.remove("tg", 1, other.id))
        self.assertFalse(self.svc.remove("bale", 1, mine.id))
        self.assertEqual(self.svc.list("tg", 2), [other])

    def test_limits(self):
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW - dt.timedelta(minutes=1), "x")
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW + dt.timedelta(days=400), "x")
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW + dt.timedelta(minutes=5), "   ")
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW + dt.timedelta(minutes=5), "x" * (config.REMINDER_MAX_CHARS + 1))
        for _ in range(3):
            self.add()
        with self.assertRaises(ToolError):
            self.add()
        self.add(chat=2)  # the cap is per chat

    def test_remove_all(self):
        self.add(), self.add(), self.add(chat=2)
        self.assertEqual(self.svc.remove_all("tg", 1), 2)
        self.assertEqual(self.svc.list("tg", 1), [])
        self.assertEqual(len(self.svc.list("tg", 2)), 1)

    def test_a_reminder_is_sent_when_due_and_only_once(self):
        row = self.add(10, "دارو")
        self.assertEqual(self.svc.tick(), 0)
        self.clock.advance(9 * 60)
        self.assertEqual(self.svc.tick(), 0)
        self.clock.advance(70)
        self.assertEqual(self.svc.tick(), 1)
        self.assertEqual(self.sent, [(1, "⏰ یادآوری: دارو")])
        self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(self.store.load(), [])
        self.assertEqual(self.svc.list("tg", 1), [])
        self.assertNotIn(row.id, self.svc._pending)

    def test_a_late_reminder_says_so(self):
        self.add(10, "دارو")
        self.clock.advance(3 * 3600)
        self.svc.tick()
        self.assertIn("تأخیر", self.sent[0][1])
        self.assertIn("۲ ساعت و ۵۰ دقیقه", self.sent[0][1])

    def test_waiting_reminders_survive_a_restart(self):
        self.add(10, "دارو")
        fresh = ReminderService(self.store, self.clock)  # the same store, a new process
        fresh.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        self.clock.advance(20 * 60)
        self.assertEqual(fresh.tick(), 1)
        self.assertIn("تأخیر", self.sent[0][1])

    def fail_with(self, error):
        send = mock.Mock(side_effect=error)
        self.svc.register_sender("tg", send)
        return send

    def run_for(self, seconds, step=20):
        for _ in range(int(seconds // step)):
            self.clock.advance(step)
            self.svc.tick()

    def test_a_chat_that_refuses_for_good_is_dropped_after_a_few_tries(self):
        self.add(1)
        send = self.fail_with(Refused(403, "Forbidden: bot was blocked by the user"))
        self.run_for(3600)
        self.assertEqual(send.call_count, reminders.MAX_SEND_ATTEMPTS)
        self.assertEqual(self.svc.list("tg", 1), [])
        self.assertEqual(self.store.load(), [])

    def test_a_short_outage_does_not_lose_a_reminder(self):
        self.add(1)
        self.fail_with(ConnectionError("down"))
        self.run_for(3 * 3600)
        self.assertEqual(len(self.svc.list("tg", 1)), 1)
        self.svc.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        self.run_for(reminders.RETRY_MAX_SECONDS)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ارسال در زمان خودش ممکن نشد", self.sent[0][1])
        self.assertEqual(self.store.load(), [])

    def test_the_pause_between_tries_grows_and_is_bounded(self):
        self.add(1)
        send = self.fail_with(ConnectionError("down"))
        self.run_for(3600)
        self.assertLess(send.call_count, 12)   # not one try every 20 seconds (180 of them)
        before = send.call_count
        self.run_for(3600)
        self.assertGreaterEqual(send.call_count - before, 3)

    def test_a_one_off_reminder_is_given_up_after_the_retry_hours(self):
        self.add(1)
        self.fail_with(ConnectionError("down"))
        with mock.patch.object(config, "REMINDER_RETRY_HOURS", 2):
            self.run_for(3600)
            self.assertEqual(len(self.svc.list("tg", 1)), 1)
            self.run_for(2 * 3600)
        self.assertEqual(self.store.load(), [])

    def test_what_counts_as_permanent(self):
        self.assertTrue(reminders.is_permanent(Refused(403, "Forbidden")))
        self.assertTrue(reminders.is_permanent(Refused(400, "Bad Request: chat not found")))
        self.assertFalse(reminders.is_permanent(Refused(400, "Bad Request: something odd")))
        self.assertFalse(reminders.is_permanent(Refused(429, "Too Many Requests")))
        self.assertFalse(reminders.is_permanent(Refused(502, "Bad Gateway")))
        self.assertFalse(reminders.is_permanent(RuntimeError("blocked")))

    def test_a_missing_sender_counts_as_a_failed_send(self):
        self.svc.add("bale", 5, NOW + dt.timedelta(minutes=1), "x")
        self.clock.advance(120)
        self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(len(self.svc.list("bale", 5)), 1)

    def test_a_sent_reminder_is_not_resent_while_the_store_delete_keeps_failing(self):
        self.add(1)
        self.clock.advance(120)
        with mock.patch.object(self.store, "delete", side_effect=StoreError("down")):
            self.assertEqual(self.svc.tick(), 1)
            self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.svc.list("tg", 1), [])  # no longer shown
        self.svc.tick()  # the store is back: the delete is retried
        self.assertEqual(self.store.load(), [])

    def test_the_loop_survives_a_store_that_is_down_at_start(self):
        store = mock.Mock(persistent=True)
        store.load.side_effect = [StoreError("down"), [reminder_store.Reminder(3, "tg", 1, NOW.astimezone(dt.timezone.utc), "x")]]
        svc = ReminderService(store, self.clock)
        svc.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        with self.assertRaises(ToolError):
            svc.list("tg", 1)
        self.assertEqual(svc.tick(), 1)  # the second load works and the reminder is due

    def test_store_errors_become_user_messages(self):
        with mock.patch.object(self.store, "add", side_effect=StoreError("sb_secret leaked?")):
            with self.assertRaises(ToolError) as ctx:
                self.add()
        self.assertEqual(str(ctx.exception), reminders.STORE_DOWN_TEXT)
        row = self.add()
        with mock.patch.object(self.store, "delete", side_effect=StoreError("down")), self.assertRaises(ToolError):
            self.svc.remove("tg", 1, row.id)
        self.assertEqual(len(self.svc.list("tg", 1)), 1)

    def test_start_runs_a_daemon_thread_once(self):
        with mock.patch("core.reminders.threading.Thread") as thread:
            self.svc.start()
            self.svc.start()
        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs["daemon"])


class CommandTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(reminders, "service", self.svc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cmd(self, cmd, arg=""):
        return run_command("tg", 1, cmd, arg)

    def test_set_confirms_with_time_and_a_persistence_warning(self):
        out = self.run_cmd("remind", "2h قرص")
        self.assertIn("✅ یادآور ۱ ثبت شد", out)
        self.assertIn("ساعت ۱۷:۱۶", out)
        self.assertIn("۲ ساعت دیگر", out)
        self.assertIn("📝 قرص", out)
        self.assertIn(reminders.NOT_PERSISTENT_NOTE, out)

    def test_no_warning_with_a_persistent_store(self):
        self.store.persistent = True
        self.assertNotIn(reminders.NOT_PERSISTENT_NOTE, self.run_cmd("remind", "2h قرص"))

    def test_set_errors_are_replies_not_exceptions(self):
        self.assertIn("روش استفاده", self.run_cmd("remind", ""))
        self.assertIn("متن یادآوری", self.run_cmd("remind", "30m"))
        self.assertIn("زمان را نفهمیدم", self.run_cmd("remind", "blah blah"))
        self.assertIn("گذشته", self.run_cmd("remind", "2026-01-01 10:00 x"))

    def test_list_and_delete(self):
        self.assertEqual(self.run_cmd("reminders"), reminders.NO_REMINDERS)
        self.run_cmd("remind", "30m اول")
        self.run_cmd("remind", "فردا 9:00 دوم")
        listing = self.run_cmd("reminders")
        self.assertIn("(۲)", listing)
        self.assertLess(listing.index("اول"), listing.index("دوم"))
        self.assertIn("🗑️", self.run_cmd("remind_del", "#1"))
        self.assertIn("🗑️", self.run_cmd("remind_del", "۲"))
        self.assertEqual(self.run_cmd("reminders"), reminders.NO_REMINDERS)
        self.assertIn("نیست", self.run_cmd("remind_del", "99"))
        self.assertEqual(self.run_cmd("remind_del", ""), reminders.DEL_USAGE)
        self.assertEqual(self.run_cmd("remind_del", "abc"), reminders.DEL_USAGE)

    def test_delete_all(self):
        self.run_cmd("remind", "30m a")
        self.run_cmd("remind", "40m b")
        self.assertEqual(self.run_cmd("remind_del", "ALL"), "۲ یادآور حذف شد.")
        self.assertEqual(self.run_cmd("remind_del", "all"), reminders.NO_REMINDERS)

    def test_long_texts_are_shortened_in_the_list_only(self):
        self.run_cmd("remind", "30m " + "ا" * 300)
        self.assertIn("…", self.run_cmd("reminders"))

    def test_an_unexpected_error_is_a_generic_reply(self):
        with mock.patch.object(self.svc, "add", side_effect=RuntimeError("secret")):
            out = self.run_cmd("remind", "30m x")
        self.assertNotIn("secret", out)


class TelegramReminderTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.svc = ReminderService(MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(reminders, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_work_and_are_free_of_the_rate_limit(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.app.on_reminder(tg_message(text="/remind 30m تست"))
        self.assertEqual(len(self.svc.list("tg", 1)), 3)
        self.assertTrue(all("ثبت شد" in t for t in self.replies()))

    def test_list_and_delete_through_the_adapter(self):
        self.app.on_reminder(tg_message(text="/remind 30m تست"))
        self.app.on_reminder(tg_message(text="/reminders"))
        self.assertIn("تست", self.replies()[-1])
        self.app.on_reminder(tg_message(text="/remind_del 1"))
        self.assertIn("حذف شد", self.replies()[-1])

    def test_chats_do_not_see_each_other(self):
        self.app.on_reminder(tg_message(chat=1, text="/remind 30m a"))
        self.app.on_reminder(tg_message(chat=2, text="/reminders"))
        self.assertEqual(self.replies()[-1], "یادآور فعالی ندارید. برای ساختن:\n<code>/remind 30m متن</code>")

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_reminder(tg_message(user=111, text="/remind 30m a"))
        self.assertEqual(self.svc.list("tg", 1), [])
        self.assertEqual(self.replies(), [])

    def test_the_delivery_hook_sends_a_copyable_stop_command_and_lets_errors_through(self):
        self.app.send_reminder(5, "⏰ یادآوری: <b>x</b>\nتوقف:\n`/remind_del ۱`")
        sent = self.rec.of("send_message")[0]
        self.assertEqual(sent[1], (5, "⏰ یادآوری: &lt;b&gt;x&lt;/b&gt;\nتوقف:\n<code>/remind_del ۱</code>"))
        self.assertEqual(sent[2]["parse_mode"], "HTML")
        with mock.patch.object(self.app.bot, "send_message", side_effect=RuntimeError("blocked")), self.assertRaises(RuntimeError):
            self.app.send_reminder(5, "x")

    def test_the_delivery_hook_falls_back_to_plain_text_when_html_is_refused(self):
        calls = []

        def send(chat_id, text, **kwargs):
            calls.append((text, kwargs))
            if kwargs.get("parse_mode"):
                raise make_api_error()

        with mock.patch.object(self.app.bot, "send_message", side_effect=send):
            self.app.send_reminder(5, "تست\n`/remind_del ۱`")
        self.assertEqual(calls[-1], ("تست\n/remind_del ۱", {}))

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertTrue({"remind", "reminders", "remind_del"} <= registered)


class BaleReminderTests(BaleTestCase):
    def setUp(self):
        super().setUp()
        self.svc = ReminderService(MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(reminders, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_through_handle_message(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/remind 30m تست"))
        self.app.handle_message(message(text="/reminders"))
        self.assertIn("ثبت شد", self.texts()[0])
        self.assertIn("تست", self.texts()[1])
        self.assertEqual(len(self.svc.list("bale", 60)), 1)

    def test_bale_shows_commands_on_their_own_line_without_backticks(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/reminders"))
        self.assertEqual(self.texts()[0], "یادآور فعالی ندارید. برای ساختن:\n/remind 30m متن")

    def test_the_delivery_hook_raises_on_failure(self):
        ok = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True})
        with mock.patch("bot.bale_handler.requests.post", return_value=ok) as post:
            self.app.send_reminder(60, "x")
        self.assertTrue(post.call_args.args[0].endswith("/sendMessage"))
        self.assertEqual(post.call_args.kwargs["json"], {"chat_id": 60, "text": "x"})
        with mock.patch("bot.bale_handler.requests.post", return_value=ok) as post:
            self.app.send_reminder(60, "توقف:\n`/remind_del ۱`")
        self.assertEqual(post.call_args.kwargs["json"]["text"], "توقف:\n/remind_del ۱")
        refused = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": False})
        with mock.patch("bot.bale_handler.requests.post", return_value=refused), self.assertRaises(RuntimeError):
            self.app.send_reminder(60, "x")
        with mock.patch("bot.bale_handler.requests.post", side_effect=OSError("down")), self.assertRaises(OSError):
            self.app.send_reminder(60, "x")


class KeepAliveTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.store = mock.Mock(persistent=True)
        self.store.load.return_value = []
        self.svc = ReminderService(self.store, self.clock)

    def test_pings_once_per_interval(self):
        with mock.patch.object(config, "REMINDER_KEEPALIVE_HOURS", 12.0):
            self.svc.tick()
            self.svc.tick()
            self.assertEqual(self.store.ping.call_count, 1)
            self.clock.advance(11 * 3600)
            self.svc.tick()
            self.assertEqual(self.store.ping.call_count, 1)
            self.clock.advance(2 * 3600)
            self.svc.tick()
            self.assertEqual(self.store.ping.call_count, 2)

    def test_off_with_zero_and_for_a_memory_store(self):
        with mock.patch.object(config, "REMINDER_KEEPALIVE_HOURS", 0.0):
            self.svc.tick()
        self.store.ping.assert_not_called()
        memory = ReminderService(MemoryStore(), self.clock)
        with mock.patch.object(config, "REMINDER_KEEPALIVE_HOURS", 12.0), mock.patch.object(memory.store, "ping") as ping:
            memory.tick()
        ping.assert_not_called()

    def test_a_failing_ping_does_not_stop_delivery(self):
        self.store.ping.side_effect = StoreError("down")
        with mock.patch.object(config, "REMINDER_KEEPALIVE_HOURS", 12.0):
            self.assertEqual(self.svc.tick(), 0)
            self.assertEqual(self.store.load.call_count, 1)

    def test_the_supabase_ping_is_a_one_row_read(self):
        http = FakeHttp(reply([]))
        SupabaseStore("https://p.supabase.co", "k", session=http).ping()
        method, _, kwargs = http.calls[0]
        self.assertEqual((method, kwargs["params"]), ("GET", {"select": "id", "limit": 1}))


class RealThreadTests(unittest.TestCase):
    def test_the_background_thread_really_delivers(self):
        import threading
        import time
        got = threading.Event()
        svc = ReminderService(MemoryStore())
        svc.register_sender("tg", lambda chat, text: got.set())
        with mock.patch.object(config, "REMINDER_CHECK_SECONDS", 0.05):
            svc.start()
            svc.add("tg", 1, dt.datetime.fromtimestamp(time.time() + 0.3, dt.timezone.utc), "x")
            delivered = got.wait(3)
        svc.stop()
        self.assertTrue(delivered)
        self.assertEqual(svc.list("tg", 1), [])


class RepeatParseTests(unittest.TestCase):
    def parse(self, arg):
        with mock.patch.object(rt, "get_tz", return_value=TEHRAN):
            return rt.parse_request(arg, NOW)

    def test_daily(self):
        self.assertEqual(self.parse("هر روز 8:00 قرص"), (at(2026, 12, 14, 8, 0), "قرص", "d@08:00"))
        self.assertEqual(self.parse("هر روز 18:00 x")[0], at(2026, 12, 13, 18, 0))  # still ahead today
        self.assertEqual(self.parse("every day 8:00 pill"), (at(2026, 12, 14, 8, 0), "pill", "d@08:00"))
        self.assertEqual(self.parse("هر روز ساعت 8 شب x")[2], "d@20:00")
        self.assertEqual(self.parse("هر روز ۸:۰۰ x")[2], "d@08:00")

    def test_weekly_on_a_named_day(self):
        cases = {"هر شنبه 9:00 x": ("w5@09:00", at(2026, 12, 19, 9, 0)), "هر سه‌شنبه 7:30 x": ("w1@07:30", at(2026, 12, 15, 7, 30)),
                 "هر یکشنبه 20:00 x": ("w6@20:00", at(2026, 12, 13, 20, 0)), "هر یکشنبه 10:00 x": ("w6@10:00", at(2026, 12, 20, 10, 0)),
                 "هر چهارشنبه 8:00 x": ("w2@08:00", at(2026, 12, 16, 8, 0)), "هر پنجشنبه 8:00 x": ("w3@08:00", at(2026, 12, 17, 8, 0)),
                 "هر جمعه 8:00 x": ("w4@08:00", at(2026, 12, 18, 8, 0)), "هر دوشنبه 8:00 x": ("w0@08:00", at(2026, 12, 14, 8, 0)),
                 "every sat 9:00 x": ("w5@09:00", at(2026, 12, 19, 9, 0)), "every Monday 9:00 x": ("w0@09:00", at(2026, 12, 14, 9, 0))}
        for arg, (rule, due) in cases.items():
            with self.subTest(arg=arg):
                parsed_due, text, parsed_rule = self.parse(arg)
                self.assertEqual((parsed_rule, parsed_due, text), (rule, due, "x"))

    def test_every_week_means_today_s_weekday(self):
        due, text, rule = self.parse("هر هفته 9:00 x")
        self.assertEqual((rule, due), ("w6@09:00", at(2026, 12, 20, 9, 0)))

    def test_intervals(self):
        cases = {"هر 2 ساعت آب": (120, "آب"), "هر ساعت x": (60, "x"), "every 30 minutes x": (30, "x"), "هر 15 دقیقه x": (15, "x"),
                 "هر روز x": (1440, "x"), "every 3 days x": (4320, "x"), "هر هفته x": (10080, "x"), "هر 1.5 ساعت x": (90, "x")}
        for arg, (minutes, text) in cases.items():
            with self.subTest(arg=arg):
                due, parsed_text, rule = self.parse(arg)
                self.assertEqual((due, parsed_text, rule), (NOW + dt.timedelta(minutes=minutes), text, f"i@{minutes}"))

    def test_one_off_requests_pass_through(self):
        self.assertEqual(self.parse("30m x"), (NOW + dt.timedelta(minutes=30), "x", None))
        self.assertEqual(self.parse("فردا 9:00 x")[2], None)

    def test_bad_repeats(self):
        for arg in ("هر 5 دقیقه x", "هر ماه x", "هر شنبه x", "هر چیزی x", "هر 2.5 دقیقه x", "هر شب 9:00 x", "هر", "هر روز 25:00 x"):
            with self.subTest(arg=arg), self.assertRaises(rt.WhenError):
                self.parse(arg)

    def test_the_minimum_interval_is_configurable(self):
        with mock.patch.object(config, "REMINDER_MIN_REPEAT_MINUTES", 5):
            self.assertEqual(self.parse("هر 5 دقیقه x")[2], "i@5")


class RepeatRuleTests(unittest.TestCase):
    def test_descriptions(self):
        cases = {"d@08:00": "هر روز ساعت ۰۸:۰۰", "w5@09:00": "هر شنبه ساعت ۰۹:۰۰", "w0@07:30": "هر دوشنبه ساعت ۰۷:۳۰",
                 "i@120": "هر ۲ ساعت", "i@60": "هر ساعت", "i@45": "هر ۴۵ دقیقه", "i@1440": "هر روز", "i@4320": "هر ۳ روز",
                 "i@10080": "هر هفته"}
        for rule, text in cases.items():
            with self.subTest(rule=rule):
                self.assertEqual(rt.describe_repeat(rule), text)

    def test_next_daily_and_weekly(self):
        self.assertEqual(rt.next_occurrence("d@08:00", at(2026, 12, 13, 7, 0)), at(2026, 12, 13, 8, 0))
        self.assertEqual(rt.next_occurrence("d@08:00", at(2026, 12, 13, 8, 0)), at(2026, 12, 14, 8, 0))  # strictly after
        self.assertEqual(rt.next_occurrence("w5@09:00", at(2026, 12, 19, 9, 0)), at(2026, 12, 26, 9, 0))
        self.assertEqual(rt.next_occurrence("w5@09:00", at(2026, 12, 20, 9, 0)), at(2026, 12, 26, 9, 0))

    def test_the_interval_stays_on_its_grid(self):
        base = at(2026, 12, 13, 10, 0)
        self.assertEqual(rt.next_occurrence("i@120", base + dt.timedelta(minutes=5), base=base), base + dt.timedelta(hours=2))
        self.assertEqual(rt.next_occurrence("i@120", base + dt.timedelta(hours=5), base=base), base + dt.timedelta(hours=6))
        self.assertEqual(rt.next_occurrence("i@120", base + dt.timedelta(hours=4), base=base), base + dt.timedelta(hours=6))
        self.assertEqual(rt.next_occurrence("i@120", base), base + dt.timedelta(hours=2))

    def test_rule_validation(self):
        for good in ("d@08:00", "w6@23:59", "i@15"):
            self.assertTrue(rt.valid_rule(good), good)
        for bad in ("", "x", "d@", "d@25:00", "w9@08:00", "i@abc", "d@08"):
            self.assertFalse(rt.valid_rule(bad), bad)


class RepeatServiceTests(ServiceTestCase):
    def add_daily(self, text="قرص", chat=1):
        return self.svc.add("tg", chat, at(2026, 12, 14, 8, 0), text, repeat="d@08:00")

    def test_a_repeating_reminder_is_rescheduled_not_deleted(self):
        row = self.add_daily()
        self.clock.advance(17 * 3600)  # 2026-12-14 08:16 Tehran
        self.assertEqual(self.svc.tick(), 1)
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0][1]
        self.assertIn("🔁 هر روز ساعت ۰۸:۰۰", text)
        self.assertIn(f"/remind_del {rt.digits_fa(row.id)}", text)
        waiting = self.svc.list("tg", 1)
        self.assertEqual([r.id for r in waiting], [row.id])
        self.assertEqual(waiting[0].due, at(2026, 12, 15, 8, 0))
        self.assertEqual(self.store.load()[0].due, at(2026, 12, 15, 8, 0).astimezone(dt.timezone.utc))
        self.assertEqual(self.svc.tick(), 0)  # not again until tomorrow
        self.clock.advance(24 * 3600)
        self.assertEqual(self.svc.tick(), 1)

    def test_a_long_outage_delivers_once_and_skips_the_missed_days(self):
        self.add_daily()
        self.clock.advance(4 * 86400)
        self.assertEqual(self.svc.tick(), 1)
        self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("تأخیر", self.sent[0][1])
        self.assertEqual(self.svc.list("tg", 1)[0].due, at(2026, 12, 18, 8, 0))

    def test_interval_reminders_keep_their_grid_after_a_late_delivery(self):
        self.svc.add("tg", 1, NOW + dt.timedelta(hours=2), "آب", repeat="i@120")
        self.clock.advance(2 * 3600 + 5 * 60)
        self.svc.tick()
        self.assertEqual(self.svc.list("tg", 1)[0].due, (NOW + dt.timedelta(hours=4)).astimezone(dt.timezone.utc))

    def test_the_new_time_survives_a_restart(self):
        self.add_daily()
        self.clock.advance(17 * 3600)
        self.svc.tick()
        fresh = ReminderService(self.store, self.clock)
        fresh.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        self.assertEqual(fresh.tick(), 0)
        self.assertEqual(fresh.list("tg", 1)[0].repeat, "d@08:00")
        self.clock.advance(24 * 3600)
        self.assertEqual(fresh.tick(), 1)

    def test_a_failing_store_update_is_retried_and_does_not_resend(self):
        self.add_daily()
        self.clock.advance(17 * 3600)
        with mock.patch.object(self.store, "update_due", side_effect=StoreError("down")):
            self.assertEqual(self.svc.tick(), 1)
            self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(len(self.sent), 1)
        self.svc.tick()  # the store is back
        self.assertEqual(self.store.load()[0].due, at(2026, 12, 15, 8, 0).astimezone(dt.timezone.utc))
        self.assertEqual(self.svc._unsynced, {})

    def test_deleting_stops_it_for_good(self):
        row = self.add_daily()
        self.clock.advance(17 * 3600)
        self.svc.tick()
        self.assertTrue(self.svc.remove("tg", 1, row.id))
        self.clock.advance(48 * 3600)
        self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(self.store.load(), [])

    def test_a_chat_that_refuses_the_message_loses_the_repeating_reminder(self):
        self.add_daily()
        self.svc.register_sender("tg", mock.Mock(side_effect=Refused(403, "blocked")))
        self.clock.advance(17 * 3600)
        for _ in range(reminders.MAX_SEND_ATTEMPTS):
            self.svc.tick()
            self.clock.advance(reminders.RETRY_MAX_SECONDS)
        self.assertEqual(self.svc.list("tg", 1), [])
        self.assertEqual(self.store.load(), [])

    def test_an_outage_never_deletes_a_repeating_reminder(self):
        self.add_daily()
        send = mock.Mock(side_effect=ConnectionError("down"))
        self.svc.register_sender("tg", send)
        for _ in range(10 * 24):               # ten days without the messenger
            self.clock.advance(3600)
            self.svc.tick()
        self.assertEqual(len(self.svc.list("tg", 1)), 1)
        send.side_effect = None
        self.clock.advance(reminders.RETRY_MAX_SECONDS)
        self.assertEqual(self.svc.tick(), 1)   # once, not ten times
        self.assertEqual(self.svc.tick(), 0)
        self.assertGreater(self.svc.list("tg", 1)[0].due, self.svc.now())

    def test_a_broken_rule_never_loops(self):
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW + dt.timedelta(minutes=1), "x", repeat="zzz")
        self.store.add("tg", 1, (NOW + dt.timedelta(minutes=1)).astimezone(dt.timezone.utc), "x", "zzz")  # e.g. a row edited by hand
        fresh = ReminderService(self.store, self.clock)
        fresh.register_sender("tg", lambda chat, text: self.sent.append((chat, text)))
        self.clock.advance(120)
        self.assertEqual(fresh.tick(), 1)
        self.assertNotIn("🔁", self.sent[0][1])
        self.assertEqual(fresh.list("tg", 1), [])  # delivered once, then gone like any one-off

    def test_the_cap_on_repeating_reminders(self):
        with mock.patch.object(config, "REMINDER_MAX_REPEATING", 2):
            self.add_daily()
            self.add_daily()
            with self.assertRaises(ToolError):
                self.add_daily()
            self.add(10)  # one-off reminders are not affected
            self.add_daily(chat=2)  # the cap is per chat

    def test_zero_turns_repeating_reminders_off(self):
        with mock.patch.object(config, "REMINDER_MAX_REPEATING", 0), self.assertRaises(ToolError):
            self.add_daily()


class RepeatCommandTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(reminders, "service", self.svc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_confirmation_and_listing(self):
        out = run_command("tg", 1, "remind", "هر روز 8:00 قرص")
        self.assertIn("🔁 هر روز ساعت ۰۸:۰۰", out)
        self.assertIn("اولین بار:", out)
        self.assertIn("📝 قرص", out)
        self.assertIn("توقف:\n`/remind_del ۱`", out)
        run_command("tg", 1, "remind", "30m یک‌بار")
        listing = run_command("tg", 1, "reminders", "")
        self.assertIn("🔁 هر روز ساعت ۰۸:۰۰ · بعدی:", listing)
        self.assertEqual(listing.count("🔁"), 1)

    def test_errors_are_replies(self):
        self.assertIn("کمترین فاصله", run_command("tg", 1, "remind", "هر 5 دقیقه x"))
        self.assertIn("ساعت را هم", run_command("tg", 1, "remind", "هر شنبه x"))
        self.assertIn("تکرار را نفهمیدم", run_command("tg", 1, "remind", "هر ماه x"))

    def test_the_usage_mentions_repeating(self):
        self.assertIn("هر روز", run_command("tg", 1, "remind", ""))


class RepeatStoreTests(unittest.TestCase):
    def store(self, *answers):
        self.http = FakeHttp(*answers)
        return SupabaseStore("https://p.supabase.co", "k", session=self.http)

    def test_the_rule_is_sent_only_when_there_is_one(self):
        self.store(reply([ROW], status=201)).add("tg", 1, at(2026, 12, 14, 11, 30), "x")
        self.assertNotIn("repeat_rule", self.http.calls[0][2]["json"])
        self.store(reply([dict(ROW, repeat_rule="d@08:00")], status=201)).add("tg", 1, at(2026, 12, 14, 11, 30), "x", "d@08:00")
        self.assertEqual(self.http.calls[0][2]["json"]["repeat_rule"], "d@08:00")

    def test_load_reads_the_rule_and_ignores_a_broken_one(self):
        rows = self.store(reply([dict(ROW, repeat_rule="w5@09:00"), dict(ROW, id=8, repeat_rule="junk"), ROW])).load()
        self.assertEqual([r.repeat for r in rows], ["w5@09:00", None, None])
        self.assertEqual(self.http.calls[0][2]["params"]["select"], "*")

    def test_update_due_patches_one_row(self):
        self.store(reply(status=204)).update_due(7, at(2026, 12, 15, 8, 0))
        method, _, kwargs = self.http.calls[0]
        self.assertEqual((method, kwargs["params"], kwargs["json"]), ("PATCH", {"id": "eq.7"}, {"due_at": "2026-12-15T04:30:00+00:00"}))

    def test_the_memory_store_updates_a_due_time(self):
        store = MemoryStore()
        row = store.add("tg", 1, at(2026, 12, 14, 8, 0), "x", "d@08:00")
        store.update_due(row.id, at(2026, 12, 15, 8, 0))
        self.assertEqual(store.load()[0].due, at(2026, 12, 15, 8, 0))
        store.update_due(999, at(2026, 12, 15, 8, 0))  # unknown ids are ignored
