"""The one-line hooks that feed the admin panel from the existing code: counters, failovers, searches, errors."""
import pathlib
import re
import unittest
from types import SimpleNamespace
from unittest import mock

import config
from core import pipeline, stats
from core.errors import ToolError
from core.session import Session
from core.stats import Stats
from services import ai_router as router
from services import clients, search_planner
from services import tools
from services import web_service as web
from services.search_planner import KEYWORDS, OBVIOUS, PLANNER, SearchPlan
from tests.helpers import FakeClock, FakeGroq, install_providers

KEY = "Zq7!X9wV-ALPHA-4821"
PROJECT = pathlib.Path(__file__).resolve().parent.parent


class HookTestCase(unittest.TestCase):
    def setUp(self):
        self.stats = Stats()
        patcher = mock.patch.object(stats, "stats", self.stats)
        patcher.start()
        self.addCleanup(patcher.stop)

    def counter(self, name):
        return self.stats.snapshot().counters[name]

    def log(self):
        return self.stats.recent_errors(100)


class RouterHookTests(HookTestCase):
    def setUp(self):
        super().setUp()
        self.behaviors = {"groq": lambda: "GROQ-ANSWER", "gemini": lambda: "GEMINI-ANSWER"}

        def fake_groq(*args, **kwargs):
            return self.behaviors["groq"]()

        def fake_gemini(*args, **kwargs):
            return self.behaviors["gemini"]()

        for target, fake in (("call_groq", fake_groq), ("call_gemini", fake_gemini)):
            patcher = mock.patch.object(router, target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        for client in ("groq_client", "gemini_client", "gemini_pdf_client"):
            patcher = mock.patch.object(clients, client, object())
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def failing(message):
        def raiser():
            raise RuntimeError(message)
        return raiser

    def test_a_groq_failure_that_fails_over_to_gemini_is_counted_and_logged(self):
        self.behaviors["groq"] = self.failing("429 rate limited")
        router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        self.assertEqual((self.counter("failovers"), self.counter("errors")), (1, 0))
        (entry,) = self.log()
        self.assertEqual((entry.kind, entry.component, entry.message), ("failover", "groq→gemini", "RuntimeError: 429 rate limited"))

    def test_a_gemini_failure_that_fails_over_to_groq_is_counted_and_logged(self):
        self.behaviors["gemini"] = self.failing("timeout")
        router.process_ai_query("سلام", model_name=config.MODEL_GEMINI, use_web=False)
        self.assertEqual(self.counter("failovers"), 1)
        self.assertEqual(self.log()[0].component, "gemini→groq")

    def test_no_failover_when_the_first_provider_answers(self):
        router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        router.process_ai_query("سلام", model_name=config.MODEL_GEMINI, use_web=False)
        self.assertEqual((self.counter("failovers"), self.log()), (0, []))

    def test_no_failover_is_counted_when_there_is_nobody_to_fail_over_to(self):
        self.behaviors["groq"] = self.failing("boom")
        with mock.patch.object(clients, "gemini_client", None):
            with self.assertRaises(RuntimeError):
                router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        self.assertEqual(self.counter("failovers"), 0)

    def test_both_providers_failing_counts_one_failover_attempt(self):
        self.behaviors["groq"] = self.failing("429")
        self.behaviors["gemini"] = self.failing("503")
        with self.assertRaises(RuntimeError):
            router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        self.assertEqual(self.counter("failovers"), 1)

    def test_failover_messages_never_carry_a_configured_key(self):
        self.behaviors["groq"] = self.failing(f"401 invalid key {KEY}")
        with mock.patch.object(config, "GROQ_API_KEY", KEY):
            router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        self.assertNotIn(KEY, self.log()[0].message)

    def test_each_planner_decision_is_counted_by_how_it_was_made(self):
        for how in (OBVIOUS, PLANNER, KEYWORDS, PLANNER):
            with mock.patch.object(router, "plan_search", return_value=SearchPlan(False, "", how)):
                router.process_ai_query("سلام", model_name=config.MODEL_FAST)
        self.assertEqual(
            (self.counter("decision_obvious"), self.counter("decision_planner"), self.counter("decision_keywords")), (1, 2, 1)
        )

    def test_no_decision_is_counted_when_no_planning_happens(self):
        router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        router.process_ai_query("سلام", model_name=config.MODEL_FAST, is_exam=True)
        self.assertEqual(sum(self.counter(name) for name in ("decision_obvious", "decision_planner", "decision_keywords")), 0)


class PlannerHookTests(HookTestCase):
    def setUp(self):
        super().setUp()
        for patcher in (
            mock.patch.object(config, "SEARCH_PLANNER_ENABLED", True),
            mock.patch.object(web, "obvious_search_decision", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_planner_that_fails_counts_as_a_fallback_to_the_keywords(self):
        with mock.patch.object(search_planner, "ask_planner", return_value=None):
            plan = search_planner.plan_search("something")
        self.assertEqual(plan.how, KEYWORDS)
        self.assertEqual(self.counter("planner_fallbacks"), 1)

    def test_a_planner_that_answers_is_not_a_fallback(self):
        with mock.patch.object(search_planner, "ask_planner", return_value=(True, "q")):
            self.assertEqual(search_planner.plan_search("something").how, PLANNER)
        self.assertEqual(self.counter("planner_fallbacks"), 0)

    def test_a_planner_switched_off_is_not_a_fallback(self):
        with mock.patch.object(config, "SEARCH_PLANNER_ENABLED", False), \
                mock.patch.object(search_planner, "ask_planner") as planner:
            self.assertEqual(search_planner.plan_search("something").how, KEYWORDS)
        planner.assert_not_called()
        self.assertEqual(self.counter("planner_fallbacks"), 0)

    def test_an_obvious_decision_is_not_a_fallback(self):
        with mock.patch.object(web, "obvious_search_decision", return_value=False):
            self.assertEqual(search_planner.plan_search("hi").how, OBVIOUS)
        self.assertEqual(self.counter("planner_fallbacks"), 0)

    def test_an_unexpected_exception_is_a_fallback_too(self):
        with mock.patch.object(search_planner, "ask_planner", side_effect=ValueError("bug")):
            self.assertEqual(search_planner.plan_search("something").how, KEYWORDS)
        self.assertEqual(self.counter("planner_fallbacks"), 1)

    def test_a_failing_planner_provider_is_logged_as_an_error_without_user_text(self):
        install_providers(self, groq=FakeGroq(RuntimeError("503 unavailable")), gemini=None)
        self.addCleanup(lambda: None)
        self.assertIsNone(search_planner.ask_planner("what is the secret question text?"))
        (entry,) = self.log()
        self.assertEqual((entry.kind, entry.component), ("error", "planner"))
        self.assertNotIn("secret question", entry.message)
        self.assertEqual(self.counter("errors"), 1)


class SearchHookTests(HookTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.cache = web.TTLCache(clock=self.clock)
        for patcher in (
            mock.patch.object(web, "search_cache", self.cache),
            mock.patch.object(config, "SEARCH_CACHE_TTL_SECONDS", 600.0),
            mock.patch.object(config, "SEARCH_CACHE_MAX_ENTRIES", 128),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def tavily_ok():
        results = [{"title": "T1", "content": "C1", "url": "https://a.example/1"}]
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {"answer": "42", "results": results},
                               raise_for_status=lambda: None)

    def test_a_search_is_counted_and_an_identical_one_is_a_cache_hit(self):
        with mock.patch("requests.post", return_value=self.tavily_ok()) as post:
            web.fetch_web_context("قیمت دلار", cached=True, clean=False)
            self.assertEqual((self.counter("searches"), self.counter("cache_hits")), (1, 0))
            web.fetch_web_context("قیمت دلار", cached=True, clean=False)
            web.fetch_web_context("  قیمت  دلار ", cached=True, clean=False)
        self.assertEqual(post.call_count, 1)
        self.assertEqual((self.counter("searches"), self.counter("cache_hits")), (1, 2))

    def test_an_expired_entry_is_a_new_search(self):
        with mock.patch("requests.post", return_value=self.tavily_ok()):
            web.fetch_web_context("قیمت دلار", cached=True, clean=False)
            self.clock.advance(601)
            web.fetch_web_context("قیمت دلار", cached=True, clean=False)
        self.assertEqual((self.counter("searches"), self.counter("cache_hits")), (2, 0))

    def test_uncached_searches_are_all_counted_as_searches(self):
        with mock.patch("requests.post", return_value=self.tavily_ok()):
            web.fetch_web_context("قیمت دلار")
            web.fetch_web_context("قیمت دلار")
        self.assertEqual((self.counter("searches"), self.counter("cache_hits")), (2, 0))

    def test_failing_searches_are_logged_by_component_without_the_query(self):
        query_url = "https://news.example/rss/search?q=%D8%A8%D8%B1%D8%A7%DB%8C-private-question&hl=fa"
        with mock.patch("requests.post", side_effect=RuntimeError("tavily down")), \
                mock.patch("requests.get", side_effect=ConnectionError(f"Max retries exceeded with url: {query_url}")):
            result = web.fetch_web_context("a private question", cached=True, clean=False)
        self.assertEqual(result, "")
        components = {entry.component: entry.message for entry in self.log()}
        self.assertEqual(set(components), {"tavily", "news-rss"})
        self.assertNotIn("private-question", " ".join(components.values()))
        self.assertNotIn("private question", " ".join(components.values()))
        self.assertEqual(self.counter("searches"), 1)  # the failed attempt is still a search that was made


class ErrorHookTests(HookTestCase):
    def test_a_pipeline_error_is_recorded_and_redacted(self):
        session = Session()
        boom = RuntimeError(f"Groq failed with key {KEY}")
        with mock.patch.object(config, "GROQ_API_KEY", KEY), mock.patch.object(pipeline, "process_ai_query", side_effect=boom):
            reply = pipeline.run_chat(session, "a private question")
        self.assertTrue(reply.startswith("خطا در پردازش:"))
        (entry,) = self.log()
        self.assertEqual((entry.kind, entry.component), ("error", "pipeline"))
        self.assertNotIn(KEY, entry.message)
        self.assertNotIn("private question", entry.message)

    def test_a_successful_chat_records_nothing(self):
        with mock.patch.object(pipeline, "process_ai_query", return_value=("ok", "")), \
                mock.patch.object(pipeline, "prepare_link_prompt", return_value=(None, None, None)):
            pipeline.run_chat(Session(), "hello")
        self.assertEqual((self.log(), self.counter("errors")), ([], 0))

    def test_an_unexpected_tool_error_is_recorded_but_a_tool_error_is_not(self):
        def crash(arg, model_name):
            raise RuntimeError("tool bug")

        def refuse(arg, model_name):
            raise ToolError("لینک نامعتبر است")

        with mock.patch.dict(tools.TOOLS, {"crash": crash, "refuse": refuse}):
            self.assertIn("خطا", tools.run_tool("crash", "x", config.MODEL_FAST))
            self.assertEqual(tools.run_tool("refuse", "x", config.MODEL_FAST), "لینک نامعتبر است")
        (entry,) = self.log()
        self.assertEqual((entry.component, entry.message), ("tool", "RuntimeError: tool bug"))


class SafetyOfTheHooksTests(HookTestCase):
    def test_a_broken_bookkeeper_never_changes_what_the_user_gets(self):
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("bookkeeping bug")

        failing_groq = mock.Mock(side_effect=RuntimeError("429"))
        with mock.patch.object(stats, "stats", Broken()), \
                mock.patch.object(router, "call_groq", failing_groq), \
                mock.patch.object(router, "call_gemini", return_value="GEMINI-ANSWER"), \
                mock.patch.object(clients, "groq_client", object()), mock.patch.object(clients, "gemini_client", object()):
            answer, note = router.process_ai_query("سلام", model_name=config.MODEL_FAST, use_web=False)
        self.assertEqual(answer, "GEMINI-ANSWER")
        self.assertTrue(note)

    def test_every_counter_the_code_increments_exists(self):
        """Unknown counter names are ignored at run time (a typo must not break a request), so check them here."""
        used = set()
        for path in PROJECT.rglob("*.py"):
            relative = path.relative_to(PROJECT).parts
            if relative[0] in ("tests", ".git", ".github") or path.name == "stats.py":
                continue
            used |= set(re.findall(r'stats\.count\(\s*"([a-z_]+)"', path.read_text(encoding="utf-8")))
        used |= {f"decision_{how}" for how in (OBVIOUS, PLANNER, KEYWORDS)}  # the one counter built with an f-string
        self.assertTrue({"searches", "cache_hits", "planner_fallbacks"} <= used)  # failovers/errors go through record_*
        self.assertEqual(used - set(stats.COUNTERS), set())

    def test_every_counter_is_incremented_somewhere(self):
        """The reverse: a counter that nothing ever increments would sit at zero in the panel forever."""
        source = "\n".join(
            path.read_text(encoding="utf-8") for path in PROJECT.rglob("*.py")
            if path.relative_to(PROJECT).parts[0] not in ("tests", ".git", ".github")
        )
        for name in stats.COUNTERS:
            if name in ("ai_requests", "rate_limit_blocks", "errors", "failovers"):
                continue  # incremented by record_request / record_error / record_failover inside core/stats.py
            self.assertTrue(f'"{name}"' in source or name.startswith("decision_"), name)
        for function in ("record_request", "record_error", "record_failover"):
            self.assertIn(f"stats.{function}(", source)


if __name__ == "__main__":
    unittest.main()
