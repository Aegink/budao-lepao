"""Loopback HTTP release checks with a fake checker; never external networking."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from web_console import BUILD_FILES, ConsoleState, create_server


SNAPSHOT = {"status": "update_available", "current_version": "3.0.0-rc.1",
            "latest_version": "3.0.0", "checked_at": "2026-11-28T00:00:00+00:00",
            "release_url": "https://github.com/xiyuchengxu/budao-lepao/releases/tag/v3.0.0",
            "download_url": "https://github.com/xiyuchengxu/budao-lepao/releases/download/v3.0.0/release.zip",
            "notes": "公开版本说明；不会改动本地代码。"}


class WebUpdateAPITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = Path(self.temporary.name)
        self.state = ConsoleState(self.project, popen_factory=self.forbidden_process)
        self.server = create_server(self.project, port=0, state=self.state)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    @staticmethod
    def forbidden_process(*_args, **_kwargs):
        raise AssertionError("release checks must never start an application or updater")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.state.close()
        self.temporary.cleanup()

    def request(self, method, path, body=None, *, token=True, origin=True, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        options = dict(headers or {})
        payload = None
        if method == "POST":
            payload = json.dumps({} if body is None else body)
            options.setdefault("Content-Type", "application/json")
            if token:
                options.setdefault("X-Console-Token", self.state.token)
            if origin:
                options.setdefault("Origin", "http://127.0.0.1:%d" % self.port)
        connection.request(method, path, body=payload, headers=options)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def test_bootstrap_is_cached_read_and_polling_never_checks_the_network(self):
        with patch("project_updates.get_update_status", return_value=SNAPSHOT) as read, \
                patch("project_updates.check_for_updates", side_effect=AssertionError("GET cannot request a release")) as check:
            status, bootstrap = self.request("GET", "/api/bootstrap")
            self.assertEqual(status, 200)
            self.assertEqual(bootstrap["update"], SNAPSHOT)
            for path in ("/api/status", "/api/status?after=0", "/health"):
                self.assertEqual(self.request("GET", path)[0], 200)
            read.assert_called_once_with()
            check.assert_not_called()
        self.assertIn("project_updates.py", BUILD_FILES)
        self.assertFalse(self.state.config_path.exists())
        self.assertIsNone(self.state.job)

    def test_explicit_authenticated_post_returns_only_checker_snapshot_without_mutating_project(self):
        original = dict(self.state.config)
        with patch("project_updates.check_for_updates", return_value=SNAPSHOT) as check:
            status, response = self.request("POST", "/api/update-check")
            self.assertEqual(status, 200)
            self.assertEqual(response, {"ok": True, "update": SNAPSHOT})
            check.assert_called_once_with()
        self.assertEqual(self.state.config, original)
        self.assertFalse(self.state.config_path.exists())
        self.assertIsNone(self.state.job)

    def test_token_origin_host_and_unknown_parameters_are_checked_before_network(self):
        cases = ((dict(token=False), 403), (dict(origin=False), 403),
                 (dict(headers={"X-Console-Token": "incorrect"}), 403),
                 (dict(headers={"Origin": "https://attacker.invalid"}), 403),
                 (dict(headers={"Host": "attacker.invalid"}), 403),
                 (dict(body={"url": "https://attacker.invalid"}), 400),
                 (dict(body={"token": "private-token"}), 400),
                 (dict(body={"force": True}), 400))
        with patch("project_updates.check_for_updates") as check:
            for options, expected in cases:
                with self.subTest(options=options):
                    self.assertEqual(self.request("POST", "/api/update-check", **options)[0], expected)
            self.assertEqual(self.request("GET", "/api/update-check")[0], 404)
            check.assert_not_called()

    def test_slow_release_request_does_not_hold_the_control_state_lock(self):
        entered, release = threading.Event(), threading.Event()
        result = []

        def check():
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release checker")
            return SNAPSHOT

        with patch("project_updates.check_for_updates", side_effect=check):
            requester = threading.Thread(target=lambda: result.append(self.request("POST", "/api/update-check")), daemon=True)
            requester.start()
            self.assertTrue(entered.wait(1))
            try:
                self.assertEqual(self.request("GET", "/api/status")[0], 200)
                self.state.save_config({"cadence_spm": 130})
            finally:
                release.set()
                requester.join(timeout=2)
        self.assertEqual(result[0][0], 200)
        self.assertEqual(result[0][1]["update"], SNAPSHOT)

    def test_unavailable_release_is_reported_without_affecting_running_controls(self):
        unavailable = dict(SNAPSHOT, status="unavailable", latest_version=None,
                           release_url=None, download_url=None, notes="发布检查暂不可用")
        with patch("project_updates.check_for_updates", return_value=unavailable):
            status, response = self.request("POST", "/api/update-check")
        self.assertEqual(status, 200)
        self.assertEqual(response["update"]["status"], "unavailable")
        self.assertEqual(self.state.snapshot()["job"]["status"], "idle")


if __name__ == "__main__":
    unittest.main()
