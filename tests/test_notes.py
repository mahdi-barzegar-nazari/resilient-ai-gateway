"""/note, /notes, /note_del: the stores, the service, the command texts and both adapters."""
import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

import config
from core import notes
from core.errors import ToolError
from core.notes import NoteService, run_command
from services import note_store, reminder_time as rt
from services.note_store import MemoryStore, StoreError, SupabaseStore, make_store
from tests.helpers import tg_message
import tests.test_bale_menu as bm
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase
from utils import limits

KEY = "sb_secret_KEY123"
ROW = {"id": 7, "platform": "tg", "chat_id": 1, "text": "x", "created_at": "2026-12-14T08:00:00+00:00"}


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


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()

    def test_add_list_newest_first_and_ids_increase(self):
        a, b = self.store.add("tg", 1, "a"), self.store.add("tg", 1, "b")
        self.assertEqual((a.id, b.id), (1, 2))
        self.assertEqual([r.text for r in self.store.list("tg", 1, 10)], ["b", "a"])
        self.assertEqual([r.text for r in self.store.list("tg", 1, 1)], ["b"])
        self.assertEqual(a.created.tzinfo, dt.timezone.utc)

    def test_a_chat_only_sees_its_own_notes(self):
        mine = self.store.add("tg", 1, "mine")
        self.store.add("tg", 2, "other chat")
        self.store.add("bale", 1, "other platform")
        self.assertEqual([r.id for r in self.store.list("tg", 1, 10)], [mine.id])
        self.assertEqual(self.store.count("tg", 1, 10), 1)
        other = self.store.list("tg", 2, 10)[0]
        self.assertIsNone(self.store.get("tg", 1, other.id))
        self.assertFalse(self.store.delete("tg", 1, other.id))
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_delete_and_delete_all_touch_only_this_chat(self):
        self.store.add("tg", 1, "a")
        self.store.add("tg", 1, "b")
        self.store.add("tg", 2, "c")
        self.assertTrue(self.store.delete("tg", 1, 1))
        self.assertFalse(self.store.delete("tg", 1, 1))
        self.assertEqual(self.store.delete_all("tg", 1), 1)
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_count_stops_at_the_limit(self):
        for i in range(5):
            self.store.add("tg", 1, str(i))
        self.assertEqual(self.store.count("tg", 1, 3), 3)


