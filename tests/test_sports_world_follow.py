"""App-counter progress and geometric targeting, without device interactions."""
from dataclasses import dataclass
from types import SimpleNamespace
import unittest

from campus_state import RunState
from lepao.geo import haversine, offset_meters
from sports_world_follow import RoadPolylineCursor, RouteFollower


ORIGIN = (31.6, 120.5)


@dataclass(frozen=True)
class Point:
    name: str
    latitude: float
    longitude: float
    mandatory: bool = False


def point(name, north, east, mandatory=False):
    return Point(name, *offset_meters(*ORIGIN, north, east), mandatory)


class PreparedRouteFixture:
    origin = ORIGIN

    def __init__(self, points=None):
        self.points = tuple(points or [point("必经", 150, 0, True),
                                      point("普通甲", 0, 150), point("普通乙", -150, 0),
                                      point("普通丙", 0, -150), point("普通丁", 250, 200)])

    def plan(self, count=3):
        return self.points[:count]


def position(target):
    return target.latitude, target.longitude


def state(counter=0, distance=0, elapsed=1):
    return RunState(distance_m=distance, elapsed_s=elapsed, punched=counter)


class FollowerTests(unittest.TestCase):
    def setUp(self):
        self.route = PreparedRouteFixture()
        self.follower = RouteFollower(self.route)

    def attach(self):
        self.follower.update(state(), ORIGIN)

    def test_initial_state_exposes_geographic_target_without_claiming_pass(self):
        observed = state()
        self.assertIs(self.follower.update(observed, ORIGIN), observed)
        self.assertEqual(observed.cp_name, "必经")
        self.assertAlmostEqual(observed.cp_dist_m, haversine(*ORIGIN, *position(self.route.points[0])))
        self.assertEqual((observed.mandatory_punched, observed.mandatory_total), (0, 1))
        self.assertEqual(self.follower.confirmed_points, ())

    def test_arrival_without_app_increment_never_advances(self):
        self.attach()
        observed = self.follower.update(state(0, 150, 60), position(self.route.points[0]))
        self.assertAlmostEqual(observed.cp_dist_m, 0)
        self.assertEqual(observed.mandatory_punched, 0)
        self.assertEqual(self.follower.current_target.name, "必经")

    def test_app_confirmed_progress_and_mandatory_are_separate(self):
        self.attach()
        observed = self.follower.update(state(1, 150, 60), position(self.route.points[0]))
        self.assertEqual(observed.cp_name, "普通甲")
        self.assertEqual(observed.mandatory_punched, 1)
        self.assertEqual(observed.punched, 1)
        self.follower.update(state(2, 400, 160), position(self.route.points[1]))
        observed = self.follower.update(state(3, 700, 280), position(self.route.points[2]))
        self.assertTrue(self.follower.complete)
        self.assertIsNone(self.follower.current_target)
        self.assertEqual(observed.cp_name, "")
        self.assertIsNone(observed.cp_dist_m)
        self.assertEqual(observed.mandatory_punched, 1)

    def test_initial_existing_count_is_not_reconstructed(self):
        with self.assertRaisesRegex(RuntimeError, "从打卡计数0开始"):
            self.follower.update(state(1, 100, 40), ORIGIN)
        self.assertEqual(self.follower.confirmed_points, ())

    def test_remote_increment_is_rejected_without_advancing_history(self):
        self.attach()
        with self.assertRaisesRegex(RuntimeError, "距预期点位"):
            self.follower.update(state(1, 100, 40), position(self.route.points[1]))
        self.assertEqual(self.follower.current_target.name, "必经")
        self.assertEqual(self.follower.confirmed_points, ())
        self.assertEqual(self.follower.mandatory_punched, 0)

    def test_small_location_lag_is_accepted_but_more_than_35m_is_rejected(self):
        self.attach()
        target = self.route.points[0]
        close = offset_meters(*position(target), 20, 0)
        self.follower.update(state(1, 170, 60), close)
        other = RouteFollower(self.route)
        other.update(state(), ORIGIN)
        remote = offset_meters(*position(target), 40, 0)
        with self.assertRaisesRegex(RuntimeError, "距预期点位"):
            other.update(state(1, 190, 60), remote)

    def test_skipped_counter_is_rejected_even_at_the_expected_target(self):
        self.attach()
        with self.assertRaisesRegex(RuntimeError, "计数跳变"):
            self.follower.update(state(2, 150, 60), position(self.route.points[0]))
        self.assertEqual(self.follower.confirmed_points, ())

    def test_counter_decrease_and_distance_or_time_reset_are_rejected(self):
        self.attach()
        self.follower.update(state(1, 150, 60), position(self.route.points[0]))
        for observed in (state(0, 150, 60), state(1, 0, 61), state(1, 151, 0)):
            with self.subTest(distance=observed.distance_m, elapsed=observed.elapsed_s), self.assertRaisesRegex(RuntimeError, "回退"):
                self.follower.update(observed, ORIGIN)

    def test_extra_monotonic_counts_after_goal_do_not_rewrite_history(self):
        follower = RouteFollower(self.route, count=1)
        follower.update(state(), ORIGIN)
        follower.update(state(1, 150, 60), position(self.route.points[0]))
        confirmed = follower.confirmed_points
        observed = follower.update(state(4, 1000, 400), ORIGIN)
        self.assertEqual(observed.punched, 4)
        self.assertEqual(observed.mandatory_punched, 1)
        self.assertIsNone(observed.cp_dist_m)
        self.assertEqual(follower.confirmed_points, confirmed)
        with self.assertRaisesRegex(RuntimeError, "回退"):
            follower.update(state(3, 1001, 401), ORIGIN)
        with self.assertRaisesRegex(RuntimeError, "回退"):
            follower.update(state(4, 0, 401), ORIGIN)

    def test_mandatory_first_is_validated_and_optional_requirement_supported(self):
        ordinary_first = PreparedRouteFixture([point("普通", 100, 0), point("必经", 0, 100, True)])
        with self.assertRaisesRegex(ValueError, "mandatory point"):
            RouteFollower(ordinary_first, count=2)
        follower = RouteFollower(ordinary_first, count=2, mandatory_needed=0)
        observed = follower.update(state(), ORIGIN)
        self.assertEqual(observed.cp_name, "普通")
        self.assertEqual(observed.mandatory_total, 1)
        follower.update(state(1, 100, 40), position(ordinary_first.points[0]))
        self.assertEqual(follower.mandatory_punched, 0)

    def test_bearings_use_geographic_north_and_east(self):
        north = RouteFollower(PreparedRouteFixture([point("北", 100, 0, True)]), count=1)
        east = RouteFollower(PreparedRouteFixture([point("东", 0, 100, True)]), count=1)
        self.assertAlmostEqual(north.bearing(ORIGIN), 0, delta=0.1)
        self.assertAlmostEqual(east.bearing(ORIGIN), 90, delta=0.1)
        self.assertIsNone(north.bearing(position(north.current_target)))
        north.update(state(), ORIGIN)
        north.update(state(1, 100, 40), position(north.current_target))
        self.assertIsNone(north.bearing(ORIGIN))

    def test_invalid_goals_and_invalid_metrics_are_rejected(self):
        for count in (0, 6, 1.5, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                RouteFollower(self.route, count=count)
        with self.assertRaises(ValueError):
            RouteFollower(self.route, mandatory_needed=2)
        for observed in (state(-1), state(0.5), state(0, float("nan")), state(0, 0, -1)):
            with self.subTest(counter=observed.punched), self.assertRaises(RuntimeError):
                self.follower.update(observed, ORIGIN)


class RoadFollowerTests(unittest.TestCase):
    def test_manual_accepts_more_planned_points_than_goal_and_mandatory_at_any_position(self):
        route = PreparedRouteFixture()
        ordered = (route.points[1], route.points[2], route.points[0], route.points[3])
        follower = RouteFollower(route, count=3, road_plan=SimpleNamespace(checkpoints=ordered, planning_method="manual"))
        follower.update(state(), ORIGIN)
        for index, target in enumerate(ordered, 1):
            observed = follower.update(state(index, index * 200, index * 80), position(target))
            if index == 3:
                self.assertFalse(follower.complete, "minimum count and mandatory must not skip the fourth manual CP")
                self.assertEqual(observed.mandatory_punched, 1)
        self.assertTrue(follower.complete)
        self.assertEqual(tuple(point.name for point in follower.confirmed_points), tuple(point.name for point in ordered))

    def test_manual_cannot_confirm_a_later_planned_point_out_of_order(self):
        route = PreparedRouteFixture()
        ordered = (route.points[1], route.points[0], route.points[2])
        follower = RouteFollower(route, road_plan=SimpleNamespace(checkpoints=ordered, planning_method="manual"))
        follower.update(state(), ORIGIN)
        with self.assertRaisesRegex(RuntimeError, "手动路线打卡顺序"):
            follower.update(state(1, 200, 80), position(route.points[0]))
        self.assertEqual(follower.confirmed_points, ())
        self.assertEqual(follower.mandatory_punched, 0)

    def test_manual_unique_unplanned_increment_does_not_skip_its_ordered_targets(self):
        route = PreparedRouteFixture()
        ordered = (route.points[1], route.points[0])
        follower = RouteFollower(route, count=2,
                                 road_plan=SimpleNamespace(checkpoints=ordered, planning_method="manual"))
        follower.update(state(), ORIGIN)
        follower.update(state(1, 200, 80), position(route.points[4]))
        self.assertEqual(follower.current_target.name, ordered[0].name)
        follower.update(state(2, 400, 160), position(ordered[0]))
        self.assertFalse(follower.complete)
        follower.update(state(3, 600, 240), position(ordered[1]))
        self.assertTrue(follower.complete)

    def test_road_order_is_used_without_calling_legacy_nearest_point_plan(self):
        route = PreparedRouteFixture()
        ordered = (route.points[0], route.points[2], route.points[1])
        route.plan = lambda **_: self.fail("road execution must not call route.plan")
        follower = RouteFollower(route, road_plan=SimpleNamespace(checkpoints=ordered))
        follower.update(state(), ORIGIN)
        follower.update(state(1, 150, 60), position(ordered[0]))
        self.assertEqual(follower.current_target.name, ordered[1].name)
        follower.update(state(2, 450, 180), position(ordered[1]))
        follower.update(state(3, 700, 280), position(ordered[2]))
        self.assertTrue(follower.complete)
        self.assertEqual([point.name for point in follower.confirmed_points],
                         [point.name for point in ordered])

    def test_unique_unplanned_increment_is_attributed_then_already_confirmed_stops_skipped(self):
        route = PreparedRouteFixture()
        plan = SimpleNamespace(checkpoints=route.points[:3])
        follower = RouteFollower(route, road_plan=plan)
        follower.update(state(), ORIGIN)
        follower.update(state(1, 150, 60), position(route.points[1]))
        self.assertEqual(follower.current_target.name, route.points[0].name)
        self.assertEqual(follower.mandatory_punched, 0)
        follower.update(state(2, 350, 140), position(route.points[0]))
        self.assertEqual(follower.current_target.name, route.points[2].name)
        follower.update(state(3, 650, 260), position(route.points[2]))
        self.assertTrue(follower.complete)
        self.assertEqual(follower.mandatory_punched, 1)

    def test_ambiguous_or_remote_counter_increments_never_award_a_road_checkpoint(self):
        for points, fix in (([point("必经", 100, 0, True), point("过近普通点", 100, 10)],
                             offset_meters(*ORIGIN, 100, 0)),
                            ([point("必经", 100, 0, True)], ORIGIN)):
            with self.subTest(points=points):
                route = PreparedRouteFixture(points)
                follower = RouteFollower(route, count=len(points),
                                         road_plan=SimpleNamespace(checkpoints=tuple(points)))
                follower.update(state(), ORIGIN)
                with self.assertRaisesRegex(RuntimeError, "唯一匹配"):
                    follower.update(state(1, 100, 40), fix)
                self.assertEqual(follower.confirmed_points, ())

    def test_zero_checkpoint_road_plan_never_calls_legacy_plan(self):
        route = PreparedRouteFixture()
        route.plan = lambda **_: self.fail("zero-point road plan has no nearest-point plan")
        follower = RouteFollower(route, count=0, mandatory_needed=0,
                                 road_plan=SimpleNamespace(checkpoints=()))
        self.assertTrue(follower.complete)
        self.assertIsNone(follower.update(state(), ORIGIN).cp_dist_m)


class RoadPolylineCursorTests(unittest.TestCase):
    def plan(self):
        points = tuple(offset_meters(*ORIGIN, north, east)
                       for north, east in ((0, 0), (10, 0), (10, 10), (20, 10)))
        loop = tuple(offset_meters(*ORIGIN, north, east)
                     for north, east in ((20, 10), (20, 20), (30, 20), (30, 10), (20, 10)))
        distance = haversine(*points[0], *points[1])
        stop = SimpleNamespace(path_index=1, distance_m=distance,
                               approach_latitude=points[1][0], approach_longitude=points[1][1])
        return SimpleNamespace(origin=ORIGIN, path=points, extension_loop=loop, checkpoints=(stop,))

    def test_one_step_crossing_a_corner_emits_the_corner_then_continues_on_next_edge(self):
        plan = self.plan()
        cursor = RoadPolylineCursor(plan)
        first = haversine(*plan.path[0], *plan.path[1])
        output = cursor.advance(first + 5)
        self.assertEqual(output[0], plan.path[1])
        self.assertEqual(len(output), 2)
        self.assertAlmostEqual(output[-1][0], plan.path[1][0], places=10)
        self.assertAlmostEqual(haversine(*plan.path[1], *output[-1]), 5, places=5)
        self.assertAlmostEqual(cursor.distance_m, first + 5)

    def test_arc_length_cap_stops_exactly_at_approach_without_consuming_leftover(self):
        plan = self.plan()
        cursor = RoadPolylineCursor(plan)
        limit = plan.checkpoints[0].distance_m
        self.assertEqual(cursor.advance(100, stop_at=limit), (plan.path[1],))
        self.assertAlmostEqual(cursor.distance_m, limit)
        self.assertEqual(cursor.advance(100, stop_at=limit), ())
        output = cursor.advance(5)
        self.assertEqual(len(output), 1)
        self.assertAlmostEqual(haversine(*plan.path[1], *output[0]), 5, places=5)

    def test_path_end_continues_on_the_same_closed_extension_loop(self):
        plan = self.plan()
        cursor = RoadPolylineCursor(plan)
        main = sum(haversine(*a, *b) for a, b in zip(plan.path, plan.path[1:]))
        loop = sum(haversine(*a, *b) for a, b in zip(plan.extension_loop, plan.extension_loop[1:]))
        output = cursor.advance(main + loop + 5)
        self.assertTrue(cursor.on_extension)
        self.assertEqual(cursor.extension_laps, 1)
        self.assertEqual(output[:3], plan.path[1:])
        self.assertEqual(output[3:7], plan.extension_loop[1:])
        self.assertAlmostEqual(cursor.position[0], plan.extension_loop[0][0], places=10)
        self.assertAlmostEqual(haversine(*plan.extension_loop[0], *cursor.position), 5, places=5)

    def test_disconnected_loop_or_wrong_checkpoint_arc_length_is_rejected(self):
        plan = self.plan()
        plan.extension_loop = (ORIGIN, *plan.extension_loop)
        with self.assertRaisesRegex(ValueError, "join"):
            RoadPolylineCursor(plan)
        plan = self.plan()
        plan.checkpoints[0].distance_m += 10
        with self.assertRaisesRegex(ValueError, "arc length"):
            RoadPolylineCursor(plan)


if __name__ == "__main__":
    unittest.main()
