# Telegram ⇄ Bale bridge (`/bridge`)

Pass text, photos, videos, voice messages and files between your Telegram chat and your Bale chat, in both directions. It is
meant for one person: it moves things between *your own* two chats, through the two bots of this project.

It works only when **both** `TELEGRAM_BOT_TOKEN` and `BALE_BOT_TOKEN` are set (`BRIDGE_ENABLED=false` turns it off). It needs no
AI key. Only users on the allow-list can use it.

## Linking (once)

```
/bridge                  in either bot: a one-time code and a button that opens the other bot
/link CODE               in the other bot, if the button did not work
```

1. Send `/bridge` in the Telegram bot. It answers with a code and the button "🚀 باز کردن در بله".
2. Tap it and press **Start** in the Bale bot (or send `/link CODE` there). Both chats get "✅ وصل شد".

It works the same the other way round (make the code in Bale, open Telegram). A code is valid for 15 minutes
(`BRIDGE_CODE_TTL_SECONDS`) and works once. After `BRIDGE_CODE_ATTEMPTS` (5) wrong codes a chat has to wait for the code lifetime to
pass. One chat has one link; linking again replaces the old one. `/unlink` cuts it (both sides are told).

## Using it: bridge mode

The AI answers everything you send, so passing something over is an explicit mode, set per chat:

```
/bridge_on               what this chat sends now goes to the other app (the AI stays silent)
/bridge_off              the bot answers again
```

(or the 🌉 button of the menu). Commands such as `/clear` or `/bridge_off` are never passed over. What arrives from the other app is
always shown, whatever the mode of this side. Each passed message is answered with "✅ به بله رفت" or a short reason. The mode is
kept with the other chat settings (`docs/settings.md`): after a restart it comes back with Supabase and is off again without it; the link itself stays only with Supabase.

Passed over: text, photos, videos (and GIFs / round videos), voice messages, audio, any file, a location and a contact (as text).
Stickers are not. Messages that arrive are marked "📨 از تلگرام" / "📨 از بله". Bridging never uses the AI rate limit.

## Sending just one thing: `/send`

Bridge mode is for a conversation. To pass a single thing without switching anything on:

```
/send https://example.com/page     a text or a link, once
```

or **Reply** to any message (a post forwarded from a channel, a photo, a file, a location, even the bot's own answer) and write
`/send`: that message goes over, with its caption and file name. A Reply wins over text written after the command. The menu's bridge
page has a 📤 button that asks for the text. The mode stays as it was (the next plain message still goes to the AI), the 20 MB and
daily file limits apply exactly as in bridge mode, and `/send` is not an AI request, so the rate limit does not count it. A bot cannot
read a channel by itself: forward the post to the bot first, then Reply to it.

## Limits

- **20 MB per file** (`BRIDGE_MAX_BYTES`). Both Bot APIs let a bot *download* at most 20 MB (Telegram documents it; so does Bale's
  documentation), while sending allows 50 MB, so 20 MB is the ceiling of a file that has to be downloaded first. A bigger one is
  refused before it is downloaded.
- `BRIDGE_DAILY_FILES` (200) files per chat and UTC day; `0` means no cap. Admins (`ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS`) have no quota; after `ADMIN_WARN_FILES` (500) files in a day they get one heads-up and everything still goes through. The 20 MB size limit applies to everybody.
- The bot downloads the file and uploads it again, so a big file occupies one Bale worker for a few seconds.
- **Privacy:** files pass through the machine that runs the bot (Render) and are not stored there. Do not use this with a bot that
  somebody else runs: its owner can see everything that passes.

## Keeping links across restarts (Supabase)

Without Supabase the links are lost when Render restarts; you link again. With the same Supabase project as the reminders
([reminders.md](reminders.md)), run this once in the SQL Editor:

```sql
create table public.bridge_links (
  tg_chat    bigint      primary key,
  bale_chat  bigint      not null unique,
  created_at timestamptz not null default now()
);
alter table public.bridge_links enable row level security;
revoke all on table public.bridge_links from anon, authenticated, service_role;
grant select, insert, update, delete on table public.bridge_links to service_role;
```

Only the server-side secret key can read it (the same rules as the reminders table). Codes, wrong-attempt counters and quotas
are never stored.

## How it works

`core/bridge.py` holds the links, the codes and the quotas and never talks to a Bot API. Each adapter registers a *sink* (a
function that delivers an item to one of its chats) and the bot's username (for the "open in the other app" link); the adapter that
receives a message builds an `Item` and calls `relay`, which finds the partner chat and calls the other adapter's sink.
`bot/bridge_commands.py` has the texts and side effects shared by both adapters; the menu page is in `bot/menu.py`.
