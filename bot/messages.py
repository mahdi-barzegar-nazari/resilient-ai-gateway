"""User-facing texts of the platform adapters (Persian UI)."""
import html
from collections import namedtuple

# ---------------------------------------------------------------- Telegram (HTML parse mode)
Item = namedtuple("Item", "desc commands telegram_only")
Note = namedtuple("Note", "text in_welcome")


def _item(desc, *commands, telegram_only=False):
    return Item(desc, commands, telegram_only)


# One table drives the /help text and both welcome texts, so the three can never drift apart. A command is never written
# inside a Persian sentence (right-to-left and left-to-right text scramble when mixed on one line): the description ends
# with a colon and every command sits alone on the next line.
HELP_SECTIONS = (
    ("موتورهای هوش مصنوعی", (
        _item("فوق‌سریع Qwen", "/fast"),
        _item("فوق‌هوشمند 120B", "/smart"),
        _item("مدل Gemini متصل به وب زنده", "/gemini"),
        Note("اگر Groq یا Gemini خطا بدهد، ربات خودکار روی مدل دیگر پاسخ می‌دهد", False),
    )),
    ("ویس و عکس", (
        Note("🎙️ ویس بفرستید: به متن تبدیل می‌شود و پاسخ می‌گیرید", False),
        Note("🖼️ عکس بفرستید (کپشن اختیاری): با Gemini تحلیل یا حل می‌شود؛ در حالت آزمون پاسخ تک‌گزینه‌ای می‌دهد", False),
    )),
    ("حالت آزمون زبان", (
        _item("فعال‌سازی حل سریع و تک‌گزینه‌ای تست", "/exam_on"),
        _item("غیرفعال‌سازی حالت آزمون", "/exam_off"),
    )),
    ("حالت خروجی بلند (کدنویسی و تحلیل مفصل)", (
        _item("پاسخ کامل و بدون خلاصه‌سازی (تا ۴۰۹۶ توکن، ارسال خودکار در چند پیام)", "/long_on"),
        _item("بازگشت به پاسخ‌های کوتاه و سریع", "/long_off"),
    )),
    ("برچسب مدل (پیش‌فرض: خاموش)", (
        _item("ته هر پاسخ نام مدلی که جواب داده نوشته شود", "/tag_on"),
        _item("بدون برچسب", "/tag_off"),
    )),
    ("پاسخ صوتی (پیش‌فرض: خاموش)", (
        _item("هر پاسخ، یک پیام صوتی هم بفرستد (با Gemini؛ بلند بودن پاسخ = خواندن ابتدای آن)", "/voice_on"),
        _item("فقط متن", "/voice_off"),
    )),
    ("ابزارهای وب", (
        _item("استعلام فوری از وب", "/web متن"),
        _item("تست خروجی خام موتور جستجو", "/testweb عبارت"),
        Note("🔗 لینک بفرستید (با یا بدون توضیح): محتوای صفحه استخراج و خلاصه‌ی تحلیلی نکات کلیدی آن ارائه می‌شود", False),
    )),
    ("ابزارهای دانشجویی", (
        _item("ریشه‌ی باگ، کد اصلاح‌شده و روش پیشگیری", "/debug متن خطا"),
        _item("ترجمه (فارسی ⇄ انگلیسی خودکار)", "/tr متن"),
        _item("ترجمه به زبان دلخواه", "/tr de متن"),
        _item("یادآوری (تاریخ شمسی هم می‌شود)", "/remind 30m متن", "/remind فردا 9:00 متن"),
        _item("یادآور تکراری (هر شنبه 9:00 و هر 2 ساعت هم می‌شود)", "/remind هر روز 8:00 متن"),
        _item("فهرست یادآورها", "/reminders"),
        _item("حذف یادآور", "/remind_del شماره"),
        _item("ذخیره‌ی یادداشت", "/note متن"),
        _item("آخرین یادداشت‌ها یا جستجو در آن‌ها", "/notes", "/notes کلمه"),
        _item("متن کامل یک یادداشت", "/notes شماره"),
        _item("حذف یادداشت", "/note_del شماره"),
        _item("مرور چند یادداشت تصادفی", "/review", "/review 5"),
        _item("یادآور مرور روزانه (خاموش: off)", "/review_daily 20:00"),
        _item("ثبت هزینه (مبلغ، یک کلمه دسته، توضیح)", "/spent 45k غذا ناهار"),
        _item("گزارش هزینه‌ی این ماه (یا امروز، هفته، ماه شمسی)", "/report", "/report week", "/report 1405/09"),
        _item("حذف هزینه (شماره یا آخرین مورد)", "/spent_del شماره", "/spent_del last"),
        _item("فایل پشتیبان از یادداشت‌ها، هزینه‌ها و یادآورها", "/export"),
        _item("برنامه‌ی امروز: تاریخ، یادآورهای امروز و یک یادداشت", "/today"),
        _item("پیام صبحگاهی هر روز (خاموش: off)", "/today_daily 7:30"),
        _item("خواندن متن با صدا", "/say متن"),
        _item("خواندن آخرین پاسخ با صدا", "/say"),
        _item("متن کامل صفحه‌ی وب (پروکسی متن)", "/read لینک"),
        _item("متن مقاله‌ی ویکی‌پدیا (فارسی یا انگلیسی)", "/wiki موضوع"),
        _item("جستجوی مقاله و چکیده‌ی آن", "/arxiv عبارت یا شناسه"),
        _item("خلاصه‌ی فارسی کل متن مقاله", "/arxiv_full شناسه"),
        _item("آزمون چهارگزینه‌ای واژگان و گرامر", "/quiz"),
        _item("آزمون با موضوع دلخواه", "/quiz toefl grammar"),
        _item("پایان آزمون و امتیاز نهایی", "/quiz_stop"),
        Note("📄 فایل PDF بفرستید (کپشن اختیاری): خلاصه، استخراج نکات یا حل تمرین‌ها", True),
        Note("📎 فایل متنی یا کد (txt، md، csv، json، py، ...)، docx یا zip هم بفرستید تا خوانده شود", True),
        Note("↩️ روی یک پیام، عکس، فایل یا ویس Reply کنید و سؤال‌تان را بنویسید تا همان را بخوانم", True),
    )),
    ("پل تلگرام ⇄ بله", (
        _item("اتصال دو ربات (کد یک‌بارمصرف) یا دیدن وضعیت پل", "/bridge"),
        _item("یک‌بار فرستادن متن یا لینک به آن طرف (بدون حالت پل)", "/send متن یا لینک"),
        _item("فرستادن یک پیام، عکس یا فایل به آن طرف: روی آن Reply کنید و بنویسید", "/send"),
        _item("روشن کردن حالت پل: پیام و فایل این چت به آن طرف می‌رود", "/bridge_on"),
        _item("خاموش کردن حالت پل: ربات دوباره جواب می‌دهد", "/bridge_off"),
        _item("ثبت کد اتصال در این طرف", "/link کد"),
        _item("قطع اتصال", "/unlink"),
        Note("📎 متن، عکس، ویدیو، ویس و فایل تا ۲۰ مگابایت (سقف دانلود ربات‌ها)", False),
    )),
    ("مدیریت حافظه (پیش‌فرض: خاموش)", (
        _item("فعال‌سازی حافظه", "/memory_on"),
        _item("غیرفعال‌سازی حافظه", "/memory_off"),
        _item("پاکسازی سابقه مکالمه", "/clear"),
        _item("نمایش شناسه‌ی عددی شما (برای فهرست دسترسی)", "/id"),
    )),
    ("منوی دکمه‌ای", (
        _item("منوی اصلی با دکمه‌های مدل، تنظیمات، ابزارها و یادآورها", "/menu"),
    )),
)


