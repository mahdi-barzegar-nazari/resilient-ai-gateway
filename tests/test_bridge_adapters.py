"""The bridge on the two adapters: linking, bridge mode, both directions, the menu page and the Bale upload transport."""
from types import SimpleNamespace
from unittest import mock

import config
from bot import bale_handler as bh
from bot import menu, messages
from bot import telegram_handler as th
from core import bridge
from core.bridge import Item
from core.session import PLATFORM_BALE as BALE, PLATFORM_TELEGRAM as TG, sessions
from tests.helpers import BaseTestCase, FakeResponse, make_api_error, patch_bot, tg_call, tg_message

TG_CHAT, BALE_CHAT, USER = 1, 60, 111


def tgm(text=None, content_type="text", **extra):
    return tg_message(chat=TG_CHAT, text=text, content_type=content_type, **extra)


def bale_msg(text=None, chat=BALE_CHAT, **fields):
    body = {"chat": {"id": chat, "type": "private"}, "from": {"id": USER}, **fields}
    if text is not None:
        body["text"] = text
    return body


def bale_cb(data, message_id=5):
    return {"id": "c1", "from": {"id": USER}, "data": data, "message": {"message_id": message_id, "chat": {"id": BALE_CHAT}}}


class BridgeCase(BaseTestCase):
    """A real Telegram app and a real Bale app joined by the bridge; only the network edges are recorded."""

    def setUp(self):
        super().setUp()
        self.tg = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        self.rec = patch_bot(self, self.tg, get_file=SimpleNamespace(file_path="photos/a.jpg"), download_file=b"DATA")
        self.bale = bh.BaleApp(config.BALE_BOT_TOKEN)
        self.bale_sent, self.bale_calls = [], []
        for name, fake in (("send", self._bale_send), ("_call", self._bale_call)):
            p = mock.patch.object(self.bale, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.to_bale = []   # items the Telegram side handed over for Bale
        bridge.service.register_sink(TG, self.tg.send_bridge, lambda: "tg_bot")
        bridge.service.register_sink(BALE, lambda chat, item: self.to_bale.append((chat, item)), lambda: "bale_bot")

    def _bale_send(self, chat_id, text, reply_markup=None):
        self.bale_sent.append((chat_id, text, reply_markup))
        return True

    def _bale_call(self, method, payload):
        self.bale_calls.append((method, payload))
        return True

    def link(self):
        code = bridge.service.create_code(TG, TG_CHAT)
        self.assertEqual(bridge.service.redeem(BALE, BALE_CHAT, code)[0], bridge.REDEEM_OK)

    def session(self, platform=TG, chat=TG_CHAT):
        return sessions.get(platform, chat)

    def tg_replies(self):
        return self.rec.texts("reply_to")

    def tg_sent(self, method="send_message"):
        return self.rec.of(method)

    @staticmethod
    def buttons(markup):
        return [b for row in markup.keyboard for b in row]


class LinkingTests(BridgeCase):
    def test_bridge_is_unavailable_without_both_bots(self):
        bridge.service.reset()
        self.tg.on_bridge(tgm("/bridge"))
        self.assertEqual(self.tg_replies(), [bridge.UNAVAILABLE_TEXT])
        self.assertEqual(bridge_commands_state(), None)

    def test_telegram_bridge_makes_a_code_with_an_open_in_bale_button(self):
        self.tg.on_bridge(tgm("/bridge"))
        text = self.tg_replies()[0]
        code = next(iter(bridge.service._codes))
        self.assertIn(f"<code>/link {code}</code>", text)
        self.assertIn("باز کردن در بله", text)
        button = self.buttons(self.rec.of("reply_to")[0][2]["reply_markup"])[0]
        self.assertEqual(button.url, f"https://ble.ir/bale_bot?start=T_{code}")

    def test_without_a_username_only_the_code_is_offered(self):
        bridge.service.register_sink(BALE, lambda chat, item: None, mock.Mock(side_effect=RuntimeError("no")))
        self.tg.on_bridge(tgm("/bridge"))
        self.assertNotIn("باز کردن در بله", self.tg_replies()[0])
        self.assertIsNone(self.rec.of("reply_to")[0][2].get("reply_markup"))

    def test_link_command_in_bale_connects_and_tells_both_chats(self):
        self.tg.on_bridge(tgm("/bridge"))
        code = next(iter(bridge.service._codes))
        self.bale.handle_message(bale_msg(f"/link {code.lower()}"))
        self.assertIn("وصل شد", self.bale_sent[-1][1])
        self.assertNotIn("`", self.bale_sent[-1][1])
        self.assertEqual(bridge.service.partner(TG, TG_CHAT), (BALE, BALE_CHAT))
        self.assertIn("وصل شد", self.tg_sent()[0][1][1])   # the Telegram chat got its notice through send_bridge

    def test_deep_link_start_in_bale_links(self):
        self.tg.on_bridge(tgm("/bridge"))
        code = next(iter(bridge.service._codes))
        self.bale.handle_message(bale_msg(f"/start T_{code}"))
        self.assertEqual(bridge.service.partner(BALE, BALE_CHAT), (TG, TG_CHAT))

    def test_deep_link_start_in_telegram_links_a_code_made_on_bale(self):
        self.bale.handle_message(bale_msg("/bridge"))
        text, markup = self.bale_sent[-1][1], self.bale_sent[-1][2]
        code = next(iter(bridge.service._codes))
        self.assertIn(f"/link {code}", text)
        self.assertNotIn("`", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], f"https://t.me/tg_bot?start=B_{code}")
        self.tg.on_start(tgm(f"/start B_{code}"))
        self.assertEqual(bridge.service.partner(TG, TG_CHAT), (BALE, BALE_CHAT))
        self.assertIn("وصل شد", self.tg_replies()[-1])

    def test_a_plain_start_still_shows_the_menu(self):
        self.tg.on_start(tgm("/start"))
        self.assertIn("m:br", [b.callback_data for b in self.buttons(self.rec.of("reply_to")[0][2]["reply_markup"])])

    def test_wrong_empty_and_same_side_codes(self):
        self.tg.on_link(tgm("/link"))
        self.assertEqual(self.tg_replies()[-1], "کد اتصال را بعد از دستور بنویسید:\n<code>/link کد</code>")
        self.tg.on_link(tgm("/link AAAAAAAA"))
        self.assertIn("نادرست", self.tg_replies()[-1])
        self.tg.on_bridge(tgm("/bridge"))
        code = next(iter(bridge.service._codes))
        self.tg.on_link(tgm(f"/link {code}"))
        self.assertIn("ربات بله", self.tg_replies()[-1])

    def test_unlink_tells_the_other_side_and_turns_modes_off(self):
        self.link()
        self.session().bridge_on = self.session(BALE, BALE_CHAT).bridge_on = True
        self.tg.on_unlink(tgm("/unlink"))
        self.assertIsNone(bridge.service.partner(BALE, BALE_CHAT))
        self.assertFalse(self.session(BALE, BALE_CHAT).bridge_on)
        self.assertEqual(self.to_bale[-1][1].text, messages.BRIDGE_UNLINKED)
        self.tg.on_unlink(tgm("/unlink"))
        self.assertEqual(self.tg_replies()[-1], messages.BRIDGE_NOT_LINKED)

    def test_only_allowed_users_can_use_the_commands(self):
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.tg.on_bridge(tg_message(chat=TG_CHAT, text="/bridge", user=USER))
            self.bale.handle_message(bale_msg("/link ABCD2345"))
        self.assertEqual(self.tg_replies(), [])
        self.assertIn("غیرمجاز", self.bale_sent[-1][1])


class TelegramToBaleTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.link()

    def turn_on(self):
        self.tg.on_bridge_mode(tgm("/bridge_on"))
        self.assertTrue(self.session().bridge_on)

    def test_mode_needs_a_link(self):
        bridge.service.unlink(TG, TG_CHAT)
        self.tg.on_bridge_mode(tgm("/bridge_on"))
        self.assertFalse(self.session().bridge_on)
        self.assertIn("ابتدا اتصال", self.tg_replies()[-1])

    def test_text_goes_over_and_the_ai_stays_silent(self):
        self.turn_on()
        with mock.patch.object(self.tg, "answer") as answer:
            self.tg.on_text(tgm("سلام بله"))
        answer.assert_not_called()
        chat, item = self.to_bale[0]
        self.assertEqual((chat, item.kind, item.text), (BALE_CHAT, "text", "📨 از تلگرام:\nسلام بله"))
        self.assertEqual(self.tg_replies()[-1], "✅ به بله رفت.")

    def test_without_the_mode_text_goes_to_the_ai(self):
        with mock.patch.object(self.tg, "answer") as answer:
            self.tg.on_text(tgm("hello"))
        answer.assert_called_once()
        self.assertEqual(self.to_bale, [])

    def test_commands_still_work_in_bridge_mode(self):
        self.turn_on()
        self.tg.on_clear(tgm("/clear"))
        self.assertEqual(self.to_bale, [])
        with mock.patch.object(self.tg, "answer") as answer:
            self.tg.on_text(tgm("/unknown thing"))   # an unknown command is never relayed
        answer.assert_called_once()
        self.assertEqual(self.to_bale, [])

    def test_every_file_kind_is_relayed_with_its_bytes_and_caption(self):
        self.turn_on()
        media = SimpleNamespace(file_id="f", file_size=100, file_name="doc.pdf", mime_type="application/pdf")
        cases = [
            (tgm(None, "photo", photo=[SimpleNamespace(file_id="s", file_size=1), SimpleNamespace(file_id="b", file_size=2)], caption="c"),
             "photo", "photo.jpg"),
            (tgm(None, "video", video=SimpleNamespace(file_id="v", file_size=5, file_name=None, mime_type=None)), "video", "video.mp4"),
            (tgm(None, "voice", voice=SimpleNamespace(file_id="v", file_size=5)), "voice", "voice.ogg"),
            (tgm(None, "audio", audio=SimpleNamespace(file_id="a", file_size=5, file_name="song.mp3", mime_type="audio/mpeg")),
             "audio", "song.mp3"),
            (tgm(None, "document", document=media), "document", "doc.pdf"),
            (tgm(None, "animation", animation=SimpleNamespace(file_id="g", file_size=5)), "video", "animation.mp4"),
        ]
        for message, kind, name in cases:
            with self.subTest(kind=message.content_type):
                self.to_bale.clear()
                handler = {"photo": self.tg.on_photo, "voice": self.tg.on_voice, "audio": self.tg.on_voice,
                           "document": self.tg.on_document}.get(message.content_type, self.tg.on_other_media)
                handler(message)
                _, item = self.to_bale[0]
                self.assertEqual((item.kind, item.data, item.filename), (kind, b"DATA", name))
                self.assertTrue(item.caption.startswith("📨 از تلگرام"))

    def test_location_and_contact_become_text(self):
        self.turn_on()
        self.tg.on_other_media(tgm(None, "location", location=SimpleNamespace(latitude=35.7, longitude=51.4)))
        self.tg.on_other_media(tgm(None, "contact", contact=SimpleNamespace(first_name="Ali", last_name=None, phone_number="+98912")))
        self.assertIn("https://maps.google.com/?q=35.7,51.4", self.to_bale[0][1].text)
        self.assertIn("Ali\n+98912", self.to_bale[1][1].text)

    def test_a_file_over_the_limit_is_refused_before_it_is_downloaded(self):
        self.turn_on()
        big = SimpleNamespace(file_id="f", file_size=config.BRIDGE_MAX_BYTES + 1, file_name="x.zip", mime_type=None)
        self.tg.on_document(tgm(None, "document", document=big))
        self.assertEqual(self.rec.of("download_file"), [])
        self.assertEqual(self.to_bale, [])
        self.assertIn("مگابایت", self.tg_replies()[-1])

    def test_a_failed_download_or_delivery_is_reported_without_details(self):
        self.turn_on()
        doc = SimpleNamespace(file_id="f", file_size=5, file_name="x", mime_type=None)
        with mock.patch.object(self.tg.bot, "download_file", side_effect=RuntimeError("token 1:SECRET")):
            self.tg.on_document(tgm(None, "document", document=doc))
        self.assertIn("❌", self.tg_replies()[-1])
        self.assertNotIn("SECRET", self.tg_replies()[-1])
        bridge.service.register_sink(BALE, mock.Mock(side_effect=RuntimeError("down")))
        self.tg.on_text(tgm("hi"))
        self.assertIn("ارسال به بله انجام نشد", self.tg_replies()[-1])

    def test_bridging_is_not_counted_against_the_ai_rate_limit(self):
        self.turn_on()
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1):
            for _ in range(4):
                self.tg.on_photo(tgm(None, "photo", photo=[SimpleNamespace(file_id="s", file_size=1)]))
        self.assertEqual(len(self.to_bale), 4)

    def test_an_unsupported_type_outside_the_mode_gets_a_hint(self):
        self.tg.on_other_media(tgm(None, "video", video=SimpleNamespace(file_id="v", file_size=1)))
        self.assertIn("<code>/bridge_on</code>", self.tg_replies()[-1])
        bridge.service.reset()
        self.tg.on_other_media(tgm(None, "video", video=SimpleNamespace(file_id="v", file_size=1)))
        self.assertEqual(len(self.tg_replies()), 1)   # unavailable: silent, like before the bridge existed

    def test_a_sticker_is_ignored_instead_of_crashing_the_text_handler(self):
        with mock.patch.object(self.tg, "answer") as answer:
            self.tg.on_text(tgm(None, "sticker"))
        answer.assert_not_called()


class BaleToTelegramTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.bale.handle_message(bale_msg("/bridge_on"))
        self.assertTrue(self.session(BALE, BALE_CHAT).bridge_on)

    def test_text_arrives_as_plain_text(self):
        with mock.patch.object(self.bale, "answer") as answer:
            self.bale.handle_message(bale_msg("<b>سلام</b> `x`"))
        answer.assert_not_called()
        sent = self.tg_sent()[-1]
        self.assertEqual(sent[1], (TG_CHAT, "📨 از بله:\n<b>سلام</b> `x`"))
        self.assertNotIn("parse_mode", sent[2])   # relayed text is never interpreted as formatting
        self.assertIn("به تلگرام رفت", self.bale_sent[-1][1])

    def test_a_photo_arrives_with_its_bytes_name_and_caption(self):
        with mock.patch.object(self.bale, "download", return_value=(b"IMG", "photos/file_9.png")):
            self.bale.handle_message(bale_msg(photo=[{"file_id": "s", "file_size": 3}, {"file_id": "b", "file_size": 9}], caption="cap"))
        _, args, kwargs = self.tg_sent("send_photo")[0]
        self.assertEqual((args[0], args[1].getvalue(), args[1].name, kwargs["caption"]), (TG_CHAT, b"IMG", "photo.png", "📨 از بله\ncap"))

    def test_other_files_keep_their_names(self):
        for field, media, method in (
            ("document", {"file_id": "d", "file_name": "a.pdf", "mime_type": "application/pdf"}, "send_document"),
            ("video", {"file_id": "v"}, "send_video"),
            ("voice", {"file_id": "o"}, "send_voice"),
            ("audio", {"file_id": "u", "file_name": "s.mp3"}, "send_audio"),
        ):
            with self.subTest(field=field), mock.patch.object(self.bale, "download", return_value=(b"X", "docs/file_1.bin")):
                self.bale.handle_message(bale_msg(**{field: media}))
                self.assertEqual(self.tg_sent(method)[-1][1][1].getvalue(), b"X")
        self.assertEqual(self.tg_sent("send_document")[-1][1][1].name, "a.pdf")
        self.assertEqual(self.tg_sent("send_video")[-1][1][1].name, "video.bin")

    def test_a_kind_telegram_refuses_is_sent_again_as_a_document(self):
        with mock.patch.object(self.tg.bot, "send_voice", side_effect=make_api_error("Bad Request: wrong file type")), \
                mock.patch.object(self.bale, "download", return_value=(b"V", "voice/file.ogg")):
            self.bale.handle_message(bale_msg(voice={"file_id": "o"}))
        self.assertEqual(self.tg_sent("send_document")[-1][1][1].getvalue(), b"V")
        self.assertIn("رفت", self.bale_sent[-1][1])

    def test_a_document_telegram_refuses_is_reported(self):
        with mock.patch.object(self.tg.bot, "send_document", side_effect=make_api_error("Bad Request")), \
                mock.patch.object(self.bale, "download", return_value=(b"V", "d/file.bin")):
            self.bale.handle_message(bale_msg(document={"file_id": "d", "file_name": "a"}))
        self.assertIn("❌", self.bale_sent[-1][1])

    def test_a_big_file_is_refused_before_download_and_a_failed_download_is_reported(self):
        with mock.patch.object(self.bale, "download") as download:
            self.bale.handle_message(bale_msg(document={"file_id": "d", "file_size": config.BRIDGE_MAX_BYTES + 1}))
            download.assert_not_called()
        self.assertIn("مگابایت", self.bale_sent[-1][1])
        with mock.patch.object(self.bale, "download", side_effect=RuntimeError("tok SECRET")):
            self.bale.handle_message(bale_msg(document={"file_id": "d"}))
        self.assertNotIn("SECRET", self.bale_sent[-1][1])
        self.assertIn("دریافت فایل", self.bale_sent[-1][1])

    def test_location_contact_and_video_work_and_need_the_mode(self):
        self.bale.handle_message(bale_msg(location={"latitude": 1.5, "longitude": 2.5}))
        self.assertIn("maps.google.com/?q=1.5,2.5", self.tg_sent()[-1][1][1])
        self.bale.handle_message(bale_msg("/bridge_off"))
        self.bale_sent.clear()
        self.bale.handle_message(bale_msg(video={"file_id": "v"}))
        self.assertIn("/bridge_on", self.bale_sent[0][1])

    def test_bridging_is_not_counted_against_the_ai_rate_limit_and_commands_still_work(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1), mock.patch.object(self.bale, "download", return_value=(b"X", "d/f.bin")):
            for _ in range(3):
                self.bale.handle_message(bale_msg(document={"file_id": "d", "file_name": "a"}))
        self.assertEqual(len(self.tg_sent("send_document")), 3)
        self.bale.handle_message(bale_msg("/clear"))
        self.assertEqual(len(self.tg_sent("send_document")), 3)   # /clear was not relayed as a file
        self.assertEqual(self.tg_sent(), [])
        self.assertNotIn("📨", " ".join(t for _, t, _ in self.bale_sent))

    def test_unlink_in_bale(self):
        self.bale.handle_message(bale_msg("/unlink"))
        self.assertIsNone(bridge.service.partner(TG, TG_CHAT))
        self.assertFalse(self.session(BALE, BALE_CHAT).bridge_on)
        self.assertIn("قطع", self.bale_sent[-1][1])


