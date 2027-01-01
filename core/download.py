"""``/get <link>``: an admin has the server fetch a link and receives the file, or a page's text, in the chat.

For times when a site cannot be reached from the phone but the server can reach both the site and the messenger. A page that
offers files is answered with a numbered list and a button for each, so the direct link never has to be found by hand. Only
an admin in a private chat can use it; for everybody else the command does nothing, like ``/admin``.
"""
import logging
import secrets
import threading
from collections import OrderedDict, namedtuple
from urllib.parse import urlsplit

import config
from core import admin
from core.bridge import Item
from services import fetch_service, link_finder
from services.web_service import extract_urls

log = logging.getLogger(__name__)

COMMAND = "get"
PREFIX = "g:"                 # callback data of the buttons: g:<list>:<number>, or g:<list>:p for the page's text
ROW = 5                       # number buttons per row
MAX_LISTS = 50                # chats whose last list is remembered
NAME_CHARS = 60
USAGE = ("آدرس فایل یا صفحه را بعد از دستور بنویسید، یا روی پیامی که لینک دارد ریپلای کنید:\n"
         "`/get https://example.com/file.pdf`")
WORKING = "⏳ در حال دریافت..."
BUSY = "یک دانلود در حال انجام است؛ بعد از تمام شدنش دوباره بفرستید."
FAILED = "⚠️ دانلود انجام نشد."
NOT_SENT = "⚠️ فایل دانلود شد ولی پیام‌رسان آن را نپذیرفت."
STALE = "این فهرست دیگر معتبر نیست؛ لینک صفحه را دوباره بفرستید."
TEXT_BUTTON = "📄 متن صفحه"

# How an adapter answers one chat: ``send_item(Item)`` raises when refused, ``say(text)``, ``show(text, button_rows)``
Out = namedtuple("Out", "send_item say show")

busy = threading.Lock()       # one download (or PDF, core/pdf.py) at a time: each is held in memory
_lists = OrderedDict()        # (platform, chat id) -> (token, page address, links); in memory only
_lists_lock = threading.Lock()

def link_of(arg, replied_text):
    """The link after the command (``https://`` may be left out), else the first one of the replied-to message."""
    text = (arg or "").strip()
    found = extract_urls(text)
    if found:
        return found[0]
    word = text.split()[0] if text else ""
    if "." in word and "://" not in word:
        return f"https://{word}"
    found = extract_urls(replied_text or "")
    return found[0] if found else word


def _size(count):
    return f"{count / (1024 * 1024):.1f} MB" if count >= 1024 * 1024 else f"{max(1, round(count / 1024))} KB"


def _remember(key, url, links):
    token = secrets.token_hex(3)
    with _lists_lock:
        _lists[key] = (token, url, links)
        _lists.move_to_end(key)
        while len(_lists) > MAX_LISTS:
            _lists.popitem(last=False)
    return token


def _last_list(key):
    with _lists_lock:
        return _lists.get(key)


def _offer(key, url, links, out):
    """Show the files a page offers: the names in the message, a numbered button for each."""
    shown, more = links[:link_finder.MAX_LINKS], len(links) - link_finder.MAX_LINKS
    token = _remember(key, url, shown)
    host = urlsplit(url).hostname or ""
    lines = [f"🔗 فایل‌ها و لینک‌های دانلود این صفحه ({host}):"]
    for number, link in enumerate(shown, 1):
        line = f"{number}. {link.name[:NAME_CHARS]}"
        if link.size:
            line += f" ({_size(link.size)})"
            if link.size > config.GET_MAX_BYTES:
                line += " ⚠️ بزرگ‌تر از سقف"
        if not link.is_file:
            line += " (صفحه‌ی بعد)"
        other = urlsplit(link.url).hostname or ""
        if other != host:
            line += f" ← {other}"
        lines.append(line)
    if more > 0:
        lines.append(f"و {more} مورد دیگر که نشان داده نشد.")
    lines.append("شماره را بزنید یا بنویسید:\n/get 1\n⚠️ بین لینک‌ها ممکن است تبلیغ باشد.")
    buttons = [(str(number), f"{PREFIX}{token}:{number}") for number in range(1, len(shown) + 1)]
    rows = [buttons[start:start + ROW] for start in range(0, len(buttons), ROW)]
    out.show("\n".join(lines), rows + [[(TEXT_BUTTON, f"{PREFIX}{token}:p")]])


def _deliver(key, url, out, as_text=False):
    """Fetch ``url`` and answer: a list of its files when it is a page that has some (unless ``as_text``), else the file."""
    if not busy.acquire(blocking=False):
        out.say(BUSY)
        return
    try:
        out.say(WORKING)
        try:
            links = [] if as_text else link_finder.github(url)
            got = None if links else fetch_service.fetch(url)
            if got is not None and not as_text:
                links = link_finder.from_page(got.anchors, got.base)
        except fetch_service.FetchError as e:
            out.say(f"⚠️ {e}")
            return
        except Exception as e:      # the type only: the message of a network error repeats the link
            log.warning("/get failed: %s", type(e).__name__)
            out.say(FAILED)
            return
        if links:
            _offer(key, url, links, out)
            return
        host = urlsplit(url).hostname or ""
        kind = "متن صفحه" if got.is_page else "فایل"
        try:
            out.send_item(Item("document", data=got.data, filename=got.filename, mime=got.mime,
                               caption=f"📥 {kind} از {host}\n{_size(len(got.data))}"))
        except Exception as e:
            log.warning("/get: the file was not accepted: %s", type(e).__name__)
            out.say(NOT_SENT)
    finally:
        busy.release()


def _pick(key, entry, number, out):
    links = entry[2]
    if not 1 <= number <= len(links):
        out.say(STALE)
        return
    _deliver(key, links[number - 1].url, out)


def run_command(platform, chat_id, user_id, chat_type, arg, replied_text, out):
    """``/get`` with a link, a number of the last list, or as a reply to a message with a link."""
    if not admin.is_admin(platform, user_id) or chat_type != "private":
        return
    key, text = (platform, chat_id), (arg or "").strip()
    if text.isdecimal():
        entry = _last_list(key)
        if entry is None:
            out.say(STALE)
        else:
            _pick(key, entry, int(text), out)
        return
    url = link_of(arg, replied_text)
    if not url:
        out.say(USAGE)
        return
    _deliver(key, url, out)


def press(platform, chat_id, user_id, data, out):
    """A button of a list. A list exists only for a chat where an admin asked in private."""
    if not admin.is_admin(platform, user_id):
        return
    key = (platform, chat_id)
    token, _, choice = data[len(PREFIX):].partition(":")
    entry = _last_list(key)
    if entry is None or entry[0] != token:
        out.say(STALE)
    elif choice == "p":
        _deliver(key, entry[1], out, as_text=True)
    elif choice.isdecimal():
        _pick(key, entry, int(choice), out)
