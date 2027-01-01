"""The admin panel's shared command layer (core/admin.py): access, every command, bad input, formatting, secrecy."""
import re
import unicodedata
from types import SimpleNamespace
from unittest import mock

import config
from core import admin, bans, ratelimit, stats
from core.bans import BanList
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM, sessions
from services import clients, key_check, search_planner, web_service
from services.key_pool import AUTH_FAILED, RATE_LIMITED, KeyPool
from tests.helpers import REAL_KEY_REQUESTS, BaseTestCase, FakeHttpError, isolate_admin_state, raise_error, raise_http

TG, BALE = PLATFORM_TELEGRAM, PLATFORM_BALE
ADMIN_TG, ADMIN_BALE = 5001, 7001
GROQ_KEYS = ["Zq7!X9wV-GROQ-ALPHA-4821", "Kp3#T8mR-GROQ-BRAVO-9037", "Hd5$N2cL-GROQ-CHARLIE-6654"]
GEMINI_KEYS = ["Vb6%P1yS-GEMINI-DELTA-7312", "Wn4&F0jQ-GEMINI-ECHO-5589"]
TAVILY_KEYS = ["Rt8*G3eU-TAVILY-FOXTROT-2406"]
ALL_KEYS = GROQ_KEYS + GEMINI_KEYS + TAVILY_KEYS
TEXT_SENTINEL = "MESSAGE-TEXT-SENTINEL-do-not-print"

# Every sub-command with arguments that are valid, so each one can be run against a populated panel.
VALID_COMMANDS = [
    "", "stats", "keys", "keys test", "keys test groq", "keys reset", "users", "users 3", "user tg 111", "user bale 222",
    "settings", "search on", "search off", "search clear", "limit 10", "limit 10 30", "long 2048", "long 2048 5", "reset",
    "unlimit tg 111", "ban tg 111",
    "ban bale 222 5", "unban tg 111", "bans", "errors", "errors 3",
]

# Bad input for every command: each must answer with that command's usage line and change nothing.
BAD_ARGUMENTS = {
    "stats": ["stats x"],
    "keys": ["keys x", "keys test nope", "keys test groq extra", "keys reset now", "keys test groq gemini"],
    "users": ["users 0", "users 26", "users abc", "users -1", "users 1 2", "users ٥", "users 1.5"],
    "user": ["user", "user tg", "user x 1", "user tg abc", "user tg 0", "user tg -5", "user tg 1 2", "user tg ٥"],
    "settings": ["settings x"],
    "search": ["search", "search maybe", "search on off", "search ON1"],
    "limit": ["limit", "limit abc", "limit -1", "limit 1001", "limit 5 0", "limit 5 86401", "limit 5 abc", "limit 1 2 3", "limit 1e3"],
    "long": ["long", "long abc", "long 255", "long 65537", "long -1", "long 1e3", "long ٥٠٠", "long 2048 0", "long 2048 101",
             "long 2048 abc", "long 2048 -1", "long 2048 1 2"],
    "reset": ["reset now"],
    "unlimit": ["unlimit", "unlimit tg", "unlimit x 1", "unlimit tg abc", "unlimit tg 0", "unlimit tg 1 2"],
    "ban": ["ban", "ban tg", "ban tg abc", "ban x 1", "ban tg 0", "ban tg 1 0", "ban tg 1 1441", "ban tg 1 abc", "ban tg 1 5 6",
            "ban tg 99999999999999999999999 5", "ban tg 1 -3"],
    "unban": ["unban", "unban tg", "unban tg abc", "unban x 1", "unban tg 1 2"],
    "bans": ["bans x"],
    "errors": ["errors 0", "errors 21", "errors abc", "errors 1 2", "errors -1"],
    "selfcheck": ["selfcheck x", "selfcheck full extra", "selfcheck FULL now"],
}


def first_strong_direction(line):
    """The Unicode bidi class (L, R or AL) of the first strong character: it decides the direction of the line."""
    for char in line:
        direction = unicodedata.bidirectional(char)
        if direction in ("L", "R", "AL"):
            return direction
    return None


# A line holding exactly one command in backticks: the only kind of line allowed to start with a Latin letter.
COMMAND_LINE = re.compile(r"^`/admin[^`\n]*`$")

class AdminPanelTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.clock = isolate_admin_state(self, telegram_admins=[ADMIN_TG], bale_admins=[ADMIN_BALE])
        self.install_pools()
        # As in production, the keys the pools hold are also the configured secrets that every redaction masks.
        patcher = mock.patch.multiple(
            config, GROQ_API_KEY=None, GEMINI_API_KEY=None, TAVILY_API_KEY=None,
            GROQ_API_KEYS=",".join(GROQ_KEYS), GEMINI_API_KEYS=",".join(GEMINI_KEYS), TAVILY_API_KEYS=",".join(TAVILY_KEYS),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, text, user=ADMIN_TG, platform=TG, chat_type="private"):
        return admin.handle(platform, user, chat_type, f"/admin {text}".strip())

    def install_pools(self, groq=GROQ_KEYS, gemini=GEMINI_KEYS, tavily=TAVILY_KEYS):
        self.pools = {
            "groq": KeyPool("groq", lambda: list(groq), clock=self.clock),
            "gemini": KeyPool("gemini", lambda: list(gemini), clock=self.clock),
            "tavily": KeyPool("tavily", lambda: list(tavily), clock=self.clock),
        }
        targets = ((clients, "groq_pool", "groq"), (clients, "gemini_pool", "gemini"), (web_service, "tavily_pool", "tavily"))
        for module, name, provider in targets:
            patcher = mock.patch.object(module, name, self.pools[provider])
            patcher.start()
            self.addCleanup(patcher.stop)

    def install_key_requests(self, **by_provider):
        """Replace the real tiny requests: ``provider -> fn(key)``; no network, no SDK."""
        replacements = {provider: (fn, None) for provider, fn in by_provider.items()}
        patcher = mock.patch.dict(key_check.REQUESTS, replacements)
        patcher.start()
        self.addCleanup(patcher.stop)

    def populate(self):
        """Give every part of the panel something to show."""
        for user, requests in ((111, 4), (112, 2)):
            stats.touch(TG, user, chat_id=user)
            for _ in range(requests):
                stats.record_request(TG, user, True)
        stats.record_request(TG, 111, False)
        stats.touch(BALE, 222, chat_id=222)
        stats.record_request(BALE, 222, True)
        stats.count("searches", 3)
        stats.count("cache_hits", 2)
        stats.count("decision_obvious", 5)
        stats.count("decision_planner", 4)
        stats.count("decision_keywords", 1)
        stats.count("planner_fallbacks", 1)
        stats.record_error("pipeline", RuntimeError("Groq (APIError) | Gemini (timeout)"))
        stats.record_failover("groq→gemini", TimeoutError("slow"))
        bans.ban(TG, 333, 10)
        session = sessions.get(TG, 111)
        session.history.append({"role": "user", "content": TEXT_SENTINEL})
        session.exam_mode = True
        self.pools["groq"].call(lambda key: raise_http(429) if key == GROQ_KEYS[0] else "ok")

    def assert_rtl_friendly(self, text):
        """Every line starts right-to-left, except a line that is nothing but one command in backticks (by design)."""
        for line in text.splitlines():
            if line.strip() and not COMMAND_LINE.match(line):
                self.assertIn(first_strong_direction(line), ("R", "AL"), f"line would start left-to-right: {line!r}")

    def assert_no_key_material(self, text):
        for key in ALL_KEYS:
            for start in range(len(key) - 4):
                self.assertNotIn(key[start:start + 5], text)


