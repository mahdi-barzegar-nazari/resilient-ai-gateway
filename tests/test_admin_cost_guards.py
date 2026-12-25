"""Admin panel and the cost guards: the two new runtime settings, ``/admin long``, exemptions in ``/admin user`` and ``/admin settings``."""
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core import admin, ratelimit, stats
from core.admin import RuntimeSettings
from services import ai_router as router
from services import clients
from tests.test_admin_panel import ADMIN_BALE, ADMIN_TG, BALE, TG, AdminPanelTestCase


class LongSettingsTests(AdminPanelTestCase):
    def test_the_two_settings_are_on_the_whitelist_with_validated_ranges(self):
        specs = {setting.name: setting for setting in admin.SETTINGS}
        self.assertEqual((specs["LONG_MODE_MAX_TOKENS"].kind, specs["LONG_MODE_MAX_TOKENS"].low, specs["LONG_MODE_MAX_TOKENS"].high),
                         (int, 256, 65536))
        self.assertEqual((specs["LONG_MODE_COST"].kind, specs["LONG_MODE_COST"].low, specs["LONG_MODE_COST"].high), (int, 1, 100))

    def test_set_validates_type_and_range(self):
        settings = RuntimeSettings()
        for name, bad in (
            ("LONG_MODE_MAX_TOKENS", 255), ("LONG_MODE_MAX_TOKENS", 65537), ("LONG_MODE_MAX_TOKENS", True),
            ("LONG_MODE_MAX_TOKENS", "4096"), ("LONG_MODE_MAX_TOKENS", float("nan")), ("LONG_MODE_MAX_TOKENS", None),
            ("LONG_MODE_COST", 0), ("LONG_MODE_COST", 101), ("LONG_MODE_COST", False), ("LONG_MODE_COST", float("inf")),
        ):
            with self.subTest(name=name, value=bad):
                with self.assertRaises(ValueError):
                    settings.set(name, bad)
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (4096, 3))

    def test_the_boundaries_are_accepted_and_numbers_become_integers(self):
        settings = RuntimeSettings()
        for name, value in (("LONG_MODE_MAX_TOKENS", 256), ("LONG_MODE_MAX_TOKENS", 65536), ("LONG_MODE_COST", 1), ("LONG_MODE_COST", 100)):
            settings.set(name, value)
            self.assertEqual(getattr(config, name), value)
        settings.set("LONG_MODE_MAX_TOKENS", 2048.0)
        settings.set("LONG_MODE_COST", 2.0)
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (2048, 2))
        self.assertIsInstance(config.LONG_MODE_MAX_TOKENS, int)
        self.assertIsInstance(config.LONG_MODE_COST, int)

    def test_settings_lists_both_with_current_and_default_values(self):
        reply = self.ask("settings")
        lines = {name: line for name in ("LONG_MODE_MAX_TOKENS", "LONG_MODE_COST") for line in reply.splitlines() if f"({name})" in line}
        self.assertEqual(set(lines), {"LONG_MODE_MAX_TOKENS", "LONG_MODE_COST"})
        self.assertIn("4096", lines["LONG_MODE_MAX_TOKENS"])
        self.assertIn("3", lines["LONG_MODE_COST"])
        for line in lines.values():
            self.assertIn("پیش‌فرض", line)
            self.assertNotIn("تغییر کرده", line)
        self.assert_rtl_friendly(reply)

    def test_settings_marks_a_changed_value_and_still_shows_the_default(self):
        self.ask("long 2048 5")
        reply = self.ask("settings")
        tokens_line = next(line for line in reply.splitlines() if "(LONG_MODE_MAX_TOKENS)" in line)
        cost_line = next(line for line in reply.splitlines() if "(LONG_MODE_COST)" in line)
        self.assertIn("2048", tokens_line)
        self.assertIn("4096", tokens_line)
        self.assertIn("تغییر کرده", tokens_line)
        self.assertIn("تغییر کرده", cost_line)

    def test_reset_restores_both_to_the_environment_values_and_names_them(self):
        self.ask("long 2048 5")
        reply = self.ask("reset")
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (4096, 3))
        self.assertIn("LONG_MODE_MAX_TOKENS", reply)
        self.assertIn("LONG_MODE_COST", reply)
        self.assertEqual(self.ask("reset"), "همه‌ی تنظیم‌ها از قبل برابر مقدار محیط بودند.")

    def test_reset_names_only_what_was_changed(self):
        self.ask("long 2048")
        reply = self.ask("reset")
        self.assertIn("LONG_MODE_MAX_TOKENS", reply)
        self.assertNotIn("LONG_MODE_COST", reply)

    def test_the_environment_value_is_what_reset_goes_back_to(self):
        with mock.patch.object(config, "LONG_MODE_MAX_TOKENS", 8000), mock.patch.object(config, "LONG_MODE_COST", 4):
            with mock.patch.object(admin, "settings", RuntimeSettings()):
                self.ask("long 1000 9")
                self.ask("reset")
                self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (8000, 4))


