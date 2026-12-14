"""Rate-limit exemptions: ``RATE_LIMIT_EXEMPT_TELEGRAM_IDS`` / ``RATE_LIMIT_EXEMPT_BALE_IDS`` and the admin ids.

An exempt user skips the rate limiter and nothing else: the allow-list and the ban list still apply, the usage is still
counted for the admin panel, and the output caps still apply. The adapter scenarios run on Telegram and on Bale.
"""
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from bot import bale_handler as bh
from bot import telegram_handler as th
from core import bans, pipeline, ratelimit, stats
from core.ratelimit import RateLimiter, check_rate_limit, exemption, is_exempt
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM
from services import ai_router as router
from services import clients
from tests.helpers import BaseTestCase, FakeClock, ReloadedConfig
from tests.test_ratelimit_adapters import (
    LIMIT, METERED_COMMANDS, BaleDriver, LimitFixture, TelegramDriver,
)

TG, BALE = PLATFORM_TELEGRAM, PLATFORM_BALE
EXEMPT_ATTR = {TG: "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", BALE: "RATE_LIMIT_EXEMPT_BALE_IDS"}
ADMIN_ATTR = {TG: "ADMIN_TELEGRAM_IDS", BALE: "ADMIN_BALE_IDS"}
LISTED, ADMIN, STRANGER = 111, 222, 333


# ---------------------------------------------------------------- the rule
class ExemptionRuleTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        for name, value in (
            ("RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [11, 12]), ("RATE_LIMIT_EXEMPT_BALE_IDS", [21]),
            ("ADMIN_TELEGRAM_IDS", [91]), ("ADMIN_BALE_IDS", [92]),
        ):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_listed_ids_are_exempt_on_their_own_platform(self):
        self.assertEqual(exemption(TG, 11), ratelimit.EXEMPT_LISTED)
        self.assertEqual(exemption(TG, 12), ratelimit.EXEMPT_LISTED)
        self.assertEqual(exemption(BALE, 21), ratelimit.EXEMPT_LISTED)

    def test_admins_are_always_exempt_without_being_listed(self):
        self.assertEqual(exemption(TG, 91), ratelimit.EXEMPT_ADMIN)
        self.assertEqual(exemption(BALE, 92), ratelimit.EXEMPT_ADMIN)

    def test_an_admin_who_is_also_listed_is_reported_as_admin(self):
        with mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [91]):
            self.assertEqual(exemption(TG, 91), ratelimit.EXEMPT_ADMIN)

    def test_everybody_else_is_not_exempt(self):
        for platform, user in ((TG, 13), (TG, 21), (TG, 92), (BALE, 11), (BALE, 91), (BALE, 22)):
            with self.subTest(platform=platform, user=user):
                self.assertIsNone(exemption(platform, user))
                self.assertFalse(is_exempt(platform, user))

    def test_the_two_platforms_have_separate_id_spaces(self):
        self.assertTrue(is_exempt(TG, 11))
        self.assertFalse(is_exempt(BALE, 11))
        self.assertTrue(is_exempt(BALE, 21))
        self.assertFalse(is_exempt(TG, 21))

    def test_odd_ids_and_unknown_platforms_never_match(self):
        for user in (None, True, "11", 11.0, [11], 0, -11):
            with self.subTest(user=user):
                self.assertIsNone(exemption(TG, user))
        self.assertIsNone(exemption("web", 11))
        self.assertIsNone(exemption(None, 91))

    def test_the_lists_are_read_at_call_time(self):
        self.assertFalse(is_exempt(TG, 55))
        with mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [55]):
            self.assertTrue(is_exempt(TG, 55))
        with mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [55]):
            self.assertTrue(is_exempt(TG, 55))
        self.assertFalse(is_exempt(TG, 55))


class ExemptLimiterTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.limiter = RateLimiter(clock=FakeClock())
        for patcher in (
            mock.patch.object(ratelimit, "limiter", self.limiter),
            mock.patch.object(config, "RATE_LIMIT_MAX", 2),
            mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [11]),
            mock.patch.object(config, "ADMIN_TELEGRAM_IDS", [91]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_an_exempt_user_is_never_blocked_and_the_limiter_never_sees_them(self):
        for user in (11, 91):
            for _ in range(50):
                decision = check_rate_limit(TG, user)
                self.assertTrue(decision.allowed)
                self.assertFalse(decision.notify)
        self.assertEqual(len(self.limiter), 0)

    def test_long_mode_does_not_cost_an_exempt_user_anything_either(self):
        for _ in range(50):
            self.assertTrue(check_rate_limit(TG, 11, long_mode=True).allowed)
        self.assertEqual(self.limiter.window_count(TG, 11), 0)

    def test_other_users_are_still_limited_next_to_an_exempt_one(self):
        for _ in range(10):
            check_rate_limit(TG, 11)
        self.assertEqual([check_rate_limit(TG, 12).allowed for _ in range(3)], [True, True, False])

    def test_the_same_id_on_the_other_platform_is_limited(self):
        self.assertEqual([check_rate_limit(BALE, 11).allowed for _ in range(3)], [True, True, False])

    def test_the_usage_of_an_exempt_user_is_still_counted_for_the_admin_panel(self):
        for _ in range(7):
            check_rate_limit(TG, 11)
        usage = stats.user_usage(TG, 11)
        self.assertEqual((usage.requests, usage.blocks), (7, 0))
        counters = stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (7, 0))

    def test_an_exempt_user_is_counted_even_when_the_limit_is_off(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 0):
            check_rate_limit(TG, 91)
        self.assertEqual(stats.user_usage(TG, 91).requests, 1)


# ---------------------------------------------------------------- both adapters
class ExemptFixture(LimitFixture):
    """The limiter fixture (limit 2 per 60 s) with one listed user, one admin and one stranger."""

    def setUp(self):
        super().setUp()
        self.start_patch(mock.patch.object(config, EXEMPT_ATTR[self.platform], [LISTED]))
        self.start_patch(mock.patch.object(config, ADMIN_ATTR[self.platform], [ADMIN]))

    def usage(self, user):
        return stats.user_usage(self.platform, user)


