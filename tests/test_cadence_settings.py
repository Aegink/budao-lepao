"""Requested cadence, bounded shake scheduling and execution-only snapshots."""
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import campus_run
from campus_state import RunState
from lepao import sensors
from tools import offline_road_check
from web_console import BUILD_FILES, ConsoleError, ConsoleState, create_server, default_config, validate_config
from web_road_plans import build_road_plan, read_road_plan
from tests.test_campus_road_planner import network, prepared
from tests.test_web_console import Factory, wait_for, write_run_plan


class CadenceConfigTests(unittest.TestCase):
    def test_default_130_boundaries_and_invalid_types(self):
        self.assertEqual(default_config()["cadence_spm"], 130)
        for value in (None, 45, 84, 130, 180, 200):
            self.assertEqual(validate_config({"cadence_spm": value})["cadence_spm"], value)
        for value in (True, False, 44, 201, 240, 180.0, float("nan"), float("inf"), "180", [], {}):
            with self.subTest(value=value), self.assertRaises(ConsoleError):
                validate_config({"cadence_spm": value})
        self.assertIn("lepao/sensors.py", BUILD_FILES)

    def test_saved_custom_and_old_config_without_cadence_remain_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ConsoleState(directory)
            state.save_config({"cadence_spm": 180})
            self.assertEqual(ConsoleState(directory).config["cadence_spm"], 180)
            state.save_config({"cadence_spm": None})
            self.assertIsNone(ConsoleState(directory).config["cadence_spm"])
            old = dict(state.config)
            old.pop("cadence_spm")
            state.config_path.write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(ConsoleState(directory).config["cadence_spm"], 130)

    def test_bootstrap_status_and_config_response_expose_target_and_output_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ConsoleState(directory)
            server = create_server(directory, port=0, state=state)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
            thread.start()
            try:
                def request(method, path, config=None):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                    headers, body = {}, None
                    if config is not None:
                        body = json.dumps({"config": config})
                        headers = {"Content-Type": "application/json", "X-Console-Token": state.token,
                                   "Origin": "http://127.0.0.1:%d" % server.server_port}
                    connection.request(method, path, body, headers)
                    response = connection.getresponse()
                    data = json.loads(response.read())
                    connection.close()
                    self.assertEqual(response.status, 200)
                    return data

                automatic = request("GET", "/api/bootstrap")
                self.assertEqual(automatic["cadence"], {"mode": "custom", "requested_spm": 130,
                                                        "effective_spm": 130, "limited": False})
                custom = request("POST", "/api/config", {"cadence_spm": 180, "sensor_mode": "android-di"})
                self.assertEqual(custom["config"]["cadence_spm"], 180)
                self.assertEqual(custom["cadence"], {"mode": "custom", "requested_spm": 180,
                                                     "effective_spm": 180, "limited": False})
                capability = custom["capabilities"]["cadence"]
                self.assertEqual((capability["channel"], capability["custom_min_spm"], capability["custom_max_spm"],
                                  capability["output_cap_spm"], capability["min_interval_s"]),
                                 ("android-data-injection", 45, 200, 200, .30))
                self.assertIn("App", capability["cap_reason"])
                self.assertEqual(capability["reference_test"]["timing_verification"], "event_and_receipt")
                self.assertEqual(request("GET", "/api/status")["cadence"], custom["cadence"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                state.close()


class RunnerCadenceTests(unittest.TestCase):
    def runner(self, value):
        client = Mock()
        client.gps_status.return_value = {"location": (31.6, 120.5)}
        with patch.object(campus_run, "StepFeeder") as feeder:
            runner = campus_run.CampusRunner(client, 6, 2.05, 2, source="xml", watcher=False,
                                             cadence_spm=value, sensor_mode="shake", log=Mock())
        return runner, feeder

    def test_custom_target_is_preserved_across_speed_corrections(self):
        for value in (45, 70, 130, 180, 200):
            with self.subTest(value=value):
                runner, factory = self.runner(value)
                self.assertEqual(factory.call_args.kwargs["cadence"], value)
                for elapsed, distance in ((30, 100), (120, 180), (600, 1700)):
                    runner.update_speed(RunState(distance_m=distance, elapsed_s=elapsed))
                self.assertEqual([call.args[0] for call in runner.feeder.set_cadence.call_args_list], [value] * 3)
                self.assertEqual(runner.cadence_spm, value)

    def test_automatic_uses_existing_bounded_formula_and_logs_do_not_claim_app_steps(self):
        runner, factory = self.runner(None)
        self.assertEqual(factory.call_args.kwargs["cadence"], sensors.cadence_for_speed(runner.v * 3.6))
        runner.update_speed(RunState(distance_m=100, elapsed_s=60))
        self.assertEqual(runner.feeder.set_cadence.call_args.args, (sensors.cadence_for_speed(runner.v * 3.6),))
        self.assertGreater(runner.feeder.set_cadence.call_args.args[0], 84)
        self.assertLessEqual(runner.feeder.set_cadence.call_args.args[0], 200)
        runner, _ = self.runner(180)
        runner._log_cadence()
        message = runner.log.call_args.args[0]
        for phrase in ("自定义", "目标 180", "shake 请求频率设置 180", "不是 App 实测步频", "程序请求上限200", "实际接受频率以设备实测为准"):
            self.assertIn(phrase, message)

    def test_invalid_constructor_targets_fail_before_client_reads_or_feeder_creation(self):
        for value in (True, 44, 201, float("nan"), float("inf"), 180.0):
            with self.subTest(value=value), patch.object(campus_run, "StepFeeder") as feeder:
                client = Mock()
                with self.assertRaises(ValueError):
                    campus_run.CampusRunner(client, 6, 2.05, 2, source="xml", watcher=False, cadence_spm=value)
                self.assertEqual(client.mock_calls, [])
                feeder.assert_not_called()

    def test_cli_invalid_targets_fail_before_discovery_lock_parent_pipe_or_devices(self):
        for value in ("44", "201", "nan", "inf", "true", "180.0"):
            with self.subTest(value=value), patch.object(campus_run.sys, "argv", [
                    "campus_run.py", "--cadence-spm", value, "--parent-stdin"]), \
                    patch.object(campus_run, "discover_mumu") as discover, \
                    patch.object(campus_run, "_acquire_run_lock") as lock, \
                    patch.object(campus_run, "_watch_parent_input") as parent, \
                    patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as caught:
                campus_run.main()
            self.assertEqual(caught.exception.code, 2)
            discover.assert_not_called()
            lock.assert_not_called()
            parent.assert_not_called()

    def test_cli_forwards_target_to_runner_as_an_integer_and_closes_run_lock(self):
        for value in (None, 130, 200):
            arguments = ["campus_run.py", "--app", "lepao", "--skip-check"]
            arguments += ["--cadence-spm", "auto" if value is None else str(value)]
            with self.subTest(value=value), patch.object(campus_run.sys, "argv", arguments), \
                    patch.dict(campus_run.os.environ, {"MUMU_VM_INDEX": "0"}), \
                    patch.object(campus_run, "_acquire_run_lock") as lock, \
                    patch.object(campus_run, "discover_mumu", return_value={"manager": None, "adb": None}), \
                    patch.object(campus_run.os.path, "exists", return_value=False), \
                    patch.object(campus_run, "MuMuLocationClient"), \
                    patch.object(campus_run, "CampusRunner") as runner:
                campus_run.main()
            self.assertEqual(runner.call_args.kwargs["cadence_spm"], value)
            runner.return_value.run.assert_called_once_with()
            lock.return_value.close.assert_called_once_with()


class GeometryAndExecutionCadenceTests(unittest.TestCase):
    def test_live_command_and_job_keep_new_target_without_replanning_old_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            factory = Factory()
            state = ConsoleState(directory, popen_factory=factory, stop_grace=.01)
            config = dict(state.config)
            plan = write_run_plan(directory, config)
            updated = dict(config, cadence_spm=130)
            with patch("campus_road_planner.plan_road_route", side_effect=AssertionError("cadence cannot replan roads")):
                result = state.start_job("run", updated)
            child = factory.children[-1]
            self.assertEqual(child.command[child.command.index("--cadence-spm") + 1], "130")
            self.assertEqual(child.command[child.command.index("--expected-plan-sha256") + 1], plan["plan_sha256"])
            self.assertEqual(result["job"]["config"]["cadence_spm"], 130)
            state.save_config({"cadence_spm": None})
            self.assertEqual(state.snapshot()["cadence"]["requested_spm"], 130)
            child.finish()
            wait_for(lambda: state.job.status == "completed")
            self.assertEqual(state.snapshot()["cadence"]["mode"], "automatic")
            state.close()

    def test_missing_null_and_custom_cadence_share_geometry_signature_but_other_changes_do_not(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            prepared().save(project / "route.json")
            (project / "roads.json").write_text(json.dumps(network()), encoding="utf-8")
            config = dict(default_config(), route_path="route.json", road_path="roads.json", cps=1, km=.1)
            config.pop("cadence_spm")  # Old persisted snapshot.
            planned = build_road_plan(project, config)
            self.assertTrue(planned["available"], planned["error"])
            cache = project / ".webui" / "road-plan.json"
            original = cache.read_bytes()
            for cadence in (None, 45, 130, 180, 200):
                current = dict(config, cadence_spm=cadence)
                read = read_road_plan(project, current)
                self.assertTrue(read["available"], read["error"])
                self.assertEqual(read["signature"], planned["signature"])
                self.assertEqual(read["plan_sha256"], planned["plan_sha256"])
                self.assertEqual(read["config"]["cadence_spm"], cadence)
                self.assertEqual(cache.read_bytes(), original)
            self.assertEqual(read_road_plan(project, dict(config, pace=5.5))["status"], "stale")

    def test_offline_report_uses_current_cadence_even_when_cache_has_a_different_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            prepared().save(project / "route.json")
            (project / "roads.json").write_text(json.dumps(network()), encoding="utf-8")
            config = dict(default_config(), route_path="route.json", road_path="roads.json", cps=1, km=.1)
            state = ConsoleState(project)
            state.save_config(config)
            planned = build_road_plan(project, config)
            self.assertTrue(planned["available"], planned["error"])
            cache = project / ".webui" / "road-plan.json"
            original = cache.read_bytes()
            for cadence in (130, None):
                current = dict(config, cadence_spm=cadence)
                state.save_config(current)
                command = state.build_command("offline", current)
                self.assertEqual(command[command.index("--cadence-spm") + 1], "auto" if cadence is None else "130")
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(offline_road_check.main(command[3:]), 0)
                report = json.loads((project / ".offline-reports" / "sports-world.json").read_text(encoding="utf-8"))
                self.assertEqual(report["config"]["cadence_spm"], cadence)
                self.assertEqual(report["plan_sha256"], planned["plan_sha256"])
                self.assertEqual(cache.read_bytes(), original)
            state.close()


class DispatchClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class VirtualStop:
    def __init__(self, clock, gateway, count, oversleeps=()):
        self.clock, self.gateway, self.count = clock, gateway, count
        self.oversleeps = iter(oversleeps)
        self.waits = []
        self.flag = False

    def is_set(self):
        return self.flag or len(self.gateway.times) >= self.count

    def wait(self, seconds):
        self.waits.append(seconds)
        if not self.is_set():
            self.clock.now += seconds + next(self.oversleeps, 0)
        return self.is_set()


class ShakeSchedulingTests(unittest.TestCase):
    def test_requested_130_and_200_are_not_clipped_to_84_and_never_cause_catchup_bursts(self):
        for cadence in (45, 84, 130, 180, 200):
            with self.subTest(cadence=cadence):
                clock = DispatchClock()
                gateway = Mock()
                gateway.times = []
                durations = iter((0, .9, 0, .1, 1.4, 0, 0, 0))

                def shake():
                    gateway.times.append(clock.now)
                    clock.now += next(durations)
                    if len(gateway.times) == 3:
                        raise RuntimeError("offline failed dispatch")

                gateway.shake.side_effect = shake
                feeder = sensors.StepFeeder(gateway, cadence=cadence, logger=lambda *_: None)
                self.assertEqual(feeder.requested_cadence, cadence)
                self.assertEqual(feeder.cadence, cadence)
                feeder._stop = VirtualStop(clock, gateway, 8, (.25, 0, .4, 0, 0, 0, 0))
                with patch.object(sensors, "time", clock), patch.object(sensors.random, "uniform", return_value=-.02):
                    feeder.run()
                intervals = [right - left for left, right in zip(gateway.times, gateway.times[1:])]
                self.assertTrue(all(interval >= .3 - 1e-9 for interval in intervals), intervals)
                if cadence >= 130:
                    self.assertTrue(any(interval < .7 for interval in intervals), intervals)
                self.assertEqual(feeder.steps, 7)  # Successful requests only, not measured App steps.
                self.assertEqual(feeder.failures, 1)
                self.assertTrue(all(wait >= 0 for wait in feeder._stop.waits))

    def test_setting_target_and_stop_during_delay_preserve_the_output_limit(self):
        gateway = Mock()
        feeder = sensors.StepFeeder(gateway, cadence=70, start_delay=10, logger=lambda *_: None)
        feeder.set_cadence(200)
        self.assertEqual((feeder.requested_cadence, feeder.cadence), (200, 200))
        self.assertGreaterEqual(feeder.interval, .3)
        feeder.stop()
        feeder.run()
        gateway.shake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
