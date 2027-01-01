"""``/export``: one zip with this chat's notes, expenses and reminders, sent as a file. No AI call.

Inside: ``notes.txt`` and ``reminders.csv``, ``expenses.csv`` (for a spreadsheet; only the parts that have something) and
``backup.json`` with everything in a form a program can read. Every row comes from the calling chat only. It is all or nothing:
if one store cannot be read no file is sent, because a backup that silently lacks a part is worse than none. There is no import.
"""
import csv
import io
import json
import logging
import zipfile
from datetime import datetime, timezone

import config
from core import expenses, notes, reminders
from core.bridge import Item
from core.errors import ToolError
from services import reminder_time
from utils.security import redact_secrets

log = logging.getLogger(__name__)

COMMANDS = ("export",)
MAX_ROWS = 50000                        # most notes or expenses one file holds
MAX_BYTES = 20 * 1024 * 1024            # the safe size for a bot upload on both platforms
EMPTY_TEXT = "هنوز چیزی برای پشتیبان‌گیری نیست؛ یادداشت، هزینه یا یادآوری ندارید."
FAILED_TEXT = "ساختن فایل پشتیبان انجام نشد؛ کمی بعد دوباره امتحان کنید."
SEND_FAILED_TEXT = "فرستادن فایل انجام نشد؛ کمی بعد دوباره امتحان کنید."
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def run_command(platform, chat_id, deliver):
    """Build the backup and hand it to ``deliver(item)``. Returns the reply text, or None when the file was delivered."""
    try:
        item = build(platform, chat_id)
    except ToolError as e:
        return str(e)
    except Exception as e:
        log.error("Export failed: %s", redact_secrets(e))
        return FAILED_TEXT
    try:
        deliver(item)
    except Exception as e:
        log.warning("Export delivery failed: %s", redact_secrets(e))
        return SEND_FAILED_TEXT
    return None


def _read(label, call):
    try:
        return call()
    except ToolError as e:
        raise ToolError(f"فایل پشتیبان ساخته نشد؛ {label} خوانده نشد.\n{e}") from None


def _collect(platform, chat_id):
    note_rows = _read("یادداشت‌ها", lambda: notes.service.latest(platform, chat_id, MAX_ROWS))
    expense_rows = _read("هزینه‌ها", lambda: expenses.service.everything(platform, chat_id, MAX_ROWS))
    reminder_rows = _read("یادآورها", lambda: reminders.service.list(platform, chat_id))
    by_id = lambda r: r.id    # noqa: E731
    return sorted(note_rows, key=by_id), sorted(expense_rows, key=by_id), sorted(reminder_rows, key=lambda r: (r.due, r.id))


def _jalali(day):
    jy, jm, jd = reminder_time.gregorian_to_jalali(day.year, day.month, day.day)
    return f"{jy}/{jm:02d}/{jd:02d}"


def _local(moment):
    return moment.astimezone(reminder_time.get_tz())


def _safe_cell(value):
    """A spreadsheet runs a text cell that starts like a formula; a leading quote keeps it text."""
    if isinstance(value, str) and value.startswith(_FORMULA_STARTS):
        return "'" + value
    return value


def _csv(header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_safe_cell(value) for value in row])
    return out.getvalue().encode("utf-8-sig")          # the BOM makes Excel read Persian text correctly


def _notes_text(rows):
    parts = []
    for row in rows:
        local = _local(row.created)
        parts.append(f"#{row.id}  {_jalali(local)}  ({local:%Y-%m-%d %H:%M})\n{row.text}\n")
    return "\n".join(parts).encode("utf-8-sig")


def _json(note_rows, expense_rows, reminder_rows, made):
    body = {
        "version": 1,
        "made_at": made.isoformat(),
        "notes": [{"id": r.id, "created_at": r.created.isoformat(), "text": r.text} for r in note_rows],
        "expenses": [{"id": r.id, "day": r.day.isoformat(), "amount": r.amount, "category": r.category, "note": r.note}
                     for r in expense_rows],
        "reminders": [{"id": r.id, "due": r.due.isoformat(), "repeat": r.repeat, "text": r.text} for r in reminder_rows],
    }
    return json.dumps(body, ensure_ascii=False, indent=1).encode("utf-8")


def build(platform, chat_id):
    """The backup as a bridge ``Item`` (a document both adapters can send). ``ToolError`` when there is nothing or a store fails."""
    note_rows, expense_rows, reminder_rows = _collect(platform, chat_id)
    if not (note_rows or expense_rows or reminder_rows):
        raise ToolError(EMPTY_TEXT)
    made = datetime.now(timezone.utc)
    today = _local(made).date()

    files = {}
    if note_rows:
        files["notes.txt"] = _notes_text(note_rows)
    if expense_rows:
        files["expenses.csv"] = _csv(
            ["id", "date", "jalali_date", "amount", "currency", "category", "note"],
            [[r.id, r.day.isoformat(), _jalali(r.day), r.amount, config.EXPENSE_CURRENCY, r.category, r.note] for r in expense_rows])
    if reminder_rows:
        files["reminders.csv"] = _csv(
            ["id", "due_local", "jalali_date", "repeat", "text"],
            [[r.id, f"{_local(r.due):%Y-%m-%d %H:%M}", _jalali(_local(r.due)), r.repeat or "", r.text] for r in reminder_rows])
    files["backup.json"] = _json(note_rows, expense_rows, reminder_rows, made)

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    data = stream.getvalue()
    if len(data) > MAX_BYTES:
        raise ToolError("فایل پشتیبان از ۲۰ مگابایت بزرگ‌تر شد و فرستاده نشد.")
    return Item("document", data=data, filename=f"backup-{today.isoformat()}.zip", mime="application/zip",
                caption=_caption(note_rows, expense_rows, reminder_rows))


def _caption(note_rows, expense_rows, reminder_rows):
    fa = reminder_time.digits_fa
    lines = [f"💾 پشتیبان: {fa(len(note_rows))} یادداشت، {fa(len(expense_rows))} هزینه، {fa(len(reminder_rows))} یادآور."]
    if len(note_rows) >= MAX_ROWS or len(expense_rows) >= MAX_ROWS:
        lines.append(f"⚠️ فقط {fa(MAX_ROWS)} مورد آخر در فایل است.")
    if not (notes.service.persistent and expenses.service.persistent and reminders.service.persistent):
        lines.append("⚠️ بخشی از داده‌ها فقط در حافظه است و با ری‌استارت پاک می‌شود؛ این فایل را نگه دارید.")
    return "\n".join(lines)
