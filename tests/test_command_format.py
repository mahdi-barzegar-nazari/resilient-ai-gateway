"""Commands inside Persian text: alone on their own line, copyable on Telegram, plain on Bale."""
import ast
import pathlib
import re
import unittest

from bot import bale_handler, messages, telegram_handler
from core import admin, reminders
from core.session import Session
from services import reminder_time, tools
from services.knowledge_service import tool_arxiv, tool_wiki
from core.errors import ToolError
from utils.formatters import strip_code_spans, to_telegram_html

# "Persian word, colon, command on the same line": the pattern that scrambles right-to-left text.
SAME_LINE = re.compile(r"[؀-ۿ]\s*[:：]\s*`?/[a-z]")


class CommandFormatTests(unittest.TestCase):
    def texts(self):
        out = list(admin.COMMAND_LIST) + list(admin.USAGE.values())
        out += [admin.GENERIC_FAILURE, admin.UNKNOWN_COMMAND, reminders.NO_REMINDERS, reminders.DEL_USAGE, reminder_time.USAGE]
        for call in (lambda: tools.run_tool("tr", "", "m"), lambda: tools.run_tool("debug", "", "m"),
                     lambda: tool_wiki(""), lambda: tool_arxiv("")):
            try:
                out.append(call())
            except ToolError as e:
                out.append(str(e))
        return out

    def test_no_command_follows_a_persian_colon_on_the_same_line(self):
        for text in self.texts():
            for line in text.splitlines():
                self.assertIsNone(SAME_LINE.search(line), line)

    def test_every_backtick_belongs_to_a_balanced_pair_on_a_line(self):
        for text in self.texts():
            for line in text.splitlines():
                self.assertEqual(line.count("`") % 2, 0, line)

    def test_telegram_turns_the_marks_into_a_copyable_code_span_and_escapes_the_angle_brackets(self):
        html = to_telegram_html(admin.USAGE["user"], escape=True)
        self.assertIn("<code>/admin user &lt;tg|bale&gt; &lt;id&gt;</code>", html)
        self.assertIn("طرز استفاده:\n<code>", html)

    def test_bale_gets_the_same_line_without_backticks(self):
        self.assertEqual(strip_code_spans(admin.USAGE["stats"]), "طرز استفاده:\n/admin stats")
        self.assertEqual(strip_code_spans("بدون علامت ``` یا `"), "بدون علامت ``` یا `")


# Any Persian line that also holds a command (a "/word" that is not part of a URL or path).
INLINE_COMMAND = re.compile(r"(?<![\w/<.:\-])/[a-z][a-z_]*")
PERSIAN = re.compile(r"[\u0600-\u06FF]")
# A line that is only one command (with its Persian placeholder), bare, in backticks or in a code span: that is the goal.
COMMAND_ONLY = re.compile(r"^\s*(?:`|<code>)?/[^`<]*(?:`|</code>)?\s*$")


def mixes_persian_and_command(line):
    return bool(PERSIAN.search(line) and INLINE_COMMAND.search(line) and not COMMAND_ONLY.match(line))
ROOT = pathlib.Path(__file__).resolve().parent.parent


def _docstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


class WholeProjectTests(unittest.TestCase):
    def test_no_user_facing_string_mixes_persian_and_a_command_on_one_line(self):
        found = []
        for folder in ("bot", "core", "services", "utils"):
            for path in sorted((ROOT / folder).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                skip = _docstring_ids(tree)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                        found += [f"{path.name}:{node.lineno}: {line.strip()}" for line in node.value.splitlines()
                                  if mixes_persian_and_command(line)]
        self.assertEqual(found, [])

    def test_the_assembled_help_and_welcome_texts_keep_commands_on_their_own_line(self):
        texts = [messages.TG_HELP_TEXT, telegram_handler.welcome_text(Session()), bale_handler.welcome_text(Session())]
        for text in texts:
            for line in text.splitlines():
                self.assertFalse(mixes_persian_and_command(line), line)

    def test_telegram_commands_are_copyable_and_bale_ones_are_plain(self):
        self.assertIn("• فوق‌سریع Qwen:\n<code>/fast</code>", messages.TG_HELP_TEXT)
        self.assertIn("<code>/remind فردا 9:00 متن</code>", messages.TG_HELP_TEXT)
        self.assertIn("<code>/menu</code>", telegram_handler.welcome_text(Session()))
        self.assertIn("• فوق‌سریع Qwen:\n/fast", bale_handler.welcome_text(Session()))
        self.assertNotIn("<code>", bale_handler.welcome_text(Session()))
        self.assertIn("• منوی اصلی با دکمه‌های مدل، تنظیمات، ابزارها و یادآورها:\n/menu", bale_handler.welcome_text(Session()))
        self.assertNotIn("<code>", bale_handler.messages.BALE_HELP_TEXT)
        self.assertIn("/menu", messages.TG_HELP_TEXT)


if __name__ == "__main__":
    unittest.main()