# ---------------------------------------------------------------- access
class AccessTests(AdminPanelTestCase):
    def test_an_admin_of_each_platform_gets_the_panel_in_a_private_chat(self):
        self.assertIsNotNone(admin.handle(TG, ADMIN_TG, "private", "/admin"))
        self.assertIsNotNone(admin.handle(BALE, ADMIN_BALE, "private", "/admin"))

    def test_everybody_else_gets_no_reply_for_every_command(self):
        for platform in (TG, BALE):
            for command in VALID_COMMANDS:
                with self.subTest(platform=platform, command=command):
                    self.assertIsNone(admin.handle(platform, 424242, "private", f"/admin {command}".strip()))

    def test_the_two_platforms_have_separate_id_spaces(self):
        self.assertIsNone(admin.handle(BALE, ADMIN_TG, "private", "/admin"))
        self.assertIsNone(admin.handle(TG, ADMIN_BALE, "private", "/admin"))

    def test_the_panel_is_disabled_when_both_lists_are_empty(self):
        with mock.patch.object(config, "ADMIN_TELEGRAM_IDS", []), mock.patch.object(config, "ADMIN_BALE_IDS", []):
            for platform in (TG, BALE):
                for user in (ADMIN_TG, ADMIN_BALE, 0, 1):
                    self.assertIsNone(admin.handle(platform, user, "private", "/admin stats"))

    def test_one_platform_list_can_be_empty_while_the_other_works(self):
        with mock.patch.object(config, "ADMIN_BALE_IDS", []):
            self.assertIsNone(admin.handle(BALE, ADMIN_BALE, "private", "/admin"))
            self.assertIsNotNone(admin.handle(TG, ADMIN_TG, "private", "/admin"))

    def test_only_private_chats_are_served(self):
        for chat_type in ("group", "supergroup", "channel", "", None, "PRIVATE", "sender"):
            with self.subTest(chat_type=chat_type):
                self.assertIsNone(admin.handle(TG, ADMIN_TG, chat_type, "/admin stats"))
                self.assertIsNone(admin.handle(BALE, ADMIN_BALE, chat_type, "/admin stats"))

    def test_text_that_is_not_the_admin_command_is_ignored(self):
        for text in ("/administrator", "/admins", "admin", "admin stats", "//admin", "/ admin", "hello /admin", "", None, 5, "/stats", "/id"):
            with self.subTest(text=text):
                self.assertIsNone(admin.handle(TG, ADMIN_TG, "private", text))

    def test_the_command_may_carry_a_bot_name_and_any_case(self):
        self.assertIn("آمار از آخرین راه‌اندازی", admin.handle(TG, ADMIN_TG, "private", "/admin@SomeBot stats"))
        self.assertIn("آمار از آخرین راه‌اندازی", admin.handle(TG, ADMIN_TG, "private", "/ADMIN STATS"))

    def test_odd_sender_ids_never_match(self):
        for user in (None, True, "5001", 5001.0, [5001], 0):
            with self.subTest(user=user):
                self.assertIsNone(admin.handle(TG, user, "private", "/admin"))

    def test_an_unknown_platform_never_matches(self):
        self.assertIsNone(admin.handle("web", ADMIN_TG, "private", "/admin"))

    def test_non_admins_leave_no_trace(self):
        with self.assertNoLogs("core.admin", level="DEBUG"):
            self.assertIsNone(admin.handle(TG, 424242, "private", "/admin ban tg 1"))
            self.assertIsNone(admin.handle(TG, ADMIN_TG, "group", "/admin stats"))
        self.assertEqual(sum(stats.snapshot().counters.values()), 0)
        self.assertEqual(stats.snapshot().users, {})
        self.assertFalse(bans.is_banned(TG, 1))
        self.assertEqual(len(ratelimit.limiter), 0)

    def test_the_command_is_not_in_any_public_text(self):
        from bot import messages
        from bot.bale_handler import welcome_text as bale_welcome
        from bot.telegram_handler import welcome_text as tg_welcome
        from core.session import Session
        for text in (messages.TG_HELP_TEXT, tg_welcome(Session()), bale_welcome(Session())):
            self.assertNotIn("admin", text.lower())


