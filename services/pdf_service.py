"""Make a PDF for ``/pdf``: of a text (Persian, English or both) or of pictures. Everything stays in memory.

The font is DejaVu Sans, shipped in ``assets/fonts`` (license beside it). Joining and right-to-left order of Persian are done
in ``utils/rtl.py``. A character the font does not have (an emoji, Chinese) is left out or drawn as a box.
"""
import io
import os
import re
import unicodedata
from bisect import bisect_right
from itertools import accumulate

from PIL import Image, ImageOps
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from utils import rtl

FONT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts", "DejaVuSans.ttf")
FONT = "PdfSans"
FONT_SIZE, LEADING = 12, 20
MARGIN, IMAGE_MARGIN = 50, 20          # points
MAX_CHARS = 200_000                    # of one text
MAX_PIXELS = 25_000_000                # of one picture, as it is held in memory
MAX_SIDE = 2500                        # pixels kept: about 300 dpi on A4
BOX = "□"
_BELOW = "\u064d\u0650\u0655\u0656"      # Arabic marks that sit under their letter
_MARK_CENTER, _MARK_STEP = 0.25, 0.22     # of the font size: where DejaVu draws a mark, and how far a second one is raised
_TALL = "\u0627\u0644\u0643\u06a9\u06af\u0637\u0638"    # alef, lam, kaf, gaf, tah, zah: a mark over them goes higher
_TALL_RAISE = 0.18
_MARK_RUN = re.compile("([\u0300-\u036f\u064b-\u065f\u0670]{4})[\u0300-\u036f\u064b-\u065f\u0670]+")

EMPTY = "متنی برای ساختن PDF پیدا نشد."
BAD_IMAGE = "این عکس باز نشد."
BIG_IMAGE = "ابعاد این عکس بیش از حد بزرگ است."


class PdfError(Exception):
    """The PDF could not be made; the message is Persian and safe to show."""


def _glyphs():
    """The characters the font can draw (the font is loaded at the first use)."""
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(FONT, FONT_PATH))
    return pdfmetrics.getFont(FONT).face.charToGlyph


def _drawable(line, glyphs):
    out = []
    for char in line:
        category = unicodedata.category(char)
        if ord(char) in glyphs or char.isspace() or category == "Cf":   # Cf: ZWNJ and friends, used up by utils/rtl
            out.append(char)
        elif category not in ("So", "Sk", "Cs", "Cn", "Co", "Mn", "Me", "Cc"):   # an emoji just disappears
            out.append(BOX)
    return "".join(out)


def _wrap(text, width):
    """``(start, end)`` of each line of a shaped paragraph: cut at spaces, inside a word only when it alone is too long."""
    sizes = [0 if char in "\u200e\u200f\u061c" else pdfmetrics.stringWidth(char, FONT, FONT_SIZE) for char in text]
    ends = list(accumulate(sizes, initial=0))
    start = 0
    while start < len(text):
        fit = bisect_right(ends, ends[start] + width) - 1          # the most characters that fit
        if fit >= len(text):
            yield start, len(text)
            return
        cut = max(text.rfind(" ", start, fit + 1), -1) + 1
        if cut <= start or not text[start:cut].strip():
            cut = max(fit, start + 1)
        yield start, cut
        start = cut
        while start < len(text) and text[start] == " ":
            start += 1


def _is_mark(char):
    return "\u064b" <= char <= "\u065f" or char == "\u0670"


def _width(text):
    return pdfmetrics.stringWidth(text, FONT, FONT_SIZE)


def _draw(pdf, x, y, line):
    """One line in visual order, each Arabic mark centred over (or under) the letter before it.

    The library places no marks itself, and DejaVu's have no width: left in the text they would sit beside their letters.
    """
    letters = "".join(char for char in line if not _is_mark(char))
    pdf.drawString(x, y, letters)
    seen, above = 0, 0
    for char in line:
        if not _is_mark(char):
            seen, above = seen + 1, 0
            continue
        if not seen:
            continue
        center = x + _width(letters[:seen - 1]) + _width(letters[seen - 1]) / 2
        raised = 0
        if char not in _BELOW:
            tall = unicodedata.normalize("NFKD", letters[seen - 1])[0] in _TALL
            raised, above = (above * _MARK_STEP + tall * _TALL_RAISE) * FONT_SIZE, above + 1
        pdf.drawString(center - _MARK_CENTER * FONT_SIZE, y + raised, char)


