"""Output-token caps (cost guard): Gemini caps per mode, answers cut off at a cap, and the settings that tune them.

Everything is offline. The provider SDK clients are replaced by fakes that record the request they were given, so a test can
read the cap that would have been sent. ``services/truncation.py`` and the key-pool empty-answer checks are covered here too,
because a cap that is hit is what they exist for.
"""
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core.prompts import FAILOVER_NOTE_TO_GEMINI, FAILOVER_NOTE_TO_GROQ
from services import ai_router as router
from services import clients, search_planner, truncation
from services.key_pool import KeyPool
from tests.helpers import FakeClock, ReloadedConfig, pin_rotation_settings

PDF = {"data": b"%PDF-1.4", "mime": "application/pdf"}
IMAGE = {"data": b"\xff\xd8", "mime": "image/jpeg"}
CUT_MESSAGE = "سقف خروجی"  # the clear error of an answer that used its whole cap before any visible text


def gemini_response(text, finish=None):
    candidates = [SimpleNamespace(finish_reason=finish)] if finish is not None else []
    return SimpleNamespace(text=text, candidates=candidates)


def groq_response(text, finish=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)])


def fake_gemini(*responses):
    """``(client, generate_content mock)``; the responses are played in order, the last one repeats."""
    generate = mock.Mock(side_effect=lambda **kwargs: responses[min(generate.call_count - 1, len(responses) - 1)])
    return SimpleNamespace(models=SimpleNamespace(generate_content=generate)), generate


def fake_groq(*responses):
    create = mock.Mock(side_effect=lambda **kwargs: responses[min(create.call_count - 1, len(responses) - 1)])
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), create


def install(testcase, groq=None, gemini=None):
    for name, value in (("groq_client", groq), ("gemini_client", gemini), ("gemini_pdf_client", gemini)):
        patcher = mock.patch.object(clients, name, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)


def pin_gemini_caps(testcase, exam=1111, normal=2222, long=3333, media=4444):
    for name, value in (
        ("GEMINI_EXAM_MAX_TOKENS", exam), ("GEMINI_NORMAL_MAX_TOKENS", normal),
        ("GEMINI_LONG_MAX_TOKENS", long), ("GEMINI_MEDIA_MAX_TOKENS", media),
    ):
        patcher = mock.patch.object(config, name, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)