class ExemptScenarios(ExemptFixture):
    """Behaviour that must be identical on every platform."""

    def test_listed_users_and_admins_are_not_rate_limited(self):
        for user in (LISTED, ADMIN):
            with self.subTest(user=user):
                calls = len(self.provider_calls)
                for _ in range(LIMIT * 5):
                    self.text(user)
                self.assertEqual(len(self.provider_calls) - calls, LIMIT * 5)
        self.assertEqual(self.notices(), [])
        self.assertEqual(len(self.limiter), 0)

    def test_everybody_else_is_still_limited_at_the_same_time(self):
        for _ in range(LIMIT * 3):
            self.text(LISTED)
        for _ in range(LIMIT + 3):
            self.text(STRANGER)
        self.assertEqual(self.provider_calls.count("chat"), LIMIT * 3 + LIMIT)
        self.assertEqual(len(self.notices()), 1)

    def test_every_counted_action_is_unlimited_for_an_exempt_user(self):
        actions = {
            "text": self.text, "voice": self.voice, "photo": self.photo, "pdf": self.pdf,
            **{line: (lambda user, line=line: self.command(user, line)) for line in METERED_COMMANDS},
        }
        for name, act in actions.items():
            with self.subTest(action=name):
                calls = len(self.provider_calls)
                for _ in range(LIMIT * 3):
                    act(LISTED)
                self.assertGreater(len(self.provider_calls), calls)
        self.assertEqual(self.notices(), [])
        self.assertEqual(len(self.limiter), 0)

    def test_long_mode_is_not_weighted_for_an_exempt_user(self):
        session = self.session(LISTED)
        session.long_mode = True
        for _ in range(LIMIT * 4):
            self.text(LISTED)
        self.assertEqual(self.provider_calls, ["chat"] * LIMIT * 4)
        self.assertEqual(self.notices(), [])

    def test_the_usage_is_still_recorded_for_the_admin_stats(self):
        for _ in range(5):
            self.text(LISTED)
        self.voice(ADMIN)
        self.assertEqual((self.usage(LISTED).requests, self.usage(LISTED).blocks), (5, 0))
        self.assertEqual(self.usage(ADMIN).requests, 1)
        self.assertEqual(stats.snapshot().counters["ai_requests"], 6)

    def test_the_allow_list_still_applies_to_an_exempt_user(self):
        self.start_patch(mock.patch.object(config, "ALLOWED_USERS", [STRANGER]))
        for user in (LISTED, ADMIN):
            for _ in range(LIMIT + 1):
                self.text(user)
        self.assertEqual(self.provider_calls, [])
        self.assertEqual(self.notices(), [])
        self.assertIsNone(self.usage(LISTED))
        self.assertIsNone(self.usage(ADMIN))

    def test_an_exempt_user_on_the_allow_list_is_served(self):
        self.start_patch(mock.patch.object(config, "ALLOWED_USERS", [LISTED]))
        for _ in range(LIMIT + 3):
            self.text(LISTED)
        self.assertEqual(self.provider_calls, ["chat"] * (LIMIT + 3))

    def test_the_ban_list_still_applies_to_an_exempt_user(self):
        for user in (LISTED, ADMIN):
            bans.ban(self.platform, user, 10)
            for _ in range(LIMIT + 1):
                self.text(user)
                self.voice(user)
        self.assertEqual(self.provider_calls, [])
        self.assertEqual(self.notices(), [])
        self.assertIsNone(self.usage(LISTED))                     # a banned message is not even counted as activity
        bans.unban(self.platform, LISTED)
        self.text(LISTED)
        self.assertEqual(self.provider_calls, ["chat"])

    def test_a_ban_of_an_exempt_user_does_not_touch_other_users(self):
        bans.ban(self.platform, LISTED, 10)
        self.text(STRANGER)
        self.assertEqual(self.provider_calls, ["chat"])

    def test_the_id_listed_for_the_other_platform_does_not_make_this_one_exempt(self):
        other = BALE if self.platform == TG else TG
        self.start_patch(mock.patch.object(config, EXEMPT_ATTR[self.platform], []))
        self.start_patch(mock.patch.object(config, ADMIN_ATTR[self.platform], []))
        self.start_patch(mock.patch.object(config, EXEMPT_ATTR[other], [STRANGER]))
        self.start_patch(mock.patch.object(config, ADMIN_ATTR[other], [STRANGER]))
        for _ in range(LIMIT + 2):
            self.text(STRANGER)
        self.assertEqual(self.provider_calls, ["chat"] * LIMIT)
        self.assertEqual(len(self.notices()), 1)

    def test_free_actions_still_work_and_cost_nothing_for_an_exempt_user(self):
        for _ in range(LIMIT * 3):
            self.command(LISTED, "/clear")
            self.command(LISTED, "/long_on")
        self.assertEqual(self.notices(), [])

    def test_the_output_caps_still_apply_to_an_exempt_user(self):
        cap = 7777
        generate = mock.Mock(return_value=SimpleNamespace(text="answer", candidates=[]))
        gemini = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
        for patcher in (
            mock.patch.object(clients, "groq_client", None),
            mock.patch.object(clients, "gemini_client", gemini),
            mock.patch.object(clients, "gemini_pdf_client", gemini),
            mock.patch.object(config, "GEMINI_LONG_MAX_TOKENS", cap),
            mock.patch.object(router, "with_web_context", lambda text, *args, **kwargs: text),
            mock.patch.object(self.module, "run_chat", pipeline.run_chat),  # the real pipeline instead of the recorder
        ):
            self.start_patch(patcher)
        session = self.session(LISTED)
        session.model, session.long_mode = config.MODEL_GEMINI, True
        self.text(LISTED)
        self.assertEqual(generate.call_args.kwargs["config"].max_output_tokens, cap)
        self.assertEqual(len(self.limiter), 0)                      # exempt from the limiter, not from the cap


