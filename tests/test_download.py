"""``/get``: what may be fetched, how it arrives, and who may ask."""
import socket
from unittest import mock

import requests

import config
from bot import bale_handler as bh
from bot import telegram_handler as th
from core import download
from core.session import PLATFORM_TELEGRAM
from services import fetch_service, link_finder
from tests.helpers import BaseTestCase, FakeResponse, patch_bot, tg_call, tg_message

ADMIN, OTHER = 111, 222
PUBLIC = "93.184.216.34"


def resolves_to(*addresses):
    return mock.patch.object(socket, "getaddrinfo", return_value=[(2, 1, 6, "", (a, 443)) for a in addresses])


def answer(content=b"DATA", status=200, **headers):
    return FakeResponse(status=status, content=content, headers={k.replace("_", "-"): v for k, v in headers.items()})


class CheckUrlTests(BaseTestCase):
    def assert_refused(self, url, *addresses):
        with resolves_to(*(addresses or (PUBLIC,))), self.assertRaises(fetch_service.FetchError, msg=url):
            fetch_service.check_url(url)

    def test_a_public_link_is_accepted(self):
        with resolves_to(PUBLIC):
            fetch_service.check_url("https://example.com/a.pdf")

    def test_internal_addresses_are_refused(self):
        for address in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                        "224.0.0.1", "::1", "fe80::1%eth0", "fc00::1", "::ffff:127.0.0.1", "2002:7f00:1::"):
            self.assert_refused("https://name.example/x", address)

    def test_one_internal_address_among_public_ones_is_enough(self):
        self.assert_refused("https://name.example/x", PUBLIC, "127.0.0.1")

    def test_other_schemes_user_names_and_tricks_are_refused(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "https://user:pw@example.com/", "https://a.example\\@127.0.0.1/",
                    "https:///nohost", "abc", "https://example.com:99999/", "https://exa mple.com/"):
            self.assert_refused(url)


class FetchTests(BaseTestCase):
    def fetch(self, url, *responses):
        with resolves_to(PUBLIC), mock.patch.object(requests, "get", side_effect=list(responses)) as get:
            got = fetch_service.fetch(url)
        self.get = get
        return got

    def test_a_file_keeps_its_bytes_and_name(self):
        got = self.fetch("https://example.com/files/report.pdf", answer(b"%PDF", Content_Type="application/pdf"))
        self.assertEqual((got.data, got.filename, got.mime, got.is_page), (b"%PDF", "report.pdf", "application/pdf", False))
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_the_name_of_the_answer_wins_and_is_made_safe(self):
        got = self.fetch("https://example.com/dl?id=1",
                         answer(Content_Type="application/zip", Content_Disposition='attachment; filename="../../a?b.zip"'))
        self.assertEqual(got.filename, "a_b.zip")

    def test_an_arxiv_abstract_link_gives_the_pdf(self):
        got = self.fetch("https://arxiv.org/abs/2401.00001", answer(b"%PDF", Content_Type="application/pdf"))
        self.assertEqual(self.get.call_args.args[0], "https://arxiv.org/pdf/2401.00001")
        self.assertEqual(got.filename, "2401.00001.pdf")

    def test_a_page_arrives_as_text_with_code_spacing_kept(self):
        html = "<title>راهنما</title><nav>menu</nav><script>x()</script><p>سلام   دنیا</p><pre>a\n    b</pre>"
        got = self.fetch("https://example.com/docs", answer(html.encode(), Content_Type="text/html; charset=utf-8"))
        text = got.data.decode()
        self.assertEqual((got.filename, got.mime, got.is_page), ("راهنما.txt", "text/plain", True))
        self.assertIn("سلام دنیا", text)
        self.assertIn("a\n    b", text)
        self.assertNotIn("menu", text)
        self.assertNotIn("x()", text)

    def test_a_page_without_text_arrives_as_it_is(self):
        got = self.fetch("https://example.com/app", answer(b"<script>draw()</script>", Content_Type="text/html"))
        self.assertEqual((got.data, got.filename, got.is_page), (b"<script>draw()</script>", "app.html", False))

    def test_redirects_are_followed_and_each_address_is_checked(self):
        got = self.fetch("https://example.com/a", answer(status=302, Location="/b.bin"), answer(b"ok"))
        self.assertEqual(got.filename, "b.bin")
        with mock.patch.object(socket, "getaddrinfo", side_effect=[[(2, 1, 6, "", (PUBLIC, 443))], [(2, 1, 6, "", ("127.0.0.1", 80))]]), \
                mock.patch.object(requests, "get", side_effect=[answer(status=302, Location="http://inside/")]) as get, \
                self.assertRaises(fetch_service.FetchError):
            fetch_service.fetch("https://example.com/a")
        self.assertEqual(get.call_count, 1)

    def test_endless_redirects_stop(self):
        with self.assertRaises(fetch_service.FetchError):
            self.fetch("https://example.com/a", *[answer(status=302, Location="/a") for _ in range(10)])

    def test_the_address_really_connected_to_is_checked_too(self):
        response = answer()
        response.raw = mock.Mock()
        response.raw.connection.sock.getpeername.return_value = ("127.0.0.1", 443)
        with self.assertRaises(fetch_service.FetchError):
            self.fetch("https://example.com/a", response)
        self.assertTrue(response.closed)

    def test_size_status_and_empty_answers_are_errors(self):
        with mock.patch.object(config, "GET_MAX_BYTES", 3):
            for response in (answer(b"12345"), answer(b"1", Content_Length="999")):
                with self.assertRaises(fetch_service.FetchError):
                    self.fetch("https://example.com/big", response)
        for response in (answer(status=404), answer(b"")):
            with self.assertRaises(fetch_service.FetchError):
                self.fetch("https://example.com/x", response)

    def test_a_network_error_does_not_repeat_the_link(self):
        with self.assertRaises(fetch_service.FetchError) as caught:
            self.fetch("https://example.com/a?token=SECRET", requests.ConnectionError("https://example.com/a?token=SECRET"))
        self.assertNotIn("SECRET", str(caught.exception))


