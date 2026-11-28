"""Road arc execution and constrained GPS output, using no device commands."""
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import campus_run
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import haversine, meters_per_degree, offset_meters
from sports_world_follow import RoadStep
from sports_world_route import PreparedRoute, RoutePoint


ORIGIN = (31.6, 120.5)


def position(north, east):
    return offset_meters(*ORIGIN, north, east)


def local(point):
    mlat, mlon = meters_per_degree(ORIGIN[0])
    return ((point[0] - ORIGIN[0]) * mlat, (point[1] - ORIGIN[1]) * mlon)


def segment_distance(point, start, end):
    n, e = local(point)
    an, ae = local(start)
    bn, be = local(end)
    dn, de = bn - an, be - ae
    fraction = max(0, min(1, ((n - an) * dn + (e - ae) * de) / (dn * dn + de * de)))
    return math.hypot(n - an - fraction * dn, e - ae - fraction * de)


class RoadSafetyFixture:
    def __init__(self, paths):
        self.segments = tuple((a, b) for path in paths for a, b in zip(path, path[1:]))
        self.checked = []

    def contains_safe(self, point, mode=None):
        return min(segment_distance(point, a, b) for a, b in self.segments) <= 1.0001

    def segment_allowed(self, start, end, mode=None):
        self.checked.append((start, end))
        count = max(1, math.ceil(haversine(*start, *end) / .2))
        return all(self.contains_safe(tuple(a + (b - a) * index / count for a, b in zip(start, end)))
                   for index in range(count + 1))


class FixturePlan(SimpleNamespace):
    @property
    def road_safety(self):
        return getattr(self, "only_road_safety", self.safety)


def route_and_plan(*, count=1, jitter_m=0):
    pins = (RoutePoint("必经点", *position(100, 112), True),
            RoutePoint("普通甲", *position(-100, -100), False),
            RoutePoint("普通乙", *position(-200, 0), False),
            RoutePoint("普通丙", *position(0, -200), False),
            RoutePoint("普通丁", *position(400, -100), False))
    route = PreparedRoute(ORIGIN, pins, (1080, 1920), ((0, -2), (2, 0)))
    path = tuple(position(*point) for point in ((0, 0), (100, 0), (100, 100), (200, 100)))
    loop = tuple(position(*point) for point in ((200, 100), (200, 200), (300, 200), (300, 100), (200, 100)))
    lengths = [haversine(*a, *b) for a, b in zip(path, path[1:])]
    stop = SimpleNamespace(name=pins[0].name, mandatory=True,
                           latitude=pins[0].latitude, longitude=pins[0].longitude,
                           approach_latitude=path[2][0], approach_longitude=path[2][1],
                           path_index=2, distance_m=sum(lengths[:2]))
    plan = FixturePlan(origin=ORIGIN, path=path, extension_loop=loop,
                           checkpoints=(stop,) if count else (), mode="roads_only",
                           planned_distance_m=sum(lengths), jitter_m=jitter_m,
                           safety=RoadSafetyFixture((path, loop)), planning_method="automatic",
                           manual_waypoints=(), road_join_path_index=0,
                           road_join_distance_m=0.0, road_join_position=ORIGIN)
    return route, plan


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 1000:
            raise AssertionError("offline road execution exceeded virtual deadline")


class RoadExecutionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.stack = []
        for name in ("SportsWorldReader", "SportsWorldController", "StepFeeder"):
            patcher = patch.object(campus_run, name)
            self.stack.append(patcher)
            value = patcher.start().return_value
            setattr(self, {"SportsWorldReader": "reader", "SportsWorldController": "controller", "StepFeeder": "feeder"}[name], value)
            self.addCleanup(patcher.stop)
        time_patch = patch.object(campus_run, "time", self.clock)
        time_patch.start()
        self.addCleanup(time_patch.stop)
        self.actual = ORIGIN
        self.distance = 0.0
        self.counter = 0
        self.entered = None
        self.confirm = True
        self.client = Mock()
        self.client.gps_status.side_effect = lambda: {"location": self.actual}
        self.client.adb_shell.return_value = SPORTS_WORLD.package + "/.mvi.run.RunRandomActivity"

        def write(latitude, longitude):
            self.distance += haversine(*self.actual, latitude, longitude)
            self.actual = latitude, longitude
            return True

        self.client.set_wgs84.side_effect = write
        self.logs = []

    def make_runner(self, *, count=1, jitter_m=0, plan=None):
        route, self.plan = route_and_plan(count=count, jitter_m=jitter_m)
        if plan is not None:
            self.plan = plan

        def read():
            if self.plan.checkpoints:
                stop = self.plan.checkpoints[0]
                if haversine(*self.actual, stop.approach_latitude, stop.approach_longitude) < .1:
                    if self.entered is None:
                        self.entered = self.clock.now
                    elif self.confirm and self.clock.now - self.entered >= 1:
                        self.counter = 1
            return RunState(distance_m=self.distance, elapsed_s=max(1, self.clock.now + 1),
                            punched=self.counter, control="暂停")

        self.reader.read_state.side_effect = read
        return campus_run.CampusRunner(self.client, 6, .35, count, app="sports-world",
                                       route=route, road_plan=self.plan, jitter_m=jitter_m,
                                       watcher=False, sensor_mode="shake", log=self.logs.append)

    def test_real_sports_world_constructor_refuses_silent_legacy_before_device_reads(self):
        with self.assertRaisesRegex(ValueError, "不能降级"):
            campus_run.CampusRunner(self.client, 6, 2.05, 3, app="sports-world")
        self.client.gps_status.assert_not_called()
        self.client.adb_shell.assert_not_called()

    def test_three_meter_jitter_is_supported_and_larger_or_nonfinite_values_are_rejected(self):
        runner = self.make_runner(count=0, jitter_m=3)
        self.assertEqual(runner.jitter_m, 3)
        route, plan = route_and_plan(count=0, jitter_m=3)
        for jitter in (3.1, -1, float("nan"), float("inf"), True):
            with self.subTest(jitter=jitter), self.assertRaisesRegex(ValueError, "0～3"):
                campus_run.CampusRunner(self.client, 6, .35, 0, app="sports-world",
                                        route=route, road_plan=plan, jitter_m=jitter, watcher=False)

    def test_offset_start_refuses_to_move_straight_to_the_planned_origin(self):
        self.actual = position(8, 0)
        with self.assertRaisesRegex(RuntimeError, "偏离道路计划起点"):
            self.make_runner()
        self.client.set_wgs84.assert_not_called()
        self.feeder.start.assert_not_called()

    def test_step_consumes_corners_with_variable_speed_and_never_calls_move_meters(self):
        runner = self.make_runner(count=0)
        runner.move_meters = Mock(side_effect=AssertionError("cannot use straight-line duration navigation"))
        runner.v = 60
        runner._apply(2)
        outputs = [call.args for call in self.client.set_wgs84.call_args_list]
        self.assertEqual(outputs[0], self.plan.path[1])
        self.assertEqual(len(outputs), 2)
        self.assertAlmostEqual(local(outputs[-1])[0], 100, delta=.01)
        self.assertAlmostEqual(local(outputs[-1])[1], 20, delta=.5)
        runner.v = 10
        runner._apply(1)
        self.assertAlmostEqual(runner.road_cursor.distance_m, 130)
        self.assertAlmostEqual(local(self.actual)[1], 30, delta=.5)
        self.assertTrue(all(self.plan.safety.contains_safe(point) for point in outputs))
        runner.move_meters.assert_not_called()

    def test_join_endpoint_requires_road_but_incoming_open_space_segment_does_not(self):
        _, plan = route_and_plan(count=0)
        plan.road_join_path_index = 1
        plan.road_join_position = plan.path[1]
        plan.road_join_distance_m = haversine(*plan.path[0], *plan.path[1])
        plan.safety = SimpleNamespace(contains_safe=Mock(return_value=True), segment_allowed=Mock(return_value=True))
        road = RoadSafetyFixture((plan.path[1:], plan.extension_loop))
        plan.only_road_safety = SimpleNamespace(contains_safe=Mock(side_effect=road.contains_safe),
                                               segment_allowed=Mock(side_effect=road.segment_allowed))
        runner = self.make_runner(count=0, plan=plan)
        plan.only_road_safety.contains_safe.reset_mock()
        runner.v = 120
        runner._apply(1)
        self.assertTrue(plan.safety.segment_allowed.called)
        incoming = plan.safety.segment_allowed.call_args
        self.assertEqual(incoming.kwargs["mode"], "obstacle_avoidance")
        self.assertEqual(incoming.args, (ORIGIN, plan.road_join_position))
        outgoing = plan.only_road_safety.segment_allowed.call_args
        self.assertEqual(outgoing.kwargs["mode"], "roads_only")
        self.assertEqual(outgoing.args[0], plan.road_join_position)
        self.assertTrue(all(call.kwargs["mode"] == "roads_only"
                            for call in plan.only_road_safety.contains_safe.call_args_list))

    def test_manual_full_main_path_is_required_even_after_app_mileage_and_checkpoint_goal(self):
        _, plan = route_and_plan()
        plan.planning_method = "manual"
        plan.manual_waypoints = (plan.path[2], plan.path[-1])
        runner = self.make_runner(plan=plan)
        runner.target_km = .05
        runner.run()
        self.assertEqual(self.counter, 1)
        self.assertTrue(runner.route_follower.complete)
        self.assertGreaterEqual(runner.road_cursor.distance_m, plan.planned_distance_m - 1e-5)
        self.assertGreaterEqual(self.distance, plan.planned_distance_m - .01)

    def test_automatic_also_finishes_its_full_previewed_main_path_before_ending(self):
        runner = self.make_runner()
        runner.target_km = .05
        runner.run()
        self.assertEqual(self.counter, 1)
        self.assertGreaterEqual(runner.road_cursor.distance_m, self.plan.planned_distance_m - 1e-5)
        self.assertGreaterEqual(self.distance, self.plan.planned_distance_m - .01)

    def test_invalid_join_metadata_is_rejected_before_reading_or_writing_a_device(self):
        _, plan = route_and_plan(count=0)
        plan.road_join_path_index = 1
        plan.road_join_distance_m = 0
        with self.assertRaisesRegex(ValueError, "道路接入点"):
            self.make_runner(count=0, plan=plan)
        self.client.gps_status.assert_not_called()
        self.client.set_wgs84.assert_not_called()

    def test_checkpoint_waits_at_road_approach_then_continues_full_path_and_extension(self):
        runner = self.make_runner()
        runner.move_meters = Mock(side_effect=AssertionError("no legacy navigation"))
        runner.run()
        self.assertEqual(self.counter, 1)
        self.assertEqual(runner.route_follower.mandatory_punched, 1)
        self.assertGreaterEqual(self.distance, 350)
        self.assertTrue(runner.road_cursor.on_extension)
        self.assertIsNotNone(self.entered)
        self.assertTrue(any("道路停留位置" in line for line in self.logs))
        self.assertTrue(any("里程达标" in line for line in self.logs))
        outputs = [call.args for call in self.client.set_wgs84.call_args_list]
        self.assertTrue(all(self.plan.safety.contains_safe(point) for point in outputs))
        self.assertFalse(any(haversine(*point, *position(100, 112)) < 5 for point in outputs))
        self.feeder.stop.assert_called_once_with()
        runner.move_meters.assert_not_called()

    def test_arrival_without_app_confirmation_holds_the_road_stop_then_fails(self):
        runner = self.make_runner()
        self.confirm = False
        with self.assertRaisesRegex(RuntimeError, "App 尚未确认打卡"):
            runner.run()
        stop = self.plan.checkpoints[0]
        self.assertAlmostEqual(runner.road_cursor.distance_m, stop.distance_m)
        self.assertLess(haversine(*self.actual, stop.approach_latitude, stop.approach_longitude), .001)
        self.assertEqual(runner.route_follower.confirmed_points, ())
        self.assertFalse(runner.road_cursor.on_extension)
        self.feeder.stop.assert_called_once_with()

    def test_missing_paused_cancelled_and_laterally_displaced_states_do_not_move(self):
        runner = self.make_runner(count=0)
        for state in (None, RunState(elapsed_s=1, control="继续跑步")):
            self.reader.read_state.side_effect = None
            self.reader.read_state.return_value = state
            runner._apply(1)
        self.client.set_wgs84.assert_not_called()
        runner.stop_requested = lambda: True
        with self.assertRaises(KeyboardInterrupt):
            runner._apply(1)
        runner.stop_requested = None
        self.actual = position(0, 20)
        self.reader.read_state.return_value = RunState(elapsed_s=1, control="暂停")
        with self.assertRaisesRegex(RuntimeError, "偏离道路控制位置"):
            runner._apply(1)
        self.client.set_wgs84.assert_not_called()

    def test_jitter_stays_in_forward_cone_and_never_reverses_actual_steps(self):
        runner = self.make_runner(count=0, jitter_m=1)
        recorded = []
        original = runner._apply_road_position

        def record(step):
            previous = self.actual
            original(step)
            recorded.append((previous, self.actual, step))

        runner._apply_road_position = record
        runner.v = 3
        for _ in range(1200):
            runner._apply(.2)
            self.clock.sleep(.2)
        self.assertTrue(runner.road_cursor.on_extension)
        self.assertGreater(len(recorded), 100)
        for previous, actual, step in recorded:
            mlat, mlon = meters_per_degree(step.position[0])
            dn = (actual[0] - step.position[0]) * mlat
            de = (actual[1] - step.position[1]) * mlon
            radius = math.hypot(dn, de)
            self.assertLessEqual(radius, 1.0001)
            forward = dn * step.north_unit + de * step.east_unit
            if radius > 1e-5:
                self.assertGreaterEqual(forward / radius, math.cos(math.radians(50)) - .0001)
            actual_forward = ((actual[0] - previous[0]) * mlat * step.north_unit
                              + (actual[1] - previous[1]) * mlon * step.east_unit)
            self.assertGreaterEqual(actual_forward, -1e-5)
            self.assertTrue(self.plan.safety.contains_safe(actual))
        self.assertTrue(any(haversine(*actual, *step.position) > .1 for _, actual, step in recorded))
        for _, actual, step in recorded:
            if step.remaining_m < 1e-7:
                self.assertLess(haversine(*actual, *step.position), .001)

    def test_unsafe_jitter_shrinks_and_never_emits_a_backwards_correction(self):
        runner = self.make_runner(count=0, jitter_m=1)
        original_safety = runner.road_safety
        runner.road_safety = SimpleNamespace(
            contains_safe=lambda point, mode=None: original_safety.contains_safe(point),
            segment_allowed=lambda previous, candidate, mode=None: abs(local(candidate)[1]) < 1e-5)
        runner.road_only_safety = runner.road_safety
        step = RoadStep(position(20, 0), 1, 0, 20, 80)
        runner._last_output_fix = self.actual = position(19.9, 0)
        runner._apply_road_position(step)
        self.assertLess(haversine(*self.actual, *step.position), .001)
        # All offset candidates are now forbidden. A centerline fallback would
        # move 0.5 m backwards, so keep the output until ideal progress catches up.
        runner._last_output_fix = self.actual = position(20.5, 0)
        before = self.client.set_wgs84.call_count
        runner._apply_road_position(step)
        self.assertEqual(self.client.set_wgs84.call_count, before)
        self.assertEqual(self.actual, position(20.5, 0))

    def test_uturn_shrinks_offset_before_reversal_and_moves_forward_in_each_new_tangent(self):
        _, plan = route_and_plan(count=0, jitter_m=1)
        plan.path = tuple(position(*point) for point in ((0, 0), (10, 0), (0, 0), (0, 10)))
        plan.extension_loop = tuple(position(*point) for point in ((0, 10), (0, 30), (20, 30), (20, 10), (0, 10)))
        plan.safety = RoadSafetyFixture((plan.path, plan.extension_loop))
        runner = self.make_runner(count=0, jitter_m=1, plan=plan)
        recorded = []
        original = runner._apply_road_position

        def record(step):
            previous = self.actual
            original(step)
            recorded.append((previous, self.actual, step))

        runner._apply_road_position = record
        runner.v = 2
        for _ in range(65):
            runner._apply(.2)
        self.assertTrue(any(step.north_unit < -.9 for _, _, step in recorded))
        for previous, actual, step in recorded:
            mlat, mlon = meters_per_degree(step.position[0])
            forward = ((actual[0] - previous[0]) * mlat * step.north_unit
                       + (actual[1] - previous[1]) * mlon * step.east_unit)
            self.assertGreaterEqual(forward, -1e-6)
            if step.remaining_m < 1e-7:
                self.assertLess(haversine(*actual, *step.position), .001)

    def test_real_safety_helper_checks_jitter_and_segments_around_a_building_in_both_modes(self):
        from campus_road_planner import RoadSafety

        def ring(offsets):
            return [[longitude, latitude] for latitude, longitude in
                    (position(*offset) for offset in offsets)]

        for mode in ("roads_only", "obstacle_avoidance"):
            with self.subTest(mode=mode):
                self.actual, self.distance = ORIGIN, 0
                _, plan = route_and_plan(count=0, jitter_m=1)
                geometry = {"campus_boundary": [ring(((-300, -300), (-300, 400), (400, 400),
                                                       (400, -300), (-300, -300)))],
                            "obstacles": [[ring(((20, 20), (20, 80), (80, 80), (80, 20), (20, 20)))]],
                            "roads": [[[longitude, latitude] for latitude, longitude in line]
                                      for line in (plan.path, plan.extension_loop)],
                            "road_tolerance_m": 1}
                plan.mode = mode
                plan.safety = RoadSafety(ORIGIN, geometry, mode)
                runner = self.make_runner(count=0, jitter_m=1, plan=plan)
                self.client.set_wgs84.reset_mock()
                runner.v = 120
                runner._apply(2)
                outputs = [call.args for call in self.client.set_wgs84.call_args_list]
                self.assertGreaterEqual(len(outputs), 3)
                self.assertFalse(plan.safety.segment_allowed(ORIGIN, position(100, 100)))
                previous = ORIGIN
                for output in outputs:
                    self.assertTrue(plan.safety.contains_safe(output))
                    self.assertTrue(plan.safety.segment_allowed(previous, output))
                    previous = output

    def test_three_meter_output_really_uses_the_larger_forward_range_and_stays_safe_through_corners(self):
        from campus_road_planner import RoadSafety

        _, plan = route_and_plan(count=0, jitter_m=3)
        boundary = [position(*point) for point in ((-300, -300), (-300, 400), (400, 400),
                                                   (400, -300), (-300, -300))]
        geometry = {"campus_boundary": [[[longitude, latitude] for latitude, longitude in boundary]],
                    "obstacles": [], "roads": [[[longitude, latitude] for latitude, longitude in line]
                                                 for line in (plan.path, plan.extension_loop)],
                    "road_tolerance_m": 3, "clearance_m": 2}
        plan.safety = RoadSafety(ORIGIN, geometry, "roads_only")
        runner = self.make_runner(count=0, jitter_m=3, plan=plan)
        original = runner._apply_road_position
        radii = []

        def inspect_output(step):
            previous = self.actual
            original(step)
            mlat, mlon = meters_per_degree(step.position[0])
            dn = (self.actual[0] - step.position[0]) * mlat
            de = (self.actual[1] - step.position[1]) * mlon
            radius = math.hypot(dn, de)
            radii.append(radius)
            self.assertLessEqual(radius, 3.00001)
            if radius > 1e-5:
                cosine = (dn * step.north_unit + de * step.east_unit) / radius
                self.assertGreaterEqual(cosine, math.cos(math.radians(50)) - 1e-5)
            actual_forward = ((self.actual[0] - previous[0]) * mlat * step.north_unit
                              + (self.actual[1] - previous[1]) * mlon * step.east_unit)
            self.assertGreaterEqual(actual_forward, -1e-6)
            self.assertTrue(plan.safety.contains_safe(self.actual))
            self.assertTrue(plan.safety.segment_allowed(previous, self.actual))
            if step.remaining_m < 1e-7:
                self.assertLess(radius, .001)

        runner._apply_road_position = inspect_output
        runner.v = 3
        for _ in range(800):
            runner._apply(.2)
            self.clock.sleep(.2)
        self.assertGreater(max(radii), 1.5, "a real 3 m setting must not silently remain capped at 1 m")
        self.assertTrue(runner.road_cursor.on_extension)
        self.assertAlmostEqual(runner.road_cursor.distance_m, 480, places=5)

    def test_unsafe_next_segment_stops_instead_of_using_a_direct_shortcut(self):
        runner = self.make_runner(count=0)
        runner.road_safety = SimpleNamespace(contains_safe=lambda _, mode=None: True,
                                            segment_allowed=lambda *_, mode=None: False)
        runner.road_only_safety = runner.road_safety
        with self.assertRaisesRegex(RuntimeError, "连接线段不安全"):
            runner._apply(1)
        self.client.set_wgs84.assert_not_called()


if __name__ == "__main__":
    unittest.main()
