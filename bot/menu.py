"""Two-level inline menu shared by the Telegram and Bale adapters: page texts and keyboards only (no network, no decisions).

A keyboard is a list of rows of ``(label, callback_data)``; ``to_telegram`` and ``to_bale`` turn it into each platform's markup.

Callback data (Telegram allows 64 bytes):
  ``m:<page>``     open a page (main, model, set, tools, rem); ``m:help``, ``m:clear`` and ``m:cancel`` are actions
  ``cmd:<action>`` one of ``core.session.SETTING_ACTIONS`` (model and toggle buttons)
  ``b:<action>``   the bridge page: ``link`` (make a code), ``unlink``, ``on``, ``off``
  ``t:<tool>``     a tool button: it either asks for the text it needs or runs at once (``quiz``, ``say_last``, ``reminders``)
"""
import html
import re
from collections import namedtuple

import config
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

PAGE_MAIN, PAGE_MODEL, PAGE_SETTINGS, PAGE_TOOLS, PAGE_REMINDERS, PAGE_BRIDGE = "main", "model", "set", "tools", "rem", "br"
PAGE_NOTES, PAGE_EXPENSES = "notes", "exp"
PAGES = (PAGE_MAIN, PAGE_MODEL, PAGE_SETTINGS, PAGE_TOOLS, PAGE_REMINDERS, PAGE_BRIDGE, PAGE_NOTES, PAGE_EXPENSES)

MENU_PREFIX, ACTION_PREFIX, TOOL_PREFIX, BRIDGE_PREFIX = "m:", "cmd:", "t:", "b:"
BRIDGE_ACTIONS = ("link", "unlink", "on", "off")
# (callback_data that is a URL opens it: used for the "open in the other app" button of a link code)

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
    "note": "📝 متن یادداشت را بفرستید.",
    "notes_find": "🔎 کلمه‌ای را که می‌خواهید در یادداشت‌ها پیدا شود بفرستید.",
    "note_del": "🗑 شماره‌ی یادداشت را بفرستید (یا all برای حذف همه).",
    "send": "📤 متن یا لینکی را که باید یک‌بار به آن طرف برود بفرستید.",
    "spent": "💰 مبلغ، دسته و توضیح را بفرستید، مثلاً:\n`45k غذا ناهار با علی`\nمبلغ می‌تواند 45000 یا 45,000 یا «45 هزار» باشد.",
    "report_for": "📊 بازه را بفرستید: today (امروز)، week (۷ روز اخیر) یا ماه شمسی، مثلاً:\n`1405/09`",
    "spent_del": "🗑 شماره‌ی هزینه را بفرستید (یا last برای آخرین مورد، یا all برای حذف همه).",
    "today_daily": "☀️ ساعت پیام صبحگاهی را بفرستید، مثلاً:\n`7:30`\nبرای خاموش کردن: off",
    "review_daily": "⏰ ساعت مرور روزانه را بفرستید، مثلاً:\n`20:00`\nبرای خاموش کردن: off",
}
TELEGRAM_ONLY_TOOLS = ("web",)
# Tool buttons that run at once, without asking for text
INSTANT_TOOLS = ("quiz", "say_last", "reminders", "notes", "review", "today", "report", "export")

CANCEL_TEXT = "لغو شد."
NO_LAST_ANSWER = "هنوز پاسخی برای خواندن نیست."
HISTORY_CLEARED_TOAST = "🧹 سابقه پاک شد"


def action_page(action):
    """The page that shows the button of a ``cmd:`` action (so it can be refreshed after the press)."""
    return PAGE_MODEL if action in ("fast", "smart", "gemini") else PAGE_SETTINGS


# What the bridge page needs to know; None (instead of a state) hides the bridge from the menu: it is not available.
BridgeState = namedtuple("BridgeState", "linked on")


def _mark(active, label):
    return ("✅ " if active else "⚪️ ") + label


def _back():
    return ("🔙 بازگشت", MENU_PREFIX + PAGE_MAIN)


def main_rows(bridge=None, telegram=True):
    rows = [
        [("🤖 مدل", MENU_PREFIX + PAGE_MODEL), ("⚙️ تنظیمات", MENU_PREFIX + PAGE_SETTINGS)],
        [("🛠 ابزارها", MENU_PREFIX + PAGE_TOOLS), ("⏰ یادآورها", MENU_PREFIX + PAGE_REMINDERS)],
        [("📝 یادداشت‌ها", MENU_PREFIX + PAGE_NOTES), ("💰 هزینه‌ها", MENU_PREFIX + PAGE_EXPENSES)],
    ]
    if bridge is not None:
        rows.append([(f"🌉 پل {_peer(telegram)}", MENU_PREFIX + PAGE_BRIDGE)])
    return rows + [[("❓ راهنما", MENU_PREFIX + "help")]]


