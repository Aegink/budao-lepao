"""Offline checks for app selection and conservative Sports World handoff."""
import unittest
from unittest.mock import Mock, patch

import campus_run
from app_profiles import LEPAO, SPORTS_WORLD
from campus_state import RunState


class PreflightClient:
    def __init__(self, versions=None):
        self.versions = versions or {}
        self.calls = []

    def adb_shell(self, *args):
        self.calls.append(args)
        if args[:2] == ("dumpsys", "package"):
            version = self.versions.get(args[2])
            if version is None:
                return "Unable to find package: " + args[2]
            return f"versionName={version[0]}\nversionCode={version[1]} minSdk=26"
        return {
            ("getprop", "ro.build.version.release"): "15",
            ("getprop", "ro.build.version.sdk"): "35",
            ("getprop", "ro.product.cpu.abilist"): "arm64-v8a,x86_64",
            ("getprop", "ro.product.brand"): "samsung",
            ("getprop", "ro.product.model"): "SM-S9080",
            ("getprop", "ro.hardware"): "qcom",
            ("getprop", "ro.build.fingerprint"): "samsung/device/production:15/release-keys",
            ("getprop", "ro.kernel.qemu"): "0",
            ("getprop", "ro.debuggable"): "0",
            ("settings", "get", "secure", "android_id"): "offline-test-id",
            ("settings", "get", "secure", "mock_location"): "0",
            ("dumpsys", "sensorservice"): "Accelerometer sensor",
        }.get(args, "")

    def location_enabled(self):
        return True


class PreflightSelectionTests(unittest.TestCase):
    def test_sports_world_checks_its_own_package_and_version(self):
        client = PreflightClient({SPORTS_WORLD.package: ("7.4.01", 409)})
        messages = []
        result = campus_run.run_preflight_check(
            client, vm_index=1, log=messages.append, app="sports-world"
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["info"]["package"], SPORTS_WORLD.package)
        self.assertEqual(result["info"]["app_version_code"], 409)
        self.assertEqual(result["info"]["vm_index"], 1)
        self.assertIn(("dumpsys", "package", SPORTS_WORLD.package), client.calls)
        self.assertNotIn(("dumpsys", "package", LEPAO.package), client.calls)
        text = "\n".join(messages)
        for lepao_only_advice in ("ART ABI", "4.3.3", "v4.3.1", "Android 12", "KwProtectSDK"):
            self.assertNotIn(lepao_only_advice, text)

    def test_missing_sports_world_cannot_pass_using_installed_lepao(self):
        client = PreflightClient({LEPAO.package: ("4.3.1", 231)})
        result = campus_run.run_preflight_check(client, log=lambda _: None, app="sports-world")
        self.assertFalse(result["ok"])
        self.assertIn(SPORTS_WORLD.package, " ".join(result["errors"]))
        self.assertNotIn(("dumpsys", "package", LEPAO.package), client.calls)

    def test_other_sports_world_version_requests_reader_validation(self):
        client = PreflightClient({SPORTS_WORLD.package: ("7.4.02", 410)})
        result = campus_run.run_preflight_check(client, log=lambda _: None, app="sports-world")
        self.assertTrue(result["ok"])
        self.assertTrue(any("--read-state" in warning for warning in result["warnings"]))
        self.assertFalse(any("4.3.3" in warning for warning in result["warnings"]))

    def test_default_still_checks_lepao_and_keeps_its_specific_warnings(self):
        client = PreflightClient({LEPAO.package: ("4.3.3", 233)})
        result = campus_run.run_preflight_check(client, log=lambda _: None)
        self.assertTrue(result["ok"])
        self.assertEqual(result["info"]["app"], "lepao")
        self.assertIn(("dumpsys", "package", LEPAO.package), client.calls)
        self.assertNotIn(("dumpsys", "package", SPORTS_WORLD.package), client.calls)
        self.assertTrue(any("4.3.3" in warning for warning in result["warnings"]))
        self.assertTrue(any("Android 12" in warning for warning in result["warnings"]))


class StateWatcherTests(unittest.TestCase):
    def run_two_samples(self, invalidate):
        sample = RunState(distance_m=120, elapsed_s=50, control="暂停")
        samples = iter((sample, None))
        watcher = None

        def read_sample():
            value = next(samples)
            if value is None:
                watcher.stop()
            return value

        watcher = campus_run.StateWatcher(read_sample, interval=0, invalidate_on_miss=invalidate)
        with patch.object(campus_run.time, "monotonic", side_effect=(100.0, 101.0)):
            # Execute synchronously: no real thread, clock wait, or emulator.
            watcher.run()
        return watcher, sample

    def test_sports_world_miss_invalidates_previous_running_sample(self):
        watcher, _ = self.run_two_samples(invalidate=True)
        self.assertIsNone(watcher.latest)
        self.assertEqual(watcher.stamp, 100.0)

    def test_default_preserves_previous_sample_behavior(self):
        watcher, sample = self.run_two_samples(invalidate=False)
        self.assertIs(watcher.latest, sample)