# ---------------------------------------------------------------- the cap of every Gemini call
class GeminiCapTests(unittest.TestCase):
    def setUp(self):
        pin_gemini_caps(self)
        self.client, self.generate = fake_gemini(gemini_response("ok"))
        install(self, gemini=self.client)

    def sent_cap(self):
        return self.generate.call_args.kwargs["config"].max_output_tokens

    def test_every_text_mode_has_its_own_cap(self):
        router.call_gemini("q", "sys", [])
        self.assertEqual(self.sent_cap(), 2222)
        router.call_gemini("q", "sys", [], is_long=True)
        self.assertEqual(self.sent_cap(), 3333)
        router.call_gemini("q", "sys", [], is_exam=True)
        self.assertEqual(self.sent_cap(), 1111)

    def test_exam_mode_wins_over_long_mode_like_on_the_groq_path(self):
        router.call_gemini("q", "sys", [], is_exam=True, is_long=True)
        self.assertEqual(self.sent_cap(), 1111)

    def test_images_and_pdfs_use_the_larger_of_the_media_cap_and_the_mode_cap(self):
        for media in (IMAGE, PDF):
            for flags, expected in (({}, 4444), ({"is_long": True}, 4444), ({"is_exam": True}, 4444)):
                with self.subTest(mime=media["mime"], flags=flags):
                    router.call_gemini("q", "sys", [], image=media, **flags)
                    self.assertEqual(self.sent_cap(), expected)

    def test_a_small_media_cap_never_lowers_the_cap_of_a_mode(self):
        with mock.patch.object(config, "GEMINI_MEDIA_MAX_TOKENS", 500):
            router.call_gemini("q", "sys", [], is_long=True, image=IMAGE)
            self.assertEqual(self.sent_cap(), 3333)
            router.call_gemini("q", "sys", [], image=PDF)
            self.assertEqual(self.sent_cap(), 2222)
            router.call_gemini("q", "sys", [])  # plain text never looks at the media cap
            self.assertEqual(self.sent_cap(), 2222)

    def test_caps_are_read_at_call_time(self):
        router.call_gemini("q", "sys", [], is_long=True)
        self.assertEqual(self.sent_cap(), 3333)
        with mock.patch.object(config, "GEMINI_LONG_MAX_TOKENS", 9999):
            router.call_gemini("q", "sys", [], is_long=True)
            self.assertEqual(self.sent_cap(), 9999)

    def test_the_helper_gives_the_same_numbers(self):
        self.assertEqual(router.gemini_max_tokens(), 2222)
        self.assertEqual(router.gemini_max_tokens(is_long=True), 3333)
        self.assertEqual(router.gemini_max_tokens(is_exam=True, is_long=True), 1111)
        self.assertEqual(router.gemini_max_tokens(media=True), 4444)

    def test_the_router_sends_the_cap_of_the_active_mode(self):
        for kwargs, expected in (({}, 2222), ({"is_long": True}, 3333), ({"is_exam": True}, 1111), ({"image": IMAGE}, 4444)):
            with self.subTest(kwargs=kwargs):
                router.process_ai_query("q", model_name=config.MODEL_GEMINI, use_web=False, **kwargs)
                self.assertEqual(self.sent_cap(), expected)

    def test_a_failover_to_gemini_is_capped_too(self):
        groq, create = fake_groq(RuntimeError("429"))
        install(self, groq=groq, gemini=self.client)
        router.process_ai_query("q", model_name=config.MODEL_FAST, use_web=False, is_long=True)
        self.assertEqual(create.call_count, 1)
        self.assertEqual(self.sent_cap(), 3333)

    def test_the_web_command_uses_the_normal_cap(self):
        with mock.patch.object(router, "fetch_web_context", return_value=""):
            router.quick_web_answer("hello")
        self.assertEqual(self.sent_cap(), 2222)

    def test_the_search_planner_call_is_capped_and_has_room_for_thinking(self):
        search_planner._ask_gemini("system", "user", 4.0)
        self.assertEqual(self.sent_cap(), search_planner.PLANNER_GEMINI_MAX_TOKENS)
        self.assertGreater(search_planner.PLANNER_GEMINI_MAX_TOKENS, search_planner.PLANNER_MAX_TOKENS)

    def test_the_groq_caps_are_unchanged(self):
        groq, create = fake_groq(groq_response("ok"))
        install(self, groq=groq)
        with mock.patch.object(config, "LONG_MODE_MAX_TOKENS", 1234):
            router.call_groq("q", "sys", config.MODEL_FAST, [], is_long=True)
            self.assertEqual(create.call_args.kwargs["max_tokens"], 1234)
        router.call_groq("q", "sys", config.MODEL_FAST, [], is_exam=True, is_long=True)
        self.assertEqual(create.call_args.kwargs["max_tokens"], 300)


