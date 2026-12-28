"""Two-level inline menu of the Telegram adapter: page texts and keyboards only (no network, no decisions).

Callback data (Telegram allows 64 bytes):
  ``m:<page>``     open a page (main, model, set, tools, rem); ``m:help``, ``m:clear`` and ``m:cancel`` are actions
  ``cmd:<action>`` one of ``core.session.SETTING_ACTIONS`` (model and toggle buttons)
  ``t:<tool>``     a tool button: it either asks for the text it needs or runs at once (``quiz``, ``say_last``, ``reminders``)
"""
import config
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

PAGE_MAIN, PAGE_MODEL, PAGE_SETTINGS, PAGE_TOOLS, PAGE_REMINDERS = "main", "model", "set", "tools", "rem"
PAGES = (PAGE_MAIN, PAGE_MODEL, PAGE_SETTINGS, PAGE_TOOLS, PAGE_REMINDERS)

MENU_PREFIX, ACTION_PREFIX, TOOL_PREFIX = "m:", "cmd:", "t:"

# A tool button that needs text: the bot asks for it and the next plain message is handled as that tool's input.
# The text is sent through the same code as the typed command; backticks become copyable code spans.
PROMPTS = {
    "tr": "🌐 متنی را که می‌خواهید ترجمه شود بفرستید.\nبرای زبان دلخواه، اول متن کد زبان را بنویسید، مثلاً:\n`de سلام دنیا`",
    "web": "🔎 عبارت یا سؤالی را که باید در وب جستجو شود بفرستید.",
    "wiki": "📖 موضوع را بفرستید (فارسی یا انگلیسی).",
    "arxiv": "📚 عبارت جستجو یا شناسه‌ی مقاله را بفرستید.",
    "arxiv_full": "📚 شناسه‌ی مقاله را بفرستید، مثلاً:\n`2401.01234`",
    "read": "🔗 لینک صفحه‌ی وب را بفرستید.",
    "debug": "🐞 متن خطا یا کد معیوب را بفرستید.",
    "say": "🔊 متنی را که باید با صدا خوانده شود بفرستید.",
    "remind": "⏰ زمان و متن یادآور را بنویسید، مثلاً:\n`30m قرص`\nیا:\n`فردا 9:00 جلسه`\nیا تکراری:\n`هر روز 8:00 ورزش`",
    "remind_del": "🗑 شماره‌ی یادآور را بفرستید (یا all برای حذف همه).",
}
# Tool buttons that run at once, without asking for text
INSTANT_TOOLS = ("quiz", "say_last", "reminders")

CANCEL_TEXT = "لغو شد."
NO_LAST_ANSWER = "هنوز پاسخی برای خواندن نیست."
HISTORY_CLEARED_TOAST = "🧹 سابقه پاک شد"


def action_page(action):
    """The page that shows the button of a ``cmd:`` action (so it can be refreshed after the press)."""
    return PAGE_MODEL if action in ("fast", "smart", "gemini") else PAGE_SETTINGS


def _button(label, data):
    return InlineKeyboardButton(label, callback_data=data)


def _mark(active, label):
    return ("✅ " if active else "⚪️ ") + label


def _back():
    return _button("🔙 بازگشت", MENU_PREFIX + PAGE_MAIN)


def main_keyboard():
    kb = InlineKeyboardMarkup()
    kb.row(_button("🤖 مدل", MENU_PREFIX + PAGE_MODEL), _button("⚙️ تنظیمات", MENU_PREFIX + PAGE_SETTINGS))
    kb.row(_button("🛠 ابزارها", MENU_PREFIX + PAGE_TOOLS), _button("⏰ یادآورها", MENU_PREFIX + PAGE_REMINDERS))
    kb.row(_button("❓ راهنما", MENU_PREFIX + "help"))
    return kb


def model_keyboard(session):
    kb = InlineKeyboardMarkup()
    for label, action, model in (
        ("⚡️ سریع (Qwen)", "fast", config.MODEL_FAST),
        ("🧠 هوشمند (120B)", "smart", config.MODEL_SMART),
        ("🌐 Gemini (وب زنده)", "gemini", config.MODEL_GEMINI),
    ):
        kb.row(_button(_mark(session.model == model, label), ACTION_PREFIX + action))
    kb.row(_back())
    return kb


