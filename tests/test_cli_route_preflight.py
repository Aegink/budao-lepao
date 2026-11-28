"""Validate final route arguments before locks, discovery, or device actions."""
import io
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import campus_run
import campus_road_planner
from lepao.geo import offset_meters
from sports_world_route import PreparedRoute, RoutePoint


class ReachedLockBoundary(Exception):
    """A valid preflight reached the mocked lock, before any device work."""


class RoutePreflightTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def valid_route(self):
        origin = (31.6, 120.5)
        offsets = ((100, 0), (150, 100), (-150, 100), (50, -150), (-100, -100))
        points = tuple(RoutePoint("point-%d" % index,
                                  *offset_meters(*origin, *offset), index == 0)
                       for index, offset in enumerate(offsets))
        route = PreparedRoute(origin, points, (1080, 1920), ((0, -1), (1, 0)))
        filename = self.root / "valid route.json"
        route.save(filename)
        return filename

    def assert_rejected_without_device_work(self, arguments):
        with patch.object(campus_run.sys, "argv", ["campus_run.py", *arguments]), \
                patch.object(campus_run, "discover_mumu", side_effect=AssertionError("device discovery is forbidden")) as discover, \
                patch.object(campus_run, "_acquire_run_lock", side_effect=AssertionError("run lock is forbidden")) as acquire_lock, \
                patch.object(campus_run, "MuMuLocationClient", side_effect=AssertionError("device construction is forbidden")) as client, \
                patch.object(campus_run, "_watch_parent_input", side_effect=AssertionError("watcher is forbidden before argument validation")) as parent_watch, \
                patch("sys.stderr", new_callable=io.StringIO) as errors, \
                self.assertRaises(SystemExit) as caught:
            campus_run.main()
        self.assertEqual(caught.exception.code, 2)
        discover.assert_not_called()
        acquire_lock.assert_not_called()
        client.assert_not_called()
        parent_watch.assert_not_called()
        self.assertIn("error:", errors.getvalue())
        return errors.getvalue()

    def test_missing_route_option_is_rejected_before_lock_or_discovery(self):
        self.assert_rejected_without_device_work(["--app", "sports-world"])

    def test_nonexistent_route_file_is_rejected_before_lock_or_discovery(self):
        missing = self.root / "does not exist.json"
        message = self.assert_rejected_without_device_work([
            "--app", "sports-world", "--route", str(missing), "--auto-start"])
        self.assertIn(str(missing), message)

    def test_invalid_route_json_and_metadata_are_rejected_before_device_work(self):
        for index, contents in enumerate(("{not-json", "{}", "[]", '{"schema_version": 999}')):
            with self.subTest(contents=contents):
                filename = self.root / ("invalid-%d.json" % index)
                filename.write_text(contents, encoding="utf-8")
                self.assert_rejected_without_device_work([
                    "--app", "sports-world", "--route", str(filename)])

    def test_directory_instead_of_route_file_is_rejected_before_device_work(self):
        self.assert_rejected_without_device_work([
            "--app", "sports-world", "--route", str(self.root)])

    def test_help_does_not_read_route_or_open_any_device_boundary(self):
        with patch.object(campus_run.sys, "argv", [
                "campus_run.py", "--app", "sports-world", "--route",
                str(self.root / "missing.json"), "--parent-stdin", "--help"]), \
                patch.object(campus_run.PreparedRoute, "load", side_effect=AssertionError("help must not read routes")) as load, \
                patch.object(campus_run, "discover_mumu", side_effect=AssertionError("help must not discover devices")) as discover, \
                patch.object(campus_run, "_acquire_run_lock", side_effect=AssertionError("help must not acquire a lock")) as acquire_lock, \
                patch.object(campus_run, "_watch_parent_input", side_effect=AssertionError("help must not create a watcher")) as parent_watch, \
                patch("sys.stdout", new_callable=io.StringIO) as output, \
                self.assertRaises(SystemExit) as caught:
            campus_run.main()
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--route", output.getvalue())
        load.assert_not_called()
        discover.assert_not_called()
        acquire_lock.assert_not_called()
        parent_watch.assert_not_called()

    def test_user_route_override_is_the_only_file_loaded_before_lock(self):
        valid = self.valid_route()
        missing_default = self.root / "missing-default.json"
        real_load = campus_run.PreparedRoute.load
        with patch.object(campus_run.sys, "argv", [
                "campus_run.py", "--app", "sports-world", "--route", str(missing_default),
                "--route", str(valid)]), \
                patch.object(campus_run.PreparedRoute, "load", wraps=real_load) as load, \
                patch.object(campus_road_planner, "plan_road_route", return_value=SimpleNamespace()) as plan, \
                patch.object(campus_run, "_acquire_run_lock", side_effect=ReachedLockBoundary) as acquire_lock, \
                patch.object(campus_run, "discover_mumu", side_effect=AssertionError("device discovery is forbidden")) as discover, \
                self.assertRaises(ReachedLockBoundary):
            campus_run.main()
        load.assert_called_once_with(str(valid))
        self.assertEqual(plan.call_args.kwargs["mode"], "obstacle_avoidance")
        self.assertEqual(plan.call_args.kwargs["jitter_m"], 3)
        acquire_lock.assert_called_once_with()
        discover.assert_not_called()

    def test_invalid_final_override_is_not_masked_by_an_earlier_valid_route(self):
        valid = self.valid_route()
        missing_override = self.root / "missing-override.json"
        real_load = campus_run.PreparedRoute.load
        with patch.object(campus_run.PreparedRoute, "load", wraps=real_load) as load:
            self.assert_rejected_without_device_work([
                "--app", "sports-world", "--route", str(valid), "--route", str(missing_override)])
        load.assert_called_once_with(str(missing_override))

    def test_unavailable_road_network_is_rejected_before_any_device_boundary(self):
        route = self.valid_route()
        message = self.assert_rejected_without_device_work([
            "--app", "sports-world", "--route", str(route),
            "--road-network", str(self.root / "missing roads.geojson")])
        self.assertIn("道路规划失败", message)

    def test_planner_error_is_rejected_before_parent_watch_lock_or_discovery(self):
        route = self.valid_route()
        with patch.object(campus_road_planner, "plan_road_route", side_effect=ValueError("checkpoint is unreachable")):
            message = self.assert_rejected_without_device_work([
                "--app", "sports-world", "--route", str(route), "--parent-stdin"])
        self.assertIn("checkpoint is unreachable", message)

    def test_hash_mismatch_never_starts_a_different_route_than_the_preview(self):
        route = self.valid_route()
        plan = SimpleNamespace(to_json=lambda: '{"path":"new geometry"}')
        with patch.object(campus_road_planner, "plan_road_route", return_value=plan):
            message = self.assert_rejected_without_device_work([
                "--app", "sports-world", "--route", str(route),
                "--expected-plan-sha256", "0" * 64, "--parent-stdin"])
        self.assertIn("预览不一致", message)

    def test_matching_preview_hash_and_selected_mode_are_validated_before_the_lock(self):
        route = self.valid_route()
        plan = SimpleNamespace(to_json=lambda: '{"path":"fixed geometry"}')
        fingerprint = hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest()
        with patch.object(campus_run.sys, "argv", [
                "campus_run.py", "--app", "sports-world", "--route", str(route),
                "--road-network", "selected.geojson", "--routing-mode", "roads_only", "--jitter-m", ".4",
                "--expected-plan-sha256", fingerprint]), \
                patch.object(campus_road_planner, "plan_road_route", return_value=plan) as planner, \
                patch.object(campus_run, "_acquire_run_lock", side_effect=ReachedLockBoundary), \
                patch.object(campus_run, "discover_mumu", side_effect=AssertionError("no device discovery")) as discover, \
                self.assertRaises(ReachedLockBoundary):
            campus_run.main()
        self.assertEqual(planner.call_args.args[1], "selected.geojson")
        self.assertEqual(planner.call_args.kwargs, {"count": 3, "target_m": 2050,
                                                   "mode": "roads_only", "jitter_m": .4,
                                                   "planning_method": "automatic", "manual_waypoints": []})
        discover.assert_not_called()

    def test_free_run_and_invalid_jitter_cannot_bypass_offline_road_preflight(self):
        self.assert_rejected_without_device_work(["--app", "sports-world", "--cps", "0"])
        for value in ("-1", "3.1", "nan", "inf"):
            with self.subTest(value=value):
                self.assert_rejected_without_device_work([
                    "--app", "sports-world", "--route", str(self.valid_route()), "--jitter-m", value])

    def test_manual_json_shape_and_bounds_are_rejected_before_any_device_boundary(self):
        for payload in ("not-json", "[]", "{}", "[[true,120]]", "[[31,NaN]]", "[[86,120]]",
                        "[[120,31]]", "[[31,181]]", "[[31,120,1]]", "[" + ",".join(["[31,120]"] * 65) + "]"):
            with self.subTest(payload=payload[:40]):
                self.assert_rejected_without_device_work([
                    "--app", "sports-world", "--route", str(self.valid_route()),
                    "--planning-method", "manual", "--manual-waypoints-json", payload, "--parent-stdin"])

    def test_manual_point_order_is_passed_to_the_offline_planner_before_lock_or_discovery(self):
        route = self.valid_route()
        points = [[31.6001, 120.5001], [31.6002, 120.5003]]
        import json
        with patch.object(campus_run.sys, "argv", [
                "campus_run.py", "--app", "sports-world", "--route", str(route),
                "--planning-method", "manual", "--manual-waypoints-json", json.dumps(points)]), \
                patch.object(campus_road_planner, "plan_road_route", return_value=SimpleNamespace()) as planner, \
                patch.object(campus_run, "_acquire_run_lock", side_effect=ReachedLockBoundary), \
                patch.object(campus_run, "discover_mumu", side_effect=AssertionError("no discovery")), \
                self.assertRaises(ReachedLockBoundary):
            campus_run.main()
        self.assertEqual(planner.call_args.kwargs["planning_method"], "manual")
        self.assertEqual(planner.call_args.kwargs["manual_waypoints"], points)


if __name__ == "__main__":
    unittest.main()
