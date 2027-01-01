"""/spent, /report, /spent_del: amount reading, the stores, the report, and both adapters."""
import datetime as dt
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

import requests

import config
from core import expenses
from core.errors import ToolError
from core.expenses import ExpenseService, parse_range, parse_spent, run_command
from services import expense_store, reminder_time as rt
from services.expense_store import Expense, MemoryStore, StoreError, SupabaseStore, make_store
from tests.helpers import FakeClock, tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase
import tests.test_bale_menu as bm
from utils import limits

KEY = "sb_secret_KEY123"
TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=TEHRAN)           # Thursday 3 Dey 1405 (Dey starts on 2026-12-22)
TODAY = date(2026, 12, 24)
ROW = {"id": 7, "platform": "tg", "chat_id": 1, "amount": 45000, "category": "غذا", "note": "ناهار", "spent_on": "2026-12-24"}


class FakeHttp:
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


class ParseSpentTests(unittest.TestCase):
    def test_amount_forms(self):
        cases = {
            "45000": 45000, "45,000": 45000, "۴۵٬۰۰۰": 45000, "45،000": 45000, "45k": 45000, "45K": 45000, "45 k": 45000,
            "45 هزار": 45000, "45هزار": 45000, "45 هزار تومان": 45000, "45000 تومان": 45000, "۴۵ هزار": 45000,
            "1.5 میلیون": 1500000, "1.5m": 1500000, "2 میلیون": 2000000, "3 میلیارد": 3 * 10 ** 9, "1b": 10 ** 9,
            "0.5k": 500, "1.2345k": 1235, "1": 1, "999999999999": 999999999999,
        }
        for text, amount in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_spent(text)[0], amount)

    def test_category_is_the_first_word_after_the_amount_and_the_rest_is_the_note(self):
        self.assertEqual(parse_spent("45k غذا ناهار با علی"), (45000, "غذا", "ناهار با علی"))
        self.assertEqual(parse_spent("45 هزار تومان غذا ناهار"), (45000, "غذا", "ناهار"))
        self.assertEqual(parse_spent("45k food"), (45000, "food", ""))
        self.assertEqual(parse_spent("45k"), (45000, expenses.DEFAULT_CATEGORY, ""))
        self.assertEqual(parse_spent("45k  غذا   دو   فاصله"), (45000, "غذا", "دو فاصله"))

    def test_a_unit_word_is_only_a_unit_right_after_the_amount(self):
        self.assertEqual(parse_spent("5 غذا هزار"), (5, "غذا", "هزار"))
        self.assertEqual(parse_spent("5 هزار هزار"), (5000, "هزار", ""))

    def test_a_note_keeps_its_own_digits(self):
        self.assertEqual(parse_spent("45k غذا بلیط ۲ نفر"), (45000, "غذا", "بلیط ۲ نفر"))

    def test_unreadable_input_shows_the_usage(self):
        for text in ("", "   ", "ناهار 45k", "abc", "-5", "+5", "45k.5", "k45", "1e3"):
            with self.subTest(text=text), self.assertRaises(ToolError) as ctx:
                parse_spent(text)
            self.assertIn("`/spent", str(ctx.exception))

    def test_zero_and_huge_amounts_are_refused(self):
        for text in ("0", "0k", "0.0004k"):
            with self.subTest(text=text), self.assertRaises(ToolError) as ctx:
                parse_spent(text)
            self.assertIn("بیشتر از صفر", str(ctx.exception))
        with self.assertRaises(ToolError):
            parse_spent("1000000000001")
        with self.assertRaises(ToolError):
            parse_spent("5000 میلیارد")

    def test_a_decimal_needs_a_unit(self):
        with self.assertRaises(ToolError) as ctx:
            parse_spent("12.5 غذا")
        self.assertIn("اعشاری", str(ctx.exception))

    def test_length_limits(self):
        parse_spent("1 " + "ک" * expenses.CATEGORY_MAX_CHARS)
        with self.assertRaises(ToolError):
            parse_spent("1 " + "ک" * (expenses.CATEGORY_MAX_CHARS + 1))
        parse_spent("1 غذا " + "ک" * expenses.NOTE_MAX_CHARS)
        with self.assertRaises(ToolError):
            parse_spent("1 غذا " + "ک" * (expenses.NOTE_MAX_CHARS + 1))


