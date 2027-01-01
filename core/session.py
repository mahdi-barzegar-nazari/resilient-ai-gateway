"""Per-chat session state shared by every platform adapter.

A session is addressed by ``(platform, chat_id)``: the same numeric chat id on Telegram
and on Bale never collides. State lives in memory only, so it is reset on restart.
"""
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional

import config

PLATFORM_TELEGRAM = "tg"
PLATFORM_BALE = "bale"

PENDING_TTL_SECONDS = 300   # how long the bot waits for the text a menu button asked for

SETTING_ACTIONS = (
    "fast", "smart", "gemini",
    "memory_on", "memory_off",
    "exam_on", "exam_off",
    "long_on", "long_off",
    "tag_on", "tag_off",
    "voice_on", "voice_off",
)


@dataclass
class Session:
    model: str = field(default_factory=lambda: config.MODEL_FAST)
    memory_on: bool = False          # privacy-first default: memory is OFF until /memory_on
    exam_mode: bool = False
    long_mode: bool = False
    last_answer: str = ""            # the last chat answer (text only), read aloud by a bare /say; never stored with the memory
    show_model: bool = False         # /tag_on: end every chat answer with a fixed line naming the model that wrote it
    voice_replies: bool = False      # /voice_on: every chat answer is also sent as a voice message (Gemini TTS)
    history: List[dict] = field(default_factory=list)
    quiz: Optional[dict] = None          # the question currently waiting for an answer
    quiz_stats: Optional[dict] = None    # score, topic, recent questions
    bridge_on: bool = False              # bridge mode: what this chat sends goes to the linked chat of the other platform, not to the AI
    pending_tool: str = ""               # a menu button was pressed: the next plain text is that tool's input (Telegram menu)
    pending_until: float = 0.0           # time.monotonic() deadline of ``pending_tool``
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def apply_action(self, action):
        """Apply one of SETTING_ACTIONS. Returns False for an unknown action."""
        if action == "fast":
            self.model = config.MODEL_FAST
        elif action == "smart":
            self.model = config.MODEL_SMART
        elif action == "gemini":
            self.model = config.MODEL_GEMINI
        elif action == "memory_on":
            self.memory_on = True
        elif action == "memory_off":
            self.memory_on = False
            self.history = []
        elif action == "exam_on":
            self.exam_mode = True
        elif action == "exam_off":
            self.exam_mode = False
        elif action == "long_on":
            self.long_mode = True
        elif action == "long_off":
            self.long_mode = False
        elif action == "tag_on":
            self.show_model = True
        elif action == "tag_off":
            self.show_model = False
        elif action == "voice_on":
            self.voice_replies = True
        elif action == "voice_off":
            self.voice_replies = False
        else:
            return False
        return True

    def set_pending(self, tool):
        """Make the next plain-text message the input of ``tool``; it expires after PENDING_TTL_SECONDS."""
        self.pending_tool = tool
        self.pending_until = time.monotonic() + PENDING_TTL_SECONDS

    def take_pending(self):
        """The tool waiting for input, or "" when none (or it expired). Either way the waiting state is cleared."""
        tool = self.pending_tool if time.monotonic() <= self.pending_until else ""
        self.clear_pending()
        return tool

    def clear_pending(self):
        self.pending_tool = ""
        self.pending_until = 0.0

    def remember(self, user_text, answer):
        """Append one exchange and keep only the most recent messages."""
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": answer})
        if len(self.history) > config.MAX_HISTORY_MESSAGES:
            self.history = self.history[-config.MAX_HISTORY_MESSAGES:]

    def clear_history(self):
        self.history = []
        self.last_answer = ""


class SessionStore:
    """Thread-safe lazy registry of sessions."""

    def __init__(self):
        self._sessions = {}
        self._lock = threading.Lock()

    def get(self, platform, chat_id):
        key = (platform, chat_id)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                session = self._sessions[key] = Session()
            return session

    def peek(self, platform, chat_id):
        """The session of a chat if it exists; unlike ``get`` it never creates one (admin panel)."""
        with self._lock:
            return self._sessions.get((platform, chat_id))


sessions = SessionStore()