# ---------------------------------------------------------------- an answer that stops at the cap
class TruncatedAnswerTests(unittest.TestCase):
    def setUp(self):
        pin_gemini_caps(self)

    # ------------------------------------------------------------ Gemini
    def test_a_gemini_answer_cut_at_the_cap_is_returned_as_text(self):
        client, _ = fake_gemini(gemini_response("  نیمه‌ی پاسخ  ", finish="MAX_TOKENS"))
        install(self, gemini=client)
        self.assertEqual(router.call_gemini("q", "sys", []), "نیمه‌ی پاسخ")

    def test_the_finish_reason_may_be_an_sdk_enum_or_any_spelling(self):
        for reason in (SimpleNamespace(name="MAX_TOKENS"), "FinishReason.MAX_TOKENS", "max_tokens", " MAX_TOKENS "):
            with self.subTest(reason=reason):
                client, _ = fake_gemini(gemini_response("partial", finish=reason))
                install(self, gemini=client)
                self.assertEqual(router.call_gemini("q", "sys", [], is_long=True), "partial")

    def test_a_cut_off_answer_does_not_fail_over_and_carries_no_note(self):
        gemini, generate = fake_gemini(gemini_response("partial", finish="MAX_TOKENS"))
        groq, create = fake_groq(groq_response("never used"))
        install(self, groq=groq, gemini=gemini)
        answer = router.process_ai_query("q", model_name=config.MODEL_GEMINI, use_web=False, is_long=True)
        self.assertEqual(answer, ("partial", ""))
        self.assertEqual((generate.call_count, create.call_count), (1, 0))

    def test_a_gemini_cap_used_up_before_any_text_is_a_clear_error_not_an_empty_answer(self):
        for text in (None, "", "   "):
            with self.subTest(text=text):
                client, _ = fake_gemini(gemini_response(text, finish="MAX_TOKENS"))
                install(self, gemini=client)
                with self.assertRaises(RuntimeError) as caught:
                    router.call_gemini("q", "sys", [])
                self.assertIn(CUT_MESSAGE, str(caught.exception))
                self.assertNotIn("خالی", str(caught.exception))

    def test_a_gemini_cap_used_up_before_any_text_fails_over_to_groq(self):
        gemini, _ = fake_gemini(gemini_response(None, finish="MAX_TOKENS"))
        groq, create = fake_groq(groq_response("from groq", finish="stop"))
        install(self, groq=groq, gemini=gemini)
        answer = router.process_ai_query("q", model_name=config.MODEL_GEMINI, use_web=False)
        self.assertEqual(answer, ("from groq", FAILOVER_NOTE_TO_GROQ))
        self.assertEqual(create.call_count, 1)

    def test_a_really_empty_gemini_answer_keeps_its_old_error(self):
        for finish in (None, "STOP", "SAFETY"):
            with self.subTest(finish=finish):
                client, _ = fake_gemini(gemini_response("", finish=finish))
                install(self, gemini=client)
                with self.assertRaises(RuntimeError) as caught:
                    router.call_gemini("q", "sys", [])
                self.assertEqual(str(caught.exception), "پاسخ خالی از Gemini")

    # ------------------------------------------------------------ Groq
    def test_a_groq_answer_cut_at_the_cap_is_returned_as_text(self):
        client, _ = fake_groq(groq_response("  بخشی از پاسخ  ", finish="length"))
        install(self, groq=client)
        self.assertEqual(router.call_groq("q", "sys", config.MODEL_FAST, [], is_long=True), "بخشی از پاسخ")

    def test_a_cut_off_groq_answer_does_not_fail_over_and_carries_no_note(self):
        groq, create = fake_groq(groq_response("partial", finish="length"))
        gemini, generate = fake_gemini(gemini_response("never used"))
        install(self, groq=groq, gemini=gemini)
        answer = router.process_ai_query("q", model_name=config.MODEL_FAST, use_web=False, is_long=True)
        self.assertEqual(answer, ("partial", ""))
        self.assertEqual((create.call_count, generate.call_count), (1, 0))

    def test_a_groq_cap_used_up_before_any_text_is_a_clear_error_and_fails_over(self):
        client, _ = fake_groq(groq_response(None, finish="length"))
        install(self, groq=client)
        with self.assertRaises(RuntimeError) as caught:
            router.call_groq("q", "sys", config.MODEL_FAST, [])
        self.assertIn(CUT_MESSAGE, str(caught.exception))
        self.assertNotIn("خالی", str(caught.exception))

        groq, _ = fake_groq(groq_response("", finish="length"))
        gemini, _ = fake_gemini(gemini_response("from gemini", finish="STOP"))
        install(self, groq=groq, gemini=gemini)
        answer = router.process_ai_query("q", model_name=config.MODEL_FAST, use_web=False)
        self.assertEqual(answer, ("from gemini", FAILOVER_NOTE_TO_GEMINI))

    def test_a_really_empty_groq_answer_keeps_its_old_error(self):
        for finish in (None, "stop"):
            with self.subTest(finish=finish):
                client, _ = fake_groq(groq_response("", finish=finish))
                install(self, groq=client)
                with self.assertRaises(RuntimeError) as caught:
                    router.call_groq("q", "sys", config.MODEL_FAST, [])
                self.assertEqual(str(caught.exception), "پاسخ خالی از Groq")