class ParseRangeTests(unittest.TestCase):
    def test_default_is_the_current_jalali_month(self):
        title, start, end = parse_range("", TODAY)
        self.assertEqual((title, start, end), ("دی ۱۴۰۵", date(2026, 12, 22), date(2027, 1, 21)))

    def test_today_and_week(self):
        self.assertEqual(parse_range("today", TODAY), ("امروز", TODAY, date(2026, 12, 25)))
        self.assertEqual(parse_range("امروز", TODAY)[1:], (TODAY, date(2026, 12, 25)))
        self.assertEqual(parse_range("week", TODAY), ("۷ روز اخیر", date(2026, 12, 18), date(2026, 12, 25)))
        self.assertEqual(parse_range("هفته", TODAY)[1], date(2026, 12, 18))

    def test_a_named_month_with_or_without_year_and_persian_digits(self):
        self.assertEqual(parse_range("1405/09", TODAY)[1:], (date(2026, 11, 22), date(2026, 12, 22)))
        self.assertEqual(parse_range("۱۴۰۵/۹", TODAY)[1:], (date(2026, 11, 22), date(2026, 12, 22)))
        self.assertEqual(parse_range("1405-09", TODAY)[1:], (date(2026, 11, 22), date(2026, 12, 22)))
        self.assertEqual(parse_range("9", TODAY)[1:], (date(2026, 11, 22), date(2026, 12, 22)))
        self.assertEqual(parse_range("1405/09", TODAY)[0], "آذر ۱۴۰۵")

    def test_december_rolls_into_the_next_year_and_every_month_is_contiguous(self):
        self.assertEqual(parse_range("1405/12", TODAY)[1:], (date(2027, 2, 20), date(2027, 3, 21)))
        previous_end = None
        for month in range(1, 13):
            _, start, end = parse_range(f"1405/{month}", TODAY)
            self.assertLess(start, end)
            if previous_end:
                self.assertEqual(start, previous_end)
            previous_end = end
        self.assertEqual(parse_range("1405/1", TODAY)[1], date(2026, 3, 21))

    def test_bad_ranges(self):
        for text in ("13", "0", "1405/13", "1405/0", "1200/05", "hello", "1405/09/01", "today x"):
            with self.subTest(text=text), self.assertRaises(ToolError) as ctx:
                parse_range(text, TODAY)
            self.assertIn("`/report", str(ctx.exception))


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()

    def add(self, chat=1, amount=10, day=TODAY, platform="tg"):
        return self.store.add(platform, chat, amount, "c", "", day)

    def test_ids_increase_and_rows_come_back_newest_day_first(self):
        a, b = self.add(day=date(2026, 12, 20)), self.add(day=date(2026, 12, 24))
        c = self.add(day=date(2026, 12, 24))
        self.assertEqual((a.id, b.id, c.id), (1, 2, 3))
        rows = self.store.between("tg", 1, date(2026, 12, 1), date(2026, 12, 31), 10)
        self.assertEqual([r.id for r in rows], [3, 2, 1])
        self.assertEqual(len(self.store.between("tg", 1, date(2026, 12, 1), date(2026, 12, 31), 2)), 2)

    def test_the_range_is_half_open(self):
        self.add(day=date(2026, 12, 1))
        self.add(day=date(2026, 12, 31))
        rows = self.store.between("tg", 1, date(2026, 12, 1), date(2026, 12, 31), 10)
        self.assertEqual([r.day for r in rows], [date(2026, 12, 1)])

    def test_a_chat_only_sees_and_deletes_its_own_rows(self):
        mine, other = self.add(chat=1), self.add(chat=2)
        self.add(chat=1, platform="bale")
        window = (date(2026, 1, 1), date(2027, 1, 1), 10)
        self.assertEqual([r.id for r in self.store.between("tg", 1, *window)], [mine.id])
        self.assertEqual(self.store.latest("tg", 1).id, mine.id)
        self.assertEqual(self.store.count("tg", 1, 10), 1)
        self.assertFalse(self.store.delete("tg", 1, other.id))
        self.assertTrue(self.store.delete("tg", 2, other.id))
        self.assertEqual(self.store.delete_all("tg", 1), 1)
        self.assertEqual(self.store.count("bale", 1, 10), 1)

    def test_latest_is_the_highest_id_and_none_when_empty(self):
        self.assertIsNone(self.store.latest("tg", 1))
        self.add(day=date(2026, 12, 24))
        last = self.add(day=date(2026, 12, 1))
        self.assertEqual(self.store.latest("tg", 1).id, last.id)

    def test_count_stops_at_the_limit(self):
        for _ in range(5):
            self.add()
        self.assertEqual(self.store.count("tg", 1, 3), 3)