class NameTests(BaseTestCase):
    def test_a_name_never_contains_a_folder(self):
        for raw, wanted in (("../../etc/passwd", "passwd"), ("..\\..\\x.exe", "x.exe"),
                            ("..", "download"), ("a" * 200 + ".pdf", "a" * 80 + ".pdf")):
            self.assertEqual(fetch_service.safe_name(raw), wanted, raw)


class LinkTests(BaseTestCase):
    def test_where_the_link_comes_from(self):
        cases = {("https://a.com/x.", ""): "https://a.com/x", ("a.com/x.zip", ""): "https://a.com/x.zip",
                 ("", "ببین https://b.com/y خوبه"): "https://b.com/y", ("این", "https://b.com/y"): "https://b.com/y",
                 ("", "no link"): "", ("", ""): ""}
        for (arg, replied), wanted in cases.items():
            self.assertEqual(download.link_of(arg, replied), wanted, (arg, replied))


PAGE_HTML = """<title>App</title><nav><a href="/files/app.apk">نسخه اندروید</a></nav>
<a href="shot.png">تصویر</a><a href="/about">about</a><a href="/dl/win">دانلود ویندوز</a><a href="guide.pdf#p2">Guide</a>
<a href="/files/app.apk">again</a><a href="javascript:download()">download</a><a href="mailto:a@b.c">download</a>
<a href="https://ads.example/x" download>x</a><video src="/v/clip"></video><p>متن</p>"""


