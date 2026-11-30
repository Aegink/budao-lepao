"""Synthetic campus geometry only; no claim of surveyed real-world roads."""
import json
from pathlib import Path
import tempfile
import unittest

from campus_road_planner import RoadPlan, RoadSafety, _Graph, _adjacency, plan_road_route
from lepao.geo import haversine, offset_meters
from sports_world_route import PreparedRoute, RoutePoint


ORIGIN = (0.1, 0.1)
PINS = ((100, -100), (100, 100), (0, 100), (-100, 100), (-100, -100))


def position(x, y):
    return offset_meters(*ORIGIN, y, x)


def lonlat(x, y):
    return list(reversed(position(x, y)))


def polygon(points, kind):
    ring = [lonlat(*point) for point in (*points, points[0])]
    return {"type": "Feature", "properties": {"kind": kind},
            "geometry": {"type": "Polygon", "coordinates": [ring]}}


def road(points, **properties):
    return {"type": "Feature", "properties": {"kind": "road", "name": "synthetic road", **properties},
            "geometry": {"type": "LineString", "coordinates": [lonlat(*point) for point in points]}}


def network(*, roads=None, building=True):
    features = [polygon(((-220, -220), (220, -220), (220, 220), (-220, 220)), "campus_boundary")]
    if building:
        features.append(polygon(((-30, -40), (30, -40), (30, 40), (-30, 40)), "building"))
    features.extend(roads if roads is not None else [
        road(((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100)))])
    return {"type": "FeatureCollection", "properties": {
        "source": "synthetic test geometry", "attribution": "test authors",
        "provenance": "invented fixture; no real campus correspondence", "reviewed": True,
    }, "features": features}


def prepared(pins=PINS, start=(0, -100)):
    points = tuple(RoutePoint("mandatory" if i == 0 else f"ordinary{i}", *position(*point), i == 0)
                   for i, point in enumerate(pins))
    return PreparedRoute(position(*start), points, (1080, 1920), ((0, -2), (2, 0)))


def path_length(path):
    return sum(haversine(*a, *b) for a, b in zip(path, path[1:]))


class PlanningFixture:
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.network_path = Path(self.temporary.name) / "roads.geojson"
        self.write_network(network())

    def write_network(self, data):
        self.network_path.write_text(json.dumps(data), encoding="utf-8")

    def plan(self, route=None, **kwargs):
        return plan_road_route(route or prepared(), self.network_path, mode="roads_only", **kwargs)


