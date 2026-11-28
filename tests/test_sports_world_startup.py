"""Native start confirmation and delayed real metrics, without any devices."""
import subprocess
import unittest
from unittest.mock import Mock, patch

import campus_run
import sports_world
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import offset_meters
from sports_world import SportsWorldController, UIElement
from sports_world_route import PreparedRoute, RoutePoint


HOME = SPORTS_WORLD.package + "/.mvi.home.HomeActivity"
RUN = SPORTS_WORLD.package + "/.mvi.run.RunRandomActivity"
LOGIN = SPORTS_WORLD.package + "/.mvi.login.LoginActivity"
ORIGIN = (31.6, 120.5)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.callbacks = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 100:
            raise AssertionError("startup exceeded virtual deadline")
        for callback in tuple(self.callbacks):
            callback()


class NativeReader:
    def __init__(self, clock, *, stage="home", native_after=2, metrics_at=40):
        self.clock = clock
        self.stage = stage
        self.native_after = native_after
        self.metrics_at = metrics_at
        self.clicked_at = 0 if stage == "run" else None
        self.actions = []
        self.timeouts = []
        self.metric_reads = []
        self.counter = 0
        self.login_at = None
        self.tap_timeout = False
        self.native_error = False
        self.stay_home = False
        self.permission_blocked = False
        self.last_read_issue = "缺少真实公里或用时读数"

    def top_activity(self, timeout=None):
        self.timeouts.append(timeout)
        if self.login_at is not None and self.clock.now >= self.login_at:
            return LOGIN
        return {"home": HOME, "run": RUN, "paused": RUN, "login": LOGIN}[self.stage]

    def recording_status(self, timeout=None):
        self.timeouts.append(timeout)
        if self.native_error:
            self.clock.sleep(timeout)
            raise subprocess.TimeoutExpired("native-status", timeout)
        if self.stage == "paused":
            return "paused"
        return ("running" if self.stage == "run" and self.clicked_at is not None
                and self.clock.now - self.clicked_at + 1e-8 >= self.native_after else "unknown")

    def ui_nodes(self):
        if self.stage != "home":
            raise AssertionError("running startup must not wait for UIAutomator")
        nodes = [UIElement("学校要求", SPORTS_WORLD.package + ":id/tvTarget", (0, 0, 100, 100)),
                 UIElement("", SPORTS_WORLD.package + ":id/img_start_btn", (20, 30, 120, 130))]
        if self.permission_blocked:
            nodes.append(UIElement("开启运动权限"))
        return nodes

    def ocr_nodes(self):
        raise AssertionError("native startup must not synchronously run OCR")

    def run_controls(self, timeout=None):
        self.timeouts.append(timeout)
        return [UIElement("", SPORTS_WORLD.package + ":id/run_keep", (30, 40, 130, 140))]

    def _bounded_shell(self, *args, timeout):
        self.timeouts.append(timeout)
        self.actions.append(args)
        if not self.stay_home:
            self.stage = "run"
            self.clicked_at = self.clock.now
        if self.tap_timeout:
            raise subprocess.TimeoutExpired("tap-receipt", timeout)
        return ""

    def read_state(self):
        self.metric_reads.append(self.clock.now)
        if self.clock.now < self.metrics_at:
            return None
        self.last_read_issue = None
        return RunState(distance_m=0, elapsed_s=max(1, int(self.clock.now)),
                        punched=self.counter, control="暂停")


class NativeStartupTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.patch = patch.object(sports_world, "time", self.clock)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def controller(self, **options):
        reader = NativeReader(self.clock, **options)
        controller = SportsWorldController(Mock(), reader, log=Mock())
        return controller, reader

    def test_button_then_two_second_native_running_needs_no_ocr_or_metric_caption(self):
        controller, reader = self.controller(metrics_at=50)
        self.assertIsNone(controller.start())
        self.assertAlmostEqual(self.clock.now, 2, places=5)
        self.assertEqual(reader.actions, [("input", "tap", "70", "80")])
        self.assertEqual(reader.metric_reads, [])
        self.assertTrue(all(timeout is not None and 0 < timeout <= 2 for timeout in reader.timeouts))

    def test_existing_native_run_returns_without_go_ui_dump_or_ocr(self):
        controller, reader = self.controller(stage="run", native_after=0)
        self.assertIsNone(controller.start())
        self.assertEqual(reader.actions, [])
        self.assertEqual(reader.metric_reads, [])

    def test_second_start_after_acknowledged_running_does_not_repeat_go(self):
        controller, reader = self.controller()
        controller.start()
        controller.start()
        self.assertEqual(len(reader.actions), 1)

    def test_unknown_existing_run_waits_bounded_without_ever_clicking_go(self):
        controller, reader = self.controller(stage="run", native_after=1000)
        with self.assertRaisesRegex(RuntimeError, "30 秒内未确认.*原生"):
            controller.start()
        self.assertLessEqual(self.clock.now, 30.1)
        self.assertEqual(reader.actions, [])
        self.assertEqual(reader.metric_reads, [])

    def test_staying_home_after_go_fails_after_one_attempt(self):
        controller, reader = self.controller()
        reader.stay_home = True
        with self.assertRaisesRegex(RuntimeError, "仍在准备页"):
            controller.start()
        self.assertLessEqual(self.clock.now, 30.1)
        self.assertEqual(len(reader.actions), 1)

    def test_permission_blocker_prevents_any_start_attempt(self):
        controller, reader = self.controller()
        reader.permission_blocked = True
        with self.assertRaisesRegex(RuntimeError, "准备完成"):
            controller.start()
        self.assertEqual(reader.actions, [])

    def test_return_to_login_is_not_retried(self):
        controller, reader = self.controller()
        reader.login_at = 1
        with self.assertRaisesRegex(RuntimeError, "登录"):
            controller.start()
        self.assertEqual(len(reader.actions), 1)
        self.assertLess(self.clock.now, 2)

    def test_system_permission_page_after_start_is_reported_without_another_tap(self):
        controller, reader = self.controller()
        original_top = reader.top_activity
        reader.top_activity = lambda timeout=None: (
            "com.android.permissioncontroller/.permission.ui.GrantPermissionsActivity"
            if self.clock.now >= 1 else original_top(timeout))
        with self.assertRaisesRegex(RuntimeError, "系统权限页面"):
            controller.start()
        self.assertEqual(len(reader.actions), 1)
        self.assertLess(self.clock.now, 2)

    def test_paused_record_uses_native_resume_control_once(self):
        controller, reader = self.controller(stage="paused")
        controller.start()
        self.assertEqual(reader.actions, [("input", "tap", "80", "90")])
        self.assertEqual(reader.metric_reads, [])

    def test_timed_out_tap_receipt_is_followed_by_state_checks_not_another_tap(self):
        controller, reader = self.controller()
        reader.tap_timeout = True
        self.assertIsNone(controller.start())
        self.assertEqual(len(reader.actions), 1)
        self.assertEqual(reader.metric_reads, [])

    def test_native_adb_errors_and_cancellation_are_bounded_without_duplicate_start(self):
        controller, reader = self.controller(stage="run")
        reader.native_error = True
        with self.assertRaisesRegex(RuntimeError, "30 秒内未确认"):
            controller.start()
        self.assertLessEqual(self.clock.now, 32.2)  # Initial bounded 2s probe plus native phase.
        self.assertEqual(reader.actions, [])
        self.clock.now = 0
        controller, reader = self.controller()
        flag = {"stop": False}
        controller.stop_requested = lambda: flag["stop"]
        self.clock.callbacks.append(lambda: flag.update(stop=True))
        with self.assertRaises(KeyboardInterrupt):
            controller.start()
        self.assertEqual(len(reader.actions), 1)
        self.assertLess(self.clock.now, 1)

    def test_late_native_success_does_not_get_accepted_after_the_phase_deadline(self):
        controller, reader = self.controller()

        def very_late_status(timeout=None):
            self.clock.now += 31
            return "running"

        reader.recording_status = very_late_status
        with self.assertRaisesRegex(RuntimeError, "迟于等待预算"):
            controller.start()
        self.assertEqual(len(reader.actions), 1)
        self.assertEqual(reader.metric_reads, [])


