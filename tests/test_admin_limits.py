"""Admins are exempt from every usage limit, and only get a heads-up when they use a lot.

Covers the switch (``utils/limits.py``), the heads-up (``core/usage_watch.py``), each lifted limit on its own, and both adapters:
the switch must be set from the sender of every update, never leak to the next sender, and never reach somebody who is not an admin.
"""
import datetime as dt
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from bot import bale_handler as bh
from bot import bridge_commands
from bot import telegram_handler as th
from core import bridge, usage_watch
from core.bridge import BridgeError, BridgeService, Item
from core.errors import ToolError
from core.ratelimit import check_rate_limit
from core.session import PLATFORM_BALE as BALE, PLATFORM_TELEGRAM as TG, sessions
from services import file_service, reminder_time as rt, tools, tts_service
from services.bridge_store import MemoryLinkStore
from tests.helpers import BaseTestCase, FakeClock, ReloadedConfig, patch_bot, tg_call, tg_message
from tests.test_bale_handler import message as bale_message
from tests.test_reminders import ServiceTestCase
from utils import limits

ADMIN, OTHER = 91, 92
TEHRAN = rt.TEHRAN_OFFSET
NOW = dt.datetime(2026, 12, 13, 15, 16, tzinfo=TEHRAN)


class AsAdmin:
    """Mix-in: everything a test does runs as an admin (the switch is lifted for this thread) until ``as_other`` is called."""

    def as_admin(self):
        limits.set_unlimited(True)
        self.addCleanup(limits.set_unlimited, False)

    @staticmethod
    def as_other():
        limits.set_unlimited(False)


# ---------------------------------------------------------------- the switch
class SwitchTests(unittest.TestCase):
    def tearDown(self):
        limits.set_unlimited(False)

    def test_limited_by_default(self):
        self.assertFalse(limits.unlimited())
        self.assertEqual(limits.cap(100), 100)

    def test_an_admin_has_no_cap(self):
        limits.set_unlimited(True)
        self.assertTrue(limits.unlimited())
        self.assertGreater(limits.cap(100), 10 ** 30)
        self.assertFalse(5 * 1024 * 1024 * 1024 > limits.cap(100))

    def test_it_can_be_switched_back(self):
        limits.set_unlimited(True)
        limits.set_unlimited(False)
        self.assertEqual(limits.cap(7), 7)

    def test_only_a_real_true_lifts_the_limits(self):
        for value in (None, 0, "", False):
            with self.subTest(value=value):
                limits.set_unlimited(value)
                self.assertFalse(limits.unlimited())

    def test_a_thread_never_sees_another_threads_value(self):
        limits.set_unlimited(True)
        seen = []
        worker = threading.Thread(target=lambda: seen.append(limits.unlimited()))
        worker.start()
        worker.join()
        self.assertEqual(seen, [False])     # a thread the adapters did not start is limited
        self.assertTrue(limits.unlimited())

        seen.clear()

        def other():
            limits.set_unlimited(False)
            seen.append(limits.unlimited())

        worker = threading.Thread(target=other)
        worker.start()
        worker.join()
        self.assertEqual(seen, [False])
        self.assertTrue(limits.unlimited())  # and the worker did not switch this thread back


