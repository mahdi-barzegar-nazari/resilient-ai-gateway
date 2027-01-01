# Backup (`/export`)

`/export` sends one file, `backup-YYYY-MM-DD.zip`, with the data of the chat you write it in. The same is on the menu (tools page,
**💾 پشتیبان داده‌ها**). No AI call, so it is free of the rate limit.

| File in the zip | What it holds |
|---|---|
| `notes.txt` | Every note with its number and date. |
| `expenses.csv` | id, date, Jalali date, amount, currency, category, note. Opens in Excel or Google Sheets. |
| `reminders.csv` | The reminders still waiting: id, local time, Jalali date, repeat code, text. |
| `backup.json` | All of the above in a form a program can read (times in UTC). |

A part with nothing in it has no file (`backup.json` is always there). Notes and expenses of other chats, and of the other platform,
are never included. Not included: settings, chat history, bridge links and files you sent to the bot (they are not kept).

- **All or nothing.** If one of the three cannot be read (Supabase is down, a table is missing), no file is sent and the message names
  the part.
- **Limits.** At most 50,000 notes and 50,000 expenses (the newest), and 20 MB for the zip.
- **Formulas.** In the two `.csv` files a text that starts with `=`, `+`, `-` or `@` gets a leading `'`, so a spreadsheet does not run
  it. `notes.txt` and `backup.json` hold the text exactly as typed.
- **No import.** The bot cannot read this file back.

The file is plain text inside, not encrypted: anyone who gets it can read your notes and expenses, and it stays in the chat until
you delete the message.
