"""Local HTTP and process-management tests; no ADB or real running commands."""
from __future__ import annotations

import http.client
import hashlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lepao.geo import offset_meters
from sports_world_route import PreparedRoute, RoutePoint
from web_road_plans import build_road_plan
from web_console import (
    API_VERSION, BUILD_FILES, ConsoleError, ConsoleServer, ConsoleState, create_server,
    default_config, read_offline_report, read_route, serve_server, source_build_id,
    validate_config,
)


class FakeOutput:
    def __init__(self):
        self.lines = queue.Queue()

    def __iter__(self):
        while True:
            line = self.lines.get(timeout=3)
            if line is None:
                return
            yield line


class FakeProcess:
    serial = 8000

    def __init__(self, command, **options):
        type(self).serial += 1
        self.pid = type(self).serial
        self.command, self.options = command, options
        self.stdout = FakeOutput()
        self.stdin = io.StringIO() if options.get("stdin") == subprocess.PIPE else None
        self.event = threading.Event()
        self.returncode = None
        self.terminated = self.killed = False

    def finish(self, code=0):
        if not self.event.is_set():
            self.returncode = code
            self.stdout.lines.put(None)
            self.event.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self.event.wait(timeout):
            raise subprocess.TimeoutExpired(self.command, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.finish(-15)

    def kill(self):
        self.killed = True
        self.finish(-9)


class Factory:
    def __init__(self):
        self.children = []

    def __call__(self, command, **options):
        child = FakeProcess(command, **options)
        self.children.append(child)
        return child


def wait_for(predicate, timeout=2):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError("asynchronous console operation did not finish")
        time.sleep(0.005)


class ScheduleClockTests(unittest.TestCase):
    def test_first_poll_and_clock_gaps_do_not_dispatch(self):
        day = datetime(2026, 11, 30, tzinfo=timezone(timedelta(hours=8)))
        dispatched = []

        def dispatch(now, *, expired):
            dispatched.append((now, expired))
            return True

        server = SimpleNamespace(_schedule_observation=None, _schedule_pending=None,
                                 state=SimpleNamespace(dispatch_schedules=dispatch))
        samples = [
            (0, day),
            (0.4, day + timedelta(milliseconds=400)),
            (59.6, day + timedelta(seconds=59.6)),
            (60.0, day + timedelta(minutes=1)),
            (60.4, day + timedelta(seconds=60.4)),
            (120, day + timedelta(minutes=2)),
            (120.4, day + timedelta(seconds=120.4)),
            (121, day + timedelta(minutes=4)),
            (121.4, day + timedelta(minutes=4, milliseconds=400)),
        ]
        with patch("web_console.datetime", wraps=datetime) as clock:
            for elapsed, wall in samples:
                clock.now.return_value = wall
                with patch("web_console.time.monotonic", return_value=elapsed):
                    ConsoleServer.service_actions(server)
        self.assertEqual(dispatched, [(day + timedelta(minutes=1), False)])


def write_route(directory, verified=True, vm_index=1):
    origin = (0.1, 0.1)
    offsets = ((100, -220), (-80, -250), (-180, -250), (80, 50), (-100, 50))
    points = tuple(RoutePoint("mandatory" if index == 0 else f"ordinary-{index}",
                              *offset_meters(*origin, *offset), index == 0)
                   for index, offset in enumerate(offsets))
    route = PreparedRoute(origin, points, (1080, 1920), ((0, -2), (2, 0)))
    path = Path(directory) / ".sports-world-route.json"
    route.save(path)
    if verified:
        payload = path.read_bytes()
        fingerprint = {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload),
                       "mtime_ns": path.stat().st_mtime_ns}
        source = {"vm_index": vm_index, "apk_path": "fixture.apk"}
        record = {"status": "ready", "fingerprint": fingerprint, "source": source,
                  "last_attempt": {"id": "fixture", "status": "succeeded", "message": "fixture calibrated",
                                   "started_at": "2026-11-28T10:00:00+08:00", "finished_at": "2026-11-28T10:00:01+08:00"},
                  "last_success": {"fingerprint": fingerprint, "source": source,
                                   "calibrated_at": "2026-11-28T10:00:01+08:00"}}
        destination = Path(directory) / ".webui" / "route-calibrations.json"
        destination.parent.mkdir(exist_ok=True)
        destination.write_text(json.dumps({"schema_version": 1,
                                           "routes": {os.path.normcase(str(path.resolve())): record}}), encoding="utf-8")
    return route