class SupabaseStoreTests(unittest.TestCase):
    def store(self, *answers):
        self.http = FakeHttp(*answers)
        return SupabaseStore("https://p.supabase.co", KEY, session=self.http)

    def test_add_posts_and_returns_the_row(self):
        row = self.store(reply([ROW], status=201)).add("tg", 1, "x")
        self.assertEqual((row.id, row.text, row.chat_id), (7, "x", 1))
        self.assertEqual(row.created, dt.datetime(2026, 12, 14, 8, 0, tzinfo=dt.timezone.utc))
        method, url, kwargs = self.http.calls[0]
        self.assertEqual((method, url), ("POST", "https://p.supabase.co/rest/v1/notes"))
        self.assertEqual(kwargs["json"], {"platform": "tg", "chat_id": 1, "text": "x"})
        self.assertEqual(kwargs["headers"]["Prefer"], "return=representation")
        self.assertEqual(kwargs["headers"]["apikey"], KEY)
        self.assertIn("timeout", kwargs)

    def test_every_read_and_delete_is_scoped_to_the_chat(self):
        store = self.store(reply([ROW]), reply([ROW]), reply([{"id": 1}, {"id": 2}]), reply([ROW]), reply([ROW, ROW]))
        store.list("tg", 1, 15)
        store.get("tg", 1, 7)
        store.count("tg", 1, 500)
        store.delete("tg", 1, 7)
        store.delete_all("tg", 1)
        for method, _, kwargs in self.http.calls:
            self.assertEqual(kwargs["params"]["platform"], "eq.tg", method)
            self.assertEqual(kwargs["params"]["chat_id"], "eq.1", method)
        self.assertEqual(self.http.calls[0][2]["params"]["order"], "id.desc")
        self.assertEqual(self.http.calls[0][2]["params"]["limit"], 15)
        self.assertEqual(self.http.calls[1][2]["params"]["id"], "eq.7")
        self.assertEqual(self.http.calls[3][2]["params"]["id"], "eq.7")
        self.assertNotIn("id", self.http.calls[4][2]["params"])
        self.assertEqual(self.http.calls[3][0], "DELETE")

    def test_delete_reports_whether_a_row_of_this_chat_went(self):
        self.assertTrue(self.store(reply([ROW])).delete("tg", 1, 7))
        self.assertFalse(self.store(reply([])).delete("tg", 1, 7))
        self.assertEqual(self.store(reply([ROW, ROW])).delete_all("tg", 1), 2)

    def test_get_returns_none_when_missing(self):
        self.assertIsNone(self.store(reply([])).get("tg", 1, 7))

    def test_ids_are_sent_as_integers_only(self):
        self.store(reply([])).get("tg", 1, 7)
        self.assertEqual(self.http.calls[0][2]["params"]["id"], "eq.7")
        with self.assertRaises(ValueError):
            self.store(reply([])).get("tg", 1, "7&id=gt.0")

    def test_errors_never_carry_the_key(self):
        cases = [requests.ConnectionError(f"boom {KEY}"), reply(status=401, text=f"bad key {KEY}"), reply({"x": 1}), reply("x")]
        for answer in cases:
            with self.subTest(answer=type(answer).__name__), mock.patch.object(config, "SUPABASE_KEY", KEY):
                with self.assertRaises(StoreError) as ctx:
                    self.store(answer).list("tg", 1, 5)
                self.assertNotIn(KEY, str(ctx.exception))

    def test_a_post_that_returns_nothing_is_an_error(self):
        with self.assertRaises(StoreError):
            self.store(reply([], status=201)).add("tg", 1, "x")

    def test_a_row_without_a_time_is_an_error(self):
        with self.assertRaises(StoreError):
            self.store(reply([{"id": 1, "platform": "tg", "chat_id": 1, "text": "x"}])).list("tg", 1, 5)

    def test_a_naive_time_is_read_as_utc(self):
        row = self.store(reply([dict(ROW, created_at="2026-12-14T08:00:00")])).list("tg", 1, 5)[0]
        self.assertEqual(row.created.tzinfo, dt.timezone.utc)