def _render_item(item, html_mode):
    if html_mode:
        commands = "\n".join(f"<code>{html.escape(c, quote=False)}</code>" for c in item.commands)
    else:
        commands = "\n".join(item.commands)
    return f"• {item.desc}:\n{commands}"


def _render_entries(entries, html_mode, welcome, telegram):
    lines = []
    for entry in entries:
        if isinstance(entry, Note):
            if not welcome or entry.in_welcome:
                lines.append(f"• {entry.text}")
        elif telegram or not entry.telegram_only:
            lines.append(_render_item(entry, html_mode))
    return lines


def help_text(telegram=True):
    """The /help text: every section with its title, then each command alone on its line (HTML on Telegram, plain on Bale)."""
    blocks = ["🤖 <b>راهنمای دستیار شخصی:</b>" if telegram else "🤖 راهنمای دستیار شخصی:"]
    for title, entries in HELP_SECTIONS:
        body = "\n".join(_render_entries(entries, telegram, False, telegram))
        blocks.append((f"<b>{title}:</b>\n" if telegram else f"{title}:\n") + body)
    return "\n\n".join(blocks)


def command_list(telegram):
    """The flat command list of the welcome texts: HTML code spans on Telegram, plain lines on Bale."""
    lines = []
    for _, entries in HELP_SECTIONS:
        lines += _render_entries(entries, telegram, True, telegram)
    return "\n".join(lines)