class TruncationHelperTests(unittest.TestCase):
    def test_only_the_length_reasons_count(self):
        self.assertTrue(truncation.groq_hit_cap(groq_response("x", finish="length")))
        self.assertTrue(truncation.groq_hit_cap(groq_response("x", finish="LENGTH")))
        self.assertFalse(truncation.groq_hit_cap(groq_response("x", finish="stop")))
        self.assertTrue(truncation.gemini_hit_cap(gemini_response("x", finish="MAX_TOKENS")))
        self.assertFalse(truncation.gemini_hit_cap(gemini_response("x", finish="STOP")))
        self.assertFalse(truncation.gemini_hit_cap(gemini_response("x", finish="OTHER")))

    def test_anything_that_is_not_a_response_is_not_a_cut_off(self):
        junk = (None, object(), SimpleNamespace(), SimpleNamespace(choices=[]), SimpleNamespace(candidates=None),
                SimpleNamespace(candidates=[]), SimpleNamespace(candidates=[SimpleNamespace()]), mock.Mock(), 42, "length")
        for value in junk:
            with self.subTest(value=repr(value)[:40]):
                self.assertFalse(truncation.groq_hit_cap(value))
                self.assertFalse(truncation.gemini_hit_cap(value))

    def test_a_missing_finish_reason_on_existing_test_doubles_means_not_cut(self):
        self.assertFalse(truncation.groq_hit_cap(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="x"))])))
        self.assertFalse(truncation.gemini_hit_cap(SimpleNamespace(text="x")))


class KeyRotationAndCapsTests(unittest.TestCase):
    """With 2+ keys an empty answer rotates to the next key, but not when the cap caused it: every key would hit it again."""

    def setUp(self):
        pin_rotation_settings(self)
        self.clock = FakeClock()
        self.calls = []

    def facade(self, kind, response):
        keys = ["key-one", "key-two"]
        pool = KeyPool(kind, lambda: keys, clock=self.clock)

        def record(key):
            def call(**kwargs):
                self.calls.append(key)
                return response
            return call

        if kind == "groq":
            def make(key, max_retries):
                return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=record(key))))
            return clients.build_groq_client(keys, failover_available=True, make=make, pool=pool).chat.completions.create
        def make_gemini(key, timeout_ms):
            return SimpleNamespace(models=SimpleNamespace(generate_content=record(key)))
        return clients.build_gemini_client(keys, 1000, pool=pool, make=make_gemini).models.generate_content

    def test_gemini_empty_because_of_the_cap_stays_on_the_first_key(self):
        response = gemini_response("", finish="MAX_TOKENS")
        self.assertIs(self.facade("gemini", response)(model="m"), response)
        self.assertEqual(self.calls, ["key-one"])

    def test_gemini_really_empty_still_rotates(self):
        self.facade("gemini", gemini_response("", finish="STOP"))(model="m")
        self.assertEqual(self.calls, ["key-one", "key-two"])

    def test_gemini_cut_off_with_text_is_just_an_answer(self):
        self.facade("gemini", gemini_response("partial", finish="MAX_TOKENS"))(model="m")
        self.assertEqual(self.calls, ["key-one"])

    def test_groq_empty_because_of_the_cap_stays_on_the_first_key(self):
        response = groq_response("", finish="length")
        self.assertIs(self.facade("groq", response)(model="m"), response)
        self.assertEqual(self.calls, ["key-one"])

    def test_groq_really_empty_still_rotates(self):
        self.facade("groq", groq_response("", finish="stop"))(model="m")
        self.assertEqual(self.calls, ["key-one", "key-two"])

    def test_groq_cut_off_with_text_is_just_an_answer(self):
        self.facade("groq", groq_response("partial", finish="length"))(model="m")
        self.assertEqual(self.calls, ["key-one"])