class MenuTests(BridgeCase):
    def test_the_main_page_shows_the_bridge_button_only_when_available(self):
        self.tg.on_start(tgm("/start"))
        self.assertIn("m:br", [b.callback_data for b in self.buttons(self.rec.of("reply_to")[-1][2]["reply_markup"])])
        bridge.service.reset()
        self.tg.on_start(tgm("/start"))
        self.assertNotIn("m:br", [b.callback_data for b in self.buttons(self.rec.of("reply_to")[-1][2]["reply_markup"])])

    def test_the_bridge_page_and_its_buttons_on_telegram(self):
        self.tg.on_menu_callback(tg_call("m:br", chat=TG_CHAT))
        edit = self.rec.of("edit_message_text")[-1]
        self.assertIn("وصل نیست", edit[1][0])
        self.assertEqual([b.callback_data for b in self.buttons(edit[2]["reply_markup"])], ["b:link", "m:main"])
        self.link()
        self.tg.on_bridge_callback(tg_call("b:on", chat=TG_CHAT))
        self.assertTrue(self.session().bridge_on)
        edit = self.rec.of("edit_message_text")[-1]
        buttons = self.buttons(edit[2]["reply_markup"])
        self.assertEqual((buttons[0].text, buttons[0].callback_data), ("✅ حالت پل (ارسال به بله)", "b:off"))
        self.tg.on_bridge_callback(tg_call("b:off", chat=TG_CHAT))
        self.assertFalse(self.session().bridge_on)
        self.tg.on_bridge_callback(tg_call("b:unlink", chat=TG_CHAT))
        self.assertIsNone(bridge.service.partner(TG, TG_CHAT))
        markup = self.rec.of("edit_message_text")[-1][2]["reply_markup"]
        self.assertEqual([b.callback_data for b in self.buttons(markup)], ["b:link", "m:main"])

    def test_the_link_button_sends_a_code_and_bad_data_is_ignored(self):
        self.tg.on_bridge_callback(tg_call("b:link", chat=TG_CHAT))
        self.assertIn("/link", self.tg_replies()[-1])
        self.tg.on_bridge_callback(tg_call("b:bogus", chat=TG_CHAT))
        with mock.patch.object(config, "ALLOWED_USERS", [999]):
            self.tg.on_bridge_callback(tg_call("b:link", chat=TG_CHAT))
        self.assertEqual(len(self.tg_replies()), 1)

    def test_the_bale_menu_and_bridge_page(self):
        self.bale.handle_message(bale_msg("/menu"))
        self.assertIn("m:br", [b["callback_data"] for row in self.bale_sent[-1][2]["inline_keyboard"] for b in row])
        self.assertIn("🌉 پل تلگرام", " ".join(b["text"] for row in self.bale_sent[-1][2]["inline_keyboard"] for b in row))
        self.bale.handle_callback(bale_cb("m:br"))
        markup = self.bale_calls[-1][1]["reply_markup"]
        self.assertEqual([b["callback_data"] for row in markup["inline_keyboard"] for b in row], ["b:link", "m:main"])
        self.link()
        self.bale.handle_callback(bale_cb("b:on"))
        self.assertTrue(self.session(BALE, BALE_CHAT).bridge_on)
        self.bale.handle_callback(bale_cb("b:unlink"))
        self.assertIsNone(bridge.service.partner(BALE, BALE_CHAT))
        self.bale.handle_callback(bale_cb("b:link"))
        self.assertIn("/link", self.bale_sent[-1][1])
        self.bale.handle_callback(bale_cb("b:bogus"))

    def test_the_menu_shows_the_bridge_state_in_the_welcome(self):
        self.link()
        self.session().bridge_on = True
        text, _ = menu.page(menu.PAGE_MAIN, self.session(), menu.BridgeState(True, True))
        self.assertIn("🌉 پل", text)