class FindLinksTests(BaseTestCase):
    def links(self, html, base="https://example.com/p/"):
        _, _, anchors, _ = fetch_service.read_page(html.encode())
        return link_finder.from_page(anchors, base)

    def test_files_first_then_marked_links_download_pages_and_pictures(self):
        got = self.links(PAGE_HTML)
        self.assertEqual([(link.url, link.is_file) for link in got], [
            ("https://example.com/files/app.apk", True), ("https://example.com/p/guide.pdf", True),
            ("https://ads.example/x", True), ("https://example.com/v/clip", True),
            ("https://example.com/dl/win", False), ("https://example.com/p/shot.png", True)])
        self.assertEqual((got[0].name, got[4].name), ("app.apk", "دانلود ویندوز"))

    def test_an_ordinary_page_offers_nothing(self):
        self.assertEqual(self.links('<a href="/">home</a><a href="/about">about</a><p>text</p>'), [])

    def test_a_base_address_is_honoured_and_a_page_keeps_its_links_next_to_its_text(self):
        html = b'<base href="https://cdn.example.com/r/"><p>hi</p><a href="a.zip">a</a>'
        with resolves_to(PUBLIC), mock.patch.object(requests, "get", return_value=answer(html, Content_Type="text/html")):
            got = fetch_service.fetch("https://example.com/")
        self.assertTrue(got.is_page)
        self.assertEqual(link_finder.from_page(got.anchors, got.base)[0].url, "https://cdn.example.com/r/a.zip")

    def test_a_github_file_page_stands_for_the_file(self):
        with resolves_to(PUBLIC), mock.patch.object(requests, "get", return_value=answer(b"x")) as get:
            fetch_service.fetch("https://github.com/o/r/blob/main/a.py")
        self.assertEqual(get.call_args.args[0], "https://raw.githubusercontent.com/o/r/main/a.py")


class GitHubTests(BaseTestCase):
    RELEASE = {"tag_name": "v2", "zipball_url": "https://api.github.com/repos/o/r/zipball/v2", "assets": [
        {"name": "notes.txt", "size": 10, "browser_download_url": "https://github.com/o/r/releases/download/v2/notes.txt"},
        {"name": "app.apk", "size": 2048, "browser_download_url": "https://github.com/o/r/releases/download/v2/app.apk"}]}

    def ask(self, url, **how):
        with mock.patch.object(fetch_service, "fetch_json", **how) as fetch_json:
            got = link_finder.github(url)
        return got, fetch_json

    def test_repository_and_release_addresses_list_the_assets_and_the_source(self):
        for url, api in (("https://github.com/o/r", "releases/latest"), ("https://github.com/o/r.git", "releases/latest"),
                         ("https://github.com/o/r/releases", "releases/latest"),
                         ("https://github.com/o/r/releases/tag/v2", "releases/tags/v2")):
            got, fetch_json = self.ask(url, return_value=self.RELEASE)
            fetch_json.assert_called_once_with(f"https://api.github.com/repos/o/r/{api}")
            self.assertEqual([link.name for link in got], ["app.apk", "notes.txt", "r-v2-source.zip"], url)
        self.assertEqual(got[0].size, 2048)

    def test_other_addresses_are_not_asked(self):
        for url in ("https://github.com/o", "https://github.com/o/r/issues", "https://gitlab.com/o/r", "https://github.com/o/r%20x"):
            got, fetch_json = self.ask(url, return_value=self.RELEASE)
            self.assertEqual(got, [], url)
            fetch_json.assert_not_called()

    def test_without_a_release_the_source_is_offered_and_other_failures_fall_back_to_the_page(self):
        got, _ = self.ask("https://github.com/o/r", side_effect=fetch_service.FetchError("x", 404))
        self.assertEqual([link.name for link in got], ["r-source.zip"])
        for url, status in (("https://github.com/o/r", 403), ("https://github.com/o/r/releases", 404)):
            self.assertEqual(self.ask(url, side_effect=fetch_service.FetchError("x", status))[0], [])

    def test_the_status_of_a_refusal_is_kept(self):
        with resolves_to(PUBLIC), mock.patch.object(requests, "get", return_value=answer(status=404)), \
                self.assertRaises(fetch_service.FetchError) as caught:
            fetch_service.fetch_json("https://api.github.com/x")
        self.assertEqual(caught.exception.status, 404)


class CommandCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        download._lists.clear()
        for name in ("ADMIN_TELEGRAM_IDS", "ADMIN_BALE_IDS"):
            patcher = mock.patch.object(config, name, [ADMIN])
            patcher.start()
            self.addCleanup(patcher.stop)
        fetch = mock.patch.object(fetch_service, "fetch",
                                  return_value=fetch_service.Fetched(b"DATA", "a.pdf", "application/pdf", False))
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)


