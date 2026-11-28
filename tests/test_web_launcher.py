"""Offline launcher identity and race checks; no real listener or child app."""
from __future__ import annotations

import io
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch
import urllib.error

import web_launcher as launcher


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class PrepareLaunchTests(unittest.TestCase):
    def setUp(self):
        self.project = Path(__file__).resolve().parents[1]
        self.clock = FakeClock()
        self.client = Mock()

    def health(self, *, build="old-build", pid=101, **changes):
        result = {"ok": True, "app": launcher.console.CONSOLE_ID,
                  "api_version": launcher.console.API_VERSION, "build_id": build,
                  "project_path": str(self.project), "pid": pid}
        result.update(changes)
        return result

    def session(self, health=None, status="idle", **changes):
        result = {**(self.health() if health is None else health),
                  "token": "old-session-token", "status": {"job": {"status": status}}}
        result.update(changes)
        return result

    def prepare(self):
        return launcher.prepare_launch(self.client, self.project, build_id="new-build",
                                       clock=self.clock, sleep=self.clock.sleep)

    def assert_no_post(self):
        self.assertFalse(any(item.kwargs.get("data") is not None
                             for item in self.client.request.call_args_list))

    def test_no_listener_starts_new_service(self):
        self.client.request.side_effect = ConnectionRefusedError("no listener")
        self.assertEqual(self.prepare(), "start")
        self.client.request.assert_called_once_with("/health")

    def test_same_project_same_build_reuses_without_bootstrap_or_post(self):
        self.client.request.return_value = self.health(build="new-build")
        self.assertEqual(self.prepare(), "reuse")
        self.client.request.assert_called_once_with("/health")

    def test_old_idle_instance_shuts_down_with_its_token_then_allows_start(self):
        self.client.request.side_effect = [self.health(), self.session(), {"ok": True},
                                           ConnectionRefusedError("closed")]
        self.assertEqual(self.prepare(), "start")
        self.assertEqual(self.client.request.call_args_list, [
            call("/health"), call("/api/bootstrap"),
            call("/api/shutdown", data={}, token="old-session-token"), call("/health"),
        ])

    def test_old_finished_job_states_allow_graceful_replacement(self):
        for status in ("completed", "failed", "stopped"):
            with self.subTest(status=status):
                self.client.reset_mock()
                self.client.request.side_effect = [self.health(), self.session(status=status),
                                                   {"ok": True}, ConnectionRefusedError("closed")]
                self.assertEqual(self.prepare(), "start")
                self.assertEqual(self.client.request.call_args_list[2],
                                 call("/api/shutdown", data={}, token="old-session-token"))

    def test_old_active_instance_is_preserved_without_post(self):
        for status in ("starting", "running", "stopping"):
            with self.subTest(status=status):
                self.client.reset_mock()
                self.client.request.side_effect = [self.health(), self.session(status=status)]
                with self.assertRaisesRegex(launcher.LauncherError, "任务"):
                    self.prepare()
                self.assert_no_post()

    def test_other_project_legacy_and_unknown_services_are_never_posted_to(self):
        variants = [self.health(project_path=str(self.project / "another-checkout")),
                    {"ok": True, "app": launcher.console.CONSOLE_ID},
                    self.health(app="unrelated-service")]
        for health in variants:
            with self.subTest(health=health):
                self.client.reset_mock()
                self.client.request.side_effect = None
                self.client.request.return_value = health
                with self.assertRaises(launcher.LauncherError):
                    self.prepare()
                self.client.request.assert_called_once_with("/health")
                self.assert_no_post()

    def test_health_and_bootstrap_identity_disagreement_never_posts(self):
        for field, value in (("pid", 202), ("build_id", "different-build"),
                             ("api_version", launcher.console.API_VERSION + 1),
                             ("project_path", str(self.project / "other"))):
            with self.subTest(field=field):
                self.client.reset_mock()
                session = self.session()
                session[field] = value
                self.client.request.side_effect = [self.health(), session]
                with self.assertRaisesRegex(launcher.LauncherError, "身份"):
                    self.prepare()
                self.assert_no_post()

    def test_missing_session_token_never_posts(self):
        for token in (None, "", 7):
            with self.subTest(token=token):
                self.client.reset_mock()
                self.client.request.side_effect = [self.health(), self.session(token=token)]
                with self.assertRaises(launcher.LauncherError):
                    self.prepare()
                self.assert_no_post()

    def test_unknown_or_malformed_job_status_never_posts(self):
        for status in (None, [], {}, {"job": None}, {"job": []},
                       {"job": {}}, {"job": {"status": "unrecognized"}},
                       {"job": {"status": None}}, {"job": {"status": []}}):
            with self.subTest(status=status):
                self.client.reset_mock()
                session = self.session()
                session["status"] = status
                self.client.request.side_effect = [self.health(), session]
                with self.assertRaises(launcher.LauncherError):
                    self.prepare()
                self.assert_no_post()

    def test_shutdown_rechecks_busy_state_and_keeps_new_job(self):
        self.client.request.side_effect = [self.health(), self.session(),
                                           launcher.ConsoleHTTPError(409, "now busy")]
        with self.assertRaisesRegex(launcher.LauncherError, "新任务"):
            self.prepare()
        self.assertEqual(self.client.request.call_count, 3)

    def test_concurrent_launcher_replacement_is_reused(self):
        self.client.request.side_effect = [self.health(), self.session(), {"ok": True},
                                           self.health(build="new-build", pid=202)]
        self.assertEqual(self.prepare(), "reuse")
        self.assertEqual(self.client.request.call_count, 4)

    def test_already_shutting_down_instance_can_be_replaced_by_concurrent_launcher(self):
        self.client.request.side_effect = [self.health(), self.session(),
                                           launcher.ConsoleHTTPError(503, "closing"),
                                           self.health(build="new-build", pid=202)]
        self.assertEqual(self.prepare(), "reuse")

    def test_different_outdated_replacement_is_not_shutdown_again(self):
        self.client.request.side_effect = [self.health(), self.session(), {"ok": True},
                                           self.health(build="third-build", pid=202)]
        with self.assertRaisesRegex(launcher.LauncherError, "接管"):
            self.prepare()
        self.assertEqual(sum(item.args[0] == "/api/shutdown"
                             for item in self.client.request.call_args_list), 1)

    def test_shutdown_timeout_is_bounded_and_does_not_start_duplicate(self):
        def request(path, **kwargs):
            if path == "/api/bootstrap":
                return self.session()
            if path == "/api/shutdown":
                return {"ok": True}
            return self.health()

        self.client.request.side_effect = request
        with self.assertRaisesRegex(launcher.LauncherError, "尚未退出"):
            self.prepare()
        self.assertGreater(self.clock.now, 7.0)
        self.assertLessEqual(self.clock.now, 8.1)
        self.assertLessEqual(self.client.request.call_count, 83)


