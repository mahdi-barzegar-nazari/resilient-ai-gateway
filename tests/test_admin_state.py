"""The state behind the admin panel: counters and usage, bans, key-pool introspection, runtime settings, limiter helpers."""
import threading
import unittest
from unittest import mock

import config
from core import admin, bans, ratelimit, stats
from core.admin import RuntimeSettings
from core.bans import BanList
from core.session import PLATFORM_BALE, PLATFORM_TELEGRAM, SessionStore
from core.stats import Stats
from services.key_pool import AUTH_FAILED, RATE_LIMITED, TRANSIENT, Failure, KeyPool
from tests.helpers import FakeClock, FakeHttpError, pin_rotation_settings, raise_error, raise_http

TG, BALE = PLATFORM_TELEGRAM, PLATFORM_BALE
KEYS = ["Zq7!X9wV-ALPHA-4821", "Kp3#T8mR-BRAVO-9037", "Hd5$N2cL-CHARLIE-6654"]


def run_threads(count, target):
    """Run ``target(index)`` on ``count`` threads that all start at the same moment."""
    gate = threading.Barrier(count)

    def worker(index):
        gate.wait()
        target(index)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


class StatsCountersTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.stats = Stats(clock=self.clock, wall=self.clock)

    def test_counters_start_at_zero_and_add_up(self):
        snap = self.stats.snapshot()
        self.assertEqual(set(snap.counters), set(stats.COUNTERS))
        self.assertEqual(set(snap.counters.values()), {0})
        self.stats.count("searches")
        self.stats.count("searches", 2)
        self.assertEqual(self.stats.snapshot().counters["searches"], 3)

    def test_unknown_counter_is_ignored_not_created(self):
        self.assertFalse(self.stats.count("no_such_counter"))
        self.assertNotIn("no_such_counter", self.stats.snapshot().counters)

    def test_uptime_follows_the_injected_clock(self):
        self.clock.advance(125)
        self.assertEqual(self.stats.snapshot().uptime, 125)

    def test_requests_and_blocks_per_user_and_globally(self):
        for _ in range(3):
            self.stats.record_request(TG, 1, True)
        self.stats.record_request(TG, 1, False)
        self.stats.record_request(BALE, 1, True)  # same number, other platform: another user
        usage = self.stats.user(TG, 1)
        self.assertEqual((usage.requests, usage.blocks), (3, 1))
        self.assertEqual(self.stats.user(BALE, 1).requests, 1)
        counters = self.stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (4, 1))

    def test_unknown_user_is_none_and_seen_ago_is_relative(self):
        self.assertIsNone(self.stats.user(TG, 9))
        self.stats.touch(TG, 9)
        self.clock.advance(42)
        self.assertEqual(self.stats.user(TG, 9).seen_ago, 42)

    def test_active_chats_and_users_per_platform(self):
        self.stats.touch(TG, 1, chat_id=10)
        self.stats.touch(TG, 1, chat_id=11)  # one user, two chats
        self.stats.touch(TG, 2, chat_id=12)
        self.stats.touch(BALE, 3, chat_id=13)
        snap = self.stats.snapshot()
        self.assertEqual(snap.users, {TG: 2, BALE: 1})
        self.assertEqual(snap.chats, {TG: 3, BALE: 1})

    def test_top_users_sorted_by_requests_then_recency(self):
        for user, requests in ((1, 2), (2, 5), (3, 5), (4, 0)):
            self.stats.touch(TG, user)
            for _ in range(requests):
                self.stats.record_request(TG, user, True)
            self.clock.advance(1)
        self.assertEqual([row.user_id for row in self.stats.top_users(10)], [3, 2, 1, 4])
        self.assertEqual([row.user_id for row in self.stats.top_users(2)], [3, 2])

    def test_reset_forgets_everything(self):
        self.stats.record_request(TG, 1, True)
        self.stats.record_error("pipeline", "boom")
        self.stats.reset()
        snap = self.stats.snapshot()
        self.assertEqual((snap.users, snap.chats), ({}, {}))
        self.assertEqual(sum(snap.counters.values()), 0)
        self.assertEqual(self.stats.recent_errors(10), [])


