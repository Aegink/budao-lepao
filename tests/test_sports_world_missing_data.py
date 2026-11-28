"""Regressions for the shared missing-data deadline during nested navigation."""
import unittest
from unittest.mock import Mock, patch

import campus_run
from campus_state import RunState
from tools.offline_sports_world_check import Scenario, VirtualClock, run_case, synthetic_route


class CentralMissingDataDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.clock_patch = patch.object(campus_run, "time", self.clock)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.reader_patch = patch.object(campus_run, "SportsWorldReader")
        self.reader = self.reader_patch.start().return_value
        self.addCleanup(self.reader_patch.stop)
        self.controller_patch = patch.object(campus_run, "SportsWorldController")
        self.controller_patch.start()
        self.addCleanup(self.controller_patch.stop)
        self.feeder_patch = patch.object(campus_run, "StepFeeder")
        self.feeder = self.feeder_patch.start().return_value
        self.addCleanup(self.feeder_patch.stop)
        self.client = Mock()
        self.client.gps_status.return_value = {"location": (0.1, 0.1)}
        self.client.adb_shell.return_value = ""
        self.runner = campus_run.CampusRunner(
            self.client, 6, 2.05, 0, app="sports-world", watcher=False, legacy_simulation=True, sensor_mode="shake",
            log=lambda _: None,
        )
        self.runner._recording_seen = True
        self.reader.read_state.return_value = None

    def test_long_move_does_not_wait_for_segment_end_before_missing_data_error(self):
        started = self.clock.now
        before = self.runner.lat, self.runner.lon
        with self.assertRaisesRegex(RuntimeError, "15 秒没有有效读数"):
            self.runner.move_for(60)
        self.assertGreaterEqual(self.clock.now - started, 15)
        self.assertLess(self.clock.now - started, 15.5)
        self.assertEqual((self.runner.lat, self.runner.lon), before)
        self.client.set_wgs84.assert_not_called()
        self.assertTrue(self.feeder.pause.called)
        self.feeder.resume.assert_not_called()

    def test_repeated_fresh_waits_share_one_deadline_instead_of_restarting_it(self):
        self.runner.watcher = Mock(latest=None, stamp=self.clock.now, fatal=None)
        started = self.clock.now
        self.assertIsNone(self.runner.fresh_state(since=started + 1))
        self.assertGreaterEqual(self.clock.now - started, 10)
        self.assertEqual(self.runner._missing_state_since, started)
        with self.assertRaisesRegex(RuntimeError, "15 秒没有有效读数"):
            self.runner.fresh_state(since=self.clock.now + 1)
        self.assertLess(self.clock.now - started, 15.5)
        self.runner.watcher.wait_fresh.assert_not_called()
        self.client.set_wgs84.assert_not_called()

    def test_valid_sample_clears_deadline_and_later_loss_gets_a_new_interval(self):
        self.assertIsNone(self.runner.state())
        self.clock.sleep(10)
        valid = RunState(distance_m=100, elapsed_s=40, control="暂停")
        self.reader.read_state.return_value = valid
        self.assertIs(self.runner.state(), valid)
        self.assertIsNone(self.runner._missing_state_since)
        self.clock.sleep(9)
        self.reader.read_state.return_value = None
        second_loss = self.clock.now
        self.assertIsNone(self.runner.state())
        self.assertEqual(self.runner._missing_state_since, second_loss)
        self.clock.sleep(14.9)
        self.assertIsNone(self.runner.state())
        self.clock.sleep(0.2)
        with self.assertRaisesRegex(RuntimeError, "15 秒没有有效读数"):
            self.runner.state()

    def test_valid_pause_is_not_missing_data_and_clears_previous_loss(self):
        self.assertIsNone(self.runner.state())
        self.clock.sleep(10)
        paused = RunState(distance_m=100, elapsed_s=40, control="继续跑步")
        self.reader.read_state.return_value = paused
        self.assertIs(self.runner.state(), paused)
        self.assertIsNone(self.runner._missing_state_since)
        self.clock.sleep(30)
        self.assertIs(self.runner.state(), paused)
        self.assertIsNone(self.runner._missing_state_since)
        self.assertTrue(self.feeder.pause.called)
        self.client.set_wgs84.assert_not_called()

    def test_waiting_before_first_recording_has_no_missing_data_deadline(self):
        self.runner._recording_seen = False
        for _ in range(4):
            self.assertIsNone(self.runner.state())
            self.assertIsNone(self.runner._missing_state_since)
            self.clock.sleep(30)
        self.client.set_wgs84.assert_not_called()
        self.feeder.pause.assert_not_called()


class AsynchronousMissingDataRegressionTests(unittest.TestCase):
    def test_background_read_loss_during_checkpoint_navigation_stops_within_twenty_seconds(self):
        # A portable five-point fixture uses the same campus geometry as the
        # captured route, without depending on a user's local calibration file.
        scenario = Scenario("prolonged_missing", missing_start=40,
                            missing_duration=1200, expected="stopped")
        result = run_case(synthetic_route(), scenario)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["outcome"], "stopped")
        self.assertIn("15 秒没有有效读数", result["error"])
        self.assertLessEqual(result["stop_latency_s"], 20)
        self.assertEqual(result["app_checkpoint_count"], 0)
        self.assertFalse(result["mandatory_app_confirmed"])
        self.assertLessEqual(result["last_gps_write_s"], result["first_missing_delivery_s"])
        self.assertTrue(result["checks"]["no_false_success_log"])
        self.assertTrue(result["checks"]["feeder_stopped"])


if __name__ == "__main__":
    unittest.main()
