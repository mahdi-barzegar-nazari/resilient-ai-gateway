# Security Policy

## Supported versions

Only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue**. Use one of these private channels:

- GitHub: **Security → Report a vulnerability** on this repository (private vulnerability reporting).
- Email: [m.barzegar.nazari@gmail.com](mailto:m.barzegar.nazari@gmail.com)

Include what you found, how to reproduce it, and the impact you expect. I will reply as soon as I can. This is a solo, spare-time project, so please allow time for a fix.

## In scope

- Leaking a bot token or API key through logs, error messages or chat replies
- Bypassing the `ALLOWED_USERS` allow-list (commands, text, buttons, voice, photos or documents)
- Prompt injection through fetched page content that changes the bot's behaviour
- Resource-exhaustion paths that bypass the size and duration limits, the output-token caps or the per-user rate limit
- Anything that lets someone who is not an admin reach, or learn about, the `/admin` panel (see below)

## The admin panel

`/admin` is an operator tool, so who may use it and what it can touch are security properties.

**Admin ids.** Admins are the numeric user ids in `ADMIN_TELEGRAM_IDS` and `ADMIN_BALE_IDS` (separate id spaces; an id on one platform grants nothing on the other). Both empty disables the panel for everyone. An id is a bearer credential in the sense that anyone who controls that messenger account is an admin, so list only accounts you control, protect them with two-step verification, and treat the lists like any other deployment setting. The ids are not secrets in the redaction sense, but they are never logged at startup (only how many there are).

**Who is let in.** The panel answers only a listed admin id, and only in a **private chat** on that platform. For everyone else `/admin` is ignored silently: no reply, not forwarded to the AI, not counted, not logged, and no "unauthorized" notice, so the command's existence is not revealed. It is not listed in any help text, command menu or public table. Admin commands bypass the allow-list, the rate limiter and the ban list, which is why the check is by id and not by message content.

**What it can do.** Read in-memory statistics (counters, per-user request counts and last-seen times, chat settings, active bans, a short error log) and key status by position only. Change, in this process only: `SEARCH_PLANNER_ENABLED`, `RATE_LIMIT_MAX`, `RATE_LIMIT_WINDOW_SECONDS`, `LONG_MODE_MAX_TOKENS` and `LONG_MODE_COST` (a fixed whitelist, with range checks), clear the search cache or one user's rate-limit state, end key cooldowns, send one tiny test request per API key (`/admin keys test`, which spends a little provider quota), and ban a user for at most 24 hours. Every change is lost on restart and every reply says so.

**What it cannot do.** It cannot show or change a token, an API key or `ALLOWED_USERS`; it cannot read or print any user's message text, conversation memory or quiz state; it cannot send messages to users (no broadcast); it cannot ban permanently; it has no persistence, database or web interface. API keys appear only as positions (`key 2`). Error-log entries hold a time, a component name and a short message that has been through `redact_secrets`, has had URL query strings cut off and is clipped to 120 characters; upstream error text is passed on in that clipped, redacted form, so it can contain provider wording but never a configured key or token.

**Accountability.** Every admin action is logged at INFO level with the platform, the admin's id, the action and its arguments (passed through the same redaction as every log line). Counters, usage records and the error log are bounded in memory (5000 users, 5000 chats, 100 errors, 1000 bans), so neither a flood of users nor a flood of errors can grow the process without limit.

**The public `/id` command** replies to anyone with their own numeric id and nothing else. It exists so that people can be added to `ALLOWED_USERS` or the admin lists. It reveals nothing about other users, is not rate-limited and is not counted.

## Cost guards and rate-limit exemptions

Every message can spend provider quota, so three guards bound the cost, and none of them replaces the others: the allow-list (who may ask), the per-user rate limit (how often) and the output-token caps (how much one answer may cost). A request made in long mode takes `LONG_MODE_COST` slots of the rate limit instead of one, and every Groq and Gemini call has an output-token cap per mode (`LONG_MODE_MAX_TOKENS`, `GEMINI_*_MAX_TOKENS`).

**Exempt ids.** `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` and `RATE_LIMIT_EXEMPT_BALE_IDS` (and the admin ids) skip the rate limiter and nothing else. The allow-list and the ban list still apply to them, their usage is still counted for the admin panel, and the output caps still apply, so each of their requests has a bounded cost. The number of requests is no longer bounded, though: an exempt id is a bearer credential for unlimited request volume, in the same sense as an admin id. List only accounts you control and protect them with two-step verification. The ids are never logged at startup, and `/admin settings` shows only how many there are per platform, never the ids. The lists can be changed only through the environment, not from the panel.

## If a secret was exposed

Revoke and regenerate it at the provider right away: BotFather (Telegram or Bale), Groq, Google AI Studio, or Tavily. Deleting a commit is not enough, because the old value stays in the Git history.

## Deployment checklist

- Set `ALLOWED_USERS` on every public deployment; each message consumes provider quota.
- Set `ADMIN_TELEGRAM_IDS` / `ADMIN_BALE_IDS` only to accounts you control, or leave them empty to keep the admin panel off.
- Leave `RATE_LIMIT_EXEMPT_TELEGRAM_IDS` / `RATE_LIMIT_EXEMPT_BALE_IDS` empty unless you need them, and list only accounts you control. Keep the output-token caps finite (the defaults are generous on purpose).
- Keep `.env` out of version control (it is in `.gitignore`).
- Do not add tools that act on the outside world without further hardening. Page text is treated as untrusted data, but it is still model input.