class StatsBoundedMemoryTests(unittest.TestCase):
    def test_users_are_capped_and_the_least_recently_active_is_evicted(self):
        clock = FakeClock()
        small = Stats(clock=clock, wall=clock, max_users=3)
        for user in (1, 2, 3):
            small.touch(TG, user)
        small.touch(TG, 1)  # 1 is active again: 2 is now the oldest
        small.touch(TG, 4)
        self.assertIsNone(small.user(TG, 2))
        self.assertIsNotNone(small.user(TG, 1))
        snap = small.snapshot()
        self.assertEqual(snap.users[TG], 3)
        self.assertEqual(snap.evicted_users, 1)

    def test_many_users_never_exceed_the_cap(self):
        small = Stats(max_users=50, max_chats=40)
        for user in range(1000):
            small.touch(TG, user, chat_id=user)
        snap = small.snapshot()
        self.assertEqual((snap.users[TG], snap.chats[TG]), (50, 40))
        self.assertEqual((snap.evicted_users, snap.evicted_chats), (950, 960))

    def test_error_log_is_a_ring_buffer(self):
        small = Stats(max_errors=5)
        for number in range(12):
            small.record_error("pipeline", f"failure {number}")
        entries = small.recent_errors(100)
        self.assertEqual(len(entries), 5)
        self.assertEqual([e.message for e in entries], [f"failure {n}" for n in (11, 10, 9, 8, 7)])  # newest first
        self.assertEqual(small.snapshot().counters["errors"], 12)  # the counter keeps counting

    def test_default_caps_are_finite(self):
        self.assertTrue(0 < stats.MAX_USERS <= 100_000)
        self.assertTrue(0 < stats.MAX_CHATS <= 100_000)
        self.assertTrue(0 < stats.MAX_ERRORS <= 1000)

    def test_an_endless_message_is_clipped(self):
        small = Stats()
        small.record_error("x" * 500, "y" * 5000)
        entry = small.recent_errors(1)[0]
        self.assertLessEqual(len(entry.message), stats.MESSAGE_CHARS)
        self.assertLessEqual(len(entry.component), stats.COMPONENT_CHARS)


class StatsErrorLogTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(start=5025.0)
        self.stats = Stats(clock=self.clock, wall=self.clock)

    def test_error_entry_has_time_component_and_short_message(self):
        self.stats.record_error("pipeline", RuntimeError("provider is down"))
        entry = self.stats.recent_errors(1)[0]
        self.assertEqual((entry.at, entry.kind, entry.component), (5025.0, stats.KIND_ERROR, "pipeline"))
        self.assertEqual(entry.message, "RuntimeError: provider is down")

    def test_failover_is_logged_and_counted_separately_from_errors(self):
        self.stats.record_failover("groq→gemini", TimeoutError("slow"))
        entry = self.stats.recent_errors(1)[0]
        self.assertEqual((entry.kind, entry.component), (stats.KIND_FAILOVER, "groq→gemini"))
        counters = self.stats.snapshot().counters
        self.assertEqual((counters["failovers"], counters["errors"]), (1, 0))

    def test_messages_never_carry_configured_secrets(self):
        keys = {"GROQ_API_KEY": KEYS[0], "GEMINI_API_KEY": KEYS[1], "TAVILY_API_KEY": KEYS[2],
                "TELEGRAM_BOT_TOKEN": "123456:TG-SENTINEL-token", "BALE_BOT_TOKEN": "654321:BALE-SENTINEL-token"}
        with mock.patch.multiple(config, **keys):
            url = f"https://api.telegram.org/file/bot{keys['TELEGRAM_BOT_TOKEN']}/x.pdf"
            self.stats.record_error("telegram-send", RuntimeError(f"failed {url} using {KEYS[0]} and {KEYS[1]}"))
            self.stats.record_failover("groq→gemini", RuntimeError(f"401 for {KEYS[2]} / {keys['BALE_BOT_TOKEN']}"))
        text = " ".join(f"{e.component} {e.message}" for e in self.stats.recent_errors(10))
        for secret in (*KEYS, keys["TELEGRAM_BOT_TOKEN"], keys["BALE_BOT_TOKEN"]):
            for start in range(len(secret) - 4):
                self.assertNotIn(secret[start:start + 5], text)

    def test_url_query_strings_are_cut_because_they_would_carry_the_user_query(self):
        error = ConnectionError("Max retries exceeded with url: /rss/search?q=%D8%B3%D9%84%D8%A7%D9%85&hl=fa (Caused by X)")
        self.stats.record_error("news-rss", error)
        message = self.stats.recent_errors(1)[0].message
        self.assertNotIn("D8%B3", message)
        self.assertNotIn("hl=fa", message)
        self.assertIn("/rss/search", message)

    def test_messages_are_a_single_line(self):
        self.stats.record_error("x", "first line\nدومین خط\r\n\tthird")
        self.assertNotIn("\n", self.stats.recent_errors(1)[0].message)

    def test_exception_without_message_shows_its_type(self):
        self.stats.record_error("tool", ValueError())
        self.assertEqual(self.stats.recent_errors(1)[0].message, "ValueError")