# ---------------------------------------------------------------- formatting and secrecy, across every command
class FormattingAndSecrecyTests(AdminPanelTestCase):
    def every_reply(self):
        self.populate()
        self.install_key_requests(groq=lambda key: "ok", gemini=lambda key: "ok", tavily=lambda key: "ok")
        replies = [self.ask(command) for command in VALID_COMMANDS]
        for commands in BAD_ARGUMENTS.values():
            replies += [self.ask(command) for command in commands]
        replies.append(self.ask("nonsense"))
        return replies

    def test_every_reply_is_a_string_and_only_command_lines_start_with_a_latin_word(self):
        for reply in self.every_reply():
            self.assertIsInstance(reply, str)
            self.assertTrue(reply.strip())
            self.assert_rtl_friendly(reply)

    def test_replies_are_plain_text_with_commands_alone_on_a_line_in_backticks(self):
        for reply in self.every_reply():
            for marker in ("**", "__", "<b>", "<i>", "<code>", "</", "&lt;", "&amp;"):
                self.assertNotIn(marker, reply)
            for line in reply.splitlines():
                if "`" in line:
                    self.assertRegex(line, COMMAND_LINE, f"a backtick outside a lone command line: {line!r}")
                if line.startswith("/"):
                    self.fail(f"a command must be wrapped in backticks on its own line: {line!r}")

    def test_replies_stay_within_one_message_even_for_the_largest_listings(self):
        for number in range(30):
            stats.record_error("pipeline", "x" * 200)
            stats.touch(TG, 9000 + number)
        for command in ("errors 20", "users 25", "", "keys", "settings"):
            self.assertLess(len(self.ask(command)), config.TG_CHUNK_SIZE)

    def test_no_message_text_key_or_token_in_any_reply(self):
        with mock.patch.multiple(config, TELEGRAM_BOT_TOKEN="123:TGTOKEN-sentinel", BALE_BOT_TOKEN="456:BALETOKEN-sentinel"):
            stats.record_error("telegram-send", RuntimeError(f"failed {config.TELEGRAM_BOT_TOKEN} {GROQ_KEYS[0]} {TAVILY_KEYS[0]}"))
            for reply in self.every_reply():
                self.assertNotIn(TEXT_SENTINEL, reply)
                self.assert_no_key_material(reply)
                self.assertNotIn("TGTOKEN", reply)
                self.assertNotIn("BALETOKEN", reply)

    def test_every_action_is_logged_with_admin_id_action_and_arguments(self):
        with self.assertLogs("core.admin", level="INFO") as logs:
            self.ask("ban tg 111 15")
            self.ask("limit 10 30")
            self.ask("stats")
            self.ask("")
            self.ask("bogus 1 2")
        text = "\n".join(logs.output) + "\n"
        for expected in (f"admin={ADMIN_TG} action=ban args=tg 111 15", "action=limit args=10 30", "action=stats args=\n",
                         "action=overview args=\n", "action=unknown args=bogus 1 2"):
            self.assertIn(expected, text)
        self.assertEqual(len(logs.records), 5)

    def test_bad_input_is_logged_too(self):
        with self.assertLogs("core.admin", level="INFO") as logs:
            self.ask("ban tg abc")
        self.assertIn("action=ban args=tg abc", logs.output[0])

    def test_secrets_pasted_into_arguments_are_not_logged(self):
        with self.assertLogs("core.admin", level="INFO") as logs:
            self.ask(f"ban tg {GROQ_KEYS[0]}")
            self.ask(f"bogus {GEMINI_KEYS[1]}")
        for key in (GROQ_KEYS[0], GEMINI_KEYS[1]):
            self.assertNotIn(key, "\n".join(logs.output))
            self.assertNotIn(key[3:12], "\n".join(logs.output))

    def test_a_crashing_command_gives_a_generic_reply_and_is_recorded(self):
        def boom(args):
            raise RuntimeError(f"internal {GROQ_KEYS[0]}")

        with mock.patch.dict(admin.COMMANDS, {"stats": boom}):
            reply = self.ask("stats")
        self.assertEqual(reply, admin.GENERIC_FAILURE)
        self.assertEqual(stats.recent_errors(1)[0].component, "admin")
        self.assertNotIn(GROQ_KEYS[0], stats.recent_errors(1)[0].message)

    def test_admin_commands_do_not_touch_the_counters_the_panel_reports(self):
        self.populate()
        before = stats.snapshot().counters["ai_requests"], stats.snapshot().counters["rate_limit_blocks"]
        for command in ("", "stats", "users", "settings", "bans", "errors"):
            self.ask(command)
        after = stats.snapshot().counters["ai_requests"], stats.snapshot().counters["rate_limit_blocks"]
        self.assertEqual(before, after)
        self.assertIsNone(stats.user_usage(TG, ADMIN_TG))


# ---------------------------------------------------------------- bad input
class BadArgumentTests(AdminPanelTestCase):
    def test_every_command_answers_bad_input_with_its_own_usage_line_and_changes_nothing(self):
        for name, commands in BAD_ARGUMENTS.items():
            for command in commands:
                with self.subTest(command=command):
                    reply = self.ask(command)
                    self.assertTrue(reply.startswith(f"طرز استفاده:\n`/admin {name}"), reply)
                    self.assertLessEqual(len(reply.splitlines()), 5)  # short
        self.assertEqual(len(bans.bans), 0)
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS, config.SEARCH_PLANNER_ENABLED), (20, 60.0, True))

    def test_every_command_has_a_usage_line(self):
        self.assertEqual(set(BAD_ARGUMENTS), set(admin.USAGE))

    def test_the_target_parser_accepts_only_a_platform_and_a_plain_positive_number(self):
        self.assertEqual(admin._target(["tg", "123"]), ("tg", 123))
        self.assertEqual(admin._target(["BALE", "7"]), ("bale", 7))
        bad = ([], ["tg"], ["web", "1"], ["tg", "0"], ["tg", "-1"], ["tg", "1.5"], ["tg", "۱۲۳"], ["tg", "²"], ["tg", "9" * 19], ["tg", ""])
        for args in bad:
            with self.subTest(args=args):
                self.assertIsNone(admin._target(args))

    def test_numbers_are_plain_ascii_digits_within_range(self):
        self.assertEqual(admin._int_in("25", 1, 25), 25)
        for token in ("26", "0", "-1", "١٢", "²", "1e2", "", " ", "9" * 40):
            with self.subTest(token=token):
                self.assertIsNone(admin._int_in(token, 1, 25))

    def test_unknown_subcommand(self):
        reply = self.ask("frobnicate now")
        self.assertEqual(reply, admin.UNKNOWN_COMMAND)

    def test_usage_lines_state_the_ranges(self):
        ranges = (("1 تا 25", "users"), ("1 تا 20", "errors"), ("1 تا 1440", "ban"), ("0 تا 1000", "limit"), ("1 تا 86400", "limit"))
        for fragment, name in ranges:
            self.assertIn(fragment, admin.USAGE[name])


