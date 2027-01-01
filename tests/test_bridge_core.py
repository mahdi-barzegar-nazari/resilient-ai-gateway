"""The Telegram <-> Bale bridge core: link codes, links, quotas and relaying (no Bot API involved)."""
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

import config
from core import bridge
from core.bridge import BridgeError, BridgeService, Item, normalize_code
from core.session import PLATFORM_BALE as BALE, PLATFORM_TELEGRAM as TG
from services.bridge_store import MemoryLinkStore, StoreError, SupabaseLinkStore, make_store
from tests.helpers import FakeClock


class Delivery:
    """Stands in for the two adapters: records what each sink was asked to deliver."""

    def __init__(self, svc):
        self.got = {TG: [], BALE: []}
        for platform in (TG, BALE):
            svc.register_sink(platform, lambda chat, item, p=platform: self.got[p].append((chat, item)), lambda p=platform: f"{p}_bot")


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1_000_000.0)
        self.store = MemoryLinkStore()
        self.svc = BridgeService(self.store, self.clock)
        self.delivery = Delivery(self.svc)

    def link(self, tg=1, bale=60):
        code = self.svc.create_code(TG, tg)
        self.assertEqual(self.svc.redeem(BALE, bale, code), (bridge.REDEEM_OK, tg))


class CodeTests(BridgeTestCase):
    def test_codes_use_the_unambiguous_alphabet(self):
        for _ in range(50):
            code = self.svc.create_code(TG, 1)
            self.assertEqual(len(code), bridge.CODE_LENGTH)
            self.assertTrue(set(code) <= set(bridge.CODE_ALPHABET))
            self.assertFalse(set(code) & set("01OI"))

    def test_normalize_accepts_what_people_type(self):
        self.assertEqual(normalize_code(" abcd-2345 "), "ABCD2345")
        self.assertEqual(normalize_code("T_ABCD2345"), "ABCD2345")
        self.assertEqual(normalize_code("b_abcd2345"), "ABCD2345")
        for bad in ("", None, "ABC", "ABCD234O", "ABCD23456", "X_ABCD2345"):
            self.assertEqual(normalize_code(bad), "", bad)

    def test_a_code_works_once_on_the_other_side(self):
        code = self.svc.create_code(TG, 1)
        self.assertEqual(self.svc.redeem(BALE, 60, f"T_{code}"), (bridge.REDEEM_OK, 1))
        self.assertEqual(self.svc.redeem(BALE, 61, code)[0], bridge.REDEEM_BAD)

    def test_the_same_side_cannot_redeem_its_own_code(self):
        code = self.svc.create_code(TG, 1)
        self.assertEqual(self.svc.redeem(TG, 2, code), (bridge.REDEEM_SAME_SIDE, None))
        self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_OK)   # still valid for the right side

    def test_a_code_made_on_bale_links_the_other_way(self):
        code = self.svc.create_code(BALE, 60)
        self.assertEqual(self.svc.redeem(TG, 1, code), (bridge.REDEEM_OK, 60))
        self.assertEqual(self.svc.partner(TG, 1), (BALE, 60))
        self.assertEqual(self.svc.partner(BALE, 60), (TG, 1))

    def test_a_code_expires(self):
        code = self.svc.create_code(TG, 1)
        self.clock.advance(config.BRIDGE_CODE_TTL_SECONDS + 1)
        self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_BAD)

    def test_a_new_code_replaces_the_chats_old_one(self):
        first = self.svc.create_code(TG, 1)
        second = self.svc.create_code(TG, 1)
        self.assertEqual(self.svc.redeem(BALE, 60, first)[0], bridge.REDEEM_BAD)
        self.assertEqual(self.svc.redeem(BALE, 60, second)[0], bridge.REDEEM_OK)

    def test_open_codes_are_capped(self):
        for chat in range(bridge.MAX_OPEN_CODES):
            self.assertIsNotNone(self.svc.create_code(TG, chat))
        self.assertIsNone(self.svc.create_code(TG, 10_000))
        self.clock.advance(config.BRIDGE_CODE_TTL_SECONDS + 1)
        self.assertIsNotNone(self.svc.create_code(TG, 10_000))

    def test_wrong_guesses_are_throttled_even_for_the_right_code_afterwards(self):
        code = self.svc.create_code(TG, 1)
        for _ in range(config.BRIDGE_CODE_ATTEMPTS):
            self.assertEqual(self.svc.redeem(BALE, 60, "AAAAAAAA")[0], bridge.REDEEM_BAD)
        self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_THROTTLED)
        self.assertEqual(self.svc.redeem(BALE, 61, code)[0], bridge.REDEEM_OK)   # another chat is not affected

    def test_the_throttle_ends_with_the_code_lifetime(self):
        for _ in range(config.BRIDGE_CODE_ATTEMPTS):
            self.svc.redeem(BALE, 60, "AAAAAAAA")
        self.clock.advance(config.BRIDGE_CODE_TTL_SECONDS + 1)
        code = self.svc.create_code(TG, 1)
        self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_OK)


