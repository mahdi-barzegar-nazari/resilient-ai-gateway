"""The two-level Telegram menu: pages, single toggle buttons, tool buttons that ask for text, the command menu."""
import time
from unittest import mock

import config
from bot import menu, messages
from bot import telegram_handler as th
from core.session import PENDING_TTL_SECONDS, Session, SETTING_ACTIONS
from tests.helpers import make_api_error, tg_call, tg_message
from tests.test_telegram_handler import TelegramTestCase


def all_pages(session):
    return {name: menu.page(name, session) for name in menu.PAGES}


class PageTests(TelegramTestCase):
    def test_every_button_of_every_page_is_valid(self):
        known_tools = set(menu.PROMPTS) | set(menu.INSTANT_TOOLS)
        for bridge_state in (None, menu.BridgeState(False, False), menu.BridgeState(True, False), menu.BridgeState(True, True)):
            for name in menu.PAGES:
                text, markup = menu.page(name, Session(), bridge_state)
                self.assertTrue(text.strip(), name)
                for button in self.buttons(markup):
                    data = button.callback_data
                    self.assertLessEqual(len(data.encode()), 64, data)
                    if data.startswith(menu.ACTION_PREFIX):
                        self.assertIn(data[len(menu.ACTION_PREFIX):], SETTING_ACTIONS)
                    elif data.startswith(menu.TOOL_PREFIX):
                        self.assertIn(data[len(menu.TOOL_PREFIX):], known_tools)
                    elif data.startswith(menu.BRIDGE_PREFIX):
                        self.assertIn(data[len(menu.BRIDGE_PREFIX):], menu.BRIDGE_ACTIONS)
                    else:
                        target = data[len(menu.MENU_PREFIX):]
                        self.assertIn(target, menu.PAGES + ("help", "clear", "cancel"))

    def test_the_bridge_button_appears_only_with_a_bridge_state(self):
        def main(state):
            return [b.callback_data for b in self.buttons(menu.page(menu.PAGE_MAIN, Session(), state)[1])]

        self.assertNotIn("m:br", main(None))
        self.assertIn("m:br", main(menu.BridgeState(False, False)))

    def test_link_buttons_are_urls_on_both_platforms(self):
        rows = menu.link_rows("https://t.me/bot?start=B_ABCD2345", telegram=False)
        self.assertEqual(menu.to_bale(rows)["inline_keyboard"][0][0], {"text": "🚀 باز کردن در تلگرام", "url": "https://t.me/bot?start=B_ABCD2345"})
        button = self.buttons(menu.to_telegram(menu.link_rows("https://ble.ir/bot?start=T_ABCD2345")))[0]
        self.assertEqual((button.url, button.callback_data), ("https://ble.ir/bot?start=T_ABCD2345", None))

    def test_every_page_but_the_main_one_has_a_back_button(self):
        for name, (_, markup) in all_pages(Session()).items():
            callbacks = [b.callback_data for b in self.buttons(markup)]
            self.assertEqual("m:main" in callbacks, name != menu.PAGE_MAIN, name)

    def test_model_page_marks_the_active_model_only(self):
        session = Session()
        session.model = config.MODEL_SMART
        marked = [b.callback_data for b in self.buttons(menu.model_keyboard(session)) if b.text.startswith("✅")]
        self.assertEqual(marked, ["cmd:smart"])

    def test_each_setting_is_one_button_showing_its_state(self):
        session = Session()
        buttons = self.buttons(menu.settings_keyboard(session))[:5]
        self.assertEqual([b.callback_data for b in buttons], [f"cmd:{n}_on" for n in ("memory", "exam", "long", "tag", "voice")])
        self.assertTrue(all(b.text.startswith("⚪️") for b in buttons))
        for action in ("memory_on", "exam_on", "long_on", "tag_on", "voice_on"):
            session.apply_action(action)
        buttons = self.buttons(menu.settings_keyboard(session))[:5]
        self.assertEqual([b.callback_data for b in buttons], [f"cmd:{n}_off" for n in ("memory", "exam", "long", "tag", "voice")])
        self.assertTrue(all(b.text.startswith("✅") for b in buttons))

    def test_welcome_is_short_and_lists_only_what_is_on(self):
        session = Session()
        self.assertNotIn("فعال:", menu.welcome_text(session))
        session.apply_action("exam_on")
        session.apply_action("voice_on")
        text = menu.welcome_text(session)
        self.assertIn("🎯 آزمون", text)
        self.assertIn("🔊 صوتی", text)
        self.assertNotIn("📜 بلند", text)
        self.assertLess(len(text.splitlines()), 14)
        self.assertIn("<code>/menu</code>", text)


