"""``/admin keys`` and ``/admin keys test fallback``: the last-resort provider's key, address and model are testable."""
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core import admin
from services import key_check
from services.key_pool import AUTH_FAILED, RATE_LIMITED, TRANSIENT, KeyPool

KEY = "Jm9@Q4xT-FALLBACK-GOLF-3318"


def reply(status):
    return lambda *a, **k: SimpleNamespace(status_code=status, headers={})


class FallbackKeyCheckTests(unittest.TestCase):
    def setUp(self):
        self.pool = KeyPool("fallback", lambda: [KEY])
        for patcher in (
            mock.patch.object(key_check.clients, "fallback_pool", self.pool),
            mock.patch.object(config, "FALLBACK_BASE_URL", "https://llm.example.test/v1"),
            mock.patch.object(config, "MODEL_FALLBACK", "small-model"),
            mock.patch.object(config, "FALLBACK_LABEL", "Mistral"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_it_is_one_of_the_providers(self):
        self.assertIn("fallback", key_check.PROVIDERS)
        self.assertIs(key_check.pool_of("fallback"), self.pool)

    def test_the_request_is_one_token_chat_call_with_the_key_only_in_the_header(self):
        seen = {}

        def post(url, json=None, headers=None, timeout=None):
            seen.update(url=url, json=json, headers=headers, timeout=timeout)
            return SimpleNamespace(status_code=200, headers={})

        with mock.patch.object(key_check.requests, "post", post):
            key_check._fallback_request(KEY)
        self.assertEqual(seen["url"], "https://llm.example.test/v1/chat/completions")
        self.assertEqual(seen["json"]["model"], "small-model")
        self.assertEqual(seen["json"]["max_tokens"], 1)
        self.assertEqual(seen["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertNotIn(KEY, seen["url"] + str(seen["json"]))
        self.assertEqual(seen["timeout"], key_check.TEST_TIMEOUT_SECONDS)

    def test_statuses_are_judged_like_real_calls(self):
        for status, expected in ((401, AUTH_FAILED), (403, AUTH_FAILED), (429, RATE_LIMITED), (502, TRANSIENT)):
            with self.subTest(status=status), mock.patch.object(key_check.requests, "post", reply(status)):
                result = key_check.check_keys("fallback")[0]
                self.assertEqual(result.failure.kind, expected)
                self.pool.reset_cooldowns()
        with mock.patch.object(key_check.requests, "post", reply(200)):
            result = key_check.check_keys("fallback")[0]
        self.assertEqual((result.failure, result.error), (None, None))

    def test_a_rejected_model_or_address_is_an_error_not_a_key_problem(self):
        for status in (400, 404, 422):
            with self.subTest(status=status), mock.patch.object(key_check.requests, "post", reply(status)):
                result = key_check.check_keys("fallback")[0]
                self.assertEqual((result.failure, result.error), (None, "ModelRejected"))
        self.assertEqual(len(self.pool.snapshot().cooling), 0)  # the key is not penalised for a wrong model name

    def test_an_address_that_is_not_https_is_never_called(self):
        with mock.patch.object(config, "FALLBACK_BASE_URL", "http://llm.example.test/v1"), \
                mock.patch.object(key_check.requests, "post", side_effect=AssertionError("network")):
            self.assertEqual(key_check.check_keys("fallback")[0].error, "BadBaseUrl")

    def test_the_panel_names_the_provider_and_explains_the_errors(self):
        with mock.patch.object(key_check.requests, "post", reply(404)):
            text = admin._keys_test("fallback")
        self.assertIn("سرویس Mistral (جایگزین نهایی):", text)
        self.assertIn("MODEL_FALLBACK", text)
        self.assertNotIn(KEY, text)
        status = admin._keys_status()
        self.assertIn("سرویس Mistral (جایگزین نهایی): 1 کلید", status)
        self.assertNotIn(KEY, status)

    def test_the_status_says_so_when_no_key_is_set(self):
        with mock.patch.object(key_check.clients, "fallback_pool", KeyPool("fallback", lambda: [])):
            self.assertIn("سرویس Mistral (جایگزین نهایی): کلیدی تنظیم نشده است", admin._keys_status())

    def test_the_command_accepts_the_new_provider_name(self):
        with mock.patch.object(key_check.requests, "post", reply(200)):
            self.assertIn("کلید 1: سالم (OK)", admin._keys(["test", "fallback"]))


if __name__ == "__main__":
    unittest.main()
