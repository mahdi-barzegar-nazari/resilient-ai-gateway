# Settings that survive a restart

Render's free plan restarts the bot now and then, and everything in memory is lost. Reminders and bridge links already go to
Supabase. The **per-chat switches** can too:

- ⚙️ settings: memory, exam mode, long answers, model tag, voice replies
- the chosen model (fast, smart, gemini; saved by its pick, so renaming a model in the environment does not break a saved choice)
- the bridge mode (`/bridge_on`) of a linked chat

Nothing else is saved: not the conversation history, not messages, not files, not the last answer. Each chat of each platform has
its own row (the same number on Telegram and Bale is two different chats).

It is **optional**. Without the table, or without `SUPABASE_URL` / `SUPABASE_KEY`, the bot works exactly as before and the switches
reset on restart. Nothing else needs to be configured: it uses the same Supabase project and the same secret key as the reminders.

## The table (once)

Supabase → **SQL Editor** → **New query** → paste → **Run**:

```sql
create table public.chat_settings (
  platform   text        not null,
  chat_id    bigint      not null,
  data       jsonb       not null default '{}'::jsonb,
  updated_at timestamptz not null default now(),
  primary key (platform, chat_id)
);
alter table public.chat_settings enable row level security;
revoke all on table public.chat_settings from anon, authenticated, service_role;
grant select, insert, update, delete on table public.chat_settings to service_role;
```

Row-level security is on and only the server-side key can touch it (the same setup as `bridge_links`).

## How it works

- At start the bot reads every row once into memory (one request, up to 5000 chats). A message never waits for Supabase.
- When a switch really changes, the chat's settings are queued and written by one background thread (`core/chat_settings.py`). Quick
  changes of one chat are merged, the newest wins. A failed write is logged (the key is masked) and the next change writes all of
  that chat's settings again.
- A row with a bad value is ignored field by field; it can never break a chat.
- The start-up log says `Chat settings loaded from Supabase for N chat(s).` or that they are not kept.
