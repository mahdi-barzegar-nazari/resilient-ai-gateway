# Reminders (`/remind`)

```
/remind 30m تماس با علی            in 30 minutes
/remind 2 ساعت دیگه قرص            in 2 hours
/remind 18:30 جلسه                 today at 18:30 (tomorrow if that time has passed)
/remind فردا 9:00 تحویل تمرین       tomorrow at 09:00
/remind 1405/10/05 18:30 تولد       a Jalali date (a year below 1700); 2026-12-26 18:30 works too
/remind هر روز 8:00 قرص             every day at 08:00 (repeating)
/remind هر شنبه 9:00 جلسه          every Saturday at 09:00
/remind هر 2 ساعت آب               every 2 hours, counted from now
/reminders                          your waiting reminders
/remind_del 12                      delete one (or: /remind_del all)
```

Times are in `REMINDER_TZ` (default `Asia/Tehran`). The confirmation shows the Jalali and the Gregorian date, so a wrong reading is
visible at once. A reminder is delivered within about `REMINDER_CHECK_SECONDS` (20) seconds of its time, in the chat where it was set.

## Keeping reminders across restarts (Supabase, free)

Render's free plan forgets everything on a restart or when the service sleeps. Without Supabase the reminders live in memory
only and the confirmation says so. With it they survive.

1. Create a free project at supabase.com (any name and region, set a database password and keep it).
2. Open **SQL Editor**, paste this and run it. It creates the table and lets **only the server-side secret key** touch it:

```sql
create table public.reminders (
  id         bigint generated always as identity primary key,
  platform   text        not null,
  chat_id    bigint      not null,
  due_at     timestamptz not null,
  text       text        not null,
  repeat_rule text,
  created_at timestamptz not null default now()
);
alter table public.reminders enable row level security;
revoke all on table public.reminders from anon, authenticated, service_role;
grant select, insert, update, delete on table public.reminders to service_role;
```

3. **Project Settings → API Keys**: copy the **Project URL** (`https://xxxx.supabase.co`) and the **secret** key (`sb_secret_...`;
   on an older project the `service_role` key). Never use the publishable / `anon` key, and never put either in the repo.
4. In Render → your service → **Environment**, add `SUPABASE_URL` and `SUPABASE_KEY`, then save (Render redeploys).
5. Test: `/remind 2m test`, then **Manual Deploy** in Render, and the reminder still arrives.

The secret key bypasses row-level security, so it is as sensitive as a password: only Render's environment should hold it. The bot
redacts it from logs and error messages. If it ever leaks, rotate it in the same Supabase page.

A free Supabase project is paused after a week with too little database activity. The bot reads one row every
`REMINDER_KEEPALIVE_HOURS` (12) hours to prevent that, as long as the bot itself is awake (the cron-job.org ping does that).
A paused project can be resumed from the Supabase dashboard; nothing is lost.

## Repeating reminders

`/remind هر روز 8:00 قرص` (also `every day 8:00 pill`), `هر شنبه 9:00` (any weekday, Persian or English names), `هر هفته 9:00`
(the weekday of today), `هر 2 ساعت`, `هر 3 روز`, `هر ساعت`. Each delivery carries the repeat rule and the id to stop it with
`/remind_del <id>`; `/reminders` marks them with 🔁.

- Clock rules (every day / weekday at a time) follow `REMINDER_TZ`. Interval rules count from the first moment in whole steps, so a late
  delivery does not shift the schedule.
- After a long outage a repeating reminder is delivered **once**, late, and then moves to its next occurrence; the missed ones are not replayed.
- Limits: at most `REMINDER_MAX_REPEATING` (5) repeating reminders per chat (`0` turns them off) and no interval shorter than
  `REMINDER_MIN_REPEAT_MINUTES` (15).
- Not supported: monthly rules and several weekdays in one rule (make two reminders).

**If you created the table before this version**, add the column once in the SQL Editor (one-off reminders keep working without it,
repeating ones need it):

```sql
alter table public.reminders add column if not exists repeat_rule text;
```

## Behaviour worth knowing

- The waiting reminders are loaded once at start and kept in memory; the database is touched only when you add or delete one, when
  one is delivered, and by the keep-alive.
- If the bot was down when a reminder came due, it is delivered at the next start with a note that it is late.
- Delivery is "at least once": a crash between sending and deleting can send the same reminder twice, but never loses it.
- A failed send is retried with growing pauses (20 s, 40 s, ... up to 15 minutes).
  - A chat that refuses for good (the bot was blocked or removed: HTTP 403, or "chat not found") loses the reminder after 5 tries.
  - Any other failure (no network, the messenger is down) never deletes a repeating reminder; a one-off one is kept for
    `REMINDER_RETRY_HOURS` (72). The pauses are kept in memory, so a restart starts counting again.
- Limits: `REMINDER_MAX_PENDING` (20 per chat), `REMINDER_MAX_DAYS` (366 ahead), `REMINDER_MAX_CHARS` (500). `/remind` calls no AI, so
  it does not count against the rate limit.
- Not supported yet: snoozing and phrases like "next Friday".