class LongCommandTests(AdminPanelTestCase):
    def test_tokens_alone_change_only_the_token_cap(self):
        reply = self.ask("long 2048")
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (2048, 3))
        self.assertIn("2048", reply)
        self.assertIn(admin.RESTART_NOTE, reply)

    def test_tokens_and_cost_change_both(self):
        reply = self.ask("long 3000 5")
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (3000, 5))
        self.assertIn("3000", reply)
        self.assertIn("5", reply)
        self.assertEqual(len(reply.splitlines()), 1)
        self.assert_rtl_friendly(reply)

    def test_the_boundaries_are_accepted(self):
        for command, expected in (("long 256 1", (256, 1)), ("long 65536 100", (65536, 100))):
            with self.subTest(command=command):
                self.ask(command)
                self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), expected)

    def test_bad_input_changes_nothing_and_gets_the_usage_line(self):
        bad = ("long", "long x", "long 255", "long 65537", "long 2048 0", "long 2048 101", "long 2048 x", "long 2048 1 2", "long -5")
        for command in bad:
            with self.subTest(command=command):
                reply = self.ask(command)
                self.assertTrue(reply.startswith("طرز استفاده:\n`/admin long"), reply)
                self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (4096, 3))

    def test_a_valid_token_cap_with_a_bad_cost_changes_neither(self):
        self.ask("long 2048 0")
        self.assertEqual((config.LONG_MODE_MAX_TOKENS, config.LONG_MODE_COST), (4096, 3))

    def test_only_an_admin_of_the_platform_can_use_it(self):
        self.assertIsNone(self.ask("long 2048", user=999))
        self.assertIsNone(self.ask("long 2048", user=ADMIN_TG, platform=BALE))
        self.assertIsNotNone(self.ask("long 2048", user=ADMIN_BALE, platform=BALE))
        self.assertEqual(config.LONG_MODE_MAX_TOKENS, 2048)

    def test_the_command_is_in_the_overview_and_has_a_usage_line(self):
        self.assertTrue(any("/admin long" in line for line in self.ask("").splitlines()))
        self.assertIn("long", admin.USAGE)

    def test_the_new_token_cap_reaches_the_groq_call_at_once(self):
        create = mock.Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]))
        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with mock.patch.object(clients, "groq_client", fake):
            self.ask("long 2048")
            router.call_groq("q", "sys", config.MODEL_FAST, [], is_long=True)
            self.assertEqual(create.call_args.kwargs["max_tokens"], 2048)

    def test_the_new_cost_reaches_the_rate_limiter_at_once(self):
        self.ask("long 4096 2")
        self.assertEqual(ratelimit.request_cost(True), 2)
        self.assertTrue(ratelimit.check_rate_limit(TG, 77, long_mode=True).allowed)
        self.assertEqual(ratelimit.limiter.window_count(TG, 77), 2)

    def test_the_panel_replies_never_list_the_exempt_ids(self):
        with mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [424242]):
            for command in ("long 2048 2", "settings"):
                self.assertNotIn("424242", self.ask(command))