def model_rows(session):
    rows = [
        [(_mark(session.model == model, label), ACTION_PREFIX + action)]
        for label, action, model in (
            ("⚡️ سریع (Qwen)", "fast", config.MODEL_FAST),
            ("🧠 هوشمند (120B)", "smart", config.MODEL_SMART),
            ("🌐 Gemini (وب زنده)", "gemini", config.MODEL_GEMINI),
        )
    ]
    return rows + [[_back()]]


def settings_rows(session):
    """One button per setting: its mark shows the state and pressing it switches to the other one."""
    rows = [
        [(_mark(on, label), ACTION_PREFIX + name + ("_off" if on else "_on"))]
        for label, on, name in (
            ("💾 حافظه", session.memory_on, "memory"),
            ("🎯 حالت آزمون", session.exam_mode, "exam"),
            ("📜 خروجی بلند", session.long_mode, "long"),
            ("🏷 برچسب مدل", session.show_model, "tag"),
            ("🔊 پاسخ صوتی", session.voice_replies, "voice"),
        )
    ]
    return rows + [[("🧹 پاک کردن سابقه‌ی گفتگو", MENU_PREFIX + "clear")], [_back()]]


def tools_rows(telegram=True):
    """Tool buttons; ``/web`` exists only on Telegram (on Bale a plain question already searches the web by itself)."""
    pairs = [
        [("🌐 ترجمه", "tr"), ("🔎 جستجوی وب", "web")],
        [("📖 ویکی‌پدیا", "wiki"), ("📚 مقاله arXiv", "arxiv")],
        [("🔗 متن صفحه‌ی وب", "read"), ("🐞 رفع باگ", "debug")],
        [("🔊 خواندن متن", "say"), ("🔊 خواندن آخرین پاسخ", "say_last")],
        [("📝 آزمون واژگان", "quiz"), ("📄 خلاصه‌ی کامل مقاله", "arxiv_full")],
        [("💾 پشتیبان داده‌ها", "export")],
    ]
    rows = []
    for pair in pairs:
        row = [(label, TOOL_PREFIX + tool) for label, tool in pair if telegram or tool not in TELEGRAM_ONLY_TOOLS]
        if row:
            rows.append(row)
    return rows + [[_back()]]


def reminders_rows():
    return [
        [("➕ یادآور جدید", TOOL_PREFIX + "remind")],
        [("📋 فهرست من", TOOL_PREFIX + "reminders"), ("🗑 حذف", TOOL_PREFIX + "remind_del")],
        [("☀️ برنامه‌ی امروز", TOOL_PREFIX + "today"), ("🌅 پیام صبحگاهی", TOOL_PREFIX + "today_daily")],
        [_back()],
    ]


def notes_rows():
    return [
        [("➕ یادداشت جدید", TOOL_PREFIX + "note")],
        [("📋 آخرین‌ها", TOOL_PREFIX + "notes"), ("🔎 جستجو", TOOL_PREFIX + "notes_find")],
        [("🗑 حذف", TOOL_PREFIX + "note_del")],
        [("📚 مرور تصادفی", TOOL_PREFIX + "review"), ("⏰ مرور روزانه", TOOL_PREFIX + "review_daily")],
        [_back()],
    ]


def expenses_rows():
    return [
        [("➕ ثبت هزینه", TOOL_PREFIX + "spent")],
        [("📊 گزارش این ماه", TOOL_PREFIX + "report"), ("🗓 بازه‌ی دیگر", TOOL_PREFIX + "report_for")],
        [("🗑 حذف", TOOL_PREFIX + "spent_del")],
        [_back()],
    ]


def _peer(telegram):
    """The name of the other platform, as shown on this one."""
    return "بله" if telegram else "تلگرام"


def bridge_rows(bridge, telegram=True):
    if bridge is None or not bridge.linked:
        return [[(f"🔗 اتصال به {_peer(telegram)}", BRIDGE_PREFIX + "link")], [_back()]]
    return [
        [(_mark(bridge.on, f"حالت پل (ارسال به {_peer(telegram)})"), BRIDGE_PREFIX + ("off" if bridge.on else "on"))],
        [("📤 ارسال یک‌باره‌ی متن یا لینک", TOOL_PREFIX + "send")],
        [("🔌 قطع اتصال", BRIDGE_PREFIX + "unlink")],
        [_back()],
    ]


def link_rows(url, telegram=True):
    """The buttons under a link code: open the other app, or back to the bridge page."""
    return [[(f"🚀 باز کردن در {_peer(telegram)}", url)], [("🔙 بازگشت", MENU_PREFIX + PAGE_BRIDGE)]]


def cancel_rows():
    return [[("❌ لغو", MENU_PREFIX + "cancel")]]


def _is_url(data):
    return data.startswith("https://")


def to_telegram(rows):
    kb = InlineKeyboardMarkup()
    for row in rows:
        kb.row(*[InlineKeyboardButton(label, url=data) if _is_url(data) else InlineKeyboardButton(label, callback_data=data)
                 for label, data in row])
    return kb