TG_HELP_TEXT = help_text()
BALE_HELP_TEXT = help_text(telegram=False)

# The official command menu of Telegram (the "/" button next to the text box): the few commands used most.
BOT_COMMANDS = (
    ("gemini", "مدل Gemini (متصل به وب)"),
    ("fast", "مدل فوق‌سریع Qwen"),
    ("smart", "مدل فوق‌هوشمند 120B"),
    ("menu", "منوی دکمه‌ای (مدل، تنظیمات، ابزارها)"),
    ("help", "راهنمای کامل دستورها"),
    ("tr", "ترجمه‌ی متن"),
    ("remind", "ساخت یادآور"),
    ("reminders", "فهرست یادآورها"),
    ("note", "ذخیره‌ی یادداشت"),
    ("quiz", "آزمون واژگان و گرامر"),
    ("say", "خواندن متن با صدا"),
    ("bridge", "پل تلگرام ⇄ بله (انتقال فایل)"),
    ("clear", "پاک کردن سابقه‌ی گفتگو"),
)

TG_ACTION_REPLIES = {
    "fast": "⚡️ <b>مدل فوق‌سریع Qwen فعال شد.</b>",
    "smart": "🧠 <b>مدل فوق‌هوشمند (120B) فعال شد.</b>",
    "gemini": "🌐 <b>مدل Gemini متصل به وب فعال شد.</b>",
    "exam_on": "🎯 <b>حالت آزمون زبان در تلگرام فعال شد.</b> پاسخ‌ها تک‌گزینه‌ای خواهند بود.",
    "exam_off": "⚪️ <b>حالت آزمون زبان غیرفعال شد.</b>",
    "long_on": "📜 <b>حالت خروجی بلند و بدون محدودیت فعال شد.</b> (مناسب برنامه‌نویسی کامل)",
    "long_off": "⚪️ <b>حالت خروجی بلند غیرفعال شد.</b>",
    "tag_on": "🧠 <b>برچسب مدل روشن شد.</b> ته هر پاسخ نام مدلی که جواب داده نوشته می‌شود.",
    "tag_off": "⚪️ <b>برچسب مدل خاموش شد.</b>",
    "voice_on": "🔊 <b>پاسخ صوتی روشن شد.</b> بعد از هر پاسخ یک پیام صوتی هم می‌فرستم (به کلید Gemini نیاز دارد).",
    "voice_off": "⚪️ <b>پاسخ صوتی خاموش شد.</b>",
    "memory_on": "✅ حافظه فعال شد.",
    "memory_off": "❌ حافظه غیرفعال شد.",
}

# Short toasts shown when an inline-keyboard button is pressed
PANEL_TOASTS = {
    "fast": "⚡️ مدل سریع Qwen فعال شد",
    "smart": "🧠 مدل هوشمند 120B فعال شد",
    "gemini": "🌐 مدل Gemini فعال شد",
    "memory_on": "✅ حافظه روشن شد",
    "memory_off": "❌ حافظه خاموش و پاک شد",
    "exam_on": "🎯 حالت آزمون فعال شد",
    "exam_off": "⚪️ حالت آزمون غیرفعال شد",
    "long_on": "📜 خروجی بلند فعال شد",
    "long_off": "⚪️ خروجی بلند غیرفعال شد",
    "tag_on": "🧠 برچسب مدل روشن شد",
    "tag_off": "⚪️ برچسب مدل خاموش شد",
    "voice_on": "🔊 پاسخ صوتی روشن شد",
    "voice_off": "⚪️ پاسخ صوتی خاموش شد",
}

# ---------------------------------------------------------------- Bale (plain text)
BALE_ACTION_REPLIES = {
    "fast": "⚡️ مدل فوق‌سریع Qwen فعال شد.",
    "smart": "🧠 مدل فوق‌هوشمند (120B) فعال شد.",
    "gemini": "🌐 مدل Gemini متصل به وب فعال شد.",
    "exam_on": "🎯 حالت آزمون زبان فعال شد. پاسخ‌ها تک‌گزینه‌ای خواهند بود.",
    "exam_off": "⚪️ حالت آزمون زبان غیرفعال شد.",
    "long_on": "📜 حالت خروجی بلند و بدون محدودیت فعال شد. (مناسب برنامه‌نویسی کامل)",
    "long_off": "⚪️ حالت خروجی بلند غیرفعال شد.",
    "tag_on": "🧠 برچسب مدل روشن شد. ته هر پاسخ نام مدلی که جواب داده نوشته می‌شود.",
    "tag_off": "⚪️ برچسب مدل خاموش شد.",
    "voice_on": "🔊 پاسخ صوتی روشن شد. بعد از هر پاسخ یک پیام صوتی هم می‌فرستم (به کلید Gemini نیاز دارد).",
    "voice_off": "⚪️ پاسخ صوتی خاموش شد.",
    "memory_on": "✅ حافظه مکالمه در بله روشن شد.",
    "memory_off": "❌ حافظه خاموش و سابقه گفتگو پاک شد.",
}

