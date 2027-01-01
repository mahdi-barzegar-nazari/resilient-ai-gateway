"""``/pdf``: an admin gets a PDF of a text, a web page, a picture, several pictures, a text file or the last answer.

``/pdf start`` collects the pictures that follow (in memory: a restart forgets them) until ``/pdf done`` or its button.

Like ``/get`` it is for an admin in a private chat only and silent for everybody else: a link given to it is fetched by the
server, under the rules of ``services/fetch_service.py``. Nothing is stored and nothing goes to a model.
"""
import html
import logging
import os
import re
import threading
import time
from collections import namedtuple
from urllib.parse import urlsplit

import config
from core import admin, download
from core.bridge import Item
from services import fetch_service, file_service, pdf_service
from services.tools import split_command
from services.web_service import extract_urls
from utils.formatters import to_telegram_html

log = logging.getLogger(__name__)

COMMAND = "pdf"
PREFIX = "pdf:"                    # callback data of the buttons shown while pictures are collected
START, DONE, CANCEL = "start", "done", "cancel"
MAX_PAGES = 30                     # pictures in one file
IDLE_SECONDS = 15 * 60             # a collection nobody added to is forgotten, so later pictures are read as usual
BUTTONS = [[("✅ ساختن PDF", PREFIX + DONE), ("❌ لغو", PREFIX + CANCEL)]]
IMAGE_ENDINGS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff")
USAGE = ("متن یا لینک صفحه را بعد از دستور بنویسید، یا روی یک پیام، عکس یا فایل متنی با همین دستور ریپلای کنید. "
         "عکس را با همین دستور به‌عنوان کپشن هم می‌توانید بفرستید.\n`/pdf`\n`/pdf https://example.com/article`\n"
         "برای چند عکس در یک فایل:\n`/pdf start`\n"
         "دستور تنها و بدون ریپلای، از آخرین جواب ربات PDF می‌سازد (اگر جوابی باشد).")
WORKING = "⏳ در حال ساخت PDF..."
FAILED = "⚠️ ساختن PDF انجام نشد."
NOT_SENT = "⚠️ PDF ساخته شد ولی پیام‌رسان آن را نپذیرفت."
ALREADY = "این فایل خودش PDF است."
UNSUPPORTED = "از این نوع فایل نمی‌توانم PDF بسازم؛ فقط متن، صفحه‌ی وب، عکس، فایل متنی و docx."
NO_PAGE_TEXT = "متنی در این صفحه پیدا نشد (شاید با جاوااسکریپت ساخته می‌شود یا خیلی بزرگ است)."
TEXT_ONLY = "فقط متن فایل آمده؛ قالب‌بندی، جدول و عکس‌ها نه."
CUT = "متن طولانی بود و آخرش جا ماند."

STARTED = "عکس‌ها را بفرستید (تا {limit} تا، آلبوم هم می‌شود). آخر کار «ساختن PDF» را بزنید. تا آن موقع عکس‌ها خوانده نمی‌شوند."
ADDED = "عکس {number} اضافه شد."
FULL = "بیشتر از {limit} عکس در یک فایل نمی‌شود؛ این یکی اضافه نشد."
TOO_HEAVY = "حجم عکس‌ها از سقف {limit} مگابایت می‌گذرد؛ این یکی اضافه نشد."
NONE_YET = "هنوز عکسی نفرستاده‌اید."
NOT_COLLECTING = "در حال جمع کردن عکس نیستم. برای شروع:\n`/pdf start`"
CANCELLED = "لغو شد؛ عکس‌ها کنار گذاشته شدند."
DROPPED = "⚠️ عکس {number}: {reason} آن را کنار گذاشتم؛ دوباره «ساختن PDF» را بزنید."
LATE = "{number} عکس بعد از شروع ساخت رسید و در این فایل نیست."

# A file of the replied-to or captioned message; ``load()`` downloads it, ``order`` is the message's number in the chat
Attached = namedtuple("Attached", "name mime size load order", defaults=(0,))

_collecting = {}                   # (platform, chat_id) -> [time of the last change, [Attached]]
_lock = threading.Lock()


def _collection(key):
    """The pictures being collected for a chat, or ``None``. The caller holds ``_lock``."""
    entry = _collecting.get(key)
    if entry and time.monotonic() - entry[0] > IDLE_SECONDS:
        del _collecting[key]
        return None
    return entry