class BaleTransportTests(BaseTestCase):
    """``BaleApp.send_bridge`` and ``bot_username`` against a patched ``requests``."""

    def setUp(self):
        super().setUp()
        self.app = bh.BaleApp(config.BALE_BOT_TOKEN)

    def test_text_is_sent_in_chunks_and_a_refusal_raises(self):
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post, mock.patch.object(config, "BALE_CHUNK_SIZE", 50):
            self.app.send_bridge(60, Item("text", text="word " * 40))
        self.assertGreater(post.call_count, 1)
        with mock.patch("requests.post", return_value=FakeResponse({"ok": False})), self.assertRaises(RuntimeError):
            self.app.send_bridge(60, Item("text", text="x"))

    def test_rich_notices_lose_their_backticks_but_user_text_is_untouched(self):
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post:
            self.app.send_bridge(60, Item("text", text="`/bridge_on`", rich=True))
            self.app.send_bridge(60, Item("text", text="`keep`"))
        self.assertEqual([c.kwargs["json"]["text"] for c in post.call_args_list], ["/bridge_on", "`keep`"])

    def test_a_file_is_uploaded_as_multipart_with_its_caption(self):
        with mock.patch("requests.post", return_value=FakeResponse({"ok": True})) as post:
            self.app.send_bridge(60, Item("photo", data=b"IMG", filename="a.jpg", mime="image/jpeg", caption="cap"))
        (url,), kwargs = post.call_args
        self.assertTrue(url.endswith("/sendPhoto"))
        self.assertEqual(kwargs["data"], {"chat_id": 60, "caption": "cap"})
        self.assertEqual(kwargs["files"]["photo"], ("a.jpg", b"IMG", "image/jpeg"))

    def test_a_refused_kind_is_retried_as_a_document_and_a_double_refusal_raises(self):
        answers = [FakeResponse({"ok": False}), FakeResponse({"ok": True})]
        with mock.patch("requests.post", side_effect=answers) as post:
            self.app.send_bridge(60, Item("voice", data=b"V", filename="v.ogg"))
        self.assertEqual([c.args[0].rsplit("/", 1)[-1] for c in post.call_args_list], ["sendVoice", "sendDocument"])
        with mock.patch("requests.post", return_value=FakeResponse({}, status=400)), self.assertRaises(RuntimeError):
            self.app.send_bridge(60, Item("document", data=b"V", filename="v"))

    def test_username_comes_from_getme(self):
        with mock.patch("requests.get", return_value=FakeResponse({"ok": True, "result": {"username": "my_bale_bot"}})) as get:
            self.assertEqual(self.app.bot_username(), "my_bale_bot")
        self.assertTrue(get.call_args.args[0].endswith("/getMe"))