# ---------------------------------------------------------------- the heads-up
class UsageWatchTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1000.0)
        self.watch = usage_watch.UsageWatch(self.clock)
        for name, value in (("ADMIN_WARN_REQUESTS", 3), ("ADMIN_WARN_WINDOW_HOURS", 1.0), ("ADMIN_WARN_FILES", 2)):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def note(self, kind=usage_watch.REQUESTS, platform=TG, user=ADMIN):
        return self.watch.note(kind, platform, user)

    def test_no_notice_below_the_threshold_then_one_at_it(self):
        self.assertEqual([self.note(), self.note()], [None, None])
        text = self.note()
        self.assertIn("3 درخواست", text)
        self.assertIn("1 ساعت", text)
        self.assertIn("محدودیتی نیست", text)

    def test_one_notice_per_window_however_much_more_is_used(self):
        notices = [self.note() for _ in range(30)]
        self.assertEqual(len([n for n in notices if n]), 1)

    def test_a_new_notice_after_the_window_if_the_use_goes_on(self):
        for _ in range(3):
            self.note()
        self.clock.advance(3600)
        self.assertEqual([self.note(), self.note()], [None, None])
        self.assertIsNotNone(self.note())

    def test_slow_use_never_triggers_it(self):
        for _ in range(20):
            self.clock.advance(1900)   # fewer than 3 within any hour
            self.assertIsNone(self.note())

    def test_each_admin_platform_and_kind_is_counted_on_its_own(self):
        for _ in range(2):
            self.assertEqual([self.note(user=ADMIN), self.note(user=OTHER), self.note(platform=BALE)], [None] * 3)
        for kwargs in ({"user": ADMIN}, {"user": OTHER}, {"platform": BALE}):    # each is at 2 of 3: its own third one triggers
            with self.subTest(**kwargs):
                self.assertIsNotNone(self.note(**kwargs))
        self.assertIsNone(self.note(kind=usage_watch.FILES))                      # files are a separate count (1 of 2)

    def test_files_are_counted_per_day(self):
        self.assertIsNone(self.note(kind=usage_watch.FILES))
        text = self.note(kind=usage_watch.FILES)
        self.assertIn("2 فایل", text)
        self.assertIn("24 ساعت", text)
        self.clock.advance(86400 + 1)
        self.assertIsNone(self.note(kind=usage_watch.FILES))

    def test_a_zero_threshold_turns_a_notice_off(self):
        with mock.patch.object(config, "ADMIN_WARN_REQUESTS", 0), mock.patch.object(config, "ADMIN_WARN_FILES", 0):
            for _ in range(50):
                self.assertIsNone(self.note())
                self.assertIsNone(self.note(kind=usage_watch.FILES))

    def test_memory_is_bounded_by_the_threshold(self):
        for _ in range(500):
            self.note()
        self.assertLessEqual(len(self.watch._hits[(usage_watch.REQUESTS, TG, ADMIN)]), 3)

    def test_changing_the_threshold_at_runtime_is_picked_up(self):
        for _ in range(2):
            self.note()
        with mock.patch.object(config, "ADMIN_WARN_REQUESTS", 2):
            self.assertIsNotNone(self.note())

    def test_reset_forgets_everything(self):
        for _ in range(3):
            self.note()
        self.watch.reset()
        self.assertIsNone(self.note())

    def test_the_thresholds_come_from_the_environment(self):
        with ReloadedConfig(ADMIN_WARN_REQUESTS=None, ADMIN_WARN_WINDOW_HOURS=None, ADMIN_WARN_FILES=None) as cfg:
            self.assertEqual((cfg.ADMIN_WARN_REQUESTS, cfg.ADMIN_WARN_WINDOW_HOURS, cfg.ADMIN_WARN_FILES), (300, 1.0, 500))
        with ReloadedConfig(ADMIN_WARN_REQUESTS="0", ADMIN_WARN_WINDOW_HOURS="2.5", ADMIN_WARN_FILES="9") as cfg:
            self.assertEqual((cfg.ADMIN_WARN_REQUESTS, cfg.ADMIN_WARN_WINDOW_HOURS, cfg.ADMIN_WARN_FILES), (0, 2.5, 9))
        with ReloadedConfig(ADMIN_WARN_REQUESTS="-4", ADMIN_WARN_WINDOW_HOURS="0", ADMIN_WARN_FILES="x") as cfg:
            self.assertEqual((cfg.ADMIN_WARN_REQUESTS, cfg.ADMIN_WARN_WINDOW_HOURS, cfg.ADMIN_WARN_FILES), (300, 1.0, 500))


class RateDecisionTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        for patcher in (
            mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [ADMIN]),
            mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [77]),
            mock.patch.object(config, "RATE_LIMIT_MAX", 2),
            mock.patch.object(config, "ADMIN_WARN_REQUESTS", 4),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_an_admin_is_never_blocked_and_is_warned_once(self):
        decisions = [check_rate_limit(TG, ADMIN) for _ in range(40)]
        self.assertTrue(all(d.allowed and not d.notify for d in decisions))
        warned = [d for d in decisions if d.warning]
        self.assertEqual(len(warned), 1)
        self.assertEqual(decisions.index(warned[0]), 3)     # the 4th request

    def test_a_listed_exempt_user_is_not_blocked_and_gets_no_warning(self):
        decisions = [check_rate_limit(TG, 77) for _ in range(40)]
        self.assertTrue(all(d.allowed and not d.warning for d in decisions))

    def test_everybody_else_is_still_limited_and_never_warned(self):
        decisions = [check_rate_limit(TG, 5) for _ in range(6)]
        self.assertEqual([d.allowed for d in decisions], [True, True, False, False, False, False])
        self.assertFalse(any(d.warning for d in decisions))

    def test_the_admin_id_of_the_other_platform_is_not_an_admin_here(self):
        decisions = [check_rate_limit(BALE, ADMIN) for _ in range(5)]
        self.assertEqual([d.allowed for d in decisions], [True, True, False, False, False])