class TelegramExemptTests(ExemptScenarios, TelegramDriver, BaseTestCase):
    module = th


class BaleExemptTests(ExemptScenarios, BaleDriver, BaseTestCase):
    module = bh

    def test_an_exempt_user_outside_the_allow_list_gets_the_unauthorized_reply_not_a_rate_limit_notice(self):
        self.start_patch(mock.patch.object(config, "ALLOWED_USERS", [STRANGER]))
        self.text(LISTED)
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn(str(LISTED), self.sent_texts()[0])
        self.assertEqual(self.provider_calls, [])


# ---------------------------------------------------------------- environment variables
class ExemptEnvironmentTests(unittest.TestCase):
    def test_both_lists_are_empty_by_default(self):
        with ReloadedConfig(RATE_LIMIT_EXEMPT_TELEGRAM_IDS=None, RATE_LIMIT_EXEMPT_BALE_IDS=None) as cfg:
            self.assertEqual((cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, cfg.RATE_LIMIT_EXEMPT_BALE_IDS), ([], []))

    def test_the_ids_are_comma_separated_numbers_and_everything_else_is_ignored(self):
        env = {"RATE_LIMIT_EXEMPT_TELEGRAM_IDS": " 11, 22,x,,33 ,-5, 4.5,", "RATE_LIMIT_EXEMPT_BALE_IDS": "44"}
        with ReloadedConfig(**env) as cfg:
            self.assertEqual(cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, [11, 22, 33])
            self.assertEqual(cfg.RATE_LIMIT_EXEMPT_BALE_IDS, [44])

    def test_each_platform_has_its_own_variable(self):
        with ReloadedConfig(RATE_LIMIT_EXEMPT_TELEGRAM_IDS="7", RATE_LIMIT_EXEMPT_BALE_IDS=None) as cfg:
            self.assertEqual((cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, cfg.RATE_LIMIT_EXEMPT_BALE_IDS), ([7], []))
        with ReloadedConfig(RATE_LIMIT_EXEMPT_TELEGRAM_IDS=None, RATE_LIMIT_EXEMPT_BALE_IDS="8") as cfg:
            self.assertEqual((cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, cfg.RATE_LIMIT_EXEMPT_BALE_IDS), ([], [8]))

    def test_blank_or_garbage_values_give_an_empty_list(self):
        for value in ("", "   ", ",,,", "abc", "-1,-2"):
            with self.subTest(value=value), ReloadedConfig(RATE_LIMIT_EXEMPT_TELEGRAM_IDS=value) as cfg:
                self.assertEqual(cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, [])

    def test_the_admin_ids_stay_a_separate_setting_and_are_exempt_through_the_rule(self):
        env = {"RATE_LIMIT_EXEMPT_TELEGRAM_IDS": "1", "ADMIN_TELEGRAM_IDS": "2", "RATE_LIMIT_EXEMPT_BALE_IDS": None, "ADMIN_BALE_IDS": None}
        with ReloadedConfig(**env) as cfg:
            self.assertEqual((cfg.RATE_LIMIT_EXEMPT_TELEGRAM_IDS, cfg.ADMIN_TELEGRAM_IDS), ([1], [2]))
            self.assertEqual(exemption(TG, 1), ratelimit.EXEMPT_LISTED)
            self.assertEqual(exemption(TG, 2), ratelimit.EXEMPT_ADMIN)
            self.assertIsNone(exemption(TG, 3))


if __name__ == "__main__":
    unittest.main()