# ---------------------------------------------------------------- overview, stats, settings
class OverviewAndStatsTests(AdminPanelTestCase):
    def test_overview_shows_uptime_platforms_headline_numbers_and_every_command(self):
        self.populate()
        bans.ban(TG, 334, 1440)  # the one from populate() ends long before the clock advance below
        self.clock.advance(3 * 3600 + 5 * 60)
        with mock.patch.multiple(config, TELEGRAM_BOT_TOKEN="x", BALE_BOT_TOKEN="y"):
            reply = self.ask("")
        self.assertIn("زمان فعالیت: 3 ساعت و 5 دقیقه", reply)
        self.assertIn("پلتفرم‌های در حال اجرا: تلگرام، بله", reply)
        self.assertIn("درخواست‌های هوش مصنوعی: 7", reply)
        self.assertIn("خطاهای ثبت‌شده: 1", reply)
        self.assertIn("مسدودی‌های فعال: 1", reply)
        for name in admin.USAGE:
            self.assertIn(f"/admin {name}", reply)
        self.assertIn("/admin errors [N]", reply)
        self.assertIn("فقط در حافظه‌ی همین فرایند", reply)

    def test_overview_names_only_the_platforms_that_run(self):
        with mock.patch.multiple(config, TELEGRAM_BOT_TOKEN="x", BALE_BOT_TOKEN=None):
            self.assertIn("پلتفرم‌های در حال اجرا: تلگرام\n", self.ask(""))
        with mock.patch.multiple(config, TELEGRAM_BOT_TOKEN=None, BALE_BOT_TOKEN=None):
            self.assertIn("پلتفرم‌های در حال اجرا: هیچ‌کدام", self.ask(""))

    def test_stats_reports_every_counter(self):
        self.populate()
        reply = self.ask("stats")
        for expected in (
            "گفت‌وگوهای فعال: تلگرام 2، بله 1", "کاربران فعال: تلگرام 2، بله 1", "درخواست‌های هوش مصنوعی: 7",
            "درخواست‌های ردشده به‌خاطر سقف نرخ: 1", "(failover): 1", "جستجوهای وب: 3", "حافظه‌ی نهان جستجو: 2",
            "قواعد ساده 5، مدل 4، کلیدواژه 1", "بازگشت برنامه‌ریز به کلیدواژه: 1", "خطاها: 1",
        ):
            self.assertIn(expected, reply)

    def test_stats_warns_when_the_tracking_cap_dropped_users(self):
        small = stats.Stats(clock=self.clock, wall=self.clock, max_users=2)
        with mock.patch.object(stats, "stats", small):
            for user in (1, 2, 3):
                stats.touch(TG, user)
            self.assertIn("حداقلی", self.ask("stats"))

    def test_stats_has_no_warning_when_nothing_was_dropped(self):
        self.assertNotIn("حداقلی", self.ask("stats"))

    def test_uptime_formats(self):
        cases = ((5, "5 ثانیه"), (125, "2 دقیقه"), (3 * 3600 + 90, "3 ساعت و 1 دقیقه"), (2 * 86400 + 5 * 3600, "2 روز و 5 ساعت"))
        for seconds, expected in cases:
            self.assertEqual(admin._duration(seconds), expected)