class MakeStoreTests(unittest.TestCase):
    def test_memory_without_both_values(self):
        for url, key in (("", ""), ("https://p.supabase.co", ""), ("", "k")):
            with mock.patch.object(config, "SUPABASE_URL", url), mock.patch.object(config, "SUPABASE_KEY", key):
                self.assertIsInstance(make_store(), MemoryStore)

    def test_supabase_with_both_and_never_over_plain_http(self):
        with mock.patch.object(config, "SUPABASE_URL", "https://p.supabase.co"), mock.patch.object(config, "SUPABASE_KEY", "k"):
            self.assertIsInstance(make_store(), SupabaseStore)
        with mock.patch.object(config, "SUPABASE_URL", "http://p.supabase.co"), mock.patch.object(config, "SUPABASE_KEY", "k"):
            self.assertIsInstance(make_store(), MemoryStore)

    def test_the_store_error_is_the_one_of_the_reminder_store(self):
        from services import reminder_store
        self.assertIs(note_store.StoreError, reminder_store.StoreError)


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.svc = NoteService(self.store)
        patchers = [mock.patch.object(notes, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=rt.TEHRAN_OFFSET),
                    mock.patch.object(config, "NOTE_MAX_PER_CHAT", 3), mock.patch.object(config, "NOTE_MAX_CHARS", 50),
                    mock.patch.object(config, "NOTE_LIST_ITEMS", 2)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(limits.set_unlimited, False)

    def run_cmd(self, cmd, arg="", chat=1, platform="tg"):
        return run_command(platform, chat, cmd, arg)


class ServiceTests(ServiceTestCase):
    def test_add_strips_and_saves(self):
        row = self.svc.add("tg", 1, "  hello \n")
        self.assertEqual(row.text, "hello")

    def test_empty_notes_are_refused_with_a_usage_line(self):
        for text in ("", "   \n ", None):
            with self.subTest(text=text), self.assertRaises(ToolError) as ctx:
                self.svc.add("tg", 1, text)
            self.assertIn("`/note ", str(ctx.exception))
        self.assertEqual(self.store.count("tg", 1, 10), 0)

    def test_the_length_cap_is_exact(self):
        self.svc.add("tg", 1, "x" * 50)
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, "x" * 51)

    def test_the_count_cap_is_per_chat_and_exact(self):
        for i in range(3):
            self.svc.add("tg", 1, f"n{i}")
        with self.assertRaises(ToolError) as ctx:
            self.svc.add("tg", 1, "one too many")
        self.assertIn("`/note_del", str(ctx.exception))
        self.svc.add("tg", 2, "another chat is not affected")
        self.svc.remove("tg", 1, 1)
        self.svc.add("tg", 1, "room again")

    def test_admins_have_no_caps(self):
        limits.set_unlimited(True)
        for i in range(5):
            self.svc.add("tg", 1, f"n{i}")
        self.assertEqual(self.svc.add("tg", 1, "y" * 500).text, "y" * 500)

    def test_search_needs_every_word_and_is_folded(self):
        self.svc.add("tg", 1, "شماره‌ی استاد فیزیک 0912")
        self.svc.add("tg", 1, "BUY Milk")
        self.svc.add("tg", 1, "كتاب ریاضی")           # Arabic kaf
        self.assertEqual([r.text for r in self.svc.search("tg", 1, "milk buy", 10)], ["BUY Milk"])
        self.assertEqual(len(self.svc.search("tg", 1, "استاد 0912", 10)), 1)
        self.assertEqual(len(self.svc.search("tg", 1, "استاد milk", 10)), 0)
        self.assertEqual(len(self.svc.search("tg", 1, "کتاب", 10)), 1)       # Persian kaf finds the Arabic one
        self.assertEqual(len(self.svc.search("tg", 1, "شمارهی", 10)), 1)      # half-space ignored
        self.assertEqual(len(self.svc.search("tg", 2, "milk", 10)), 0)

    def test_search_respects_the_result_limit_and_newest_first(self):
        limits.set_unlimited(True)
        for i in range(4):
            self.svc.add("tg", 1, f"word {i}")
        self.assertEqual([r.text for r in self.svc.search("tg", 1, "word", 2)], ["word 3", "word 2"])

    def test_store_errors_become_a_safe_tool_error_and_are_logged_redacted(self):
        boom = mock.Mock(side_effect=StoreError(f"Supabase answered 500: {KEY}"))
        for method in ("add", "latest", "get", "remove", "remove_all", "total", "search"):
            fakes = dict(count=mock.Mock(return_value=0), reached=mock.Mock(return_value=False))
            svc = NoteService(mock.Mock(**fakes, list=boom, get=boom, add=boom, delete=boom, delete_all=boom))
            args = {"add": ("tg", 1, "x"), "latest": ("tg", 1, 5), "get": ("tg", 1, 1), "remove": ("tg", 1, 1),
                    "remove_all": ("tg", 1), "total": ("tg", 1), "search": ("tg", 1, "x", 5)}[method]
            with self.subTest(method=method), mock.patch.object(config, "SUPABASE_KEY", KEY), \
                    self.assertLogs("core.notes", "WARNING") as logs:
                svc.store.count = boom if method == "total" else svc.store.count
                with self.assertRaises(ToolError) as ctx:
                    getattr(svc, method)(*args)
                self.assertEqual(str(ctx.exception), notes.STORE_DOWN_TEXT)
                self.assertNotIn(KEY, "\n".join(logs.output))


