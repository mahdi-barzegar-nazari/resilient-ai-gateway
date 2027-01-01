"""``/admin selfcheck``: every probe, the report, and the command wiring. No test reaches a real service."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core import admin, selfcheck
from core.errors import ToolError
from core.selfcheck import FAIL, OK, SKIP, WARN, Check
from core.session import PLATFORM_TELEGRAM
from services import key_check, tts_service
from services.key_pool import AUTH_FAILED, RATE_LIMITED, Failure
from tests.helpers import BaseTestCase, FakeResponse, isolate_admin_state

TOKEN = "123456:ABC-secret-token-value"
SUPA_KEY = "sb_secret_TESTKEY1234567890"


def by_name(checks, fragment):
    found = [c for c in checks if fragment in c.name]
    assert found, f"no check named like {fragment!r}: {[c.name for c in checks]}"
    return found[0]


class Route:
    """A fake ``selfcheck._get``: answers by the end of the url; an Exception value is raised."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for suffix, answer in self.routes.items():
            if url.endswith(suffix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected url {url}")


def patched(**values):
    return [mock.patch.object(config, name, value) for name, value in values.items()]


class Case(BaseTestCase):
    def use(self, **values):
        for patcher in patched(**values):
            patcher.start()
            self.addCleanup(patcher.stop)


# ---------------------------------------------------------------- configuration
class ConfigCheckTests(Case):
    def test_allow_list_locked_open_partly_bad_and_fine(self):
        self.use(ALLOWED_USERS=[], ALLOWED_USERS_LOCKED=True)
        self.assertEqual(selfcheck._check_allow_list().status, FAIL)
        self.use(ALLOWED_USERS=[], ALLOWED_USERS_LOCKED=False)
        self.assertEqual(selfcheck._check_allow_list().status, WARN)
        self.use(ALLOWED_USERS=[1, 2], ALLOWED_USERS_LOCKED=False, ALLOWED_USERS_BAD_ENTRIES=1)
        self.assertEqual(selfcheck._check_allow_list().status, WARN)
        self.use(ALLOWED_USERS=[1, 2], ALLOWED_USERS_LOCKED=False, ALLOWED_USERS_BAD_ENTRIES=0)
        check = selfcheck._check_allow_list()
        self.assertEqual((check.status, check.detail), (OK, "2 کاربر"))

    def test_the_allow_list_check_never_prints_an_id(self):
        self.use(ALLOWED_USERS=[987654321], ALLOWED_USERS_LOCKED=False, ALLOWED_USERS_BAD_ENTRIES=0)
        self.assertNotIn("987654321", repr(selfcheck._check_allow_list()))

    def test_admins_warn_only_for_a_running_platform_without_admin_ids(self):
        self.use(TELEGRAM_BOT_TOKEN="t", BALE_BOT_TOKEN="", ADMIN_TELEGRAM_IDS=[], ADMIN_BALE_IDS=[])
        check = selfcheck._check_admins()
        self.assertEqual(check.status, WARN)
        self.assertIn("ADMIN_TELEGRAM_IDS", check.hint)
        self.assertNotIn("ADMIN_BALE_IDS", check.hint)
        self.use(ADMIN_TELEGRAM_IDS=[5])
        self.assertEqual(selfcheck._check_admins().status, OK)

    def test_admin_ids_are_counted_not_shown(self):
        self.use(TELEGRAM_BOT_TOKEN="t", ADMIN_TELEGRAM_IDS=[555111222], ADMIN_BALE_IDS=[])
        self.assertNotIn("555111222", repr(selfcheck._check_admins()))

    def test_timezone(self):
        self.use(REMINDER_TZ="Asia/Tehran")
        self.assertEqual(selfcheck._check_timezone().status, OK)
        self.use(REMINDER_TZ="Nowhere/Land")
        check = selfcheck._check_timezone()
        self.assertEqual(check.status, FAIL)
        self.assertIn("tzdata", check.hint)

    def test_urls_and_the_supabase_key_type(self):
        self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SUPA_KEY)
        self.assertEqual(selfcheck._check_urls().status, OK)
        self.use(SUPABASE_KEY="sb_publishable_abc")
        check = selfcheck._check_urls()
        self.assertEqual(check.status, FAIL)
        self.assertIn("publishable", check.detail)
        self.assertNotIn("sb_publishable_abc", repr(check))
        self.use(SUPABASE_URL="http://x.supabase.co", SUPABASE_KEY=SUPA_KEY)
        self.assertIn("https", selfcheck._check_urls().detail)

    def test_api_keys_configured(self):
        def pools(groq, gemini):
            totals = {"groq": groq, "gemini": gemini, "tavily": 0, "fallback": 0}
            return lambda provider: SimpleNamespace(snapshot=lambda: SimpleNamespace(total=totals[provider]))

        for groq, gemini, status in ((0, 0, FAIL), (2, 0, WARN), (0, 1, WARN), (1, 1, OK)):
            with self.subTest(groq=groq, gemini=gemini), mock.patch.object(key_check, "pool_of", pools(groq, gemini)):
                self.assertEqual(selfcheck._check_keys_configured().status, status)


