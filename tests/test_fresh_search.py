"""Questions about something current: the date limit is set by code, sources carry their dates, and the official site leads."""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import config
from services import ai_router, freshness, search_planner
from services import web_service as web
from services.freshness import SearchOptions

from tests.helpers import BaseTestCase, FakeClock, FakeResponse

PYTHON_PAGE = {"title": "Python 3.15.3", "url": "https://www.python.org/downloads/release/python-3153/", "content": "new",
               "published_date": "Tue, 08 Dec 2026 10:00:00 GMT"}
BLOG_PAGE = {"title": "Blog", "url": "https://blog.example/python", "content": "old", "published_date": None}


class RulesTests(unittest.TestCase):
    def test_the_words_of_the_question_pick_the_filters(self):
        for question, expected in (
            ("آخرین نسخه پایدار پایتون چیه؟", SearchOptions("year")),
            ("latest stable Python version", SearchOptions("year")),
            ("اخبار هوش مصنوعی", SearchOptions("week")),
            ("AI news", SearchOptions("week", "news")),
            ("امروز چه اتفاقی افتاد؟", SearchOptions("week")),
            ("تغییرات اخیر قانون", SearchOptions("month")),
            ("قیمت دلار امروز", SearchOptions()),          # live pages keep old dates: no date filter
            ("weather in Tehran today", SearchOptions()),
            ("ارزش‌های اخلاقی", SearchOptions()),           # not "ارز"
            ("امروزه اینترنت چیست", SearchOptions()),       # not "امروز"
        ):
            with self.subTest(question=question):
                self.assertEqual(freshness.options_for(question, question), expected)

    def test_a_follow_up_is_judged_by_the_query_it_became(self):
        self.assertEqual(freshness.options_for("و اندروید؟", "latest Android version"), SearchOptions("year"))

    def test_an_invented_past_year_is_removed_and_a_typed_one_stays(self):
        self.assertEqual(freshness.drop_stale_years("latest Python release 2024", "آخرین نسخه پایتون", 2026), "latest Python release")
        self.assertEqual(freshness.drop_stale_years("latest news Olympics 2024", "آخرین اخبار المپیک ۲۰۲۴", 2026),
                         "latest news Olympics 2024")
        self.assertEqual(freshness.drop_stale_years("latest plans 2027", "latest plans", 2026), "latest plans 2027")
        self.assertEqual(freshness.drop_stale_years("history of 2008 crisis", "بحران مالی چرا شد", 2026), "history of 2008 crisis")

    def test_source_dates(self):
        self.assertEqual(freshness.parse_date("Tue, 08 Dec 2026 10:00:00 GMT"), date(2026, 12, 8))
        self.assertEqual(freshness.parse_date("2026-12-08T10:00:00Z"), date(2026, 12, 8))
        for bad in (None, "", "soon", 5):
            self.assertIsNone(freshness.parse_date(bad))

    def test_the_planners_site_is_only_a_bare_domain(self):
        self.assertEqual(search_planner._clean_site("https://www.Python.org/downloads"), "python.org")
        for bad in (None, 3, "", "python", "a b.com", "پایتون.org"):
            self.assertEqual(search_planner._clean_site(bad), "")
        plan = search_planner.parse_plan('{"search": true, "query": "python", "site": "python.org"}')
        self.assertEqual((plan, plan[1].site), ((True, "python"), "python.org"))


class TavilyRequestTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.payloads, self.answers = [], []
        for patcher in (mock.patch.object(web, "search_cache", web.TTLCache(clock=FakeClock())),
                        mock.patch.object(config, "SEARCH_CACHE_TTL_SECONDS", 600.0),
                        mock.patch("requests.post", side_effect=self.post),
                        mock.patch("requests.get", side_effect=RuntimeError("no RSS here"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, url, **kwargs):
        self.payloads.append({k: v for k, v in kwargs["json"].items() if k != "api_key"})
        return self.answers.pop(0) if self.answers else FakeResponse({"results": [BLOG_PAGE, PYTHON_PAGE]})

    def fetch(self, options, **kwargs):
        found = []
        text = web.fetch_web_context("python latest", sources=found, clean=False, options=options, **kwargs)
        return text, found

    def test_filters_are_sent_and_dates_reach_the_model_and_the_reader(self):
        text, found = self.fetch(SearchOptions("year", "", "python.org"))
        (payload,) = self.payloads
        self.assertEqual((payload["time_range"], payload["include_published_date"]), ("year", True))
        self.assertEqual((payload["include_domains"], payload["include_domains_mode"]), (["python.org"], "prefer"))
        self.assertNotIn("topic", payload)
        self.assertLess(text.index("Python 3.15.3"), text.index("Blog"))   # the official site leads
        self.assertIn("[python.org، تاریخ: 2026-12-08]", text)
        self.assertIn("[blog.example، تاریخ: نامعلوم]", text)
        listed = web.format_sources(found)
        self.assertIn("1. https://www.python.org/downloads/release/python-3153/ — 1405/09/17\n", listed)
        self.assertTrue(listed.endswith("2. https://blog.example/python"))
        self.assertNotIn(web.UNFILTERED_NOTE, listed)

    def test_an_empty_filtered_search_is_repeated_without_filters_and_says_so(self):
        self.answers = [FakeResponse({"results": []})]
        text, found = self.fetch(SearchOptions("week", "news"))
        self.assertEqual(len(self.payloads), 2)
        self.assertNotIn("time_range", self.payloads[1])
        self.assertNotIn("topic", self.payloads[1])
        self.assertIn(web.UNFILTERED_NOTE, text)
        self.assertIn(web.UNFILTERED_NOTE, web.format_sources(found))

    def test_a_refused_request_is_repeated_plain(self):
        self.answers = [FakeResponse({}, status=400)]
        text, _ = self.fetch(SearchOptions(site="python.org"))
        self.assertEqual(len(self.payloads), 2)
        self.assertNotIn("include_domains", self.payloads[1])
        self.assertNotIn(web.UNFILTERED_NOTE, text)    # no date filter was wanted

    def test_a_refused_site_preference_does_not_cost_the_date_limit(self):
        self.answers = [FakeResponse({}, status=400)]
        text, _ = self.fetch(SearchOptions("year", "", "python.org"))
        self.assertEqual(self.payloads[1]["time_range"], "year")
        self.assertNotIn("include_domains", self.payloads[1])
        self.assertNotIn(web.UNFILTERED_NOTE, text)

    def test_a_quota_error_is_not_asked_again_without_filters(self):
        self.answers = [FakeResponse({}, status=432)] * 4
        text, _ = self.fetch(SearchOptions("year"))
        self.assertEqual(text, "")
        self.assertTrue(all("time_range" in payload for payload in self.payloads))

    def test_the_cache_keeps_filtered_and_plain_searches_apart(self):
        self.fetch(SearchOptions("year"), cached=True)
        self.fetch(None, cached=True)
        _, found = self.fetch(SearchOptions("year"), cached=True)
        self.assertEqual(len(self.payloads), 2)
        self.assertEqual(found[-1].published, date(2026, 12, 8))   # dates survive the cache


class NewsFallbackTests(BaseTestCase):
    def rss(self, *ages):
        items = "".join(
            f"<item><title>N{age}</title><link>https://n.example/{age}</link>"
            f"<pubDate>{(datetime.now(timezone.utc) - timedelta(days=age)).strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate></item>"
            for age in ages)
        return FakeResponse(content=f"<rss><channel>{items}</channel></rss>".encode())

    def search(self, query, response):
        with mock.patch.object(config, "TAVILY_API_KEY", None), mock.patch("requests.get", return_value=response) as get:
            text = web.fetch_web_context(query, clean=False, options=SearchOptions("week"))
        return text, get.call_args.args[0]

    def test_only_recent_items_newest_first(self):
        text, url = self.search("AI news", self.rss(400, 5, 1))
        self.assertLess(text.index("N1"), text.index("N5"))
        self.assertNotIn("N400", text)
        self.assertIn("hl=en-US", url)

    def test_nothing_recent_keeps_the_old_items_and_says_so(self):
        text, url = self.search("خبر", self.rss(400))
        self.assertIn(web.UNFILTERED_NOTE, text)
        self.assertIn("N400", text)
        self.assertIn("hl=fa", url)


class WebQueryTests(BaseTestCase):
    def test_the_users_words_are_searched_when_the_planner_cannot_help(self):
        for planner in ({"return_value": None}, {"return_value": (False, "")}, {"side_effect": RuntimeError("x")}):
            with mock.patch.object(config, "SEARCH_PLANNER_ENABLED", True), \
                    mock.patch.object(search_planner, "ask_planner", **planner):
                self.assertEqual(search_planner.plan_web_query("قیمت دلار؟"), "قیمت دلار")


class RouterTests(BaseTestCase):
    """What the chat and /web actually send, when the model's query carries a year from its training data."""

    def setUp(self):
        super().setUp()
        planned = search_planner.Query("latest Python version 2024", "python.org")
        for patcher in (
            mock.patch.object(ai_router, "plan_search", return_value=search_planner.SearchPlan(True, planned, "planner")),
            mock.patch.object(ai_router, "plan_web_query", return_value=planned),
            mock.patch.object(ai_router, "current_year", return_value=2026),
            mock.patch.object(ai_router, "call_gemini", return_value="ANS"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        fetch = mock.patch.object(ai_router, "fetch_web_context", return_value="DATA")
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def assert_fresh_search(self):
        self.assertEqual(self.fetch.call_args.args[0], "latest Python version")
        self.assertEqual(self.fetch.call_args.kwargs["options"], SearchOptions("year", "", "python.org"))

    def test_automatic_search(self):
        ai_router.with_web_context("آخرین نسخه پایتون چیه؟")
        self.assert_fresh_search()

    def test_web_command(self):
        ai_router.quick_web_answer("آخرین نسخه پایتون چیه؟")
        self.assert_fresh_search()


if __name__ == "__main__":
    unittest.main()
