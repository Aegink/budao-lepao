"""Ended-but-unconfirmed saving is distinct from a running-control failure."""
import io
import tempfile
import unittest
from unittest.mock import Mock, patch

import campus_run
from sports_world import FinishPendingError
from web_console import ConsoleState, Job
from tests.test_web_console import FakeProcess


class FinishPendingJobTests(unittest.TestCase):
    def finalized(self, *, action="run", app="sports-world", code=3, stopped=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = ConsoleState(temporary.name)
        config = dict(state.defaults, app=app)
        process = FakeProcess(["offline-fake-process"])
        job = Job("pending-fixture", action, process, process.command, config, None,
                  stop_requested=stopped)
        state.job = job
        process.finish(code)
        state._read_process(job)  # Consume only the completed in-memory process.
        return state.snapshot()

    def test_sports_run_exit_three_is_completed_with_warning_and_explicit_pending_outcome(self):
        snapshot = self.finalized()
        self.assertEqual(snapshot["job"]["status"], "completed")
        self.assertEqual(snapshot["job"]["outcome"], "finish_pending")
        self.assertEqual(snapshot["job"]["exit_code"], 3)
        self.assertEqual(snapshot["logs"][-1]["level"], "warning")
        self.assertIn("记录已结束，提交/保存待核对", snapshot["logs"][-1]["text"])
        self.assertFalse(any(row["level"] == "error" for row in snapshot["logs"]))

    def test_other_actions_apps_and_true_runtime_errors_remain_failed(self):
        for action, app, code in (("check", "sports-world", 3), ("read-state", "sports-world", 3),
                                  ("offline", "sports-world", 3), ("run", "lepao", 3),
                                  ("run", "sports-world", 1)):
            with self.subTest(action=action, app=app, code=code):
                snapshot = self.finalized(action=action, app=app, code=code)
                self.assertEqual(snapshot["job"]["status"], "failed")
                self.assertIsNone(snapshot["job"]["outcome"])
                self.assertEqual(snapshot["logs"][-1]["level"], "error")

    def test_cancel_wins_over_exit_three_and_regular_completion_keeps_null_outcome(self):
        stopped = self.finalized(stopped=True)
        self.assertEqual(stopped["job"]["status"], "stopped")
        self.assertIsNone(stopped["job"]["outcome"])
        complete = self.finalized(code=0)
        self.assertEqual(complete["job"]["status"], "completed")
        self.assertIsNone(complete["job"]["outcome"])
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(ConsoleState(directory).snapshot()["job"]["outcome"])


class FinishPendingCliTests(unittest.TestCase):
    def main_with_error(self, error, expected):
        stdout, stderr = io.StringIO(), io.StringIO()
        lock = Mock()
        with patch.object(campus_run.sys, "argv", [
                "campus_run.py", "--app", "sports-world", "--route", "offline-fixture.json", "--skip-check"]), \
                patch.dict(campus_run.os.environ, {"MUMU_VM_INDEX": "0"}), \
                patch.object(campus_run.PreparedRoute, "load", return_value=object()), \
                patch("campus_road_planner.plan_road_route", return_value=object()), \
                patch.object(campus_run, "_acquire_run_lock", return_value=lock), \
                patch.object(campus_run, "discover_mumu", return_value={"manager": None, "adb": None}), \
                patch.object(campus_run.os.path, "exists", return_value=False), \
                patch.object(campus_run, "MuMuLocationClient"), \
                patch.object(campus_run, "CampusRunner") as runner, \
                patch("sys.stdout", stdout), patch("sys.stderr", stderr), self.assertRaises(expected) as caught:
            runner.return_value.run.side_effect = error
            campus_run.main()
        lock.close.assert_called_once_with()
        return caught.exception, stdout.getvalue(), stderr.getvalue()

    def test_cli_pending_is_short_exit_three_without_traceback_and_closes_lock(self):
        error, stdout, stderr = self.main_with_error(FinishPendingError("请在 App 核对保存结果"), SystemExit)
        self.assertEqual(error.code, 3)
        self.assertIn("[结束待核对] 请在 App 核对保存结果", stdout)
        self.assertNotIn("Traceback", stdout + stderr)

    def test_cli_real_error_is_not_reclassified_as_ended_or_pending(self):
        error, stdout, _ = self.main_with_error(RuntimeError("actual control failure"), RuntimeError)
        self.assertEqual(str(error), "actual control failure")
        self.assertNotIn("[结束待核对]", stdout)

    def test_runner_cleanup_finally_still_runs_before_finish_pending_propagates(self):
        runner = campus_run.CampusRunner.__new__(campus_run.CampusRunner)
        runner._run_recording = Mock(side_effect=FinishPendingError("pending"))
        runner._stop_outputs = Mock()
        with self.assertRaises(FinishPendingError):
            runner.run()
        runner._stop_outputs.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