def write_run_plan(directory, config):
    """A reviewed, invented campus for the real offline run gate only."""
    route_path = Path(directory) / config["route_path"]
    route = PreparedRoute.load(route_path) if route_path.is_file() else write_route(directory)
    corners = [offset_meters(*route.origin, north, east)
               for north, east in ((-400, -400), (-400, 400), (400, 400), (400, -400), (-400, -400))]
    ring = [[longitude, latitude] for latitude, longitude in corners]
    boundary = [[longitude, latitude] for latitude, longitude in
                (offset_meters(*route.origin, north, east)
                 for north, east in ((-450, -450), (-450, 450), (450, 450), (450, -450), (-450, -450)))]
    data = {"type": "FeatureCollection", "properties": {
        "source": "synthetic console test campus", "attribution": "test fixture",
        "provenance": "invented geometry; no actual campus correspondence", "reviewed": True},
        "features": [
            {"type": "Feature", "properties": {"kind": "campus_boundary"},
             "geometry": {"type": "Polygon", "coordinates": [boundary]}},
            {"type": "Feature", "properties": {"kind": "road"},
             "geometry": {"type": "LineString", "coordinates": ring}},
        ]}
    path = Path(directory) / config["road_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    result = build_road_plan(directory, config, route_verified=True)
    if not result["available"]:
        raise AssertionError("synthetic offline plan failed: " + str(result["error"]))
    return result


class ConfigTests(unittest.TestCase):
    def test_defaults_and_profile_specific_partial_selection(self):
        value = validate_config({})
        self.assertEqual((value["app"], value["vm_index"], value["cps"], value["mandatory_cps"]),
                         ("sports-world", 1, 3, 1))
        self.assertEqual((value["road_path"], value["routing_mode"], value["jitter_m"]),
                         ("data/campus-example.geojson", "obstacle_avoidance", 3.0))
        self.assertEqual((value["planning_method"], value["manual_waypoints"]), ("automatic", []))
        lepao = validate_config({"app": "lepao"}, value)
        self.assertEqual((lepao["cps"], lepao["mandatory_cps"]), (2, 0))
        free = validate_config({"cps": 0})
        self.assertEqual(free["mandatory_cps"], 0)

    def test_unknown_fields_nonfinite_values_wrong_types_and_ranges_rejected(self):
        invalid = ({"shell": "evil"}, {"pace": float("nan")}, {"km": float("inf")},
                   {"vm_index": True}, {"vm_index": -1}, {"vm_index": 100},
                   {"auto_start": 1}, {"pace": 3.4}, {"km": 10}, {"cps": 6},
                   {"mandatory_cps": 2}, {"cps": 0, "mandatory_cps": 1},
                   {"app": "lepao", "mandatory_cps": 1}, {"start_lat": 31.2},
                   {"start_lat": 100, "start_lon": 120}, {"apk_path": "file\n--skip-check"},
                   {"route_path": "--skip-check"})
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ConsoleError):
                validate_config(value)

    def test_config_persistence_and_invalid_saved_config_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ConsoleState(directory)
            state.save_config({"pace": 5.5, "km": 3.1})
            loaded = ConsoleState(directory)
            self.assertEqual((loaded.config["pace"], loaded.config["km"]), (5.5, 3.1))
            state.config_path.write_text('{"pace": NaN}', encoding="utf-8")
            invalid = ConsoleState(directory)
            self.assertEqual(invalid.config["pace"], 6.0)
            self.assertEqual(invalid.snapshot()["logs"][0]["level"], "warning")

    def test_manual_points_validate_latitude_longitude_order_ranges_and_persist(self):
        points = [[0.0999, 0.0999], [0.1001, 0.1002]]
        value = validate_config({"planning_method": "manual", "manual_waypoints": points})
        self.assertEqual(value["manual_waypoints"], points)
        draft = validate_config({"planning_method": "automatic", "manual_waypoints": points})
        self.assertEqual(draft["manual_waypoints"], points)
        for invalid in ([], [[True, 120]], [[31, False]], [[float("nan"), 120]], [[31, float("inf")]],
                        [[86, 120]], [[120, 31]], [[31, 181]], [[31]], [[31, 120, 1]],
                        [[31, 120]] * 65, "31,120", None):
            with self.subTest(points=invalid), self.assertRaises(ConsoleError):
                validate_config({"planning_method": "manual", "manual_waypoints": invalid})
        with tempfile.TemporaryDirectory() as directory:
            state = ConsoleState(directory)
            state.save_config(value)
            self.assertEqual(ConsoleState(directory).config["manual_waypoints"], points)


