"""Offline preview cache tests with synthetic geometry and no device actions."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import campus_road_planner
from sports_world_route import PreparedRoute
import web_road_plans
from tests.test_campus_road_planner import network, position, prepared


class RoadPlanCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        self.route_path = self.project / "route.json"
        self.road_path = self.project / "roads.geojson"
        prepared().save(self.route_path)
        self.road_path.write_text(json.dumps(network()), encoding="utf-8")
        self.algorithm = self.project / "planner-source.py"
        self.algorithm.write_bytes(web_road_plans.PLANNER_SOURCE.read_bytes())
        source_patch = patch.object(web_road_plans, "PLANNER_SOURCE", self.algorithm)
        source_patch.start()
        self.addCleanup(source_patch.stop)
        self.cache_logic = self.project / "cache-logic-source.py"
        self.cache_logic.write_bytes(web_road_plans.CACHE_LOGIC_SOURCE.read_bytes())
        cache_patch = patch.object(web_road_plans, "CACHE_LOGIC_SOURCE", self.cache_logic)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.config = {
            "app": "sports-world", "vm_index": 1, "pace": 6.0, "km": 2.05,
            "cps": 3, "mandatory_cps": 1, "auto_start": True, "auto_finish": True,
            "skip_check": False, "start_lat": None, "start_lon": None,
            "apk_path": "fixture.apk", "route_path": "route.json", "road_path": "roads.geojson",
            "routing_mode": "obstacle_avoidance", "jitter_m": 3.0,
            "planning_method": "automatic", "manual_waypoints": [],
        }

    @property
    def cache_path(self):
        return self.project / ".webui" / "road-plan.json"

    def build(self, **changes):
        config = dict(self.config, **changes)
        result = web_road_plans.build_road_plan(self.project, config, route_verified=True)
        self.assertTrue(result["available"], result["error"])
        self.assertEqual(result["status"], "ready")
        return result

    def assert_not_executable(self, result, status):
        self.assertFalse(result["available"])
        self.assertEqual(result["status"], status)
        self.assertIsNone(result["plan"])
        self.assertIsNone(result["plan_sha256"])

    def test_missing_cache_is_read_only_and_does_not_even_plan_or_create_runtime_files(self):
        with patch.object(campus_road_planner, "plan_road_route", side_effect=AssertionError("must not plan")) as plan, \
                patch.object(web_road_plans, "_inputs", side_effect=AssertionError("missing cache needs no input hashing")):
            result = web_road_plans.read_road_plan(self.project, self.config)
        self.assert_not_executable(result, "missing")
        self.assertFalse((self.project / ".webui").exists())
        plan.assert_not_called()

    def test_both_modes_have_distinct_bound_signatures_and_preserve_complete_config(self):
        free = self.build()
        strict = self.build(routing_mode="roads_only")
        self.assertNotEqual(free["signature"], strict["signature"])
        self.assertNotEqual(free["config_key"], strict["config_key"])
        self.assertEqual(free["config"], self.config)
        self.assertIn("start_lat", free["config"])
        self.assertIsNone(free["config"]["start_lat"])
        self.assertEqual(strict["plan"]["mode"], "roads_only")
        restored = web_road_plans.read_road_plan(self.project, dict(self.config, routing_mode="roads_only"), True)
        self.assertEqual(restored, strict)

    def test_plan_hash_matches_the_cli_recalculation_with_identical_parameters(self):
        for mode in ("obstacle_avoidance", "roads_only"):
            with self.subTest(mode=mode):
                result = self.build(routing_mode=mode, jitter_m=.4)
                recomputed = campus_road_planner.plan_road_route(
                    PreparedRoute.load(self.route_path), self.road_path,
                    count=3, target_m=2050, mode=mode, jitter_m=.4)
                self.assertEqual(result["plan_sha256"], hashlib.sha256(recomputed.to_json().encode("utf-8")).hexdigest())
                self.assertEqual(result["plan"], json.loads(recomputed.to_json()))

    def test_config_changes_including_non_geometric_options_make_a_cached_plan_stale(self):
        self.build()
        for change in ({"km": 2.1}, {"pace": 5.5}, {"vm_index": 0}, {"auto_finish": False},
                       {"jitter_m": 0}, {"routing_mode": "roads_only"}, {"start_lat": 31.2, "start_lon": 120.2}):
            with self.subTest(change=change):
                result = web_road_plans.read_road_plan(self.project, dict(self.config, **change), True)
                self.assert_not_executable(result, "stale")

    def test_route_and_network_content_changes_are_detected_even_with_unchanged_size_and_mtime(self):
        for source in (self.route_path, self.road_path):
            with self.subTest(source=source):
                self.build()
                payload = source.read_bytes()
                stat = source.stat()
                changed = bytearray(payload)
                changed[-1] = ord(" ") if changed[-1] != ord(" ") else ord("\n")
                source.write_bytes(changed)
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                result = web_road_plans.read_road_plan(self.project, self.config, True)
                self.assert_not_executable(result, "stale")
                source.write_bytes(payload)

    def test_same_content_rewrite_and_planner_source_change_both_invalidate_cache(self):
        self.build()
        original = self.route_path.stat()
        os.utime(self.route_path, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000))
        self.assert_not_executable(web_road_plans.read_road_plan(self.project, self.config), "stale")
        self.build()
        self.algorithm.write_bytes(self.algorithm.read_bytes() + b"\n# algorithm changed\n")
        self.assert_not_executable(web_road_plans.read_road_plan(self.project, self.config), "stale")

    def test_cache_logic_changes_also_invalidate_a_ready_plan(self):
        self.build()
        self.cache_logic.write_bytes(self.cache_logic.read_bytes() + b"\n# cache policy changed\n")
        self.assert_not_executable(web_road_plans.read_road_plan(self.project, self.config), "stale")

    def test_manual_point_order_and_automatic_drafts_are_bound_to_cache_and_plan_hash(self):
        route = PreparedRoute.load(self.route_path)
        ordered = [[route.points[index].latitude, route.points[index].longitude] for index in (4, 0, 1)]
        manual = self.build(planning_method="manual", manual_waypoints=ordered)
        self.assertEqual(manual["plan"]["planning_method"], "manual")
        self.assertEqual(manual["plan"]["manual_waypoints"], ordered)
        self.assertFalse(manual["plan"]["checkpoints"][0]["mandatory"])
        changed = dict(manual["config"], manual_waypoints=list(reversed(ordered)))
        self.assert_not_executable(web_road_plans.read_road_plan(self.project, changed), "stale")
        draft = self.build(manual_waypoints=ordered)
        plain = self.build()
        self.assertEqual(draft["plan"]["path"], plain["plan"]["path"], "automatic drafts must not change executed geometry")
        self.assertNotEqual(draft["signature"], plain["signature"])
        self.assertNotEqual(draft["plan_sha256"], plain["plan_sha256"], "the preserved draft must still be bound into the plan")

    def test_read_never_runs_planning_or_full_geometric_validation(self):
        self.build()
        with patch.object(campus_road_planner, "plan_road_route", side_effect=AssertionError("read cannot plan")), \
                patch.object(campus_road_planner.RoadPlan, "from_json", side_effect=AssertionError("read cannot rebuild geometry")), \
                patch.object(campus_road_planner, "_validate_plan", side_effect=AssertionError("read cannot scan geometry")), \
                patch.object(campus_road_planner.RoadSafety, "segment_allowed", side_effect=AssertionError("read cannot check all segments")), \
                patch("subprocess.Popen", side_effect=AssertionError("no child processes")), \
                patch("subprocess.run", side_effect=AssertionError("no devices")), \
                patch("socket.socket", side_effect=AssertionError("no network")):
            result = web_road_plans.read_road_plan(self.project, self.config, True)
        self.assertTrue(result["available"], result["error"])

    def test_explicit_build_is_also_entirely_offline(self):
        with patch("subprocess.Popen", side_effect=AssertionError("no child processes")), \
                patch("subprocess.run", side_effect=AssertionError("no devices")), \
                patch("socket.socket", side_effect=AssertionError("no network")):
            result = self.build()
        self.assertTrue(result["map"]["features"])
        self.assertEqual(result["map"], json.loads(self.road_path.read_text(encoding="utf-8")))
        coordinates = result["map"]["features"][0]["geometry"]["coordinates"][0][0]
        self.assertEqual(coordinates, list(reversed(position(-220, -220))))  # GeoJSON is longitude first.
        self.assertEqual(result["plan"]["path"][0], list(prepared().origin))  # RoadPlan is latitude first.
        self.assertIn("synthetic", result["source"]["source"])
        self.assertIn("不代表官方校道", result["source"]["notice"])

    def test_caller_verification_cannot_be_elevated_by_the_cache(self):
        result = web_road_plans.build_road_plan(self.project, self.config, route_verified=False)
        self.assertTrue(result["available"])
        self.assertFalse(result["route_verified"])
        self.assertTrue(web_road_plans.read_road_plan(self.project, self.config, True)["route_verified"])
        self.assertFalse(web_road_plans.read_road_plan(self.project, self.config, False)["route_verified"])

    def test_changed_source_during_planning_rejects_and_never_exposes_new_geometry(self):
        for source in (self.route_path, self.road_path, self.algorithm):
            with self.subTest(source=source):
                real_plan = campus_road_planner.plan_road_route

                def mutate_after_computation(*args, **kwargs):
                    plan = real_plan(*args, **kwargs)
                    source.write_bytes(source.read_bytes() + b"\n")
                    return plan

                with patch.object(campus_road_planner, "plan_road_route", side_effect=mutate_after_computation):
                    result = web_road_plans.build_road_plan(self.project, self.config, True)
                self.assert_not_executable(result, "error")
                self.assertIn("规划期间", result["error"])
                self.assertFalse(web_road_plans.read_road_plan(self.project, self.config, True)["available"])

    def test_failed_new_attempt_invalidates_the_previous_success_and_preserves_background(self):
        self.build()
        with patch.object(campus_road_planner, "plan_road_route", side_effect=ValueError("目标不可达")):
            failed = web_road_plans.build_road_plan(self.project, self.config, True)
        self.assert_not_executable(failed, "error")
        self.assertIn("目标不可达", failed["error"])
        self.assertTrue(failed["map"]["features"])
        read = web_road_plans.read_road_plan(self.project, self.config, True)
        self.assert_not_executable(read, "error")
        self.assertIn("目标不可达", read["error"])

    def test_atomic_save_never_replaces_a_cache_with_partial_json_and_cleans_temporary_files(self):
        real_replace = os.replace
        replacements = []

        def replace_complete(source, destination):
            self.assertEqual(Path(source).parent, self.cache_path.parent)
            container = json.loads(Path(source).read_text(encoding="utf-8"))
            replacements.append(container["result"]["status"])
            if container["result"]["status"] == "ready":
                previous = json.loads(self.cache_path.read_text(encoding="utf-8"))["result"]
                self.assertFalse(previous["available"])
                self.assertIsNone(previous["plan"])
            return real_replace(source, destination)

        with patch.object(web_road_plans.os, "replace", side_effect=replace_complete):
            self.build()
        self.assertEqual(replacements, ["error", "ready"])
        self.assertEqual(list(self.cache_path.parent.glob("*.tmp")), [])

    def test_failed_cache_write_never_falls_back_to_the_old_ready_plan(self):
        self.build()
        old_cache = self.cache_path.read_bytes()
        with patch.object(web_road_plans.os, "replace", side_effect=PermissionError("fixture cache is read-only")), \
                patch.object(campus_road_planner, "plan_road_route", side_effect=AssertionError("cannot plan without invalidation")):
            result = web_road_plans.build_road_plan(self.project, self.config, True)
        self.assert_not_executable(result, "error")
        self.assertEqual(self.cache_path.read_bytes(), old_cache)
        self.assert_not_executable(web_road_plans.read_road_plan(self.project, self.config, True), "error")
        self.assertEqual(list(self.cache_path.parent.glob("*.tmp")), [])
        # A later successful explicit attempt can clear the in-memory failure.
        self.build()
        self.assertTrue(web_road_plans.read_road_plan(self.project, self.config, True)["available"])

    def test_invalid_or_tampered_cache_never_exposes_an_executable_plan(self):
        self.build()
        original = self.cache_path.read_text(encoding="utf-8")
        broken = json.loads(original)
        broken["result"]["plan"]["path"][0][0] += .01
        for payload in ("not JSON", "[]", '{"cache_schema_version":999}', json.dumps(broken)):
            with self.subTest(payload=payload[:30]):
                self.cache_path.write_text(payload, encoding="utf-8")
                self.assert_not_executable(web_road_plans.read_road_plan(self.project, self.config, True), "error")

    def test_invalid_config_and_missing_sources_return_errors_without_old_success(self):
        self.build()
        for change in ({"jitter_m": float("nan")}, {"jitter_m": 3.01}, {"routing_mode": "guess"},
                       {"road_path": ""}, {"cps": True}):
            with self.subTest(change=change):
                result = web_road_plans.build_road_plan(self.project, dict(self.config, **change), True)
                self.assert_not_executable(result, "error")
        self.route_path.unlink()
        result = web_road_plans.build_road_plan(self.project, self.config, True)
        self.assert_not_executable(result, "error")
        self.assertTrue(result["map"]["features"])


if __name__ == "__main__":
    unittest.main()