class SupabaseStoreTests(unittest.TestCase):
    def store(self, *answers):
        self.http = FakeHttp(*answers)
        return SupabaseStore("https://p.supabase.co", KEY, session=self.http)

    def test_add_posts_the_row_with_an_iso_day(self):
        row = self.store(reply([ROW], status=201)).add("tg", 1, 45000, "غذا", "ناهار", TODAY)
        self.assertEqual(row, Expense(7, "tg", 1, 45000, "غذا", "ناهار", TODAY))
        method, url, kwargs = self.http.calls[0]
        self.assertEqual((method, url), ("POST", "https://p.supabase.co/rest/v1/expenses"))
        self.assertEqual(kwargs["json"], {"platform": "tg", "chat_id": 1, "amount": 45000, "category": "غذا", "note": "ناهار",
                                          "spent_on": "2026-12-24"})
        self.assertEqual(kwargs["headers"]["Prefer"], "return=representation")
        self.assertEqual(kwargs["headers"]["apikey"], KEY)
        self.assertIn("timeout", kwargs)

    def test_between_asks_for_a_half_open_window_newest_first(self):
        self.store(reply([ROW])).between("tg", 1, date(2026, 12, 22), date(2027, 1, 21), 5000)
        params = self.http.calls[0][2]["params"]
        self.assertEqual(params["and"], "(spent_on.gte.2026-12-22,spent_on.lt.2027-01-21)")
        self.assertEqual(params["order"], "spent_on.desc,id.desc")
        self.assertEqual((params["limit"], params["offset"]), (1000, 0))

    def test_every_request_is_scoped_to_the_chat(self):
        store = self.store(reply([ROW]), reply([ROW]), reply([{"id": 1}]), reply([ROW]), reply([ROW, ROW]))
        store.between("tg", 1, TODAY, TODAY, 10)
        store.latest("tg", 1)
        store.count("tg", 1, 5)
        store.delete("tg", 1, 7)
        store.delete_all("tg", 1)
        for method, _, kwargs in self.http.calls:
            self.assertEqual(kwargs["params"]["platform"], "eq.tg", method)
            self.assertEqual(kwargs["params"]["chat_id"], "eq.1", method)
        self.assertEqual(self.http.calls[3][2]["params"]["id"], "eq.7")
        self.assertNotIn("id", self.http.calls[4][2]["params"])
        self.assertEqual(self.http.calls[1][2]["params"]["order"], "id.desc")

    def test_delete_reports_whether_a_row_of_this_chat_went(self):
        self.assertTrue(self.store(reply([ROW])).delete("tg", 1, 7))
        self.assertFalse(self.store(reply([])).delete("tg", 1, 7))
        self.assertEqual(self.store(reply([ROW, ROW])).delete_all("tg", 1), 2)

    def test_latest_is_none_when_there_are_no_rows(self):
        self.assertIsNone(self.store(reply([])).latest("tg", 1))

    def test_ids_must_be_integers(self):
        with self.assertRaises(ValueError):
            self.store(reply([])).delete("tg", 1, "7&id=gt.0")

    def test_a_missing_note_is_an_empty_string_and_a_timestamp_day_is_cut(self):
        row = self.store(reply([dict(ROW, note=None, spent_on="2026-12-24T00:00:00+00:00")])).latest("tg", 1)
        self.assertEqual((row.note, row.day), ("", TODAY))

    def test_errors_never_carry_the_key(self):
        cases = [requests.ConnectionError(f"boom {KEY}"), reply(status=401, text=f"bad key {KEY}"), reply({"x": 1}), reply("x"),
                 reply([{"id": 1}])]
        for answer in cases:
            with self.subTest(answer=type(answer).__name__), mock.patch.object(config, "SUPABASE_KEY", KEY):
                with self.assertRaises(StoreError) as ctx:
                    self.store(answer).between("tg", 1, TODAY, TODAY, 5)
                self.assertNotIn(KEY, str(ctx.exception))

    def test_a_post_that_returns_nothing_is_an_error(self):
        with self.assertRaises(StoreError):
            self.store(reply([], status=201)).add("tg", 1, 5, "c", "", TODAY)


