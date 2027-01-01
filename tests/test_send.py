"""/send: one message to the other side of the bridge without bridge mode (text, link, or a Reply to any message)."""
from types import SimpleNamespace
from unittest import mock

import config
from bot import menu, messages
from core import bridge
from core.session import PLATFORM_BALE as BALE, PLATFORM_TELEGRAM as TG
from tests.helpers import tg_call
from tests.test_bridge_adapters import BALE_CHAT, TG_CHAT, BridgeCase, bale_cb, bale_msg, tgm


class TelegramSendTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.assertFalse(self.session().bridge_on)          # none of these tests turns the mode on

    def send(self, text="/send", **extra):
        self.tg.on_send(tgm(text, **extra))

    def test_text_and_a_link_go_over_once_and_the_mode_stays_off(self):
        self.send("/send https://example.com/a?b=1 سلام")
        chat, item = self.to_bale[0]
        self.assertEqual((chat, item.kind, item.text), (BALE_CHAT, "text", "📨 از تلگرام:\nhttps://example.com/a?b=1 سلام"))
        self.assertEqual(self.tg_replies()[-1], "✅ به بله رفت.")
        self.assertFalse(self.session().bridge_on)
        with mock.patch.object(self.tg, "answer") as answer:
            self.tg.on_text(tgm("بعدی"))
        answer.assert_called_once()                         # the next plain message still goes to the AI
        self.assertEqual(len(self.to_bale), 1)

    def test_a_multiline_text_keeps_its_lines(self):
        self.send("/send خط اول\nخط دوم")
        self.assertEqual(self.to_bale[0][1].text, "📨 از تلگرام:\nخط اول\nخط دوم")

    def test_the_bot_username_suffix_is_accepted(self):
        self.send("/send@my_bot سلام")
        self.assertIn("سلام", self.to_bale[0][1].text)

    def test_without_text_or_reply_it_shows_the_usage_and_sends_nothing(self):
        self.send("/send")
        self.assertEqual(self.to_bale, [])
        self.assertIn("<code>/send متن یا لینک</code>", self.tg_replies()[-1])
        self.assertIn("Reply", self.tg_replies()[-1])
        self.send("/send    ")
        self.assertEqual(self.to_bale, [])

    def test_a_reply_sends_the_replied_text_message_such_as_a_forwarded_post(self):
        forwarded = tgm("پست کانال: https://t.me/x/1", forward_origin=SimpleNamespace(type="channel"))
        self.send("/send", reply_to_message=forwarded)
        self.assertEqual(self.to_bale[0][1].text, "📨 از تلگرام:\nپست کانال: https://t.me/x/1")
        self.assertEqual(self.tg_replies()[-1], "✅ به بله رفت.")

    def test_a_reply_wins_over_text_after_the_command(self):
        self.send("/send ignored", reply_to_message=tgm("the replied one"))
        self.assertEqual([i.text for _, i in self.to_bale], ["📨 از تلگرام:\nthe replied one"])

    def test_a_reply_to_a_photo_sends_the_photo_with_its_caption(self):
        photo = tgm(None, "photo", photo=[SimpleNamespace(file_id="s", file_size=1), SimpleNamespace(file_id="b", file_size=2)],
                    caption="cap")
        self.send("/send", reply_to_message=photo)
        chat, item = self.to_bale[0]
        self.assertEqual((chat, item.kind, item.data, item.caption), (BALE_CHAT, "photo", b"DATA", "📨 از تلگرام\ncap"))
        self.assertEqual(self.rec.of("get_file")[0][1][0], "b")                    # the biggest size was downloaded
        self.assertEqual(self.rec.of("send_chat_action")[0][1][1], "upload_document")

    def test_a_reply_to_a_document_keeps_its_name(self):
        doc = tgm(None, "document", document=SimpleNamespace(file_id="d", file_size=9, file_name="a.pdf", mime_type="application/pdf"))
        self.send("/send", reply_to_message=doc)
        item = self.to_bale[0][1]
        self.assertEqual((item.kind, item.filename, item.mime), ("document", "a.pdf", "application/pdf"))

    def test_a_reply_to_an_unsupported_type_says_so_and_sends_nothing(self):
        sticker = tgm(None, "sticker")
        self.send("/send", reply_to_message=sticker)
        self.assertEqual(self.to_bale, [])
        self.assertTrue(self.tg_replies()[-1].startswith("❌"))

    def test_an_oversized_file_is_refused_before_it_is_downloaded(self):
        document = SimpleNamespace(file_id="d", file_size=config.BRIDGE_MAX_BYTES + 1, file_name="x", mime_type=None)
        big = tgm(None, "document", document=document)
        self.send("/send", reply_to_message=big)
        self.assertEqual(self.to_bale, [])
        self.assertEqual(self.rec.of("get_file"), [])
        self.assertIn("❌", self.tg_replies()[-1])

    def test_without_a_link_it_says_so(self):
        bridge.service.unlink(TG, TG_CHAT)
        self.send("/send سلام")
        self.assertEqual(self.to_bale, [])
        self.assertIn("❌", self.tg_replies()[-1])

    def test_a_delivery_failure_is_reported_not_raised(self):
        bridge.service.register_sink(BALE, mock.Mock(side_effect=RuntimeError("boom")), lambda: "bale_bot")
        self.send("/send سلام")
        self.assertIn("❌", self.tg_replies()[-1])
        self.assertNotIn("boom", self.tg_replies()[-1])

    def test_it_is_not_an_ai_request_so_the_rate_limit_does_not_apply(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(3):
                self.send("/send x")
        self.assertEqual(len(self.to_bale), 3)

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.tg.on_send(tgm("/send x", user=111))
        self.assertEqual(self.to_bale, [])

    def test_the_file_quota_counts_for_files_and_not_for_text(self):
        with mock.patch.object(config, "BRIDGE_DAILY_FILES", 1):
            self.send("/send a")
            self.send("/send b")
            doc = tgm(None, "document", document=SimpleNamespace(file_id="d", file_size=9, file_name="a", mime_type=None))
            self.send("/send", reply_to_message=doc)
            self.send("/send", reply_to_message=doc)
        self.assertEqual([i.kind for _, i in self.to_bale], ["text", "text", "document"])
        self.assertIn("❌", self.tg_replies()[-1])

    def test_the_unsupported_hint_mentions_send(self):
        self.assertIn("`/send`", messages.BRIDGE_UNSUPPORTED_HINT)
        self.assertIn("Reply", messages.BRIDGE_UNSUPPORTED_HINT)

    def test_it_is_registered(self):
        handlers = getattr(self.tg.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        registered = {c for h in handlers for c in (h.get("filters") or {}).get("commands", [])}
        self.assertIn("send", registered)

    def test_the_menu_button_asks_for_text_and_sends_it_once(self):
        self.tg.on_tool_callback(tg_call("t:send", chat=TG_CHAT))
        self.assertEqual(self.session().pending_tool, "send")
        self.tg.on_text(tgm("از دکمه"))
        self.assertEqual(self.session().pending_tool, "")
        self.assertEqual(self.to_bale[0][1].text, "📨 از تلگرام:\nاز دکمه")
        self.assertFalse(self.session().bridge_on)

    def test_the_bridge_page_has_the_button_only_when_linked(self):
        linked = self.tg_page_buttons()
        self.assertIn("t:send", linked)
        bridge.service.unlink(TG, TG_CHAT)
        self.assertNotIn("t:send", self.tg_page_buttons())

    def tg_page_buttons(self):
        self.rec.calls.clear()
        self.tg.on_menu_callback(tg_call("m:br", chat=TG_CHAT))
        markup = self.rec.of("edit_message_text")[0][2]["reply_markup"]
        return [b.callback_data for b in self.buttons(markup)]


class BaleSendTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.assertFalse(self.session(BALE, BALE_CHAT).bridge_on)

    def send(self, text="/send", **fields):
        self.bale.handle_message(bale_msg(text, **fields))

    def test_text_and_a_link_go_over_once_and_the_mode_stays_off(self):
        self.send("/send https://example.com سلام")
        self.assertEqual(self.tg_sent()[-1][1], (TG_CHAT, "📨 از بله:\nhttps://example.com سلام"))
        self.assertIn("به تلگرام رفت", self.bale_sent[-1][1])
        self.assertFalse(self.session(BALE, BALE_CHAT).bridge_on)
        with mock.patch.object(self.bale, "answer") as answer:
            self.bale.handle_message(bale_msg("بعدی"))
        answer.assert_called_once()

    def test_without_text_or_reply_it_shows_the_usage_without_backticks(self):
        self.send("/send")
        self.assertEqual(self.tg_sent(), [])
        self.assertIn("/send متن یا لینک", self.bale_sent[-1][1])
        self.assertNotIn("`", self.bale_sent[-1][1])

    def test_a_reply_sends_the_replied_text_and_wins_over_the_arguments(self):
        self.send("/send ignored", reply_to_message={"chat": {"id": BALE_CHAT}, "text": "پست فوروارد شده"})
        self.assertEqual([c[1] for c in self.tg_sent()], [(TG_CHAT, "📨 از بله:\nپست فوروارد شده")])

    def test_a_reply_to_a_photo_sends_the_photo(self):
        replied = {"photo": [{"file_id": "s", "file_size": 3}, {"file_id": "b", "file_size": 9}], "caption": "cap"}
        with mock.patch.object(self.bale, "download", return_value=(b"IMG", "photos/file_9.png")):
            self.send("/send", reply_to_message=replied)
        _, args, kwargs = self.tg_sent("send_photo")[0]
        self.assertEqual((args[0], args[1].getvalue(), kwargs["caption"]), (TG_CHAT, b"IMG", "📨 از بله\ncap"))

    def test_a_reply_to_an_unsupported_message_says_so(self):
        self.send("/send", reply_to_message={"sticker": {"file_id": "x"}})
        self.assertEqual(self.tg_sent(), [])
        self.assertTrue(self.bale_sent[-1][1].startswith("❌"))

    def test_without_a_link_it_says_so(self):
        bridge.service.unlink(BALE, BALE_CHAT)
        self.send("/send سلام")
        self.assertEqual(self.tg_sent(), [])
        self.assertIn("❌", self.bale_sent[-1][1])

    def test_the_allow_list_applies(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.send("/send سلام")
        self.assertEqual(self.tg_sent(), [])

    def test_it_works_in_bridge_mode_too_as_a_command(self):
        self.bale.handle_message(bale_msg("/bridge_on"))
        self.send("/send سلام")
        self.assertEqual(len(self.tg_sent()), 1)

    def test_the_menu_button_asks_for_text_and_sends_it_once(self):
        self.bale.handle_callback(bale_cb("t:send"))
        self.assertEqual(self.session(BALE, BALE_CHAT).pending_tool, "send")
        self.bale.handle_message(bale_msg("از دکمه"))
        self.assertEqual(self.session(BALE, BALE_CHAT).pending_tool, "")
        self.assertEqual(self.tg_sent()[-1][1], (TG_CHAT, "📨 از بله:\nاز دکمه"))
        self.assertFalse(self.session(BALE, BALE_CHAT).bridge_on)

    def test_the_bridge_page_has_the_button(self):
        self.bale.handle_callback(bale_cb("b:on"))
        self.bale.handle_callback(bale_cb("m:br"))
        edit = [p for m, p in self.bale_calls if m == "editMessageText"][-1]
        self.assertIn("t:send", [b["callback_data"] for row in edit["reply_markup"]["inline_keyboard"] for b in row])
        self.assertIn(menu.PROMPTS["send"], menu.PROMPTS.values())


if __name__ == "__main__":
    import unittest
    unittest.main()
