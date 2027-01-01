"""Fetch one link for ``/get``: a file as it is, a web page as plain text together with the links it holds.

The server makes the request, so the address is checked first: only http(s), and only hosts whose every address is public
(never the server itself or its private network), again after each redirect. Size and time are capped. Error messages are
Persian and safe to show; nothing here logs or repeats a link, which may carry a token.
"""
import codecs
import ipaddress
import json
import mimetypes
import os
import re
import socket
import time
from collections import namedtuple
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

import requests

import config

# ``anchors`` are a page's ``(address, label, marked for download)``; ``base`` is what relative ones start from
Fetched = namedtuple("Fetched", "data filename mime is_page anchors base", defaults=((), ""))

MAX_REDIRECTS = 5
CONNECT_TIMEOUT, READ_TIMEOUT = 10, 20
CHUNK_BYTES = 64 * 1024
MAX_HTML_BYTES = 5 * 1024 * 1024     # a larger page is sent as it is: parsing it could stall the bot
MAX_STEM = 80
MAX_ANCHORS = 3000
REDIRECTS = (301, 302, 303, 307, 308)
HTML_TYPES = ("text/html", "application/xhtml+xml")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal-assistant-bot)", "Accept-Encoding": "identity"}
NO_PROXY = {"http": None, "https": None}   # the address that was checked is the one connected to

BAD_LINK = "این آدرس معتبر نیست؛ فقط لینک http یا https."
PRIVATE_ADDRESS = "این آدرس به شبکه‌ی داخلی اشاره می‌کند و باز نمی‌شود."
UNKNOWN_HOST = "نام سایت پیدا نشد."
UNREACHABLE = "به آدرس مقصد وصل نشدم یا ارتباط قطع شد."
TOO_MANY_REDIRECTS = "لینک بیش از حد تغییر مسیر داد."
TOO_SLOW = "دانلود بیش از حد طول کشید."
EMPTY = "فایل مقصد خالی است."


class FetchError(Exception):
    """The link could not be fetched; the message is Persian and safe to show. ``status`` is the site's answer, if any."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _too_big():
    return FetchError(f"فایل از سقف {config.GET_MAX_BYTES / (1024 * 1024):g} مگابایت بزرگ‌تر است.")


def _is_public(address):
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour or ip.teredo:
            return False
    return ip.is_global and not ip.is_multicast


def check_url(url):
    """Raise ``FetchError`` unless ``url`` is a plain http(s) link to a public host."""
    if any(c.isspace() or c == "\\" for c in url):
        raise FetchError(BAD_LINK)
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise FetchError(BAD_LINK) from None
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        raise FetchError(BAD_LINK)
    try:
        found = socket.getaddrinfo(host, port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        raise FetchError(UNKNOWN_HOST) from None
    if not found or not all(_is_public(entry[4][0]) for entry in found):
        raise FetchError(PRIVATE_ADDRESS)


def _peer_address(resp):
    """The address actually connected to, when the HTTP library lets it be seen."""
    # the connection keeps the socket while it stays open; a "Connection: close" answer leaves it only to the body reader
    for path in (("connection", "sock"), ("_fp", "fp", "raw", "_sock")):
        found = resp.raw if hasattr(resp, "raw") else None
        for name in path:
            found = getattr(found, name, None)
        try:
            return found.getpeername()[0]
        except (AttributeError, OSError, IndexError, TypeError):
            continue
    return None


def _direct_file_link(url):
    """An arXiv abstract page stands for its PDF, a file page of GitHub for the file."""
    url = re.sub(r"^(https?://(?:www\.)?arxiv\.org)/abs/", r"\1/pdf/", url)
    return re.sub(r"^https?://(?:www\.)?github\.com/([^/?#]+)/([^/?#]+)/blob/", r"https://raw.githubusercontent.com/\1/\2/", url)


def _open(url):
    """Follow redirects by hand, checking every address on the way. Returns ``(response, final url)``."""
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        try:
            resp = requests.get(url, headers=HEADERS, stream=True, allow_redirects=False,
                                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), proxies=NO_PROXY)
        except requests.RequestException:
            raise FetchError(UNREACHABLE) from None
        peer = _peer_address(resp)    # a name that answers differently the second time must not reach inside
        if peer is not None and not _is_public(peer):
            resp.close()
            raise FetchError(PRIVATE_ADDRESS)
        location = resp.headers.get("Location")
        if resp.status_code in REDIRECTS and location:
            resp.close()
            url = urljoin(url, location)
            continue
        if resp.status_code != 200:
            resp.close()
            raise FetchError(f"سرور مقصد با کد {resp.status_code} جواب داد.", resp.status_code)
        return resp, url
    raise FetchError(TOO_MANY_REDIRECTS)


def _read(resp, deadline):
    try:
        announced = int(resp.headers.get("Content-Length") or 0)
    except ValueError:
        announced = 0
    if announced > config.GET_MAX_BYTES:
        raise _too_big()
    data = bytearray()
    try:
        for chunk in resp.iter_content(CHUNK_BYTES):
            data += chunk
            if len(data) > config.GET_MAX_BYTES:
                raise _too_big()
            if time.monotonic() > deadline:
                raise FetchError(TOO_SLOW)
    except requests.RequestException:
        raise FetchError(UNREACHABLE) from None
    if not data:
        raise FetchError(EMPTY)
    return bytes(data)


# ---------------------------------------------------------------- a web page as text
class _PageText(HTMLParser):
    SKIP = ("script", "style", "noscript", "template", "svg", "iframe", "nav")
    BLOCKS = ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "table", "ul", "ol",
              "section", "article", "header", "footer")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.title, self._skip, self._pre, self._in_title = [], "", 0, 0, False
        self.anchors, self.base, self._anchor = [], "", None

    def _close_anchor(self):
        if self._anchor and len(self.anchors) < MAX_ANCHORS:
            href, words, marked = self._anchor
            self.anchors.append((href, " ".join(" ".join(words).split())[:100], marked))
        self._anchor = None

    def _collect(self, tag, attrs):
        found = dict(attrs)
        if tag == "a":
            self._close_anchor()
            if found.get("href"):
                self._anchor = (found["href"], [found.get("title") or ""], "download" in found)
        elif tag in ("source", "video", "audio") and found.get("src") and len(self.anchors) < MAX_ANCHORS:
            self.anchors.append((found["src"], "", True))
        elif tag == "base" and found.get("href"):
            self.base = found["href"]

    def handle_starttag(self, tag, attrs):
        self._collect(tag, attrs)    # links are wanted from menus too, although their text is not
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCKS:
            self.parts.append("\n")
        self._pre += tag == "pre"

    def handle_endtag(self, tag):
        if tag == "a":
            self._close_anchor()
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCKS:
            self.parts.append("\n")
        if tag == "pre":
            self._pre = max(0, self._pre - 1)

    def handle_data(self, data):
        if self._anchor and not self._skip and len(self._anchor[1]) < 20:
            self._anchor[1].append(data)
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.parts.append(data if self._pre else re.sub(r"\s+", " ", data))


def read_page(data, charset=""):
    """``(title, text, anchors, base)`` of an HTML page; code blocks keep their spacing."""
    if not charset:
        found = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", data[:4096], re.IGNORECASE)
        charset = found[1].decode("ascii") if found else "utf-8"
    try:
        codecs.lookup(charset)
    except LookupError:
        charset = "utf-8"
    parser = _PageText()
    parser.feed(data.decode(charset, errors="replace"))
    parser.close()
    parser._close_anchor()
    text = re.sub(r"[ \t]+\n", "\n", "".join(parser.parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return " ".join(parser.title.split()), text, tuple(parser.anchors), parser.base


# ---------------------------------------------------------------- names
def safe_name(name, fallback="download"):
    """A file name without folders or characters that a phone would refuse."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(c if c.isalnum() or c in " ._-()\u200c" else "_" for c in name).strip(" .")
    stem, ext = os.path.splitext(name or fallback)
    return stem[:MAX_STEM] + ext[:12]


