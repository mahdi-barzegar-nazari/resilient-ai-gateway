"""The /say text-to-speech command: text cleaning, audio encoding, Gemini key rotation and both adapters."""
import io
import shutil
import subprocess
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

import config
from core.errors import ToolError
from services import clients, tts_service
from services.tts_service import Voice
from tests.helpers import tg_message
from tests.test_bale_handler import BaleTestCase
from tests.test_telegram_handler import TelegramTestCase

PCM = b"\x00\x01" * 2400  # 0.1 s of 24 kHz mono 16-bit audio


def wav_bytes(pcm=PCM, rate=24000):
    return tts_service.pcm_to_wav(pcm, rate)


def gemini_reply(data, mime="audio/wav"):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=data, mime_type=mime))
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


class CleanerTests(unittest.TestCase):
    def test_code_links_and_markdown_are_not_read_aloud(self):
        text = "## عنوان\n**مهم** است `x = 1` و [سایت](https://a.com/x) https://b.com/y\n```py\nprint(1)\n```\n- مورد"
        out = tts_service.speech_text(text)
        for bad in ("```", "print", "https", "**", "##", "`"):
            self.assertNotIn(bad, out)
        self.assertIn("مهم", out)
        self.assertIn("x = 1", out)
        self.assertIn("سایت", out)
        self.assertIn("(کد)", out)

    def test_emoji_are_dropped(self):
        self.assertEqual(tts_service.speech_text("سلام 🌹🙂 دنیا"), "سلام دنیا")

    def test_empty_input(self):
        self.assertEqual(tts_service.speech_text(None), "")
        self.assertEqual(tts_service.speech_text("   \n "), "")

    def test_short_text_is_untouched(self):
        self.assertEqual(tts_service.limit_text("سلام.", 100), ("سلام.", False))

    def test_long_text_is_cut_after_a_sentence_end(self):
        text = "جمله اول است. جمله دوم است. " + "x" * 200
        out, truncated = tts_service.limit_text(text, 40)
        self.assertTrue(truncated)
        self.assertEqual(out, "جمله اول است. جمله دوم است.")

    def test_long_text_without_sentence_end_is_cut_at_the_limit(self):
        out, truncated = tts_service.limit_text("a" * 500, 100)
        self.assertEqual((len(out), truncated), (100, True))


class WavTests(unittest.TestCase):
    def test_pcm_is_wrapped_into_a_readable_wav(self):
        data = tts_service.to_wav(PCM, "audio/L16;codec=pcm;rate=16000")
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))
            self.assertEqual(w.readframes(w.getnframes()), PCM)

    def test_pcm_without_a_rate_uses_24khz(self):
        with wave.open(io.BytesIO(tts_service.to_wav(PCM, "audio/L16"))) as w:
            self.assertEqual(w.getframerate(), 24000)

    def test_a_wav_passes_through(self):
        wav = wav_bytes()
        self.assertIs(tts_service.to_wav(wav, "audio/wav"), wav)

    def test_unknown_format_is_refused(self):
        with self.assertRaises(ToolError):
            tts_service.to_wav(b"ID3....", "audio/mpeg")


class SynthesizeTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(clients, "gemini_audio", mock.Mock(return_value=gemini_reply(wav_bytes())))
        self.audio = patcher.start()
        self.addCleanup(patcher.stop)

    def test_request_shape(self):
        tts_service.synthesize("سلام")
        kwargs = self.audio.call_args.kwargs
        self.assertEqual(kwargs["model"], config.MODEL_TTS)
        self.assertEqual(kwargs["contents"], [{"role": "user", "parts": [{"text": "سلام"}]}])
        self.assertEqual(kwargs["config"]["response_modalities"], ["AUDIO"])
        self.assertEqual(kwargs["config"]["speech_config"]["voice_config"]["voice"], config.TTS_VOICE)

    def test_no_gemini_key(self):
        with mock.patch.object(clients, "gemini_audio", None):
            with self.assertRaises(ToolError) as ctx:
                tts_service.make_voice("سلام")
        self.assertEqual(str(ctx.exception), tts_service.NO_KEY_TEXT)

    def test_provider_error_becomes_a_safe_message(self):
        self.audio.side_effect = RuntimeError("secret-key-123 exploded")
        with self.assertRaises(ToolError) as ctx:
            tts_service.synthesize("سلام")
        self.assertNotIn("secret", str(ctx.exception))

    def test_answer_without_audio(self):
        self.audio.return_value = SimpleNamespace(candidates=[])
        with self.assertRaises(ToolError):
            tts_service.synthesize("سلام")

    def test_text_that_cleans_to_nothing_is_refused_without_a_call(self):
        with self.assertRaises(ToolError):
            tts_service.make_voice("🙂 https://a.com")
        self.audio.assert_not_called()

    def test_make_voice_cuts_long_text_and_reports_it(self):
        with mock.patch.object(config, "TTS_MAX_CHARS", 50), mock.patch.object(tts_service, "ffmpeg_path", return_value=None):
            voice = tts_service.make_voice("یک جمله است. " * 20)
        self.assertTrue(voice.truncated)
        sent = self.audio.call_args.kwargs["contents"][0]["parts"][0]["text"]
        self.assertLessEqual(len(sent), 50)