class MakeStoreTests(unittest.TestCase):
    def test_memory_without_both_values_and_never_over_plain_http(self):
        for url, key in (("", ""), ("https://p.supabase.co", ""), ("", "k"), ("http://p.supabase.co", "k")):
            with mock.patch.object(config, "SUPABASE_URL", url), mock.patch.object(config, "SUPABASE_KEY", key):
                self.assertIsInstance(make_store(), MemoryStore)

    def test_supabase_with_both(self):
        with mock.patch.object(config, "SUPABASE_URL", "https://p.supabase.co"), mock.patch.object(config, "SUPABASE_KEY", "k"):
            self.assertIsInstance(make_store(), SupabaseStore)

    def test_the_store_error_is_the_shared_one(self):
        from services import reminder_store
        self.assertIs(expense_store.StoreError, reminder_store.StoreError)


class ExpenseTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(NOW.timestamp())
        self.store = MemoryStore()
        self.svc = ExpenseService(self.store, self.clock)
        patchers = [mock.patch.object(expenses, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN),
                    mock.patch.object(config, "EXPENSE_MAX_PER_CHAT", 4), mock.patch.object(config, "EXPENSE_CURRENCY", "تومان")]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(limits.set_unlimited, False)

    def run_cmd(self, cmd, arg="", chat=1, platform="tg"):
        return run_command(platform, chat, cmd, arg)

    def spend(self, arg, chat=1, day=None):
        if day:
            self.clock.now = dt.datetime.combine(day, dt.time(12), TEHRAN).timestamp()
        out = self.run_cmd("spent", arg, chat=chat)
        self.clock.now = NOW.timestamp()
        return out