class SettingsCommandTests(AdminPanelTestCase):
    def test_settings_shows_runtime_value_next_to_the_env_default(self):
        reply = self.ask("settings")
        self.assertIn("برنامه‌ریز جستجو (SEARCH_PLANNER_ENABLED): روشن، پیش‌فرض: روشن", reply)
        self.assertIn("(RATE_LIMIT_MAX): 20، پیش‌فرض: 20", reply)
        self.assertIn("(RATE_LIMIT_WINDOW_SECONDS): 60، پیش‌فرض: 60", reply)
        self.assertNotIn("تغییر کرده", reply)
        self.assertIn("راه‌اندازی مجدد", reply)

    def test_changed_values_are_marked(self):
        self.ask("limit 5 30")
        self.ask("search off")
        reply = self.ask("settings")
        self.assertIn("(SEARCH_PLANNER_ENABLED): خاموش، پیش‌فرض: روشن (تغییر کرده)", reply)
        self.assertIn("(RATE_LIMIT_MAX): 5، پیش‌فرض: 20 (تغییر کرده)", reply)
        self.assertIn("(RATE_LIMIT_WINDOW_SECONDS): 30، پیش‌فرض: 60 (تغییر کرده)", reply)

    def test_search_off_and_on_assign_the_config_attribute_and_say_it_is_temporary(self):
        reply = self.ask("search off")
        self.assertIs(config.SEARCH_PLANNER_ENABLED, False)
        self.assertIn("خاموش شد", reply)
        self.assertIn("راه‌اندازی مجدد", reply)
        reply = self.ask("SEARCH ON")
        self.assertIs(config.SEARCH_PLANNER_ENABLED, True)
        self.assertIn("روشن شد", reply)

    def test_the_search_planner_really_stops_asking_the_model_when_switched_off(self):
        with mock.patch.object(web_service, "obvious_search_decision", return_value=None), \
                mock.patch.object(search_planner, "ask_planner", return_value=(True, "q")) as planner:
            self.assertEqual(search_planner.plan_search("something").how, "planner")
            self.ask("search off")
            self.assertEqual(search_planner.plan_search("something").how, "keywords")
            self.assertEqual(planner.call_count, 1)

    def test_search_clear_empties_the_cache_and_reports_how_many(self):
        for key in ("a", "b", "c"):
            web_service.search_cache.put(key, SimpleNamespace(context="x"))
        reply = self.ask("search clear")
        self.assertIn("3 مورد", reply)
        self.assertEqual(len(web_service.search_cache), 0)
        self.assertIn("0 مورد", self.ask("search clear"))

    def test_limit_with_both_arguments_applies_to_the_running_limiter(self):
        reply = self.ask("limit 3 30")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS), (3, 30.0))
        self.assertIn("3 درخواست در هر 30 ثانیه", reply)
        self.assertIn("راه‌اندازی مجدد", reply)
        results = [ratelimit.check_rate_limit(TG, 77).allowed for _ in range(4)]
        self.assertEqual(results, [True, True, True, False])
        self.clock.advance(31)  # the new, shorter window has passed
        self.assertTrue(ratelimit.check_rate_limit(TG, 77).allowed)

    def test_limit_with_only_the_maximum_keeps_the_window(self):
        self.ask("limit 7")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS), (7, 60.0))

    def test_limit_zero_switches_the_limiter_off(self):
        reply = self.ask("limit 0")
        self.assertEqual(config.RATE_LIMIT_MAX, 0)
        self.assertIn("خاموش شد", reply)
        self.assertTrue(all(ratelimit.check_rate_limit(TG, 77).allowed for _ in range(50)))

    def test_limit_accepts_the_range_edges(self):
        self.ask("limit 1000 86400")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS), (1000, 86400.0))
        self.ask("limit 0 1")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS), (0, 1.0))

    def test_a_bad_window_leaves_the_maximum_untouched(self):
        self.ask("limit 5 0")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS), (20, 60.0))

    def test_reset_restores_every_setting(self):
        self.ask("limit 1 5")
        self.ask("search off")
        reply = self.ask("reset")
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS, config.SEARCH_PLANNER_ENABLED), (20, 60.0, True))
        for name in ("SEARCH_PLANNER_ENABLED", "RATE_LIMIT_MAX", "RATE_LIMIT_WINDOW_SECONDS"):
            self.assertIn(name, reply)

    def test_reset_with_nothing_changed_says_so(self):
        self.assertIn("از قبل برابر", self.ask("reset"))

    def test_reset_restores_only_settings_and_leaves_bans_alone(self):
        self.ask("ban tg 9 30")
        self.ask("limit 1")
        self.ask("reset")
        self.assertTrue(bans.is_banned(TG, 9))

    def test_the_panel_cannot_change_anything_outside_the_whitelist(self):
        before = (config.ALLOWED_USERS, config.ADMIN_TELEGRAM_IDS, config.GROQ_API_KEY, config.MODEL_FAST)
        for command in ("set ALLOWED_USERS 1", "settings ALLOWED_USERS 1", "limit 5 5 GROQ_API_KEY=x", "config MODEL_FAST x"):
            self.ask(command)
        self.assertEqual(before, (config.ALLOWED_USERS, config.ADMIN_TELEGRAM_IDS, config.GROQ_API_KEY, config.MODEL_FAST))


