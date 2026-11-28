"""Manual-route console contract with an invented campus and no device calls."""
import json
from pathlib import Path
import tempfile
import unittest

from campus_road_planner import RoadPlan
from lepao.geo import offset_meters
from tests.test_web_console import Factory, write_route
from web_console import ConsoleError, ConsoleState, validate_config


class ManualConsoleWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        self.route = write_route(self.project)

        def coordinate(east, north):
            return list(reversed(offset_meters(*self.route.origin, north, east)))

        road = [(-350, -300), (350, -300), (350, 300), (-350, 300), (-350, -300)]
        boundary = [(-450, -450), (450, -450), (450, 450), (-450, 450), (-450, -450)]
        network = {"type": "FeatureCollection", "properties": {
            "source": "invented manual-route integration fixture", "attribution": "test authors",
            "provenance": "synthetic campus; no real campus correspondence", "reviewed": True,
        }, "features": [
            {"type": "Feature", "properties": {"kind": "campus_boundary"},
             "geometry": {"type": "Polygon", "coordinates": [[coordinate(*p) for p in boundary]]}},
            {"type": "Feature", "properties": {"kind": "road"},
             "geometry": {"type": "LineString", "coordinates": [coordinate(*p) for p in road]}},
        ]}
        network_path = self.project / "manual-roads.geojson"
        network_path.write_text(json.dumps(network), encoding="utf-8")
        self.factory = Factory()
        self.state = ConsoleState(self.project, popen_factory=self.factory)
        self.addCleanup(self.state.close)
        pin = next(point for point in self.route.points if point.mandatory)
        self.points = [[pin.latitude, pin.longitude],
                       list(offset_meters(*self.route.origin, 300, -350)),
                       list(offset_meters(*self.route.origin, 300, 350))]
        self.config = validate_config({
            "planning_method": "manual", "manual_waypoints": self.points,
            "road_path": "manual-roads.geojson", "cps": 1, "mandatory_cps": 1,
            "jitter_m": 1,
        })

    def test_manual_points_survive_save_plan_restart_and_execution_arguments(self):
        preview = self.state.plan_roads(self.config)
        self.assertTrue(preview["available"], preview["error"])
        plan = RoadPlan.from_dict(preview["plan"])
        self.assertEqual(plan.planning_method, "manual")
        self.assertEqual([list(point) for point in plan.manual_waypoints], self.points)
        self.assertGreaterEqual(plan.planned_distance_m, 2050 - 1e-6)
        self.assertLessEqual(plan.checkpoint_distance_m, plan.road_join_distance_m)
        self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                            for a, b in zip(plan.path[plan.road_join_path_index:],
                                            plan.path[plan.road_join_path_index + 1:])))
        self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                            for a, b in zip(plan.extension_loop, plan.extension_loop[1:])))
        restored = ConsoleState(self.project, popen_factory=self.factory)
        self.addCleanup(restored.close)
        self.assertEqual(restored.config["manual_waypoints"], self.points)
        command = restored.build_command("run", restored.config)
        self.assertEqual(command[command.index("--planning-method") + 1], "manual")
        self.assertEqual(json.loads(command[command.index("--manual-waypoints-json") + 1]), self.points)
        self.assertEqual(command[command.index("--expected-plan-sha256") + 1], preview["plan_sha256"])
        self.assertEqual(self.factory.children, [])

    def test_reordered_points_invalidate_the_saved_plan_without_creating_a_process(self):
        result = self.state.plan_roads(self.config)
        self.assertTrue(result["available"], result["error"])
        changed = dict(self.config, manual_waypoints=[self.points[0], self.points[2], self.points[1]])
        with self.assertRaisesRegex(ConsoleError, "完整路线"):
            self.state.build_command("run", changed)
        self.assertEqual(self.factory.children, [])


if __name__ == "__main__":
    unittest.main()