class SaveTests(ExpenseTestCase):
    def test_save_confirms_with_number_date_amount_and_the_days_total(self):
        out = self.spend("45k غذا ناهار با علی")
        self.assertIn("✅ هزینه ۱ ثبت شد:", out)
        self.assertIn("۱ · ۱۴۰۵/۱۰/۰۳ · ۴۵٬۰۰۰ تومان · غذا · ناهار با علی", out)
        self.assertIn("جمع امروز: ۴۵٬۰۰۰ تومان", out)
        self.assertIn("\n`/report`", out)
        self.assertIn(expenses.NOT_PERSISTENT_NOTE, out)
        self.assertIn("جمع امروز: ۶۵٬۰۰۰ تومان", self.spend("20k قهوه"))

    def test_the_days_total_counts_only_today(self):
        self.spend("100k اجاره", day=date(2026, 12, 23))
        self.assertIn("جمع امروز: ۵۰٬۰۰۰ تومان", self.spend("50k غذا"))

    def test_a_row_without_a_note_has_no_trailing_dot(self):
        self.assertIn("غذا\n", self.spend("45k غذا"))

    def test_the_currency_label_is_configurable(self):
        with mock.patch.object(config, "EXPENSE_CURRENCY", "USD"):
            self.assertIn("۴۵٬۰۰۰ USD", self.spend("45k"))

    def test_no_warning_with_a_persistent_store(self):
        with mock.patch.object(MemoryStore, "persistent", True):
            self.assertNotIn(expenses.NOT_PERSISTENT_NOTE, self.spend("45k"))

    def test_the_default_category_is_used_without_one(self):
        self.spend("45k")
        self.assertEqual(self.store.latest("tg", 1).category, expenses.DEFAULT_CATEGORY)

    def test_the_stored_day_is_the_local_day_not_the_utc_day(self):
        self.clock.now = dt.datetime(2026, 12, 24, 0, 30, tzinfo=TEHRAN).timestamp()     # still the 23rd in UTC
        self.run_cmd("spent", "5k")
        self.assertEqual(self.store.latest("tg", 1).day, TODAY)

    def test_bad_input_saves_nothing(self):
        for arg in ("", "abc", "0", "12.5"):
            self.run_cmd("spent", arg)
        self.assertEqual(self.store.count("tg", 1, 10), 0)

    def test_the_count_cap_is_per_chat_and_exact_and_admins_are_exempt(self):
        for _ in range(4):
            self.spend("1k")
        self.assertIn("به سقف ۴ هزینه", self.spend("1k"))
        self.assertEqual(self.store.count("tg", 1, 10), 4)
        self.assertIn("ثبت شد", self.spend("1k", chat=2))
        limits.set_unlimited(True)
        self.assertIn("ثبت شد", self.spend("1k"))

    def test_the_total_failing_does_not_hide_a_saved_expense(self):
        with mock.patch.object(self.store, "between", side_effect=StoreError("x")):
            out = self.spend("45k غذا")
        self.assertIn("✅ هزینه ۱ ثبت شد", out)
        self.assertNotIn("جمع امروز", out)
        self.assertEqual(self.store.count("tg", 1, 10), 1)

    def test_a_down_store_gives_the_safe_text_and_a_redacted_log(self):
        with mock.patch.object(self.store, "count", side_effect=StoreError(f"Supabase answered 500: {KEY}")), \
                mock.patch.object(config, "SUPABASE_KEY", KEY), self.assertLogs("core.expenses", "WARNING") as logs:
            self.assertEqual(self.spend("45k"), expenses.STORE_DOWN_TEXT)
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_unexpected_errors_never_escape(self):
        with mock.patch.object(self.svc, "add", side_effect=RuntimeError(f"x {KEY}")), mock.patch.object(config, "SUPABASE_KEY", KEY), \
                self.assertLogs("core.expenses", "ERROR") as logs:
            self.assertEqual(self.spend("45k"), "خطا در هزینه‌ها؛ دوباره امتحان کنید.")
        self.assertNotIn(KEY, "\n".join(logs.output))