class SportsWorldRunnerTests(unittest.TestCase):
    def setUp(self):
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
        self.client.gps_status.return_value = {"location": (40.01, 116.32)}
        self.client.adb_shell.return_value = (
            "topResumedActivity: ActivityRecord{a u0 "
            f"{SPORTS_WORLD.package}/.mvi.home.HomeActivity t1}}"
        )

    def make_runner(self, *, cp_needed=3, **kwargs):
        options = dict(app="sports-world", watcher=False, log=lambda _: None, legacy_simulation=True,
                       sensor_mode="shake")
        options.update(kwargs)
        return campus_run.CampusRunner(self.client, 6.0, 2.05, cp_needed, **options)

    def test_constructor_uses_current_fix_without_relocating_to_lepao_example(self):
        runner = self.make_runner()
        self.assertEqual((runner.lat, runner.lon), (40.01, 116.32))
        self.assertEqual(runner.default_start, (40.01, 116.32))
        self.client.set_wgs84.assert_not_called()

    def test_missing_fix_requires_explicit_location_instead_of_example(self):
        self.client.gps_status.return_value = {"location": None}
        with self.assertRaises(RuntimeError):
            self.make_runner()
        self.client.set_wgs84.assert_not_called()
        runner = self.make_runner(start_lat=39.9, start_lon=116.4)
        self.assertEqual(runner.default_start, (39.9, 116.4))
        self.client.set_wgs84.assert_not_called()

    def test_unknown_or_paused_screen_stops_movement_and_step_injection(self):
        runner = self.make_runner()
        for state in (None, RunState(distance_m=120, elapsed_s=50, control="继续跑步")):
            with self.subTest(state=state):
                self.reader.read_state.return_value = state
                self.client.set_wgs84.reset_mock()
                self.feeder.reset_mock()
                before = (runner.lat, runner.lon)
                runner._apply(1.0)
                self.assertEqual((runner.lat, runner.lon), before)
                self.client.set_wgs84.assert_not_called()
                self.feeder.pause.assert_called_once_with()
                self.feeder.resume.assert_not_called()

    def test_confirmed_running_state_can_resume_movement(self):
        runner = self.make_runner()
        self.reader.read_state.return_value = RunState(
            distance_m=120, elapsed_s=50, control="暂停", cp_name="图书馆", cp_dist_m=80
        )
        runner._apply(1.0)
        self.feeder.resume.assert_called_once_with()
        self.client.set_wgs84.assert_called_once()
        self.assertGreater(runner.lat, 40.01)

    def test_checkpoint_goal_requires_three_points_including_confirmed_mandatory_point(self):
        runner = self.make_runner()
        self.assertEqual(runner.cp_needed, 3)
        self.assertEqual(runner.mandatory_needed, 1)
        for count, mandatory, expected in (
            (3, None, False),
            (3, 0, False),
            (3, 1, True),
            (2, 1, False),
        ):
            with self.subTest(count=count, mandatory=mandatory):
                state = RunState(punched=count, mandatory_punched=mandatory, mandatory_total=1)
                self.assertEqual(runner._checkpoints_satisfied(state), expected)

    def test_fresh_checkpoint_count_is_eligible_before_runner_count_syncs(self):
        runner = self.make_runner()
        self.assertEqual(runner.punched, 0)
        state = RunState(punched=3, mandatory_punched=1, mandatory_total=1)
        self.assertTrue(runner._checkpoints_satisfied(state))
        # A completed goal no longer needs a next-target distance.
        runner._require_checkpoint_distance(state)

    def test_zero_checkpoint_free_run_defaults_to_no_mandatory_goal(self):
        runner = self.make_runner(cp_needed=0)
        self.assertEqual(runner.mandatory_needed, 0)
        state = RunState(distance_m=120, elapsed_s=50, control="暂停")
        self.assertTrue(runner._checkpoints_satisfied(state))
        runner._require_checkpoint_distance(state)

    def test_unknown_checkpoint_distance_stops_before_movement_or_step_thread_start(self):
        runner = self.make_runner()
        self.reader.read_state.return_value = RunState(
            distance_m=120, elapsed_s=50, control="暂停", cp_name="图书馆"
        )
        before = (runner.lat, runner.lon)
        runner._apply(1.0)
        self.feeder.pause.assert_called_once_with()
        with self.assertRaisesRegex(RuntimeError, "目标距离"):
            runner.run()
        self.assertEqual((runner.lat, runner.lon), before)
        self.client.set_wgs84.assert_not_called()
        self.feeder.start.assert_not_called()
        self.feeder.resume.assert_not_called()
        self.feeder.stop.assert_called_once_with()

    def test_stale_watcher_sample_is_not_reused_to_move(self):
        runner = self.make_runner()
        runner.watcher = Mock(fatal=None, stamp=100.0)
        runner.watcher.latest = RunState(distance_m=120, elapsed_s=50, control="暂停")
        with patch.object(campus_run.time, "monotonic", return_value=109.0):
            runner._apply(1.0)
        self.client.set_wgs84.assert_not_called()
        self.feeder.pause.assert_called_once_with()

    def test_rejects_unknown_app_and_lepao_xml_source_for_sports_world(self):
        with self.assertRaises(ValueError):
            self.make_runner(app="unknown")
        with self.assertRaises(ValueError):
            self.make_runner(source="xml")
        self.client.set_wgs84.assert_not_called()


if __name__ == "__main__":
    unittest.main()