def claims(platform, chat_id, user_id, chat_type, caption, attached):
    """Is this picture or file for ``/pdf``: its caption is the command, or it is a picture while pictures are collected.

    Anybody else's is treated as usual.
    """
    if chat_type != "private" or not admin.is_admin(platform, user_id):
        return False
    if (caption or "").startswith("/"):
        return split_command(caption)[0] == COMMAND
    if attached is None or not _is_picture(attached.name, attached.mime):
        return False
    with _lock:
        return _collection((platform, chat_id)) is not None


def _is_picture(name, mime):
    return (mime or "").lower().startswith("image/") or (name or "").lower().endswith(IMAGE_ENDINGS)


def _stem(name, default):
    return os.path.splitext(name or "")[0].strip() or default


def _from_data(name, mime, data):
    """A file's bytes -> ``(pdf bytes, pdf name, note)``; ``pdf name`` is ``None`` when there is nothing to make."""
    if _is_picture(name, mime):
        return pdf_service.image_to_pdf(data), f"{_stem(name, 'photo')}.pdf", ""
    kind = file_service.classify(name, mime)
    if kind == file_service.KIND_TEXT:
        text, note = file_service.decode_text(data), ""
    elif kind == file_service.KIND_DOCX:
        text, note = file_service.docx_text(data), TEXT_ONLY
    else:
        return None, None, ALREADY if kind == file_service.KIND_PDF else UNSUPPORTED
    if len(text) > pdf_service.MAX_CHARS:
        note = f"{note}\n{CUT}".strip()
    return pdf_service.text_to_pdf(text), f"{_stem(name, 'file')}.pdf", note


def _from_link(url):
    got = fetch_service.fetch(url)
    host = urlsplit(url).hostname or ""
    if got.mime == "application/pdf":
        return got.data, got.filename, f"{ALREADY} ({host})"
    if not got.is_page and got.mime in fetch_service.HTML_TYPES:
        return None, None, NO_PAGE_TEXT
    data, name, note = _from_data(got.filename, got.mime, got.data)
    return data, name, f"{note}\nاز {host}".strip() if name else note


def _readable(answer):
    """A model's answer without its Markdown marks, since the PDF shows plain text. Code blocks are left as they are."""
    lines, in_code = [], False
    for line in answer.split("\n"):
        if line.lstrip().startswith("```") and line.count("```") == 1:     # the fence of a code block
            in_code = not in_code
            continue
        if not in_code:
            line = re.sub("^ {0,3}#{1,6} +", "", line)                  # a heading
            line = re.sub("^( *)[*+-] +", "\\1• ", line)                  # a list item
            line = html.unescape(re.sub("</?(?:pre|code|b)>", "", to_telegram_html(line, escape=True)))
        lines.append(line)
    return "\n".join(lines)


def _from_answer(answer):
    text = _readable(answer)
    return pdf_service.text_to_pdf(text), "answer.pdf", CUT if len(text) > pdf_service.MAX_CHARS else "آخرین جواب ربات"


def _build(text, attached):
    if attached is not None:
        if (attached.size or 0) > config.GET_MAX_BYTES:
            return None, None, f"فایل از سقف {config.GET_MAX_BYTES / (1024 * 1024):g} مگابایت بزرگ‌تر است."
        return _from_data(attached.name, attached.mime, attached.load())
    links = extract_urls(text)
    if links and len(text.split()) == 1:          # a lone link means the page; a text that mentions links is a text
        return _from_link(links[0])
    note = CUT if len(text) > pdf_service.MAX_CHARS else ""
    return pdf_service.text_to_pdf(text), "text.pdf", note


def _megabytes():
    return f"{config.GET_MAX_BYTES / (1024 * 1024):g}"


def _start(key, out):
    with _lock:
        entry = _collection(key)
        _collecting[key] = [time.monotonic(), entry[1] if entry else []]   # "start" twice keeps what is there
    out.show(STARTED.format(limit=MAX_PAGES), BUTTONS)