# ---------------------------------------------------------------- each lifted limit
class BridgeQuotaTests(AsAdmin, unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1_000_000.0)
        self.svc = BridgeService(MemoryLinkStore(), self.clock)
        self.got = []
        for platform in (TG, BALE):
            self.svc.register_sink(platform, lambda chat, item, p=platform: self.got.append((p, chat, item)), lambda: "bot")
        code = self.svc.create_code(TG, 1)
        self.svc.redeem(BALE, 60, code)
        for name, value in (("BRIDGE_DAILY_FILES", 2), ("ADMIN_WARN_FILES", 5)):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        usage_watch.watch.reset()
        self.addCleanup(usage_watch.watch.reset)
        self.addCleanup(limits.set_unlimited, False)

    def send(self):
        return self.svc.relay(TG, 1, Item("document", data=b"x", filename="a"))

    def test_the_daily_quota_still_stops_everybody_else(self):
        self.send(), self.send()
        with self.assertRaises(BridgeError):
            self.send()

    def test_an_admin_has_no_daily_quota(self):
        self.as_admin()
        for _ in range(4):
            self.assertIsNone(self.send())
        self.assertEqual(len(self.got), 4)

    def test_an_admin_gets_one_heads_up_on_a_heavy_day_and_the_file_still_goes(self):
        self.as_admin()
        results = [self.send() for _ in range(12)]
        self.assertEqual([r is not None for r in results].count(True), 1)
        self.assertIn("5 فایل", next(r for r in results if r))
        self.assertEqual(len(self.got), 12)

    def test_texts_never_count_and_never_warn(self):
        self.as_admin()
        for _ in range(30):
            self.assertIsNone(self.svc.relay(TG, 1, Item("text", text="hi")))

    def test_the_size_limit_of_the_platforms_still_applies_to_an_admin(self):
        self.as_admin()
        with self.assertRaises(BridgeError):
            self.svc.relay(TG, 1, Item("document", data=b"x" * (config.BRIDGE_MAX_BYTES + 1), filename="a"))

    def test_the_admin_quota_switch_does_not_leak_to_the_next_sender(self):
        self.as_admin()
        for _ in range(5):
            self.send()
        self.as_other()
        self.send(), self.send()
        with self.assertRaises(BridgeError):
            self.send()


class ReminderLimitTests(AsAdmin, ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(limits.set_unlimited, False)

    def add(self, minutes=10, text="x", chat=1, repeat=None, days=None):
        due = NOW + (dt.timedelta(days=days) if days else dt.timedelta(minutes=minutes))
        return self.svc.add("tg", chat, due, text, repeat=repeat)

    def test_the_text_length_cap(self):
        long_text = "x" * (config.REMINDER_MAX_CHARS + 1)
        with self.assertRaises(ToolError):
            self.add(text=long_text)
        self.as_admin()
        self.assertEqual(self.add(text=long_text).text, long_text)

    def test_how_far_ahead_cap(self):
        far = config.REMINDER_MAX_DAYS + 30
        with self.assertRaises(ToolError):
            self.add(days=far)
        self.as_admin()
        self.add(days=far)

    def test_pending_cap(self):
        for _ in range(config.REMINDER_MAX_PENDING):
            self.add()
        with self.assertRaises(ToolError):
            self.add()
        self.as_admin()
        for _ in range(5):
            self.add()
        self.as_other()
        with self.assertRaises(ToolError):     # the cap is back for anybody else, and counts what the admin added
            self.add(chat=1)

    def test_repeating_cap(self):
        with mock.patch.object(config, "REMINDER_MAX_PENDING", 50), mock.patch.object(config, "REMINDER_MAX_REPEATING", 2):
            for _ in range(2):
                self.add(repeat="d@08:00")
            with self.assertRaises(ToolError):
                self.add(repeat="d@08:00")
            self.as_admin()
            self.add(repeat="d@08:00")

    def test_shortest_repeat_interval(self):
        with self.assertRaises(rt.WhenError):
            rt.parse_request("هر 1 دقیقه آب", NOW)
        self.as_admin()
        due, text, rule = rt.parse_request("هر 1 دقیقه آب", NOW)
        self.assertEqual((rule, text), ("i@1", "آب"))
        self.assertEqual(due, NOW + dt.timedelta(minutes=1))

    def test_an_admin_still_cannot_repeat_every_zero_minutes(self):
        self.as_admin()
        with self.assertRaises(rt.WhenError):
            rt.parse_request("هر 0 دقیقه آب", NOW)

    def test_past_times_and_empty_text_are_still_refused_for_an_admin(self):
        self.as_admin()
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW - dt.timedelta(minutes=1), "x")
        with self.assertRaises(ToolError):
            self.svc.add("tg", 1, NOW + dt.timedelta(minutes=5), "   ")