# ---------------------------------------------------------------- keys
class KeysCommandTests(AdminPanelTestCase):
    def test_status_lists_every_provider_with_totals_and_counters(self):
        self.populate()
        reply = self.ask("keys")
        self.assertIn("سرویس Groq: 3 کلید، 2 آماده، 1 در استراحت؛ چرخش‌ها 1، شکست‌ها 1", reply)
        self.assertIn("سرویس Gemini: 2 کلید، 2 آماده، 0 در استراحت", reply)
        self.assertIn("سرویس Tavily: 1 کلید، 1 آماده، 0 در استراحت", reply)

    def test_status_shows_cooling_keys_by_number_with_seconds_left_and_reason(self):
        self.pools["gemini"].probe(0, lambda key: raise_http(401))
        self.pools["groq"].probe(1, lambda key: raise_http(429))
        self.clock.advance(10)
        reply = self.ask("keys")
        self.assertIn(f"کلید 2 در استراحت: {int(config.KEY_COOLDOWN_RATE_LIMIT) - 10} ثانیه مانده، دلیل: محدودیت نرخ", reply)
        self.assertIn(f"کلید 1 در استراحت: {int(config.KEY_COOLDOWN_AUTH) - 10} ثانیه مانده، دلیل: کلید نامعتبر", reply)

    def test_status_counts_rotations(self):
        self.pools["groq"].call(lambda key: raise_http(429) if key != GROQ_KEYS[2] else "ok")
        self.assertIn("چرخش‌ها 2، شکست‌ها 2", self.ask("keys"))

    def test_status_says_when_a_provider_has_no_key(self):
        self.install_pools(tavily=[])
        self.assertIn("سرویس Tavily: کلیدی تنظیم نشده است", self.ask("keys"))

    def test_status_never_shows_any_part_of_a_key(self):
        self.populate()
        self.pools["gemini"].call(lambda key: raise_http(429) if key == GEMINI_KEYS[0] else "ok")
        for command in ("keys", "keys reset", "stats", "errors", ""):
            self.assert_no_key_material(self.ask(command))

    def test_test_reports_ok_rate_limited_and_invalid_per_key_index(self):
        def groq(key):
            if key == GROQ_KEYS[1]:
                raise FakeHttpError(429)
            if key == GROQ_KEYS[2]:
                raise FakeHttpError(401)
            return "ok"

        self.install_key_requests(groq=groq, gemini=lambda key: "ok", tavily=lambda key: "ok")
        reply = self.ask("keys test")
        lines = reply.splitlines()
        groq_at = lines.index("سرویس Groq:")
        self.assertEqual(
            lines[groq_at + 1:groq_at + 4],
            ["کلید 1: سالم (OK)", "کلید 2: محدودیت نرخ (rate-limited)", "کلید 3: نامعتبر (invalid)"],
        )
        self.assertEqual(lines[lines.index("سرویس Gemini:") + 1:lines.index("سرویس Gemini:") + 3], ["کلید 1: سالم (OK)", "کلید 2: سالم (OK)"])
        self.assertEqual(lines[lines.index("سرویس Tavily:") + 1], "کلید 1: سالم (OK)")
        self.assert_no_key_material(reply)

    def test_test_updates_the_cooldown_state_both_ways(self):
        self.pools["groq"].call(lambda key: raise_http(429) if key == GROQ_KEYS[0] else "ok")  # key 1 cooling
        self.assertEqual(self.pools["groq"].snapshot().available, 2)

        def groq(key):
            if key == GROQ_KEYS[2]:
                raise FakeHttpError(429)
            return "ok"

        self.install_key_requests(groq=groq)
        self.ask("keys test groq")
        cooling = {index: reason for index, _, reason in self.pools["groq"].snapshot().cooling}
        self.assertEqual(cooling, {2: RATE_LIMITED})  # key 1 works again, key 3 now cools down

    def test_test_marks_an_invalid_key_for_the_long_auth_cooldown(self):
        self.install_key_requests(tavily=lambda key: raise_http(401))
        self.ask("keys test tavily")
        self.assertEqual([(i, r) for i, _, r in self.pools["tavily"].snapshot().cooling], [(0, AUTH_FAILED)])

    def test_test_with_a_provider_tests_only_that_provider(self):
        calls = []
        self.install_key_requests(
            groq=lambda key: calls.append("groq"), gemini=lambda key: calls.append("gemini"), tavily=lambda key: calls.append("tavily"),
        )
        reply = self.ask("keys test gemini")
        self.assertEqual(calls, ["gemini", "gemini"])
        self.assertIn("سرویس Gemini:", reply)
        self.assertNotIn("سرویس Groq:", reply)

    def test_test_sends_exactly_one_request_per_key_with_that_key(self):
        used = []
        self.install_key_requests(groq=used.append, gemini=used.append, tavily=used.append)
        self.ask("keys test")
        self.assertEqual(used, ALL_KEYS)

    def test_test_reports_an_unexpected_error_by_type_only_and_logs_it(self):
        self.install_key_requests(groq=lambda key: raise_error(ValueError(f"bad request containing {key}")),
                                  gemini=lambda key: "ok", tavily=lambda key: "ok")
        reply = self.ask("keys test groq")
        self.assertIn("کلید 1: خطای نامشخص (ValueError)", reply)
        self.assert_no_key_material(reply)
        self.assertEqual(self.pools["groq"].snapshot().cooling, ())  # not the key's fault: no cooldown
        self.assertEqual(stats.recent_errors(1)[0].component, "key-test:groq")
        self.assertEqual(stats.recent_errors(1)[0].message, "ValueError")

    def test_test_says_so_when_a_provider_has_no_keys(self):
        self.install_pools(gemini=[])
        self.install_key_requests(groq=lambda key: "ok", tavily=lambda key: "ok")
        reply = self.ask("keys test gemini")
        self.assertIn("کلیدی تنظیم نشده است", reply)

    def test_test_continues_after_a_failing_key(self):
        order = []

        def groq(key):
            order.append(key)
            raise FakeHttpError(429)

        self.install_key_requests(groq=groq)
        self.ask("keys test groq")
        self.assertEqual(order, GROQ_KEYS)

    def test_reset_clears_every_cooldown_and_reports_the_number(self):
        self.pools["groq"].call(lambda key: raise_http(429) if key != GROQ_KEYS[2] else "ok")
        self.pools["gemini"].call(lambda key: raise_http(429) if key == GEMINI_KEYS[0] else "ok")
        reply = self.ask("keys reset")
        self.assertIn("استراحت 3 کلید", reply)
        for pool in self.pools.values():
            self.assertEqual(pool.snapshot().cooling, ())
        self.assertIn("هیچ کلیدی در استراحت نبود", self.ask("keys reset"))