def _add(key, attached, out):
    """Keep one more picture (it is downloaded only when the file is made). False: nothing is being collected."""
    with _lock:
        entry = _collection(key)
        if entry is None:
            return False
        pictures = entry[1]
        if len(pictures) >= MAX_PAGES:
            answer = FULL.format(limit=MAX_PAGES)
        elif sum(picture.size or 0 for picture in pictures) + (attached.size or 0) > config.GET_MAX_BYTES:
            answer = TOO_HEAVY.format(limit=_megabytes())
        else:
            pictures.append(attached)
            entry[0] = time.monotonic()
            answer = ADDED.format(number=len(pictures))
    out.show(answer, BUTTONS)
    return True


def _cancel(key, out):
    with _lock:
        entry = _collection(key)
        _collecting.pop(key, None)
    out.say(CANCELLED if entry else NOT_COLLECTING)


def _finish(key, out):
    """Make one file of the collected pictures, in the order their messages were sent."""
    with _lock:
        entry = _collection(key)
        pictures = list(entry[1]) if entry else []
    if not pictures:
        out.say(NONE_YET if entry else NOT_COLLECTING)
        return
    if not download.busy.acquire(blocking=False):
        out.say(download.BUSY)
        return
    try:
        out.say(WORKING)
        ordered = sorted(pictures, key=lambda picture: picture.order)
        try:
            data = pdf_service.images_to_pdf(picture.load for picture in ordered)
        except pdf_service.PageError as e:
            with _lock:
                if key in _collecting:
                    _collecting[key][1].remove(ordered[e.number - 1])
            out.show(DROPPED.format(number=e.number, reason=e), BUTTONS)
            return
        except Exception as e:
            log.warning("/pdf of %d pictures failed: %s", len(ordered), type(e).__name__)
            out.show(FAILED, BUTTONS)
            return
        try:
            out.send_item(Item("document", data=data, filename="photos.pdf", mime="application/pdf",
                               caption=f"📄 {len(ordered)} عکس"))
        except Exception as e:
            log.warning("/pdf: the file was not accepted: %s", type(e).__name__)
            out.show(NOT_SENT, BUTTONS)
            return
        with _lock:
            entry = _collecting.pop(key, None)
        late = len([picture for picture in entry[1] if picture not in pictures]) if entry else 0
        if late:
            out.say(LATE.format(number=late))
    finally:
        download.busy.release()


def press(platform, chat_id, user_id, data, out):
    """A button under a collection."""
    if not admin.is_admin(platform, user_id):
        return
    action = data[len(PREFIX):]
    if action == DONE:
        _finish((platform, chat_id), out)
    elif action == CANCEL:
        _cancel((platform, chat_id), out)


def run_command(platform, chat_id, user_id, chat_type, arg, replied_text, attached, out, last_answer=""):
    """``/pdf``: ``attached`` (a file) wins over ``arg`` (typed after the command), which wins over ``replied_text``.

    With none of them it is the bot's ``last_answer`` (whole, however many messages it was sent in), like a bare ``/say``.
    """
    if not admin.is_admin(platform, user_id) or chat_type != "private":
        return
    key, word = (platform, chat_id), (arg or "").strip().lower()
    is_picture = attached is not None and _is_picture(attached.name, attached.mime)
    if word == START and (attached is None or is_picture):
        _start(key, out)
        if is_picture:
            _add(key, attached, out)
        return
    if word in (DONE, CANCEL) and attached is None:
        (_finish if word == DONE else _cancel)(key, out)
        return
    if is_picture and _add(key, attached, out):
        return
    text = (arg or "").strip() or (replied_text or "").strip()
    last = "" if text or attached is not None else (last_answer or "").strip()
    if attached is None and not text and not last:
        out.say(USAGE)
        return
    if not download.busy.acquire(blocking=False):     # one heavy job at a time, shared with /get
        out.say(download.BUSY)
        return
    try:
        out.say(WORKING)
        try:
            data, name, note = _from_answer(last) if last else _build(text, attached)
        except (fetch_service.FetchError, file_service.FileError, pdf_service.PdfError) as e:
            out.say(f"⚠️ {e}")
            return
        except Exception as e:      # the type only: the message of a network error repeats a link with a token
            log.warning("/pdf failed: %s", type(e).__name__)
            out.say(FAILED)
            return
        if name is None:
            out.say(note)
            return
        try:
            out.send_item(Item("document", data=data, filename=name, mime="application/pdf", caption=f"📄 {note}".strip()))
        except Exception as e:
            log.warning("/pdf: the file was not accepted: %s", type(e).__name__)
            out.say(NOT_SENT)
    finally:
        download.busy.release()