class RoadPlanningTests(PlanningFixture, unittest.TestCase):
    def test_road_path_preserves_corners_and_satisfies_geometric_target(self):
        plan = self.plan(target_m=2050)
        self.assertEqual(plan.count, 3)
        self.assertTrue(plan.checkpoints[0].mandatory)
        self.assertEqual([stop.name for stop in plan.checkpoints], ["mandatory", "ordinary1", "ordinary2"])
        self.assertGreaterEqual(plan.planned_distance_m, 2050 - 1e-6)
        self.assertLess(plan.planned_distance_m, 2050.01)
        self.assertAlmostEqual(path_length(plan.path), plan.planned_distance_m)
        for corner in ((100, -100), (100, 100)):
            self.assertTrue(any(haversine(*point, *position(*corner)) < 0.01 for point in plan.path))
        for stop in plan.checkpoints:
            approach = (stop.approach_latitude, stop.approach_longitude)
            self.assertEqual(plan.path[stop.path_index], approach)
            self.assertLessEqual(haversine(stop.latitude, stop.longitude, *approach), 20.001)
            self.assertAlmostEqual(stop.distance_m, path_length(plan.path[:stop.path_index + 1]))
        self.assertEqual(plan.checkpoint_distance_m, plan.checkpoints[-1].distance_m)
        self.assertEqual(plan.path[-1], plan.extension_loop[0])
        self.assertEqual(plan.extension_loop[0], plan.extension_loop[-1])
        self.assertTrue(all(plan.safety.segment_allowed(a, b)
                            for a, b in zip(plan.path, plan.path[1:])))
        self.assertTrue(any("未选点" in message for message in plan.warnings))

    def test_full_checkpoint_segment_is_retained_if_already_over_target(self):
        plan = self.plan(count=3, target_m=50)
        self.assertGreater(plan.checkpoint_distance_m, 50)
        self.assertGreaterEqual(plan.planned_distance_m, plan.checkpoint_distance_m)
        self.assertEqual(len(plan.checkpoints), 3)

    def test_zero_checkpoint_free_run_still_follows_safe_loop(self):
        plan = self.plan(count=0, target_m=300)
        self.assertEqual(plan.checkpoints, ())
        self.assertEqual(plan.checkpoint_distance_m, 0)
        self.assertGreaterEqual(plan.planned_distance_m, 300 - 1e-6)
        self.assertTrue(all(plan.safety.segment_allowed(a, b)
                            for a, b in zip(plan.extension_loop, plan.extension_loop[1:])))

    def test_intersections_are_split_without_a_shared_input_vertex(self):
        self.write_network(network(building=False, roads=[
            road(((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100))),
            road(((-100, 0), (100, 0))), road(((0, -100), (0, 100))),
        ]))
        route = prepared(pins=((60, 0), (100, 100), (-100, 100), (-100, -100), (100, -100)),
                         start=(0, -60))
        plan = self.plan(route, count=1, target_m=500)
        self.assertLess(plan.checkpoint_distance_m, 130)
        before_stop = plan.path[:plan.checkpoints[0].path_index + 1]
        self.assertTrue(any(haversine(*point, *position(0, 0)) < 0.01 for point in before_stop))

    def test_collinear_overlapping_roads_are_joined_at_overlap_ends(self):
        self.write_network(network(building=False, roads=[
            road(((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100))),
            road(((-100, 0), (20, 0))), road(((-20, 0), (100, 0))),
        ]))
        route = prepared(pins=((60, 0), (100, 100), (-100, 100), (-100, -100), (100, -100)),
                         start=(-60, 0))
        plan = self.plan(route, count=1, target_m=500)
        self.assertLess(plan.checkpoint_distance_m, 130)

    def test_safe_short_origin_connection_is_explicit_and_long_one_rejected(self):
        plan = self.plan(prepared(start=(0, -90)), count=1, target_m=300)
        self.assertEqual(plan.path[0], position(0, -90))
        self.assertLessEqual(haversine(*plan.path[0], *plan.path[1]), 15.1)
        self.assertTrue(plan.safety.segment_allowed(plan.path[0], plan.path[1], plan.segment_mode(0)))
        self.assertEqual(plan.road_join_path_index, 1)
        with self.assertRaisesRegex(ValueError, "15 米"):
            self.plan(prepared(start=(0, -75)), count=1)

    def test_origin_connection_cannot_cut_through_a_building(self):
        data = network()
        data["features"].append(polygon(((-10, -98), (10, -98), (10, -94), (-10, -94)), "obstacle"))
        self.write_network(data)
        with self.assertRaisesRegex(ValueError, "道路连接"):
            self.plan(prepared(start=(0, -90)), count=1)

    def test_pin_inside_building_without_nearby_road_is_unreachable(self):
        route = prepared(pins=((0, 0), *PINS[1:]))
        with self.assertRaisesRegex(ValueError, "不可达"):
            self.plan(route, count=1)

    def test_disconnected_checkpoint_does_not_get_a_straight_line_fallback(self):
        data = network(roads=[
            road(((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100))),
            road(((50, -20), (70, -20))),
        ])
        self.write_network(data)
        route = prepared(pins=((60, -20), *PINS[1:]))
        with self.assertRaisesRegex(ValueError, "不可达"):
            self.plan(route, count=1)

    def test_road_crossing_building_is_removed_and_detour_remains_safe(self):
        data = network()
        data["features"].append(road(((-100, 0), (100, 0))))
        self.write_network(data)
        plan = self.plan(target_m=500)
        self.assertTrue(any("已丢弃 1" in message for message in plan.warnings))
        self.assertFalse(plan.safety.segment_allowed(position(-100, 0), position(100, 0)))

    def test_dead_end_network_can_fill_distance_by_retracing_the_road(self):
        self.write_network(network(building=False, roads=[road(((-150, -100), (150, -100)))]))
        for mode in ("roads_only", "obstacle_avoidance"):
            with self.subTest(mode=mode):
                plan = plan_road_route(prepared(), self.network_path, count=1, target_m=500, mode=mode)
                self.assertAlmostEqual(plan.planned_distance_m, 500, places=4)
                for end in (position(-150, -100), position(150, -100)):
                    self.assertTrue(any(haversine(*point, *end) < 0.01 for point in plan.path))
                self.assertEqual(plan.extension_loop[0], plan.extension_loop[-1])
                self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                                    for a, b in zip(plan.extension_loop, plan.extension_loop[1:])))
                self.assertEqual(RoadPlan.from_json(plan.to_json()).to_json(), plan.to_json())

    def test_adjacent_short_loops_use_the_larger_outer_perimeter(self):
        self.write_network(network(building=False, roads=[
            road(((0, 0), (100, 0))),
            road(((0, 0), (0, 100), (100, 100), (100, 0))),
            road(((0, 0), (0, -100), (100, -100), (100, 0))),
        ]))
        plan = self.plan(prepared(start=(0, 0)), count=0, target_m=650)
        perimeter = ((0, -100), (100, -100), (100, 100), (0, 100), (0, -100))
        self.assertAlmostEqual(path_length(plan.extension_loop), path_length([position(*p) for p in perimeter]), delta=0.05)
        self.assertAlmostEqual(plan.planned_distance_m, 650, places=4)
        for corner in ((0, 100), (100, 100), (0, -100), (100, -100)):
            self.assertTrue(any(haversine(*point, *position(*corner)) < 0.01 for point in plan.path))

    def test_longer_run_can_add_a_dead_end_to_an_outer_loop(self):
        self.write_network(network(building=False, roads=[
            road(((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100))),
            road(((100, -60), (185, -60))),
        ]))
        ring = ((-100, -100), (100, -100), (100, 100), (-100, 100), (-100, -100))
        ring_length = path_length([position(*p) for p in ring])
        branch_length = haversine(*position(100, -60), *position(185, -60))
        short = self.plan(count=0, target_m=600)
        self.assertAlmostEqual(path_length(short.extension_loop), ring_length, delta=0.05)
        long = self.plan(count=0, target_m=950)
        turn = next(i for i, point in enumerate(long.path) if haversine(*point, *position(185, -60)) < 0.01)
        self.assertEqual(long.path[turn - 1], long.path[turn + 1])
        self.assertAlmostEqual(long.planned_distance_m, 950, places=4)
        self.assertAlmostEqual(path_length(long.extension_loop), ring_length + 2 * branch_length, delta=0.05)

    def test_safe_small_road_loop_remains_usable_when_no_larger_loop_exists(self):
        self.write_network(network(roads=[road(((-10, -110), (10, -110), (10, -90),
                                                (-10, -90), (-10, -110)))]))
        plan = self.plan(count=0, target_m=301)
        self.assertLess(path_length(plan.extension_loop), 120)
        self.assertGreater(path_length(plan.extension_loop), 40)
        self.assertGreaterEqual(plan.planned_distance_m, 301 - 1e-6)

    def test_grade_separated_road_is_rejected_instead_of_joining_levels(self):
        self.write_network(network(roads=[road(((-100, -100), (100, -100)), bridge="yes")]))
        with self.assertRaisesRegex(ValueError, "grade-separated"):
            self.plan(count=0)

    def test_unreviewed_or_unsourced_geometry_is_rejected(self):
        for key, value in (("reviewed", False), ("provenance", ""), ("source", None)):
            with self.subTest(key=key):
                data = network()
                data["properties"][key] = value
                self.write_network(data)
                with self.assertRaisesRegex(ValueError, "reviewed"):
                    self.plan(count=0)

    def test_unknown_future_pin_cannot_be_crossed_on_the_way_to_mandatory(self):
        # Both directions around this loop meet another unconfirmed pin before
        # the mandatory point. Counting it as the mandatory point would be wrong.
        route = prepared(pins=((0, 100), (100, -100), (-100, -100), (100, 100), (-100, 100)))
        with self.assertRaisesRegex(ValueError, "未确认"):
            self.plan(route, count=1)

    def test_start_inside_another_pin_zone_is_not_accepted_as_zero_length_mandatory(self):
        route = prepared(pins=((0, -100), (0, -80), (100, 100), (-100, 100), (-100, -100)))
        with self.assertRaisesRegex(ValueError, "起点落入未确认普通点的排除圈"):
            self.plan(route, count=1)

    def test_serialization_is_deterministic_and_binds_geometry_mode_and_jitter(self):
        first = self.plan(count=1, target_m=301, jitter_m=0.5)
        second = self.plan(count=1, target_m=301, jitter_m=0.5)
        self.assertEqual(first.to_json(), second.to_json())
        loaded = RoadPlan.from_json(first.to_json())
        self.assertEqual(loaded.to_json(), first.to_json())
        self.assertEqual(loaded.source_metadata["network_path"], str(self.network_path.resolve()))
        self.assertEqual(loaded.source_metadata["network_sha256"], first.network_fingerprint)
        self.assertEqual(loaded.source_metadata["prepared_route_sha256"], first.prepared_route_fingerprint)
        self.assertEqual(loaded.jitter_m, 0.5)
        self.assertEqual(loaded.safety.road_tolerance_m, 0.5)
        self.assertEqual(loaded.safety.clearance_m, 2)
        self.assertNotEqual(first.to_json(), self.plan(count=1, target_m=301, jitter_m=1).to_json())
        path = Path(self.temporary.name) / "plan.json"
        first.save(path)
        self.assertEqual(RoadPlan.load(path).to_json(), first.to_json())

    def test_tampered_shortcut_is_rejected_when_loading(self):
        plan = self.plan(count=1, target_m=301)
        data = plan.to_dict()
        data["path"] = [position(0, -100), position(100, 0)]
        data["planned_distance_m"] = path_length(data["path"])
        with self.assertRaises(ValueError):
            RoadPlan.from_json(json.dumps(data))

    def test_three_meter_maximum_is_the_default_and_roundtrips_without_reducing_clearance(self):
        plan = self.plan(count=1, target_m=301)
        explicit = self.plan(count=1, target_m=301, jitter_m=3)
        self.assertEqual(plan.to_json(), explicit.to_json())
        loaded = RoadPlan.from_json(plan.to_json())
        self.assertEqual(loaded.jitter_m, 3)
        self.assertEqual(loaded.geometry_metadata["max_jitter_m"], 3)
        self.assertEqual(loaded.source_metadata["jitter_m"], 3)
        self.assertEqual(loaded.safety.road_tolerance_m, 3)
        self.assertEqual(loaded.safety.clearance_m, 2)
        self.assertEqual(loaded.to_json(), plan.to_json())

    def test_invalid_counts_radius_mode_and_jitter_are_rejected(self):
        for options in ({"count": True}, {"count": 6}, {"target_m": float("nan")},
                        {"checkpoint_radius_m": 35}, {"jitter_m": 3.1}, {"jitter_m": -0.1}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.plan(**options)
        with self.assertRaises(ValueError):
            plan_road_route(prepared(), self.network_path, mode="straight-line")

    def test_zero_jitter_still_accepts_exact_road_centerlines(self):
        plan = self.plan(count=1, target_m=300, jitter_m=0)
        self.assertTrue(all(plan.safety.segment_allowed(a, b)
                            for a, b in zip(plan.path, plan.path[1:])))

    def test_millimeter_precision_difference_does_not_disconnect_shared_road_node(self):
        self.write_network(network(building=False, roads=[
            road(((-100, -100), (100, -100))),
            road(((100.00005, -100), (100, 100), (-100, 100), (-100, -100))),
        ]))
        plan = self.plan(count=3, target_m=500, jitter_m=0)
        self.assertEqual(len(plan.checkpoints), 3)
        self.assertTrue(all(plan.safety.contains_safe(point) for point in plan.path))


class ObstacleAndSafetyTests(PlanningFixture, unittest.TestCase):
    def test_current_jitter_controls_exclusion_instead_of_the_global_maximum(self):
        route = prepared(pins=(PINS[0], PINS[1], PINS[2], (0, -60.9), PINS[4]))
        for jitter in (0, 1):
            with self.subTest(jitter=jitter):
                plan = plan_road_route(route, self.network_path, count=3, target_m=500, jitter_m=jitter)
                self.assertEqual(len(plan.checkpoints), 3)
                self.assertEqual(plan.geometry_metadata["checkpoint_exclusion_radius_m"], 36.5 + jitter)
                self.assertEqual(plan.source_metadata["checkpoint_exclusion_radius_m"], 36.5 + jitter)
                self.assertEqual(plan.safety.clearance_m, 2)
        with self.assertRaises(ValueError) as caught:
            plan_road_route(route, self.network_path, count=3, target_m=500, jitter_m=3)
        message = str(caught.exception)
        for expected in ("起点落入", "ordinary3", "39.10 米", "39.50 米", "35 米打卡范围"):
            self.assertIn(expected, message)

    def test_origin_inside_the_real_app_radius_is_rejected_even_without_jitter(self):
        route = prepared(pins=(PINS[0], PINS[1], PINS[2], (0, -66), PINS[4]))
        with self.assertRaises(ValueError) as caught:
            plan_road_route(route, self.network_path, count=3, target_m=500, jitter_m=0)
        message = str(caught.exception)
        for expected in ("起点落入", "ordinary3", "34.00 米", "36.50 米", "35 米打卡范围"):
            self.assertIn(expected, message)

    def test_obstacle_mode_allows_free_space_then_joins_real_roads_for_mileage(self):
        route = prepared(start=(0, -75))
        plan = plan_road_route(route, self.network_path, count=3, target_m=800)
        self.assertEqual(plan.mode, "obstacle_avoidance")
        self.assertGreaterEqual(plan.planned_distance_m, 800 - 1e-6)
        self.assertTrue(all(plan.safety.segment_allowed(a, b)
                            for a, b in zip(plan.path, plan.path[1:])))
        self.assertEqual(plan.geometry_metadata["clearance_m"], 2)
        self.assertGreater(plan.road_join_path_index, 0)
        self.assertGreaterEqual(plan.road_join_distance_m, plan.checkpoint_distance_m)
        self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                            for a, b in zip(plan.path[plan.road_join_path_index:], plan.path[plan.road_join_path_index + 1:])))
        self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                            for a, b in zip(plan.extension_loop, plan.extension_loop[1:])))

    def test_missing_real_roads_cannot_be_replaced_with_a_free_space_triangle(self):
        self.write_network(network(roads=[]))
        with self.assertRaisesRegex(ValueError, "道路线段"):
            plan_road_route(prepared(), self.network_path, count=3, target_m=800)

    def test_obstacle_mode_routes_around_a_rectangle_instead_of_crossing_it(self):
        route = prepared(pins=((0, 100), (150, 150), (-150, 150), (150, -150), (-150, -150)))
        plan = plan_road_route(route, self.network_path, count=1, target_m=500)
        self.assertFalse(plan.safety.segment_allowed(position(0, -100), position(0, 100)))
        stop = plan.checkpoints[0]
        before_stop = plan.path[:stop.path_index + 1]
        self.assertGreater(len(before_stop), 2)
        self.assertTrue(all(plan.safety.segment_allowed(a, b) for a, b in zip(before_stop, before_stop[1:])))

    def test_building_and_obstacle_polygons_both_block_points_and_segments(self):
        data = network()
        data["features"].append(polygon(((50, 30), (70, 30), (70, 50), (50, 50)), "obstacle"))
        self.write_network(data)
        plan = self.plan(count=1, target_m=300)
        safety = plan.safety
        self.assertFalse(safety.contains_safe(position(0, 0), "obstacle_avoidance"))
        self.assertFalse(safety.contains_safe(position(60, 40), "obstacle_avoidance"))
        self.assertFalse(safety.contains_safe(position(300, 0), "obstacle_avoidance"))
        self.assertFalse(safety.segment_allowed(position(-60, 0), position(60, 0), "obstacle_avoidance"))
        self.assertTrue(safety.segment_allowed(position(-60, 60), position(60, 60), "obstacle_avoidance"))

    def test_roads_only_jitter_corridor_rejects_off_road_and_corner_cut(self):
        plan = self.plan(count=1, target_m=300, jitter_m=1)
        safety = plan.safety
        self.assertTrue(safety.contains_safe(position(20, -99.1)))
        self.assertFalse(safety.contains_safe(position(20, -98.5)))
        self.assertTrue(safety.segment_allowed(position(20, -99.2), position(50, -99.2)))
        self.assertFalse(safety.segment_allowed(position(80, -100), position(100, -80)))
        self.assertTrue(safety.segment_allowed(position(80, -100), position(100, -100)))

    def test_concave_campus_segment_cannot_leave_then_reenter_boundary(self):
        data = network(roads=[], building=False)
        data["features"][0] = polygon(((-100, -100), (100, -100), (100, 100), (20, 100),
                                        (20, 0), (-20, 0), (-20, 100), (-100, 100)), "campus_boundary")
        geometry = {"campus_boundary": data["features"][0]["geometry"]["coordinates"],
                    "obstacles": [], "roads": [], "road_tolerance_m": 1}
        safety = RoadSafety(ORIGIN, geometry, "obstacle_avoidance")
        self.assertTrue(safety.contains_safe(position(-60, 50)))
        self.assertTrue(safety.contains_safe(position(60, 50)))
        self.assertFalse(safety.segment_allowed(position(-60, 50), position(60, 50)))

    def test_clearance_rejects_near_misses_and_inward_jitter_in_both_modes(self):
        data = network(roads=[road(((32.5, -100), (32.5, 100)))])
        geometry = {
            "campus_boundary": data["features"][0]["geometry"]["coordinates"],
            "obstacles": [data["features"][1]["geometry"]["coordinates"]],
            "roads": [data["features"][2]["geometry"]["coordinates"]],
            "road_tolerance_m": 1, "clearance_m": 2,
        }
        safety = RoadSafety(ORIGIN, geometry)
        for mode in ("roads_only", "obstacle_avoidance"):
            with self.subTest(mode=mode):
                self.assertTrue(safety.contains_safe(position(32.5, 0), mode))
                self.assertFalse(safety.contains_safe(position(31.6, 0), mode))
                self.assertFalse(safety.segment_allowed(position(32.5, -10), position(31.6, 10), mode))
        # Endpoints are far away, but the middle of the segment skims the roof.
        self.assertFalse(safety.segment_allowed(position(-60, 41.5), position(60, 41.5), "obstacle_avoidance"))
        self.assertTrue(safety.segment_allowed(position(-60, 42.5), position(60, 42.5), "obstacle_avoidance"))
        self.assertFalse(safety.contains_safe(position(218.5, 0), "obstacle_avoidance"))
        self.assertTrue(safety.contains_safe(position(217.5, 0), "obstacle_avoidance"))

    def test_narrow_road_is_discarded_without_silently_reducing_clearance(self):
        data = network()
        data["features"].append(road(((-80, 41), (80, 41))))
        self.write_network(data)
        plan = self.plan(count=1, target_m=500)
        self.assertEqual(plan.safety.clearance_m, 2)
        self.assertTrue(any("不足 2 米" in warning for warning in plan.warnings))
        self.assertFalse(plan.safety.segment_allowed(position(-80, 41), position(80, 41)))