class RunCommandTests(CommandCase):
    def run_get(self, user=ADMIN, chat_type="private", arg="https://example.com/a.pdf", send=None, platform=PLATFORM_TELEGRAM):
        self.said, self.items = [], []
        out = download.Out(send or self.items.append, self.said.append, self.fail)
        download.run_command(platform, 1, user, chat_type, arg, "", out)

    def test_an_admin_gets_the_file(self):
        self.run_get()
        [item] = self.items
        self.assertEqual((item.kind, item.data, item.filename), ("document", b"DATA", "a.pdf"))
        self.assertIn("example.com", item.caption)
        self.assertEqual(self.said, [download.WORKING])

    def test_others_and_groups_get_nothing_at_all(self):
        for user, chat_type in ((OTHER, "private"), (ADMIN, "group"), (ADMIN, None)):
            self.run_get(user=user, chat_type=chat_type)
            self.assertEqual((self.said, self.items), ([], []))
        self.fetch.assert_not_called()

    def test_no_link_shows_the_usage(self):
        self.run_get(arg="")
        self.assertEqual(self.said, [download.USAGE])

    def test_failures_are_reported_and_the_next_download_still_works(self):
        self.fetch.side_effect = fetch_service.FetchError("خطا")
        self.run_get()
        self.assertEqual(self.said[-1], "⚠️ خطا")
        self.fetch.side_effect = RuntimeError("https://secret")
        with self.assertLogs(download.log, "WARNING") as logs:
            self.run_get()
        self.assertEqual(self.said[-1], download.FAILED)
        self.assertNotIn("secret", logs.output[0])
        self.fetch.side_effect = None

        def refuse(item):
            raise RuntimeError("too large")

        with self.assertLogs(download.log, "WARNING"):
            self.run_get(send=refuse)
        self.assertEqual(self.said[-1], download.NOT_SENT)
        self.run_get()
        self.assertEqual(len(self.items), 1)

    def test_one_download_at_a_time(self):
        def nested(item):
            said = []
            download.run_command(PLATFORM_TELEGRAM, 1, ADMIN, "private", "https://a.com/b", "",
                                 download.Out(self.fail, said.append, self.fail))
            self.assertEqual(said, [download.BUSY])

        self.run_get(send=nested)
        self.assertEqual(self.fetch.call_count, 1)


