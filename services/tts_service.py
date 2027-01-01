"""Text to speech for ``/say``: Gemini TTS makes the audio, ffmpeg (when present) makes it small.

The flow is ``make_voice(text)``: clean the text for a listener, cut it at ``TTS_MAX_CHARS`` on a sentence end, ask Gemini for
speech, make sure the bytes are a WAV file and, if an ffmpeg binary can be found, compress them to OGG/Opus so that Telegram and
Bale show a voice message. Without ffmpeg the WAV itself is returned and the adapters send it as a file: bigger (about 3 MB per
minute) but it always works. Every failure becomes a ``ToolError`` with a user-safe message.
"""
import io
import logging
import re
import shutil
import subprocess
import wave
from collections import namedtuple

import config
from core.errors import ToolError
from services import clients
from utils import limits

log = logging.getLogger(__name__)

# data: the file's bytes; kind: "voice" (play as a voice message) or "document" (send as a file); truncated: text was cut.
Voice = namedtuple("Voice", "data mime filename kind truncated")

DEFAULT_RATE = 24000          # Gemini TTS: 24 kHz, mono, 16-bit
FFMPEG_TIMEOUT_SECONDS = 30
OPUS_BITRATE = "32k"
NO_KEY_TEXT = "ساخت صدا به GEMINI_API_KEY نیاز دارد."
NO_TEXT_TEXT = "متنی برای خواندن نیست. بعد از دستور، متن را بنویسید:\n`/say متن`\nیا بعد از یک پاسخ فقط این را بفرستید:\n/say"

_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_MD_LINE_PREFIX = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s+|[-*•]\s+|\d+[.)]\s+)")
_MD_MARKS = re.compile(r"[*_~|#]+")
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF️‍]"
)
_SENTENCE_END = re.compile(r"[.!?؟؛।\n]")


def speech_text(text):
    """Text as a listener should hear it: no code, links, markdown marks or emoji."""
    text = _CODE_BLOCK.sub(" (کد) ", text or "")
    text = _INLINE_CODE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _MD_LINE_PREFIX.sub("", text)
    text = _MD_MARKS.sub(" ", text)
    text = _EMOJI.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def limit_text(text, max_chars=None):
    """``(text, truncated)``: at most ``max_chars`` characters, cut after the last sentence end that fits (or hard at the limit)."""
    if max_chars is None and limits.unlimited():
        return text, False   # an admin hears the whole text
    max_chars = max_chars or config.TTS_MAX_CHARS
    if len(text) <= max_chars:
        return text, False
    head = text[:max_chars]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    cut = ends[-1] if ends and ends[-1] >= max_chars // 2 else max_chars
    return head[:cut].strip(), True


def pcm_to_wav(pcm, rate=DEFAULT_RATE):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


def to_wav(data, mime):
    """Gemini answers with a complete WAV file; older models send headerless 16-bit PCM (``audio/L16;rate=24000``)."""
    if data[:4] == b"RIFF":
        return data
    mime = (mime or "").lower()
    if mime.startswith(("audio/l16", "audio/pcm")):
        rate = re.search(r"rate=(\d+)", mime)
        return pcm_to_wav(data, int(rate.group(1)) if rate else DEFAULT_RATE)
    raise ToolError("قالب صدای دریافتی پشتیبانی نمی‌شود.")


def synthesize(text):
    """WAV bytes of ``text`` spoken by Gemini. Raises ``ToolError`` with a user-safe message on any failure."""
    if not clients.gemini_audio:
        raise ToolError(NO_KEY_TEXT)
    try:
        resp = clients.gemini_audio(
            model=config.MODEL_TTS,
            contents=[{"role": "user", "parts": [{"text": text}]}],
            config={"response_modalities": ["AUDIO"], "speech_config": {"voice_config": {"voice": config.TTS_VOICE}}},
        )
    except Exception as e:
        log.warning("Gemini TTS failed: %s", e)
        raise ToolError("ساخت صدا با خطا روبه‌رو شد؛ کمی بعد دوباره امتحان کنید.")
    found = clients._gemini_audio_bytes(resp)
    if not found:
        raise ToolError("Gemini صدایی برنگرداند؛ دوباره امتحان کنید.")
    return to_wav(*found)


def ffmpeg_path():
    """An ffmpeg binary: the one on PATH, else the one bundled with the optional ``imageio-ffmpeg`` package, else ``None``."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def to_ogg_opus(wav, ffmpeg):
    """WAV -> OGG/Opus bytes through ffmpeg, or ``None`` when anything goes wrong (the caller then keeps the WAV)."""
    try:
        done = subprocess.run(
            [ffmpeg, "-v", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", OPUS_BITRATE, "-application", "voip", "-f", "ogg", "pipe:1"],
            input=wav, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("ffmpeg failed: %s", e)
        return None
    if done.returncode != 0 or not done.stdout.startswith(b"OggS"):
        log.warning("ffmpeg returned %s: %s", done.returncode, done.stderr[:200])
        return None
    return done.stdout


def encode(wav, truncated=False):
    """The best file the machine can make from ``wav``: OGG/Opus voice message, or the WAV as a document."""
    ffmpeg = ffmpeg_path()
    ogg = to_ogg_opus(wav, ffmpeg) if ffmpeg else None
    if ogg:
        return Voice(ogg, "audio/ogg", "say.ogg", "voice", truncated)
    return Voice(wav, "audio/wav", "say.wav", "document", truncated)


def make_voice(text):
    """Everything ``/say`` needs: the spoken file for ``text``. Raises ``ToolError`` with a user-safe message."""
    if not clients.gemini_audio:
        raise ToolError(NO_KEY_TEXT)
    cleaned = speech_text(text)
    if not cleaned:
        raise ToolError(NO_TEXT_TEXT)
    cleaned, truncated = limit_text(cleaned)
    return encode(synthesize(cleaned), truncated)


def reply_voice(session, reply):
    """The voice for the answer ``run_chat`` just produced when ``/voice_on`` is set, else ``None``. Never raises.

    The text answer has already been sent, so a failure here (no key, quota, ffmpeg) only gets logged. Only a real answer is
    spoken: ``run_chat`` stores it as ``session.last_answer``, and an error text or a quota notice does not start with it.
    Exam mode answers (a bare letter line) are not read.
    """
    if not session.voice_replies or session.exam_mode or not clients.gemini_audio:
        return None
    answer = session.last_answer
    if not answer or not reply.startswith(answer):
        return None
    try:
        return make_voice(answer)
    except ToolError as e:
        log.info("Voice reply skipped: %s", e)
    except Exception as e:
        log.warning("Voice reply failed: %s", e)
    return None