class PublishedMapGeometryTests(unittest.TestCase):
    def test_every_published_road_segment_respects_unchanged_obstacles_and_boundary(self):
        path = Path(__file__).resolve().parents[1] / "data" / "campus-example.geojson"
        data = json.loads(path.read_text(encoding="utf-8"))
        properties = data["properties"]
        self.assertFalse(properties["reviewed"])
        self.assertTrue(properties["example_only"])
        self.assertIn("虚构", properties["name"])
        features = data["features"]
        geometry = {
            "campus_boundary": next(feature["geometry"]["coordinates"] for feature in features
                                    if feature["properties"]["kind"] == "campus_boundary"),
            "obstacles": [feature["geometry"]["coordinates"] for feature in features
                          if feature["properties"]["kind"] in ("building", "obstacle")],
            "roads": [feature["geometry"]["coordinates"] for feature in features
                      if feature["properties"]["kind"] == "road"],
        }
        safety = RoadSafety((0.0, 0.0), geometry,
                            "obstacle_avoidance")
        self.assertGreater(len(geometry["obstacles"]), 0)
        self.assertGreater(len(geometry["roads"]), 0)
        for feature in features:
            if feature["properties"]["kind"] != "road":
                continue
            points = [tuple(reversed(point)) for point in feature["geometry"]["coordinates"]]
            for i, (a, b) in enumerate(zip(points, points[1:])):
                with self.subTest(road=feature.get("id"), segment=i):
                    self.assertTrue(safety.segment_allowed(a, b))