# ---------------------------------------------------------------- shared
HISTORY_CLEARED = "حافظه مکالمه پاک شد."
NO_RESPONSE = "پاسخی دریافت نشد."
SEND_FAILED = "⚠️ بله یکی از پیام‌های ربات را نپذیرفت؛ لطفاً دوباره امتحان کنید."


def voice_too_long_text(max_seconds):
    return f"⏱️ پیام صوتی بیش از {max_seconds // 60} دقیقه است؛ لطفاً کوتاه‌تر بفرستید."


def rate_limited_text(seconds):
    """Notice for a user over the rate limit; ``seconds`` is how long to wait."""
    return f"⏳ فعلاً درخواست‌هایتان به سقف مجاز رسیده؛ لطفاً {seconds} ثانیه دیگر دوباره امتحان کنید."

# Telegram <-> Bale bridge texts (backticks: code spans on Telegram, removed on Bale)
BRIDGE_LINKED_NOTICE = "✅ این چت به {peer} وصل شد.\nبرای فرستادن چیزها به آن طرف، حالت پل را روشن کنید:\n`/bridge_on`"
BRIDGE_BAD_CODE = "کد نادرست یا منقضی است. در چتی که می‌خواهید وصل شود دوباره بسازید:\n`/bridge`"
BRIDGE_SAME_SIDE = "این کد را باید در ربات {peer} بفرستید، نه همین‌جا."
BRIDGE_THROTTLED = "چند بار کد نادرست فرستادید؛ کمی بعد دوباره امتحان کنید."
BRIDGE_LINK_USAGE = "کد اتصال را بعد از دستور بنویسید:\n`/link کد`"
BRIDGE_ON_TEXT = "🌉 حالت پل روشن شد. هر چیزی که اینجا بفرستید به {peer} می‌رود.\nبرای برگشت به هوش مصنوعی:\n`/bridge_off`"
BRIDGE_OFF_TEXT = "⚪️ حالت پل خاموش شد؛ ربات دوباره جواب می‌دهد."
BRIDGE_NEEDS_LINK = "ابتدا اتصال را بسازید:\n`/bridge`"
BRIDGE_UNLINKED = "🔌 اتصال قطع شد."
BRIDGE_NOT_LINKED = "این چت به جایی وصل نیست."
BRIDGE_SENT = "✅ به {peer} رفت."
BRIDGE_UNSUPPORTED_HINT = ("این نوع پیام را ربات پردازش نمی‌کند. برای انتقال آن به {peer} حالت پل را روشن کنید:\n`/bridge_on`\n"
                           "یا فقط همین یک پیام را بفرستید: روی آن Reply کنید و بنویسید:\n`/send`")
BRIDGE_SEND_USAGE = ("یک‌بار به {peer} بفرستید، بدون روشن کردن حالت پل:\n`/send متن یا لینک`\n"
                     "یا روی هر پیام (مثلاً پست فوروارد‌شده از یک کانال، عکس یا فایل) Reply کنید و بنویسید:\n`/send`")


def bridge_link_text(code, peer, has_link, ttl_minutes):
    """The message that carries a one-time link code. With a link button the steps come first; the code is the fallback."""
    steps = (
        f"۱. روی «🚀 باز کردن در {peer}» بزنید\n۲. در {peer} دکمه‌ی Start را بزنید\nتمام! ✅\n\n"
        if has_link else ""
    )
    lead = "اگر لینک باز نشد، این دستور را" if has_link else "این دستور را"
    return (
        f"🔗 اتصال به {peer}\n━━━━━━━━━━━━━━━━\n\n{steps}"
        f"⏱ کد {ttl_minutes} دقیقه معتبر و یک‌بار مصرف است.\n\n"
        f"{lead} در ربات {peer} بفرستید:\n`/link {code}`"
    )


SAY_USAGE = "بعد از دستور، متن را بنویسید:\n`/say متن`\nیا بعد از یک پاسخ فقط این را بفرستید تا همان پاسخ خوانده شود:\n/say"
SAY_TRUNCATED = "ℹ️ متن بلند بود؛ فقط ابتدای آن خوانده شد."