class CommandTests(ServiceTestCase):
    def test_save_confirms_with_the_number_and_a_persistence_warning(self):
        out = self.run_cmd("note", "شماره‌ی استاد")
        self.assertIn("✅ یادداشت ۱ ذخیره شد.", out)
        self.assertIn(notes.NOT_PERSISTENT_NOTE, out)
        self.assertIn("\n`/notes`", out)

    def test_no_warning_with_a_persistent_store(self):
        with mock.patch.object(MemoryStore, "persistent", True):
            self.assertNotIn(notes.NOT_PERSISTENT_NOTE, self.run_cmd("note", "x"))

    def test_save_without_text_shows_the_usage(self):
        self.assertEqual(self.run_cmd("note", ""), notes.NOTE_USAGE)
        self.assertEqual(self.store.count("tg", 1, 10), 0)

    def test_list_is_newest_first_limited_and_shows_short_jalali_dates(self):
        for text in ("اولی", "دومی", "سومی"):
            self.run_cmd("note", text)
        out = self.run_cmd("notes")
        self.assertIn("📝 آخرین یادداشت‌ها (۲):", out)
        self.assertLess(out.index("سومی"), out.index("دومی"))
        self.assertNotIn("اولی", out)
        self.assertRegex(out, r"۳ · ۱[۳۴]\d\d/[۰-۹]{2}/[۰-۹]{2}\n   سومی")
        self.assertIn("\n`/notes شماره`", out)

    def test_long_notes_are_shortened_in_the_list_but_whole_when_shown(self):
        long_text = "کلمه " * 10
        with mock.patch.object(config, "NOTE_MAX_CHARS", 500):
            self.run_cmd("note", long_text * 3)
        self.assertIn("…", self.run_cmd("notes"))
        shown = self.run_cmd("notes", "1")
        self.assertIn((long_text * 3).strip(), shown)
        self.assertNotIn("…", shown)
        self.assertIn("\n`/note_del 1`", shown)

    def test_show_one_note_accepts_persian_digits_and_a_hash(self):
        self.run_cmd("note", "متن کامل")
        for arg in ("1", "۱", "#1", " 1 "):
            with self.subTest(arg=arg):
                self.assertIn("متن کامل", self.run_cmd("notes", arg))

    def test_show_one_note_keeps_its_line_breaks(self):
        self.run_cmd("note", "خط اول\nخط دوم")
        self.assertIn("خط اول\nخط دوم", self.run_cmd("notes", "1"))

    def test_a_missing_or_foreign_number_says_so(self):
        self.run_cmd("note", "a", chat=2)
        self.assertIn("نیست", self.run_cmd("notes", "1", chat=1))
        self.assertIn("نیست", self.run_cmd("note_del", "1", chat=1))
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_search(self):
        self.run_cmd("note", "رمز وای‌فای خانه")
        self.run_cmd("note", "لیست خرید")
        out = self.run_cmd("notes", "خرید")
        self.assertIn("🔎 نتیجه‌ی جستجو (۱):", out)
        self.assertIn("لیست خرید", out)
        self.assertNotIn("وای‌فای", out)
        self.assertEqual(self.run_cmd("notes", "چیزی نیست"), "یادداشتی با این عبارت پیدا نشد.")

    def test_a_number_inside_a_phrase_is_a_search_not_a_lookup(self):
        self.run_cmd("note", "جلسه 5 دی")
        self.assertIn("🔎", self.run_cmd("notes", "جلسه 5"))

    def test_empty_list(self):
        self.assertEqual(self.run_cmd("notes"), notes.NO_NOTES)

    def test_delete_one(self):
        self.run_cmd("note", "a")
        self.run_cmd("note", "b")
        self.assertEqual(self.run_cmd("note_del", "۱"), "🗑️ یادداشت ۱ حذف شد.")
        self.assertEqual([r.text for r in self.store.list("tg", 1, 10)], ["b"])
        self.assertEqual(self.run_cmd("note_del", "#2"), "🗑️ یادداشت ۲ حذف شد.")

    def test_delete_usage_for_bad_input(self):
        for arg in ("", "abc", "1x", "-1"):
            with self.subTest(arg=arg):
                self.assertEqual(self.run_cmd("note_del", arg), notes.DEL_USAGE)

    def test_delete_all_needs_a_confirmation(self):
        self.run_cmd("note", "a")
        self.run_cmd("note", "b")
        out = self.run_cmd("note_del", "all")
        self.assertIn("۲ یادداشت حذف می‌شود", out)
        self.assertIn("\n`/note_del all yes`", out)
        self.assertEqual(self.store.count("tg", 1, 10), 2)
        self.assertEqual(self.run_cmd("note_del", "ALL no"), out)
        self.assertEqual(self.store.count("tg", 1, 10), 2)
        self.assertEqual(self.run_cmd("note_del", "all yes"), "🗑️ ۲ یادداشت حذف شد.")
        self.assertEqual(self.store.count("tg", 1, 10), 0)
        self.assertEqual(self.run_cmd("note_del", "all yes"), notes.NO_NOTES)
        self.assertEqual(self.run_cmd("note_del", "all"), notes.NO_NOTES)

    def test_delete_all_leaves_other_chats_alone(self):
        self.run_cmd("note", "mine", chat=1)
        self.run_cmd("note", "theirs", chat=2)
        self.run_cmd("note_del", "all yes", chat=1)
        self.assertEqual(self.store.count("tg", 2, 10), 1)

    def test_commands_are_on_their_own_line_in_backticks(self):
        outputs = [self.run_cmd("note", "a"), self.run_cmd("notes"), self.run_cmd("notes", "1"), self.run_cmd("note_del", ""),
                   self.run_cmd("note_del", "all"), self.run_cmd("note_del", "9"), self.run_cmd("note", ""), self.run_cmd("notes", "9")]
        for out in outputs:
            for line in out.splitlines():
                if "/note" in line:
                    self.assertTrue(line.startswith("`/note") and line.endswith("`"), line)

    def test_errors_never_escape(self):
        with mock.patch.object(self.svc, "add", side_effect=RuntimeError(f"x {KEY}")), mock.patch.object(config, "SUPABASE_KEY", KEY), \
                self.assertLogs("core.notes", "ERROR") as logs:
            out = self.run_cmd("note", "a")
        self.assertEqual(out, "خطا در یادداشت‌ها؛ دوباره امتحان کنید.")
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_a_store_that_is_down_gives_the_safe_text(self):
        with mock.patch.object(self.store, "list", side_effect=StoreError("x")):
            self.assertEqual(self.run_cmd("notes"), notes.STORE_DOWN_TEXT)

    def test_pending_tools_map_to_commands(self):
        self.assertEqual(notes.PENDING_TOOLS, {"note": "note", "notes_find": "notes", "note_del": "note_del"})
        self.assertTrue(set(notes.PENDING_TOOLS.values()) <= set(notes.COMMANDS))


class TelegramNoteTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.svc = NoteService(MemoryStore())
        for patcher in (mock.patch.object(notes, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=rt.TEHRAN_OFFSET)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_work_and_are_free_of_the_rate_limit(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for i in range(3):
                self.app.on_note(tg_message(text=f"/note یادداشت {i}"))
        self.assertEqual(self.svc.store.count("tg", 1, 10), 3)
        self.assertTrue(all("ذخیره شد" in t for t in self.replies()))

    def test_list_show_and_delete_through_the_adapter(self):
        self.app.on_note(tg_message(text="/note رمز وای‌فای"))
        self.app.on_note(tg_message(text="/notes وای"))
        self.assertIn("رمز وای‌فای", self.replies()[-1])
        self.app.on_note(tg_message(text="/notes 1"))
        self.assertIn("📝 یادداشت ۱", self.replies()[-1])
        self.app.on_note(tg_message(text="/note_del 1"))
        self.assertIn("حذف شد", self.replies()[-1])

    def test_a_multiline_note_keeps_its_lines(self):
        self.app.on_note(tg_message(text="/note خط اول\nخط دوم"))
        self.assertEqual(self.svc.store.list("tg", 1, 1)[0].text, "خط اول\nخط دوم")

    def test_the_bot_username_suffix_is_accepted(self):
        self.app.on_note(tg_message(text="/note@my_bot سلام"))
        self.assertEqual(self.svc.store.list("tg", 1, 1)[0].text, "سلام")

    def test_commands_come_out_as_copyable_code(self):
        self.app.on_note(tg_message(text="/notes"))
        self.assertEqual(self.replies()[-1], "هنوز یادداشتی ندارید. برای ذخیره:\n<code>/note متن</code>")

    def test_chats_do_not_see_each_other(self):
        self.app.on_note(tg_message(chat=1, text="/note راز"))
        self.app.on_note(tg_message(chat=2, text="/notes"))
        self.assertNotIn("راز", self.replies()[-1])

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.app.on_note(tg_message(user=111, text="/note a"))
        self.assertEqual(self.svc.store.count("tg", 1, 10), 0)
        self.assertEqual(self.replies(), [])

    def test_the_menu_buttons_save_search_list_and_delete(self):
        from tests.test_menu import tg_call
        answers = {}
        for tool, text in (("note", "از دکمه"), ("notes_find", "دکمه"), ("note_del", "1")):
            self.app.on_tool_callback(tg_call(f"t:{tool}"))
            self.assertEqual(self.app._session(1).pending_tool, tool)
            self.app.on_text(tg_message(text=text))
            self.assertEqual(self.app._session(1).pending_tool, "")
            answers[tool] = self.replies()[-1]
        self.assertIn("ذخیره شد", answers["note"])
        self.assertIn("از دکمه", answers["notes_find"])
        self.assertIn("حذف شد", answers["note_del"])
        self.app.on_tool_callback(tg_call("t:notes"))
        self.assertEqual(self.replies()[-1], notes.NO_NOTES.replace("`/note متن`", "<code>/note متن</code>"))

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertTrue({"note", "notes", "note_del"} <= registered)


class BaleNoteTests(BaleTestCase):
    def setUp(self):
        super().setUp()
        self.svc = NoteService(MemoryStore())
        for patcher in (mock.patch.object(notes, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=rt.TEHRAN_OFFSET)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_through_handle_message(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/note رمز"))
        self.app.handle_message(message(text="/notes رمز"))
        self.assertIn("ذخیره شد", self.texts()[0])
        self.assertIn("رمز", self.texts()[1])
        self.assertEqual(self.svc.store.count("bale", 60, 10), 1)

    def test_bale_shows_commands_on_their_own_line_without_backticks(self):
        from tests.test_bale_handler import message
        self.app.handle_message(message(text="/notes"))
        self.assertEqual(self.texts()[0], "هنوز یادداشتی ندارید. برای ذخیره:\n/note متن")


class BaleNoteMenuTests(bm.BaleMenuCase):
    def setUp(self):
        super().setUp()
        self.svc = NoteService(MemoryStore())
        for patcher in (mock.patch.object(notes, "service", self.svc), mock.patch.object(rt, "get_tz", return_value=rt.TEHRAN_OFFSET)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_menu_buttons_wait_for_text_then_run_the_command(self):
        answers = {}
        for tool, text in (("note", "از دکمه"), ("notes_find", "دکمه"), ("note_del", "1")):
            self.app.handle_callback(bm.cb(f"t:{tool}"))
            self.assertEqual(self.session().pending_tool, tool)
            self.app.handle_message(bm.msg(text))
            self.assertEqual(self.session().pending_tool, "")
            answers[tool] = self.texts()[-1]
        self.assertIn("ذخیره شد", answers["note"])
        self.assertIn("از دکمه", answers["notes_find"])
        self.assertIn("حذف شد", answers["note_del"])
        self.assertEqual(self.svc.store.count("bale", bm.CHAT, 10), 0)

    def test_the_notes_page_and_its_buttons(self):
        self.app.handle_callback(bm.cb("m:notes"))
        text = self.of("editMessageText")[0]["text"]
        self.assertIn("یادداشت‌ها", text)
        self.assertNotIn("<", text)
        buttons = [b["callback_data"] for b in self.buttons(self.of("editMessageText")[0]["reply_markup"])]
        self.assertEqual(buttons, ["t:note", "t:notes", "t:notes_find", "t:note_del", "t:review", "t:review_daily", "m:main"])

    def test_the_latest_button_lists_at_once(self):
        self.svc.add("bale", bm.CHAT, "قدیمی")
        self.app.handle_callback(bm.cb("t:notes"))
        self.assertIn("قدیمی", self.texts()[-1])
        self.assertEqual(self.session().pending_tool, "")


if __name__ == "__main__":
    unittest.main()