class TextCapTests(AsAdmin, unittest.TestCase):
    def tearDown(self):
        limits.set_unlimited(False)

    def test_translate_cap(self):
        text = "x" * (config.TRANSLATE_MAX_CHARS + 1)
        with mock.patch.object(tools, "process_ai_query", return_value=("done", "")) as model:
            with self.assertRaises(ToolError):
                tools.tool_translate(text)
            model.assert_not_called()
            self.as_admin()
            self.assertEqual(tools.tool_translate(text), "done")
            model.assert_called_once()

    def test_speech_cap(self):
        text = "جمله‌ی کوتاه است. " * 200
        cut, truncated = tts_service.limit_text(text)
        self.assertTrue(truncated)
        self.assertLessEqual(len(cut), config.TTS_MAX_CHARS)
        self.as_admin()
        self.assertEqual(tts_service.limit_text(text), (text, False))

    def test_an_explicit_cap_is_still_honoured_for_an_admin(self):
        self.as_admin()
        cut, truncated = tts_service.limit_text("a. " * 100, max_chars=20)
        self.assertTrue(truncated)
        self.assertLessEqual(len(cut), 20)


# ---------------------------------------------------------------- the adapters
class SwitchSetByAdapters:
    """The switch follows the sender of each update, on both platforms."""

    def observe(self):
        """Run ``probe`` as an update of a given user and return what the limits looked like inside it."""
        raise NotImplementedError

    def test_the_switch_is_on_for_an_admin_and_off_for_everybody_else(self):
        self.assertTrue(self.observe(ADMIN))
        self.assertFalse(self.observe(OTHER))

    def test_an_admin_update_does_not_leak_into_the_next_update_of_somebody_else(self):
        self.assertTrue(self.observe(ADMIN))
        self.assertFalse(self.observe(OTHER))
        self.assertTrue(self.observe(ADMIN))
        self.assertFalse(self.observe(OTHER))

    def test_the_switch_is_set_even_when_the_sender_is_refused(self):
        self.assertTrue(self.observe(ADMIN))
        with mock.patch.object(config, "ALLOWED_USERS", [12345]):
            self.assertFalse(self.observe(OTHER))     # refused by the allow-list, but it must not inherit the admin's switch
            self.assertFalse(limits.unlimited())


class TelegramSwitchTests(SwitchSetByAdapters, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        patch_bot(self, self.app)
        patcher = mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [ADMIN])
        patcher.start()
        self.addCleanup(patcher.stop)

    def observe(self, user):
        seen = []
        with mock.patch.object(th, "run_chat", side_effect=lambda *a, **k: seen.append(limits.unlimited()) or "answer"):
            self.app.on_text(tg_message(chat=user, user=user, text="hello"))
        return seen[0] if seen else limits.unlimited()

    def test_callbacks_set_it_too(self):
        self.assertFalse(limits.unlimited())
        self.app.on_menu_callback(tg_call("m:main", user=ADMIN))
        self.assertTrue(limits.unlimited())
        self.app.on_menu_callback(tg_call("m:main", user=OTHER))
        self.assertFalse(limits.unlimited())