class DataTests(unittest.TestCase):
    def test_build_identity_is_captured_once_and_new_sources_require_a_new_state(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "web_console.py"
            source.write_text("original console source", encoding="utf-8")
            launcher = Path(directory) / "web_launcher.py"
            launcher.write_text("original launcher source", encoding="utf-8")
            state = ConsoleState(directory)
            identity = dict(state.identity)
            self.assertEqual(identity["api_version"], API_VERSION)
            self.assertEqual(identity["pid"], os.getpid())
            self.assertEqual(identity["project_path"], str(Path(directory).resolve()))
            self.assertRegex(identity["build_id"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(identity["build_id"], source_build_id(directory))
            self.assertIn("web_launcher.py", BUILD_FILES)
            self.assertEqual(BUILD_FILES, tuple(sorted(BUILD_FILES)))
            launcher.write_text("updated launcher source", encoding="utf-8")
            self.assertNotEqual(source_build_id(directory), identity["build_id"])
            for key, value in identity.items():
                self.assertEqual(state.bootstrap()[key], value)
            restarted = ConsoleState(directory)
            self.assertNotEqual(restarted.identity["build_id"], identity["build_id"])
            restarted.save_config({"pace": 5.5})
            write_route(directory)
            self.assertEqual(source_build_id(directory), restarted.identity["build_id"])

    def test_route_preview_contains_all_points_and_mandatory_first_order(self):
        with tempfile.TemporaryDirectory() as directory:
            route = write_route(directory)
            preview = read_route(directory, default_config())
            self.assertTrue(preview["available"])
            self.assertEqual(preview["origin"], list(route.origin))
            self.assertEqual(len(preview["points"]), 5)
            self.assertEqual(next(point for point in preview["points"] if point["order"] == 1)["mandatory"], True)
            Path(directory, ".sports-world-route.json").write_text('{"points": []}', encoding="utf-8")
            self.assertFalse(read_route(directory, default_config())["available"])

    def test_legacy_route_is_historical_and_never_claimed_to_be_current(self):
        with tempfile.TemporaryDirectory() as directory:
            route = write_route(directory, verified=False)
            result = read_route(directory, default_config())
            self.assertFalse(result["available"])
            self.assertTrue(result["file_available"])
            self.assertTrue(result["stale"])
            self.assertEqual(result["status"], "unverified")
            self.assertIsNone(result["origin"])
            self.assertEqual(result["points"], [])
            self.assertEqual(result["historical"]["origin"], list(route.origin))
            self.assertIsNone(result["calibrated_at"])
            self.assertIsNotNone(result["updated_at"])
            self.assertIn("请重新校准", result["error"])

    def test_verified_route_cannot_be_run_on_a_different_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            write_route(directory)
            config = dict(default_config(), vm_index=0)
            result = read_route(directory, config)
            self.assertFalse(result["available"])
            self.assertEqual(result["status"], "invalid")
            self.assertEqual(result["source"]["vm_index"], 1)
            self.assertIn("实例 #0", result["error"])
            self.assertTrue(read_route(directory, default_config())["available"])

    def test_external_file_rewrite_invalidates_previously_verified_calibration(self):
        with tempfile.TemporaryDirectory() as directory:
            write_route(directory)
            path = Path(directory) / ".sports-world-route.json"
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            result = read_route(directory, default_config())
            self.assertFalse(result["available"])
            self.assertTrue(result["file_available"])
            self.assertEqual(result["status"], "invalid")
            self.assertIn("发生变化", result["error"])
            self.assertIsNone(result["origin"])

    def test_offline_report_is_bounded_validated_and_summarized(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".offline-reports" / "sports-world.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"offline_only": True, "overall_pass": True,
                                        "results": [{"passed": True}, {"passed": True}]}), encoding="utf-8")
            result = read_offline_report(directory)
            self.assertTrue(result["available"])
            self.assertEqual((result["passed_count"], result["total_count"]), (2, 2))
            path.write_text('{"offline_only":true,"results":[NaN]}', encoding="utf-8")
            self.assertFalse(read_offline_report(directory)["available"])

    def test_opening_console_does_not_launch_or_discover_any_device(self):
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.Popen") as process, \
                patch("subprocess.run") as run, \
                patch("campus_road_planner.plan_road_route", side_effect=AssertionError("GET cannot plan")) as plan:
            state = ConsoleState(directory)
            bootstrap = state.bootstrap()
            self.assertEqual(bootstrap["status"]["job"]["status"], "idle")
            self.assertTrue(bootstrap["token"])
            self.assertFalse(bootstrap["route"]["available"])
            self.assertFalse(bootstrap["road_plan"]["available"])
            self.assertEqual(bootstrap["road_plan"]["status"], "missing")
            process.assert_not_called()
            run.assert_not_called()
            plan.assert_not_called()


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.factory = Factory()
        self.state = ConsoleState(self.directory, popen_factory=self.factory, stop_grace=0.04)
        self.addCleanup(self.state.close)
        self.config = dict(self.state.defaults)

    def finish(self, code=0):
        self.factory.children[-1].finish(code)
        wait_for(lambda: self.state.job.status not in ("running", "stopping"))

    def calibration_config(self):
        path = self.directory / "fixture.apk"
        path.write_bytes(b"fixture APK is never executed")
        return dict(self.config, apk_path=str(path))

    def test_run_uses_owned_python_argv_without_a_shell_or_string_interpolation(self):
        planned = write_run_plan(self.directory, self.config)
        self.state.start_job("run", self.config)
        child = self.factory.children[-1]
        self.assertFalse(child.options["shell"])
        self.assertEqual(child.options["cwd"], str(self.directory))
        self.assertIn("--route", child.command)
        self.assertIn("--road-network", child.command)
        self.assertEqual(child.command[child.command.index("--routing-mode") + 1], self.config["routing_mode"])
        self.assertEqual(child.command[child.command.index("--jitter-m") + 1], str(self.config["jitter_m"]))
        self.assertEqual(child.command[child.command.index("--expected-plan-sha256") + 1], planned["plan_sha256"])
        self.assertEqual(child.command[child.command.index("--planning-method") + 1], "automatic")
        self.assertEqual(child.command[child.command.index("--manual-waypoints-json") + 1], "[]")
        self.assertIn("--stop-file", child.command)
        self.assertIn("--parent-stdin", child.command)
        self.assertIn("--console-state", child.command)
        self.assertEqual(child.options["stdin"], subprocess.PIPE)
        self.assertIn("--auto-start", child.command)
        self.assertIn("--auto-finish", child.command)
        self.assertNotIn("--skip-check", child.command)
        self.assertEqual(child.options["encoding"], "utf-8")
        self.finish()
        self.assertEqual(self.state.job.status, "completed")
        self.assertTrue(child.stdin.closed)

    def test_special_characters_in_apk_path_remain_one_argument(self):
        path = self.directory / "file & echo hacked.apk"
        path.write_bytes(b"test fixture, never executed")
        config = dict(self.config, apk_path=str(path))
        self.state.start_job("prepare-route", config)
        child = self.factory.children[-1]
        index = child.command.index("--apk")
        self.assertEqual(child.command[index + 1], str(path))
        self.assertFalse(child.options["shell"])
        self.finish()

    def test_one_active_job_is_enforced_and_failed_exit_is_visible(self):
        self.state.start_job("check", self.config)
        with self.assertRaises(ConsoleError) as caught:
            self.state.start_job("check", self.config)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.factory.children), 1)
        self.finish(2)
        result = self.state.snapshot()
        self.assertEqual((result["job"]["status"], result["job"]["exit_code"]), ("failed", 2))
        self.state.start_job("check", self.config)
        self.finish()

    def test_shutdown_claim_blocks_jobs_and_config_changes_after_terminal_exit(self):
        self.state.start_job("check", self.config)
        self.finish()
        result = self.state.request_shutdown()
        self.assertTrue(result["shutting_down"])
        self.assertTrue(self.state.closing)
        config_before = dict(self.state.config)
        for operation in (lambda: self.state.start_job("check", self.config),
                          lambda: self.state.save_config({"pace": 5.5})):
            with self.assertRaises(ConsoleError) as caught:
                operation()
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.factory.children), 1)
        self.assertEqual(self.state.config, config_before)

    def test_failed_and_stopped_children_are_safe_to_shutdown(self):
        for stop, code, expected in ((False, 2, "failed"), (True, 0, "stopped")):
            with self.subTest(status=expected):
                state = ConsoleState(self.directory, popen_factory=self.factory, stop_grace=1)
                state.start_job("check", state.config)
                if stop:
                    state.stop_job()
                self.factory.children[-1].finish(code)
                wait_for(lambda: state.job.status == expected)
                self.assertTrue(state.request_shutdown()["shutting_down"])
                state.close()

    def test_missing_route_or_apk_and_invalid_actions_never_spawn(self):
        for action, config in (("run", self.config), ("prepare-route", dict(self.config, apk_path="")),
                               ("arbitrary-shell", self.config), (["run"], self.config)):
            with self.subTest(action=action), self.assertRaises(ConsoleError):
                self.state.start_job(action, config)
        self.assertEqual(self.factory.children, [])

    def test_sports_free_run_requires_calibrated_origin_and_plan_while_lepao_keeps_its_existing_flow(self):
        free = validate_config({"cps": 0}, self.config)
        with self.assertRaisesRegex(ConsoleError, "请先完成五点路线校准"):
            self.state.build_command("run", free)
        write_route(self.directory)
        with self.assertRaisesRegex(ConsoleError, "请先规划当前参数的完整路线"):
            self.state.build_command("run", free)
        write_run_plan(self.directory, free)
        command = self.state.build_command("run", free)
        self.assertIn("--route", command)
        self.assertIn("--road-network", command)
        self.assertIn("--expected-plan-sha256", command)
        lepao = validate_config({"app": "lepao"}, self.config)
        command = self.state.build_command("run", lepao)
        self.assertNotIn("--mandatory-cps", command)
        self.assertNotIn("--route", command)
        self.assertNotIn("--road-network", command)
        self.assertEqual(self.factory.children, [])

    def test_offline_action_is_a_separate_checker_and_never_passes_running_flags(self):
        with self.assertRaisesRegex(ConsoleError, "先规划"):
            self.state.build_command("offline", self.config)
        plan = write_run_plan(self.directory, self.config)
        command = self.state.build_command("offline", self.config)
        self.assertTrue(command[2].endswith("offline_road_check.py"))
        self.assertEqual(command[command.index("--expected-plan-sha256") + 1], plan["plan_sha256"])
        self.assertEqual(command[command.index("--plan-cache") + 1], str(self.state.runtime_dir / "road-plan.json"))
        for flag in ("--stop-file", "--auto-start", "--auto-finish", "--prepare-route", "--console-state"):
            self.assertNotIn(flag, command)
        self.assertIn("--report", command)

    def test_old_route_is_available_only_for_offline_verification_not_real_run(self):
        write_route(self.directory, verified=False)
        with self.assertRaisesRegex(ConsoleError, "先规划"):
            self.state.build_command("offline", self.config)
        write_run_plan(self.directory, self.config)
        command = self.state.build_command("offline", self.config)
        self.assertIn("--plan-cache", command)
        with self.assertRaisesRegex(ConsoleError, "请先完成五点路线校准"):
            self.state.build_command("run", self.config)
        self.assertEqual(self.factory.children, [])

    def test_starting_calibration_hides_the_previous_route_immediately(self):
        write_route(self.directory)
        self.state.start_job("prepare-route", self.calibration_config())
        route = self.state.snapshot()["route"]
        self.assertEqual(route["status"], "calibrating")
        self.assertFalse(route["available"])
        self.assertEqual(route["last_attempt"]["status"], "running")
        self.assertIsNone(route["origin"])
        self.assertEqual(len(route["historical"]["points"]), 5)
        self.finish(1)

    def test_failed_calibration_keeps_old_file_but_invalidates_it_across_restart(self):
        write_route(self.directory)
        config = self.calibration_config()
        self.state.start_job("prepare-route", config)
        child = self.factory.children[-1]
        child.stdout.lines.put("ValueError: each sample needs one unambiguous mandatory pin and location marker\n")
        self.finish(1)
        result = self.state.snapshot()["route"]
        self.assertFalse(result["available"])
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["last_attempt"]["status"], "failed")
        self.assertIn("mandatory pin", result["last_attempt"]["message"])
        self.assertTrue((self.directory / ".sports-world-route.json").is_file())
        self.assertIsNone(result["origin"])
        restarted = ConsoleState(self.directory, popen_factory=self.factory)
        self.assertEqual(restarted.snapshot()["route"]["status"], "invalid")
        with self.assertRaises(ConsoleError):
            restarted.build_command("run", config)
        # Offline tests cannot clear a physical route's invalid state.
        write_run_plan(self.directory, config)
        self.state.start_job("offline", config)
        self.finish()
        self.assertEqual(self.state.snapshot()["route"]["status"], "invalid")

    def test_cancelled_calibration_cannot_restore_old_route_readiness(self):
        write_route(self.directory)
        self.state.stop_grace = 0.5
        self.state.start_job("prepare-route", self.calibration_config())
        self.state.stop_job()
        self.finish()
        result = self.state.snapshot()["route"]
        self.assertEqual(result["last_attempt"]["status"], "cancelled")
        self.assertEqual(result["status"], "invalid")
        self.assertFalse(result["available"])

    def test_zero_exit_without_a_new_valid_route_is_still_calibration_failure(self):
        write_route(self.directory)
        self.state.start_job("prepare-route", self.calibration_config())
        self.finish(0)
        self.assertEqual(self.state.job.status, "failed")
        result = self.state.snapshot()["route"]
        self.assertFalse(result["available"])
        self.assertIn("没有生成新的路线文件", result["error"])

    def test_same_content_new_write_can_confirm_a_successful_recalibration(self):
        write_route(self.directory)
        path = self.directory / ".sports-world-route.json"
        payload = path.read_bytes()
        original_mtime = path.stat().st_mtime_ns
        self.state.start_job("prepare-route", self.calibration_config())
        path.write_bytes(payload)
        # Explicit timestamp makes the fixture independent from filesystem
        # timestamp resolution while preserving byte-identical coordinates.
        os.utime(path, ns=(path.stat().st_atime_ns, original_mtime + 1_000_000))
        self.finish(0)
        result = self.state.snapshot()["route"]
        self.assertTrue(result["available"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(path.read_bytes(), payload)

    def test_real_run_cannot_use_a_route_verified_on_another_vm(self):
        write_route(self.directory, vm_index=1)
        config = dict(self.config, vm_index=0)
        with self.assertRaisesRegex(ConsoleError, "实例 #0"):
            self.state.start_job("run", config)
        self.assertEqual(self.factory.children, [])

    def test_successful_fresh_calibration_clears_failure_and_records_source(self):
        write_route(self.directory)
        config = self.calibration_config()
        self.state.start_job("prepare-route", config)
        self.finish(1)
        self.state.start_job("prepare-route", config)
        path = self.directory / ".sports-world-route.json"
        # A child-generated new valid file, including changed content, is
        # independent from the console's provenance sidecar.
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.finish(0)
        result = self.state.snapshot()["route"]
        self.assertTrue(result["available"])
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["stale"])
        self.assertEqual(result["last_attempt"]["status"], "succeeded")
        self.assertEqual(result["source"]["vm_index"], 1)
        self.assertEqual(result["source"]["apk_path"], config["apk_path"])
        self.assertIsNotNone(result["calibrated_at"])
        self.assertIsNone(result["historical"])
        self.assertEqual(self.state.job.status, "completed")
        restarted = ConsoleState(self.directory, popen_factory=self.factory)
        self.assertTrue(restarted.snapshot()["route"]["available"])

    def test_restart_of_an_unfinished_calibration_marks_it_interrupted(self):
        write_route(self.directory)
        self.state.start_job("prepare-route", self.calibration_config())
        # Simulate losing the old server's state without touching a real child.
        restarted = ConsoleState(self.directory, popen_factory=self.factory)
        route = restarted.snapshot()["route"]
        self.assertFalse(route["available"])
        self.assertEqual(route["status"], "invalid")
        self.assertEqual(route["last_attempt"]["status"], "interrupted")
        self.finish(1)

    def test_logs_are_incremental_bounded_and_metrics_are_parsed(self):
        self.state.start_job("read-state", self.config)
        child = self.factory.children[-1]
        child.stdout.lines.put('0.72km 00:04:19 均速5\'59" 打卡2 必经点1/1 目标:普通点 30m\n')
        wait_for(lambda: self.state.metrics["punched"] == 2)
        cursor = self.state.cursor
        child.stdout.lines.put("[警告] test\n")
        wait_for(lambda: self.state.cursor > cursor)
        data = self.state.snapshot(cursor)
        self.assertEqual([row["text"] for row in data["logs"]], ["[警告] test"])
        self.assertEqual(data["metrics"], {"distance_km": 0.72, "elapsed_s": 259, "pace_s_per_km": 359,
                                           "punched": 2, "mandatory_punched": 1, "mandatory_total": 1})
        self.finish()
        for index in range(1600):
            self.state._log(str(index))
        self.assertEqual(len(self.state.logs), 1500)
        self.assertTrue(self.state.snapshot(1)["logs_truncated"])

    def test_checkpoint_progress_updates_mileage_without_fabricating_elapsed(self):
        self.state._log('记录已开始：0.00km 00:00:13 均速-- 打卡0 目标:必经点 230m')
        self.state._log('→ 逼近「必经点」：距 40.0 m (原 80.0 m) | 0.72km 均速6\'05"')
        self.state._log('✔ 打卡成功（必经点），累计 1 个')
        self.assertEqual(self.state.metrics["distance_km"], 0.72)
        self.assertEqual(self.state.metrics["pace_s_per_km"], 365)
        self.assertEqual(self.state.metrics["punched"], 1)
        self.assertEqual(self.state.metrics["elapsed_s"], 13)

    def test_console_state_updates_every_metric_without_becoming_a_log_row(self):
        self.state._log("开始读取状态")
        cursor = self.state.cursor
        payload = {"distance_m": 1234.5, "elapsed_s": 444, "pace_s_per_km": 359.66,
                   "punched": 2, "mandatory_punched": 1, "mandatory_total": 1}
        self.state._log("@console-state " + json.dumps(payload))
        self.assertEqual(self.state.cursor, cursor)
        self.assertEqual(self.state.snapshot(cursor)["logs"], [])
        self.assertEqual(self.state.metrics, {"distance_km": 1.2345, "elapsed_s": 444,
                                              "pace_s_per_km": 359.66, "punched": 2,
                                              "mandatory_punched": 1, "mandatory_total": 1})
        payload.update(distance_m=1240, elapsed_s=446)
        self.state._log("@console-state " + json.dumps(payload))
        self.assertEqual(self.state.metrics["elapsed_s"], 446)
        self.assertEqual(self.state.metrics["distance_km"], 1.24)
        self.assertEqual(self.state.cursor, cursor)

    def test_console_state_unknown_pace_and_mandatory_values_stay_unknown(self):
        payload = {"distance_m": 0, "elapsed_s": 2, "pace_s_per_km": None,
                   "punched": 0, "mandatory_punched": None, "mandatory_total": None}
        self.state._log("@console-state " + json.dumps(payload))
        self.assertEqual(self.state.metrics["elapsed_s"], 2)
        self.assertIsNone(self.state.metrics["pace_s_per_km"])
        self.assertIsNone(self.state.metrics["mandatory_punched"])
        self.assertIsNone(self.state.metrics["mandatory_total"])
        self.assertEqual(self.state.cursor, 0)

    def test_bad_console_state_rows_never_poison_metrics_or_user_logs(self):
        valid = {"distance_m": 100, "elapsed_s": 36, "pace_s_per_km": 360,
                 "punched": 0, "mandatory_punched": 0, "mandatory_total": 1}
        self.state._log("@console-state " + json.dumps(valid))
        original = dict(self.state.metrics)
        invalid = ["not json", "[]", json.dumps({}), json.dumps(dict(valid, extra="unknown"))]
        for field in valid:
            invalid.extend(json.dumps(dict(valid, **{field: value})) for value in
                           (-1, float("nan"), float("inf"), True, "4"))
        invalid += [json.dumps(dict(valid, punched=1.5)), json.dumps(dict(valid, mandatory_punched=2))]
        for row in invalid:
            with self.subTest(row=row):
                self.state._log("@console-state " + row)
                self.assertEqual(self.state.metrics, original)
                self.assertEqual(self.state.cursor, 0)

    def test_console_state_is_consumed_from_child_stdout_without_human_output(self):
        self.state.start_job("read-state", self.config)
        child = self.factory.children[-1]
        payload = {"distance_m": 420, "elapsed_s": 151, "pace_s_per_km": 359.5,
                   "punched": 1, "mandatory_punched": 1, "mandatory_total": 1}
        child.stdout.lines.put("@console-state " + json.dumps(payload) + "\n")
        wait_for(lambda: self.state.metrics["elapsed_s"] == 151)
        self.assertFalse(any(row["text"].startswith("@console-state ") for row in self.state.logs))
        self.assertEqual(self.state.metrics["distance_km"], 0.42)
        self.finish()

    def test_older_human_logs_cannot_overwrite_a_structured_snapshot(self):
        payload = {"distance_m": 800, "elapsed_s": 288, "pace_s_per_km": 360,
                   "punched": 2, "mandatory_punched": 1, "mandatory_total": 1}
        self.state._log("@console-state " + json.dumps(payload))
        self.state._log('0.72km 00:04:19 均速5\'59" 打卡1 必经点1/1 目标:普通点 30m')
        self.state._log('✔ 打卡成功（必经点），累计 1 个')
        self.assertEqual(self.state.metrics["distance_km"], 0.8)
        self.assertEqual(self.state.metrics["elapsed_s"], 288)
        self.assertEqual(self.state.metrics["punched"], 2)
        self.assertEqual(len(self.state.logs), 2)
        self.state.start_job("check", self.config)
        self.state._log('0.00km 00:00:02 均速-- 打卡0 目标:-')
        self.assertEqual(self.state.metrics["elapsed_s"], 2)
        self.finish()

    def test_stop_writes_cooperative_marker_then_waits_for_child_exit(self):
        self.state.stop_grace = 0.5
        self.state.start_job("check", self.config)
        stop_file = self.state.job.stop_file
        result = self.state.stop_job()
        self.assertEqual(result["job"]["status"], "stopping")
        self.assertTrue(stop_file.is_file())
        self.finish()
        self.assertEqual(self.state.job.status, "stopped")
        self.assertFalse(self.factory.children[-1].terminated)
        self.assertTrue(any("App 内记录" in row["text"] for row in self.state.logs))

    def test_timeout_terminates_only_the_owned_child(self):
        self.state.start_job("check", self.config)
        child = self.factory.children[-1]
        self.state.stop_job()
        wait_for(lambda: self.state.job.status == "stopped")
        self.assertTrue(child.terminated)
        self.assertEqual(len(self.factory.children), 1)
        self.assertTrue(any("清理等待超时" in row["text"] for row in self.state.logs))

    def test_stop_marker_failure_still_closes_parent_channel_and_manages_exit(self):
        self.state.stop_grace = 0.5
        self.state.start_job("check", self.config)
        child = self.factory.children[-1]
        with patch.object(Path, "write_text", side_effect=PermissionError("fixture read-only directory")):
            result = self.state.stop_job()
        self.assertEqual(result["job"]["status"], "stopping")
        self.assertTrue(child.stdin.closed)
        self.finish()
        self.assertEqual(self.state.job.status, "stopped")
        self.assertTrue(any("父进程通道" in row["text"] for row in self.state.logs))


class ServerOwnershipTests(unittest.TestCase):
    def test_exclusive_listener_rejects_another_process_even_when_it_requests_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            server = create_server(directory, port=0)
            try:
                self.assertFalse(server.allow_reuse_address)
                if os.name == "nt":
                    self.assertEqual(server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE), 1)
                script = (
                    "import socket,sys\n"
                    "sock=socket.socket()\n"
                    "sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
                    "try:\n"
                    " sock.bind(('127.0.0.1',int(sys.argv[1])))\n"
                    " sock.listen()\n"
                    "except OSError:\n"
                    " print('blocked')\n"
                    " sys.exit(0)\n"
                    "print('duplicate listener')\n"
                    "sys.exit(1)\n"
                )
                options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
                child = subprocess.run([sys.executable, "-c", script, str(server.server_port)],
                                       capture_output=True, text=True, timeout=5, **options)
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertEqual(child.stdout.strip(), "blocked")
            finally:
                server.state.close()
                server.server_close()

    def test_failed_second_bind_never_recovers_or_mutates_the_first_calibration(self):
        with tempfile.TemporaryDirectory() as directory:
            write_route(directory)
            first = create_server(directory, port=0)
            try:
                first.state._begin_calibration("active-fixture", first.state.config)
                record = Path(directory) / ".webui" / "route-calibrations.json"
                before = record.read_bytes()
                with patch("web_console.ConsoleState", wraps=ConsoleState) as constructor:
                    with self.assertRaises(OSError):
                        create_server(directory, port=first.server_port)
                    constructor.assert_not_called()
                self.assertEqual(record.read_bytes(), before)
                self.assertEqual(first.state.snapshot()["route"]["status"], "calibrating")
            finally:
                first.state.close()
                first.server_close()

    def test_failed_state_initialization_releases_the_bound_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            captured = []
            original_bind = ConsoleServer.server_bind

            def capture_bind(server):
                original_bind(server)
                captured.append((server.socket, server.server_port))

            with patch.object(ConsoleServer, "server_bind", capture_bind), \
                    patch("web_console.ConsoleState", side_effect=RuntimeError("fixture recovery failure")):
                with self.assertRaisesRegex(RuntimeError, "fixture recovery failure"):
                    create_server(directory, port=0)
            self.assertEqual(captured[0][0].fileno(), -1)
            replacement = create_server(directory, port=captured[0][1])
            replacement.state.close()
            replacement.server_close()

    def test_shutdown_exits_the_shared_main_loop_and_closes_its_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            server = create_server(directory, port=0)
            result = []

            def serve():
                result.append(serve_server(server))

            thread = threading.Thread(target=serve, daemon=True)
            with patch("builtins.print"):
                thread.start()
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("POST", "/api/shutdown", body="{}",
                                       headers={"Content-Type": "application/json",
                                                "X-Console-Token": server.state.token,
                                                "Origin": f"http://127.0.0.1:{server.server_port}"})
                    response = connection.getresponse()
                    response.read()
                    connection.close()
                    self.assertEqual(response.status, 202)
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(result, [0])
                    self.assertTrue(server.state.closing)
                    self.assertEqual(server.socket.fileno(), -1)
                finally:
                    if thread.is_alive():
                        server.shutdown()
                        thread.join(timeout=3)
                    server.server_close()


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.factory = Factory()
        assets = self.directory / "webui"
        assets.mkdir()
        (assets / "index.html").write_text("<!doctype html><title>本地控制台</title>", encoding="utf-8")
        (assets / "app.js").write_text("'use strict';", encoding="utf-8")
        (assets / "style.css").write_text("body{color:#111}", encoding="utf-8")
        self.state = ConsoleState(self.directory, popen_factory=self.factory, stop_grace=0.02)
        self.server = create_server(self.directory, port=0, state=self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        for child in self.factory.children:
            child.finish()
        self.state.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def request(self, method, path, value=None, headers=None, authorized=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = dict(headers or {})
        body = None
        if method == "POST":
            body = json.dumps({} if value is None else value)
            headers.setdefault("Content-Type", "application/json")
            if authorized:
                headers["X-Console-Token"] = self.state.token
                headers.setdefault("Origin", f"http://127.0.0.1:{self.port}")
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_schedules_through_api_and_through_due_dispatch(self):
        base = datetime(2026, 11, 30, 10, tzinfo=timezone(timedelta(hours=8)))
        path = "/api/schedules"
        first = {"time": "10:01", "action": "run", "config": {"app": "lepao", "pace": 5.5}}
        next_task = {"time": "10:02", "action": "offline", "config": {"app": "lepao"}}
        uncalibrated = {"time": "10:03", "action": "run", "config": {"app": "sports-world"}}
        self.assertEqual(self.request("POST", path, first)[0], 403)
        with patch("web_console.datetime", wraps=datetime) as clock:
            clock.now.return_value = base
            status, _, body = self.request("POST", path, first, authorized=True)
            self.assertEqual(status, 200, body)
            tasks = json.loads(body)["schedules"]
            self.assertEqual(len(tasks), 1)
            self.assertNotIn("config", tasks[0])
            identifier = tasks[0]["id"]
            self.assertEqual(self.request("POST", path, {"id": identifier, "enabled": False}, authorized=True)[0], 200)
            self.assertEqual(self.request("POST", path, {"id": identifier, "enabled": True}, authorized=True)[0], 200)
            self.assertEqual(self.request("POST", path, next_task, authorized=True)[0], 200)
            self.assertEqual(self.request("POST", path, uncalibrated, authorized=True)[0], 200)
        self.assertEqual(self.factory.children, [])
        self.state.save_config({"pace": 6.4})
        self.state.dispatch_schedules(base + timedelta(minutes=1))
        self.state.dispatch_schedules(base + timedelta(minutes=2))
        self.assertEqual(len(self.factory.children), 1)
        command = self.factory.children[0].command
        self.assertEqual(command[command.index("--pace") + 1], "5.5")
        self.assertEqual(self.state.config["pace"], 6.4)
        self.factory.children[0].finish()
        wait_for(lambda: self.state.job.status == "completed")
        self.state.dispatch_schedules(base + timedelta(minutes=3))
        self.assertEqual(len(self.factory.children), 1)

        stored = json.loads(self.request("GET", "/api/bootstrap")[2])["schedules"]
        by_time = {task["time"]: task for task in stored}
        self.assertEqual(by_time["10:01"]["last_result"], "started")
        self.assertEqual(by_time["10:02"]["last_result"], "skipped")
        self.assertEqual(by_time["10:03"]["last_result"], "skipped")
        self.assertIn("五点路线校准", by_time["10:03"]["last_message"])
        restarted = ConsoleState(self.directory, popen_factory=self.factory)
        restarted.dispatch_schedules(base + timedelta(minutes=1))
        self.assertEqual(len(self.factory.children), 1)
        reply = self.request("POST", path, {"id": identifier, "delete": True}, authorized=True)
        self.assertEqual(reply[0], 200, reply[2])
        self.assertEqual([task["time"] for task in json.loads(reply[2])["schedules"]], ["10:02", "10:03"])

    def test_health_bootstrap_and_static_assets_are_utf8_and_do_not_spawn(self):
        status, headers, payload = self.request("GET", "/api/bootstrap")
        data = json.loads(payload)
        self.assertEqual(status, 200)
        self.assertEqual(data["token"], self.state.token)
        self.assertEqual(data["status"]["job"]["status"], "idle")
        self.assertEqual(data["status"]["road_plan"]["status"], "missing")
        self.assertIn("no-store", headers["Cache-Control"])
        status, headers, payload = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("本地控制台", payload.decode("utf-8"))
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.request("GET", "/health")[0], 200)
        self.assertEqual(self.factory.children, [])

    def test_health_and_bootstrap_share_the_original_running_build_identity(self):
        health = json.loads(self.request("GET", "/health")[2])
        bootstrap = json.loads(self.request("GET", "/api/bootstrap")[2])
        for key, expected in self.state.identity.items():
            self.assertEqual(health[key], expected)
            self.assertEqual(bootstrap[key], expected)
        self.assertEqual(health["project_path"], str(self.directory.resolve()))
        self.assertEqual(health["pid"], os.getpid())
        self.assertEqual(health["api_version"], API_VERSION)
        (self.directory / "web_console.py").write_text("a newer build on disk", encoding="utf-8")
        self.assertNotEqual(source_build_id(self.directory), health["build_id"])
        self.assertEqual(json.loads(self.request("GET", "/health")[2]), health)
        self.assertEqual(json.loads(self.request("GET", "/api/bootstrap")[2])["build_id"], health["build_id"])

    def test_shutdown_requires_valid_session_origin_host_and_empty_schema(self):
        attempts = (
            ({}, False, 403),
            ({"X-Console-Token": "wrong"}, False, 403),
            ({"Origin": "http://attacker.example"}, True, 403),
            ({"Origin": f"http://localhost:{self.port}"}, True, 403),
            ({"Host": f"attacker.example:{self.port}"}, True, 403),
            ({"Sec-Fetch-Site": "cross-site"}, True, 403),
        )
        for headers, authorized, expected in attempts:
            with self.subTest(headers=headers):
                status = self.request("POST", "/api/shutdown", headers=headers, authorized=authorized)[0]
                self.assertEqual(status, expected)
                self.assertFalse(self.state.closing)
                self.assertTrue(self.thread.is_alive())
        self.assertEqual(self.request("POST", "/api/shutdown", {"force": True}, authorized=True)[0], 400)
        self.assertFalse(self.state.closing)
        self.assertEqual(self.factory.children, [])

    def test_idle_shutdown_is_accepted_and_prevents_followup_mutations(self):
        status, _, payload = self.request("POST", "/api/shutdown", authorized=True)
        self.assertEqual(status, 202)
        self.assertTrue(json.loads(payload)["shutting_down"])
        self.assertTrue(self.state.closing)
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())
        with self.assertRaises(ConsoleError):
            self.state.start_job("check", self.state.config)
        with self.assertRaises(ConsoleError):
            self.state.save_config({"pace": 5.5})
        self.assertEqual(self.factory.children, [])

    def test_busy_and_stopping_shutdown_are_rejected_without_stopping_the_child(self):
        self.state.stop_grace = 2
        self.state.start_job("check", self.state.config)
        child = self.factory.children[-1]
        for expected in ("running", "stopping"):
            with self.subTest(status=expected):
                self.assertEqual(self.state.job.status, expected)
                status, _, payload = self.request("POST", "/api/shutdown", authorized=True)
                self.assertEqual(status, 409)
                self.assertIn("运行或清理", json.loads(payload)["error"])
                self.assertFalse(self.state.closing)
                self.assertFalse(child.terminated)
                self.assertIsNone(child.poll())
                self.assertTrue(self.thread.is_alive())
            if expected == "running":
                self.assertFalse(self.state.job.stop_requested)
                self.state.stop_job()
        child.finish()
        wait_for(lambda: self.state.job.status == "stopped")

    def test_completed_child_allows_http_shutdown(self):
        self.state.start_job("check", self.state.config)
        self.factory.children[-1].finish()
        wait_for(lambda: self.state.job.status == "completed")
        self.assertEqual(self.request("POST", "/api/shutdown", authorized=True)[0], 202)
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def test_token_origin_and_host_guards_reject_cross_site_mutations(self):
        self.assertEqual(self.request("POST", "/api/stop")[0], 403)
        self.assertEqual(self.request("POST", "/api/stop", headers={"X-Console-Token": "wrong"})[0], 403)
        self.assertEqual(self.request("POST", "/api/stop", authorized=True,
                                      headers={"Origin": "http://attacker.example"})[0], 403)
        self.assertEqual(self.request("POST", "/api/stop", authorized=True,
                                      headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("GET", "/api/bootstrap", headers={"Host": f"attacker.example:{self.port}"})[0], 403)
        self.assertEqual(self.factory.children, [])

    def test_valid_job_http_request_uses_fake_child_and_conflict_then_completion(self):
        body = {"action": "check", "config": self.state.config}
        status, _, payload = self.request("POST", "/api/jobs", body, authorized=True)
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(payload)["job"]["status"], "running")
        self.assertEqual(self.request("POST", "/api/jobs", body, authorized=True)[0], 409)
        child = self.factory.children[0]
        child.stdout.lines.put("自检完成\n")
        child.finish(0)
        wait_for(lambda: self.state.job.status == "completed")
        status, _, payload = self.request("GET", "/api/status?after=0")
        data = json.loads(payload)
        self.assertEqual(status, 200)
        self.assertEqual(data["job"]["status"], "completed")
        self.assertTrue(any(row["text"] == "自检完成" for row in data["logs"]))

    def test_schema_content_type_cursor_and_path_traversal_are_rejected(self):
        self.assertEqual(self.request("POST", "/api/config", {"config": {"pace": "6"}}, authorized=True)[0], 400)
        self.assertEqual(self.request("POST", "/api/jobs", {"action": "check", "config": {}, "shell": True}, authorized=True)[0], 400)
        self.assertEqual(self.request("POST", "/api/stop", headers={"Content-Type": "text/plain"}, authorized=True)[0], 415)
        self.assertEqual(self.request("GET", "/api/status?after=-1")[0], 400)
        self.assertEqual(self.request("GET", "/%2e%2e/web_console.py")[0], 404)
        self.assertEqual(self.request("GET", "/web_console.py")[0], 404)
        self.assertEqual(self.factory.children, [])

    def test_config_save_and_idempotent_idle_stop(self):
        status, _, payload = self.request("POST", "/api/config", {"config": {"pace": 5.5}}, authorized=True)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["config"]["pace"], 5.5)
        self.assertTrue(self.state.config_path.is_file())
        self.assertEqual(self.request("POST", "/api/stop", authorized=True)[0], 200)
        self.assertEqual(self.factory.children, [])


if __name__ == "__main__":
    unittest.main()
