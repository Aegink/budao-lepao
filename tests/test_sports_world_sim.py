"""Full virtual-clock Sports World runs with independent app-side checkpoints.

No server, emulator, UI, OCR engine, or sensor thread is used. The simulated app
awards a point only after GPS stays inside that point's radius long enough;
CampusRunner and RouteFollower cannot directly alter app-side completion.
"""
import math
import unittest
from unittest.mock import Mock, patch

import campus_run
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import haversine, offset_meters
from sports_world_route import PreparedRoute, RoutePoint


ORIGIN = (0.1, 0.1)
OFFSETS = ((100, -220), (-80, -250), (-180, -250), (80, 50), (-100, 50))


def route_for_simulation():
    points = tuple(RoutePoint("mandatory" if index == 0 else f"ordinary-{index}",
                              *offset_meters(*ORIGIN, *offset), index == 0)
                   for index, offset in enumerate(OFFSETS))
    return PreparedRoute(ORIGIN, points, (1080, 1920),
                         ((0.0255, -2.014), (2.052, -0.0095)))


class VirtualClock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise AssertionError("simulation received an invalid sleep")
        self.t += seconds
        if self.t > 2800:
            raise AssertionError("runner did not complete within 30 virtual minutes")


class SimulatedSportsWorld:
    def __init__(self, clock, route, *, confirm_checkpoints=True):
        self.clock = clock
        self.route = route
        self.position = route.origin
        self.distance_m = 0.0
        # Recording is already active before the controller begins. Waiting
        # before the first GPS movement therefore still costs elapsed time.
        self.started_at = clock.monotonic()
        self.entered_at = {}
        self.passed = set()
        self.confirm_checkpoints = confirm_checkpoints

    def tick(self):
        for index, point in enumerate(self.route.points):
            if index in self.passed:
                continue
            distance = haversine(*self.position, point.latitude, point.longitude)
            if distance > 20:
                self.entered_at.pop(index, None)
                continue
            entered = self.entered_at.setdefault(index, self.clock.monotonic())
            if self.confirm_checkpoints and self.clock.monotonic() - entered >= 1.0:
                self.passed.add(index)

    def set_position(self, latitude, longitude):
        self.distance_m += haversine(*self.position, latitude, longitude)
        self.position = latitude, longitude
        self.tick()

    @property
    def punched(self):
        self.tick()
        return len(self.passed)

    @property
    def mandatory_passed(self):
        self.tick()
        return any(self.route.points[index].mandatory for index in self.passed)

    @property
    def elapsed_s(self):
        return int(self.clock.monotonic() - self.started_at)

    def read_state(self):
        self.tick()
        # Expose only completed hundredths of a kilometre, as a coarse app
        # display would. Never credit an unfinished final distance bucket.
        displayed_distance = math.floor(self.distance_m / 10.0) * 10.0
        return RunState(distance_m=displayed_distance, elapsed_s=self.elapsed_s,
                        punched=len(self.passed), control="暂停")


class FakeClient:
    def __init__(self, app):
        self.app = app
        self.writes = []

    def gps_status(self):
        return {"location": self.app.position, "enabled": True, "satellites": 12}

    def set_wgs84(self, latitude, longitude):
        self.writes.append((latitude, longitude))
        self.app.set_position(latitude, longitude)

    def adb_shell(self, *args):
        if args == ("dumpsys", "activity", "activities"):
            return ("topResumedActivity=ActivityRecord{abc u0 "
                    f"{SPORTS_WORLD.package}/.mvi.run.RunRandomActivity t1}}")
        raise AssertionError(f"unexpected device command in offline simulation: {args!r}")


class SportsWorldClosedLoopTests(unittest.TestCase):
    def run_simulation(self, *, confirm_checkpoints=True):
        route = route_for_simulation()
        clock = VirtualClock()
        app = SimulatedSportsWorld(clock, route, confirm_checkpoints=confirm_checkpoints)
        client = FakeClient(app)
        reader = Mock()
        reader.read_state.side_effect = app.read_state
        feeder = Mock()
        log = []
        with patch.object(campus_run, "time", clock), \
                patch.object(campus_run, "SportsWorldReader", return_value=reader), \
                patch.object(campus_run, "SportsWorldController"), \
                patch.object(campus_run, "StepFeeder", return_value=feeder):
            runner = campus_run.CampusRunner(
                client, pace_min_km=6.0, target_km=2.05, cp_needed=3,
                app="sports-world", route=route, watcher=False, legacy_simulation=True, sensor_mode="shake",
                auto_start=False, auto_finish=False, log=log.append,
            )
            self.assertEqual(client.writes, [], "constructing a runner must not reposition an active record")
            if confirm_checkpoints:
                runner.run()
            else:
                with self.assertRaisesRegex(RuntimeError, "尚未确认打卡"):
                    runner.run()
        return runner, app, client, feeder, log

    def test_completes_three_app_confirmed_points_with_mandatory_and_two_kilometres(self):
        runner, app, client, feeder, log = self.run_simulation()
        self.assertGreaterEqual(app.punched, 3)
        self.assertTrue(app.mandatory_passed)
        self.assertGreaterEqual(app.distance_m, 2050)
        self.assertGreaterEqual(app.read_state().distance_m, 2050)
        self.assertEqual(len(runner.route_follower.confirmed_points), 3)
        self.assertTrue(runner.route_follower.confirmed_points[0].mandatory)
        self.assertEqual(runner.route_follower.mandatory_punched, 1)
        pace = app.elapsed_s / (app.distance_m / 1000.0)
        self.assertGreaterEqual(pace, 180)
        self.assertLessEqual(pace, 480)
        self.assertLess(abs(pace - 360), 15)
        self.assertGreater(len(client.writes), 100)
        feeder.start.assert_called_once_with()
        feeder.stop.assert_called_once_with()
        self.assertTrue(any("里程达标" in line for line in log))

    def test_geographic_arrival_without_app_confirmation_stops_instead_of_awarding_points(self):
        runner, app, client, feeder, _ = self.run_simulation(confirm_checkpoints=False)
        self.assertEqual(app.punched, 0)
        self.assertFalse(app.mandatory_passed)
        self.assertEqual(runner.route_follower.confirmed_points, ())
        self.assertGreater(len(client.writes), 0)
        self.assertLess(app.distance_m, 400)
        feeder.start.assert_called_once_with()
        feeder.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