def text_to_pdf(text):
    """``text`` on A4 pages: each paragraph in its own direction, long lines wrapped. Raises ``PdfError``."""
    text = _MARK_RUN.sub(r"\1", (text or "")[:MAX_CHARS])     # endless piled marks make normalizing quadratic
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    glyphs = _glyphs()
    paragraphs = [_drawable(line.expandtabs(4), glyphs).rstrip() for line in re.split("[\n\f\v\u2028\u2029]", text)]
    if not any(line.strip() for line in paragraphs):
        raise PdfError(EMPTY)
    buffer = io.BytesIO()
    page_width, page_height = A4
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setFont(FONT, FONT_SIZE)
    top = page_height - MARGIN - FONT_SIZE
    y, base = top, rtl.paragraph_level(text)
    for paragraph in paragraphs:
        if not paragraph:
            y -= LEADING * 0.6
            continue
        shaped, levels, base = rtl.prepare(paragraph, base, lambda char: ord(char) in glyphs)
        for start, end in _wrap(shaped, page_width - 2 * MARGIN):
            if y < MARGIN:
                pdf.showPage()
                pdf.setFont(FONT, FONT_SIZE)
                y = top
            line = rtl.visual(shaped, levels, base, start, end)
            line = line.lstrip(" ") if base else line.rstrip(" ")
            _draw(pdf, page_width - MARGIN - _width(line) if base else MARGIN, y, line)
            y -= LEADING
    pdf.save()
    return buffer.getvalue()


def _load(data):
    """The picture, upright, on white, not larger than ``MAX_SIDE``."""
    try:
        picture = Image.open(io.BytesIO(data))
        picture.draft("RGB", (MAX_SIDE, MAX_SIDE))     # a large JPEG is read already scaled down
        if picture.width * picture.height > MAX_PIXELS:
            raise PdfError(BIG_IMAGE)
        picture = ImageOps.exif_transpose(picture)     # phones store "which way is up" beside the pixels
        picture.thumbnail((MAX_SIDE, MAX_SIDE))
        if picture.mode in ("RGBA", "LA", "PA", "P"):
            picture = picture.convert("RGBA")
            white = Image.new("RGBA", picture.size, "white")
            picture = Image.alpha_composite(white, picture)
        return picture.convert("RGB")
    except Image.DecompressionBombError:
        raise PdfError(BIG_IMAGE) from None
    except (OSError, ValueError, SyntaxError):
        raise PdfError(BAD_IMAGE) from None


class _Jpeg(ImageReader):
    """A JPEG that goes into the file as it is, without being unpacked.

    The library copies a JPEG's own bytes, but first unpacks all its pixels only to give the picture a name; it keeps them
    until the file is saved (some 15 MB a photo). The compressed bytes name it just as well.
    """

    def getRGBData(self):
        self._dataA = None              # no transparency layer (the library asks for it right after)
        return self.fp.getvalue()


class PageError(PdfError):
    """One picture of several could not be used; ``number`` is its place, from 1."""

    def __init__(self, message, number):
        super().__init__(message)
        self.number = number


def images_to_pdf(sources):
    """One A4 page for each picture, turned the way the picture lies.

    ``sources`` are callables returning a picture's bytes, called one by one so that only one is decoded at a time.
    """
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    for number, source in enumerate(sources, 1):
        try:
            picture = _load(source())
        except PdfError as e:
            raise PageError(str(e), number) from None
        jpeg = io.BytesIO()
        picture.save(jpeg, "JPEG", quality=90)
        jpeg.seek(0)
        page = landscape(A4) if picture.width > picture.height else A4
        scale = min((page[0] - 2 * IMAGE_MARGIN) / picture.width, (page[1] - 2 * IMAGE_MARGIN) / picture.height)
        width, height = picture.width * scale, picture.height * scale
        pdf.setPageSize(page)
        pdf.drawImage(_Jpeg(jpeg), (page[0] - width) / 2, (page[1] - height) / 2, width, height)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def image_to_pdf(data):
    """One picture on one page. Raises ``PdfError``."""
    return images_to_pdf([lambda: data])
