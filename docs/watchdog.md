# Watchdog

`.github/workflows/watchdog.yml` runs `scripts/watchdog.py` on GitHub about every 10 minutes (GitHub may run it late).

- `/healthz` fails 4 times in a row (no answer or 5xx): a redeploy is requested, at most once an hour. That run is marked failed, so GitHub emails you.
- The bot is up: a disabled cron-job.org job is switched back on (checked hourly; the API allows 100 calls a day).

## Setup

Repository → Settings → Secrets and variables → Actions → New repository secret:

| Secret | Value |
|---|---|
| `BOT_URL` | the service address, `https://….onrender.com` |
| `RENDER_DEPLOY_HOOK_URL` | Render → the service → Settings → Deploy Hook |
| `CRONJOB_API_KEY` | cron-job.org → Settings → API keys (optional; do not restrict it by IP) |
| `CRONJOB_JOB_ID` | the number of the job, from its page address (optional) |

Then Actions → Watchdog → Run workflow. The log shows which secrets are set. Tick "Redeploy now" once to test the deploy hook.

Never put these values in the code or in a chat.