class StatsHooksTests(unittest.TestCase):
    """The module-level functions the rest of the project calls."""

    def setUp(self):
        patcher = mock.patch.object(stats, "stats", Stats())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_hooks_write_to_the_current_instance(self):
        stats.count("cache_hits")
        stats.touch(TG, 5, 5)
        stats.record_request(TG, 5, True)
        stats.record_error("tool", "oops")
        stats.record_failover("gemini→groq", "oops")
        snap = stats.snapshot()
        self.assertEqual(snap.counters["cache_hits"], 1)
        self.assertEqual(snap.counters["ai_requests"], 1)
        self.assertEqual((snap.counters["errors"], snap.counters["failovers"]), (1, 1))
        self.assertEqual(stats.user_usage(TG, 5).requests, 1)
        self.assertEqual(len(stats.recent_errors(10)), 2)
        self.assertEqual(stats.top_users(1)[0].user_id, 5)

    def test_a_broken_instance_never_breaks_the_caller(self):
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("bookkeeping bug")

        with mock.patch.object(stats, "stats", Broken()):
            stats.count("searches")
            stats.touch(TG, 1)
            stats.record_request(TG, 1, True)
            stats.record_error("x", "y")
            stats.record_failover("x", "y")  # none of these raises


class StatsConcurrencyTests(unittest.TestCase):
    def test_counters_and_usage_are_exact_under_concurrent_writers(self):
        shared = Stats()
        threads, per_thread = 16, 400

        def work(index):
            for _ in range(per_thread):
                shared.count("searches")
                shared.record_request(TG, index % 4, True)
                shared.record_error("pipeline", "boom")

        run_threads(threads, work)
        total = threads * per_thread
        counters = shared.snapshot().counters
        self.assertEqual(counters["searches"], total)
        self.assertEqual(counters["ai_requests"], total)
        self.assertEqual(counters["errors"], total)
        self.assertEqual(sum(row.requests for row in shared.top_users(10)), total)
        self.assertLessEqual(len(shared.recent_errors(10_000)), stats.MAX_ERRORS)

    def test_the_caps_hold_under_concurrent_writers(self):
        shared = Stats(max_users=20, max_chats=20, max_errors=10)

        def work(index):
            for number in range(300):
                shared.touch(TG, index * 1000 + number, chat_id=index * 1000 + number)
                shared.record_error("x", number)

        run_threads(8, work)
        snap = shared.snapshot()
        self.assertEqual((snap.users[TG], snap.chats[TG]), (20, 20))
        self.assertEqual(len(shared.recent_errors(1000)), 10)


class BanListTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.bans = BanList(clock=self.clock)

    def test_ban_applies_until_it_expires(self):
        self.assertTrue(self.bans.ban(TG, 7, 10))
        self.assertTrue(self.bans.is_banned(TG, 7))
        self.clock.advance(599)
        self.assertTrue(self.bans.is_banned(TG, 7))
        self.clock.advance(1)
        self.assertFalse(self.bans.is_banned(TG, 7))
        self.assertEqual(len(self.bans), 0)

    def test_platforms_have_separate_id_spaces(self):
        self.bans.ban(TG, 7, 10)
        self.assertFalse(self.bans.is_banned(BALE, 7))

    def test_unban_reports_whether_there_was_a_ban(self):
        self.bans.ban(TG, 7, 10)
        self.assertTrue(self.bans.unban(TG, 7))
        self.assertFalse(self.bans.is_banned(TG, 7))
        self.assertFalse(self.bans.unban(TG, 7))

    def test_unban_of_an_expired_ban_is_false(self):
        self.bans.ban(TG, 7, 1)
        self.clock.advance(61)
        self.assertFalse(self.bans.unban(TG, 7))

    def test_banning_again_replaces_the_duration(self):
        self.bans.ban(TG, 7, 10)
        self.bans.ban(TG, 7, 30)
        self.assertEqual(self.bans.remaining(TG, 7), 1800)

    def test_remaining_is_zero_when_not_banned(self):
        self.assertEqual(self.bans.remaining(TG, 1), 0)

    def test_active_lists_the_ones_ending_soonest_first(self):
        self.bans.ban(TG, 1, 30)
        self.bans.ban(BALE, 2, 5)
        self.bans.ban(TG, 3, 600)
        self.clock.advance(60)
        self.assertEqual([(p, u, int(left)) for p, u, left in self.bans.active()], [(BALE, 2, 240), (TG, 1, 1740), (TG, 3, 35940)])

    def test_expired_bans_vanish_from_the_list(self):
        self.bans.ban(TG, 1, 1)
        self.bans.ban(TG, 2, 10)
        self.clock.advance(120)
        self.assertEqual([row[1] for row in self.bans.active()], [2])

    def test_the_list_is_bounded_and_refuses_instead_of_evicting(self):
        small = BanList(clock=self.clock, max_entries=3)
        for user in (1, 2, 3):
            self.assertTrue(small.ban(TG, user, 10))
        self.assertFalse(small.ban(TG, 4, 10))
        self.assertFalse(small.is_banned(TG, 4))
        self.assertTrue(small.is_banned(TG, 1))
        self.assertTrue(small.ban(TG, 2, 20))  # extending an existing ban needs no free slot
        self.assertEqual(len(small), 3)

    def test_a_full_list_accepts_a_new_ban_once_old_ones_expired(self):
        small = BanList(clock=self.clock, max_entries=2)
        small.ban(TG, 1, 1)
        small.ban(TG, 2, 1)
        self.clock.advance(61)
        self.assertTrue(small.ban(TG, 3, 5))
        self.assertEqual(len(small), 1)

    def test_clear(self):
        self.bans.ban(TG, 1, 10)
        self.bans.clear()
        self.assertFalse(self.bans.is_banned(TG, 1))

    def test_concurrent_bans_and_checks_stay_consistent_and_bounded(self):
        shared = BanList(clock=self.clock, max_entries=100)

        def work(index):
            for number in range(200):
                user = index * 1000 + number
                shared.ban(TG, user, 5)
                shared.is_banned(TG, user)
                shared.active()

        run_threads(8, work)
        self.assertEqual(len(shared), 100)

    def test_module_functions_follow_the_current_instance(self):
        with mock.patch.object(bans, "bans", self.bans):
            self.assertTrue(bans.ban(TG, 5, 10))
            self.assertTrue(bans.is_banned(TG, 5))
            self.assertEqual(bans.active()[0][1], 5)
            self.assertEqual(bans.remaining(TG, 5), 600)
            self.assertTrue(bans.unban(TG, 5))
            bans.ban(TG, 6, 1)
            bans.clear()
            self.assertEqual(bans.active(), [])