def settings_keyboard(session):
    """One button per setting: its mark shows the state and pressing it switches to the other one."""
    kb = InlineKeyboardMarkup()
    for label, on, name in (
        ("💾 حافظه", session.memory_on, "memory"),
        ("🎯 حالت آزمون", session.exam_mode, "exam"),
        ("📜 خروجی بلند", session.long_mode, "long"),
        ("🏷 برچسب مدل", session.show_model, "tag"),
        ("🔊 پاسخ صوتی", session.voice_replies, "voice"),
    ):
        kb.row(_button(_mark(on, label), ACTION_PREFIX + name + ("_off" if on else "_on")))
    kb.row(_button("🧹 پاک کردن سابقه‌ی گفتگو", MENU_PREFIX + "clear"))
    kb.row(_back())
    return kb


def tools_keyboard():
    kb = InlineKeyboardMarkup()
    for pair in (
        (("🌐 ترجمه", "tr"), ("🔎 جستجوی وب", "web")),
        (("📖 ویکی‌پدیا", "wiki"), ("📚 مقاله arXiv", "arxiv")),
        (("🔗 متن صفحه‌ی وب", "read"), ("🐞 رفع باگ", "debug")),
        (("🔊 خواندن متن", "say"), ("🔊 خواندن آخرین پاسخ", "say_last")),
        (("📝 آزمون واژگان", "quiz"), ("📄 خلاصه‌ی کامل مقاله", "arxiv_full")),
    ):
        kb.row(*[_button(label, TOOL_PREFIX + tool) for label, tool in pair])
    kb.row(_back())
    return kb


def reminders_keyboard():
    kb = InlineKeyboardMarkup()
    kb.row(_button("➕ یادآور جدید", TOOL_PREFIX + "remind"))
    kb.row(_button("📋 فهرست من", TOOL_PREFIX + "reminders"), _button("🗑 حذف", TOOL_PREFIX + "remind_del"))
    kb.row(_back())
    return kb


def cancel_keyboard():
    kb = InlineKeyboardMarkup()
    kb.row(_button("❌ لغو", MENU_PREFIX + "cancel"))
    return kb


def welcome_text(session):
    """The short welcome and main page: the current state in a few lines, one hint, and how to reopen the menu."""
    mem_state = "✅ روشن" if session.memory_on else "❌ خاموش"
    extras = [label for label, on in (
        ("🎯 آزمون", session.exam_mode), ("📜 بلند", session.long_mode),
        ("🏷 برچسب مدل", session.show_model), ("🔊 صوتی", session.voice_replies),
    ) if on]
    lines = [
        "سلام! دستیار هوش مصنوعی شما آماده است 👋",
        "",
        f"⚙️ <b>مدل:</b> <code>{session.model}</code>",
        f"💾 <b>حافظه:</b> {mem_state}",
    ]
    if extras:
        lines.append("🔛 <b>فعال:</b> " + " · ".join(extras))
    lines += [
        "",
        "هر سؤالی دارید همین‌جا بنویسید؛ ویس، عکس، فایل و لینک هم می‌پذیرم.",
        "👇 مدل، تنظیمات و ابزارها از دکمه‌های زیر.",
        "",
        "برای باز کردن دوباره‌ی منو:",
        "<code>/menu</code>",
    ]
    return "\n".join(lines)


def page(name, session):
    """``(html_text, keyboard)`` of a page."""
    if name == PAGE_MODEL:
        text = (
            "🤖 <b>مدل هوش مصنوعی</b>\n\n"
            "⚡️ سریع: پاسخ فوری برای کارهای روزمره\n"
            "🧠 هوشمند: دقیق‌تر برای سؤال سخت و کدنویسی\n"
            "🌐 Gemini: متصل به وب زنده"
        )
        return text, model_keyboard(session)
    if name == PAGE_SETTINGS:
        text = (
            "⚙️ <b>تنظیمات</b>\nبا یک ضربه روشن یا خاموش کنید (✅ روشن، ⚪️ خاموش):\n\n"
            "💾 حافظه: ربات مکالمه را به یاد بسپارد\n"
            "🎯 آزمون: پاسخ کوتاه و تک‌گزینه‌ای برای تست\n"
            "📜 بلند: پاسخ کامل و مفصل\n"
            "🏷 برچسب: نام مدل ته هر پاسخ\n"
            "🔊 صوتی: هر پاسخ یک پیام صوتی هم داشته باشد"
        )
        return text, settings_keyboard(session)
    if name == PAGE_TOOLS:
        return "🛠 <b>ابزارها</b>\nیکی را بزنید؛ اگر متنی لازم باشد همان‌جا می‌پرسم.", tools_keyboard()
    if name == PAGE_REMINDERS:
        return "⏰ <b>یادآورها</b>\nتاریخ شمسی و یادآور تکراری هم پشتیبانی می‌شود.", reminders_keyboard()
    return welcome_text(session), main_keyboard()