class TelegramSinkTests(BridgeCase):
    def test_rich_notices_are_html_with_a_plain_fallback_and_user_text_is_plain(self):
        self.tg.send_bridge(TG_CHAT, Item("text", text="go `/bridge_on`", rich=True))
        sent = self.tg_sent()[0]
        self.assertEqual(sent[2]["parse_mode"], "HTML")
        self.assertIn("<code>/bridge_on</code>", sent[1][1])
        with mock.patch.object(self.tg.bot, "send_message", side_effect=[make_api_error("can't parse entities"), None]) as send:
            self.tg.send_bridge(TG_CHAT, Item("text", text="go `/bridge_on`", rich=True))
        self.assertEqual(send.call_args.args[1], "go /bridge_on")
        self.tg.send_bridge(TG_CHAT, Item("text", text="<i>x</i>"))
        self.assertEqual(self.tg_sent()[-1][1][1], "<i>x</i>")

    def test_the_bot_username(self):
        with mock.patch.object(self.tg.bot, "get_me", return_value=SimpleNamespace(username="tg_bot")):
            self.assertEqual(self.tg.bot_username(), "tg_bot")


def bridge_commands_state():
    from bot import bridge_commands
    return bridge_commands.state(TG, TG_CHAT, sessions.get(TG, TG_CHAT))