class KeyPoolAdminTests(unittest.TestCase):
    def setUp(self):
        pin_rotation_settings(self)
        self.clock = FakeClock()
        self.pool = KeyPool("test", lambda: list(KEYS), clock=self.clock)

    def test_snapshot_of_a_fresh_pool(self):
        status = self.pool.snapshot()
        self.assertEqual((status.total, status.available, status.cooling, status.rotations, status.failures), (3, 3, (), 0, 0))

    def test_snapshot_reports_cooling_keys_by_index_with_seconds_and_reason(self):
        failing = [RATE_LIMITED, AUTH_FAILED]

        def fn(key):
            if key == KEYS[0]:
                raise FakeHttpError(429)
            if key == KEYS[1]:
                raise FakeHttpError(401)
            return "ok"

        self.assertEqual(self.pool.call(fn), "ok")  # key 0 rate-limited, key 1 invalid, key 2 answers
        status = self.pool.snapshot()
        self.assertEqual((status.total, status.available), (3, 1))
        by_index = {index: (left, reason) for index, left, reason in status.cooling}
        self.assertEqual(sorted(by_index), [0, 1])
        self.assertEqual([by_index[0][1], by_index[1][1]], failing)
        self.assertEqual(by_index[0][0], config.KEY_COOLDOWN_RATE_LIMIT)
        self.assertEqual(by_index[1][0], config.KEY_COOLDOWN_AUTH)
        self.clock.advance(10)
        self.assertEqual(dict((i, left) for i, left, _ in self.pool.snapshot().cooling)[0], config.KEY_COOLDOWN_RATE_LIMIT - 10)

    def test_snapshot_never_contains_key_material(self):
        self.pool.call(lambda key: raise_http(429) if key == KEYS[0] else "ok")
        text = repr(self.pool.snapshot())
        for key in KEYS:
            for start in range(len(key) - 4):
                self.assertNotIn(key[start:start + 5], text)

    def test_cooldown_ends_and_the_key_is_available_again(self):
        self.pool.call(lambda key: raise_http(429) if key == KEYS[0] else "ok")
        self.clock.advance(config.KEY_COOLDOWN_RATE_LIMIT + 1)
        self.assertEqual(self.pool.snapshot().available, 3)

    def test_rotations_and_failures_are_counted(self):
        def fn(key):
            if key != KEYS[2]:
                raise FakeHttpError(429)
            return "ok"

        self.pool.call(fn)
        status = self.pool.snapshot()
        self.assertEqual(status.failures, 2)
        self.assertEqual(status.rotations, 2)  # moved on from key 0 and from key 1

    def test_probe_of_a_working_key_returns_none_and_lifts_its_cooldown(self):
        self.pool.call(lambda key: raise_http(429) if key == KEYS[0] else "ok")
        self.assertEqual(self.pool.snapshot().available, 2)
        self.assertIsNone(self.pool.probe(0, lambda key: "fine"))
        self.assertEqual(self.pool.snapshot().available, 3)

    def test_probe_targets_exactly_one_key_and_ignores_its_cooldown(self):
        self.pool.call(lambda key: raise_http(429) if key == KEYS[1] else "ok")
        used = []
        self.pool.probe(1, used.append)  # key 1 is cooling, but the test still goes to it
        self.assertEqual(used, [KEYS[1]])

    def test_probe_of_a_rate_limited_key_returns_the_failure_and_starts_a_cooldown(self):
        failure = self.pool.probe(2, lambda key: raise_http(429))
        self.assertEqual(failure.kind, RATE_LIMITED)
        status = self.pool.snapshot()
        self.assertEqual([(i, reason) for i, _, reason in status.cooling], [(2, RATE_LIMITED)])
        self.assertEqual(status.failures, 1)
        self.assertEqual(status.rotations, 0)

    def test_probe_of_an_invalid_key(self):
        failure = self.pool.probe(0, lambda key: raise_http(401))
        self.assertEqual(failure.kind, AUTH_FAILED)
        self.assertEqual(self.pool.snapshot().cooling[0][1], config.KEY_COOLDOWN_AUTH)

    def test_probe_of_a_network_error_is_transient(self):
        failure = self.pool.probe(0, lambda key: raise_error(ConnectionError("down")))
        self.assertEqual(failure.kind, TRANSIENT)

    def test_probe_applies_the_check_to_a_returned_response(self):
        response = mock.Mock(status_code=432)
        failure = self.pool.probe(0, lambda key: response, check=lambda r: Failure(RATE_LIMITED) if r.status_code == 432 else None)
        self.assertEqual(failure.kind, RATE_LIMITED)

    def test_probe_reraises_what_is_not_a_key_problem_and_changes_nothing(self):
        with self.assertRaises(ValueError):
            self.pool.probe(0, lambda key: raise_error(ValueError("bug")))
        status = self.pool.snapshot()
        self.assertEqual((status.cooling, status.failures), ((), 0))

    def test_probe_outside_the_key_list_raises_index_error(self):
        for index in (-1, 3, 99):
            with self.assertRaises(IndexError):
                self.pool.probe(index, lambda key: "x")

    def test_reset_cooldowns_returns_how_many_keys_were_cooling(self):
        self.pool.call(lambda key: raise_http(429) if key != KEYS[2] else "ok")
        self.assertEqual(self.pool.reset_cooldowns(), 2)
        self.assertEqual(self.pool.snapshot().available, 3)
        self.assertEqual(self.pool.reset_cooldowns(), 0)

    def test_reset_cooldowns_keeps_the_since_start_counters(self):
        self.pool.call(lambda key: raise_http(429) if key == KEYS[0] else "ok")
        self.pool.reset_cooldowns()
        self.assertEqual(self.pool.snapshot().failures, 1)

    def test_concurrent_probes_calls_snapshots_and_resets_stay_consistent(self):
        errors = []

        def work(index):
            try:
                for _ in range(100):
                    if index % 4 == 0:
                        self.pool.probe(index % 3, lambda key: raise_http(429))
                    elif index % 4 == 1:
                        self.pool.call(lambda key: "ok")
                    elif index % 4 == 2:
                        status = self.pool.snapshot()
                        assert status.available + len(status.cooling) == status.total == 3
                    else:
                        self.pool.reset_cooldowns()
            except Exception as e:  # collected, because an exception inside a thread would otherwise vanish
                errors.append(e)

        run_threads(8, work)
        self.assertEqual(errors, [])
        self.assertEqual(self.pool.snapshot().failures, 200)  # exactly the 2 probing threads x 100 failures

    def test_empty_pool(self):
        empty = KeyPool("none", lambda: [], clock=self.clock)
        status = empty.snapshot()
        self.assertEqual((status.total, status.available), (0, 0))