# ---------------------------------------------------------------- the two bots
class BotChecksTests(Case):
    def me(self, username="my_bot"):
        return FakeResponse({"ok": True, "result": {"username": username}})

    def hook(self, url=""):
        return FakeResponse({"ok": True, "result": {"url": url}})

    def test_a_healthy_bot_is_one_ok_line_with_its_username(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        route = Route({"/getMe": self.me(), "/getWebhookInfo": self.hook("")})
        with mock.patch.object(selfcheck, "_get", route):
            checks = selfcheck._check_telegram()
        self.assertEqual([(c.status, c.detail) for c in checks], [(OK, "@my_bot")])
        self.assertTrue(route.calls[0][0].startswith("https://api.telegram.org/bot"))

    def test_bale_uses_the_bale_address(self):
        self.use(BALE_BOT_TOKEN=TOKEN)
        route = Route({"/getMe": self.me("bale_bot"), "/getWebhookInfo": self.hook("")})
        with mock.patch.object(selfcheck, "_get", route):
            checks = selfcheck._check_bale()
        self.assertEqual(checks[0].detail, "@bale_bot")
        self.assertTrue(route.calls[0][0].startswith(config.BALE_API_BASE))

    def test_a_missing_token_is_skipped_without_any_request(self):
        self.use(TELEGRAM_BOT_TOKEN="", BALE_BOT_TOKEN="")
        route = Route({})
        with mock.patch.object(selfcheck, "_get", route):
            self.assertEqual(selfcheck._check_telegram()[0].status, SKIP)
            self.assertEqual(selfcheck._check_bale()[0].status, SKIP)
        self.assertEqual(route.calls, [])

    def test_a_rejected_token_fails(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        with mock.patch.object(selfcheck, "_get", Route({"/getMe": FakeResponse({}, status=401)})):
            checks = selfcheck._check_telegram()
        self.assertEqual((checks[0].status, "401" in checks[0].detail), (FAIL, True))

    def test_an_unexpected_status_fails(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        with mock.patch.object(selfcheck, "_get", Route({"/getMe": FakeResponse({}, status=502)})):
            self.assertEqual(selfcheck._check_telegram()[0].detail, "HTTP 502")

    def test_a_network_error_shows_its_type_and_never_the_token(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        error = ConnectionError(f"https://api.telegram.org/bot{TOKEN}/getMe timed out")
        with mock.patch.object(selfcheck, "_get", Route({"/getMe": error})):
            checks = selfcheck._check_telegram()
        self.assertEqual(checks[0].status, FAIL)
        self.assertIn("ConnectionError", checks[0].detail)
        self.assertNotIn(TOKEN, repr(checks))

    def test_a_webhook_is_reported_because_it_fights_polling(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        route = Route({"/getMe": self.me(), "/getWebhookInfo": self.hook("https://example.com/hook")})
        with mock.patch.object(selfcheck, "_get", route):
            checks = selfcheck._check_telegram()
        self.assertEqual([c.status for c in checks], [OK, FAIL])
        self.assertIn("webhook", checks[1].name)
        self.assertNotIn("example.com", repr(checks))

    def test_a_failing_webhook_lookup_does_not_spoil_a_good_getme(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        route = Route({"/getMe": self.me(), "/getWebhookInfo": TimeoutError("x")})
        with mock.patch.object(selfcheck, "_get", route):
            self.assertEqual([c.status for c in selfcheck._check_telegram()], [OK])

    def test_a_garbled_getme_body_still_counts_as_reachable(self):
        self.use(TELEGRAM_BOT_TOKEN=TOKEN)
        broken = FakeResponse(None)
        broken.json = mock.Mock(side_effect=ValueError("no json"))
        with mock.patch.object(selfcheck, "_get", Route({"/getMe": broken, "/getWebhookInfo": self.hook("")})):
            self.assertEqual(selfcheck._check_telegram()[0].detail, "@?")


# ---------------------------------------------------------------- Supabase
class SupabaseChecksTests(Case):
    def setUp(self):
        super().setUp()
        self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SUPA_KEY, BRIDGE_ENABLED=True,
                 TELEGRAM_BOT_TOKEN=TOKEN, BALE_BOT_TOKEN=TOKEN)

    def run_with(self, answers):
        """``answers``: {table: status or (status, code) or Exception}; a ``repeat_rule`` read can be given as ``reminders.repeat``."""
        calls = []

        def fake_get(url, headers=None, params=None, **kwargs):
            calls.append((url, headers, params))
            table = url.rsplit("/", 1)[-1]
            key = f"{table}.repeat" if params and params.get("select") == "repeat_rule" else table
            answer = answers.get(key, answers.get(table, 200))
            if isinstance(answer, Exception):
                raise answer
            status, code = answer if isinstance(answer, tuple) else (answer, "")
            return FakeResponse({"code": code} if code else [], status=status)

        with mock.patch.object(selfcheck, "_get", fake_get):
            return selfcheck._supabase_checks(), calls

    def test_everything_fine(self):
        checks, calls = self.run_with({})
        self.assertEqual([c.status for c in checks], [OK, OK, OK, OK, OK])
        self.assertIn("ستون تکرار", by_name(checks, "reminders").detail)
        self.assertEqual(calls[0][1]["apikey"], SUPA_KEY)

    def test_a_missing_repeat_column_is_a_warning_with_the_fix(self):
        checks, _ = self.run_with({"reminders.repeat": 400})
        check = by_name(checks, "reminders")
        self.assertEqual(check.status, WARN)
        self.assertIn("alter table", check.hint)

    def test_a_missing_required_table_fails_and_an_optional_one_warns(self):
        checks, _ = self.run_with({"reminders": (404, "PGRST205"), "chat_settings": (404, "PGRST205"), "bridge_links": 404})
        self.assertEqual(by_name(checks, "reminders").status, FAIL)
        self.assertEqual(by_name(checks, "chat_settings").status, WARN)
        self.assertEqual(by_name(checks, "bridge_links").status, WARN)
        self.assertIn("docs/settings.md", by_name(checks, "chat_settings").hint)

    def test_a_missing_expenses_table_is_a_warning_that_names_its_doc(self):
        checks, _ = self.run_with({"expenses": (404, "PGRST205")})
        check = by_name(checks, "expenses")
        self.assertEqual(check.status, WARN)
        self.assertIn("docs/expenses.md", check.hint)

    def test_a_missing_notes_table_is_a_warning_that_names_its_doc(self):
        checks, _ = self.run_with({"notes": (404, "PGRST205")})
        check = by_name(checks, "notes")
        self.assertEqual(check.status, WARN)
        self.assertIn("docs/notes.md", check.hint)
        self.assertEqual(by_name(checks, "reminders").status, OK)

    def test_a_rejected_key_points_at_the_key_type(self):
        for status in (401, 403):
            with self.subTest(status=status):
                checks, _ = self.run_with({"reminders": status})
                check = by_name(checks, "reminders")
                self.assertEqual(check.status, FAIL)
                self.assertIn("secret", check.hint)

    def test_other_statuses_and_network_errors(self):
        checks, _ = self.run_with({"reminders": 500, "chat_settings": TimeoutError(f"{SUPA_KEY} timed out")})
        self.assertEqual(by_name(checks, "reminders").detail, "HTTP 500")
        timeout = by_name(checks, "chat_settings")
        self.assertEqual(timeout.status, FAIL)
        self.assertIn("TimeoutError", timeout.detail)
        self.assertNotIn(SUPA_KEY, repr(checks))

    def test_the_bridge_table_is_only_checked_when_the_bridge_can_run(self):
        for patch in ({"BRIDGE_ENABLED": False}, {"BALE_BOT_TOKEN": ""}, {"TELEGRAM_BOT_TOKEN": ""}):
            with self.subTest(patch=patch):
                self.use(**patch)
                checks, _ = self.run_with({})
                self.assertEqual(sorted(c.name for c in checks),
                                 ["Supabase: chat_settings", "Supabase: expenses", "Supabase: notes", "Supabase: reminders"])
                for name in patch:
                    self.use(**{name: TOKEN})

    def test_not_configured_is_a_warning_and_makes_no_request(self):
        for patch in ({"SUPABASE_URL": ""}, {"SUPABASE_KEY": ""}):
            with self.subTest(patch=patch):
                self.use(**patch)
                checks, calls = self.run_with({})
                self.assertEqual((len(checks), checks[0].status, calls), (1, WARN, []))
                self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SUPA_KEY)

    def test_a_non_https_url_fails_without_a_request(self):
        self.use(SUPABASE_URL="http://x.supabase.co")
        checks, calls = self.run_with({})
        self.assertEqual((checks[0].status, calls), (FAIL, []))


# ---------------------------------------------------------------- this machine
class MachineChecksTests(Case):
    def test_ffmpeg(self):
        with mock.patch.object(tts_service, "ffmpeg_path", return_value="/usr/bin/ffmpeg"):
            self.assertEqual(selfcheck._check_ffmpeg().status, OK)
        with mock.patch.object(tts_service, "ffmpeg_path", return_value=None):
            check = selfcheck._check_ffmpeg()
        self.assertEqual(check.status, WARN)
        self.assertIn("WAV", check.detail)

    def test_memory(self):
        for megabytes, status in ((120, OK), (399, OK), (400, WARN), (480, WARN)):
            with self.subTest(megabytes=megabytes), mock.patch.object(selfcheck, "_rss_megabytes", return_value=megabytes):
                check = selfcheck._check_memory()
                self.assertEqual(check.status, status)
                self.assertIn(str(megabytes), check.detail)

    def test_memory_that_cannot_be_read_is_skipped(self):
        with mock.patch.object(selfcheck, "_rss_megabytes", side_effect=OSError("no /proc")):
            self.assertEqual(selfcheck._check_memory().status, SKIP)

    def test_the_real_memory_reader_returns_a_positive_number_on_linux(self):
        try:
            value = selfcheck._rss_megabytes()
        except OSError:
            self.skipTest("no /proc on this machine")
        self.assertGreater(value, 0)

    def test_threads(self):
        def threads(*names):
            return [SimpleNamespace(name=name, is_alive=lambda: True) for name in names]

        self.use(BALE_BOT_TOKEN="b")
        with mock.patch.object(selfcheck.threading, "enumerate", return_value=threads("reminders", "bale-polling")):
            self.assertEqual(selfcheck._check_threads().status, OK)
        with mock.patch.object(selfcheck.threading, "enumerate", return_value=threads("reminders")):
            check = selfcheck._check_threads()
        self.assertEqual(check.status, FAIL)
        self.assertIn("بله", check.detail)
        with mock.patch.object(selfcheck.threading, "enumerate", return_value=threads("bale-polling")):
            self.assertIn("یادآور", selfcheck._check_threads().detail)

    def test_a_dead_thread_does_not_count(self):
        self.use(BALE_BOT_TOKEN="")
        dead = SimpleNamespace(name="reminders", is_alive=lambda: False)
        with mock.patch.object(selfcheck.threading, "enumerate", return_value=[dead]):
            self.assertEqual(selfcheck._check_threads().status, FAIL)

    def test_bale_polling_is_not_required_without_a_bale_token(self):
        self.use(BALE_BOT_TOKEN="")
        alive = [SimpleNamespace(name="reminders", is_alive=lambda: True)]
        with mock.patch.object(selfcheck.threading, "enumerate", return_value=alive):
            self.assertEqual(selfcheck._check_threads().status, OK)

    def test_durations(self):
        self.assertEqual(selfcheck._duration(59), "0 دقیقه")
        self.assertEqual(selfcheck._duration(3600 + 120), "1 ساعت 2 دقیقه")
        self.assertEqual(selfcheck._duration(2 * 86400 + 5 * 3600), "2 روز 5 ساعت 0 دقیقه")

    def test_errors_are_counted_and_point_at_the_errors_command(self):
        isolate_admin_state(self)
        self.assertEqual(selfcheck._check_recent_errors().status, OK)
        admin.stats.record_error("demo", RuntimeError("x"))
        check = selfcheck._check_recent_errors()
        self.assertEqual(check.status, WARN)
        self.assertIn("/admin errors", check.hint)

    def test_uptime_is_ok(self):
        isolate_admin_state(self)
        self.assertEqual(selfcheck._check_uptime().status, OK)

    def test_versions_list_python_and_every_requirement(self):
        text = selfcheck.versions_line()
        self.assertTrue(text.startswith("python 3."))
        for package in selfcheck.PACKAGES:
            self.assertIn(package, text)

    def test_a_package_that_is_not_installed_shows_a_question_mark(self):
        with mock.patch.object(selfcheck.importlib.metadata, "version", side_effect=selfcheck.importlib.metadata.PackageNotFoundError("x")):
            self.assertIn("groq: ?", selfcheck.versions_line())

    def test_every_requirement_is_listed_in_the_versions(self):
        with open("requirements.txt", encoding="utf-8") as handle:
            names = {line.split(">")[0].split("=")[0].strip().lower() for line in handle if line.strip() and not line.startswith("#")}
        self.assertEqual(names, {p.lower() for p in selfcheck.PACKAGES})


# ---------------------------------------------------------------- full mode
class FullChecksTests(Case):
    def results(self, *items):
        return lambda provider: list(items)

    def test_all_keys_good(self):
        good = [key_check.Result(0, None, None), key_check.Result(1, None, None)]
        with mock.patch.object(key_check, "check_keys", return_value=good):
            check = selfcheck._check_provider_keys("groq")
        self.assertEqual((check.status, check.detail), (OK, "2 از 2 کلید سالم"))

    def test_some_bad_keys_warn_and_name_the_key_by_position(self):
        rows = [key_check.Result(0, None, None), key_check.Result(1, Failure(RATE_LIMITED, 30), None)]
        with mock.patch.object(key_check, "check_keys", return_value=rows):
            check = selfcheck._check_provider_keys("gemini")
        self.assertEqual(check.status, WARN)
        self.assertIn("کلید 2", check.detail)
        self.assertIn(RATE_LIMITED, check.detail)

    def test_no_working_key_fails(self):
        rows = [key_check.Result(0, Failure(AUTH_FAILED, None), None)]
        with mock.patch.object(key_check, "check_keys", return_value=rows):
            self.assertEqual(selfcheck._check_provider_keys("groq").status, FAIL)

    def test_a_non_key_error_is_shown_by_its_name(self):
        rows = [key_check.Result(0, None, "ModelRejected")]
        with mock.patch.object(key_check, "check_keys", return_value=rows):
            check = selfcheck._check_provider_keys("fallback")
        self.assertEqual(check.status, FAIL)
        self.assertIn("ModelRejected", check.detail)

    def test_a_provider_without_keys_is_skipped(self):
        with mock.patch.object(key_check, "check_keys", return_value=[]):
            self.assertEqual(selfcheck._check_provider_keys("tavily").status, SKIP)

    def test_speech_ok(self):
        voice = tts_service.Voice(b"x" * 4096, "audio/ogg", "say.ogg", "voice", False)
        with mock.patch.object(tts_service, "make_voice", return_value=voice) as make:
            check = selfcheck._check_speech()
        self.assertEqual((check.status, "4" in check.detail), (OK, True))
        make.assert_called_once_with("سلام")

    def test_speech_without_ffmpeg_says_it_is_a_wav_file(self):
        voice = tts_service.Voice(b"x" * 2048, "audio/wav", "say.wav", "document", False)
        with mock.patch.object(tts_service, "make_voice", return_value=voice):
            self.assertIn("WAV", selfcheck._check_speech().detail)

    def test_speech_failures_show_the_user_safe_message_or_only_the_type(self):
        with mock.patch.object(tts_service, "make_voice", side_effect=ToolError("ساخت صدا با خطا روبه‌رو شد")):
            check = selfcheck._check_speech()
        self.assertEqual(check.status, FAIL)
        self.assertIn("ساخت صدا", check.detail)
        self.assertIn("Gemini TTS failed", check.hint)
        with mock.patch.object(tts_service, "make_voice", side_effect=RuntimeError(f"key {SUPA_KEY} bad")):
            check = selfcheck._check_speech()
        self.assertEqual(check.detail, "RuntimeError")
        self.assertNotIn(SUPA_KEY, repr(check))


# ---------------------------------------------------------------- running and reporting
class RunTests(Case):
    def test_a_job_that_raises_becomes_a_failure_with_only_the_type(self):
        def boom():
            raise ValueError(f"secret {SUPA_KEY}")

        with mock.patch.object(selfcheck, "_free_jobs", return_value=[boom, lambda: Check("g", "fine", OK, "x")]):
            checks = selfcheck.run()
        self.assertEqual(sorted(c.status for c in checks), [FAIL, OK])
        self.assertNotIn(SUPA_KEY, repr(checks))
        self.assertIn("ValueError", by_name(checks, "boom").detail)

    def test_a_job_may_return_one_check_or_a_list(self):
        jobs = [lambda: Check("g", "one", OK, ""), lambda: [Check("g", "two", OK, ""), Check("g", "three", WARN, "")]]
        with mock.patch.object(selfcheck, "_free_jobs", return_value=jobs):
            self.assertEqual(sorted(c.name for c in selfcheck.run()), ["one", "three", "two"])

    def test_a_job_that_hangs_is_reported_as_a_timeout_and_the_rest_still_arrive(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hang():
            release.wait(10)
            return Check("g", "late", OK, "")

        self.use_deadline = mock.patch.object(selfcheck, "CHECK_DEADLINE_SECONDS", 0.3)
        self.use_deadline.start()
        self.addCleanup(self.use_deadline.stop)
        started = time.monotonic()
        with mock.patch.object(selfcheck, "_free_jobs", return_value=[hang, lambda: Check("g", "quick", OK, "")]):
            checks = selfcheck.run()
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(by_name(checks, "quick").status, OK)
        self.assertIn("timeout", by_name(checks, "hang").detail)
        self.assertNotIn("late", [c.name for c in checks])

    def test_the_free_run_spends_no_quota(self):
        with mock.patch.object(key_check, "check_keys") as keys, mock.patch.object(tts_service, "make_voice") as voice, \
                mock.patch.object(selfcheck, "_free_jobs", return_value=[lambda: Check("g", "x", OK, "")]):
            selfcheck.run(full=False)
        keys.assert_not_called()
        voice.assert_not_called()

    def test_the_full_run_adds_every_provider_and_the_speech_check(self):
        with mock.patch.object(key_check, "check_keys", return_value=[]) as keys, \
                mock.patch.object(tts_service, "make_voice", side_effect=ToolError("x")) as voice, \
                mock.patch.object(selfcheck, "_free_jobs", return_value=[]):
            checks = selfcheck.run(full=True)
        self.assertEqual(sorted(call.args[0] for call in keys.call_args_list), sorted(key_check.PROVIDERS))
        voice.assert_called_once()
        self.assertEqual(len(checks), len(key_check.PROVIDERS) + 1)

    def test_a_real_run_with_everything_offline_completes_and_reports(self):
        isolate_admin_state(self)
        self.use(TELEGRAM_BOT_TOKEN="", BALE_BOT_TOKEN="", SUPABASE_URL="", SUPABASE_KEY="")
        with mock.patch.object(selfcheck, "_get", side_effect=AssertionError("no network expected")), \
                mock.patch.object(key_check, "check_keys") as keys, mock.patch.object(tts_service, "make_voice") as voice:
            text = selfcheck.report(selfcheck.run())
        keys.assert_not_called()      # the real list of free checks must not spend quota
        voice.assert_not_called()
        self.assertIn("نتیجه‌ی خودآزمایی", text)
        self.assertIn("نسخه‌ها", text)


class ReportTests(unittest.TestCase):
    CHECKS = [
        Check("a", "good one", OK, "fine"),
        Check("a", "bad one", FAIL, "broken", "do this"),
        Check("a", "meh one", WARN, "so-so", "maybe that"),
        Check("a", "off one", SKIP, "not set", "ignored hint"),
        Check("a", "good two", OK, "fine too", "ok hint stays hidden"),
    ]

    def test_summary_counts_and_order_problems_first(self):
        text = selfcheck.report(self.CHECKS)
        head = text.splitlines()[0]
        self.assertIn("2 سالم", head)
        self.assertIn("1 هشدار", head)
        self.assertIn("1 خطا", head)
        self.assertIn("1 ردشده", head)
        positions = [text.index(word) for word in ("bad one", "meh one", "good one", "off one")]
        self.assertEqual(positions, sorted(positions))

    def test_hints_only_for_problems(self):
        text = selfcheck.report(self.CHECKS)
        self.assertIn("do this", text)
        self.assertIn("maybe that", text)
        self.assertNotIn("ignored hint", text)
        self.assertNotIn("ok hint stays hidden", text)

    def test_the_summary_leaves_out_empty_counts(self):
        head = selfcheck.report([Check("a", "x", OK, "")]).splitlines()[0]
        self.assertEqual(head, selfcheck.RLM + "نتیجه‌ی خودآزمایی: 1 سالم")

    def test_the_full_hint_only_shows_in_the_free_report(self):
        self.assertIn("/admin selfcheck full", selfcheck.report(self.CHECKS))
        text = selfcheck.report(self.CHECKS, full=True)
        self.assertNotIn("/admin selfcheck full", text)
        self.assertIn("(کامل)", text)

    def test_a_secret_in_a_detail_is_masked(self):
        with mock.patch.object(config, "SUPABASE_KEY", SUPA_KEY):
            text = selfcheck.report([Check("a", "leaky", FAIL, f"oops {SUPA_KEY}")])
        self.assertNotIn(SUPA_KEY, text)
        self.assertIn("***", text)

    def test_a_long_report_is_cut_below_the_message_limit(self):
        many = [Check("a", f"item {i}", OK, "x" * 200) for i in range(60)]
        text = selfcheck.report(many)
        self.assertLessEqual(len(text), selfcheck.REPORT_MAX_CHARS)
        self.assertTrue(text.endswith("…"))

    def test_a_command_never_sits_inside_a_persian_line(self):
        text = selfcheck.report(self.CHECKS) + "\n" + selfcheck.USAGE
        for line in text.splitlines():
            if "`/" in line:
                self.assertTrue(line.startswith("`/") and line.endswith("`"), line)


# ---------------------------------------------------------------- the command
class CommandTests(Case):
    def setUp(self):
        super().setUp()
        isolate_admin_state(self, telegram_admins=[7])
        patcher = mock.patch.object(selfcheck, "run", return_value=[Check("g", "demo", OK, "fine")])
        self.run_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, text, user=7, chat="private"):
        return admin.handle(PLATFORM_TELEGRAM, user, chat, text)

    def test_the_admin_gets_the_free_report(self):
        reply = self.ask("/admin selfcheck")
        self.assertIn("demo", reply)
        self.run_mock.assert_called_once_with(full=False)

    def test_full_runs_the_full_level(self):
        self.ask("/admin selfcheck full")
        self.run_mock.assert_called_once_with(full=True)

    def test_full_is_case_insensitive(self):
        self.ask("/admin selfcheck FULL")
        self.run_mock.assert_called_once_with(full=True)

    def test_bad_arguments_get_the_usage_and_run_nothing(self):
        for text in ("/admin selfcheck x", "/admin selfcheck full more"):
            with self.subTest(text=text):
                self.assertEqual(self.ask(text), selfcheck.USAGE)
        self.run_mock.assert_not_called()

    def test_strangers_and_group_chats_get_silence(self):
        self.assertIsNone(self.ask("/admin selfcheck", user=8))
        self.assertIsNone(self.ask("/admin selfcheck", chat="group"))
        self.run_mock.assert_not_called()

    def test_the_command_is_in_the_admin_command_list(self):
        self.assertIn("`/admin selfcheck [full]`", "\n".join(admin.COMMAND_LIST))
        self.assertIn("selfcheck", admin.COMMANDS)

    def test_a_crash_inside_a_check_never_escapes(self):
        self.run_mock.side_effect = RuntimeError("boom")
        self.assertEqual(self.ask("/admin selfcheck"), admin.GENERIC_FAILURE)


if __name__ == "__main__":
    unittest.main()
