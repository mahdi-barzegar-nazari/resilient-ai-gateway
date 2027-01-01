# Personal notes (`/note`, `/notes`, `/note_del`)

A small notebook inside the bot: save a line or a paragraph, find it later with one word, delete it. No AI call is made, so notes
spend no model quota and are free of the rate limit.

| Command | What it does |
|---|---|
| `/note <text>` | Save a note (keeps line breaks). The reply gives its number. |
| `/notes` | The latest notes (15 by default), newest first, with a short Jalali date. |
| `/notes <words>` | Search: every word must appear. Arabic `ي` `ك` match Persian `ی` `ک`, letter case and the half-space are ignored. Looks through the newest 500 notes. |
| `/notes <number>` | One note in full. |
| `/note_del <number>` | Delete one note. |
| `/note_del all` | Asks for confirmation; `/note_del all yes` deletes every note of this chat. |

Everything is also on the menu: **📝 یادداشت‌ها** (new, latest, search, delete, review).

## The day's page (`/today`)

| Command | What it does |
|---|---|
| `/today` | One short page: weekday and date (Jalali, with the Gregorian one for checking, in `REMINDER_TZ`), the reminders still due **today** (at most 8, in time order), and one random note to go over. |
| `/today_daily 7:30` | Every morning at that time the bot sends "☀️ صبح بخیر! برنامه‌ی امروز" with a copyable `/today` line. A new time replaces the old one. |
| `/today_daily off` | Turns it off. |

No AI call and no table of its own. The morning message is an ordinary repeating reminder (see below), and the page only reads the
reminders and the notes. The two daily nudges (`/today_daily`, `/review_daily`) are not listed in the page, and `off` of one never
touches the other or a reminder of your own. If the reminders or the notes cannot be read, that part of the page becomes one line and
the rest still comes. A reminder that is already past is gone from the list (it was delivered), so the page shows what is left.

## Reviewing them

| Command | What it does |
|---|---|
| `/review` | Shows 3 random notes of this chat (`REVIEW_DEFAULT_COUNT`), each cut at 300 characters (the whole text is one `/notes <number>` away). |
| `/review 5` | Same with 5 notes (at most `REVIEW_MAX_COUNT`, 8). |
| `/review_daily 20:00` | Every day at that time the bot sends "📚 وقت مرور یادداشت‌هاست" with a copyable `/review` line. A new time replaces the old one. |
| `/review_daily off` | Turns it off. |

No AI call and no table of its own. The daily nudge is a normal **repeating reminder** (so it shows in `/reminders`, can be deleted with
`/remind_del`, counts against `REMINDER_MAX_REPEATING`, and survives a restart exactly when the reminders do: with Supabase). It is
recognised by its text ending in the `/review` line, so a reminder of your own is never touched by `off`.

A note belongs to one chat of one platform: the same number on Telegram and Bale are two different chats, and a chat can only
read, count or delete its own notes (the filter is part of every request, so typing someone else's number deletes nothing).
Admins (`ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS`) have no length or count cap.

Limits (all optional, in the environment): `NOTE_MAX_CHARS` 2000 per note, `NOTE_MAX_PER_CHAT` 500, `NOTE_LIST_ITEMS` 15.

## Keeping them across restarts (optional, once)

Without Supabase notes live in memory and are lost when the bot restarts (every reply says so). With the table below they stay. It
uses the same project and the same **secret** key (`SUPABASE_URL` / `SUPABASE_KEY`) as the reminders.

Supabase → **SQL Editor** → **New query** → paste → **Run**:

```sql
create table public.notes (
  id         bigint generated always as identity primary key,
  platform   text        not null,
  chat_id    bigint      not null,
  text       text        not null,
  created_at timestamptz not null default now()
);
create index notes_chat_idx on public.notes (platform, chat_id, id desc);
alter table public.notes enable row level security;
revoke all on table public.notes from anon, authenticated, service_role;
grant select, insert, update, delete on table public.notes to service_role;
```

Row-level security is on and only the server-side key can touch the table (the same setup as `reminders`). `/admin selfcheck` reads
the table and says `جدول ساخته نشده` (a warning, not an error) when it is missing.

The text of a note is stored as you typed it, in plain text, in your own Supabase project. Do not keep passwords in it.
