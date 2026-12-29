"""The admin panel, /id and the ban list as the two adapters apply them.

``SharedScenarios`` is written once against a small driver interface and run on Telegram and on Bale, so "both platforms
behave identically" is checked rather than assumed. Providers and downloads are mocked at the boundary;
``provider_calls`` lists every request that would have reached an AI provider or a free API.
"""
from types import SimpleNamespace
from unittest import mock

import config
from bot import bale_handler as bh
from bot import telegram_handler as th
from core import admin, bans, ratelimit, stats
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM, sessions
from tests.helpers import BaseTestCase, isolate_admin_state, patch_bot, tg_call, tg_message

ADMIN_ID = 9001
OTHER_PLATFORM_ADMIN_ID = 9002
USER = 111
ADMIN_COMMANDS = (
    "/admin", "/admin stats", "/admin keys", "/admin keys test", "/admin keys reset", "/admin users", "/admin user tg 111",
    "/admin settings", "/admin search off", "/admin search clear", "/admin limit 1", "/admin reset", "/admin unlimit tg 111",
    "/admin ban tg 111", "/admin unban tg 111", "/admin bans", "/admin errors", "/admin nonsense",
)


# ---------------------------------------------------------------- platform drivers
class TelegramDriver:
    """Feeds one user action to ``TelegramApp`` (handlers are called directly, like the other Telegram tests)."""

    platform = PLATFORM_TELEGRAM

    def build_app(self):
        self.app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        self.rec = patch_bot(
            self, self.app,
            get_file=SimpleNamespace(file_path="docs/file_1.pdf"), download_file=b"%PDF-1.4 content",
        )
        self.patch_provider(th, "run_chat", "chat", "answer")
        self.patch_provider(th, "transcribe_audio", "stt", "سلام")
        self.patch_provider(th, "run_tool", "tool", "tool answer")
        self.patch_probe_targets = {"allow_list": (th, "is_authorized"), "rate_limit": (th, "check_rate_limit")}

    def deliver(self, user, body, chat_type="private", chat=None):
        """Route like the command registration in ``TelegramApp._register_handlers`` does."""
        message = tg_message(chat=chat or user, user=user, text=body, chat_type=chat_type)
        cmd, _ = th.split_command(body)
        if cmd == "admin":
            self.app.on_admin(message)
        elif cmd == "id":
            self.app.on_id(message)
        elif cmd == "start":
            self.app.on_start(message)
        elif cmd in th.SETTING_ACTIONS:
            self.app._make_setting_handler(cmd)(message)
        elif cmd in th.TOOLS:
            self.app.on_tool(message)
        else:
            self.app.on_text(message)

    def voice(self, user):
        voice = SimpleNamespace(duration=5, file_id="V1")
        self.app.on_voice(tg_message(chat=user, user=user, text=None, audio=None, voice=voice))

    def photo(self, user):
        self.app.on_photo(tg_message(chat=user, user=user, text=None, caption="", photo=[SimpleNamespace(file_id="P1")]))

    def pdf(self, user):
        doc = SimpleNamespace(file_name="a.pdf", mime_type="application/pdf", file_size=100, file_id="D1")
        self.app.on_document(tg_message(chat=user, user=user, text=None, caption="", document=doc))

    def sent_texts(self):
        return self.rec.texts("reply_to") + self.rec.texts("send_message")


