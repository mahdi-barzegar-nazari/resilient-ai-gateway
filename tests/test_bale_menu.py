"""The Bale button menu: the same pages as Telegram, built on plain Bot API calls (sendMessage, editMessageText, callbacks)."""
import json
from unittest import mock

import config
from bot import bale_handler as bh
from bot import menu, messages
from core import bans
from core.session import PLATFORM_BALE, sessions
from tests.helpers import BaseTestCase, FakeResponse

CHAT, USER = 60, 111


def cb(data, chat=CHAT, user=USER, message_id=5, callback_id="c1"):
    return {"id": callback_id, "from": {"id": user}, "data": data, "message": {"message_id": message_id, "chat": {"id": chat}}}


def msg(text=None, chat=CHAT, user=USER, **fields):
    body = {"chat": {"id": chat}, "from": {"id": user}, **fields}
    if text is not None:
        body["text"] = text
    return body


class BaleMenuCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.sent = []        # (chat_id, text, reply_markup)
        self.calls = []       # (method, payload)
        self.accept = True    # what the patched transport answers
        for name, fake in (("send", self._send), ("_call", self._call)):
            p = mock.patch.object(self.app, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def _send(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return self.accept

    def _call(self, method, payload):
        self.calls.append((method, payload))
        return self.accept

    def session(self, chat=CHAT):
        return sessions.get(PLATFORM_BALE, chat)

    def texts(self):
        return [t for _, t, _ in self.sent]

    def of(self, method):
        return [p for m, p in self.calls if m == method]

    @staticmethod
    def buttons(markup):
        return [b for row in markup["inline_keyboard"] for b in row]


class CommandListTests(BaleMenuCase):
    """The "/" command list of Bale: the same as Telegram's, set by the bot itself."""

    def test_the_list_is_sent_with_the_model_commands_first(self):
        self.app._register_command_menu()
        [payload] = self.of("setMyCommands")
        self.assertEqual([(c["command"], c["description"]) for c in payload["commands"]], list(messages.BOT_COMMANDS))
        self.assertEqual([c["command"] for c in payload["commands"][:3]], ["gemini", "fast", "smart"])

    def test_a_refusal_is_logged_and_nothing_else(self):
        self.accept = False
        with self.assertLogs(bh.log, "WARNING"):
            self.app._register_command_menu()

    def test_the_list_is_set_before_polling_starts(self):
        class StopLoop(BaseException):
            pass

        order = []

        def poll():
            order.append("poll")
            raise StopLoop

        with mock.patch("requests.get"), mock.patch.object(self.app, "_register_command_menu", lambda: order.append("menu")), \
                mock.patch.object(self.app, "poll_once", poll), self.assertRaises(StopLoop):
            self.app.run()
        self.assertEqual(order, ["menu", "poll"])

    def test_no_listed_command_goes_to_the_model(self):
        with mock.patch.object(self.app, "answer") as answer:
            for name, _ in messages.BOT_COMMANDS:
                self.sent.clear()
                self.app.handle_message(msg(f"/{name}"))
                self.assertTrue(self.sent, name)
        answer.assert_not_called()


class PagesTests(BaleMenuCase):
    def test_start_menu_and_panel_send_the_main_page_with_five_buttons(self):
        for command in ("/start", "/menu", "/panel"):
            self.sent.clear()
            self.app.handle_message(msg(command))
            self.assertIn("❌ خاموش", self.texts()[0])
            self.assertNotIn("<", self.texts()[0])  # Bale shows plain text: no HTML tags
            self.assertNotIn("`", self.texts()[0])
            self.assertEqual(
                [b["callback_data"] for b in self.buttons(self.sent[0][2])],
                ["m:model", "m:set", "m:tools", "m:rem", "m:notes", "m:exp", "m:help"],
            )

    def test_markup_is_json_with_short_callback_data(self):
        for name in menu.PAGES:
            _, markup = menu.bale_page(name, self.session())
            json.dumps(markup)
            self.assertTrue(all(len(b["callback_data"].encode()) <= 64 for b in self.buttons(markup)), name)

    def test_the_web_tool_is_telegram_only(self):
        _, markup = menu.bale_page(menu.PAGE_TOOLS, self.session())
        self.assertNotIn("t:web", [b["callback_data"] for b in self.buttons(markup)])
        _, tg_markup = menu.page(menu.PAGE_TOOLS, self.session())
        self.assertIn("t:web", [b.callback_data for row in tg_markup.keyboard for b in row])

    def test_help_command_and_button_send_the_plain_help(self):
        self.app.handle_message(msg("/help"))
        self.app.handle_callback(cb("m:help"))
        self.assertEqual(self.texts(), [messages.BALE_HELP_TEXT] * 2)
        self.assertNotIn("<", messages.BALE_HELP_TEXT)
        self.assertNotIn("/panel", messages.BALE_HELP_TEXT)


class CallbackTests(BaleMenuCase):
    def test_a_toggle_applies_answers_and_edits_the_same_message(self):
        self.app.handle_callback(cb("cmd:memory_on", message_id=77))
        self.assertTrue(self.session().memory_on)
        self.assertEqual(self.of("answerCallbackQuery")[0], {"callback_query_id": "c1", "text": messages.PANEL_TOASTS["memory_on"]})
        edit = self.of("editMessageText")[0]
        self.assertEqual((edit["chat_id"], edit["message_id"]), (CHAT, 77))
        first = self.buttons(edit["reply_markup"])[0]
        self.assertEqual((first["text"], first["callback_data"]), ("✅ 💾 حافظه", "cmd:memory_off"))
        self.assertEqual(self.sent, [])

    def test_model_buttons_mark_the_active_model(self):
        self.app.handle_callback(cb("cmd:smart"))
        marked = [b["callback_data"] for b in self.buttons(self.of("editMessageText")[0]["reply_markup"]) if b["text"].startswith("✅")]
        self.assertEqual(marked, ["cmd:smart"])
        self.assertEqual(self.session().model, config.MODEL_SMART)

    def test_pressing_the_active_option_again_does_not_edit_or_resend(self):
        self.app.handle_callback(cb("cmd:fast"))
        self.app.handle_callback(cb("cmd:fast"))
        self.assertEqual(len(self.of("editMessageText")), 1)
        self.assertEqual(self.sent, [])

    def test_when_bale_refuses_the_edit_the_page_is_sent_as_a_new_message(self):
        self.accept = False
        self.app.handle_callback(cb("m:tools"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ابزارها", self.sent[0][1])
        self.assertIn("t:tr", [b["callback_data"] for b in self.buttons(self.sent[0][2])])

    def test_page_buttons_and_back(self):
        self.app.handle_callback(cb("m:set"))
        self.assertIn("تنظیمات", self.of("editMessageText")[0]["text"])
        self.app.handle_callback(cb("m:main"))
        self.assertEqual(
            [b["callback_data"] for b in self.buttons(self.of("editMessageText")[1]["reply_markup"])],
            ["m:model", "m:set", "m:tools", "m:rem", "m:notes", "m:exp", "m:help"],
        )

    def test_clear_and_unknown_buttons(self):
        s = self.session()
        s.remember("q", "a")
        self.app.handle_callback(cb("m:clear"))
        self.assertEqual(s.history, [])
        self.calls.clear()
        for data in ("m:bogus", "cmd:bogus", "zzz:1", "t:bogus"):
            self.app.handle_callback(cb(data))
        self.assertEqual([m for m, _ in self.calls], ["answerCallbackQuery"] * 4)
        self.assertEqual(self.sent, [])

    def test_a_refused_press_is_silent(self):
        with mock.patch.object(config, "ALLOWED_USERS", [USER]):
            self.app.handle_callback(cb("cmd:memory_on", user=999, chat=998))
        bans.ban(PLATFORM_BALE, USER, 30)
        self.app.handle_callback(cb("cmd:memory_on"))
        self.assertFalse(self.session().memory_on)
        self.assertEqual([m for m, _ in self.calls], ["answerCallbackQuery"] * 2)

    def test_a_malformed_callback_does_nothing(self):
        self.app.handle_callback({"id": "x"})
        self.app.handle_callback({"id": "x", "data": "m:set"})
        self.assertEqual((self.calls, self.sent), ([], []))


class ToolFlowTests(BaleMenuCase):
    def test_a_tool_button_asks_for_text_without_html_or_backticks(self):
        self.app.handle_callback(cb("t:tr"))
        self.assertEqual(self.session().pending_tool, "tr")
        text = self.texts()[0]
        self.assertIn("de سلام دنیا", text)
        self.assertNotIn("`", text)
        self.assertEqual([b["callback_data"] for b in self.buttons(self.sent[0][2])], ["m:cancel"])

    def test_the_next_text_runs_the_tool_once(self):
        self.session().model = config.MODEL_SMART
        self.app.handle_callback(cb("t:tr"))
        with mock.patch.object(bh, "run_tool", return_value="TRANSLATED") as run:
            self.app.handle_message(msg("de سلام"))
        self.assertEqual(run.call_args.args, ("tr", "de سلام", config.MODEL_SMART))
        self.assertEqual(self.texts()[-1], "TRANSLATED")
        self.assertEqual(self.session().pending_tool, "")
        with mock.patch.object(bh, "run_tool") as run, mock.patch.object(self.app, "answer") as answer:
            self.app.handle_message(msg("سلام"))
        run.assert_not_called()
        answer.assert_called_once()

    def test_every_prompt_tool_is_handled_when_its_input_arrives(self):
        for tool in menu.PROMPTS:
            if tool in menu.TELEGRAM_ONLY_TOOLS:
                continue
            with self.subTest(tool=tool):
                self.session().set_pending(tool)
                with mock.patch.object(bh, "run_tool", return_value="X") as run_tool, \
                        mock.patch.object(bh.reminders, "run_command", return_value="X") as remind, \
                        mock.patch.object(bh.notes, "run_command", return_value="X") as note, \
                        mock.patch.object(bh.review, "run_command", return_value="X") as rev, \
                        mock.patch.object(bh.today, "run_command", return_value="X") as tod, \
                        mock.patch.object(bh.expenses, "run_command", return_value="X") as exp, \
                        mock.patch.object(bh.bridge.service, "relay", return_value=None) as relay, \
                        mock.patch.object(bh.tts_service, "make_voice", side_effect=bh.ToolError("no voice")) as voice, \
                        mock.patch.object(self.app, "answer") as answer:
                    self.app.handle_message(msg("input"))
                answer.assert_not_called()
                handlers = (run_tool, remind, note, rev, tod, exp, relay, voice)
                self.assertTrue(any(h.called for h in handlers))

    def test_the_web_button_does_not_exist_on_bale(self):
        self.app.handle_callback(cb("t:web"))
        self.assertEqual(self.session().pending_tool, "")
        self.assertEqual(self.sent, [])

    def test_reminder_input_goes_to_the_reminder_command(self):
        self.app.handle_callback(cb("t:remind"))
        with mock.patch.object(bh.reminders, "run_command", return_value="OK") as run:
            self.app.handle_message(msg("30m قرص"))
        self.assertEqual(run.call_args.args, ("bale", CHAT, "remind", "30m قرص"))

    def test_a_command_or_a_file_ends_the_wait(self):
        for follow_up in (msg("/clear"), msg(photo=[{"file_id": "p"}]), msg("/fast")):
            with self.subTest(follow_up=follow_up):
                self.app.handle_callback(cb("t:wiki"))
                with mock.patch.object(self.app, "handle_photo"):
                    self.app.handle_message(follow_up)
                self.assertEqual(self.session().pending_tool, "")

    def test_pages_and_cancel_end_the_wait_and_cancel_clears_the_buttons(self):
        for data in ("m:main", "m:tools"):
            self.app.handle_callback(cb("t:wiki"))
            self.app.handle_callback(cb(data))
            self.assertEqual(self.session().pending_tool, "")
        self.app.handle_callback(cb("t:wiki"))
        self.calls.clear()
        self.app.handle_callback(cb("m:cancel", message_id=90))
        self.assertEqual(self.session().pending_tool, "")
        self.assertEqual(self.of("editMessageReplyMarkup"), [{"chat_id": CHAT, "message_id": 90, "reply_markup": {"inline_keyboard": []}}])

    def test_the_menu_tools_use_the_rate_limit_like_typed_commands(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(2):
                self.session().set_pending("tr")
                with mock.patch.object(bh, "run_tool", return_value="out"):
                    self.app.handle_message(msg("a"))
        self.assertEqual(self.texts()[0], "out")
        self.assertIn("ثانیه", self.texts()[1])

    def test_instant_tools(self):
        with mock.patch.object(bh.reminders, "run_command", return_value="LIST") as run:
            self.app.handle_callback(cb("t:reminders"))
        self.assertEqual(run.call_args.args, ("bale", CHAT, "reminders", ""))
        with mock.patch.object(bh.quiz_service, "start_quiz", return_value=("QUESTION", 1)):
            self.app.handle_callback(cb("t:quiz"))
        self.assertEqual(self.texts()[-1], "QUESTION")

    def test_say_last_needs_a_previous_answer(self):
        self.app.handle_callback(cb("t:say_last"))
        self.assertEqual(self.texts()[-1], menu.NO_LAST_ANSWER)
        self.session().last_answer = "previous"
        with mock.patch.object(bh.tts_service, "make_voice", side_effect=bh.ToolError("stop")) as voice:
            self.app.handle_callback(cb("t:say_last"))
        self.assertEqual(voice.call_args.args, ("previous",))


class TransportTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)

    def test_send_without_markup_has_the_same_payload_as_before(self):
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post:
            self.assertTrue(self.app.send(60, "hello"))
        self.assertEqual(post.call_args.kwargs["json"], {"chat_id": 60, "text": "hello"})

    def test_markup_goes_on_the_last_chunk_only(self):
        markup = {"inline_keyboard": [[{"text": "a", "callback_data": "m:main"}]]}
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post, mock.patch.object(config, "BALE_CHUNK_SIZE", 50):
            self.assertTrue(self.app.send(60, "word " * 40, reply_markup=markup))
        payloads = [c.kwargs["json"] for c in post.call_args_list]
        self.assertGreater(len(payloads), 1)
        self.assertTrue(all("reply_markup" not in p for p in payloads[:-1]))
        self.assertEqual(payloads[-1]["reply_markup"], markup)

    def test_a_refused_keyboard_is_reported(self):
        for response in (FakeResponse({"ok": False}), FakeResponse({}, status=400)):
            with mock.patch("requests.post", return_value=response):
                self.assertFalse(self.app.send(60, "x", reply_markup={"inline_keyboard": []}))
        with mock.patch("requests.post", side_effect=RuntimeError("network")):
            self.assertFalse(self.app.send(60, "x", reply_markup={"inline_keyboard": []}))

    def test_call_reports_acceptance_and_never_raises(self):
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post:
            self.assertTrue(self.app._call("answerCallbackQuery", {"callback_query_id": "1"}))
        self.assertTrue(post.call_args.args[0].endswith("/answerCallbackQuery"))
        with mock.patch("requests.post", side_effect=RuntimeError("network")):
            self.assertFalse(self.app._call("editMessageText", {}))

    def test_poll_routes_callback_queries_and_survives_their_errors(self):
        updates = FakeResponse({"result": [
            {"update_id": 7, "callback_query": cb("m:set")},
            {"update_id": 8, "callback_query": cb("m:set")},
            {"update_id": 9, "message": msg("hi")},
        ]})
        with mock.patch("requests.get", return_value=updates), \
                mock.patch.object(self.app, "handle_callback", side_effect=[RuntimeError("boom"), None]) as callback, \
                mock.patch.object(self.app, "handle_message") as message:
            self.app.poll_once()
        self.assertEqual(callback.call_count, 2)
        message.assert_called_once()
        self.assertEqual(self.app.offset, 10)
