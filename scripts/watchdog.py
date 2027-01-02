"""External watchdog, run by .github/workflows/watchdog.yml (not by the bot).

Checks the bot's /healthz; when it stays down, asks Render for a new deploy through the
deploy hook; when it is up, switches the cron-job.org keep-alive back on if it was disabled.
The repository's Actions logs are public, so no URL, key or exception text is ever printed.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

ATTEMPTS = 4
GAP_SECONDS = 45
TIMEOUT_SECONDS = 60
COOLDOWN_SECONDS = 3600    # at most one automatic redeploy per hour (build minutes are limited)
CRON_EVERY_SECONDS = 3600  # cron-job.org allows 100 API calls a day
CRON_API = "https://api.cron-job.org/jobs/"


def fetch(url, method="GET", headers=None, body=None):
    """``(status, body bytes)``; status 0 when nothing answered."""
    try:
        request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read(100_000)
    except urllib.error.HTTPError as error:
        return error.code, b""
    except Exception as error:
        print(f"request failed: {type(error).__name__}")
        return 0, b""


def check(url, fetch, sleep):
    """``"up"``, ``"down"`` (no answer or 5xx every time) or ``"odd"`` (anything else: a wrong address)."""
    for attempt in range(1, ATTEMPTS + 1):
        status, _ = fetch(url)
        print(f"check {attempt}/{ATTEMPTS}: HTTP {status}")
        if status == 200:
            return "up"
        if status and status < 500:
            return "odd"
        if attempt < ATTEMPTS:
            sleep(GAP_SECONDS)
    return "down"


def redeploy(hook, fetch, state, now):
    if not hook.startswith("https://"):
        print("::error::RENDER_DEPLOY_HOOK_URL is not set (or is not https)")
        return False
    status, _ = fetch(hook, method="POST")
    if not 200 <= status < 300:
        print(f"::error::the deploy hook answered HTTP {status}")
        return False
    state["deployed_at"] = now
    print("a redeploy was requested")
    return True


def enable_cron(key, job, fetch):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    status, body = fetch(CRON_API + job, headers=headers)
    try:
        details = json.loads(body)["jobDetails"]
        enabled = (details[0] if isinstance(details, list) else details)["enabled"]
    except (ValueError, KeyError, IndexError, TypeError):
        print(f"::warning::cron-job.org could not be read (HTTP {status}); check the key and the job id")
        return
    if enabled:
        print("cron-job: enabled")
        return
    status, _ = fetch(CRON_API + job, method="PATCH", headers=headers, body=b'{"job":{"enabled":true}}')
    print("cron-job: switched back on" if status == 200 else f"::warning::cron-job could not be enabled (HTTP {status})")


def run(env, state, fetch=fetch, sleep=time.sleep, now=None):
    """One round. Returns the exit code; a failed run makes GitHub send the owner an email."""
    now = time.time() if now is None else now
    url, hook, key, job = (env.get(name, "").strip() for name in
                           ("BOT_URL", "RENDER_DEPLOY_HOOK_URL", "CRONJOB_API_KEY", "CRONJOB_JOB_ID"))
    manual = env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    print(f"set: BOT_URL={bool(url)} deploy hook={bool(hook)} cron-job={bool(key and job)}")
    if manual and env.get("REDEPLOY_NOW") == "true":
        return 0 if redeploy(hook, fetch, state, now) else 1
    if not url:
        print("::warning::BOT_URL is not set; nothing to watch")
        return 0
    if not url.startswith("https://"):
        print("::error::BOT_URL must start with https://")
        return 1
    result = check(url.rstrip("/") + "/healthz", fetch, sleep)
    if result == "odd":
        print("::error::unexpected answer; check BOT_URL (no redeploy)")
        return 1
    if result == "down":
        state["was_down"] = True
        if now - state.get("deployed_at", 0) < COOLDOWN_SECONDS:
            print("::warning::still down; a redeploy was already requested within the last hour")
            return 0
        if redeploy(hook, fetch, state, now):
            print("::error::the bot was down, so a redeploy was requested")
        return 1
    recovered = state.pop("was_down", False)
    if key and job.isdigit() and (manual or recovered or now - state.get("cron_checked_at", 0) >= CRON_EVERY_SECONDS):
        state["cron_checked_at"] = now
        enable_cron(key, job, fetch)
    return 0


def main(path="watchdog-state.json"):
    try:
        with open(path, encoding="utf-8") as file:
            state = dict(json.load(file))
    except (OSError, ValueError, TypeError):
        state = {}
    try:
        return run(os.environ, state)
    finally:
        with open(path, "w", encoding="utf-8") as file:
            json.dump(state, file)


if __name__ == "__main__":
    sys.exit(main())