class LauncherMainTests(unittest.TestCase):
    def setUp(self):
        self.output = patch("sys.stdout", new_callable=io.StringIO)
        self.output.start()
        self.addCleanup(self.output.stop)
        self.client_factory = patch.object(launcher, "ConsoleClient")
        self.client = self.client_factory.start().return_value
        self.addCleanup(self.client_factory.stop)
        self.build = patch.object(launcher.console, "source_build_id", return_value="new-build")
        self.build.start()
        self.addCleanup(self.build.stop)
        self.prepare_patch = patch.object(launcher, "prepare_launch")
        self.prepare = self.prepare_patch.start()
        self.addCleanup(self.prepare_patch.stop)
        self.create_patch = patch.object(launcher.console, "create_server")
        self.create = self.create_patch.start()
        self.addCleanup(self.create_patch.stop)
        self.serve_patch = patch.object(launcher.console, "serve_server", return_value=0)
        self.serve = self.serve_patch.start()
        self.addCleanup(self.serve_patch.stop)
        self.browser_patch = patch.object(launcher.webbrowser, "open")
        self.browser = self.browser_patch.start()
        self.addCleanup(self.browser_patch.stop)
        self.sleep_patch = patch.object(launcher.time, "sleep")
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def test_new_service_is_served_and_browser_choice_is_forwarded(self):
        self.prepare.return_value = "start"
        self.assertEqual(launcher.main(["--port", "8766", "--open-browser"]), 0)
        self.create.assert_called_once_with(host="127.0.0.1", port=8766)
        self.serve.assert_called_once_with(self.create.return_value, open_browser=True)
        self.browser.assert_not_called()

    def test_reuse_opens_browser_without_creating_service(self):
        self.prepare.return_value = "reuse"
        self.assertEqual(launcher.main(["--open-browser"]), 0)
        self.create.assert_not_called()
        self.serve.assert_not_called()
        self.browser.assert_called_once_with("http://127.0.0.1:8765")

    def test_bind_race_reprobes_and_reuses_winner_without_second_server(self):
        self.prepare.side_effect = ["start", "start", "reuse"]
        self.create.side_effect = OSError("port won by the other launcher")
        self.assertEqual(launcher.main(["--open-browser"]), 0)
        self.create.assert_called_once()
        self.assertEqual(self.prepare.call_count, 3)
        self.serve.assert_not_called()
        self.browser.assert_called_once_with("http://127.0.0.1:8765")

    def test_bind_race_with_unknown_listener_fails_without_browser(self):
        self.prepare.side_effect = ["start", launcher.LauncherError("unknown listener")]
        self.create.side_effect = OSError("occupied")
        self.assertEqual(launcher.main(["--open-browser"]), 2)
        self.serve.assert_not_called()
        self.browser.assert_not_called()

    def test_busy_service_fails_without_creating_service_or_opening_browser(self):
        self.prepare.side_effect = launcher.LauncherError("old service is busy")
        self.assertEqual(launcher.main(["--open-browser"]), 2)
        self.create.assert_not_called()
        self.serve.assert_not_called()
        self.browser.assert_not_called()