class NavigationTests(TelegramTestCase):
    def test_a_page_button_edits_the_same_message(self):
        self.app.on_menu_callback(tg_call("m:tools", message_id=77))
        edit = self.rec.of("edit_message_text")[0]
        self.assertIn("ابزارها", edit[1][0])
        self.assertEqual(edit[1][1:], (1, 77))
        self.assertEqual(edit[2]["parse_mode"], "HTML")
        self.assertIn("t:tr", [b.callback_data for b in self.buttons(edit[2]["reply_markup"])])

    def test_the_back_button_returns_to_the_main_page(self):
        self.app.on_menu_callback(tg_call("m:main"))
        markup = self.rec.of("edit_message_text")[0][2]["reply_markup"]
        self.assertEqual([b.callback_data for b in self.buttons(markup)],
                         ["m:model", "m:set", "m:tools", "m:rem", "m:notes", "m:exp", "m:help"])

    def test_model_button_redraws_the_model_page(self):
        self.app.on_panel_callback(tg_call("cmd:smart"))
        self.assertEqual(self.session().model, config.MODEL_SMART)
        markup = self.rec.of("edit_message_text")[0][2]["reply_markup"]
        self.assertEqual([b.callback_data for b in self.buttons(markup) if b.text.startswith("✅")], ["cmd:smart"])

    def test_help_button_sends_the_full_help_as_new_messages(self):
        self.app.on_menu_callback(tg_call("m:help"))
        self.assertEqual(self.rec.of("edit_message_text"), [])
        self.assertIn("/arxiv_full", "".join(self.replies()))

    def test_clear_button_wipes_history_and_keeps_the_page(self):
        s = self.session()
        s.remember("q", "a")
        s.last_answer = "a"
        self.app.on_menu_callback(tg_call("m:clear"))
        self.assertEqual((s.history, s.last_answer), ([], ""))
        self.assertEqual(self.rec.of("answer_callback_query")[0][1][1], menu.HISTORY_CLEARED_TOAST)

    def test_unknown_menu_data_is_ignored(self):
        self.app.on_menu_callback(tg_call("m:bogus"))
        self.assertEqual([c[0] for c in self.rec.calls], ["answer_callback_query"])

    def test_unmodified_page_does_not_crash(self):
        with mock.patch.object(self.app.bot, "edit_message_text", side_effect=make_api_error("Bad Request: message is not modified")):
            self.app.on_menu_callback(tg_call("m:set"))

    def test_menu_presses_of_other_users_and_banned_users_do_nothing(self):
        with mock.patch.object(config, "ALLOWED_USERS", [111]):
            self.app.on_menu_callback(tg_call("m:set", user=999))
            self.app.on_tool_callback(tg_call("t:tr", user=999))
        self.assertEqual([c[0] for c in self.rec.calls], ["answer_callback_query", "answer_callback_query"])
        self.assertEqual(self.session().pending_tool, "")