def to_bale(rows):
    """Bale's reply_markup: the same JSON shape as Telegram's ``inline_keyboard``."""
    return {"inline_keyboard": [
        [{"text": label, "url": data} if _is_url(data) else {"text": label, "callback_data": data} for label, data in row]
        for row in rows
    ]}


def main_keyboard(bridge=None):
    return to_telegram(main_rows(bridge))


def model_keyboard(session):
    return to_telegram(model_rows(session))


def settings_keyboard(session):
    return to_telegram(settings_rows(session))


def tools_keyboard():
    return to_telegram(tools_rows())


def reminders_keyboard():
    return to_telegram(reminders_rows())


def cancel_keyboard():
    return to_telegram(cancel_rows())


_TAG = re.compile(r"<[^>]+>")


def plain(text):
    """Bale shows plain text: drop the HTML tags of a page text and the backticks of a prompt."""
    return re.sub(r"(?<!`)`([^`\n]+)`(?!`)", r"\1", html.unescape(_TAG.sub("", text)))


def welcome_text(session, bridge=None):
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
    if bridge is not None and bridge.linked and bridge.on:
        extras.append("🌉 پل")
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


def bridge_text(bridge, telegram=True):
    peer = _peer(telegram)
    if bridge is None or not bridge.linked:
        return (
            f"🌉 <b>پل تلگرام ⇄ بله</b>\nاین چت به {peer} وصل نیست.\n\n"
            f"با دکمه‌ی زیر یک لینک یک‌بارمصرف می‌گیرید؛ آن را در {peer} باز کنید و Start بزنید. "
            "بعد از اتصال می‌توانید متن، عکس، ویدیو، ویس و فایل (تا ۲۰ مگابایت) از این طرف به آن طرف بفرستید و برعکس."
        )
    state = "روشن" if bridge.on else "خاموش"
    return (
        f"🌉 <b>پل تلگرام ⇄ بله</b>\n✅ به {peer} وصل است.\n"
        f"حالت پل در این چت: {state}\n\n"
        f"وقتی حالت پل روشن است، هر چیزی که اینجا بفرستید به {peer} می‌رود و هوش مصنوعی جواب نمی‌دهد. "
        "هر طرف حالت پل خودش را جدا روشن می‌کند؛ آنچه از آن طرف بیاید همیشه اینجا نمایش داده می‌شود."
    )


def page_parts(name, session, telegram=True, bridge=None):
    """``(html_text, rows)`` of a page."""
    if name == PAGE_BRIDGE:
        return bridge_text(bridge, telegram), bridge_rows(bridge, telegram)
    if name == PAGE_MODEL:
        text = (
            "🤖 <b>مدل هوش مصنوعی</b>\n\n"
            "⚡️ سریع: پاسخ فوری برای کارهای روزمره\n"
            "🧠 هوشمند: دقیق‌تر برای سؤال سخت و کدنویسی\n"
            "🌐 Gemini: متصل به وب زنده"
        )
        return text, model_rows(session)
    if name == PAGE_SETTINGS:
        text = (
            "⚙️ <b>تنظیمات</b>\nبا یک ضربه روشن یا خاموش کنید (✅ روشن، ⚪️ خاموش):\n\n"
            "💾 حافظه: ربات مکالمه را به یاد بسپارد\n"
            "🎯 آزمون: پاسخ کوتاه و تک‌گزینه‌ای برای تست\n"
            "📜 بلند: پاسخ کامل و مفصل\n"
            "🏷 برچسب: نام مدل ته هر پاسخ\n"
            "🔊 صوتی: هر پاسخ یک پیام صوتی هم داشته باشد"
        )
        return text, settings_rows(session)
    if name == PAGE_TOOLS:
        return "🛠 <b>ابزارها</b>\nیکی را بزنید؛ اگر متنی لازم باشد همان‌جا می‌پرسم.", tools_rows(telegram)
    if name == PAGE_REMINDERS:
        return "⏰ <b>یادآورها</b>\nتاریخ شمسی و یادآور تکراری هم پشتیبانی می‌شود.", reminders_rows()
    if name == PAGE_NOTES:
        return "📝 <b>یادداشت‌ها</b>\nنکته‌ها را نگه می‌دارم تا بعداً با یک کلمه پیدایشان کنید.", notes_rows()
    if name == PAGE_EXPENSES:
        return "💰 <b>هزینه‌ها</b>\nهر هزینه را با مبلغ و یک دسته ثبت کنید؛ گزارش ماهانه بر اساس دسته است.", expenses_rows()
    return welcome_text(session, bridge), main_rows(bridge, telegram)


def page(name, session, bridge=None):
    """``(html_text, telegram keyboard)`` of a page."""
    text, rows = page_parts(name, session, bridge=bridge)
    return text, to_telegram(rows)


def bale_page(name, session, bridge=None):
    """``(plain_text, bale reply_markup)`` of a page."""
    text, rows = page_parts(name, session, telegram=False, bridge=bridge)
    return plain(text), to_bale(rows)