class LinkTests(BridgeTestCase):
    def test_linking_and_looking_up(self):
        self.link()
        self.assertEqual(self.svc.partner(TG, 1), (BALE, 60))
        self.assertEqual(self.svc.partner(BALE, 60), (TG, 1))
        self.assertIsNone(self.svc.partner(TG, 2))

    def test_a_new_link_replaces_the_old_ones_of_both_chats(self):
        self.link(1, 60)
        self.link(1, 61)
        self.assertIsNone(self.svc.partner(BALE, 60))
        self.assertEqual(self.svc.partner(TG, 1), (BALE, 61))
        self.link(2, 61)
        self.assertIsNone(self.svc.partner(TG, 1))
        self.assertEqual(self.store.load(), [(2, 61)])

    def test_unlink_returns_the_old_partner_and_forgets_it(self):
        self.link()
        self.assertEqual(self.svc.unlink(TG, 1), (BALE, 60))
        self.assertIsNone(self.svc.partner(BALE, 60))
        self.assertIsNone(self.svc.unlink(TG, 1))
        self.assertEqual(self.store.load(), [])

    def test_links_survive_a_restart_with_a_persistent_store(self):
        self.link()
        fresh = BridgeService(self.store, self.clock)
        Delivery(fresh)
        self.assertEqual(fresh.partner(TG, 1), (BALE, 60))

    def test_a_store_that_fails_on_save_keeps_the_code_and_makes_no_link(self):
        code = self.svc.create_code(TG, 1)
        with mock.patch.object(self.store, "set_link", side_effect=StoreError("down")):
            self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_STORE_DOWN)
        self.assertIsNone(self.svc.partner(TG, 1))
        self.assertEqual(self.svc.redeem(BALE, 60, code)[0], bridge.REDEEM_OK)

    def test_a_store_that_fails_on_delete_keeps_the_link(self):
        self.link()
        with mock.patch.object(self.store, "delete", side_effect=StoreError("down")), self.assertRaises(BridgeError):
            self.svc.unlink(TG, 1)
        self.assertEqual(self.svc.partner(TG, 1), (BALE, 60))

    def test_a_store_that_is_down_at_start_recovers(self):
        self.link()
        fresh = BridgeService(self.store, self.clock)
        Delivery(fresh)
        with mock.patch.object(self.store, "load", side_effect=StoreError("down")):
            self.assertIsNone(fresh.partner(TG, 1))
        self.assertEqual(fresh.partner(TG, 1), (BALE, 60))

    def test_available_needs_both_sinks_and_the_switch(self):
        self.assertTrue(self.svc.available())
        with mock.patch.object(config, "BRIDGE_ENABLED", False):
            self.assertFalse(self.svc.available())
            self.assertIsNone(self.svc.partner(TG, 1))
        half = BridgeService(self.store, self.clock)
        half.register_sink(TG, lambda chat, item: None)
        self.assertFalse(half.available())

    def test_username_is_learned_once_and_failures_are_not_fatal(self):
        calls = []
        self.svc.register_sink(BALE, lambda chat, item: None, lambda: calls.append(1) or " @MyBale ")
        self.assertEqual(self.svc.username_of(BALE), "MyBale")
        self.assertEqual(self.svc.username_of(BALE), "MyBale")
        self.assertEqual(len(calls), 1)
        self.svc.register_sink(TG, lambda chat, item: None, mock.Mock(side_effect=requests.ConnectionError("x")))
        self.assertIsNone(self.svc.username_of(TG))
        self.assertIsNone(BridgeService(self.store).username_of(TG))


class RelayTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.link()

    def test_text_gets_an_origin_line_and_is_not_rich(self):
        self.svc.relay(TG, 1, Item("text", text="سلام"))
        chat, item = self.delivery.got[BALE][0]
        self.assertEqual((chat, item.text, item.rich), (60, "📨 از تلگرام:\nسلام", False))
        self.svc.relay(BALE, 60, Item("text", text="hi"))
        self.assertEqual(self.delivery.got[TG][0][1].text, "📨 از بله:\nhi")

    def test_a_file_keeps_its_bytes_and_gets_the_origin_in_its_caption(self):
        self.svc.relay(TG, 1, Item("photo", data=b"IMG", filename="a.jpg", mime="image/jpeg", caption="cap"))
        _, item = self.delivery.got[BALE][0]
        self.assertEqual((item.kind, item.data, item.filename, item.caption), ("photo", b"IMG", "a.jpg", "📨 از تلگرام\ncap"))
        self.svc.relay(TG, 1, Item("document", data=b"X", filename="f.pdf"))
        self.assertEqual(self.delivery.got[BALE][1][1].caption, "📨 از تلگرام")

    def test_a_long_caption_continues_as_a_text_message(self):
        self.svc.relay(TG, 1, Item("document", data=b"X", filename="f", caption="a" * 1500))
        first, rest = self.delivery.got[BALE][0][1], self.delivery.got[BALE][1][1]
        self.assertLessEqual(len(first.caption), 1024)
        self.assertEqual((rest.kind, len(rest.text)), ("text", 1 + 600))

    def test_refusals_have_safe_persian_texts(self):
        cases = [
            (1, Item("text", text="  ")), (1, Item("photo", data=b"")), (1, Item("sticker", data=b"x")),
            (1, Item("document", data=b"x" * (config.BRIDGE_MAX_BYTES + 1), filename="f")), (2, Item("text", text="x")),
        ]
        for chat, item in cases:
            with self.subTest(kind=item.kind, chat=chat), self.assertRaises(BridgeError) as ctx:
                self.svc.relay(TG, chat, item)
            self.assertTrue(str(ctx.exception).strip())
        self.assertEqual(self.delivery.got, {TG: [], BALE: []})

    def test_the_size_check_before_a_download(self):
        self.svc.check_size(None)
        self.svc.check_size(config.BRIDGE_MAX_BYTES)
        with self.assertRaises(BridgeError) as ctx:
            self.svc.check_size(config.BRIDGE_MAX_BYTES + 1)
        self.assertIn("۲۰", bridge.too_big_text().replace("20", "۲۰"))
        self.assertEqual(str(ctx.exception), bridge.too_big_text())

    def test_the_daily_file_quota_counts_files_only_and_resets(self):
        with mock.patch.object(config, "BRIDGE_DAILY_FILES", 2):
            for _ in range(5):
                self.svc.relay(TG, 1, Item("text", text="t"))
            self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))
            self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))
            with self.assertRaises(BridgeError) as ctx:
                self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))
            self.assertIn("2", str(ctx.exception))
            self.svc.relay(BALE, 60, Item("document", data=b"x", filename="a"))   # the other chat has its own count
            self.clock.advance(86400)
            self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))

    def test_no_quota_when_set_to_zero(self):
        with mock.patch.object(config, "BRIDGE_DAILY_FILES", 0):
            for _ in range(300):
                self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))

    def test_a_failing_sink_never_leaks_its_error_text(self):
        self.svc.register_sink(BALE, mock.Mock(side_effect=RuntimeError("token 123:SECRET refused")))
        with self.assertRaises(BridgeError) as ctx:
            self.svc.relay(TG, 1, Item("text", text="x"))
        self.assertNotIn("SECRET", str(ctx.exception))
        self.assertIn("بله", str(ctx.exception))

    def test_notices_are_rich_and_failures_only_logged(self):
        self.svc.notify(BALE, 60, "✅ `/bridge_on`")
        self.assertTrue(self.delivery.got[BALE][0][1].rich)
        self.svc.register_sink(BALE, mock.Mock(side_effect=RuntimeError("down")))
        self.svc.notify(BALE, 60, "x")   # must not raise