class ExemptionVisibilityTests(AdminPanelTestCase):
    def setUp(self):
        super().setUp()
        for name, value in (("RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [111, 112, 112, 113]), ("RATE_LIMIT_EXEMPT_BALE_IDS", [])):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def exemption_line(self, command):
        return next(line for line in self.ask(command).splitlines() if line.startswith("معافیت"))

    def test_user_shows_that_a_listed_user_is_exempt(self):
        self.assertEqual(self.exemption_line("user tg 111"), "معافیت از سقف نرخ: معاف (فهرست معافیت)")

    def test_user_shows_that_an_admin_is_exempt(self):
        self.assertEqual(self.exemption_line(f"user tg {ADMIN_TG}"), "معافیت از سقف نرخ: معاف (مدیر)")
        self.assertEqual(self.exemption_line(f"user bale {ADMIN_BALE}"), "معافیت از سقف نرخ: معاف (مدیر)")

    def test_user_shows_that_everybody_else_is_not_exempt(self):
        self.assertEqual(self.exemption_line("user tg 999"), "معافیت از سقف نرخ: معاف نیست")

    def test_the_id_spaces_of_the_platforms_are_kept_apart(self):
        self.assertEqual(self.exemption_line("user bale 111"), "معافیت از سقف نرخ: معاف نیست")

    def test_a_user_who_was_never_seen_still_shows_the_exemption(self):
        reply = self.ask("user tg 113")
        self.assertIn("از آخرین راه‌اندازی دیده نشده", reply)
        self.assertIn("معاف (فهرست معافیت)", reply)

    def test_the_user_reply_stays_right_to_left_friendly(self):
        self.populate()
        self.assert_rtl_friendly(self.ask("user tg 111"))

    def test_asking_about_exemptions_changes_no_counter(self):
        before = stats.snapshot().counters["ai_requests"], stats.snapshot().counters["rate_limit_blocks"]
        self.ask("user tg 111")
        self.ask("settings")
        after = stats.snapshot().counters["ai_requests"], stats.snapshot().counters["rate_limit_blocks"]
        self.assertEqual(before, after)

    def test_settings_counts_the_exempt_ids_per_platform_without_showing_them(self):
        reply = self.ask("settings")
        line = next(line for line in reply.splitlines() if "RATE_LIMIT_EXEMPT" in line)
        self.assertIn("تلگرام 3، بله 0", line)      # 111, 112 and 113: duplicates count once
        self.assertIn("تلگرام 1، بله 1", line)      # the admins, who are always exempt as well
        for hidden in ("111", "112", "113", str(ADMIN_TG), str(ADMIN_BALE)):
            self.assertNotIn(hidden, line)
        self.assert_rtl_friendly(reply)

    def test_settings_counts_follow_the_configuration(self):
        with mock.patch.object(config, "RATE_LIMIT_EXEMPT_BALE_IDS", [1, 2]), mock.patch.object(config, "RATE_LIMIT_EXEMPT_TELEGRAM_IDS", []):
            line = next(line for line in self.ask("settings").splitlines() if "RATE_LIMIT_EXEMPT" in line)
        self.assertIn("تلگرام 0، بله 2", line)

    def test_the_exempt_lists_are_not_changeable_from_the_panel(self):
        self.assertNotIn("RATE_LIMIT_EXEMPT_TELEGRAM_IDS", [setting.name for setting in admin.SETTINGS])
        self.assertNotIn("RATE_LIMIT_EXEMPT_BALE_IDS", [setting.name for setting in admin.SETTINGS])
        self.assertEqual(self.exemption_line("user tg 999"), "معافیت از سقف نرخ: معاف نیست")
        self.ask("unlimit tg 999")
        self.assertFalse(ratelimit.is_exempt(TG, 999))


if __name__ == "__main__":
    unittest.main()
