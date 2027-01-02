import contextlib
import io
import json
import unittest

from scripts import watchdog

ENV = {"BOT_URL": "https://bot.example", "RENDER_DEPLOY_HOOK_URL": "https://hook.example/SECRET",
       "CRONJOB_API_KEY": "SECRETKEY", "CRONJOB_JOB_ID": "42"}


class WatchdogTest(unittest.TestCase):
    def run_once(self, health, state=None, env=None, now=100_000, enabled=True, hook=200):
        calls, self.out = [], io.StringIO()

        def fetch(url, method="GET", headers=None, body=None):
            calls.append((method, url))
            if "hook" in url:
                return hook, b""
            if "cron-job" in url:
                return 200, json.dumps({"jobDetails": {"enabled": enabled}}).encode()
            return health, b""

        self.state = {} if state is None else state
        with contextlib.redirect_stdout(self.out):
            code = watchdog.run(ENV if env is None else env, self.state, fetch, lambda s: None, now)
        self.assertNotIn("SECRET", self.out.getvalue())
        return code, calls

    def methods(self, calls, part):
        return [method for method, url in calls if part in url]

    def test_down_redeploys_once_then_waits_an_hour(self):
        code, calls = self.run_once(503)
        self.assertEqual((code, self.methods(calls, "hook")), (1, ["POST"]))
        self.assertEqual(len(self.methods(calls, "healthz")), watchdog.ATTEMPTS)
        code, calls = self.run_once(503, self.state, now=100_600)
        self.assertEqual((code, self.methods(calls, "hook")), (0, []))
        self.assertEqual(self.methods(self.run_once(0, self.state, now=103_601)[1], "hook"), ["POST"])

    def test_a_failed_hook_is_tried_again(self):
        self.assertEqual(self.run_once(503, hook=500)[0], 1)
        self.assertNotIn("deployed_at", self.state)

    def test_wrong_address_does_not_redeploy(self):
        code, calls = self.run_once(404)
        self.assertEqual((code, self.methods(calls, "hook")), (1, []))

    def test_disabled_cron_is_enabled_and_api_use_is_limited(self):
        code, calls = self.run_once(200, enabled=False)
        self.assertEqual((code, self.methods(calls, "cron-job")), (0, ["GET", "PATCH"]))
        self.assertEqual(self.methods(self.run_once(200, self.state, now=100_600)[1], "cron-job"), [])
        self.state["was_down"] = True
        self.assertEqual(self.methods(self.run_once(200, self.state, now=100_700)[1], "cron-job"), ["GET"])

    def test_manual_redeploy_and_missing_setup(self):
        env = dict(ENV, GITHUB_EVENT_NAME="workflow_dispatch", REDEPLOY_NOW="true")
        self.assertEqual(self.run_once(200, env=env)[1], [("POST", ENV["RENDER_DEPLOY_HOOK_URL"])])
        self.assertEqual(self.run_once(200, env={}), (0, []))
