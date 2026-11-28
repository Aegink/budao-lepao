"""Contract checks for road replay; all geometry is invented test data."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import campus_run
from campus_road_planner import plan_road_route
from lepao.geo import offset_meters
from tools import offline_road_check
from web_road_plans import build_road_plan
from tests.test_campus_road_planner import network, prepared


class OfflineRoadCheckTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        self.route_path = self.project / "route.json"
        self.road_path = self.project / "roads.geojson"
        self.route = prepared()
        self.route.save(self.route_path)
        self.road_path.write_text(json.dumps(network()), encoding="utf-8")
        self.config = {"app": "sports-world", "vm_index": 1, "pace": 6.0, "km": .1,
                       "cps": 1, "mandatory_cps": 1, "auto_start": False, "auto_finish": False,
                       "skip_check": False, "start_lat": None, "start_lon": None,
                       "apk_path": "unused.apk", "route_path": "route.json", "road_path": "roads.geojson",
                       "routing_mode": "obstacle_avoidance", "jitter_m": 3.0,
                       "planning_method": "automatic", "manual_waypoints": [], "cadence_spm": None,
                       "sensor_mode": "shake"}

    def cached(self):
        result = build_road_plan(self.project, self.config)
        self.assertTrue(result["available"], result["error"])
        return result

    def plan(self, mode="obstacle_avoidance", jitter_m=3):
        return plan_road_route(self.route, self.road_path, count=1, target_m=100,
                               mode=mode, jitter_m=jitter_m)

    def test_replays_real_cursor_and_gps_output_in_both_modes_with_three_meter_limit(self):
        for mode in ("obstacle_avoidance", "roads_only"):
            with self.subTest(mode=mode):
                plan = self.plan(mode)
                original = campus_run.CampusRunner._apply_road_position
                with patch.object(campus_run.CampusRunner, "_apply_road_position", autospec=True,
                                  side_effect=original) as apply:
                    report = offline_road_check.run_checks(plan)
                self.assertTrue(report["overall_pass"], report)
                self.assertTrue(report["offline_only"])
                self.assertEqual(report["validation_kind"], "road-execution")
                self.assertGreater(apply.call_count, 100)
                self.assertEqual(len(report["results"]), 3)
                self.assertTrue(all(result["passed"] and result["checks"] for result in report["results"]))
                stats = report["results"][0]["statistics"]
                self.assertGreater(stats["gps_write_count"], 100)
                self.assertLessEqual(stats["max_offset_m"], 3.00001)
                self.assertLessEqual(stats["max_cone_angle_degrees"], 50.0001)
                self.assertGreaterEqual(stats["min_actual_forward_m"], -1e-6)
                self.assertAlmostEqual(stats["ideal_distance_m"], stats["main_distance_m"] + stats["extension_loop_m"], places=4)

    def test_zero_jitter_uses_centerline_and_reports_zero_offset(self):
        report = offline_road_check.run_checks(self.plan(jitter_m=0))
        self.assertTrue(report["overall_pass"], report)
        self.assertEqual(report["results"][0]["statistics"]["max_offset_m"], 0)

    def test_fresh_cache_is_verified_without_replanning_or_modifying_it(self):
        cached = self.cached()
        path = self.project / ".webui" / "road-plan.json"
        before = path.read_bytes()
        with patch.object(offline_road_check, "plan_road_route", side_effect=AssertionError("cache cannot replan")):
            plan, info = offline_road_check.load_plan(project_dir=self.project,
                                                     expected_plan_sha256=cached["plan_sha256"])
        self.assertEqual(info["kind"], "fresh-cache")
        self.assertEqual(info["config"], self.config)
        self.assertEqual(info["plan_sha256"], cached["plan_sha256"])
        self.assertEqual(plan.jitter_m, 3)
        self.assertEqual(path.read_bytes(), before)

    def test_stale_cache_and_expected_hash_mismatch_never_replan_or_fall_back(self):
        self.cached()
        with patch.object(offline_road_check, "plan_road_route", side_effect=AssertionError("no fallback")) as planner:
            with self.assertRaisesRegex(ValueError, "哈希不一致"):
                offline_road_check.load_plan(project_dir=self.project, expected_plan_sha256="0" * 64)
            self.route_path.write_bytes(self.route_path.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "不再有效"):
                offline_road_check.load_plan(project_dir=self.project)
        planner.assert_not_called()

    def test_explicit_config_and_overrides_plan_offline_without_creating_a_console_cache(self):
        config_path = self.project / "settings.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        plan, info = offline_road_check.load_plan(project_dir=self.project, config=config_path,
                                                 routing_mode="roads_only", jitter_m=0)
        self.assertEqual(plan.mode, "roads_only")
        self.assertEqual(plan.jitter_m, 0)
        self.assertEqual(info["config"]["start_lat"], None)
        self.assertFalse((self.project / ".webui").exists())

    def test_report_contains_exact_cached_config_hash_and_chinese_scenarios(self):
        cached = self.cached()
        output = self.project / "result.json"
        with patch("sys.stdout", new_callable=io.StringIO):
            result = offline_road_check.main(["--plan-cache", str(self.project / ".webui" / "road-plan.json"),
                                               "--expected-plan-sha256", cached["plan_sha256"], "--report", str(output)])
        self.assertEqual(result, 0)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["validation_kind"], "road-execution")
        self.assertEqual(report["config"], self.config)
        self.assertEqual(report["plan_sha256"], cached["plan_sha256"])
        self.assertTrue(all(any("\u4e00" <= char <= "\u9fff" for char in row["scenario"]) for row in report["results"]))

    def test_missing_or_stale_cache_writes_a_failed_report_and_exits_two_without_execution(self):
        output = self.project / "failed.json"
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.cached()
                    self.road_path.write_bytes(self.road_path.read_bytes() + b"\n")
                with patch("sys.stdout", new_callable=io.StringIO), \
                        patch.object(offline_road_check, "run_checks", side_effect=AssertionError("invalid cache cannot execute")) as execute:
                    result = offline_road_check.main(["--project-dir", str(self.project), "--report", str(output)])
                self.assertEqual(result, 2)
                execute.assert_not_called()
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertFalse(report["overall_pass"])
                self.assertEqual(report["validation_kind"], "road-execution")
                self.assertIsNone(report["plan_sha256"])

    def test_guard_rejects_any_future_device_subprocess_or_network_regression(self):
        plan = self.plan()

        def forbidden_output(_runner, _step):
            subprocess.run(["this-must-never-launch"])

        with patch.object(campus_run.CampusRunner, "_apply_road_position", forbidden_output):
            report = offline_road_check.run_checks(plan)
        self.assertFalse(report["overall_pass"])
        safety = report["results"][2]
        self.assertFalse(safety["checks"]["未调用设备或网络"])
        self.assertIn("禁止", safety["error"])

    def test_an_unsafe_or_excessive_output_is_detected_instead_of_trusting_the_executor(self):
        plan = self.plan()

        def wrong_output(runner, step):
            runner.c.set_wgs84(*offset_meters(*step.position, 10, 0))

        with patch.object(campus_run.CampusRunner, "_apply_road_position", wrong_output):
            report = offline_road_check.run_checks(plan)
        self.assertFalse(report["overall_pass"])
        self.assertFalse(report["results"][1]["checks"]["浮动不超过三米及计划上限"])
        self.assertFalse(report["results"][2]["checks"]["相邻输出整段通过真实安全检查"])
        self.assertIsNotNone(report["results"][0]["failure"]["ideal_position"])


if __name__ == "__main__":
    unittest.main()
