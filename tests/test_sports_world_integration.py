"""Device-free integration checks for prepared routes and the pre-run guard."""
import io
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

import campus_run
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import haversine, meters_per_degree, offset_meters
from sports_world import UIElement
from sports_world_prepare import HomeMapPreparer
from sports_world_route import PreparedRoute, RoutePoint
from sports_world_vision import MapMarker


ORIGIN = (31.64, 118.89)
HOME = SPORTS_WORLD.package + "/.mvi.home.HomeActivity"
RUN = SPORTS_WORLD.package + "/.mvi.run.RunRandomActivity"
PIN_OFFSETS = ((100, 0), (140, 80), (-90, 100), (40, -150), (-130, -80))


def prepared_route():
    points = tuple(RoutePoint("mandatory" if i == 0 else f"ordinary{i}",
                              *offset_meters(*ORIGIN, *offset), i == 0)
                   for i, offset in enumerate(PIN_OFFSETS))
    return PreparedRoute(ORIGIN, points, (1920, 2560), ((0.0, -1.0), (1.0, 0.0)))


class RunnerRouteIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.route = prepared_route()
        self.client = Mock()
        self.client.gps_status.return_value = {"location": ORIGIN}
        self.client.adb_shell.return_value = f"topResumedActivity: ActivityRecord{{a u0 {RUN} t1}}"
        self.reader_patch = patch.object(campus_run, "SportsWorldReader")
        self.reader = self.reader_patch.start().return_value
        self.addCleanup(self.reader_patch.stop)
        self.controller_patch = patch.object(campus_run, "SportsWorldController")
        self.controller_patch.start()
        self.addCleanup(self.controller_patch.stop)
        self.feeder_patch = patch.object(campus_run, "StepFeeder")
        self.feeder_patch.start()
        self.addCleanup(self.feeder_patch.stop)
        self.runner = campus_run.CampusRunner(
            self.client, 6, 2.05, 3, app="sports-world", route=self.route,
            watcher=False, log=lambda _: None, legacy_simulation=True, sensor_mode="shake",
        )

    def read_state(self, *, count=0, distance=0, elapsed=1):
        state = RunState(distance_m=distance, elapsed_s=elapsed, punched=count, control="暂停")
        self.reader.read_state.return_value = state
        return state, self.runner._read()

    def place_at_confirmed_fix(self, latitude, longitude):
        self.runner.lat, self.runner.lon = latitude, longitude
        self.client.gps_status.return_value = {"location": (latitude, longitude)}

    def test_actual_reader_metrics_gain_geographic_target_without_moving_device(self):
        original, state = self.read_state(distance=12, elapsed=5)
        mandatory = self.route.plan()[0]
        self.assertIs(state, original)
        self.assertEqual((state.distance_m, state.elapsed_s, state.punched), (12, 5, 0))
        self.assertEqual(state.cp_name, mandatory.name)
        self.assertAlmostEqual(state.cp_dist_m, haversine(*ORIGIN, mandatory.latitude, mandatory.longitude))
        self.assertEqual((state.mandatory_punched, state.mandatory_total), (0, 1))
        self.client.set_wgs84.assert_not_called()

    def test_location_arrival_without_new_app_counter_never_completes_checkpoint(self):
        self.read_state()
        mandatory = self.route.plan()[0]
        self.place_at_confirmed_fix(mandatory.latitude, mandatory.longitude)
        _, state = self.read_state(distance=100, elapsed=40)
        self.assertAlmostEqual(state.cp_dist_m, 0)
        self.assertEqual(state.mandatory_punched, 0)
        self.assertEqual(self.runner.route_follower.current_target, mandatory)
        self.assertEqual(self.runner.route_follower.confirmed_points, ())
        self.assertFalse(self.runner._punch_signal(state, mandatory.name, None)[0])

    def test_nearby_app_counter_increment_advances_target_and_proves_mandatory(self):
        self.read_state()
        plan = self.route.plan()
        self.place_at_confirmed_fix(plan[0].latitude, plan[0].longitude)
        _, state = self.read_state(count=1, distance=100, elapsed=40)
        self.assertEqual(state.cp_name, plan[1].name)
        self.assertEqual(state.mandatory_punched, 1)
        self.assertEqual(self.runner.route_follower.confirmed_points, (plan[0],))
        self.assertFalse(self.runner._checkpoints_satisfied(state))
        self.place_at_confirmed_fix(plan[1].latitude, plan[1].longitude)
        _, state = self.read_state(count=2, distance=180, elapsed=70)
        self.assertEqual(state.cp_name, plan[2].name)
        self.assertEqual(state.mandatory_punched, 1)

    def test_counter_increase_far_from_target_is_rejected(self):
        self.read_state()
        with self.assertRaisesRegex(RuntimeError, "距预期点位"):
            self.read_state(count=1, distance=10, elapsed=5)
        self.assertEqual(self.runner.route_follower.confirmed_points, ())

    def test_missing_actual_gps_fix_invalidates_state_without_confirming_progress(self):
        self.client.gps_status.return_value = {"location": None}
        _, state = self.read_state()
        self.assertIsNone(state)
        self.assertEqual(self.runner.route_follower.confirmed_points, ())
        self.client.set_wgs84.assert_not_called()

    def test_commanded_position_more_than_25_metres_from_readback_is_rejected(self):
        self.runner.lat, self.runner.lon = offset_meters(*ORIGIN, 30, 0)
        # GPS still reports the old position: a command is not a confirmed fix.
        with self.assertRaisesRegex(RuntimeError, "25 米"):
            self.read_state()
        self.assertEqual(self.runner.route_follower.confirmed_points, ())
        self.client.set_wgs84.assert_not_called()

    def test_target_distance_uses_actual_gps_readback_instead_of_commanded_position(self):
        actual_fix = offset_meters(*ORIGIN, 10, 0)
        self.client.gps_status.return_value = {"location": actual_fix}
        _, state = self.read_state()
        mandatory = self.route.plan()[0]
        self.assertAlmostEqual(state.cp_dist_m, haversine(*actual_fix, mandatory.latitude, mandatory.longitude))
        commanded_distance = haversine(self.runner.lat, self.runner.lon, mandatory.latitude, mandatory.longitude)
        self.assertGreater(abs(state.cp_dist_m - commanded_distance), 9)
        self.assertEqual(self.runner.route_follower.confirmed_points, ())

    def test_north_bearing_zero_does_not_fall_back_to_previous_heading(self):
        self.runner.bearing = 123
        self.assertEqual(self.runner.bearing_to_checkpoint(100), 0.0)


class HomePreparationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.state = {"position": ORIGIN, "recording": False}
        self.now = 0.0
        self.client = Mock()
        self.client.gps_status.side_effect = lambda: {"location": self.state["position"]}

        def write_position(latitude, longitude):
            self.state["position"] = latitude, longitude

        self.client.set_wgs84.side_effect = write_position
        self.reader = Mock()
        self.reader.top_activity.side_effect = lambda: RUN if self.state["recording"] else HOME
        self.reader.ui_nodes.return_value = [
            UIElement("学校要求", SPORTS_WORLD.package + ":id/tvTarget", enabled=True),
            UIElement("", SPORTS_WORLD.package + ":id/img_start_btn", enabled=True),
        ]
        self.reader.shot.return_value = SimpleNamespace(size=(1920, 2560))
        self.vision = Mock()
        # Each GPS phase can be sampled repeatedly while the real preparer
        # waits for stable map frames. Geometry follows the current GPS fix,
        # rather than consuming one synthetic screenshot per movement.
        self.vision.detect.side_effect = lambda _: self.markers_for_position()
        self.sleep = Mock(side_effect=self.advance_time)
        self.preparer = HomeMapPreparer(self.client, self.reader, self.vision,
                                       log=lambda _: None, sleep=self.sleep,
                                       clock=lambda: self.now)

    def advance_time(self, seconds):
        self.now += seconds

    def markers_for_position(self):
        mlat, mlon = meters_per_degree(ORIGIN[0])
        position = self.state["position"]
        displacement = np.asarray(((position[0] - ORIGIN[0]) * mlat,
                                    (position[1] - ORIGIN[1]) * mlon))
        transform = np.asarray(((0.8, 1.2), (-1.2, 0.8)))
        location = np.asarray((800.0, 1000.0))
        markers = [MapMarker("location", False, (775, 975, 825, 1025), 0.999)]
        for index, target in enumerate(PIN_OFFSETS):
            x, y = location + transform @ (np.asarray(target) - displacement)
            markers.append(MapMarker("mandatory" if index == 0 else "ordinary", False,
                                     (x - 20, y - 60, x + 20, y), 0.999))
        return markers

    def test_active_random_run_is_rejected_before_any_gps_write(self):
        self.state["recording"] = True
        with self.assertRaisesRegex(RuntimeError, "未记录"):
            self.preparer.prepare()
        self.client.set_wgs84.assert_not_called()
        self.vision.detect.assert_not_called()

    def test_successful_home_calibration_restores_origin_and_never_taps_go(self):
        route = self.preparer.prepare()
        self.assertEqual(route.origin, ORIGIN)
        self.assertEqual(self.state["position"], ORIGIN)
        self.assertEqual(self.client.set_wgs84.call_count, 3)
        self.assertEqual(self.client.set_wgs84.call_args_list[-1].args, ORIGIN)
        self.client.adb_shell.assert_not_called()
        self.assertEqual(len(route.points), 5)
        np.testing.assert_allclose(route.pixel_jacobian, ((-0.8, -1.2), (1.2, -0.8)), atol=1e-8)
        self.assertGreater(self.reader.shot.call_count, 4)
        self.assertGreaterEqual(self.now, 5.0)

    def test_capture_failure_mid_preparation_restores_position_while_still_home(self):
        def detect(image):
            # Fail after the first probe has moved GPS, not during one of the
            # repeated initial-page captures needed by the stability waiter.
            if self.client.set_wgs84.call_count == 1:
                raise RuntimeError("synthetic vision failure")
            return self.markers_for_position()

        self.vision.detect.side_effect = detect
        with self.assertRaisesRegex(RuntimeError, "vision failure"):
            self.preparer.prepare()
        self.assertEqual(self.state["position"], ORIGIN)
        self.assertEqual(self.client.set_wgs84.call_count, 2)
        self.assertEqual(self.client.set_wgs84.call_args_list[-1].args, ORIGIN)

    def test_user_starting_record_mid_probe_prevents_restoration_into_active_run(self):
        def start_record(seconds):
            self.advance_time(seconds)
            if self.client.set_wgs84.call_count:
                self.state["recording"] = True

        self.sleep.side_effect = start_record
        with self.assertRaisesRegex(RuntimeError, "未记录"):
            self.preparer.prepare()
        self.assertEqual(self.client.set_wgs84.call_count, 1)
        self.assertNotEqual(self.state["position"], ORIGIN)
        self.assertTrue(self.state["recording"])
        self.assertNotEqual(self.client.set_wgs84.call_args.args, ORIGIN)


class CommandLineGuardTests(unittest.TestCase):
    def assert_early_parser_error(self, arguments):
        with patch.object(campus_run.sys, "argv", ["campus_run.py", *arguments]), \
                patch.object(campus_run, "discover_mumu") as discover, \
                patch.object(campus_run, "_acquire_run_lock") as acquire_lock, \
                patch("sys.stderr", new_callable=io.StringIO), \
                self.assertRaises(SystemExit) as caught:
            campus_run.main()
        self.assertEqual(caught.exception.code, 2)
        discover.assert_not_called()
        acquire_lock.assert_not_called()

    def test_random_run_without_prepared_route_errors_before_device_discovery(self):
        self.assert_early_parser_error(["--app", "sports-world"])

    def test_preparation_requires_apk_before_device_discovery(self):
        self.assert_early_parser_error(["--app", "sports-world", "--prepare-route"])

    def test_free_run_zero_checkpoints_still_requires_a_calibrated_road_origin(self):
        self.assert_early_parser_error(["--app", "sports-world", "--cps", "0", "--skip-check"])


if __name__ == "__main__":
    unittest.main()