class ConsoleClientTests(unittest.TestCase):
    def setUp(self):
        self.client = launcher.ConsoleClient("http://127.0.0.1:8765")
        self.client.opener = Mock()

    def test_json_post_sends_origin_token_and_bounded_timeout(self):
        self.client.opener.open.return_value = io.BytesIO(b'{"ok": true}')
        self.assertEqual(self.client.request("/api/shutdown", data={}, token="session-token"), {"ok": True})
        request = self.client.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8765/api/shutdown")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"{}")
        self.assertEqual(request.get_header("Origin"), "http://127.0.0.1:8765")
        self.assertEqual(request.get_header("X-console-token"), "session-token")
        self.assertEqual(self.client.opener.open.call_args.kwargs["timeout"], 2.0)

    def test_http_busy_error_keeps_status_for_launcher(self):
        self.client.opener.open.side_effect = urllib.error.HTTPError(
            "http://127.0.0.1:8765/api/shutdown", 409, "Conflict", None, None)
        with self.assertRaises(launcher.ConsoleHTTPError) as caught:
            self.client.request("/api/shutdown", data={}, token="session-token")
        self.assertEqual(caught.exception.status, 409)

    def test_unrecognized_json_shape_is_rejected(self):
        for payload in (b"not json", b"[]", b"null"):
            with self.subTest(payload=payload):
                self.client.opener.open.return_value = io.BytesIO(payload)
                with self.assertRaises(launcher.LauncherError):
                    self.client.request("/health")

    def test_real_opener_disables_redirects_even_for_a_token_bearing_post(self):
        client = launcher.ConsoleClient("http://127.0.0.1:8765")
        handlers = [handler for handler in client.opener.handlers
                    if isinstance(handler, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(handlers), 1)
        request = urllib.request.Request("http://127.0.0.1:8765/api/shutdown", data=b"{}",
                                         headers={"X-Console-Token": "local-session-token"})
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.assertIsNone(handlers[0].redirect_request(
                    request, None, code, "redirect", {}, "https://elsewhere.invalid/"))


if __name__ == "__main__":
    unittest.main()