class StoreTests(unittest.TestCase):
    def test_memory_store_replaces_links_of_either_chat(self):
        store = MemoryLinkStore()
        store.set_link(1, 60)
        store.set_link(2, 60)
        store.set_link(2, 61)
        self.assertEqual(store.load(), [(2, 61)])
        store.delete(2)
        self.assertEqual(store.load(), [])

    def test_supabase_calls(self):
        calls = []

        class Http:
            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                rows = [{"tg_chat": 2, "bale_chat": 61}, {"tg_chat": 1, "bale_chat": 60}]
                return SimpleNamespace(status_code=200, json=lambda: rows, text="")

        store = SupabaseLinkStore("https://p.supabase.co", "sb_secret_KEY", session=Http())
        self.assertEqual(store.load(), [(1, 60), (2, 61)])
        store.set_link(1, 60)
        store.delete(1)
        self.assertEqual([c[0] for c in calls], ["GET", "DELETE", "POST", "DELETE"])
        self.assertTrue(calls[0][1].endswith("/rest/v1/bridge_links"))
        self.assertEqual(calls[1][2]["params"], {"or": "(tg_chat.eq.1,bale_chat.eq.60)"})
        self.assertEqual(calls[2][2]["json"], {"tg_chat": 1, "bale_chat": 60})
        self.assertEqual(calls[3][2]["params"], {"tg_chat": "eq.1"})
        self.assertEqual(calls[0][2]["headers"]["apikey"], "sb_secret_KEY")

    def test_supabase_errors_never_carry_the_key(self):
        class Http:
            def __init__(self, answer):
                self.answer = answer

            def request(self, *args, **kwargs):
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer

        cases = [requests.ConnectionError("boom sb_secret_KEY"), SimpleNamespace(status_code=401, text="bad sb_secret_KEY", json=lambda: {}),
                 SimpleNamespace(status_code=200, json=lambda: [{"x": 1}], text="")]
        for answer in cases:
            with self.subTest(answer=type(answer).__name__), mock.patch.object(config, "SUPABASE_KEY", "sb_secret_KEY"):
                with self.assertRaises(StoreError) as ctx:
                    SupabaseLinkStore("https://p.supabase.co", "sb_secret_KEY", session=Http(answer)).load()
                self.assertNotIn("sb_secret_KEY", str(ctx.exception))

    def test_make_store_choice(self):
        for url, key, kind in (("", "", MemoryLinkStore), ("https://p.supabase.co", "k", SupabaseLinkStore),
                               ("http://p.supabase.co", "k", MemoryLinkStore), ("https://p.supabase.co", "", MemoryLinkStore)):
            with mock.patch.object(config, "SUPABASE_URL", url), mock.patch.object(config, "SUPABASE_KEY", key):
                self.assertIsInstance(make_store(), kind)