class MetricsReady(Exception):
    pass


class PassiveWatcher:
    def __init__(self, read_fn, clock):
        self.read_fn, self.clock = read_fn, clock
        self.latest, self.stamp, self.fatal = None, 0.0, None
        self.start_count = self.stop_count = 0

    def poll(self):
        if self.stop_count:
            return
        try:
            self.latest = self.read_fn()
            if self.latest is not None:
                self.stamp = self.clock.now
        except KeyboardInterrupt:
            return
        except Exception as exc:
            self.latest = None
            self.fatal = str(exc)

    def start(self):
        self.start_count += 1
        self.clock.callbacks.append(self.poll)
        self.poll()

    def stop(self):
        self.stop_count += 1


class RunnerStartupTests(unittest.TestCase):
    def fixture(self, *, metrics_at=42, existing=False, counter=0):
        clock = Clock()
        reader = NativeReader(clock, stage="run" if existing else "home",
                              native_after=0 if existing else 2, metrics_at=metrics_at)
        reader.counter = counter
        client = Mock()
        client.gps_status.return_value = {"location": ORIGIN}
        client.adb_shell.return_value = RUN if existing else HOME
        feeder = Mock()
        feeder.start.side_effect = MetricsReady("real metrics ready before any movement")
        points = tuple(RoutePoint("point-%d" % index, *offset_meters(*ORIGIN, north, east), index == 0)
                       for index, (north, east) in enumerate(((100, 0), (150, 100), (-150, 100), (50, -150), (-100, -100))))
        route = PreparedRoute(ORIGIN, points, (1080, 1920), ((0, -2), (2, 0)))
        holder = {}

        def watcher_factory(read_fn, **_options):
            holder["watcher"] = PassiveWatcher(read_fn, clock)
            return holder["watcher"]

        patches = (patch.object(campus_run, "time", clock), patch.object(sports_world, "time", clock),
                   patch.object(campus_run, "SportsWorldReader", return_value=reader),
                   patch.object(campus_run, "StepFeeder", return_value=feeder),
                   patch.object(campus_run, "StateWatcher", side_effect=watcher_factory))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        logs = []
        runner = campus_run.CampusRunner(client, 6, 2.05, 3, app="sports-world", route=route,
                                         legacy_simulation=True, sensor_mode="shake", auto_start=True, watcher=True, log=logs.append)
        return runner, clock, reader, client, feeder, holder["watcher"], logs

    def test_two_second_native_start_and_post_thirty_second_metrics_use_one_watcher_and_one_go(self):
        runner, clock, reader, client, feeder, watcher, logs = self.fixture(metrics_at=42)
        with self.assertRaises(MetricsReady):
            runner.run()
        self.assertGreaterEqual(clock.now, 42)
        self.assertLess(clock.now, 43)
        self.assertEqual(watcher.start_count, 1)
        self.assertEqual(watcher.stop_count, 1)
        self.assertEqual(len(reader.actions), 1)
        self.assertGreaterEqual(min(reader.metric_reads), 2)
        self.assertTrue(any("启动读数等待 30/60" in line for line in logs))
        feeder.start.assert_called_once_with()
        feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_metrics_timeout_is_finite_and_never_starts_gps_or_cadence(self):
        runner, clock, reader, client, feeder, watcher, logs = self.fixture(metrics_at=1000)
        with self.assertRaisesRegex(RuntimeError, "60 秒.*App 可能已在记录.*缺少真实公里或用时"):
            runner.run()
        self.assertAlmostEqual(clock.now, 62, places=4)
        self.assertEqual(len(reader.actions), 1)
        self.assertEqual((watcher.start_count, watcher.stop_count), (1, 1))
        feeder.start.assert_not_called()
        feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()
        self.assertFalse(runner._recording_seen)

    def test_metrics_that_arrive_after_the_sixty_second_phase_are_not_used(self):
        runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=63)
        with self.assertRaisesRegex(RuntimeError, "60 秒"):
            runner.run()
        self.assertLess(clock.now, 63)
        feeder.start.assert_not_called()
        client.set_wgs84.assert_not_called()
        self.assertEqual(len(reader.actions), 1)

    def test_confirmed_record_exit_stops_startup_immediately_without_waiting_sixty_seconds(self):
        for issue in ("已连续确认回到校园跑准备页", "已连续确认跑步结束页面", "已连续确认返回登录页"):
            with self.subTest(issue=issue):
                runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=1000)

                def exit_record():
                    if clock.now >= 40:
                        reader.last_read_terminal_issue = issue

                clock.callbacks.append(exit_record)
                with self.assertRaisesRegex(RuntimeError, "记录已退出.*" + issue):
                    runner.run()
                self.assertGreaterEqual(clock.now, 40)
                self.assertLess(clock.now, 40.6)
                self.assertEqual(len(reader.actions), 1)
                self.assertEqual((watcher.start_count, watcher.stop_count), (1, 1))
                feeder.start.assert_not_called()
                feeder.stop.assert_called_once_with()
                client.set_wgs84.assert_not_called()

    def test_absent_empty_or_mock_terminal_attribute_does_not_false_stop_late_metrics(self):
        for marker in (None, "", "  ", Mock(name="unconfigured_terminal_issue")):
            with self.subTest(marker=marker):
                runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=42)
                reader.last_read_terminal_issue = marker
                with self.assertRaises(MetricsReady):
                    runner.run()
                self.assertGreaterEqual(clock.now, 42)
                self.assertEqual(len(reader.actions), 1)
                feeder.start.assert_called_once_with()
                client.set_wgs84.assert_not_called()

    def test_one_transient_page_miss_without_confirmed_terminal_signal_can_recover(self):
        runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=42)
        real_read = reader.read_state

        def transient_home():
            if 20 <= clock.now < 20.5:
                reader.last_read_issue = "单次读到准备页，尚未确认记录退出"
                reader.last_read_terminal_issue = None
                return None
            return real_read()

        reader.read_state = transient_home
        with self.assertRaises(MetricsReady):
            runner.run()
        self.assertGreaterEqual(clock.now, 42)
        self.assertEqual(len(reader.actions), 1)
        feeder.start.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_cancellation_while_waiting_real_metrics_never_repeats_go_or_starts_outputs(self):
        runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=1000)
        runner.stop_requested = lambda: clock.now >= 10
        runner.app_controller.stop_requested = runner.stop_requested
        with self.assertRaises(KeyboardInterrupt):
            runner.run()
        self.assertLess(clock.now, 11)
        self.assertEqual(len(reader.actions), 1)
        self.assertEqual((watcher.start_count, watcher.stop_count), (1, 1))
        feeder.start.assert_not_called()
        client.set_wgs84.assert_not_called()

    def test_existing_native_record_with_initial_nonzero_count_is_rejected_without_go(self):
        runner, clock, reader, client, feeder, watcher, _ = self.fixture(metrics_at=0, existing=True, counter=1)
        with self.assertRaisesRegex(RuntimeError, "从打卡计数0开始"):
            runner.run()
        self.assertEqual(reader.actions, [])
        self.assertEqual((watcher.start_count, watcher.stop_count), (1, 1))
        feeder.start.assert_not_called()
        client.set_wgs84.assert_not_called()


if __name__ == "__main__":
    unittest.main()