class BaleDriver:
    """Feeds one user action to ``BaleApp.handle_message``."""

    platform = PLATFORM_BALE

    def _record_send(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return True

    def build_app(self):
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.sent = []
        self.start_patch(mock.patch.object(self.app, "send", self._record_send))
        self.start_patch(mock.patch.object(self.app, "download", lambda file_id: (b"%PDF-1.4 content", "docs/file_1.pdf")))
        self.patch_provider(bh, "run_chat", "chat", "answer")
        self.patch_provider(bh, "transcribe_audio", "stt", "سلام")
        self.patch_provider(bh, "run_tool", "tool", "tool answer")
        self.patch_probe_targets = {"allow_list": (bh, "is_authorized_bale"), "rate_limit": (bh, "check_rate_limit")}

    @staticmethod
    def message(user, chat=None, chat_type="private", **fields):
        return {"chat": {"id": chat or user, "type": chat_type}, "from": {"id": user}, **fields}

    def deliver(self, user, body, chat_type="private", chat=None):
        self.app.handle_message(self.message(user, chat, chat_type, text=body))

    def voice(self, user):
        self.app.handle_message(self.message(user, voice={"file_id": "V1", "duration": 5000}))

    def photo(self, user):
        self.app.handle_message(self.message(user, photo=[{"file_id": "P1", "width": 10, "height": 10}]))

    def pdf(self, user):
        doc = {"file_id": "D1", "file_name": "a.pdf", "mime_type": "application/pdf", "file_size": 100}
        self.app.handle_message(self.message(user, document=doc))

    def sent_texts(self):
        return [text for _, text in self.sent]


# ---------------------------------------------------------------- fixture and shared scenarios
class AdminFixture:
    """Mocked providers, an isolated admin state on a fake clock, and helpers. Needs a driver mixed in."""

    admin_id = ADMIN_ID
    other_admin_id = OTHER_PLATFORM_ADMIN_ID

    def setUp(self):
        super().setUp()
        self.provider_calls = []
        telegram_admins = [ADMIN_ID] if self.platform == PLATFORM_TELEGRAM else [OTHER_PLATFORM_ADMIN_ID]
        bale_admins = [ADMIN_ID] if self.platform == PLATFORM_BALE else [OTHER_PLATFORM_ADMIN_ID]
        self.clock = isolate_admin_state(self, telegram_admins=telegram_admins, bale_admins=bale_admins)
        self.build_app()

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def recording(self, name, result):
        def function(*args, **kwargs):
            self.provider_calls.append(name)
            return result
        return function

    def patch_provider(self, module, attribute, name, result):
        self.start_patch(mock.patch.object(module, attribute, self.recording(name, result)))

    def limit(self, maximum):
        self.start_patch(mock.patch.object(config, "RATE_LIMIT_MAX", maximum))

    def allow_only(self, *users):
        self.start_patch(mock.patch.object(config, "ALLOWED_USERS", list(users)))

    def probe_order(self):
        """Record the order in which allow-list, ban list and rate limiter are consulted for one message."""
        order = []
        for label, (module, name) in self.patch_probe_targets.items():
            original = getattr(module, name)

            def wrapper(*args, _label=label, _original=original, **kwargs):
                order.append(_label)
                return _original(*args, **kwargs)

            self.start_patch(mock.patch.object(module, name, wrapper))
        original_ban = bans.is_banned

        def ban_wrapper(*args, **kwargs):
            order.append("ban_list")
            return original_ban(*args, **kwargs)

        self.start_patch(mock.patch.object(bans, "is_banned", ban_wrapper))
        return order

    def text(self, user, body="hello"):
        self.deliver(user, body)

    def assert_silent(self):
        self.assertEqual(self.sent_texts(), [])
        self.assertEqual(self.provider_calls, [])


class SharedScenarios(AdminFixture):
    """Behaviour that must be identical on every platform."""

    # ------------------------------------------------------------ who gets the panel
    def test_an_admin_in_a_private_chat_gets_the_overview(self):
        self.deliver(self.admin_id, "/admin")
        (reply,) = self.sent_texts()
        self.assertIn("پنل مدیریت ربات", reply)
        self.assertEqual(self.provider_calls, [])

    def test_the_command_may_carry_the_bot_name(self):
        self.deliver(self.admin_id, "/admin@SomeBot stats")
        self.assertIn("آمار از آخرین راه‌اندازی", self.sent_texts()[0])

    def test_a_non_admin_gets_nothing_for_every_command_and_nothing_reaches_the_ai(self):
        for command in ADMIN_COMMANDS:
            self.deliver(USER, command)
        self.assert_silent()

    def test_a_non_admin_is_not_counted_as_a_user_request(self):
        self.limit(1)
        for command in ADMIN_COMMANDS:
            self.deliver(USER, command)
        counters = stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (0, 0))
        self.assertEqual(len(ratelimit.limiter), 0)
        self.assertIsNone(stats.user_usage(self.platform, USER))
        self.assertFalse(bans.is_banned(self.platform, USER))
        self.text(USER)  # the rate-limit budget is still whole: the ignored commands used none of it
        self.assertEqual(self.provider_calls, ["chat"])

    def test_a_non_admin_outside_the_allow_list_is_ignored_silently_too(self):
        self.allow_only(777)  # neither USER nor the admin may chat
        for command in ADMIN_COMMANDS:
            self.deliver(USER, command)
        self.assert_silent()  # in particular, Bale does not answer with its "unauthorized" notice

    def test_the_other_platforms_admin_id_does_nothing_here(self):
        self.deliver(self.other_admin_id, "/admin stats")
        self.assert_silent()

    def test_the_panel_is_off_when_no_admin_is_configured(self):
        with mock.patch.object(config, "ADMIN_TELEGRAM_IDS", []), mock.patch.object(config, "ADMIN_BALE_IDS", []):
            for user in (self.admin_id, self.other_admin_id, USER):
                self.deliver(user, "/admin stats")
        self.assert_silent()

    def test_only_private_chats_are_served(self):
        for chat_type in ("group", "supergroup", "channel"):
            self.deliver(self.admin_id, "/admin stats", chat_type=chat_type, chat=-5000)
            self.deliver(USER, "/admin stats", chat_type=chat_type, chat=-5000)
        self.assert_silent()

    def test_an_admin_does_not_need_to_be_on_the_allow_list(self):
        self.allow_only(USER)
        self.deliver(self.admin_id, "/admin stats")
        self.assertEqual(len(self.sent_texts()), 1)

    def test_an_admin_command_is_never_forwarded_to_the_ai(self):
        for command in ADMIN_COMMANDS:
            self.deliver(self.admin_id, command)
        self.assertEqual(self.provider_calls, [])

    def test_admin_commands_are_not_counted_as_requests_of_the_admin(self):
        self.deliver(self.admin_id, "/admin stats")
        self.deliver(self.admin_id, "/admin users")
        self.assertEqual(stats.snapshot().counters["ai_requests"], 0)
        self.assertIsNone(stats.user_usage(self.platform, self.admin_id))

    def test_a_lookalike_command_is_an_ordinary_message(self):
        self.deliver(USER, "/administrator now")
        self.assertEqual(self.provider_calls, ["chat"])

    # ------------------------------------------------------------ exemptions
    def test_admin_commands_are_exempt_from_the_rate_limiter(self):
        self.limit(1)
        self.text(self.admin_id)  # the admin's own chat uses up their one request...
        for _ in range(6):
            self.deliver(self.admin_id, "/admin stats")
        panels = [text for text in self.sent_texts() if "آمار از آخرین راه‌اندازی" in text]
        self.assertEqual(len(panels), 6)  # ...yet every admin command is answered
        self.assertEqual(stats.snapshot().counters["rate_limit_blocks"], 0)

    def test_admin_commands_are_exempt_from_the_ban_list(self):
        bans.ban(self.platform, self.admin_id, 60)
        self.deliver(self.admin_id, "/admin bans")
        self.assertEqual(len(self.sent_texts()), 1)
        self.text(self.admin_id)  # but the admin's ordinary chat is dropped like anybody's
        self.assertEqual(self.provider_calls, [])

    # ------------------------------------------------------------ the ban list
    def test_a_banned_user_is_dropped_silently_whatever_they_send(self):
        bans.ban(self.platform, USER, 30)
        self.text(USER)
        self.deliver(USER, "/debug x = 1")
        self.deliver(USER, "/start")
        self.deliver(USER, "/memory_on")
        self.voice(USER)
        self.photo(USER)
        self.pdf(USER)
        self.assert_silent()
        self.assertFalse(sessions.get(self.platform, USER).memory_on)

    def test_a_banned_user_is_dropped_before_the_rate_limiter_sees_them(self):
        self.limit(1)
        bans.ban(self.platform, USER, 30)
        for _ in range(5):
            self.text(USER)
        counters = stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (0, 0))
        self.assertEqual(len(ratelimit.limiter), 0)
        self.assertIsNone(stats.user_usage(self.platform, USER))  # not even noted as active

    def test_the_ban_comes_right_after_the_allow_list_and_before_the_rate_limiter(self):
        order = self.probe_order()
        self.limit(5)
        self.text(USER)
        self.assertEqual(order, ["allow_list", "ban_list", "rate_limit"])

    def test_a_banned_user_never_gets_as_far_as_the_rate_limiter(self):
        order = self.probe_order()
        bans.ban(self.platform, USER, 30)
        self.text(USER)
        self.assertEqual(order, ["allow_list", "ban_list"])

    def test_a_ban_applies_to_one_user_and_one_platform_only(self):
        bans.ban(self.platform, USER, 30)
        bans.ban("other", 222, 30)
        self.text(222)
        self.assertEqual(self.provider_calls, ["chat"])

    def test_a_ban_ends_by_itself(self):
        bans.ban(self.platform, USER, 2)
        self.text(USER)
        self.clock.advance(121)
        self.text(USER)
        self.assertEqual(self.provider_calls, ["chat"])

    def test_the_whole_flow_from_the_admins_point_of_view(self):
        self.deliver(self.admin_id, f"/admin ban {self.platform} {USER} 10")
        self.assertIn("مسدود شد", self.sent_texts()[-1])
        self.text(USER)
        self.assertEqual(self.provider_calls, [])
        self.deliver(self.admin_id, f"/admin unban {self.platform} {USER}")
        self.assertIn("برداشته شد", self.sent_texts()[-1])
        self.text(USER)
        self.assertEqual(self.provider_calls, ["chat"])

    def test_a_limit_set_by_the_admin_applies_to_the_next_message(self):
        self.limit(0)
        self.deliver(self.admin_id, "/admin limit 1 60")
        self.text(USER)
        self.text(USER)
        self.assertEqual(self.provider_calls, ["chat"])
        self.deliver(self.admin_id, f"/admin unlimit {self.platform} {USER}")
        self.text(USER)
        self.assertEqual(self.provider_calls, ["chat", "chat"])

    # ------------------------------------------------------------ hooks
    def test_ordinary_messages_feed_the_panel_numbers(self):
        self.limit(2)
        for _ in range(3):
            self.text(USER)
        self.deliver(self.admin_id, "/admin user " + f"{self.platform} {USER}")
        reply = self.sent_texts()[-1]
        self.assertIn("درخواست‌ها: 2 (در بازه‌ی فعلی: 2 از 2)", reply)
        self.assertIn("مسدودی‌های سقف نرخ: 1", reply)
        snap = stats.snapshot()
        self.assertEqual((snap.users, snap.chats), ({self.platform: 1}, {self.platform: 1}))

    # ------------------------------------------------------------ /id
    def test_id_replies_with_the_senders_numeric_id_and_nothing_else(self):
        self.deliver(USER, "/id")
        self.assertEqual(self.sent_texts(), [str(USER)])
        self.assertEqual(self.provider_calls, [])

    def test_id_works_for_users_outside_the_allow_list(self):
        self.allow_only(777)
        self.deliver(USER, "/id")
        self.assertEqual(self.sent_texts(), [str(USER)])

    def test_id_is_not_rate_limited_and_not_counted(self):
        self.limit(1)
        for _ in range(8):
            self.deliver(USER, "/id")
        self.assertEqual(self.sent_texts(), [str(USER)] * 8)
        counters = stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (0, 0))
        self.assertEqual(len(ratelimit.limiter), 0)
        self.assertIsNone(stats.user_usage(self.platform, USER))

    def test_id_still_works_when_the_user_is_rate_limited(self):
        self.limit(1)
        self.text(USER)
        self.text(USER)  # blocked
        self.deliver(USER, "/id")
        self.assertEqual(self.sent_texts()[-1], str(USER))

    def test_id_answers_the_senders_id_not_the_chats_id_in_a_group(self):
        self.deliver(USER, "/id", chat_type="group", chat=-4242)
        self.assertEqual(self.sent_texts(), [str(USER)])

    def test_id_is_for_everybody_including_admins_and_banned_users(self):
        bans.ban(self.platform, USER, 30)
        self.deliver(USER, "/id")
        self.deliver(self.admin_id, "/id")
        self.assertEqual(self.sent_texts(), [str(USER), str(self.admin_id)])


