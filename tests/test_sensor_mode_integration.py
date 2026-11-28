"""Production DI selection and non-recording lifecycle with fake transports only."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import campus_run
from campus_state import RunState
from project_info import VERSION
from tests.test_campus_road_planner import network, prepared
from tests.test_web_console import Factory, wait_for
from tools import offline_road_check
from web_console import BUILD_FILES, ConsoleError, ConsoleState, default_config, validate_config
from web_road_plans import build_road_plan, read_road_plan


PACKAGE = "com.zjwh.android_wh_physicalfitness"
HOME = "topResumedActivity: ActivityRecord{a u0 %s/.mvi.home.HomeActivity t1}" % PACKAGE
HISTORY = "topResumedActivity: ActivityRecord{a u0 %s/.mvi.run.RunHistoryDetailActivity t1}" % PACKAGE
RUN = "topResumedActivity: ActivityRecord{a u0 %s/.activity.run.RunRandomActivity t1}" % PACKAGE


class Clock:
    def __init__(self):
        self.now = 0.0
        self.callbacks = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        for callback in self.callbacks:
            callback()


class FakeFeeder:
    def __init__(self, clock, finish_at=.8):
        self.clock, self.finish_at = clock, finish_at
        self.fatal_error = None
        self.started = self.finished = self.restored = False
        self.steps = self.stop_count = 0
        clock.callbacks.append(self.tick)

    def tick(self):
        if self.started and self.finish_at is not None and self.clock.now >= self.finish_at:
            self.finished, self.steps = True, 8

    def start(self):
        self.started = True

    def stop(self):
        self.stop_count += 1
        self.restored = True


class SensorModeConfigTests(unittest.TestCase):
    def test_defaults_private_paths_and_existing_settings_migration(self):
        defaults = default_config()
        self.assertEqual((defaults["sensor_mode"], defaults["cadence_spm"]), ("shake", 130))
        self.assertEqual(defaults["apk_path"], "")
        self.assertEqual(defaults["road_path"], "data/campus-example.geojson")
        for value in (None, 45, 130, 200):
            self.assertEqual(validate_config({"cadence_spm": value})["cadence_spm"], value)
        for mode in (True, None, "fallback", [], {}):
            with self.subTest(mode=mode), self.assertRaises(ConsoleError):
                validate_config({"sensor_mode": mode})
        with tempfile.TemporaryDirectory() as folder:
            state = ConsoleState(folder)
            old = dict(state.config)
            old.pop("sensor_mode")
            old.pop("cadence_spm")
            old.update(apk_path="local.apk", road_path="private-roads.json")
            state.runtime_dir.mkdir()
            state.config_path.write_text(json.dumps(old), encoding="utf-8")
            loaded = ConsoleState(folder)
            self.assertEqual((loaded.config["sensor_mode"], loaded.config["cadence_spm"]), ("shake", 130))
            self.assertEqual(loaded.config["road_path"], "private-roads.json")
            loaded.save_config({"sensor_mode": "android-di", "cadence_spm": None})
            self.assertEqual(ConsoleState(folder).config["sensor_mode"], "android-di")
            self.assertIsNone(ConsoleState(folder).config["cadence_spm"])

    def test_bootstrap_and_nonrecord_commands_never_construct_sensor_feeders(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch("lepao.sensor_injection.AndroidSensorFeeder", side_effect=AssertionError("no sensors on GET")), \
                patch.object(campus_run, "StepFeeder", side_effect=AssertionError("no shake on GET")):
            state = ConsoleState(folder)
            self.assertEqual(state.bootstrap()["capabilities"]["cadence"]["channel"], "mumu-shake")
            state.save_config({"sensor_mode": "android-di"})
            bootstrap = state.bootstrap()
            self.assertEqual(bootstrap["capabilities"]["cadence"]["channel"], "android-data-injection")
            self.assertEqual(bootstrap["capabilities"]["cadence"]["reference_test"]["target_spm"], 130)
            self.assertEqual(bootstrap["project"]["version"], VERSION)
            self.assertEqual(bootstrap["project"]["license"], "MIT")
            for action in ("check", "read-state"):
                command = state.build_command(action, state.config)
                self.assertIn("--" + action, command)
                self.assertNotIn("--sensor-test", command)
            test_command = state.build_command("sensor-test", state.config)
            self.assertIn("--sensor-test", test_command)
            for forbidden in ("--auto-start", "--auto-finish", "--route", "--road-network", "--pace", "--start-lat"):
                self.assertNotIn(forbidden, test_command)
            self.assertEqual(test_command[test_command.index("--cadence-spm") + 1], "130")
            self.assertIn("lepao/android_sensor/classes.dex", BUILD_FILES)
            self.assertIn("lepao/android_sensor/manifest.json", BUILD_FILES)
            self.assertNotIn("data/tianping-campus.geojson", BUILD_FILES)

    def test_sensor_mode_changes_leave_geometry_hash_and_current_offline_snapshot_consistent(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            prepared().save(project / "route.json")
            (project / "roads.json").write_text(json.dumps(network()), encoding="utf-8")
            config = dict(default_config(), route_path="route.json", road_path="roads.json", cps=1, km=.1)
            config.pop("sensor_mode")  # Old cache provenance must remain usable.
            planned = build_road_plan(project, config)
            self.assertTrue(planned["available"], planned["error"])
            cache = project / ".webui" / "road-plan.json"
            original = cache.read_bytes()
            for mode, cadence in (("android-di", 130), ("shake", None)):
                current = dict(config, sensor_mode=mode, cadence_spm=cadence)
                preview = read_road_plan(project, current)
                self.assertTrue(preview["available"], preview["error"])
                self.assertEqual(preview["plan_sha256"], planned["plan_sha256"])
                self.assertEqual(preview["signature"], planned["signature"])
                self.assertEqual(preview["config"], current)
                plan, source = offline_road_check.load_plan(project_dir=project, cache=cache,
                                                          cadence_spm=cadence, sensor_mode=mode)
                self.assertEqual(source["config"]["sensor_mode"], mode)
                self.assertEqual(source["config"]["cadence_spm"], cadence)
                self.assertEqual(source["plan_sha256"], planned["plan_sha256"])
                self.assertEqual(cache.read_bytes(), original)

    def test_explicit_sensor_test_job_has_no_running_flags_and_uses_owned_stop_channel(self):
        with tempfile.TemporaryDirectory() as folder:
            factory = Factory()
            state = ConsoleState(folder, popen_factory=factory, stop_grace=.01)
            state.start_job("sensor-test", dict(state.config, sensor_mode="android-di"))
            child = factory.children[-1]
            self.assertIn("--sensor-test", child.command)
            self.assertIn("--parent-stdin", child.command)
            self.assertIn("--stop-file", child.command)
            self.assertNotIn("--auto-start", child.command)
            self.assertNotIn("--auto-finish", child.command)
            self.assertEqual(child.command[child.command.index("--sensor-mode") + 1], "android-di")
            self.assertEqual(child.command[child.command.index("--cadence-spm") + 1], "130")
            child.finish()
            wait_for(lambda: state.job.status == "completed")
            state.close()

    def test_cancelled_di_nonzero_exit_remains_failed_with_restore_warning(self):
        for code, expected in ((0, "stopped"), (1, "failed"), (-15, "failed")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as folder:
                factory = Factory()
                state = ConsoleState(folder, popen_factory=factory, stop_grace=.5)
                state.start_job("sensor-test", dict(state.config, sensor_mode="android-di"))
                child = factory.children[-1]
                state.stop_job()
                child.finish(code)
                wait_for(lambda: state.job.status == expected)
                self.assertEqual(state.snapshot()["job"]["exit_code"], code)
                if code:
                    self.assertTrue(any("恢复尚未确认" in entry["text"] for entry in state.logs))
                state.close()


class SensorRunnerIntegrationTests(unittest.TestCase):
    def make_runner(self, **settings):
        client = Mock()
        client.gps_status.return_value = {"location": (0.1, 0.1)}
        with patch.object(campus_run, "make_sensor_feeder") as factory:
            runner = campus_run.CampusRunner(client, 6, 2.05, 2, source="xml", watcher=False,
                                             log=Mock(), **settings)
        return runner, client, factory

    def test_opted_in_di_130_stays_idle_until_metrics_and_retains_cadence(self):
        runner, client, factory = self.make_runner(sensor_mode="android-di")
        self.assertEqual(factory.call_args.args[1], "android-di")
        self.assertEqual(factory.call_args.kwargs["cadence"], 130)
        runner.feeder.start.assert_not_called()
        client.set_wgs84.assert_not_called()
        for elapsed in (30, 120, 600):
            runner.update_speed(RunState(distance_m=100, elapsed_s=elapsed))
        self.assertEqual([call.args[0] for call in runner.feeder.set_cadence.call_args_list], [130] * 3)
        runner._wait_start_state = Mock(side_effect=RuntimeError("metrics never ready"))
        with self.assertRaisesRegex(RuntimeError, "metrics never ready"):
            runner.run()
        runner.feeder.start.assert_not_called()
        runner.feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_original_shake_stays_default_and_di_factory_construction_is_readonly(self):
        _, _, factory = self.make_runner()
        self.assertEqual(factory.call_args.args[1], "shake")
        client = Mock()
        stopping = lambda: False
        with patch("subprocess.run", side_effect=AssertionError("no ADB during construction")), \
                patch("subprocess.Popen", side_effect=AssertionError("no helper during construction")):
            feeder = campus_run.make_sensor_feeder(client, "android-di", cadence=130, logger=Mock(),
                                                  adb_path="fake-adb", serial="fake-device", max_cycles=8,
                                                  stop_requested=stopping)
            self.assertEqual(feeder.cadence, 130)
            self.assertEqual(feeder.max_cycles, 8)
            self.assertIs(feeder.stop_requested, stopping)
            feeder.stop()
        self.assertEqual(client.mock_calls, [])

    def test_di_failure_does_not_instantiate_shake_and_runtime_fatal_blocks_gps(self):
        with patch("lepao.sensor_injection.AndroidSensorFeeder", side_effect=RuntimeError("DI unavailable")), \
                patch.object(campus_run, "StepFeeder") as shake:
            with self.assertRaisesRegex(RuntimeError, "DI unavailable"):
                campus_run.make_sensor_feeder(Mock(), "android-di", cadence=130, logger=Mock())
            shake.assert_not_called()
        runner, client, _ = self.make_runner()
        runner.feeder.fatal_error = RuntimeError("watchdog requires stop")
        with self.assertRaisesRegex(RuntimeError, "步频注入已停止"):
            runner.move_for(2)
        client.set_wgs84.assert_not_called()

    def test_ready_metrics_precede_di_start_and_parent_cancel_cleans_without_gps(self):
        runner, client, _ = self.make_runner()

        def metrics_ready():
            runner.feeder.start.assert_not_called()
            return RunState(distance_m=0, elapsed_s=2)

        runner._wait_start_state = Mock(side_effect=metrics_ready)
        runner.feeder.start.side_effect = RuntimeError("DI start reached only after metrics")
        with self.assertRaisesRegex(RuntimeError, "only after metrics"):
            runner.run()
        runner.feeder.start.assert_called_once_with()
        runner.feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_nested_finally_preserves_first_cleanup_error_without_repeating_stop(self):
        runner, client, _ = self.make_runner(sensor_mode="android-di")
        cleanup_error = RuntimeError("first restoration failure")
        runner._wait_start_state = Mock(return_value=RunState(distance_m=0, elapsed_s=2))
        runner.state = Mock(side_effect=RuntimeError("record read failed"))
        runner.feeder.stop.side_effect = [cleanup_error, AssertionError("cleanup must not retry")]
        with self.assertRaises(RuntimeError) as caught:
            runner.run()
        self.assertIs(caught.exception, cleanup_error)
        runner.feeder.start.assert_called_once_with()
        runner.feeder.stop.assert_called_once_with()
        self.assertFalse(getattr(runner, "_outputs_stopped", False))
        self.assertTrue(runner._outputs_stop_attempted)
        with self.assertRaises(RuntimeError) as repeated:
            runner._stop_outputs()
        self.assertIs(repeated.exception, cleanup_error)
        runner.feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_parent_cancel_stops_once_without_starting_sensor_or_gps(self):
        runner, client, _ = self.make_runner(stop_requested=lambda: False)
        runner.stop_requested = lambda: True
        with self.assertRaises(KeyboardInterrupt):
            runner.run()
        runner.feeder.start.assert_not_called()
        runner.feeder.stop.assert_called_once_with()
        client.set_wgs84.assert_not_called()

    def test_invalid_mode_fails_before_any_device_access(self):
        client = Mock()
        with self.assertRaises(ValueError):
            campus_run.CampusRunner(client, 6, 2.05, 2, source="xml", sensor_mode="auto-fallback")
        self.assertEqual(client.mock_calls, [])

    def test_cli_sensor_test_uses_finite_nonrecord_path_without_runner_or_gps(self):
        with patch.object(campus_run.sys, "argv", ["campus_run.py", "--app", "sports-world", "--sensor-test"]), \
                patch.object(campus_run, "_acquire_run_lock") as lock, \
                patch.object(campus_run, "discover_mumu", return_value={"manager": None, "adb": None}), \
                patch.object(campus_run.os.path, "exists", return_value=False), \
                patch.object(campus_run, "MuMuLocationClient") as client, \
                patch.object(campus_run, "run_sensor_test") as sensor_test, \
                patch.object(campus_run, "CampusRunner") as runner, \
                patch.object(campus_run, "run_preflight_check") as preflight:
            campus_run.main()
        self.assertEqual(sensor_test.call_args.kwargs["cadence_spm"], 130)
        self.assertEqual(sensor_test.call_args.kwargs["sensor_mode"], "shake")
        runner.assert_not_called()
        preflight.assert_not_called()
        client.return_value.ensure_gps_enabled.assert_not_called()
        client.return_value.set_wgs84.assert_not_called()
        lock.return_value.close.assert_called_once_with()


class SensorTestLifecycleTests(unittest.TestCase):
    def fixture(self, *, page=HOME, finish_at=.8):
        clock = Clock()
        client = Mock()
        client.adb_shell.return_value = page
        feeder = FakeFeeder(clock, finish_at=finish_at)
        return clock, client, feeder

    def execute(self, clock, client, feeder, **settings):
        with patch.object(campus_run, "time", clock), \
                patch.object(campus_run, "make_sensor_feeder", return_value=feeder) as factory:
            campus_run.run_sensor_test(client, sensor_mode="android-di", log=Mock(), **settings)
        return factory

    def test_home_and_history_use_only_readonly_page_checks_and_eight_cycles(self):
        for page in (HOME, HISTORY):
            clock, client, feeder = self.fixture(page=page)
            factory = self.execute(clock, client, feeder)
            self.assertEqual(factory.call_args.kwargs["max_cycles"], 8)
            self.assertEqual(factory.call_args.kwargs["cadence"], 130)
            self.assertTrue(feeder.restored)
            self.assertEqual(feeder.stop_count, 1)
            self.assertEqual(feeder.steps, 8)
            self.assertTrue(all(call.args == ("dumpsys", "activity", "activities") for call in client.adb_shell.call_args_list))
            client.set_wgs84.assert_not_called()

    def test_record_login_external_or_unknown_page_refuse_before_sensor_construction(self):
        for page in (RUN, "", "topResumedActivity: com.android.launcher/.Launcher", HOME.replace("HomeActivity", "LoginActivity")):
            clock, client, feeder = self.fixture(page=page)
            with patch.object(campus_run, "make_sensor_feeder") as factory, self.assertRaisesRegex(RuntimeError, "只允许"):
                campus_run.run_sensor_test(client, log=Mock())
            factory.assert_not_called()
            self.assertFalse(feeder.started)
            client.set_wgs84.assert_not_called()

    def test_page_change_cancel_and_driver_error_always_stop_and_restore(self):
        for scenario in ("page_change", "cancel", "driver_error", "timeout"):
            with self.subTest(scenario=scenario):
                clock, client, feeder = self.fixture(finish_at=None)
                if scenario == "page_change":
                    clock.callbacks.append(lambda: setattr(client.adb_shell, "return_value", RUN))
                    expected = RuntimeError
                elif scenario == "cancel":
                    expected = KeyboardInterrupt
                elif scenario == "driver_error":
                    clock.callbacks.append(lambda: setattr(feeder, "fatal_error", RuntimeError("injection rejected")))
                    expected = RuntimeError
                else:
                    expected = RuntimeError
                with self.assertRaises(expected):
                    self.execute(clock, client, feeder,
                                 stop_requested=lambda: scenario == "cancel" and clock.now >= .2)
                self.assertTrue(feeder.restored)
                self.assertEqual(feeder.stop_count, 1)
                self.assertLessEqual(clock.now, 30.2)
                client.set_wgs84.assert_not_called()

    def test_start_and_restore_failure_are_propagated_without_fallback_or_success_claim(self):
        for stage in ("start", "restore"):
            clock, client, feeder = self.fixture()
            if stage == "start":
                feeder.start = Mock(side_effect=RuntimeError("start failed"))
            else:
                feeder.stop = Mock(side_effect=RuntimeError("NORMAL not verified"))
            with self.assertRaisesRegex(RuntimeError, "start failed|NORMAL not verified"):
                self.execute(clock, client, feeder)
            if stage == "restore":
                self.assertFalse(feeder.restored)
            else:
                self.assertTrue(feeder.restored)
                self.assertEqual(feeder.stop_count, 1)


if __name__ == "__main__":
    unittest.main()