def _header(resp):
    """``(mime type, charset, suggested file name)`` from the answer's headers."""
    message = Message()
    for name in ("Content-Type", "Content-Disposition"):
        value = resp.headers.get(name)
        if value:
            message[name] = value
    mime = message.get_content_type() if "Content-Type" in message else "application/octet-stream"
    suggested = message.get_filename() or ""
    try:
        suggested = suggested.encode("latin-1").decode("utf-8")   # a raw UTF-8 header arrives read as Latin-1
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return mime, message.get_content_charset() or "", suggested


def fetch(url):
    """The link as ``Fetched``. Raises ``FetchError``."""
    deadline = time.monotonic() + config.GET_TIMEOUT_SECONDS
    resp, final = _open(_direct_file_link(url))
    try:
        data = _read(resp, deadline)
        mime, charset, suggested = _header(resp)
    finally:
        resp.close()
    path_name = unquote(urlsplit(final).path.rstrip("/").split("/")[-1])
    anchors, base = (), ""
    if mime in HTML_TYPES and not suggested and len(data) <= MAX_HTML_BYTES:
        title, text, anchors, base = read_page(data, charset)
        base = urljoin(final, base)
        if text:
            body = f"{title}\n{final}\n\n{text}\n" if title else f"{final}\n\n{text}\n"
            stem = safe_name(title.replace("/", " ") or path_name or urlsplit(final).hostname, "page")
            return Fetched(body.encode("utf-8"), f"{stem[:MAX_STEM]}.txt", "text/plain", True, anchors, base)
    name = safe_name(suggested or path_name)
    ending = os.path.splitext(name)[1]
    if (not ending or ending[1:].isdigit()) and mime != "application/octet-stream":
        name += mimetypes.guess_extension(mime) or ""      # "pdf/2401.00001" has no usable ending of its own
    return Fetched(data, name, mime, False, anchors, base)


def fetch_json(url):
    """A small JSON answer of a public API, under the same address rules. Raises ``FetchError``."""
    deadline = time.monotonic() + config.GET_TIMEOUT_SECONDS
    resp, _ = _open(url)
    try:
        return json.loads(_read(resp, deadline))
    except ValueError:
        raise FetchError(UNREACHABLE) from None
    finally:
        resp.close()
