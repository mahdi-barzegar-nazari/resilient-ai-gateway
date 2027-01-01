import threading

from bot import bale_handler as bh
from core.session import PLATFORM_BALE, sessions
from tests.helpers import BaseTestCase, FakeResponse
from unittest import mock
from utils.lanes import Lanes

WAIT = 5   # a safety net for a broken implementation; a passing test never waits


class LaneTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.lanes = Lanes(4)
        self.addCleanup(self.lanes.shutdown)

    def test_one_key_runs_in_order_and_one_at_a_time(self):
        gate, seen = threading.Event(), []
        self.lanes.submit("a", lambda: (gate.wait(WAIT), seen.append(1)))
        self.lanes.submit("a", lambda: seen.append(2))
        self.lanes.submit("a", lambda: seen.append(3))
        gate.set()
        self.lanes.shutdown()
        self.assertEqual(seen, [1, 2, 3])

    def test_another_key_does_not_wait(self):
        other_ran, waited = threading.Event(), []
        self.lanes.submit("slow", lambda: waited.append(other_ran.wait(WAIT)))
        self.lanes.submit("other", other_ran.set)
        self.lanes.shutdown()
        self.assertEqual(waited, [True])

    def test_a_failing_job_does_not_strand_its_lane(self):
        seen = []
        with self.assertLogs("utils.lanes", "ERROR"):
            self.lanes.submit("a", lambda: 1 / 0)
            self.lanes.submit("a", lambda: seen.append("next"))
            self.lanes.shutdown()
        self.assertEqual(seen, ["next"])


class Held:
    """Stands in for ``Lanes``: keeps the jobs so a test can see the lane of each and run them later."""

    def __init__(self):
        self.jobs = []

    def submit(self, key, job):
        self.jobs.append((key[1], job))


def text(body, chat=60):
    return {"message": {"chat": {"id": chat}, "from": {"id": chat}, "text": body}}


PHOTO = {"message": {"chat": {"id": 60}, "from": {"id": 60}, "photo": [{"file_id": "p"}]}}


def press(data):
    return {"callback_query": {"id": "c", "data": data, "from": {"id": 60}, "message": {"chat": {"id": 60}, "message_id": 1}}}


class BaleDispatchTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp("TEST-BALE-TOKEN")
        self.app._lanes = self.held = Held()
        patcher = mock.patch("requests.post", return_value=FakeResponse({"ok": True}))
        self.post = patcher.start()
        self.addCleanup(patcher.stop)

    def lanes_of(self, *updates):
        self.held.jobs.clear()
        for update in updates:
            self.app.dispatch(update)
        return [name for name, _ in self.held.jobs]

    def test_text_files_and_slow_buttons_have_their_own_lanes(self):
        self.assertEqual(self.lanes_of(text("سلام"), PHOTO, press("t:quiz")), ["text", "media", "button"])

    def test_switches_apply_at_once_so_later_messages_see_them(self):
        self.assertEqual(self.lanes_of(text("/exam_on"), press("cmd:memory_on")), [])
        session = sessions.get(PLATFORM_BALE, 60)
        self.assertTrue(session.exam_mode and session.memory_on)

    def test_in_bridge_mode_everything_of_the_chat_keeps_one_order(self):
        with mock.patch.object(bh.bridge_commands, "mode_on", return_value=True):
            self.assertEqual(self.lanes_of(text("سلام"), PHOTO), ["bridge", "bridge"])

    def test_a_queued_message_keeps_the_mode_it_arrived_in(self):
        with mock.patch.object(bh.bridge_commands, "mode_on", return_value=True):
            self.lanes_of(text("سلام"))
        with mock.patch.object(bh.bridge_commands, "mode_on", return_value=False), \
                mock.patch.object(self.app, "bridge_send") as bridge_send, mock.patch.object(self.app, "answer") as answer:
            self.held.jobs[0][1]()
        bridge_send.assert_called_once()
        answer.assert_not_called()

    def test_without_workers_an_update_is_handled_at_once(self):
        self.app._lanes = None
        with mock.patch.object(self.app, "answer") as answer:
            self.app.dispatch(text("سلام"))
        answer.assert_called_once()
