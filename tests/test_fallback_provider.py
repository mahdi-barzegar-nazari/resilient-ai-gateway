"""The third, last-resort provider: an OpenAI-compatible chat API (OpenRouter's free router by default)."""
import unittest
from unittest import mock

import requests

import config
from core.prompts import FAILOVER_NOTE_TO_FALLBACK, FAILOVER_NOTE_TO_GEMINI, FAILOVER_NOTE_TO_GROQ
from services import ai_router as router
from services import clients
from services.clients import ProviderError, build_fallback_chat
from services.key_pool import KeyPool
from tests.test_ai_router import RouterTestCase
from utils.security import redact_secrets


def chat_json(text="FALLBACK-ANSWER", finish="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


class FakeResponse:
    def __init__(self, data=None, status=200, headers=None):
        self.data, self.status_code, self.headers = data, status, headers or {}
        self.response = self

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self.data


class FakeHttp:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def make_chat(http, keys=("k1",)):
    return build_fallback_chat(list(keys), "https://openrouter.ai/api/v1", 30, KeyPool("fallback", lambda: list(keys)), http=http)


class FallbackClientTests(unittest.TestCase):
    def test_request_shape(self):
        http = FakeHttp(FakeResponse(chat_json()))
        out = make_chat(http)(model="openrouter/free", messages=[{"role": "user", "content": "hi"}], max_tokens=50)
        self.assertEqual(clients._fallback_text(out), "FALLBACK-ANSWER")
        url, kwargs = http.calls[0]
        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer k1")
        self.assertEqual(kwargs["json"]["model"], "openrouter/free")
        self.assertEqual(kwargs["timeout"], 30)

    def test_a_rate_limited_key_rotates_to_the_next(self):
        http = FakeHttp(FakeResponse(status=429), FakeResponse(chat_json("OK")))
        out = make_chat(http, keys=("k1", "k2"))(model="m", messages=[])
        self.assertEqual(clients._fallback_text(out), "OK")
        self.assertEqual([c[1]["headers"]["Authorization"] for c in http.calls], ["Bearer k1", "Bearer k2"])

    def test_an_error_inside_a_200_answer_is_raised_with_its_code(self):
        http = FakeHttp(FakeResponse({"error": {"code": 429, "message": "free models per day"}}),
                        FakeResponse(chat_json("OK")))
        self.assertEqual(clients._fallback_text(make_chat(http, keys=("k1", "k2"))(model="m", messages=[])), "OK")  # rotated: 429
        single = FakeHttp(FakeResponse({"error": {"code": 502, "message": "upstream"}}))
        with self.assertRaises(ProviderError) as ctx:
            make_chat(single)(model="m", messages=[])
        self.assertEqual(ctx.exception.status_code, 502)

    def test_an_empty_answer_rotates(self):
        http = FakeHttp(FakeResponse(chat_json("")), FakeResponse(chat_json("OK")))
        self.assertEqual(clients._fallback_text(make_chat(http, keys=("k1", "k2"))(model="m", messages=[])), "OK")

    def test_a_400_is_not_retried(self):
        http = FakeHttp(FakeResponse(status=400), FakeResponse(chat_json("OK")))
        with self.assertRaises(requests.HTTPError):
            make_chat(http, keys=("k1", "k2"))(model="m", messages=[])
        self.assertEqual(len(http.calls), 1)

    def test_text_and_cap_helpers_tolerate_garbage(self):
        for bad in (None, {}, {"choices": []}, {"choices": [{"message": {"content": None}}]}, "x"):
            self.assertEqual(clients._fallback_text(bad), "")
            self.assertFalse(clients.fallback_hit_cap(bad))
        self.assertTrue(clients.fallback_hit_cap(chat_json("", "length")))


class CallFallbackTests(unittest.TestCase):
    def setUp(self):
        self.chat = mock.Mock(return_value=chat_json("  جواب  "))
        patcher = mock.patch.object(clients, "fallback_chat", self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_request_and_answer(self):
        out = router.call_fallback("سؤال", "SYS", [{"role": "user", "content": "قبلی"}])
        self.assertEqual(out, "جواب")
        kwargs = self.chat.call_args.kwargs
        self.assertEqual(kwargs["model"], config.MODEL_FALLBACK)
        self.assertEqual([m["role"] for m in kwargs["messages"]], ["system", "user", "user"])
        self.assertEqual(kwargs["messages"][-1]["content"], "سؤال")
        self.assertEqual(kwargs["max_tokens"], config.FALLBACK_MAX_TOKENS)

    def test_output_caps_per_mode(self):
        router.call_fallback("q", "s", [], is_exam=True)
        self.assertEqual(self.chat.call_args.kwargs["max_tokens"], 600)
        router.call_fallback("q", "s", [], is_long=True)
        self.assertEqual(self.chat.call_args.kwargs["max_tokens"], config.LONG_MODE_MAX_TOKENS)

    def test_empty_and_capped_answers_raise(self):
        self.chat.return_value = chat_json("")
        with self.assertRaisesRegex(RuntimeError, "خالی"):
            router.call_fallback("q", "s", [])
        self.chat.return_value = chat_json("", "length")
        with self.assertRaisesRegex(RuntimeError, "سقف"):
            router.call_fallback("q", "s", [])

    def test_a_cut_answer_is_returned(self):
        self.chat.return_value = chat_json("نیمه", "length")
        self.assertEqual(router.call_fallback("q", "s", []), "نیمه")

    def test_not_configured(self):
        with mock.patch.object(clients, "fallback_chat", None), self.assertRaises(RuntimeError):
            router.call_fallback("q", "s", [])


class RouterWithFallbackTests(RouterTestCase):
    def setUp(self):
        super().setUp()
        self.fallback_calls = []
        self.fallback_behavior = lambda: "FALLBACK-ANSWER"

        def fake_fallback(user_text, sys_prompt, history, is_exam=False, is_long=False):
            self.fallback_calls.append({"text": user_text, "is_exam": is_exam})
            return self.fallback_behavior()

        for patcher in (mock.patch.object(router, "call_fallback", fake_fallback),
                        mock.patch.object(clients, "fallback_chat", object()),
                        mock.patch.object(config, "FALLBACK_LABEL", "OpenRouter")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, **kwargs):
        served_by = []
        answer, note = router.process_ai_query("سلام", served_by=served_by, **kwargs)
        return answer, note, served_by

    def test_not_used_while_a_main_provider_answers(self):
        self.assertEqual(self.ask(model_name=config.MODEL_FAST)[0], "GROQ-ANSWER")
        self.groq_behavior = self.failing()
        self.assertEqual(self.ask(model_name=config.MODEL_FAST)[0], "GEMINI-ANSWER")
        self.assertEqual(self.fallback_calls, [])

    def test_used_after_both_main_providers_failed(self):
        self.groq_behavior = self.failing()
        self.gemini_behavior = self.failing()
        answer, note, served = self.ask(model_name=config.MODEL_FAST)
        self.assertEqual((answer, served), ("FALLBACK-ANSWER", ["OpenRouter"]))
        self.assertEqual(note, FAILOVER_NOTE_TO_FALLBACK.format(label="OpenRouter"))
        self.assertEqual(len(self.groq_calls), 1)
        self.assertEqual(len(self.gemini_calls), 1)

    def test_the_gemini_first_path_ends_in_the_fallback_too(self):
        self.groq_behavior = self.failing()
        self.gemini_behavior = self.failing()
        self.assertEqual(self.ask(model_name=config.MODEL_GEMINI)[0], "FALLBACK-ANSWER")

    def test_the_note_names_the_provider_that_actually_answered(self):
        self.groq_behavior = self.failing()
        self.assertEqual(self.ask(model_name=config.MODEL_FAST)[1], FAILOVER_NOTE_TO_GEMINI)
        self.groq_behavior = lambda *a, **k: "GROQ-ANSWER"
        self.gemini_behavior = self.failing()
        self.assertEqual(self.ask(model_name=config.MODEL_GEMINI)[1], FAILOVER_NOTE_TO_GROQ)

    def test_no_note_in_exam_mode_and_the_same_prompt_is_replayed(self):
        self.groq_behavior = self.failing()
        self.gemini_behavior = self.failing()
        with mock.patch.object(router, "with_web_context", return_value="ENRICHED"):
            answer, note, _ = self.ask(model_name=config.MODEL_FAST, is_exam=True)
        self.assertEqual((answer, note), ("FALLBACK-ANSWER", ""))
        self.assertEqual(self.fallback_calls[0]["text"], "ENRICHED")
        self.assertTrue(self.fallback_calls[0]["is_exam"])

    def test_one_main_provider_plus_the_fallback(self):
        self.groq_behavior = self.failing()
        with mock.patch.object(clients, "gemini_client", None):
            answer, note, served = self.ask(model_name=config.MODEL_FAST)
        self.assertEqual((answer, served), ("FALLBACK-ANSWER", ["OpenRouter"]))
        self.assertEqual(note, FAILOVER_NOTE_TO_FALLBACK.format(label="OpenRouter"))

    def test_the_fallback_alone_answers_without_a_note(self):
        with mock.patch.object(clients, "groq_client", None), mock.patch.object(clients, "gemini_client", None):
            answer, note, served = self.ask(model_name=config.MODEL_FAST)
        self.assertEqual((answer, note, served), ("FALLBACK-ANSWER", "", ["OpenRouter"]))

    def test_every_provider_failing_reports_all_three(self):
        self.groq_behavior = self.failing("g-error")
        self.gemini_behavior = self.failing("m-error")
        self.fallback_behavior = self.failing("f-error")
        with self.assertRaises(RuntimeError) as ctx:
            self.ask(model_name=config.MODEL_FAST)
        text = str(ctx.exception)
        positions = [text.index(w) for w in ("Groq", "Gemini", "OpenRouter")]
        self.assertEqual(positions, sorted(positions))  # in the order they were tried
        for part in ("g-error", "m-error", "f-error"):
            self.assertIn(part, text)

    def test_failovers_are_counted_per_hop(self):
        self.groq_behavior = self.failing()
        self.gemini_behavior = self.failing()
        with mock.patch.object(router.stats, "record_failover") as record:
            self.ask(model_name=config.MODEL_FAST)
        self.assertEqual([c.args[0] for c in record.call_args_list], ["groq→gemini", "gemini→fallback"])

    def test_images_never_go_to_the_fallback(self):
        self.gemini_behavior = self.failing()
        with self.assertRaises(RuntimeError):
            router.process_ai_query("q", image={"data": b"x", "mime": "image/png"})
        self.assertEqual(self.fallback_calls, [])

    def test_unconfigured_message_considers_the_fallback(self):
        with mock.patch.object(clients, "groq_client", None), mock.patch.object(clients, "gemini_client", None), \
                mock.patch.object(clients, "fallback_chat", None):
            self.assertIn("پیکربندی نشده", router.process_ai_query("q")[0])


class FallbackConfigTests(unittest.TestCase):
    def test_keys_merge_like_the_other_providers(self):
        with mock.patch.object(config, "FALLBACK_API_KEY", "a"), mock.patch.object(config, "FALLBACK_API_KEYS", ["b", "a"]):
            self.assertEqual(config.api_keys("fallback"), ["a", "b"])

    def test_keys_are_redacted(self):
        with mock.patch.object(config, "FALLBACK_API_KEY", "sk-or-SECRET1"), \
                mock.patch.object(config, "FALLBACK_API_KEYS", ["sk-or-SECRET2"]):
            self.assertEqual(redact_secrets("x sk-or-SECRET1 y sk-or-SECRET2"), "x *** y ***")

    def test_defaults_point_at_openrouters_free_router(self):
        self.assertTrue(config.FALLBACK_BASE_URL.startswith("https://"))
        self.assertEqual(config.MODEL_FALLBACK, "openrouter/free")
