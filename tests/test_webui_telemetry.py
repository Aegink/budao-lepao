"""Observed UI metrics must remain current while the runner is navigating."""
import json
import unittest
from unittest.mock import Mock, patch

import campus_run
from app_profiles import SPORTS_WORLD
from campus_state import RunState


class ConsoleTelemetryTests(unittest.TestCase):
    def runner(self, enabled=True):
        runner = campus_run.CampusRunner.__new__(campus_run.CampusRunner)
        runner.app = SPORTS_WORLD
        runner.reader = Mock()
        runner.route_follower = None
        runner.console_state = enabled
        runner._console_state_at = None
        runner.log = Mock()
        return runner

    def payload(self, runner):
        line = runner.log.call_args.args[0]
        self.assertTrue(line.startswith("@console-state "))
        return json.loads(line.removeprefix("@console-state "))

    def test_background_read_publishes_actual_app_metrics_without_control_loop(self):
        runner = self.runner()
        state = RunState(distance_m=720, elapsed_s=259, punched=2,
                         mandatory_punched=1, mandatory_total=1)
        runner.reader.read_state.return_value = state
        self.assertIs(runner._read(), state)
        self.assertEqual(self.payload(runner), {
            "distance_m": 720, "elapsed_s": 259, "punched": 2,
            "mandatory_punched": 1, "mandatory_total": 1,
            "pace_s_per_km": 259 / .72,
        })

    def test_frequent_reads_are_throttled_but_next_observation_is_published(self):
        runner = self.runner()
        runner.reader.read_state.side_effect = [
            RunState(distance_m=10, elapsed_s=1),
            RunState(distance_m=20, elapsed_s=2),
            RunState(distance_m=50, elapsed_s=3),
        ]
        with patch.object(campus_run.time, "monotonic", side_effect=[100, 100.1, 100.6]):
            runner._read()
            runner._read()
            runner._read()
        self.assertEqual(runner.log.call_count, 2)
        self.assertEqual(self.payload(runner)["elapsed_s"], 3)
        self.assertEqual(self.payload(runner)["distance_m"], 50)

    def test_missing_frame_does_not_invent_metrics_or_advance_app_time(self):
        runner = self.runner()
        runner.reader.read_state.return_value = None
        self.assertIsNone(runner._read())
        runner.log.assert_not_called()

    def test_existing_cli_does_not_emit_protocol_unless_requested(self):
        runner = self.runner(enabled=False)
        runner.reader.read_state.return_value = RunState(elapsed_s=10)
        runner._read()
        runner.log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