class TelegramAdminTests(SharedScenarios, TelegramDriver, BaseTestCase):
    def test_replies_are_escaped_like_other_replies(self):
        self.deliver(self.admin_id, "/admin user")
        (reply,) = self.sent_texts()
        self.assertIn("&lt;tg|bale&gt;", reply)
        self.assertNotIn("<tg|bale>", reply)

    def test_replies_go_out_as_html_replies_to_the_message(self):
        self.deliver(self.admin_id, "/admin stats")
        (call,) = self.rec.of("reply_to")
        self.assertEqual(call[2].get("parse_mode"), "HTML")

    def test_the_handlers_are_registered_before_the_catch_all_and_match_the_two_commands(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        by_command = {}
        for position, handler in enumerate(handlers):
            for command in handler["filters"].get("commands") or []:
                by_command.setdefault(command, (position, handler["function"]))
        self.assertEqual(by_command["admin"][1], self.app.on_admin)
        self.assertEqual(by_command["id"][1], self.app.on_id)
        self.assertLess(by_command["admin"][0], len(handlers) - 1)
        self.assertEqual(handlers[-1]["function"], self.app.on_text)

    def test_admin_and_id_are_not_in_the_public_help_or_the_welcome_text(self):
        from core.session import Session
        self.assertNotIn("admin", th.messages.TG_HELP_TEXT.lower())
        self.assertNotIn("admin", th.welcome_text(Session()).lower())
        self.assertIn("/id", th.messages.TG_HELP_TEXT)  # /id is public, so it is listed

    def test_a_banned_users_button_presses_are_dropped_silently(self):
        bans.ban(self.platform, USER, 30)
        session = sessions.get(self.platform, USER)
        self.app.on_panel_callback(tg_call("cmd:memory_on", chat=USER, user=USER))
        self.app.on_quiz_callback(tg_call("quiz:A", chat=USER, user=USER))
        self.assertFalse(session.memory_on)
        self.assertEqual(self.provider_calls, [])
        self.assertEqual(self.rec.of("edit_message_text"), [])

    def test_a_user_who_is_not_banned_can_still_press_buttons(self):
        session = sessions.get(self.platform, USER)
        self.app.on_panel_callback(tg_call("cmd:memory_on", chat=USER, user=USER))
        self.assertTrue(session.memory_on)

    def test_a_missing_sender_is_ignored(self):
        message = tg_message(text="/admin")
        message.from_user = None
        self.app.on_admin(message)
        self.app.on_id(message)
        self.assertEqual(self.sent_texts(), [])

    def test_a_send_failure_is_recorded_in_the_error_log(self):
        from tests.helpers import make_api_error
        self.start_patch(mock.patch.object(self.app.bot, "reply_to", side_effect=make_api_error("Forbidden: bot was blocked")))
        self.start_patch(mock.patch.object(self.app.bot, "send_message", side_effect=make_api_error("Forbidden: bot was blocked")))
        self.deliver(self.admin_id, "/admin stats")
        self.assertTrue(any(entry.component == "telegram-send" for entry in stats.recent_errors(10)))


class BaleAdminTests(SharedScenarios, BaleDriver, BaseTestCase):
    def test_replies_are_plain_text_messages_to_the_private_chat(self):
        self.deliver(self.admin_id, "/admin user")
        ((chat_id, text),) = self.sent
        self.assertEqual(chat_id, self.admin_id)
        self.assertIn("<tg|bale>", text)  # Bale has no markup: nothing to escape

    def test_the_admin_check_uses_the_sender_not_the_chat(self):
        # A message in a private chat whose chat id equals an admin id but whose sender is somebody else.
        self.app.handle_message({"chat": {"id": self.admin_id, "type": "private"}, "from": {"id": USER}, "text": "/admin"})
        self.assert_silent()

    def test_a_missing_chat_type_is_not_private(self):
        self.app.handle_message({"chat": {"id": self.admin_id}, "from": {"id": self.admin_id}, "text": "/admin"})
        self.assert_silent()

    def test_the_unauthorized_notice_is_still_sent_for_ordinary_messages(self):
        self.allow_only(777)
        self.text(USER)
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("دسترسی غیرمجاز", self.sent_texts()[0])

    def test_a_banned_user_outside_the_allow_list_still_gets_the_allow_list_notice(self):
        # The ban applies right after the allow-list: it does not hide the notice that tells the user their id.
        self.allow_only(777)
        bans.ban(self.platform, USER, 30)
        self.text(USER)
        self.assertIn("دسترسی غیرمجاز", self.sent_texts()[0])

    def test_a_send_failure_is_recorded_in_the_error_log(self):
        real_app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.start_patch(mock.patch.object(bh.requests, "post", side_effect=ConnectionError("down")))
        real_app.send(1, "x")
        self.assertTrue(any(entry.component == "bale-send" for entry in stats.recent_errors(10)))

    def test_a_handler_crash_in_the_polling_loop_is_recorded(self):
        self.start_patch(mock.patch.object(bh.requests, "get", return_value=SimpleNamespace(
            status_code=200, json=lambda: {"result": [{"update_id": 1, "message": {"chat": {"id": 1}, "text": "x"}}]})))
        self.start_patch(mock.patch.object(self.app, "handle_message", side_effect=RuntimeError("boom")))
        self.app.poll_once()
        self.assertTrue(any(entry.component == "bale" and "boom" in entry.message for entry in stats.recent_errors(10)))


class WiringTests(BaseTestCase):
    def test_both_adapters_use_the_one_shared_admin_module(self):
        self.assertIs(th.admin, admin)
        self.assertIs(bh.admin, admin)

    def test_the_admin_ids_come_from_the_two_environment_variables(self):
        import importlib
        import os
        env = {"ADMIN_TELEGRAM_IDS": "11, 22,x,33", "ADMIN_BALE_IDS": "44"}
        try:
            with mock.patch.dict(os.environ, env):
                importlib.reload(config)
                self.assertEqual((config.ADMIN_TELEGRAM_IDS, config.ADMIN_BALE_IDS), ([11, 22, 33], [44]))
            with mock.patch.dict(os.environ, {"ADMIN_TELEGRAM_IDS": "", "ADMIN_BALE_IDS": ""}):
                importlib.reload(config)
                self.assertEqual((config.ADMIN_TELEGRAM_IDS, config.ADMIN_BALE_IDS), ([], []))
        finally:
            importlib.reload(config)


class StartupLogTests(BaseTestCase):
    """``main.main()`` says whether the panel is on, with counts only: an admin id is never written to the log."""

    def setUp(self):
        super().setUp()
        for target in ("main.setup_logging", "services.health_server.start_in_background", "bot.telegram_handler.TelegramApp",
                       "bot.bale_handler.BaleApp", "threading.Thread"):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self):
        import main
        with self.assertLogs("gateway", "INFO") as logs:
            main.main()
        return "\n".join(logs.output)

    def test_enabled_panel_logs_how_many_admins_but_never_their_ids(self):
        with mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [123456789, 987654321]), \
                mock.patch.object(config, "ADMIN_BALE_IDS", [555000111]):
            output = self.run_main()
        self.assertIn("Admin panel enabled: telegram admins=2 bale admins=1", output)
        for secret in ("123456789", "987654321", "555000111"):
            self.assertNotIn(secret, output)

    def test_disabled_panel_is_logged_as_disabled(self):
        with mock.patch.object(config, "ADMIN_TELEGRAM_IDS", []), mock.patch.object(config, "ADMIN_BALE_IDS", []):
            self.assertIn("Admin panel disabled", self.run_main())