# ---------------------------------------------------------------- the settings behind the caps
class CapSettingsTests(unittest.TestCase):
    NAMES = ("LONG_MODE_MAX_TOKENS", "GEMINI_EXAM_MAX_TOKENS", "GEMINI_NORMAL_MAX_TOKENS", "GEMINI_LONG_MAX_TOKENS",
             "GEMINI_MEDIA_MAX_TOKENS", "LONG_MODE_COST")

    def test_defaults(self):
        with ReloadedConfig(**dict.fromkeys(self.NAMES)) as cfg:
            self.assertEqual(
                (cfg.LONG_MODE_MAX_TOKENS, cfg.GEMINI_EXAM_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS,
                 cfg.GEMINI_LONG_MAX_TOKENS, cfg.GEMINI_MEDIA_MAX_TOKENS, cfg.LONG_MODE_COST),
                (4096, 4096, 8192, 16384, 12288, 3),
            )

    def test_the_gemini_defaults_leave_room_for_thinking_tokens(self):
        with ReloadedConfig(**dict.fromkeys(self.NAMES)) as cfg:
            for cap in (cfg.GEMINI_EXAM_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS, cfg.GEMINI_LONG_MAX_TOKENS):
                self.assertGreaterEqual(cap, 4096)  # the Groq caps are 300 to 4096 visible tokens, with no thinking budget
            self.assertLess(cfg.GEMINI_EXAM_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS)
            self.assertLess(cfg.GEMINI_NORMAL_MAX_TOKENS, cfg.GEMINI_LONG_MAX_TOKENS)
            self.assertGreaterEqual(cfg.GEMINI_MEDIA_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS)

    def test_every_setting_can_be_overridden_through_the_environment(self):
        env = {name: str(value) for name, value in zip(self.NAMES, (5000, 600, 700, 800, 900, 5), strict=True)}
        with ReloadedConfig(**env) as cfg:
            self.assertEqual(
                (cfg.LONG_MODE_MAX_TOKENS, cfg.GEMINI_EXAM_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS,
                 cfg.GEMINI_LONG_MAX_TOKENS, cfg.GEMINI_MEDIA_MAX_TOKENS, cfg.LONG_MODE_COST),
                (5000, 600, 700, 800, 900, 5),
            )

    def test_malformed_or_too_small_values_fall_back_to_the_default(self):
        for bad in ("abc", "", "12.5", "-5", "0", "255", "nan", "inf", " "):
            with self.subTest(value=bad), ReloadedConfig(**dict.fromkeys(self.NAMES, bad)) as cfg:
                self.assertEqual(
                    (cfg.LONG_MODE_MAX_TOKENS, cfg.GEMINI_EXAM_MAX_TOKENS, cfg.GEMINI_NORMAL_MAX_TOKENS,
                     cfg.GEMINI_LONG_MAX_TOKENS, cfg.GEMINI_MEDIA_MAX_TOKENS),
                    (4096, 4096, 8192, 16384, 12288),
                )

    def test_the_long_mode_cost_needs_at_least_one_slot(self):
        for value, expected in (("1", 1), ("3", 3), ("10", 10), ("0", 3), ("-2", 3), ("two", 3), ("2.5", 3)):
            with self.subTest(value=value), ReloadedConfig(LONG_MODE_COST=value) as cfg:
                self.assertEqual(cfg.LONG_MODE_COST, expected)


if __name__ == "__main__":
    unittest.main()