class KeyCheckRequestTests(AdminPanelTestCase):
    """The real tiny requests, with the SDKs and the network replaced."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(key_check.REQUESTS, REAL_KEY_REQUESTS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_groq_request_is_tiny_and_uses_the_given_key_only(self):
        created = []

        class FakeGroqSdk:
            def __init__(self, **kwargs):
                created.append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, **kwargs):
                created.append(kwargs)
                return "answer"

        with mock.patch.object(key_check, "Groq", FakeGroqSdk):
            self.assertEqual(key_check._groq_request(GROQ_KEYS[1]), "answer")
        self.assertEqual(created[0]["api_key"], GROQ_KEYS[1])
        self.assertEqual(created[0]["max_retries"], 0)
        self.assertEqual(created[0]["timeout"], key_check.TEST_TIMEOUT_SECONDS)
        self.assertEqual(created[1]["max_tokens"], 1)
        self.assertEqual(created[1]["model"], config.MODEL_FAST)

    def test_gemini_request_is_tiny_and_uses_the_given_key_only(self):
        seen = {}

        class FakeModels:
            def generate_content(self, **kwargs):
                seen["request"] = kwargs
                return "answer"

        def fake_client(**kwargs):
            seen["client"] = kwargs
            return SimpleNamespace(models=FakeModels())

        with mock.patch.object(key_check.genai, "Client", fake_client):
            self.assertEqual(key_check._gemini_request(GEMINI_KEYS[0]), "answer")
        self.assertEqual(seen["client"]["api_key"], GEMINI_KEYS[0])
        self.assertEqual(seen["request"]["model"], config.MODEL_GEMINI)
        self.assertEqual(seen["request"]["config"].max_output_tokens, 1)

    def test_tavily_request_posts_one_result_search_with_the_given_key(self):
        posted = []

        def fake_post(url, json=None, timeout=None):
            posted.append((url, json, timeout))
            return SimpleNamespace(status_code=200, headers={})

        with mock.patch.object(key_check.requests, "post", fake_post):
            key_check._tavily_request(TAVILY_KEYS[0])
        url, payload, timeout = posted[0]
        self.assertEqual(url, key_check.TAVILY_SEARCH_URL)
        self.assertEqual((payload["api_key"], payload["max_results"]), (TAVILY_KEYS[0], 1))
        self.assertEqual(timeout, key_check.TEST_TIMEOUT_SECONDS)

    def test_tavily_statuses_are_judged_like_real_searches(self):
        cases = {200: "OK", 401: "invalid", 403: "invalid", 429: "rate-limited", 432: "rate-limited", 433: "rate-limited", 502: "transient"}
        for status, label in cases.items():
            with self.subTest(status=status):
                self.install_pools(tavily=TAVILY_KEYS)
                with mock.patch.object(key_check.requests, "post", lambda *a, _s=status, **k: SimpleNamespace(status_code=_s, headers={})):
                    reply = self.ask("keys test tavily")
                self.assertIn(f"({label})", reply)

    def test_tavily_unexpected_status_is_reported_as_an_error_not_a_key_problem(self):
        with mock.patch.object(key_check.requests, "post", lambda *a, **k: SimpleNamespace(status_code=400, headers={})):
            reply = self.ask("keys test tavily")
        self.assertIn("خطای نامشخص (RuntimeError)", reply)
        self.assertEqual(self.pools["tavily"].snapshot().cooling, ())

    def test_a_network_failure_is_a_transient_key_state(self):
        with mock.patch.object(key_check.requests, "post", side_effect=ConnectionError("no route")):
            self.assertIn("(transient)", self.ask("keys test tavily"))

    def test_the_real_pools_are_the_ones_the_clients_use(self):
        self.assertIs(key_check.pool_of("tavily"), web_service.tavily_pool)
        self.assertIs(key_check.pool_of("groq"), clients.groq_pool)
        self.assertIs(key_check.pool_of("gemini"), clients.gemini_pool)


# ---------------------------------------------------------------- users
class UsersCommandsTests(AdminPanelTestCase):
    def seed_users(self, count):
        for user in range(1, count + 1):
            stats.touch(TG, user)
            for _ in range(user):
                stats.record_request(TG, user, True)
            self.clock.advance(1)

    def test_users_defaults_to_the_top_ten_by_request_count(self):
        self.seed_users(15)
        lines = self.ask("users").splitlines()
        self.assertEqual(len(lines), 1 + 10)
        self.assertIn("رتبه 1: تلگرام 15 — 15 درخواست", lines[1])
        self.assertIn("رتبه 10: تلگرام 6 — 6 درخواست", lines[10])

    def test_users_accepts_a_count_up_to_the_maximum(self):
        self.seed_users(40)
        self.assertEqual(len(self.ask("users 3").splitlines()), 4)
        self.assertEqual(len(self.ask("users 25").splitlines()), 26)

    def test_users_shows_blocks_and_recency_but_nothing_else(self):
        stats.touch(BALE, 55)
        stats.record_request(BALE, 55, True)
        stats.record_request(BALE, 55, False)
        self.clock.advance(125)
        self.assertIn("رتبه 1: بله 55 — 1 درخواست، 1 مسدودی نرخ، آخرین فعالیت 2 دقیقه پیش", self.ask("users"))

    def test_users_with_nobody_yet(self):
        self.assertEqual(self.ask("users"), "هنوز کاربری ثبت نشده است.")

    def test_user_shows_usage_window_blocks_last_seen_ban_and_chat_settings(self):
        self.populate()
        ratelimit.check_rate_limit(TG, 111)
        ratelimit.check_rate_limit(TG, 111)
        self.ask("ban tg 111 10")
        self.clock.advance(30)
        session = sessions.get(TG, 111)
        session.memory_on = True
        reply = self.ask("user tg 111")
        self.assertIn("کاربر تلگرام 111", reply)
        self.assertIn("درخواست‌ها: 6 (در بازه‌ی فعلی: 2 از 20)", reply)
        self.assertIn("مسدودی‌های سقف نرخ: 1", reply)
        self.assertIn("آخرین فعالیت: 30 ثانیه پیش", reply)
        self.assertIn("وضعیت مسدودی: مسدود، 10 دقیقه باقی‌مانده", reply)
        self.assertIn(f"تنظیمات گفت‌وگو: مدل {config.MODEL_FAST}، حافظه روشن، حالت آزمون روشن", reply)
        self.assertNotIn(TEXT_SENTINEL, reply)

    def test_user_that_was_never_seen(self):
        reply = self.ask("user bale 999")
        self.assertIn("کاربر بله 999", reply)
        self.assertIn("دیده نشده است", reply)
        self.assertIn("مسدود نیست", reply)
        self.assertIn("هنوز ساخته نشده", reply)

    def test_looking_a_user_up_creates_nothing(self):
        self.ask("user tg 999")
        self.assertIsNone(sessions.peek(TG, 999))
        self.assertIsNone(stats.user_usage(TG, 999))
        self.assertEqual(len(ratelimit.limiter), 0)

    def test_user_with_the_limiter_switched_off(self):
        stats.touch(TG, 4)
        self.ask("limit 0")
        self.assertIn("سقف نرخ خاموش است", self.ask("user tg 4"))

    def test_the_same_id_on_the_other_platform_is_another_user(self):
        stats.touch(TG, 8)
        stats.record_request(TG, 8, True)
        self.assertIn("درخواست‌ها: 0", self.ask("user bale 8"))

    def test_platform_names_are_case_insensitive_and_ids_are_plain_numbers(self):
        stats.touch(TG, 8)
        self.assertIn("کاربر تلگرام 8", self.ask("user TG 8"))


# ---------------------------------------------------------------- limiter and bans
class UnlimitCommandTests(AdminPanelTestCase):
    def test_unlimit_clears_one_users_rate_limit_state_only(self):
        self.ask("limit 2 600")
        for _ in range(2):
            ratelimit.check_rate_limit(TG, 1)
            ratelimit.check_rate_limit(TG, 2)
        self.assertFalse(ratelimit.check_rate_limit(TG, 1).allowed)
        self.assertIn("پاک شد", self.ask("unlimit tg 1"))
        self.assertTrue(ratelimit.check_rate_limit(TG, 1).allowed)
        self.assertFalse(ratelimit.check_rate_limit(TG, 2).allowed)  # untouched

    def test_unlimit_for_a_user_without_state(self):
        self.assertIn("ثبت نشده بود", self.ask("unlimit bale 123"))


class BanCommandsTests(AdminPanelTestCase):
    def test_ban_defaults_to_an_hour(self):
        reply = self.ask("ban tg 55")
        self.assertTrue(bans.is_banned(TG, 55))
        self.assertEqual(bans.remaining(TG, 55), 3600)
        self.assertIn("کاربر تلگرام 55 برای 60 دقیقه مسدود شد", reply)
        self.assertIn("راه‌اندازی مجدد", reply)

    def test_ban_accepts_minutes_up_to_a_day(self):
        self.ask("ban bale 56 1440")
        self.assertEqual(bans.remaining(BALE, 56), 86400)
        self.ask("ban bale 57 1")
        self.assertEqual(bans.remaining(BALE, 57), 60)

    def test_ban_expires_by_itself(self):
        self.ask("ban tg 58 2")
        self.clock.advance(121)
        self.assertFalse(bans.is_banned(TG, 58))
        self.assertIn("هیچ مسدودی فعالی وجود ندارد", self.ask("bans"))

    def test_ban_is_per_platform(self):
        self.ask("ban tg 59")
        self.assertFalse(bans.is_banned(BALE, 59))

    def test_a_full_ban_list_refuses_a_new_ban_with_a_message(self):
        with mock.patch.object(bans, "bans", BanList(clock=self.clock, max_entries=1)):
            self.ask("ban tg 1")
            self.assertIn("پر است", self.ask("ban tg 2"))
            self.assertFalse(bans.is_banned(TG, 2))

    def test_unban(self):
        self.ask("ban tg 60 30")
        self.assertIn("برداشته شد", self.ask("unban tg 60"))
        self.assertFalse(bans.is_banned(TG, 60))
        self.assertIn("مسدود نبود", self.ask("unban tg 60"))

    def test_bans_lists_active_bans_with_minutes_left_soonest_first(self):
        self.ask("ban tg 1 30")
        self.ask("ban bale 2 5")
        self.clock.advance(61)
        reply = self.ask("bans")
        self.assertEqual(reply.splitlines(), ["مسدودی‌های فعال (2 مورد)", "بله 2: 4 دقیقه باقی‌مانده", "تلگرام 1: 29 دقیقه باقی‌مانده"])

    def test_the_last_started_minute_still_counts_as_one(self):
        self.ask("ban tg 1 2")
        self.clock.advance(119)
        self.assertIn("تلگرام 1: 1 دقیقه باقی‌مانده", self.ask("bans"))

    def test_an_admin_can_still_use_the_panel_when_banned(self):
        self.ask(f"ban tg {ADMIN_TG}")
        self.assertIsNotNone(admin.handle(TG, ADMIN_TG, "private", "/admin stats"))


# ---------------------------------------------------------------- error log
class ErrorsCommandTests(AdminPanelTestCase):
    def test_errors_lists_time_kind_component_and_short_message_newest_first(self):
        self.clock.now = 3 * 3600 + 7 * 60 + 9
        stats.record_error("pipeline", RuntimeError("Groq (APIError) | Gemini (timeout)"))
        self.clock.advance(10)
        stats.record_failover("groq→gemini", TimeoutError("slow"))
        lines = self.ask("errors").splitlines()
        self.assertEqual(lines[1], "ساعت 03:07:19 UTC | تعویض سرویس | groq→gemini | TimeoutError: slow")
        self.assertEqual(lines[2], "ساعت 03:07:09 UTC | خطا | pipeline | RuntimeError: Groq (APIError) | Gemini (timeout)")

    def test_errors_default_and_maximum_counts(self):
        for number in range(40):
            stats.record_error("tool", f"failure {number}")
        self.assertEqual(len(self.ask("errors").splitlines()), 1 + 10)
        self.assertEqual(len(self.ask("errors 3").splitlines()), 1 + 3)
        self.assertEqual(len(self.ask("errors 20").splitlines()), 1 + 20)
        self.assertIn("failure 39", self.ask("errors 1"))

    def test_errors_when_empty(self):
        self.assertEqual(self.ask("errors"), "خطایی ثبت نشده است.")

    def test_errors_never_show_keys_tokens_or_url_queries(self):
        with mock.patch.object(config, "TELEGRAM_BOT_TOKEN", "123:TGTOKEN-sentinel"):
            leaked = f"https://api.telegram.org/bot123:TGTOKEN-sentinel/send?chat_id=1 {GROQ_KEYS[0]}"
            stats.record_error("telegram-send", RuntimeError(leaked))
        stats.record_error("news-rss", ConnectionError("url: /rss/search?q=private-user-question"))
        reply = self.ask("errors")
        self.assertNotIn("TGTOKEN", reply)
        self.assertNotIn("private-user-question", reply)
        self.assert_no_key_material(reply)

    def test_every_error_line_is_a_single_line_that_starts_in_persian(self):
        stats.record_error("tool", "line one\nline two\n/admin stats")
        self.assert_rtl_friendly(self.ask("errors"))
        self.assertEqual(len(self.ask("errors").splitlines()), 2)


# ---------------------------------------------------------------- concurrency
class ConcurrencyTests(AdminPanelTestCase):
    def test_many_admin_commands_at_once_never_fail_and_leave_consistent_state(self):
        import threading
        errors, replies = [], []
        gate = threading.Barrier(8)

        def work(index):
            gate.wait()
            user = 1000 + index
            try:
                for number in range(40):
                    stats.touch(TG, user)
                    stats.record_request(TG, user, True)
                    for command in (f"ban tg {user} 5", f"user tg {user}", "bans", "stats", "users 25", "errors 20",
                                    f"unlimit tg {user}", "limit 10 30", "search clear", "settings", "reset"):
                        replies.append(self.ask(command))
                    stats.record_error("pipeline", f"failure {number}")
                    self.ask(f"unban tg {user}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(isinstance(reply, str) and reply for reply in replies))
        self.assertNotIn(admin.GENERIC_FAILURE, replies)
        self.assertEqual(len(bans.bans), 0)  # every thread lifted its own ban
        self.assertEqual(stats.snapshot().counters["ai_requests"], 8 * 40)