class RuntimeSettingsTests(unittest.TestCase):
    def setUp(self):
        pinned = (
            ("SEARCH_PLANNER_ENABLED", True), ("RATE_LIMIT_MAX", 20), ("RATE_LIMIT_WINDOW_SECONDS", 60.0),
            ("LONG_MODE_MAX_TOKENS", 4096), ("LONG_MODE_COST", 3),
        )
        for name, value in pinned:
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings = RuntimeSettings()

    def test_the_whitelist_is_exactly_the_five_documented_settings(self):
        self.assertEqual(
            [setting.name for setting in admin.SETTINGS],
            ["SEARCH_PLANNER_ENABLED", "RATE_LIMIT_MAX", "RATE_LIMIT_WINDOW_SECONDS", "LONG_MODE_MAX_TOKENS", "LONG_MODE_COST"],
        )

    def test_set_assigns_the_config_attribute(self):
        self.settings.set("RATE_LIMIT_MAX", 5)
        self.settings.set("RATE_LIMIT_WINDOW_SECONDS", 30)
        self.settings.set("SEARCH_PLANNER_ENABLED", False)
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS, config.SEARCH_PLANNER_ENABLED), (5, 30.0, False))
        self.assertIsInstance(config.RATE_LIMIT_MAX, int)
        self.assertIsInstance(config.RATE_LIMIT_WINDOW_SECONDS, float)

    def test_current_and_default_values(self):
        self.settings.set("RATE_LIMIT_MAX", 7)
        self.assertEqual((self.settings.current("RATE_LIMIT_MAX"), self.settings.default("RATE_LIMIT_MAX")), (7, 20))

    def test_anything_outside_the_whitelist_is_refused(self):
        for name in ("GROQ_API_KEY", "ALLOWED_USERS", "ADMIN_TELEGRAM_IDS", "TELEGRAM_BOT_TOKEN", "MODEL_FAST", "nope"):
            before = getattr(config, name, None)
            with self.assertRaises(KeyError):
                self.settings.set(name, 1)
            self.assertEqual(getattr(config, name, None), before)

    def test_out_of_range_and_wrongly_typed_values_are_refused_and_change_nothing(self):
        bad = [("RATE_LIMIT_MAX", -1), ("RATE_LIMIT_MAX", 1001), ("RATE_LIMIT_MAX", True), ("RATE_LIMIT_MAX", "5"),
               ("RATE_LIMIT_MAX", float("nan")), ("RATE_LIMIT_WINDOW_SECONDS", 0), ("RATE_LIMIT_WINDOW_SECONDS", 86401),
               ("RATE_LIMIT_WINDOW_SECONDS", float("inf")), ("SEARCH_PLANNER_ENABLED", 1), ("SEARCH_PLANNER_ENABLED", "on")]
        for name, value in bad:
            with self.assertRaises(ValueError, msg=(name, value)):
                self.settings.set(name, value)
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS, config.SEARCH_PLANNER_ENABLED), (20, 60.0, True))

    def test_range_edges_are_accepted(self):
        edges = (("RATE_LIMIT_MAX", 0), ("RATE_LIMIT_MAX", 1000), ("RATE_LIMIT_WINDOW_SECONDS", 1), ("RATE_LIMIT_WINDOW_SECONDS", 86400))
        for name, value in edges:
            self.settings.set(name, value)

    def test_reset_restores_every_env_value_and_reports_what_changed(self):
        self.settings.set("RATE_LIMIT_MAX", 5)
        self.settings.set("SEARCH_PLANNER_ENABLED", False)
        self.assertEqual(self.settings.reset(), ["SEARCH_PLANNER_ENABLED", "RATE_LIMIT_MAX"])
        self.assertEqual((config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW_SECONDS, config.SEARCH_PLANNER_ENABLED), (20, 60.0, True))
        self.assertEqual(self.settings.reset(), [])

    def test_the_env_values_are_remembered_from_construction_not_from_the_latest_change(self):
        self.settings.set("RATE_LIMIT_MAX", 5)
        self.settings.set("RATE_LIMIT_MAX", 9)
        self.settings.reset()
        self.assertEqual(config.RATE_LIMIT_MAX, 20)

    def test_concurrent_changes_never_leave_an_invalid_value(self):
        errors = []

        def work(index):
            try:
                for number in range(100):
                    self.settings.set("RATE_LIMIT_MAX", (index * 100 + number) % 1001)
                    self.settings.set("SEARCH_PLANNER_ENABLED", number % 2 == 0)
                    if number % 25 == 0:
                        self.settings.reset()
            except Exception as e:
                errors.append(e)

        run_threads(8, work)
        self.assertEqual(errors, [])
        self.assertTrue(0 <= config.RATE_LIMIT_MAX <= 1000)
        self.assertIsInstance(config.SEARCH_PLANNER_ENABLED, bool)
        self.settings.reset()
        self.assertEqual((config.RATE_LIMIT_MAX, config.SEARCH_PLANNER_ENABLED), (20, True))

    def test_rows_pair_current_with_default(self):
        self.settings.set("RATE_LIMIT_MAX", 3)
        rows = {setting.name: (current, default) for setting, current, default in self.settings.rows()}
        self.assertEqual(rows["RATE_LIMIT_MAX"], (3, 20))
        self.assertEqual(rows["SEARCH_PLANNER_ENABLED"], (True, True))


class LimiterAndSessionHelpersTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("RATE_LIMIT_MAX", 3), ("RATE_LIMIT_WINDOW_SECONDS", 60.0)):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clock = FakeClock()
        self.limiter = ratelimit.RateLimiter(clock=self.clock)

    def test_window_count_counts_accepted_requests_inside_the_window_without_changing_anything(self):
        self.limiter.check(TG, 1)
        self.clock.advance(30)
        self.limiter.check(TG, 1)
        self.assertEqual(self.limiter.window_count(TG, 1), 2)
        self.assertEqual(self.limiter.window_count(TG, 1), 2)  # reading does not count
        self.clock.advance(31)
        self.assertEqual(self.limiter.window_count(TG, 1), 1)
        self.assertEqual(self.limiter.window_count(TG, 2), 0)
        self.assertEqual(len(self.limiter), 1)  # asking about user 2 created no entry

    def test_forget_clears_one_user_only(self):
        for _ in range(3):
            self.limiter.check(TG, 1)
        self.limiter.check(TG, 2)
        self.assertFalse(self.limiter.check(TG, 1).allowed)
        self.assertTrue(self.limiter.forget(TG, 1))
        self.assertTrue(self.limiter.check(TG, 1).allowed)
        self.assertEqual(self.limiter.window_count(TG, 2), 1)
        self.assertFalse(self.limiter.forget(TG, 99))

    def test_check_rate_limit_feeds_the_stats(self):
        recorded = Stats()
        with mock.patch.object(ratelimit, "limiter", self.limiter), mock.patch.object(stats, "stats", recorded):
            for _ in range(5):
                ratelimit.check_rate_limit(TG, 1)
        usage = recorded.user(TG, 1)
        self.assertEqual((usage.requests, usage.blocks), (3, 2))
        counters = recorded.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (3, 2))

    def test_check_rate_limit_counts_requests_even_when_the_limit_is_off(self):
        recorded = Stats()
        with mock.patch.object(config, "RATE_LIMIT_MAX", 0), mock.patch.object(ratelimit, "limiter", self.limiter), \
                mock.patch.object(stats, "stats", recorded):
            ratelimit.check_rate_limit(TG, 1)
        self.assertEqual(recorded.snapshot().counters["ai_requests"], 1)

    def test_session_peek_never_creates_a_session(self):
        store = SessionStore()
        self.assertIsNone(store.peek(TG, 5))
        self.assertIsNone(store.peek(TG, 5))
        session = store.get(TG, 5)
        self.assertIs(store.peek(TG, 5), session)
        self.assertIsNone(store.peek(BALE, 5))


if __name__ == "__main__":
    unittest.main()
