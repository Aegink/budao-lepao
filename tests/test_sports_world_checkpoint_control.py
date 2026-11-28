"""Checkpoint control regressions with virtual time and no device actions."""
import unittest
from unittest.mock import Mock, call, patch

from app_profiles import LEPAO, SPORTS_WORLD
from campus_run import CampusRunner
from campus_state import RunState


class VirtualClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def observed(counter=0, distance=10.0, *, paused=False, name="必经点"):
    return RunState(distance_m=150, elapsed_s=60, punched=counter,
                    cp_name=name, cp_dist_m=distance,
                    control="继续" if paused else "暂停")


def runner_fixture(clock, *, legacy=False):
    # Bypass construction: a constructor would discover a real emulator.
    runner = CampusRunner.__new__(CampusRunner)
    runner.app = LEPAO if legacy else SPORTS_WORLD
    runner.route_follower = None if legacy else object()
    runner.road_cursor = None  # This fixture explicitly exercises legacy control.
    runner.watcher = None
    runner.punched = 0
    runner.bearing = 0.0
    runner.last = clock.monotonic()
    runner.log = Mock()
    runner.feeder = Mock()
    runner.move_for = Mock(side_effect=clock.sleep)
    runner.move_meters = Mock()
    runner.bearing_to_checkpoint = Mock(return_value=0.0)
    return runner


class CheckpointControlTests(unittest.TestCase):
    def test_confirmed_route_increment_never_moves_towards_next_distance_on_old_bearing(self):
        clock = VirtualClock()
        runner = runner_fixture(clock)
        initial = observed(distance=150)
        nearer = observed(distance=90)
        # RouteFollower has already accepted the app's pass. The same state now
        # describes the NEXT point, not the point reached on the northward leg.
        passed = observed(counter=1, distance=250, name="下一普通点")
        runner.state = Mock(side_effect=[initial, passed, passed])
        runner.fresh_state = Mock(side_effect=[initial, nearer, passed])
        moves = []

        def move(meters):
            moves.append((meters, runner.bearing))
            clock.sleep(meters / 3.0)

        runner.move_meters.side_effect = move
        with patch("campus_run.time", clock):
            self.assertTrue(runner.go_to_checkpoint(initial))
        self.assertEqual(moves, [(60.0, 0.0)])
        self.assertEqual(runner.state.call_count, 2)
        self.assertEqual(runner.punched, passed.punched)

    def test_route_increment_on_first_observation_is_consumed_without_any_movement(self):
        clock = VirtualClock()
        runner = runner_fixture(clock)
        initial = observed(distance=120)
        runner.state = Mock(return_value=observed(counter=1, distance=300, name="下一点"))
        runner.fresh_state = Mock()
        with patch("campus_run.time", clock):
            self.assertTrue(runner.go_to_checkpoint(initial))
        runner.move_meters.assert_not_called()
        runner.move_for.assert_not_called()
        runner.fresh_state.assert_not_called()
        self.assertEqual(runner.state.call_count, 1)

    def test_legacy_counter_signal_still_needs_two_observations(self):
        clock = VirtualClock()
        runner = runner_fixture(clock, legacy=True)
        initial = observed(distance=10)
        runner.state = Mock(return_value=observed(counter=1, distance=10))
        with patch("campus_run.time", clock):
            self.assertTrue(runner.go_to_checkpoint(initial))
        self.assertEqual(runner.state.call_count, 2)
        self.assertEqual(runner.punched, 1)
        runner.move_meters.assert_not_called()

    def test_dwell_pauses_on_unknown_and_paused_then_resumes_before_pass(self):
        clock = VirtualClock()
        runner = runner_fixture(clock)
        initial = observed(distance=10)
        running = observed(distance=10)
        paused = observed(distance=10, paused=True)
        passed = observed(counter=1, distance=200, name="下一普通点")
        runner.state = Mock(side_effect=[initial, None, paused, running, passed])
        runner.fresh_state = Mock()
        with patch("campus_run.time", clock):
            self.assertTrue(runner.go_to_checkpoint(initial))
        self.assertEqual(runner.feeder.method_calls,
                         [call.pause(), call.pause(), call.resume(), call.resume()])
        self.assertEqual(clock.sleeps, [0.2, 0.2, 0.4])
        self.assertAlmostEqual(runner.last, clock.monotonic())
        self.assertEqual(runner.punched, 1)
        runner.move_meters.assert_not_called()
        runner.move_for.assert_not_called()

    def test_dwell_does_not_consume_a_counter_while_still_paused(self):
        clock = VirtualClock()
        runner = runner_fixture(clock)
        initial = observed(distance=10)
        paused_pass = observed(counter=1, distance=200, paused=True, name="下一点")
        resumed_pass = observed(counter=1, distance=200, name="下一点")
        runner.state = Mock(side_effect=[initial, paused_pass, resumed_pass])
        counter_during_pause = []
        original_sleep = clock.sleep

        def sleep(seconds):
            counter_during_pause.append(runner.punched)
            original_sleep(seconds)

        clock.sleep = sleep
        with patch("campus_run.time", clock):
            self.assertTrue(runner.go_to_checkpoint(initial))
        self.assertEqual(counter_during_pause, [0])
        self.assertEqual(runner.feeder.method_calls, [call.pause(), call.resume()])
        self.assertEqual(runner.punched, 1)

    def test_missing_dwell_state_times_out_without_output_or_false_pass(self):
        clock = VirtualClock()
        runner = runner_fixture(clock)
        initial = observed(distance=10)
        first = True

        def read():
            nonlocal first
            if first:
                first = False
                return initial
            return None

        runner.state = Mock(side_effect=read)
        with patch("campus_run.time", clock):
            with self.assertRaisesRegex(RuntimeError, "尚未确认打卡"):
                runner.go_to_checkpoint(initial)
        self.assertEqual(runner.punched, 0)
        self.assertGreater(runner.feeder.pause.call_count, 1)
        runner.feeder.resume.assert_not_called()
        runner.move_for.assert_not_called()
        runner.move_meters.assert_not_called()


if __name__ == "__main__":
    unittest.main()