class EncodeTests(unittest.TestCase):
    def test_without_ffmpeg_the_wav_is_sent_as_a_document(self):
        wav = wav_bytes()
        with mock.patch.object(tts_service, "ffmpeg_path", return_value=None):
            voice = tts_service.encode(wav)
        self.assertEqual((voice.kind, voice.mime, voice.filename, voice.data), ("document", "audio/wav", "say.wav", wav))

    def test_a_failing_ffmpeg_falls_back_to_the_wav(self):
        with mock.patch.object(tts_service, "ffmpeg_path", return_value="/x/ffmpeg"), \
                mock.patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom")):
            self.assertEqual(tts_service.encode(wav_bytes()).kind, "document")

    def test_output_that_is_not_ogg_is_rejected(self):
        with mock.patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b"junk", stderr=b"")):
            self.assertIsNone(tts_service.to_ogg_opus(b"x", "/x/ffmpeg"))

    def test_a_missing_or_hanging_binary_is_survived(self):
        for error in (OSError("no such file"), subprocess.TimeoutExpired("ffmpeg", 30)):
            with self.subTest(error=type(error).__name__), mock.patch.object(subprocess, "run", side_effect=error):
                self.assertIsNone(tts_service.to_ogg_opus(b"x", "/x/ffmpeg"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_real_ffmpeg_makes_an_ogg_opus_voice(self):
        wav = tts_service.pcm_to_wav(b"\x10\x20" * 24000)
        voice = tts_service.encode(wav)
        if voice.kind != "voice":
            self.skipTest("this ffmpeg has no libopus")
        self.assertTrue(voice.data.startswith(b"OggS"))
        self.assertLess(len(voice.data), len(wav))
        self.assertEqual((voice.mime, voice.filename), ("audio/ogg", "say.ogg"))


class GeminiAudioRotationTests(unittest.TestCase):
    def make(self, replies):
        calls = []

        def make_client(key, timeout_ms):
            def generate_content(**kwargs):
                calls.append(key)
                result = replies[key]
                if isinstance(result, Exception):
                    raise result
                return result
            return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        return make_client, calls

    def test_single_key_is_a_plain_call(self):
        make_client, calls = self.make({"k1": gemini_reply(b"abc")})
        audio = clients.build_gemini_audio(["k1"], 1000, make=make_client)
        self.assertEqual(clients._gemini_audio_bytes(audio(model="m")), (b"abc", "audio/wav"))
        self.assertEqual(calls, ["k1"])

    def test_an_answer_with_audio_is_not_an_empty_answer(self):
        # The text facade would treat this audio-only answer (no .text) as empty and burn every key.
        make_client, calls = self.make({"k1": gemini_reply(b"abc"), "k2": gemini_reply(b"zzz")})
        audio = clients.build_gemini_audio(["k1", "k2"], 1000, pool=clients.KeyPool("t", lambda: ["k1", "k2"]), make=make_client)
        audio(model="m")
        self.assertEqual(len(calls), 1)

    def test_an_answer_without_audio_moves_to_the_next_key(self):
        make_client, calls = self.make({"k1": SimpleNamespace(candidates=[]), "k2": gemini_reply(b"zzz")})
        audio = clients.build_gemini_audio(["k1", "k2"], 1000, pool=clients.KeyPool("t", lambda: ["k1", "k2"]), make=make_client)
        self.assertEqual(clients._gemini_audio_bytes(audio(model="m"))[0], b"zzz")
        self.assertEqual(calls, ["k1", "k2"])


VOICE = Voice(b"OggS-data", "audio/ogg", "say.ogg", "voice", False)
FILE = Voice(b"RIFF-data", "audio/wav", "say.wav", "document", False)


class AudioClientEndpointTests(unittest.TestCase):
    """Real failure on Render: the default ``/v1`` endpoint answered 400 'Unknown name "speechConfig"'. Speech needs ``v1beta``."""

    def options(self, make):
        """What ``make`` hands to ``HttpOptions``; the SDK is patched, so this holds with the real library and with the stub."""
        with mock.patch.object(clients.genai, "Client"), mock.patch.object(clients.types, "HttpOptions") as options:
            make("key", 5000)
        return options.call_args.kwargs

    def test_the_audio_client_asks_for_the_beta_api(self):
        self.assertEqual(self.options(clients._make_gemini_audio), {"timeout": 5000, "api_version": "v1beta"})

    def test_the_audio_builder_uses_it_by_default(self):
        self.assertIs(clients.build_gemini_audio.__defaults__[-1], clients._make_gemini_audio)

    def test_the_text_client_is_left_alone(self):
        self.assertEqual(self.options(clients._make_gemini), {"timeout": 5000})


class TelegramSayTests(TelegramTestCase):
    def say(self, text="/say سلام", voice=VOICE):
        with mock.patch.object(tts_service, "make_voice", return_value=voice) as make:
            self.app.on_say(tg_message(text=text))
        return make

    def test_text_is_sent_as_a_voice_message(self):
        make = self.say()
        make.assert_called_once_with("سلام")
        self.assertEqual(len(self.rec.of("send_voice")), 1)
        _, args, kwargs = self.rec.of("send_voice")[0]
        self.assertEqual(args[0], 1)
        self.assertEqual(args[1].read(), b"OggS-data")
        self.assertEqual(args[1].name, "say.ogg")
        self.assertEqual(kwargs["reply_to_message_id"], 7)
        self.assertEqual(self.rec.of("send_document"), [])
        self.assertIn("record_voice", [c[1][1] for c in self.rec.of("send_chat_action")])

    def test_a_wav_goes_out_as_a_document(self):
        self.say(voice=FILE)
        self.assertEqual(self.rec.of("send_voice"), [])
        self.assertEqual(self.rec.of("send_document")[0][1][1].name, "say.wav")

    def test_refused_voice_falls_back_to_a_document(self):
        from tests.helpers import make_api_error
        with mock.patch.object(self.app.bot, "send_voice", side_effect=make_api_error("VOICE_MESSAGES_FORBIDDEN")):
            self.say()
        self.assertEqual(len(self.rec.of("send_document")), 1)

    def test_bare_say_reads_the_last_answer(self):
        self.session().last_answer = "پاسخ قبلی"
        make = self.say("/say")
        make.assert_called_once_with("پاسخ قبلی")

    def test_bare_say_without_an_answer_shows_usage_and_costs_no_slot(self):
        with mock.patch.object(tts_service, "make_voice") as make, mock.patch.object(self.app, "_within_limit") as limit:
            self.app.on_say(tg_message(text="/say"))
        make.assert_not_called()
        limit.assert_not_called()
        self.assertEqual(len(self.replies()), 1)

    def test_tool_errors_are_shown_to_the_user(self):
        with mock.patch.object(tts_service, "make_voice", side_effect=ToolError("کلید نیست")):
            self.app.on_say(tg_message(text="/say سلام"))
        self.assertEqual(self.rec.of("send_voice"), [])
        self.assertTrue(any("کلید نیست" in t for t in self.replies()))

    def test_truncation_is_announced(self):
        self.say(voice=VOICE._replace(truncated=True))
        self.assertTrue(any("ابتدای" in t for t in self.replies()))

    def test_it_counts_against_the_rate_limit(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1), mock.patch.object(config, "RATE_LIMIT_WINDOW_SECONDS", 60.0):
            self.say()
            self.say()
        self.assertEqual(len(self.rec.of("send_voice")), 1)

    def test_it_is_registered(self):
        handlers = getattr(self.app.bot, "message_handlers", None)
        if not handlers or not isinstance(handlers[0], dict):
            self.skipTest("this telebot version exposes handlers differently")
        self.assertTrue(any("say" in (h.get("filters") or {}).get("commands", []) for h in handlers))


class BaleSayTests(BaleTestCase):
    def say(self, text="/say سلام", voice=VOICE, post=None):
        post = post or mock.Mock(return_value=SimpleNamespace(raise_for_status=lambda: None))
        with mock.patch.object(tts_service, "make_voice", return_value=voice) as make, \
                mock.patch("bot.bale_handler.requests.post", post):
            handled = self.app.handle_tools(60, text, 60)
        return handled, make, post

    def test_voice_is_uploaded_with_send_voice(self):
        handled, make, post = self.say()
        self.assertTrue(handled)
        make.assert_called_once_with("سلام")
        url = post.call_args.args[0]
        self.assertTrue(url.endswith("/sendVoice"))
        self.assertEqual(post.call_args.kwargs["data"], {"chat_id": 60})
        self.assertEqual(post.call_args.kwargs["files"]["voice"], ("say.ogg", b"OggS-data", "audio/ogg"))
        self.assertEqual(self.sent, [])

    def test_a_wav_is_uploaded_as_a_document(self):
        _, _, post = self.say(voice=FILE)
        self.assertTrue(post.call_args.args[0].endswith("/sendDocument"))
        self.assertIn("document", post.call_args.kwargs["files"])

    def test_bare_say_reads_the_last_answer_or_shows_usage(self):
        self.session().last_answer = "پاسخ"
        _, make, _ = self.say("/say")
        make.assert_called_once_with("پاسخ")
        self.session().last_answer = ""
        handled, make, _ = self.say("/say")
        self.assertTrue(handled)
        make.assert_not_called()
        self.assertEqual(len(self.sent), 1)

    def test_upload_failure_is_reported(self):
        self.say(post=mock.Mock(side_effect=OSError("down")))
        self.assertEqual(len(self.sent), 1)

    def test_tool_error_is_shown(self):
        with mock.patch.object(tts_service, "make_voice", side_effect=ToolError("نشد")):
            self.app.handle_tools(60, "/say x", 60)
        self.assertEqual(self.texts(), ["نشد"])

    def test_rate_limit_drops_the_request(self):
        with mock.patch.object(config, "RATE_LIMIT_MAX", 1), mock.patch.object(config, "RATE_LIMIT_WINDOW_SECONDS", 60.0):
            self.say()
            _, make, _ = self.say()
        make.assert_not_called()
