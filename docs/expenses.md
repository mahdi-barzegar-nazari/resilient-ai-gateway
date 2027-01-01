# Expenses (`/spent`, `/report`, `/spent_del`)

A small expense book inside the bot. No AI call, so it spends no model quota and is free of the rate limit.

| Command | What it does |
|---|---|
| `/spent 45k غذا ناهار با علی` | Save an expense: **amount**, then **one word for the category**, then an optional note. The reply shows today's total. |
| `/report` | The current Jalali month: total, share of each category, the latest entries (with their numbers). |
| `/report today` · `/report week` | Today, or the last 7 days. |
| `/report 1405/09` | Another Jalali month (a bare `9` means that month of this year). |
| `/spent_del 12` | Delete one entry by its number. `/spent_del last` deletes the newest one. |
| `/spent_del all` | Asks for confirmation; `/spent_del all yes` deletes every entry of this chat. |

Everything is also on the menu: **💰 هزینه‌ها**.

**Amounts** may be written `45000`, `45,000`, `۴۵٬۰۰۰`, `45k`, `45 هزار`, `1.5 میلیون` (`k` = thousand, `m` = million, `b` = billion;
a decimal needs a unit; a word such as `تومان` after the amount is ignored). They are whole numbers; the currency is only the word
shown after them (`EXPENSE_CURRENCY`, default `تومان`). The category is a single word of at most 20 characters; write `/spent 45k`
for the default category `متفرقه`. The note is at most 120 characters. The day is today in `REMINDER_TZ` (Asia/Tehran by default).
To fix a mistake delete the entry and save it again.

A row belongs to one chat of one platform (the same number on Telegram and Bale are two different chats) and a chat can only read,
sum or delete its own rows: the filter is part of every request. A report reads at most `EXPENSE_REPORT_ROWS` (5000) rows of its range
and says so when it was cut. (With Supabase the rows are read page
by page, since one request returns at most 1000.) A chat may keep `EXPENSE_MAX_PER_CHAT` (20000) rows; admins have no cap.

## Keeping them across restarts (optional, once)

Without Supabase the book lives in memory and is lost when the bot restarts (every `/spent` reply says so). With the table below it
stays. It uses the same project and the same **secret** key (`SUPABASE_URL` / `SUPABASE_KEY`) as the reminders.

Supabase → **SQL Editor** → **New query** → paste → **Run**:

```sql
create table public.expenses (
  id         bigint generated always as identity primary key,
  platform   text        not null,
  chat_id    bigint      not null,
  amount     bigint      not null check (amount > 0),
  category   text        not null,
  note       text        not null default '',
  spent_on   date        not null,
  created_at timestamptz not null default now()
);
create index expenses_chat_idx on public.expenses (platform, chat_id, spent_on desc, id desc);
alter table public.expenses enable row level security;
revoke all on table public.expenses from anon, authenticated, service_role;
grant select, insert, update, delete on table public.expenses to service_role;
```

Row-level security is on and only the server-side key can touch the table (the same setup as `reminders`). `/admin selfcheck` reads
the table and warns (not an error) when it is missing.

The amounts and notes are stored as you typed them, in plain text, in your own Supabase project.
