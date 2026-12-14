"""Long mode costs more of the rate limit: the weighted sliding window, and how both adapters apply it.

The limiter tests drive ``RateLimiter`` on a fake clock with a limit of 6 slots per 60 seconds and a long-mode cost of 3, so
two long requests fill a window. The adapter tests reuse the platform drivers of ``test_ratelimit_adapters`` and run the same
scenarios on Telegram and on Bale.
"""
import threading
import unittest
from unittest import mock

import config
from bot import messages
from core import ratelimit, stats
from core.ratelimit import ALLOWED, RateLimiter, check_rate_limit, is_long_request, request_cost
from core.session import PLATFORM_TELEGRAM, Session, sessions
from tests.helpers import BaseTestCase, FakeClock, tg_call
from tests.test_ratelimit_adapters import (
    EXEMPT_COMMANDS, METERED_COMMANDS, WINDOW, BaleDriver, LimitFixture, TelegramDriver,
)

TG = PLATFORM_TELEGRAM
LIMIT, COST = 6, 3


def pin(testcase, **values):
    for name, value in values.items():
        patcher = mock.patch.object(config, name, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)


# ---------------------------------------------------------------- the limiter
class WeightedLimiterTests(unittest.TestCase):
    def setUp(self):
        pin(self, RATE_LIMIT_MAX=LIMIT, RATE_LIMIT_WINDOW_SECONDS=60.0, LONG_MODE_COST=COST)
        self.clock = FakeClock()
        self.limiter = RateLimiter(clock=self.clock)

    def check(self, cost=1, user=1):
        return self.limiter.check(TG, user, cost)

    def test_a_request_of_cost_three_uses_three_slots(self):
        self.assertTrue(self.check(3).allowed)
        self.assertEqual(self.limiter.window_count(TG, 1), 3)

    def test_filling_the_window_exactly_is_allowed_and_one_slot_more_is_not(self):
        self.assertTrue(self.check(3).allowed)
        self.assertTrue(self.check(3).allowed)          # 6 of 6
        self.assertFalse(self.check(1).allowed)         # a 7th slot

    def test_a_request_that_does_not_fit_is_rejected_even_though_some_slots_are_free(self):
        for _ in range(4):
            self.assertTrue(self.check(1).allowed)      # 4 of 6
        self.assertFalse(self.check(3).allowed)         # would be 7
        self.assertTrue(self.check(2).allowed)          # exactly 6

    def test_a_rejected_request_records_nothing(self):
        for _ in range(4):
            self.check(1)
        for _ in range(5):
            self.assertFalse(self.check(3).allowed)
        self.assertEqual(self.limiter.window_count(TG, 1), 4)

    def test_normal_requests_still_cost_one_slot(self):
        self.assertEqual([self.check().allowed for _ in range(LIMIT + 1)], [True] * LIMIT + [False])
        self.assertEqual(self.limiter.window_count(TG, 1), LIMIT)

    def test_a_cost_above_the_limit_is_clamped_so_the_request_stays_possible(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 2):
            self.assertTrue(self.check(3).allowed)       # clamped to 2: takes the whole window
            self.assertEqual(self.limiter.window_count(TG, 1), 2)
            self.assertFalse(self.check(3).allowed)
            self.assertFalse(self.check(1).allowed)
            self.clock.advance(60)
            self.assertTrue(self.check(3).allowed)

    def test_even_an_absurd_cost_or_a_limit_of_one_works(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            self.assertTrue(self.check(10 ** 9).allowed)
            self.assertFalse(self.check(10 ** 9).allowed)
            self.clock.advance(60)
            self.assertTrue(self.check(10 ** 9).allowed)
        self.assertEqual(len(self.limiter._entries[(TG, 1)].hits), 1)

    def test_a_cost_below_one_counts_as_one(self):
        for cost in (0, -4):
            self.limiter.reset()
            self.assertEqual([self.check(cost).allowed for _ in range(LIMIT + 1)], [True] * LIMIT + [False])

    def test_an_entry_never_holds_more_than_the_limit(self):
        for cost in (3, 1, 2, 3, 3, 1, 1, 1):
            self.check(cost)
            self.assertLessEqual(len(self.limiter._entries[(TG, 1)].hits), LIMIT)

    def test_the_slots_of_one_request_expire_together(self):
        self.check(3)
        self.clock.advance(59.9)
        self.assertEqual(self.limiter.window_count(TG, 1), 3)
        self.clock.advance(0.1)
        self.assertEqual(self.limiter.window_count(TG, 1), 0)

    def test_retry_after_waits_for_enough_slots_to_expire(self):
        self.check(1)                  # t=0
        self.clock.advance(10)
        self.check(2)                  # t=10
        self.clock.advance(10)
        self.check(2)                  # t=20: 5 of 6 in use
        self.clock.advance(10)         # t=30
        decision = self.check(3)       # needs 2 slots to expire: the one from t=0 and the first one from t=10
        self.assertEqual((decision.allowed, decision.retry_after), (False, 40))
        self.clock.advance(39)         # t=69: one second early
        decision = self.check(3)
        self.assertEqual((decision.allowed, decision.retry_after), (False, 1))
        self.clock.advance(1)          # t=70
        self.assertTrue(self.check(3).allowed)

    def test_a_weighted_request_waits_longer_than_a_normal_one_when_the_window_is_full(self):
        for cost, wait in ((1, 0), (1, 5), (1, 1), (3, 1)):
            self.clock.advance(wait)
            self.assertTrue(self.check(cost).allowed)   # slots at t=0, 5, 6, 7, 7, 7
        self.clock.advance(1)                           # t=8
        normal, weighted = self.check(1), self.check(3)
        self.assertEqual((normal.allowed, normal.retry_after), (False, 52))     # the slot from t=0
        self.assertEqual((weighted.allowed, weighted.retry_after), (False, 58))  # three slots must expire: up to t=6

    def test_retry_after_is_at_least_one_second_and_rounds_up(self):
        self.check(6)
        self.clock.advance(59.5)
        decision = self.check(3)
        self.assertEqual((decision.allowed, decision.retry_after), (False, 1))

    def test_the_notice_is_requested_once_per_window_for_weighted_requests_too(self):
        self.check(6)                                   # t=0: the window is full
        self.clock.advance(1)
        first = self.check(3)
        self.assertEqual((first.allowed, first.notify), (False, True))
        self.clock.advance(1)
        self.assertFalse(self.check(3).notify)          # long again
        self.assertFalse(self.check(1).notify)          # a normal request in between
        self.clock.advance(59)                          # t=61: the window slid past the t=0 slots
        self.assertTrue(self.check(6).allowed)
        self.clock.advance(1)                           # t=62: 61 s after the first notice
        again = self.check(3)
        self.assertEqual((again.allowed, again.notify), (False, True))

    def test_a_notice_is_not_repeated_within_the_window_after_other_requests_were_accepted(self):
        self.check(3)
        self.check(3)
        self.assertTrue(self.check(3).notify)
        self.clock.advance(30)
        self.assertFalse(self.check(3).notify)

    def test_concurrent_weighted_requests_never_overbook_the_window(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 20):
            workers, accepted = 24, []
            barrier = threading.Barrier(workers)

            def worker():
                barrier.wait()
                accepted.append(self.check(3).allowed)

            threads = [threading.Thread(target=worker) for _ in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(sum(accepted), 6)           # 6 * 3 = 18; a 7th would need 21 of 20
            self.assertEqual(self.limiter.window_count(TG, 1), 18)

    def test_a_disabled_limit_stores_nothing_whatever_the_cost(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 0):
            self.assertIs(self.check(3), ALLOWED)
        self.assertEqual(len(self.limiter), 0)

    def test_forget_clears_weighted_slots(self):
        self.check(3)
        self.assertTrue(self.limiter.forget(TG, 1))
        self.assertEqual(self.limiter.window_count(TG, 1), 0)


class CostRuleTests(BaseTestCase):
    def test_request_cost_follows_the_configured_value_at_call_time(self):
        self.assertEqual((request_cost(False), request_cost(True)), (1, 3))
        for value in (1, 2, 7):
            with mock.patch.object(config, "LONG_MODE_COST", value):
                self.assertEqual((request_cost(False), request_cost(True)), (1, value))

    def test_a_nonsense_cost_never_drops_below_one(self):
        for value in (0, -3):
            with mock.patch.object(config, "LONG_MODE_COST", value):
                self.assertEqual(request_cost(True), 1)

    def test_only_long_mode_without_exam_mode_is_a_long_request(self):
        self.assertTrue(is_long_request(Session(long_mode=True)))
        self.assertFalse(is_long_request(Session(long_mode=True, exam_mode=True)))
        self.assertFalse(is_long_request(Session(exam_mode=True)))
        self.assertFalse(is_long_request(Session()))
        self.assertFalse(is_long_request(None))

    def test_check_rate_limit_weights_long_requests_and_counts_each_request_once(self):
        limiter = RateLimiter(clock=FakeClock())
        with mock.patch.object(ratelimit, "limiter", limiter), mock.patch.object(config, "RATE_LIMIT_MAX", LIMIT):
            self.assertTrue(check_rate_limit(TG, 5, long_mode=True).allowed)
            self.assertTrue(check_rate_limit(TG, 5, True).allowed)
            self.assertFalse(check_rate_limit(TG, 5, long_mode=True).allowed)
            self.assertFalse(check_rate_limit(TG, 5).allowed)                 # normal, but the window is full
            self.assertEqual(limiter.window_count(TG, 5), LIMIT)
        counters = stats.snapshot().counters
        self.assertEqual((counters["ai_requests"], counters["rate_limit_blocks"]), (2, 2))  # requests, not slots

    def test_long_mode_defaults_to_one_slot_per_call_for_old_callers(self):
        limiter = RateLimiter(clock=FakeClock())
        with mock.patch.object(ratelimit, "limiter", limiter), mock.patch.object(config, "RATE_LIMIT_MAX", LIMIT):
            check_rate_limit(TG, 5)
        self.assertEqual(limiter.window_count(TG, 5), 1)


# ---------------------------------------------------------------- both adapters
class LongFixture(LimitFixture):
    """The limiter fixture with a window of 6 slots, so two long requests (3 slots each) fill it."""

    def setUp(self):
        super().setUp()
        self.start_patch(mock.patch.object(config, "RATE_LIMIT_MAX", LIMIT))

    def go_long(self, chat=111, exam=False):
        session = self.session(chat)
        session.long_mode, session.exam_mode = True, exam

    def used(self, user=111):
        return self.limiter.window_count(self.platform, user)


class LongScenarios(LongFixture):
    """Behaviour that must be identical on every platform."""

    def test_a_long_mode_text_request_uses_three_slots(self):
        self.go_long()
        self.text(111)
        self.assertEqual(self.used(), COST)
        self.text(111)
        self.assertEqual(self.used(), LIMIT)
        self.text(111)                                   # the third long request does not fit
        self.assertEqual(self.provider_calls, ["chat"] * 2)
        self.assertEqual(len(self.notices()), 1)

    def test_a_normal_request_still_uses_one_slot(self):
        for _ in range(LIMIT):
            self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * LIMIT)
        self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * LIMIT)
        self.assertEqual(len(self.notices()), 1)

    def test_exam_mode_still_costs_one_slot_even_when_long_mode_is_on(self):
        self.go_long(exam=True)
        for _ in range(LIMIT):
            self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * LIMIT)
        self.assertEqual(self.notices(), [])

    def test_voice_photo_and_pdf_in_long_mode_cost_three_and_are_blocked_before_any_download(self):
        for kind in ("voice", "photo", "pdf"):
            with self.subTest(kind=kind):
                self.limiter.reset()
                self.go_long()
                send = getattr(self, kind)
                downloads, calls, notices = self.downloads(), len(self.provider_calls), len(self.notices())
                send(111)
                send(111)
                self.assertEqual(self.downloads() - downloads, 2)
                self.assertEqual(self.used(), LIMIT)
                downloads, calls = self.downloads(), len(self.provider_calls)
                send(111)                                # does not fit
                self.assertEqual(self.downloads(), downloads, "downloaded although over the limit")
                self.assertEqual(len(self.provider_calls), calls, "called a provider although over the limit")
                self.assertEqual(len(self.notices()), notices + 1)

    def test_a_long_mode_voice_message_is_one_weighted_request_not_two(self):
        self.go_long()
        self.voice(111)
        self.assertEqual(self.provider_calls, ["stt", "chat"])
        self.assertEqual(self.used(), COST)

    def test_turning_long_mode_off_brings_the_cost_back_to_one(self):
        self.go_long()
        self.text(111)                                   # 3 slots
        self.command(111, "/long_off")
        for _ in range(COST):
            self.text(111)                               # 3 more
        self.assertEqual(self.provider_calls, ["chat"] * (1 + COST))
        self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * (1 + COST))
        self.assertEqual(len(self.notices()), 1)

    def test_commands_that_call_a_provider_cost_one_slot_even_in_long_mode(self):
        for line in METERED_COMMANDS:
            with self.subTest(command=line):
                self.limiter.reset()
                self.go_long()
                notices = len(self.notices())
                for _ in range(LIMIT):
                    self.command(111, line)
                self.assertEqual(self.used(), LIMIT)
                self.assertEqual(len(self.notices()), notices, "a command was weighted like a long-mode answer")
                self.command(111, line)
                self.assertEqual(len(self.notices()), notices + 1)

    def test_free_actions_stay_free_in_long_mode_even_over_the_limit(self):
        self.go_long()
        self.text(111)
        self.text(111)                                   # the window is full
        for _ in range(3):
            for line in EXEMPT_COMMANDS:
                self.command(111, line)
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.used(), LIMIT)

    def test_the_notice_names_the_wait_for_the_weighted_request(self):
        self.go_long()
        self.text(111)                                   # t=0: 3 slots
        self.clock.advance(20)
        self.text(111)                                   # t=20: 3 slots, the window is full
        self.clock.advance(5)
        self.text(111)                                   # t=25: needs the three slots of t=0 to expire
        (notice,) = self.notices()
        self.assertEqual(notice, messages.rate_limited_text(35))
        for _ in range(5):
            self.text(111)
        self.assertEqual(len(self.notices()), 1)         # once per window
        self.clock.advance(35)                           # t=60: the first long request is a minute old
        self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * 3)

    def test_a_small_limit_clamps_the_cost_so_long_mode_stays_possible(self):
        self.start_patch(mock.patch.object(config, "RATE_LIMIT_MAX", 2))
        self.go_long()
        self.text(111)
        self.text(111)
        self.assertEqual(self.provider_calls, ["chat"])
        self.clock.advance(WINDOW)
        self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * 2)

    def test_the_cost_is_read_from_config_at_call_time(self):
        self.go_long()
        with mock.patch.object(config, "LONG_MODE_COST", 2):
            for _ in range(3):
                self.text(111)
            self.assertEqual(self.provider_calls, ["chat"] * 3)
            self.text(111)
            self.assertEqual(self.provider_calls, ["chat"] * 3)
        self.limiter.reset()
        with mock.patch.object(config, "LONG_MODE_COST", 1):
            for _ in range(LIMIT):
                self.text(111)
            self.assertEqual(self.provider_calls, ["chat"] * (3 + LIMIT))

    def test_a_disabled_limit_ignores_the_cost(self):
        self.start_patch(mock.patch.object(config, "RATE_LIMIT_MAX", 0))
        self.go_long()
        for _ in range(20):
            self.text(111)
        self.assertEqual(self.provider_calls, ["chat"] * 20)
        self.assertEqual(len(self.limiter), 0)

    def test_the_weight_follows_the_chat_setting_but_the_slots_belong_to_the_user(self):
        self.go_long(chat=900)                           # long mode is a setting of the (group) chat
        self.text(111, chat=900)
        self.text(222, chat=900)
        self.assertEqual((self.used(111), self.used(222)), (COST, COST))   # each person pays for their own request
        self.text(111, chat=900)
        self.text(111, chat=900)                         # 111 is full now
        self.assertEqual(self.provider_calls, ["chat"] * 3)
        self.text(222, chat=900)                         # 222 still has room
        self.assertEqual(self.provider_calls, ["chat"] * 4)

    def test_a_chat_without_a_session_is_charged_one_slot_and_gets_no_session_from_the_check(self):
        self.assertIsNone(sessions.peek(self.platform, 555))
        self.assertFalse(self.app_chat_is_long(555))
        self.assertIsNone(sessions.peek(self.platform, 555))


class TelegramLongTests(LongScenarios, TelegramDriver, BaseTestCase):
    def app_chat_is_long(self, chat):
        return self.app._chat_is_long(chat)

    def test_the_next_question_button_costs_one_slot_even_in_long_mode(self):
        self.go_long()
        for _ in range(LIMIT):
            self.app.on_quiz_callback(tg_call("quiz:next", chat=111, user=111))
        self.assertEqual(self.provider_calls, ["quiz"] * LIMIT)
        self.assertEqual(self.notices(), [])


class BaleLongTests(LongScenarios, BaleDriver, BaseTestCase):
    def app_chat_is_long(self, chat):
        return self.app._chat_is_long(chat)

    def test_unknown_commands_are_answered_by_the_ai_and_weighted_in_long_mode(self):
        self.go_long()
        self.text(111, "/something")
        self.assertEqual(self.used(), COST)


if __name__ == "__main__":
    unittest.main()