class BaleSwitchTests(SwitchSetByAdapters, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.sent = []
        for name, fake in (("send", lambda chat, text, reply_markup=None: self.sent.append(text) or True),
                           ("_call", lambda method, payload: True)):
            patcher = mock.patch.object(self.app, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(config, "ADMIN_BALE_IDS", [ADMIN])
        patcher.start()
        self.addCleanup(patcher.stop)

    def observe(self, user):
        seen = []
        with mock.patch.object(bh, "run_chat", side_effect=lambda *a, **k: seen.append(limits.unlimited()) or "answer"):
            self.app.handle_message(bale_message(chat=user, user=user, text="hello"))
        return seen[0] if seen else limits.unlimited()

    def test_button_presses_set_it_too(self):
        def press(user):
            self.app.handle_callback({
                "id": "c1", "from": {"id": user}, "data": "m:main",
                "message": {"message_id": 5, "chat": {"id": user}},
            })

        press(ADMIN)
        self.assertTrue(limits.unlimited())
        press(OTHER)
        self.assertFalse(limits.unlimited())


class TelegramAdminLimitTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        self.rec = patch_bot(self, self.app, get_file=SimpleNamespace(file_path="a/b.ogg"), download_file=b"DATA")
        for patcher in (
            mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [ADMIN]),
            mock.patch.object(config, "MAX_AUDIO_SECONDS", 2),
            mock.patch.object(config, "MAX_FILE_BYTES", 50),
            mock.patch.object(config, "ADMIN_WARN_REQUESTS", 3),
            mock.patch.object(config, "RATE_LIMIT_MAX", 2),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for module, name, result in ((th, "transcribe_audio", "سلام"), (th, "run_chat", "answer")):
            patcher = mock.patch.object(module, name, return_value=result)
            patcher.start()
            self.addCleanup(patcher.stop)

    def replies(self):
        return self.rec.texts("reply_to")

    def voice(self, user, seconds=5):
        voice = SimpleNamespace(duration=seconds, file_id="V1")
        self.app.on_voice(tg_message(chat=user, user=user, text=None, audio=None, voice=voice))

    def document(self, user, size, name="notes.txt", mime="text/plain"):
        doc = SimpleNamespace(file_name=name, mime_type=mime, file_size=size, file_id="F1")
        with mock.patch.object(self.app.bot, "download_file", return_value=b"hello"), \
                mock.patch.object(self.app, "answer") as answer:
            self.app.on_document(tg_message(chat=user, user=user, text=None, caption="", document=doc))
        return answer

    def test_a_long_voice_message_is_refused_for_others_and_accepted_for_an_admin(self):
        self.voice(OTHER)
        self.assertEqual(len(self.rec.of("get_file")), 0)
        self.voice(ADMIN)
        self.assertEqual(len(self.rec.of("get_file")), 1)

    def test_a_big_text_document_is_refused_for_others_and_read_for_an_admin(self):
        self.assertEqual(self.document(OTHER, size=51).call_count, 0)
        self.assertEqual(self.replies(), [file_service.too_big_text()])
        self.assertEqual(self.document(ADMIN, size=51).call_count, 1)

    def test_a_pdf_keeps_its_own_technical_limit_for_an_admin(self):
        with mock.patch.object(th.clients, "gemini_client", object()):
            answer = self.document(ADMIN, size=config.MAX_PDF_BYTES + 1, name="a.pdf", mime="application/pdf")
        self.assertEqual(answer.call_count, 0)
        self.assertEqual(len(self.replies()), 1)

    def test_the_rate_limit_never_blocks_an_admin_and_one_heads_up_comes_before_the_answer(self):
        for _ in range(10):
            self.app.on_text(tg_message(chat=ADMIN, user=ADMIN, text="hello"))
        texts = self.replies() + self.rec.texts("send_message")
        warnings = [t for t in texts if "مصرف بالا" in t]
        self.assertEqual(len(warnings), 1)
        self.assertEqual([t for t in texts if "⏳" in t], [])

    def test_somebody_else_is_still_rate_limited_next_to_an_admin(self):
        for _ in range(10):
            self.app.on_text(tg_message(chat=ADMIN, user=ADMIN, text="hello"))
        for _ in range(5):
            self.app.on_text(tg_message(chat=OTHER, user=OTHER, text="hello"))
        self.assertEqual(len([t for t in self.replies() if "⏳" in t]), 1)


class BaleAdminLimitTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.sent, self.downloads = [], []

        def download(file_id):
            self.downloads.append(file_id)
            return b"hello", "docs/a.txt"

        for patcher in (
            mock.patch.object(self.app, "send", lambda chat, text, reply_markup=None: self.sent.append(text) or True),
            mock.patch.object(self.app, "download", download),
            mock.patch.object(config, "ADMIN_BALE_IDS", [ADMIN]),
            mock.patch.object(config, "MAX_AUDIO_SECONDS", 2),
            mock.patch.object(config, "MAX_FILE_BYTES", 50),
            mock.patch.object(config, "ADMIN_WARN_REQUESTS", 3),
            mock.patch.object(config, "RATE_LIMIT_MAX", 2),
            mock.patch.object(bh, "transcribe_audio", return_value="سلام"),
            mock.patch.object(bh, "run_chat", return_value="answer"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def voice(self, user):
        self.app.handle_message(bale_message(chat=user, user=user, voice={"file_id": "V1", "duration": 5000}))

    def document(self, user, size):
        doc = {"file_id": "D1", "file_name": "notes.txt", "mime_type": "text/plain", "file_size": size}
        with mock.patch.object(self.app, "answer") as answer:
            self.app.handle_message(bale_message(chat=user, user=user, document=doc))
        return answer

    def test_a_long_voice_message_is_refused_for_others_and_accepted_for_an_admin(self):
        self.voice(OTHER)
        self.assertEqual(self.downloads, [])
        self.voice(ADMIN)
        self.assertEqual(self.downloads, ["V1"])

    def test_a_big_text_document_is_refused_for_others_and_read_for_an_admin(self):
        self.assertEqual(self.document(OTHER, size=51).call_count, 0)
        self.assertEqual(self.sent, [file_service.too_big_text()])
        self.assertEqual(self.document(ADMIN, size=51).call_count, 1)

    def test_the_rate_limit_never_blocks_an_admin_and_one_heads_up_comes_with_the_answers(self):
        for _ in range(10):
            self.app.handle_message(bale_message(chat=ADMIN, user=ADMIN, text="hello"))
        self.assertEqual(len([t for t in self.sent if "مصرف بالا" in t]), 1)
        self.assertEqual([t for t in self.sent if "⏳" in t], [])
        self.assertNotIn("`", "".join(self.sent))

    def test_somebody_else_is_still_rate_limited_next_to_an_admin(self):
        for _ in range(10):
            self.app.handle_message(bale_message(chat=ADMIN, user=ADMIN, text="hello"))
        for _ in range(5):
            self.app.handle_message(bale_message(chat=OTHER, user=OTHER, text="hello"))
        self.assertEqual(len([t for t in self.sent if "⏳" in t]), 1)


class BridgeAdminTests(BaseTestCase):
    """An admin's files cross the bridge without a quota; the heads-up follows the "sent" acknowledgement."""

    def setUp(self):
        super().setUp()
        self.tg = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        self.rec = patch_bot(self, self.tg, get_file=SimpleNamespace(file_path="photos/a.jpg"), download_file=b"DATA")
        self.to_bale = []
        bridge.service.register_sink(TG, self.tg.send_bridge, lambda: "tg_bot")
        bridge.service.register_sink(BALE, lambda chat, item: self.to_bale.append(item), lambda: "bale_bot")
        code = bridge.service.create_code(TG, ADMIN)
        bridge.service.redeem(BALE, 60, code)
        bridge_commands.set_mode(TG, ADMIN, sessions.get(TG, ADMIN), True)
        for patcher in (
            mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [ADMIN]),
            mock.patch.object(config, "BRIDGE_DAILY_FILES", 2),
            mock.patch.object(config, "ADMIN_WARN_FILES", 3),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def photo(self, user):
        self.tg.on_photo(tg_message(
            chat=user, user=user, text=None, caption="", content_type="photo", photo=[SimpleNamespace(file_id="P1", file_size=4)],
        ))

    def test_an_admin_sends_past_the_daily_quota_and_is_told_once(self):
        for _ in range(6):
            self.photo(ADMIN)
        self.assertEqual(len(self.to_bale), 6)
        texts = self.rec.texts("reply_to")
        self.assertEqual(len([t for t in texts if "مصرف بالا" in t]), 1)
        self.assertEqual([t for t in texts if "❌" in t], [])
