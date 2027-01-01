"""Supabase answers at most "Max rows" (1000 by default) rows per request and says nothing: the stores must page."""
import unittest
from datetime import date
from types import SimpleNamespace

from services.expense_store import SupabaseStore as ExpenseStore
from services.note_store import SupabaseStore as NoteStore
from services.paging import fetch_all
from services.reminder_store import SupabaseStore as ReminderStore
from services.settings_store import SupabaseSettingsStore


class CappedHttp:
    """A PostgREST that holds ``rows`` rows and returns at most ``cap`` of them per request."""

    def __init__(self, rows, cap=1000):
        self.rows, self.cap, self.calls = rows, cap, []

    def request(self, method, url, params=None, **kwargs):
        self.calls.append(params)
        start = params.get("offset", 0)
        data = self.rows[start:start + min(params.get("limit", self.cap), self.cap)]
        return SimpleNamespace(status_code=200, json=lambda: data, text="")


def expense(i):
    return {"id": i, "platform": "tg", "chat_id": 1, "amount": 1, "category": "c", "note": "", "spent_on": "2026-12-24"}


def note(i):
    return {"id": i, "platform": "tg", "chat_id": 1, "text": str(i), "created_at": "2026-12-24T08:00:00+00:00"}


def expense_store(count, cap=1000):
    http = CappedHttp([expense(i) for i in range(1, count + 1)], cap)
    return ExpenseStore("https://p.supabase.co", "k", session=http), http


def note_store(count, cap=1000):
    http = CappedHttp([note(i) for i in range(1, count + 1)], cap)
    return NoteStore("https://p.supabase.co", "k", session=http), http


WINDOW = (date(2026, 1, 1), date(2027, 1, 1))


class FetchAllTests(unittest.TestCase):
    def run_pages(self, total, limit, cap=1000):
        asked = []

        def page(size, offset):
            asked.append((size, offset))
            return list(range(total))[offset:offset + min(size, cap)]

        return fetch_all(page, limit), asked

    def test_reads_everything_across_pages_in_order(self):
        items, asked = self.run_pages(2500, 100000)
        self.assertEqual(items, list(range(2500)))
        self.assertEqual([offset for _, offset in asked], [0, 1000, 2000, 2500])

    def test_stops_at_the_limit(self):
        items, asked = self.run_pages(5000, 1500)
        self.assertEqual(items, list(range(1500)))
        self.assertEqual(asked, [(1000, 0), (500, 1000)])

    def test_a_server_that_caps_lower_than_a_page_is_still_read_whole(self):
        items, _ = self.run_pages(1234, 100000, cap=300)
        self.assertEqual(items, list(range(1234)))

    def test_a_clearly_short_answer_ends_without_another_request(self):
        for total, limit in ((3, 15), (0, 15), (1, 1), (40, 500)):
            with self.subTest(total=total, limit=limit):
                items, asked = self.run_pages(total, limit)
                self.assertEqual(len(items), min(total, limit))
                self.assertEqual(len(asked), 1)

    def test_never_returns_more_than_the_limit_even_if_the_page_is_too_long(self):
        self.assertEqual(len(fetch_all(lambda size, offset: list(range(50)), 10)), 10)


class LoaderTests(unittest.TestCase):
    """What the bot reads at start-up: a row left behind there is a reminder that never fires."""

    def test_every_waiting_reminder_is_loaded_past_the_first_page(self):
        rows = [{"id": i, "platform": "tg", "chat_id": 1, "due_at": "2027-01-01T08:00:00+00:00", "text": "x"} for i in range(1, 1501)]
        http = CappedHttp(rows)
        loaded = ReminderStore("https://p.supabase.co", "k", session=http).load()
        self.assertEqual([r.id for r in loaded], list(range(1, 1501)))
        self.assertEqual([c["offset"] for c in http.calls], [0, 1000, 1500])
        self.assertEqual(http.calls[0]["order"], "due_at.asc,id.asc")     # a tie in time must not move rows between pages

    def test_every_chats_settings_are_loaded_past_the_first_page(self):
        http = CappedHttp([{"platform": "tg", "chat_id": i, "data": {}} for i in range(1500)])
        self.assertEqual(len(SupabaseSettingsStore("https://p.supabase.co", "k", session=http).load_all()), 1500)
        self.assertEqual(http.calls[0]["order"], "platform.asc,chat_id.asc")


class StoreTests(unittest.TestCase):
    def test_expense_reads_go_past_the_cap(self):
        store, _ = expense_store(2500)
        self.assertEqual([r.id for r in store.between("tg", 1, *WINDOW, 5000)], list(range(1, 2501)))
        self.assertEqual(len(store.between("tg", 1, *WINDOW, 1200)), 1200)
        self.assertEqual(store.count("tg", 1, 10 ** 9), 2500)

    def test_every_page_keeps_the_chat_filter_and_the_window(self):
        store, http = expense_store(2500)
        store.between("tg", 1, *WINDOW, 5000)
        for params in http.calls:
            self.assertEqual((params["platform"], params["chat_id"]), ("eq.tg", "eq.1"))
            self.assertIn("and", params)

    def test_note_reads_go_past_the_cap(self):
        store, _ = note_store(1700)
        self.assertEqual(len(store.list("tg", 1, 100000)), 1700)
        self.assertEqual(store.count("tg", 1, 10 ** 9), 1700)

    def test_reached_is_exact_beyond_the_cap_and_costs_one_request(self):
        for make in (expense_store, note_store):
            with self.subTest(store=make.__name__):
                store, http = make(2000)
                self.assertTrue(store.reached("tg", 1, 2000))
                self.assertFalse(store.reached("tg", 1, 2001))
                self.assertTrue(store.reached("tg", 1, 1))
                self.assertEqual(len(http.calls), 3)
                self.assertEqual(http.calls[0]["offset"], 1999)

    def test_reached_keeps_the_chat_filter(self):
        store, http = note_store(3)
        store.reached("tg", 1, 2)
        self.assertEqual((http.calls[0]["platform"], http.calls[0]["chat_id"]), ("eq.tg", "eq.1"))


if __name__ == "__main__":
    unittest.main()