class ExclusionCacheTests(unittest.TestCase):
    def test_same_graph_keeps_different_exclusion_radii_isolated(self):
        graph = _Graph()
        left, right = graph.node((0, 0)), graph.node((10, 0))
        graph.edge(left, right)
        pin = (0, 38)
        smaller = _adjacency(graph, [pin], exclusion_radius_m=37.5)
        larger = _adjacency(graph, [pin], exclusion_radius_m=39.5)
        self.assertIn(right, smaller[left])
        self.assertNotIn(right, larger[left])
        repeated = _adjacency(graph, [pin], exclusion_radius_m=37.5)
        self.assertIn(right, repeated[left])


class ManualPlanningTests(PlanningFixture, unittest.TestCase):
    def manual_plan(self, xy, *, route=None, count=3, target_m=700, mode="obstacle_avoidance"):
        return plan_road_route(route or prepared(), self.network_path, count=count, target_m=target_m,
                               mode=mode, jitter_m=1, planning_method="manual",
                               manual_waypoints=tuple(position(*point) for point in xy))

    def test_ordinary_first_manual_order_and_control_points_are_preserved(self):
        clicked = ((-40, -80), PINS[1], PINS[2], PINS[0], (50, -95))
        plan = self.manual_plan(clicked)
        self.assertEqual([point.name for point in plan.checkpoints], ["ordinary1", "ordinary2", "mandatory"])
        self.assertEqual(plan.manual_waypoints, tuple(position(*point) for point in clicked))
        self.assertEqual([point.index for point in plan.resolved_waypoints], list(range(5)))
        self.assertEqual([point.phase for point in plan.resolved_waypoints], ["checkpoint"] * 4 + ["road"])
        self.assertIsNone(plan.resolved_waypoints[0].checkpoint_name)
        self.assertEqual(plan.resolved_waypoints[1].checkpoint_name, "ordinary1")
        self.assertLessEqual(plan.checkpoints[-1].path_index, plan.road_join_path_index)
        self.assertLessEqual(plan.road_join_path_index, plan.resolved_waypoints[-1].path_index)
        tail = plan.resolved_waypoints[-1]
        self.assertLessEqual(haversine(tail.latitude, tail.longitude,
                                       tail.resolved_latitude, tail.resolved_longitude), 10)
        indices = [point.path_index for point in plan.resolved_waypoints]
        self.assertEqual(indices, sorted(indices))

    def test_all_five_explicit_checkpoints_are_kept_when_mandatory_is_last(self):
        clicked = tuple(reversed(PINS))
        plan = self.manual_plan(clicked, count=3, target_m=50)
        self.assertEqual(plan.count, 3)
        self.assertEqual(len(plan.checkpoints), 5)
        self.assertEqual([point.name for point in plan.checkpoints],
                         ["ordinary4", "ordinary3", "ordinary2", "ordinary1", "mandatory"])
        self.assertGreater(plan.planned_distance_m, 50)
        self.assertGreaterEqual(plan.road_join_distance_m, plan.checkpoint_distance_m)

    def test_repeated_checkpoint_is_a_control_without_a_second_app_count(self):
        plan = self.manual_plan((PINS[1], PINS[1], PINS[0], PINS[2]))
        self.assertEqual(len(plan.checkpoints), 3)
        self.assertIsNone(plan.resolved_waypoints[1].checkpoint_name)
        self.assertEqual(plan.resolved_waypoints[0].checkpoint_name, "ordinary1")

    def test_missing_mandatory_or_ordinary_count_has_a_specific_chinese_error(self):
        with self.assertRaisesRegex(ValueError, "缺少必经点.*mandatory"):
            self.manual_plan((PINS[1], PINS[2], PINS[3]))
        with self.assertRaisesRegex(ValueError, "还缺 1 个普通打卡点"):
            self.manual_plan((PINS[0], PINS[1]))

    def test_clicking_a_calibrated_pin_inside_building_uses_a_safe_approach(self):
        route = prepared(pins=((28, 0), *PINS[1:]))
        plan = self.manual_plan(((28, 0),), route=route, count=1)
        resolved = plan.resolved_waypoints[0]
        self.assertFalse(plan.safety.contains_safe((resolved.latitude, resolved.longitude), "obstacle_avoidance"))
        self.assertTrue(plan.safety.contains_safe((resolved.resolved_latitude, resolved.resolved_longitude), "obstacle_avoidance"))
        self.assertLessEqual(haversine(resolved.latitude, resolved.longitude,
                                       resolved.resolved_latitude, resolved.resolved_longitude), 20)
        self.assertEqual((plan.checkpoints[0].latitude, plan.checkpoints[0].longitude), position(28, 0))

    def test_off_road_tail_is_rejected_instead_of_being_connected_through_free_space(self):
        with self.assertRaisesRegex(ValueError, "第 4 点.*10 米"):
            self.manual_plan((PINS[1], PINS[2], PINS[0], (0, 0)))

    def test_manual_zero_checkpoint_route_joins_roads_before_its_first_click(self):
        plan = self.manual_plan(((50, -95), (95, 50)), count=0, target_m=400)
        self.assertEqual(plan.checkpoints, ())
        self.assertTrue(all(point.phase == "road" for point in plan.resolved_waypoints))
        self.assertLessEqual(plan.road_join_path_index, plan.resolved_waypoints[0].path_index)

    def test_manual_json_is_deterministic_and_binds_raw_and_resolved_points(self):
        points = (PINS[1], PINS[0], PINS[2], (95, 50))
        first, second = self.manual_plan(points), self.manual_plan(points)
        self.assertEqual(first.to_json(), second.to_json())
        loaded = RoadPlan.from_json(first.to_json())
        self.assertEqual(loaded.to_json(), first.to_json())
        self.assertEqual(loaded.planning_method, "manual")
        self.assertEqual(loaded.road_join_position, first.path[first.road_join_path_index])
        self.assertEqual(loaded.manual_waypoints, first.manual_waypoints)

    def test_manual_argument_limit_and_empty_input_are_rejected(self):
        for kwargs in ({"planning_method": "manual", "manual_waypoints": ()},
                       {"planning_method": "manual", "manual_waypoints": [ORIGIN] * 65},
                       {"planning_method": "random"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                plan_road_route(prepared(), self.network_path, **kwargs)


class MileageRoadPhaseTests(PlanningFixture, unittest.TestCase):
    def test_join_ignores_a_closer_isolated_road_without_a_real_loop(self):
        data = network()
        data["features"].append(road(((-20, 55), (20, 55))))
        self.write_network(data)
        route = prepared(pins=((0, 70), (100, 100), (-100, 100), (150, -100), (-150, -100)))
        plan = plan_road_route(route, self.network_path, count=1, target_m=600, jitter_m=1)
        self.assertGreater(plan.road_join_distance_m - plan.checkpoint_distance_m, 20)
        self.assertTrue(any(haversine(*plan.road_join_position, *position(x, y)) < 0.01
                            for x, y in ((100, 70), (0, 100), (100, 100), (-100, 70))) or
                        plan.road_safety.contains_safe(plan.road_join_position))
        self.assertTrue(all(plan.road_safety.segment_allowed(a, b)
                            for a, b in zip(plan.extension_loop, plan.extension_loop[1:])))

    def test_incoming_join_segment_is_free_space_then_all_remaining_segments_are_roads(self):
        plan = plan_road_route(prepared(start=(0, -75)), self.network_path, count=3, target_m=1000, jitter_m=1)
        index = plan.road_join_path_index
        self.assertGreater(index, 0)
        self.assertEqual(plan.segment_mode(index - 1), "obstacle_avoidance")
        self.assertEqual(plan.segment_mode(index), "roads_only")
        self.assertEqual(plan.road_join_position, plan.path[index])
        self.assertAlmostEqual(plan.road_join_distance_m, path_length(plan.path[:index + 1]))
        for a, b in zip(plan.path[index:], plan.path[index + 1:]):
            self.assertTrue(plan.road_safety.segment_allowed(a, b))

    def test_serialized_free_space_extension_is_rejected_even_if_it_avoids_buildings(self):
        plan = self.plan(count=1, target_m=500)
        data = plan.to_dict()
        start = plan.path[-1]
        # This triangle is free of the central building but leaves the roads.
        data["extension_loop"] = [start, position(70, -70), position(50, -80), start]
        with self.assertRaises(ValueError):
            RoadPlan.from_json(json.dumps(data))


if __name__ == "__main__":
    unittest.main()