class ReportTests(ExpenseTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(config, "EXPENSE_MAX_PER_CHAT", 1000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_month_report_sums_by_category_with_percentages(self):
        self.spend("600k غذا")
        self.spend("300k غذا")
        self.spend("100k حمل‌ونقل تاکسی")
        out = self.run_cmd("report")
        self.assertIn("📊 گزارش دی ۱۴۰۵", out)
        self.assertIn("💰 جمع: ۱٬۰۰۰٬۰۰۰ تومان در ۳ مورد", out)
        self.assertIn("غذا — ۹۰۰٬۰۰۰ تومان (۹۰٪)", out)
        self.assertIn("حمل‌ونقل — ۱۰۰٬۰۰۰ تومان (۱۰٪)", out)
        self.assertLess(out.index("غذا —"), out.index("حمل‌ونقل —"))
        self.assertIn("\n`/spent_del شماره`", out)

    def test_ties_are_ordered_by_name_and_other_categories_are_collapsed(self):
        for i in range(10):
            self.spend(f"1k c{i:02d}")
        out = self.run_cmd("report")
        self.assertLess(out.index("c00 —"), out.index("c01 —"))
        self.assertIn("c07 —", out)
        self.assertNotIn("c08 —", out)
        self.assertIn("سایر (۲ دسته) — ۲٬۰۰۰ تومان (۲۰٪)", out)

    def test_the_last_entries_are_newest_first_and_limited(self):
        for i in range(12):
            self.spend(f"{i + 1}k e{i}")
        lines = [ln for ln in self.run_cmd("report").split("آخرین‌ها:\n")[1].splitlines() if " · " in ln]
        self.assertEqual(len(lines), expenses.LAST_SHOWN)
        self.assertTrue(lines[0].startswith("۱۲ · "))
        self.assertTrue(lines[-1].startswith("۵ · "))

    def test_ranges_today_week_and_named_month(self):
        self.spend("10k امروزی")
        self.spend("20k هفتگی", day=date(2026, 12, 20))
        self.spend("30k قدیمی", day=date(2026, 12, 10))                # Azar 1405
        self.spend("40k ماه‌پیش", day=date(2026, 10, 25))              # Aban 1405
        self.assertIn("جمع: ۱۰٬۰۰۰ تومان در ۱ مورد", self.run_cmd("report", "today"))
        self.assertIn("جمع: ۳۰٬۰۰۰ تومان در ۲ مورد", self.run_cmd("report", "week"))     # 20 Dec is Azar 29 but inside the 7 days
        self.assertIn("جمع: ۱۰٬۰۰۰ تومان در ۱ مورد", self.run_cmd("report", ""))          # Dey only
        azar = self.run_cmd("report", "1405/09")
        self.assertIn("گزارش آذر ۱۴۰۵", azar)
        self.assertIn("جمع: ۵۰٬۰۰۰ تومان در ۲ مورد", azar)
        self.assertIn("جمع: ۴۰٬۰۰۰ تومان در ۱ مورد", self.run_cmd("report", "8"))

    def test_an_empty_range_says_so_and_points_at_spent(self):
        out = self.run_cmd("report", "1405/01")
        self.assertIn("در «فروردین ۱۴۰۵» هزینه‌ای ثبت نشده.", out)
        self.assertIn("\n`/spent 45k غذا ناهار`", out)

    def test_a_bad_range_shows_the_usage(self):
        self.assertIn("`/report week`", self.run_cmd("report", "soon"))

    def test_other_chats_and_platforms_are_not_mixed_in(self):
        self.spend("10k من")
        self.spend("999k دیگری", chat=2)
        run_command("bale", 1, "spent", "888k بله")
        out = self.run_cmd("report")
        self.assertIn("جمع: ۱۰٬۰۰۰ تومان در ۱ مورد", out)
        self.assertIn("جمع: ۹۹۹٬۰۰۰ تومان", self.run_cmd("report", chat=2))

    def test_a_truncated_report_says_so(self):
        for _ in range(3):
            self.spend("1k a")
        with mock.patch.object(config, "EXPENSE_REPORT_ROWS", 3):
            self.assertIn("⚠️ فقط ۳ مورد آخر", self.run_cmd("report"))
        self.assertNotIn("⚠️", self.run_cmd("report"))

    def test_the_longest_report_fits_a_telegram_message(self):
        for i in range(30):
            self.spend(f"{i + 1}000 {'ک' * 20}{i} {'ن' * 120}")
        self.assertLess(len(self.run_cmd("report")), 3500)

    def test_commands_are_on_their_own_line_in_backticks(self):
        self.spend("45k غذا")
        outputs = [self.run_cmd("report"), self.run_cmd("report", "x"), self.run_cmd("report", "1405/01"), self.run_cmd("spent", ""),
                   self.run_cmd("spent", "abc"), self.run_cmd("spent_del", ""), self.run_cmd("spent_del", "9"),
                   self.run_cmd("spent_del", "all"), self.run_cmd("spent", "45k")]
        for out in outputs:
            for line in out.splitlines():
                if "/spent" in line or "/report" in line:
                    self.assertTrue(line.startswith("`/") and line.endswith("`"), line)


class DeleteTests(ExpenseTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(config, "EXPENSE_MAX_PER_CHAT", 1000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_delete_by_number_with_persian_digits_and_hash(self):
        for _ in range(3):
            self.spend("1k a")
        self.assertEqual(self.run_cmd("spent_del", "۱"), "🗑️ هزینه ۱ حذف شد.")
        self.assertEqual(self.run_cmd("spent_del", "#2"), "🗑️ هزینه ۲ حذف شد.")
        self.assertEqual(self.store.count("tg", 1, 10), 1)

    def test_last_removes_the_highest_id_and_shows_what_went(self):
        self.spend("1k a")
        self.spend("2k b")
        out = self.run_cmd("spent_del", "last")
        self.assertIn("🗑️ هزینه ۲ حذف شد:", out)
        self.assertIn("۲٬۰۰۰ تومان · b", out)
        self.assertEqual(self.store.latest("tg", 1).id, 1)
        self.run_cmd("spent_del", "LAST")
        self.assertEqual(self.run_cmd("spent_del", "last"), expenses.NO_EXPENSES)

    def test_a_missing_or_foreign_number_says_so_and_deletes_nothing(self):
        self.spend("1k a", chat=2)
        self.assertIn("نیست", self.run_cmd("spent_del", "1", chat=1))
        self.assertIn("نیست", self.run_cmd("spent_del", "99"))
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_last_deletes_in_the_callers_chat(self):
        self.spend("1k a", chat=2)
        self.spend("2k b", chat=2)
        self.assertIn("حذف شد", self.run_cmd("spent_del", "last", chat=2))
        self.assertEqual(self.store.count("tg", 2, 10), 1)
        self.assertEqual(self.store.latest("tg", 2).amount, 1000)

    def test_last_never_touches_another_chat(self):
        self.spend("1k a", chat=2)
        self.assertEqual(self.run_cmd("spent_del", "last", chat=1), expenses.NO_EXPENSES)
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_bad_input_shows_the_usage(self):
        for arg in ("", "abc", "1x", "-1"):
            with self.subTest(arg=arg):
                self.assertEqual(self.run_cmd("spent_del", arg), expenses.DEL_USAGE)

    def test_delete_all_needs_a_confirmation_and_leaves_other_chats_alone(self):
        self.spend("1k a")
        self.spend("1k b")
        self.spend("1k c", chat=2)
        out = self.run_cmd("spent_del", "all")
        self.assertIn("۲ هزینه حذف می‌شود", out)
        self.assertIn("\n`/spent_del all yes`", out)
        self.assertEqual(self.run_cmd("spent_del", "ALL no"), out)
        self.assertEqual(self.store.count("tg", 1, 10), 2)
        self.assertEqual(self.run_cmd("spent_del", "all yes"), "🗑️ ۲ هزینه حذف شد.")
        self.assertEqual(self.store.count("tg", 1, 10), 0)
        self.assertEqual(self.store.count("tg", 2, 10), 1)
        self.assertEqual(self.run_cmd("spent_del", "all yes"), expenses.NO_EXPENSES)
        self.assertEqual(self.run_cmd("spent_del", "all"), expenses.NO_EXPENSES)

    def test_pending_tools_map_to_commands(self):
        self.assertEqual(expenses.PENDING_TOOLS, {"spent": "spent", "spent_del": "spent_del", "report_for": "report"})
        self.assertTrue(set(expenses.PENDING_TOOLS.values()) <= set(expenses.COMMANDS))


class TelegramExpenseTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.svc = ExpenseService(MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(expenses, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_work_and_are_free_of_the_rate_limit(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.app.on_expense(tg_message(text="/spent 45k غذا ناهار"))
        self.assertEqual(self.svc.store.count("tg", 1, 10), 3)
        self.assertTrue(all("ثبت شد" in t for t in self.replies()))

    def test_save_report_delete_through_the_adapter_with_copyable_commands(self):
        self.app.on_expense(tg_message(text="/spent 45k غذا ناهار"))
        self.assertIn("<code>/report</code>", self.replies()[-1])
        self.app.on_expense(tg_message(text="/report"))
        self.assertIn("غذا — ۴۵٬۰۰۰ تومان (۱۰۰٪)", self.replies()[-1])
        self.app.on_expense(tg_message(text="/spent_del last"))
        self.assertIn("حذف شد", self.replies()[-1])

    def test_the_bot_username_suffix_is_accepted(self):
        self.app.on_expense(tg_message(text="/spent@my_bot 5k"))
        self.assertEqual(self.svc.store.latest("tg", 1).amount, 5000)

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_expense(tg_message(user=111, text="/spent 5k"))
        self.assertEqual(self.svc.store.count("tg", 1, 10), 0)
        self.assertEqual(self.replies(), [])

    def test_the_menu_buttons(self):
        from tests.test_menu import tg_call
        answers = {}
        for tool, text in (("spent", "45k غذا"), ("report_for", "week"), ("spent_del", "1")):
            self.app.on_tool_callback(tg_call(f"t:{tool}"))
            self.assertEqual(self.app._session(1).pending_tool, tool)
            self.app.on_text(tg_message(text=text))
            self.assertEqual(self.app._session(1).pending_tool, "")
            answers[tool] = self.replies()[-1]
        self.assertIn("ثبت شد", answers["spent"])
        self.assertIn("۷ روز اخیر", answers["report_for"])
        self.assertIn("حذف شد", answers["spent_del"])
        self.app.on_tool_callback(tg_call("t:report"))
        self.assertIn("هزینه‌ای ثبت نشده", self.replies()[-1])

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertTrue({"spent", "spent_del", "report"} <= registered)


class BaleExpenseTests(BaleTestCase):
    def setUp(self):
        super().setUp()
        self.svc = ExpenseService(MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(expenses, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_through_handle_message_without_backticks(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/spent 45k غذا"))
        self.app.handle_message(message(text="/report"))
        self.assertIn("ثبت شد", self.texts()[0])
        self.assertNotIn("`", self.texts()[0])
        self.assertIn("غذا — ۴۵٬۰۰۰ تومان", self.texts()[1])
        self.assertEqual(self.svc.store.count("bale", 60, 10), 1)


class BaleExpenseMenuTests(bm.BaleMenuCase):
    def setUp(self):
        super().setUp()
        self.svc = ExpenseService(MemoryStore(), FakeClock(NOW.timestamp()))
        for patcher in (mock.patch.object(expenses, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=TEHRAN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_menu_buttons(self):
        answers = {}
        for tool, text in (("spent", "45k غذا"), ("report_for", "today"), ("spent_del", "1")):
            self.app.handle_callback(bm.cb(f"t:{tool}"))
            self.assertEqual(self.session().pending_tool, tool)
            self.app.handle_message(bm.msg(text))
            self.assertEqual(self.session().pending_tool, "")
            answers[tool] = self.texts()[-1]
        self.assertIn("ثبت شد", answers["spent"])
        self.assertIn("گزارش امروز", answers["report_for"])
        self.assertIn("حذف شد", answers["spent_del"])

    def test_the_page_and_the_instant_report_button(self):
        self.app.handle_callback(bm.cb("m:exp"))
        text = self.of("editMessageText")[0]["text"]
        self.assertIn("هزینه‌ها", text)
        self.assertNotIn("<", text)
        buttons = [b["callback_data"] for b in self.buttons(self.of("editMessageText")[0]["reply_markup"])]
        self.assertEqual(buttons, ["t:spent", "t:report", "t:report_for", "t:spent_del", "m:main"])
        self.svc.store.add("bale", bm.CHAT, 5000, "چای", "", TODAY)
        self.app.handle_callback(bm.cb("t:report"))
        self.assertIn("چای — ۵٬۰۰۰ تومان", self.texts()[-1])


if __name__ == "__main__":
    unittest.main()