class ListTests(CommandCase):
    """A page with files is answered with a numbered list; a button or a number picks from it."""

    PAGE = fetch_service.Fetched(b"text", "page.txt", "text/plain", True,
                                 (("/a.apk", "", False), ("/dl", "download", False)), "https://example.com/")

    def setUp(self):
        super().setUp()
        self.fetch.side_effect = lambda url: self.PAGE if url == "https://example.com/" else fetch_service.Fetched(
            url.encode(), "a.apk", "application/octet-stream", False)
        self.said, self.items, self.shown = [], [], []
        self.out = download.Out(self.items.append, self.said.append, lambda text, rows: self.shown.append((text, rows)))

    def get(self, arg, chat=1, user=ADMIN):
        download.run_command(PLATFORM_TELEGRAM, chat, user, "private", arg, "", self.out)

    def press(self, data, chat=1, user=ADMIN):
        download.press(PLATFORM_TELEGRAM, chat, user, data, self.out)

    def buttons(self):
        return {label: data for row in self.shown[-1][1] for label, data in row}

    def test_a_page_with_files_lists_them_and_sends_nothing_yet(self):
        self.get("https://example.com/")
        [(text, _)] = self.shown
        self.assertIn("1. a.apk", text)
        self.assertIn("2. download (صفحه‌ی بعد)", text)
        self.assertEqual(list(self.buttons()), ["1", "2", download.TEXT_BUTTON])
        self.assertTrue(all(len(data.encode()) <= 64 for data in self.buttons().values()))
        self.assertEqual(self.items, [])

    def test_a_button_or_a_number_fetches_that_entry_and_the_text_button_the_page(self):
        self.get("https://example.com/")
        buttons = self.buttons()
        self.press(buttons["1"])
        self.get("۱")
        self.assertEqual([item.data for item in self.items], [b"https://example.com/a.apk"] * 2)
        self.press(buttons[download.TEXT_BUTTON])
        self.assertEqual(self.items[-1].filename, "page.txt")

    def test_old_lists_wrong_numbers_and_other_chats_get_a_notice_and_no_file(self):
        self.get("1")
        self.get("https://example.com/")
        old = self.buttons()["1"]
        self.get("https://example.com/")
        self.press(old)
        self.press(self.buttons()["1"], chat=2)
        self.get("9")
        self.assertEqual(self.said.count(download.STALE), 4)
        self.assertEqual(self.items, [])

    def test_only_an_admin_may_press(self):
        self.get("https://example.com/")
        self.said.clear()
        self.press(self.buttons()["1"], user=OTHER)
        self.assertEqual((self.said, self.items, self.fetch.call_count), ([], [], 1))

    def test_a_long_list_is_cut_and_says_so_and_oversized_files_are_marked(self):
        links = [link_finder.Link(f"https://other.example/{n}.zip", f"{n}.zip", config.GET_MAX_BYTES + 1) for n in range(25)]
        with mock.patch.object(link_finder, "github", return_value=links):
            self.get("https://github.com/o/r")
        [(text, rows)] = self.shown
        self.assertIn("و 5 مورد دیگر", text)
        self.assertIn("بزرگ‌تر از سقف", text)
        self.assertIn("← other.example", text)
        self.assertEqual([len(row) for row in rows], [5, 5, 5, 5, 1])
        self.fetch.assert_not_called()

    def test_both_bots_show_the_buttons_and_answer_a_press(self):
        app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        rec = patch_bot(self, app)
        app.on_get(tg_message(text="/get https://example.com/", user=ADMIN))
        markup = rec.of("send_message")[-1][2]["reply_markup"]
        app.on_get_callback(tg_call(markup.keyboard[0][0].callback_data, user=ADMIN))
        self.assertEqual(len(rec.of("send_document")), 1)

        bale = bh.BaleApp(config.BALE_BOT_TOKEN)
        chat = {"id": 60, "type": "private"}
        with mock.patch.object(bale, "send_bridge") as deliver, mock.patch.object(bale, "send", return_value=True) as send, \
                mock.patch.object(bale, "_call") as call:
            bale.handle_message({"chat": chat, "from": {"id": ADMIN}, "text": "/get https://example.com/"})
            data = send.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            bale.handle_callback({"id": "c", "from": {"id": ADMIN}, "data": data, "message": {"message_id": 5, "chat": chat}})
        self.assertEqual(deliver.call_args.args[1].filename, "a.apk")
        self.assertEqual(call.call_args.args[0], "answerCallbackQuery")

    def test_bale_without_buttons_still_gets_the_list(self):
        bale = bh.BaleApp(config.BALE_BOT_TOKEN)
        with mock.patch.object(bale, "send", return_value=False) as send:
            bale.handle_message({"chat": {"id": 60, "type": "private"}, "from": {"id": ADMIN}, "text": "/get https://example.com/"})
        self.assertIn("1. a.apk", send.call_args.args[1])
        self.assertNotIn("reply_markup", send.call_args.kwargs)


class AdapterTests(CommandCase):
    def test_telegram_sends_a_document_and_reads_a_replied_link(self):
        app = th.TelegramApp(config.TELEGRAM_BOT_TOKEN)
        rec = patch_bot(self, app)
        replied = tg_message(text="https://example.com/a.pdf")
        app.on_get(tg_message(text="/get", user=ADMIN, reply_to_message=replied))
        self.assertEqual(len(rec.of("send_document")), 1)
        self.fetch.assert_called_once_with("https://example.com/a.pdf")
        self.assertIn("get", [c for h in app.bot.message_handlers for c in (h["filters"].get("commands") or [])])

    def test_bale_sends_a_document_and_never_asks_the_model(self):
        app = bh.BaleApp(config.BALE_BOT_TOKEN)
        chat = {"id": 60, "type": "private"}
        with mock.patch.object(app, "send_bridge") as deliver, mock.patch.object(app, "send") as send, \
                mock.patch.object(app, "answer") as model:
            app.handle_message({"chat": chat, "from": {"id": ADMIN}, "text": "/get https://example.com/a.pdf"})
            self.assertEqual(deliver.call_args.args[1].filename, "a.pdf")
            app.handle_message({"chat": chat, "from": {"id": OTHER}, "text": "/get https://example.com/a.pdf"})
        self.assertEqual((deliver.call_count, send.call_count, self.fetch.call_count), (1, 1, 1))
        model.assert_not_called()
