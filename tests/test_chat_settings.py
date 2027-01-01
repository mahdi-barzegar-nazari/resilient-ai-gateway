"""Settings that survive a restart, and the /clear that must not be undone by a slow answer."""
import threading
import unittest
from unittest import mock

import config
from bot import bridge_commands
from core import chat_settings, pipeline
from core.chat_settings import ChatSettings
from core.session import PLATFORM_BALE as BALE, PLATFORM_TELEGRAM as TG, SETTING_ACTIONS, Session, SessionStore
from services import settings_store
from services.settings_store import MemorySettingsStore, StoreError, SupabaseSettingsStore
from tests.helpers import BaseTestCase, FakeResponse

KEY = "sb_secret_TESTKEY1234567890"


class FakeStore:
    """A persistent store that keeps rows in a dict (what Supabase would keep across a restart)."""

    persistent = True

    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.saves = []
        self.fail_load = self.fail_save = False

    def load_all(self):
        if self.fail_load:
            raise StoreError("Supabase unreachable: ConnectionError")
        return {key: dict(value) for key, value in self.rows.items()}

    def save(self, platform, chat_id, data):
        if self.fail_save:
            raise StoreError("Supabase answered 500: boom")
        self.saves.append(((platform, chat_id), dict(data)))
        self.rows[(platform, chat_id)] = dict(data)


class FakeHttp:
    def __init__(self, response=None, error=None):
        self.calls, self.response, self.error = [], response or FakeResponse([]), error

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json, "headers": headers, "timeout": timeout})
        if self.error:
            raise self.error
        return self.response


# ---------------------------------------------------------------- the session's saved view
class SessionSavedTests(unittest.TestCase):
    def test_a_new_session_saves_every_switch_off_and_the_fast_model(self):
        self.assertEqual(Session().to_saved(), {
            "memory_on": False, "exam_mode": False, "long_mode": False, "show_model": False, "voice_replies": False,
            "bridge_on": False, "model": "fast",
        })

    def test_only_switches_are_saved_never_text(self):
        session = Session()
        session.history = [{"role": "user", "content": "secret"}]
        session.last_answer = "secret answer"
        session.quiz = {"q": "x"}
        saved = session.to_saved()
        self.assertNotIn("secret", repr(saved))
        self.assertEqual(set(saved), {"memory_on", "exam_mode", "long_mode", "show_model", "voice_replies", "bridge_on", "model"})

    def test_a_round_trip_restores_everything(self):
        first = Session()
        for action in ("smart", "memory_on", "exam_on", "long_on", "tag_on", "voice_on"):
            first.apply_action(action)
        first.set_bridge_on(True)
        second = Session()
        second.apply_saved(first.to_saved())
        self.assertEqual(second.to_saved(), first.to_saved())
        self.assertEqual(second.model, config.MODEL_SMART)
        self.assertTrue(second.voice_replies and second.bridge_on and second.memory_on)

    def test_every_model_pick_round_trips(self):
        for action, name in (("fast", config.MODEL_FAST), ("smart", config.MODEL_SMART), ("gemini", config.MODEL_GEMINI)):
            with self.subTest(action=action):
                first = Session()
                first.apply_action(action)
                second = Session()
                second.apply_saved(first.to_saved())
                self.assertEqual(second.model, name)

    def test_the_model_is_saved_by_pick_so_a_renamed_model_still_resolves(self):
        with mock.patch.object(config, "MODEL_SMART", "old-model"):
            session = Session()
            session.apply_action("smart")
            saved = session.to_saved()
        self.assertEqual(saved["model"], "smart")
        with mock.patch.object(config, "MODEL_SMART", "new-model"):
            restored = Session()
            restored.apply_saved(saved)
            self.assertEqual(restored.model, "new-model")

    def test_an_unknown_model_is_not_saved(self):
        session = Session(model="something-else")
        self.assertNotIn("model", session.to_saved())

    def test_bad_data_is_ignored_field_by_field(self):
        session = Session()
        session.apply_saved({"memory_on": "yes", "voice_replies": 1, "long_mode": True, "model": "../etc", "bridge_on": None, "x": 5})
        self.assertEqual(session.to_saved(), dict(Session().to_saved(), long_mode=True))

    def test_non_dict_data_is_ignored(self):
        for data in (None, [], "x", 5):
            with self.subTest(data=data):
                session = Session()
                session.apply_saved(data)
                self.assertEqual(session.to_saved(), Session().to_saved())


class SessionNotifyTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.session = Session()
        self.session.on_change = self.calls.append

    def test_a_changed_switch_notifies_once(self):
        self.session.apply_action("voice_on")
        self.assertEqual(self.calls, [self.session])

    def test_the_same_value_again_does_not(self):
        self.session.apply_action("voice_on")
        self.session.apply_action("voice_on")
        self.session.apply_action("tag_off")
        self.assertEqual(len(self.calls), 1)

    def test_every_setting_action_changes_something_or_is_a_noop_without_error(self):
        for action in SETTING_ACTIONS:
            with self.subTest(action=action):
                self.assertTrue(self.session.apply_action(action))

    def test_an_unknown_action_is_refused_and_silent(self):
        self.assertFalse(self.session.apply_action("nope"))
        self.assertEqual(self.calls, [])

    def test_the_bridge_switch_notifies_too(self):
        self.session.set_bridge_on(True)
        self.session.set_bridge_on(True)
        self.session.set_bridge_on(False)
        self.assertEqual(len(self.calls), 2)

    def test_no_callback_is_fine(self):
        session = Session()
        session.apply_action("long_on")
        session.set_bridge_on(True)


# ---------------------------------------------------------------- the Supabase store
class SupabaseStoreTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(config, "SUPABASE_KEY", KEY)    # redaction masks the configured key
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self, http):
        return SupabaseSettingsStore("https://x.supabase.co", KEY, session=http)

    def test_load_all_reads_rows_and_skips_bad_ones(self):
        rows = [
            {"platform": "tg", "chat_id": 5, "data": {"voice_replies": True}},
            {"platform": "bale", "chat_id": "7", "data": {}},
            {"platform": "web", "chat_id": 1, "data": {}},          # unknown platform
            {"platform": "tg", "chat_id": "x", "data": {}},         # not a number
            {"platform": "tg", "chat_id": 9, "data": "nope"},       # not an object
            {"platform": "tg", "data": {}},                         # no chat
            "garbage",
        ]
        http = FakeHttp(FakeResponse(rows))
        self.assertEqual(self.store(http).load_all(), {("tg", 5): {"voice_replies": True}, ("bale", 7): {}})
        call = http.calls[0]
        self.assertEqual((call["method"], call["url"]), ("GET", "https://x.supabase.co/rest/v1/chat_settings"))
        self.assertEqual(call["params"]["select"], "platform,chat_id,data")
        self.assertEqual(call["headers"]["apikey"], KEY)

    def test_load_all_refuses_an_answer_that_is_not_a_list(self):
        with self.assertRaises(StoreError):
            self.store(FakeHttp(FakeResponse({"message": "x"}))).load_all()

    def test_save_upserts_one_row(self):
        http = FakeHttp(FakeResponse(None, status=201))
        self.store(http).save("bale", 42, {"long_mode": True})
        call = http.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["params"], {"on_conflict": "platform,chat_id"})
        self.assertIn("merge-duplicates", call["headers"]["Prefer"])
        self.assertEqual((call["json"]["platform"], call["json"]["chat_id"], call["json"]["data"]), ("bale", 42, {"long_mode": True}))
        self.assertIn("updated_at", call["json"])

    def test_an_http_error_is_a_store_error_without_the_key(self):
        http = FakeHttp(FakeResponse(None, status=401, text=f'{{"message":"bad key {KEY}"}}'))
        with self.assertRaises(StoreError) as caught:
            self.store(http).save("tg", 1, {})
        self.assertIn("401", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_a_network_error_is_a_store_error_without_details(self):
        import requests
        http = FakeHttp(error=requests.ConnectionError(f"https://x/?apikey={KEY}"))
        with self.assertRaises(StoreError) as caught:
            self.store(http).load_all()
        self.assertNotIn(KEY, str(caught.exception))
        self.assertIn("ConnectionError", str(caught.exception))

    def test_make_store_picks_supabase_only_with_https_and_a_key(self):
        def make(url, key):
            with mock.patch.object(config, "SUPABASE_URL", url), mock.patch.object(config, "SUPABASE_KEY", key):
                return settings_store.make_store()

        self.assertIsInstance(make("https://x.supabase.co", KEY), SupabaseSettingsStore)
        self.assertIsInstance(make("", ""), MemorySettingsStore)
        self.assertIsInstance(make("https://x.supabase.co", ""), MemorySettingsStore)
        with self.assertLogs(settings_store.log, level="WARNING"):
            self.assertIsInstance(make("http://x.supabase.co", KEY), MemorySettingsStore)

    def test_the_memory_store_keeps_nothing(self):
        store = MemorySettingsStore()
        store.save("tg", 1, {"a": 1})
        self.assertEqual(store.load_all(), {})
        self.assertFalse(store.persistent)


# ---------------------------------------------------------------- the service
class ServiceTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(config, "SUPABASE_KEY", KEY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, store=None, background=False):
        self.store = store or FakeStore()
        return ChatSettings(self.store, background=background)

    def test_without_a_persistent_store_nothing_happens(self):
        service = ChatSettings(MemorySettingsStore(), background=False)
        service.changed(TG, 1, {"a": 1})
        self.assertEqual(service.saved(TG, 1), {})
        self.assertFalse(service.persistent)

    def test_a_change_is_written_once_and_an_identical_one_is_not(self):
        service = self.make()
        service.changed(TG, 1, {"voice_replies": True})
        service.changed(TG, 1, {"voice_replies": True})
        self.assertEqual(self.store.saves, [((TG, 1), {"voice_replies": True})])

    def test_load_fills_the_cache_and_saved_returns_a_copy(self):
        service = self.make(FakeStore({(TG, 1): {"long_mode": True}}))
        self.assertEqual(service.load(), 1)
        copy = service.saved(TG, 1)
        self.assertEqual(copy, {"long_mode": True})
        copy["long_mode"] = False
        self.assertEqual(service.saved(TG, 1), {"long_mode": True})
        self.assertEqual(service.saved(BALE, 1), {})

    def test_the_same_chat_id_on_the_two_platforms_is_two_chats(self):
        service = self.make()
        service.changed(TG, 1, {"a": 1})
        service.changed(BALE, 1, {"a": 2})
        self.assertEqual((service.saved(TG, 1), service.saved(BALE, 1)), ({"a": 1}, {"a": 2}))

    def test_a_failing_load_gives_defaults_and_a_redacted_warning(self):
        store = FakeStore()
        store.fail_load = True
        service = self.make(store)
        with self.assertLogs(chat_settings.log, level="WARNING") as logs:
            self.assertEqual(service.load(), 0)
        self.assertIn("defaults", logs.output[0])

    def test_a_failing_save_never_raises_and_the_next_change_writes_everything(self):
        store = FakeStore()
        store.fail_save = True
        service = self.make(store)
        with self.assertLogs(chat_settings.log, level="WARNING"):
            service.changed(TG, 1, {"long_mode": True})       # does not raise
        store.fail_save = False
        service.changed(TG, 1, {"long_mode": True, "voice_replies": True})
        self.assertEqual(store.rows[(TG, 1)], {"long_mode": True, "voice_replies": True})

    def test_the_log_never_carries_the_key(self):
        class Leaky(FakeStore):
            def save(self, *args):
                raise RuntimeError(f"failed with {KEY}")

        service = self.make(Leaky())
        with self.assertLogs(chat_settings.log, level="WARNING") as logs:
            service.changed(TG, 1, {"a": 1})
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_reset_forgets_the_cache(self):
        service = self.make(FakeStore({(TG, 1): {"a": 1}}))
        service.load()
        service.reset(store=FakeStore())
        self.assertEqual(service.saved(TG, 1), {})


class BackgroundWriterTests(unittest.TestCase):
    def test_a_change_returns_at_once_and_is_written_by_the_worker(self):
        gate, started = threading.Event(), threading.Event()

        class SlowStore(FakeStore):
            def save(self, platform, chat_id, data):
                started.set()
                gate.wait(5)
                super().save(platform, chat_id, data)

        store = SlowStore()
        service = ChatSettings(store, background=True)
        service.changed(TG, 1, {"a": 1})                    # would block for 5 s if the write were inline
        self.assertTrue(started.wait(2))
        self.assertEqual(store.saves, [])
        gate.set()
        self.assertTrue(service.flush(5))
        self.assertEqual(store.saves, [((TG, 1), {"a": 1})])

    def test_quick_changes_of_one_chat_end_with_the_newest_value(self):
        store = FakeStore()
        service = ChatSettings(store, background=True)
        for count in range(200):
            service.changed(TG, 1, {"count": count})
        self.assertTrue(service.flush(5))
        self.assertEqual(store.rows[(TG, 1)], {"count": 199})
        self.assertLessEqual(len(store.saves), 200)

    def test_many_threads_changing_many_chats_all_land(self):
        store = FakeStore()
        service = ChatSettings(store, background=True)

        def work(chat):
            for value in range(20):
                service.changed(TG, chat, {"value": value})

        threads = [threading.Thread(target=work, args=(chat,)) for chat in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(service.flush(5))
        self.assertEqual({key: row for key, row in store.rows.items()}, {(TG, chat): {"value": 19} for chat in range(8)})

    def test_flush_on_an_idle_service_returns_at_once(self):
        self.assertTrue(ChatSettings(FakeStore(), background=True).flush(0.5))

    def test_a_failing_save_does_not_stop_the_writer(self):
        store = FakeStore()
        store.fail_save = True
        service = ChatSettings(store, background=True)
        with self.assertLogs(chat_settings.log, level="WARNING"):
            service.changed(TG, 1, {"a": 1})
            self.assertTrue(service.flush(5))
        store.fail_save = False
        service.changed(TG, 2, {"b": 2})
        self.assertTrue(service.flush(5))
        self.assertEqual(store.rows, {(TG, 2): {"b": 2}})


# ---------------------------------------------------------------- sessions, end to end
class RestartTests(BaseTestCase):
    """A "restart" is a new service and a new session store over the same rows."""

    def boot(self, store):
        chat_settings.service.reset(store=store, background=False)
        chat_settings.service.load()
        return SessionStore()

    def test_settings_survive_a_restart(self):
        store = FakeStore()
        before = self.boot(store)
        session = before.get(TG, 11)
        for action in ("smart", "memory_on", "voice_on", "tag_on"):
            session.apply_action(action)
        after = self.boot(store).get(TG, 11)
        self.assertEqual(after.model, config.MODEL_SMART)
        self.assertTrue(after.memory_on and after.voice_replies and after.show_model)
        self.assertFalse(after.exam_mode or after.long_mode)

    def test_a_history_never_survives(self):
        store = FakeStore()
        session = self.boot(store).get(TG, 11)
        session.apply_action("memory_on")
        session.remember("question", "answer")
        after = self.boot(store).get(TG, 11)
        self.assertTrue(after.memory_on)
        self.assertEqual(after.history, [])
        self.assertNotIn("question", repr(store.rows))

    def test_each_chat_and_platform_keeps_its_own(self):
        store = FakeStore()
        sessions = self.boot(store)
        sessions.get(TG, 1).apply_action("long_on")
        sessions.get(BALE, 1).apply_action("voice_on")
        sessions.get(TG, 2)
        again = self.boot(store)
        self.assertEqual((again.get(TG, 1).long_mode, again.get(TG, 1).voice_replies), (True, False))
        self.assertEqual((again.get(BALE, 1).long_mode, again.get(BALE, 1).voice_replies), (False, True))
        self.assertFalse(again.get(TG, 2).long_mode)

    def test_turning_a_switch_back_off_is_saved_too(self):
        store = FakeStore()
        session = self.boot(store).get(TG, 5)
        session.apply_action("voice_on")
        session.apply_action("voice_off")
        self.assertFalse(self.boot(store).get(TG, 5).voice_replies)

    def test_a_session_that_changed_nothing_writes_nothing(self):
        store = FakeStore()
        self.boot(store).get(TG, 5)
        self.assertEqual(store.saves, [])

    def test_without_a_persistent_store_a_restart_resets_as_before(self):
        sessions = self.boot(MemorySettingsStore())
        sessions.get(TG, 5).apply_action("voice_on")
        self.assertFalse(self.boot(MemorySettingsStore()).get(TG, 5).voice_replies)

    def test_a_failing_store_at_start_means_defaults_not_a_crash(self):
        store = FakeStore({(TG, 5): {"voice_replies": True}})
        store.fail_load = True
        with self.assertLogs(chat_settings.log, level="WARNING"):
            sessions = self.boot(store)
        self.assertFalse(sessions.get(TG, 5).voice_replies)

    def test_a_row_with_bad_values_cannot_break_a_session(self):
        store = FakeStore({(TG, 5): {"model": {"x": 1}, "memory_on": [], "voice_replies": True}})
        session = self.boot(store).get(TG, 5)
        self.assertTrue(session.voice_replies)
        self.assertEqual(session.model, config.MODEL_FAST)


class BridgeModeAfterRestartTests(BaseTestCase):
    """A saved bridge switch must work for the very first message after a restart, before any session was created."""

    def test_the_first_message_after_a_restart_is_still_bridged(self):
        from core import bridge
        bridge.service.register_sink(TG, lambda chat, item: None, lambda: "tg_bot")
        bridge.service.register_sink(BALE, lambda chat, item: None, lambda: "bale_bot")
        code = bridge.service.create_code(TG, 5)
        bridge.service.redeem(BALE, 60, code)

        store = FakeStore({(TG, 5): {"bridge_on": True}})
        chat_settings.service.reset(store=store, background=False)
        chat_settings.service.load()
        with mock.patch.object(bridge_commands, "sessions", SessionStore()):
            self.assertTrue(bridge_commands.mode_on(TG, 5))     # no session existed yet
            self.assertFalse(bridge_commands.mode_on(TG, 6))

    def test_a_saved_switch_without_a_link_does_nothing(self):
        store = FakeStore({(TG, 5): {"bridge_on": True}})
        chat_settings.service.reset(store=store, background=False)
        chat_settings.service.load()
        with mock.patch.object(bridge_commands, "sessions", SessionStore()):
            self.assertFalse(bridge_commands.mode_on(TG, 5))


# ---------------------------------------------------------------- /clear in the middle of an answer
class ClearDuringAnswerTests(BaseTestCase):
    def run_chat(self, session, during=None, text="question"):
        def slow_model(*args, **kwargs):
            if during:
                during()
            return "the answer", ""

        with mock.patch.object(pipeline, "process_ai_query", side_effect=slow_model), \
                mock.patch.object(pipeline, "prepare_link_prompt", return_value=(None, None, None)):
            return pipeline.run_chat(session, text)

    def test_a_normal_exchange_is_remembered(self):
        session = Session(memory_on=True)
        self.run_chat(session)
        self.assertEqual([m["content"] for m in session.history], ["question", "the answer"])
        self.assertEqual(session.last_answer, "the answer")

    def test_a_clear_while_the_model_thinks_is_not_undone(self):
        session = Session(memory_on=True)
        session.remember("older", "older answer")
        reply = self.run_chat(session, during=session.clear_history)
        self.assertIn("the answer", reply)                  # the person still gets their answer
        self.assertEqual(session.history, [])
        self.assertEqual(session.last_answer, "")

    def test_turning_memory_off_mid_answer_is_not_undone_either(self):
        session = Session(memory_on=True)
        self.run_chat(session, during=lambda: session.apply_action("memory_off"))
        self.assertEqual(session.history, [])

    def test_the_next_exchange_after_a_clear_is_remembered_again(self):
        session = Session(memory_on=True)
        self.run_chat(session, during=session.clear_history)
        self.run_chat(session, text="second")
        self.assertEqual([m["content"] for m in session.history], ["second", "the answer"])

    def test_remember_without_an_epoch_still_works(self):
        session = Session()
        self.assertTrue(session.remember("a", "b"))
        self.assertEqual(len(session.history), 2)

    def test_a_stale_epoch_is_refused_and_a_current_one_accepted(self):
        session = Session()
        epoch = session.history_epoch
        session.clear_history()
        self.assertFalse(session.remember("a", "b", epoch=epoch))
        self.assertTrue(session.remember("a", "b", epoch=session.history_epoch))

    def test_concurrent_remembering_never_loses_or_breaks_the_history(self):
        session = Session()
        threads = [threading.Thread(target=lambda: [session.remember("q", "a") for _ in range(50)]) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(session.history), min(200 * 2, config.MAX_HISTORY_MESSAGES))
        self.assertEqual(len(session.history) % 2, 0)

    def test_clear_keeps_the_last_answer_only_when_asked(self):
        session = Session(last_answer="x")
        session.clear_history(keep_last_answer=True)
        self.assertEqual(session.last_answer, "x")
        session.clear_history()
        self.assertEqual(session.last_answer, "")


class ModuleServiceTests(unittest.TestCase):
    def test_the_module_level_service_is_a_chat_settings_object(self):
        self.assertIsInstance(chat_settings.service, ChatSettings)


if __name__ == "__main__":
    unittest.main()
