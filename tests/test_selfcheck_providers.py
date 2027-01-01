"""Selfcheck: free key and model-name checks, the Supabase write test, and right-to-left lines in the report."""
from unittest import mock

import config
from core import selfcheck
from core.selfcheck import FAIL, OK, RLM, SKIP, WARN, Check
from tests.helpers import FakeResponse
from tests.test_selfcheck import Case, by_name

GOOD, BAD = "key-good-1111", "key-bad-2222"
SECRET_KEY = "sb_secret_TESTKEY1234567890"


def keys_of(**by_provider):
    table = {"groq": [], "gemini": [], "tavily": [], "fallback": []}
    table.update(by_provider)
    return mock.patch.object(config, "api_keys", lambda provider: list(table[provider]))


def models(*ids):
    return FakeResponse({"data": [{"id": i} for i in ids]})


class Recorder:
    """A fake ``selfcheck._get``: ``answer(url, headers, params)`` returns a response or raises."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, url, headers=None, params=None, **kwargs):
        self.calls.append((url, headers or {}, params))
        return self.answer(url, headers or {}, params)


# ---------------------------------------------------------------- Groq
class GroqTests(Case):
    def setUp(self):
        super().setUp()
        self.use(MODEL_FAST="fast-model", MODEL_SMART="smart-model")

    def run_groq(self, answer, keys=(GOOD,)):
        recorder = Recorder(answer)
        with keys_of(groq=keys), mock.patch.object(selfcheck, "_get", recorder):
            return selfcheck._check_groq(), recorder

    def test_good_keys_and_model_names(self):
        checks, recorder = self.run_groq(lambda *a: models("fast-model", "smart-model", "whisper"), keys=(GOOD, "key-2"))
        self.assertEqual([(c.status, c.detail) for c in checks][0], (OK, "2 از 2 کلید معتبر"))
        self.assertEqual(checks[1].status, OK)
        self.assertEqual(len(recorder.calls), 2)
        self.assertTrue(all(call[1]["Authorization"].startswith("Bearer ") for call in recorder.calls))
        self.assertEqual(recorder.calls[0][0], selfcheck.GROQ_MODELS_URL)

    def test_a_missing_model_name_fails_and_shows_real_names(self):
        checks, _ = self.run_groq(lambda *a: models("fast-model", "other-a", "other-b"))
        check = by_name(checks, "نام مدل")
        self.assertEqual(check.status, FAIL)
        self.assertIn("MODEL_SMART ✗ smart-model", check.detail)
        self.assertIn("MODEL_FAST ✓", check.detail)
        self.assertIn("other-a", check.hint)
        self.assertIn("MODEL_FAST یا MODEL_SMART", check.hint)

    def test_one_invalid_key_is_a_warning_named_by_position_only(self):
        def answer(url, headers, params):
            return FakeResponse({}, status=401) if BAD in headers["Authorization"] else models("fast-model", "smart-model")

        checks, _ = self.run_groq(answer, keys=(GOOD, BAD))
        self.assertEqual(checks[0].status, WARN)
        self.assertIn("کلید 2: نامعتبر", checks[0].detail)
        self.assertNotIn(BAD, repr(checks))
        self.assertEqual(checks[1].status, OK)      # the good key still validates the model names

    def test_no_valid_key_fails_and_skips_the_model_check(self):
        checks, _ = self.run_groq(lambda *a: FakeResponse({}, status=401))
        self.assertEqual([c.status for c in checks], [FAIL])
        self.assertIn("دوباره بسازید", checks[0].hint)

    def test_rate_limit_and_other_statuses_and_network_errors(self):
        def answer(url, headers, params):
            return {"k1": FakeResponse({}, status=429), "k2": FakeResponse({}, status=500)}.get(headers["Authorization"][7:]) \
                or (_ for _ in ()).throw(TimeoutError(f"{headers['Authorization']} timed out"))

        checks, _ = self.run_groq(answer, keys=("k1", "k2", "k3"))
        detail = checks[0].detail
        self.assertIn("کلید 1: محدودیت نرخ", detail)
        self.assertIn("کلید 2: HTTP 500", detail)
        self.assertIn("کلید 3: TimeoutError", detail)
        self.assertNotIn("k3", detail.replace("کلید 3", ""))

    def test_no_keys_means_skip_and_no_request(self):
        checks, recorder = self.run_groq(lambda *a: None, keys=())
        self.assertEqual((checks[0].status, recorder.calls), (SKIP, []))

    def test_an_answer_without_a_model_list_adds_no_model_check(self):
        checks, _ = self.run_groq(lambda *a: FakeResponse({"unexpected": 1}))
        self.assertEqual(len(checks), 1)


# ---------------------------------------------------------------- Gemini
class GeminiTests(Case):
    def setUp(self):
        super().setUp()
        self.use(MODEL_GEMINI="gemini-x", MODEL_TTS="gemini-tts-x")

    def run_gemini(self, models_status=None, key_status=None, keys=(GOOD,)):
        models_status, key_status = models_status or {}, key_status or {}

        def answer(url, headers, params):
            key = headers["x-goog-api-key"]
            if url == selfcheck.GEMINI_MODELS_URL:
                return FakeResponse({}, status=key_status.get(key, 200))
            return FakeResponse({}, status=models_status.get(url.rsplit("/", 1)[-1], 200))

        recorder = Recorder(answer)
        with keys_of(gemini=keys), mock.patch.object(selfcheck, "_get", recorder):
            return selfcheck._check_gemini(), recorder

    def test_everything_good(self):
        checks, recorder = self.run_gemini()
        self.assertEqual([c.status for c in checks], [OK, OK])
        self.assertTrue(all(call[1]["x-goog-api-key"] == GOOD for call in recorder.calls))
        self.assertEqual(recorder.calls[0][2], {"pageSize": "1"})

    def test_a_wrong_tts_model_name_is_the_failure_we_want_to_see(self):
        checks, _ = self.run_gemini(models_status={"gemini-tts-x": 404})
        check = by_name(checks, "نام مدل")
        self.assertEqual(check.status, FAIL)
        self.assertIn("MODEL_TTS ✗ gemini-tts-x", check.detail)
        self.assertIn("MODEL_GEMINI ✓", check.detail)
        self.assertIn("ai.google.dev", check.hint)

    def test_invalid_keys_are_found_and_model_lookups_use_a_working_key(self):
        checks, recorder = self.run_gemini(key_status={BAD: 400}, keys=(BAD, GOOD))
        self.assertEqual(checks[0].status, WARN)
        self.assertIn("کلید 1: نامعتبر", checks[0].detail)
        lookups = [call for call in recorder.calls if call[0] != selfcheck.GEMINI_MODELS_URL]
        self.assertEqual(len(lookups), 2)
        self.assertTrue(all(call[1]["x-goog-api-key"] == GOOD for call in lookups))

    def test_all_keys_invalid_means_no_model_requests(self):
        checks, recorder = self.run_gemini(key_status={BAD: 403}, keys=(BAD,))
        self.assertEqual([c.status for c in checks], [FAIL])
        self.assertEqual(len(recorder.calls), 1)

    def test_a_models_prefix_is_removed_and_an_odd_name_is_refused_without_a_request(self):
        self.use(MODEL_GEMINI="models/gemini-x", MODEL_TTS="../../etc")
        checks, recorder = self.run_gemini()
        urls = [call[0] for call in recorder.calls]
        self.assertIn(f"{selfcheck.GEMINI_MODELS_URL}/gemini-x", urls)
        self.assertFalse(any("etc" in url for url in urls))
        self.assertEqual(by_name(checks, "نام مدل").status, FAIL)

    def test_an_unclear_answer_is_only_a_warning(self):
        checks, _ = self.run_gemini(models_status={"gemini-x": 500})
        self.assertEqual(by_name(checks, "نام مدل").status, WARN)

    def test_no_keys_skip(self):
        checks, recorder = self.run_gemini(keys=())
        self.assertEqual((checks[0].status, recorder.calls), (SKIP, []))


# ---------------------------------------------------------------- the fallback provider
class FallbackTests(Case):
    def setUp(self):
        super().setUp()
        self.use(FALLBACK_BASE_URL="https://api.example.ai/v1/", MODEL_FALLBACK="small-model", FALLBACK_LABEL="Mistral")

    def run_fallback(self, answer, keys=(GOOD,)):
        recorder = Recorder(answer)
        with keys_of(fallback=keys), mock.patch.object(selfcheck, "_get", recorder):
            return selfcheck._check_fallback(), recorder

    def test_good_key_and_listed_model(self):
        checks, recorder = self.run_fallback(lambda *a: models("small-model", "big"))
        self.assertEqual([c.status for c in checks], [OK, OK])
        self.assertEqual(recorder.calls[0][0], "https://api.example.ai/v1/models")
        self.assertIn("Mistral", checks[0].name)

    def test_an_unlisted_model_is_only_a_warning(self):
        checks, _ = self.run_fallback(lambda *a: models("big"))
        self.assertEqual(by_name(checks, "نام مدل").status, WARN)

    def test_a_service_without_a_model_list_is_skipped_not_failed(self):
        for status in (404, 405):
            with self.subTest(status=status):
                checks, _ = self.run_fallback(lambda *a, code=status: FakeResponse({}, status=code))
                self.assertEqual([c.status for c in checks], [SKIP])
                self.assertNotIn("`/", checks[0].detail)      # no command in the middle of a Persian line

    def test_a_rejected_key_fails(self):
        checks, _ = self.run_fallback(lambda *a: FakeResponse({}, status=401))
        self.assertEqual(checks[0].status, FAIL)

    def test_a_non_https_base_fails_without_a_request(self):
        self.use(FALLBACK_BASE_URL="http://api.example.ai/v1")
        checks, recorder = self.run_fallback(lambda *a: None)
        self.assertEqual((checks[0].status, recorder.calls), (FAIL, []))

    def test_no_keys_skip(self):
        checks, recorder = self.run_fallback(lambda *a: None, keys=())
        self.assertEqual((checks[0].status, recorder.calls), (SKIP, []))


# ---------------------------------------------------------------- the Supabase write test
class SupabaseWriteTests(Case):
    def setUp(self):
        super().setUp()
        self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SECRET_KEY)

    def run_write(self, post=201, delete=204, post_error=None, delete_error=None, post_code=""):
        calls = []

        def fake_send(method, url, headers=None, params=None, json=None, **kwargs):
            calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json})
            error = post_error if method == "POST" else delete_error
            if error:
                raise error
            status = post if method == "POST" else delete
            return FakeResponse({"code": post_code} if post_code else {}, status=status)

        with mock.patch.object(selfcheck, "_send", fake_send):
            return selfcheck._check_supabase_write(), calls

    def test_write_then_delete(self):
        check, calls = self.run_write()
        self.assertEqual(check.status, OK)
        self.assertEqual([c["method"] for c in calls], ["POST", "DELETE"])
        post, delete = calls
        self.assertEqual(post["json"], {"platform": "selfcheck", "chat_id": 0, "data": {}})
        self.assertEqual(post["params"], {"on_conflict": "platform,chat_id"})
        self.assertIn("merge-duplicates", post["headers"]["Prefer"])
        self.assertEqual(delete["params"], {"platform": "eq.selfcheck", "chat_id": "eq.0"})
        self.assertEqual(post["headers"]["apikey"], SECRET_KEY)

    def test_the_sentinel_platform_is_ignored_by_the_real_settings_loader(self):
        from services.settings_store import SupabaseSettingsStore
        rows = [{"platform": selfcheck.SENTINEL_PLATFORM, "chat_id": 0, "data": {}}]

        class Http:
            def request(self, *args, **kwargs):
                return FakeResponse(rows)

        self.assertEqual(SupabaseSettingsStore("https://x.supabase.co", SECRET_KEY, session=Http()).load_all(), {})

    def test_not_configured_is_skipped_without_requests(self):
        for patch in ({"SUPABASE_URL": ""}, {"SUPABASE_KEY": ""}, {"SUPABASE_URL": "http://x.supabase.co"}):
            with self.subTest(patch=patch):
                self.use(**patch)
                check, calls = self.run_write()
                self.assertEqual((check.status, calls), (SKIP, []))
                self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SECRET_KEY)

    def test_a_missing_table_is_skipped_and_nothing_is_deleted(self):
        check, calls = self.run_write(post=404)
        self.assertEqual((check.status, len(calls)), (SKIP, 1))

    def test_a_missing_grant_gets_the_sql_hint_and_no_delete(self):
        check, calls = self.run_write(post=403, post_code="42501")
        self.assertEqual((check.status, len(calls)), (FAIL, 1))
        self.assertIn("grant", check.hint)

    def test_a_rejected_key_points_at_the_key_type(self):
        check, _ = self.run_write(post=401)
        self.assertEqual(check.status, FAIL)
        self.assertIn("secret", check.hint)

    def test_a_network_error_shows_only_the_type(self):
        check, calls = self.run_write(post_error=TimeoutError(f"{SECRET_KEY} timed out"))
        self.assertEqual(check.status, FAIL)
        self.assertIn("TimeoutError", check.detail)
        self.assertNotIn(SECRET_KEY, repr(check))
        self.assertEqual(len(calls), 1)

    def test_a_failed_cleanup_is_a_harmless_warning(self):
        for kwargs in ({"delete": 500}, {"delete_error": ConnectionError("x")}):
            with self.subTest(kwargs=kwargs):
                check, calls = self.run_write(**kwargs)
                self.assertEqual((check.status, len(calls)), (WARN, 2))
                self.assertIn("بی‌ضرر", check.hint)


class TableGrantHintTests(Case):
    def test_a_read_refused_with_code_42501_names_the_missing_grant(self):
        self.use(SUPABASE_URL="https://x.supabase.co", SUPABASE_KEY=SECRET_KEY)

        def fake_get(url, headers=None, params=None, **kwargs):
            return FakeResponse({"code": "42501"}, status=403)

        with mock.patch.object(selfcheck, "_get", fake_get):
            check = selfcheck._check_supabase_table("reminders", "x", True)
        self.assertEqual(check.status, FAIL)
        self.assertIn("grant", check.hint)
        self.assertNotIn("publishable", check.hint)


# ---------------------------------------------------------------- right-to-left lines
class RtlReportTests(Case):
    CHECKS = [Check("a", "ffmpeg", OK, "ویس OK"), Check("a", "Supabase: x", FAIL, "جدول نیست", "SQL را اجرا کنید:\n`/admin errors`"),
              Check("a", "Groq: کلیدها", WARN, "1 از 2", "x")]

    def lines(self):
        return selfcheck.report(self.CHECKS).split("\n")

    def test_every_persian_or_mixed_line_starts_with_the_mark(self):
        text = selfcheck.report(self.CHECKS)
        body = text.split("نسخه‌ها:")[0]
        for line in body.split("\n"):
            if line.strip() and not line.startswith("`/"):
                self.assertTrue(line.startswith(RLM), repr(line))

    def test_command_lines_stay_left_to_right(self):
        commands = [line for line in self.lines() if "`/" in line]
        self.assertTrue(commands)
        for line in commands:
            self.assertTrue(line.startswith("`/"), repr(line))

    def test_the_version_block_is_data_and_stays_left_to_right(self):
        text = selfcheck.report(self.CHECKS)
        heading, _, versions = text.partition("نسخه‌ها:\n")
        self.assertTrue(heading.endswith(RLM))
        for line in versions.split("\n"):
            self.assertFalse(line.startswith(RLM), repr(line))
        self.assertIn("python 3.", versions)

    def test_a_line_that_begins_with_a_latin_word_is_covered(self):
        self.assertIn(RLM + "✅ ffmpeg:", selfcheck.report(self.CHECKS))

    def test_the_mark_is_invisible_to_the_redaction_and_length_rules(self):
        self.assertLessEqual(len(selfcheck.report(self.CHECKS)), selfcheck.REPORT_MAX_CHARS)

    def test_the_new_checks_are_part_of_the_free_run(self):
        jobs = selfcheck._free_jobs()
        for job in (selfcheck._check_groq, selfcheck._check_gemini, selfcheck._check_fallback, selfcheck._check_supabase_write):
            self.assertIn(job, jobs)