class ToolButtonTests(TelegramTestCase):
    def press(self, tool, **kwargs):
        self.app.on_tool_callback(tg_call(f"t:{tool}", **kwargs))

    def test_a_tool_button_asks_for_the_text_and_waits(self):
        self.press("tr")
        self.assertEqual(self.session().pending_tool, "tr")
        self.assertIn("ترجمه", self.replies()[0])
        self.assertIn("<code>de سلام دنیا</code>", self.replies()[0])  # the example is copyable
        markup = self.rec.of("reply_to")[0][2]["reply_markup"]
        self.assertEqual([b.callback_data for b in self.buttons(markup)], ["m:cancel"])

    def test_the_next_text_is_the_tools_input_and_only_once(self):
        self.session().model = config.MODEL_SMART
        self.press("tr")
        with mock.patch.object(th, "run_tool", return_value="TRANSLATED") as run:
            self.app.on_text(tg_message(text="de سلام"))
        self.assertEqual(run.call_args.args, ("tr", "de سلام", config.MODEL_SMART))
        self.assertEqual(self.replies()[-1], "TRANSLATED")
        self.assertEqual(self.session().pending_tool, "")
        with mock.patch.object(th, "run_tool") as run, mock.patch.object(th, "run_chat", return_value="chat") as chat:
            self.app.on_text(tg_message(text="سلام"))
        run.assert_not_called()
        chat.assert_called_once()

    def test_every_prompt_tool_is_handled_when_its_input_arrives(self):
        expected = {
            "web": (th, "quick_web_answer"), "say": (th.tts_service, "make_voice"),
            "remind": (th.reminders, "run_command"), "remind_del": (th.reminders, "run_command"),
            "note": (th.notes, "run_command"), "notes_find": (th.notes, "run_command"), "note_del": (th.notes, "run_command"),
            "review_daily": (th.review, "run_command"), "today_daily": (th.today, "run_command"),
            "send": (th.bridge.service, "relay"), "spent": (th.expenses, "run_command"),
            "spent_del": (th.expenses, "run_command"), "report_for": (th.expenses, "run_command"),
        }
        for tool in menu.PROMPTS:
            with self.subTest(tool=tool):
                self.rec.calls.clear()
                self.session().set_pending(tool)
                target = expected.get(tool, (th, "run_tool"))
                with mock.patch.object(*target, return_value="X") as handler, mock.patch.object(th, "run_chat") as chat:
                    self.app.on_text(tg_message(text="input"))
                chat.assert_not_called()
                self.assertTrue(handler.called)

    def test_reminder_input_goes_to_the_reminder_command(self):
        self.press("remind")
        with mock.patch.object(th.reminders, "run_command", return_value="OK") as run:
            self.app.on_text(tg_message(chat=1, text="30m قرص"))
        self.assertEqual(run.call_args.args, ("tg", 1, "remind", "30m قرص"))

    def test_a_typed_command_cancels_the_wait(self):
        self.press("wiki")
        self.app.on_clear(tg_message(text="/clear"))
        self.assertEqual(self.session().pending_tool, "")
        self.press("wiki")
        self.app._make_setting_handler("fast")(tg_message(text="/fast"))
        self.assertEqual(self.session().pending_tool, "")

    def test_a_file_or_photo_cancels_the_wait(self):
        self.press("wiki")
        message = tg_message(text=None)
        th._leave_input_mode(message)
        self.assertEqual(self.session().pending_tool, "")

    def test_opening_a_page_or_pressing_cancel_ends_the_wait(self):
        for data in ("m:main", "m:cancel", "m:tools"):
            with self.subTest(data=data):
                self.press("wiki")
                self.app.on_menu_callback(tg_call(data))
                self.assertEqual(self.session().pending_tool, "")

    def test_cancel_removes_the_prompt_buttons(self):
        self.press("wiki")
        self.app.on_menu_callback(tg_call("m:cancel", message_id=90))
        self.assertEqual(self.rec.of("edit_message_reply_markup")[0][2]["message_id"], 90)

    def test_an_old_request_expires(self):
        self.press("wiki")
        self.session().pending_until = time.monotonic() - 1
        with mock.patch.object(th, "run_tool") as run, mock.patch.object(th, "run_chat", return_value="chat"):
            self.app.on_text(tg_message(text="hello"))
        run.assert_not_called()

    def test_the_rate_limit_counts_menu_tools_like_typed_ones(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            self.session().set_pending("tr")
            with mock.patch.object(th, "run_tool", return_value="one"):
                self.app.on_text(tg_message(text="a"))
            self.session().set_pending("tr")
            with mock.patch.object(th, "run_tool", return_value="two") as run:
                self.app.on_text(tg_message(text="b"))
            run.assert_not_called()
        self.assertEqual(self.replies()[0], "one")
        self.assertIn("ثانیه", self.replies()[1])

    def test_free_tools_skip_the_rate_limit(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.session().set_pending("wiki")
                with mock.patch.object(th, "run_tool", return_value="page"):
                    self.app.on_text(tg_message(text="Iran"))
        self.assertEqual(self.replies(), ["page"] * 3)

    def test_instant_tools(self):
        with mock.patch.object(th.reminders, "run_command", return_value="LIST") as run:
            self.press("reminders")
        self.assertEqual(run.call_args.args, ("tg", 1, "reminders", ""))
        self.assertEqual(self.session().pending_tool, "")
        with mock.patch.object(self.app, "_send_quiz") as quiz:
            self.press("quiz")
        quiz.assert_called_once()

    def test_say_last_reads_the_last_answer_or_says_there_is_none(self):
        self.press("say_last")
        self.assertEqual(self.replies()[-1], menu.NO_LAST_ANSWER)
        self.session().last_answer = "previous answer"
        with mock.patch.object(self.app, "_say") as say:
            self.press("say_last")
        self.assertEqual(say.call_args.args[1:], ("previous answer", 111))


class CommandMenuTests(TelegramTestCase):
    def test_commands_are_published_with_descriptions(self):
        with mock.patch.object(self.app.bot, "set_my_commands") as publish:
            self.app._register_command_menu()
        sent = [(c.command, c.description) for c in publish.call_args.args[0]]
        self.assertEqual(sent, list(messages.BOT_COMMANDS))
        self.assertEqual([name for name, _ in sent[:3]], ["gemini", "fast", "smart"])

    def test_every_published_command_exists_and_follows_telegram_rules(self):
        registered = {c for h in self.app.bot.message_handlers for c in (h["filters"].get("commands") or [])}
        for name, description in messages.BOT_COMMANDS:
            self.assertIn(name, registered)
            self.assertRegex(name, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(description) <= 256)

    def test_a_failure_does_not_stop_the_bot(self):
        with mock.patch.object(self.app.bot, "set_my_commands", side_effect=make_api_error("Too Many Requests")):
            self.app._register_command_menu()  # must not raise

    def test_run_publishes_the_menu_before_polling(self):
        order = []
        with mock.patch.object(self.app, "_register_command_menu", lambda: order.append("menu")), \
                mock.patch.object(self.app.bot, "infinity_polling", lambda: order.append("poll")):
            self.app.run()
        self.assertEqual(order, ["menu", "poll"])


class SessionPendingTests(TelegramTestCase):
    def test_pending_is_taken_once_and_expires(self):
        s = Session()
        s.set_pending("tr")
        self.assertEqual(s.take_pending(), "tr")
        self.assertEqual(s.take_pending(), "")
        s.set_pending("tr")
        s.pending_until = time.monotonic() - 1
        self.assertEqual(s.take_pending(), "")
        self.assertEqual(s.pending_tool, "")
        s.set_pending("tr")
        self.assertGreater(s.pending_until, time.monotonic() + PENDING_TTL_SECONDS - 5)
