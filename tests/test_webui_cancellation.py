"""Cooperative stop requests without subprocesses, devices, or sensor threads."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import campus_run
import sports_world
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import meters_per_degree, offset_meters
from sports_world import SportsWorldController, UIElement
from sports_world_prepare import HomeMapPreparer
from sports_world_route import PreparedRoute, RoutePoint
from sports_world_vision import MapMarker


ORIGIN = (31.6, 120.5)
HOME = SPORTS_WORLD.package + "/.mvi.home.HomeActivity"
RUN = SPORTS_WORLD.package + "/.mvi.run.RunRandomActivity"


class VirtualClock:
    def __init__(self, on_sleep=None):
        self.now = 1000.0
        self.on_sleep = on_sleep

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()
        if self.now > 1100:
            raise AssertionError("cancellation test did not stop within virtual time limit")


class FakeClient:
    def __init__(self):
        self.position = ORIGIN
        self.writes = []
        self.gps_reads = 0
        self.commands = []
        self.on_write = None

    def gps_status(self):
        self.gps_reads += 1
        return {"location": self.position, "enabled": True}

    def set_wgs84(self, latitude, longitude):
        self.position = (latitude, longitude)
        self.writes.append(self.position)
        if self.on_write:
            self.on_write()

    def adb_shell(self, *args):
        self.commands.append(args)
        if args == ("dumpsys", "activity", "activities"):
            return "topResumedActivity: ActivityRecord{abc u0 " + RUN + " t1}"
        raise AssertionError("unexpected device command in offline test: %r" % (args,))


def prepared_route():
    offsets = ((100, 0), (150, 100), (-150, 100), (50, -150), (-100, -100))
    points = tuple(RoutePoint("point-%d" % index, *offset_meters(*ORIGIN, *offset), index == 0)
                   for index, offset in enumerate(offsets))
    return PreparedRoute(ORIGIN, points, (1080, 1920), ((0.0, -1.0), (1.0, 0.0)))


class RunnerCancellationTests(unittest.TestCase):
    def make_runner(self, clock, flag, *, watcher=False):
        client = FakeClient()
        reader = Mock()
        reader.read_state.side_effect = lambda: RunState(elapsed_s=1, control="暂停")
        reader.recording_status.return_value = "running"
        feeder = Mock()
        latest = RunState(elapsed_s=1, cp_name="point-0", cp_dist_m=100,
                          mandatory_punched=0, mandatory_total=1, control="暂停")
        observation = SimpleNamespace(start=Mock(), stop=Mock(), fatal=None,
                                      latest=latest, stamp=clock.monotonic(),
                                      wait_fresh=Mock(return_value=latest))
        with patch.object(campus_run, "time", clock), \
                patch.object(campus_run, "SportsWorldReader", return_value=reader), \
                patch.object(campus_run, "SportsWorldController"), \
                patch.object(campus_run, "StepFeeder", return_value=feeder), \
                patch.object(campus_run, "StateWatcher", return_value=observation):
            runner = campus_run.CampusRunner(
                client, 6, 2.05, 3, watcher=watcher, route=prepared_route(),
                app="sports-world", stop_requested=lambda: flag["stop"], legacy_simulation=True, sensor_mode="shake",
                auto_start=False, auto_finish=False, log=lambda _: None)
        client.commands.clear()
        client.gps_reads = 0
        reader.reset_mock()
        return runner, client, reader, feeder, observation

    def test_state_honours_stop_before_any_reader_or_device_read(self):
        flag = {"stop": False}
        runner, client, reader, _, _ = self.make_runner(VirtualClock(), flag)
        flag["stop"] = True
        with self.assertRaises(KeyboardInterrupt):
            runner._check_cancel()
        with self.assertRaises(KeyboardInterrupt):
            runner.state()
        self.assertEqual(reader.mock_calls, [])
        self.assertEqual(client.gps_reads, 0)
        self.assertEqual(client.commands, [])
        self.assertEqual(client.writes, [])

    def test_move_for_stops_after_request_without_a_second_gps_write(self):
        flag = {"stop": False}
        clock = VirtualClock()
        runner, client, _, _, _ = self.make_runner(clock, flag)
        client.on_write = lambda: flag.update(stop=True)
        with patch.object(campus_run, "time", clock), self.assertRaises(KeyboardInterrupt):
            runner.move_for(10)
        self.assertEqual(len(client.writes), 1)

    def test_stop_arriving_during_state_read_prevents_following_gps_write(self):
        flag = {"stop": False}
        clock = VirtualClock()
        runner, client, reader, _, _ = self.make_runner(clock, flag)

        def delayed_state_read():
            flag["stop"] = True
            return RunState(elapsed_s=1, control="暂停")

        reader.read_state.side_effect = delayed_state_read
        with patch.object(campus_run, "time", clock), self.assertRaises(KeyboardInterrupt):
            runner._apply(0.2)
        self.assertEqual(client.writes, [])

    def test_cancel_active_route_run_stops_feeder_and_watcher_exactly_once(self):
        flag = {"stop": False}
        clock = VirtualClock()
        runner, client, _, feeder, watcher = self.make_runner(clock, flag, watcher=True)
        # A passive fake observer keeps publishing fresh frames as time passes.
        # This preserves the production fresh_state/run/finally control flow.
        clock.on_sleep = lambda: setattr(watcher, "stamp", clock.monotonic())
        client.on_write = lambda: flag.update(stop=True)
        with patch.object(campus_run, "time", clock), self.assertRaises(KeyboardInterrupt):
            runner.run()
        feeder.start.assert_called_once_with()
        feeder.stop.assert_called_once_with()
        watcher.start.assert_called_once_with()
        watcher.stop.assert_called_once_with()
        self.assertEqual(len(client.writes), 1)
        # The CLI can call cleanup again after catching the interruption.
        runner._stop_outputs()
        feeder.stop.assert_called_once_with()
        watcher.stop.assert_called_once_with()

    def test_cancel_while_waiting_for_recording_cleans_up_started_watcher(self):
        flag = {"stop": False}
        clock = VirtualClock(on_sleep=lambda: flag.update(stop=True))
        runner, client, _, feeder, watcher = self.make_runner(clock, flag, watcher=True)
        watcher.latest = None
        with patch.object(campus_run, "time", clock), self.assertRaises(KeyboardInterrupt):
            runner.run()
        watcher.start.assert_called_once_with()
        watcher.stop.assert_called_once_with()
        feeder.start.assert_not_called()
        feeder.stop.assert_called_once_with()
        self.assertEqual(client.writes, [])


class CalibrationCancellationTests(unittest.TestCase):
    def fixture(self, *, cancel_after_write=None, start_recording=False, initially_cancelled=False):
        flag = {"stop": initially_cancelled, "recording": False}
        client = FakeClient()
        reader = Mock()
        reader.top_activity.side_effect = lambda: RUN if flag["recording"] else HOME
        reader.ui_nodes.return_value = [
            UIElement("学校要求", SPORTS_WORLD.package + ":id/tvTarget"),
            UIElement("", SPORTS_WORLD.package + ":id/img_start_btn"),
        ]
        reader.shot.return_value = SimpleNamespace(size=(1080, 1920))
        vision = Mock()
        # A complete initial frame must pass validation before any probe.
        # Cancellation is still tested with the real preparation flow.
        def visible_map(_image):
            mlat, mlon = meters_per_degree(ORIGIN[0])
            north = (client.position[0] - ORIGIN[0]) * mlat
            east = (client.position[1] - ORIGIN[1]) * mlon
            markers = []
            for index, kind in enumerate(("mandatory", "ordinary", "ordinary", "ordinary", "ordinary", "location")):
                sx, sy = (-2 * east, 2 * north) if kind != "location" else (0, 0)
                markers.append(MapMarker(kind, False, (100 + 100 * index + sx, 400 + sy,
                                                      150 + 100 * index + sx, 450 + sy), .999))
            return markers

        vision.detect.side_effect = visible_map
        now = [0.0]

        def sleep(_seconds):
            now[0] += _seconds
            if len(client.writes) == cancel_after_write:
                flag["stop"] = True
                flag["recording"] = start_recording

        preparer = HomeMapPreparer(client, reader, vision, sleep=sleep,
                                   stop_requested=lambda: flag["stop"], log=lambda _: None,
                                   clock=lambda: now[0])
        return preparer, client, reader, vision, flag

    def test_cancel_before_calibration_has_no_reads_or_gps_changes(self):
        preparer, client, reader, vision, _ = self.fixture(initially_cancelled=True)
        with self.assertRaises(KeyboardInterrupt):
            preparer.prepare()
        self.assertEqual(client.writes, [])
        self.assertEqual(client.gps_reads, 0)
        reader.top_activity.assert_not_called()
        vision.detect.assert_not_called()

    def test_cancel_during_either_probe_restores_origin_despite_persistent_stop(self):
        for probe in (1, 2):
            with self.subTest(probe=probe):
                preparer, client, _, _, flag = self.fixture(cancel_after_write=probe)
                with self.assertRaises(KeyboardInterrupt):
                    preparer.prepare()
                self.assertTrue(flag["stop"])
                self.assertEqual(client.position, ORIGIN)
                self.assertEqual(client.writes[-1], ORIGIN)
                self.assertEqual(len(client.writes), probe + 1)
                self.assertTrue(all(value != ORIGIN for value in client.writes[:-1]))
                self.assertFalse(preparer._restoring)
                self.assertEqual(client.commands, [])

    def test_cancel_and_new_record_never_restore_gps_into_run_activity(self):
        preparer, client, _, _, flag = self.fixture(cancel_after_write=1, start_recording=True)
        with self.assertRaises(KeyboardInterrupt):
            preparer.prepare()
        self.assertTrue(flag["recording"])
        self.assertEqual(len(client.writes), 1)
        self.assertNotEqual(client.position, ORIGIN)
        self.assertFalse(preparer._restoring)
        self.assertEqual(client.commands, [])


class ControllerCancellationTests(unittest.TestCase):
    def fixture(self, flag):
        client = Mock()
        reader = Mock()
        reader.top_activity.return_value = RUN
        reader.recording_status.return_value = "running"
        reader.read_state.return_value = None
        controller = SportsWorldController(client, reader, stop_requested=lambda: flag["stop"])
        return controller, client, reader

    def test_stop_prevents_previously_matched_tap_or_hold(self):
        for hold in (False, True):
            with self.subTest(hold=hold):
                flag = {"stop": True}
                controller, client, reader = self.fixture(flag)
                control = UIElement("暂停", SPORTS_WORLD.package + ":id/run_pause", (20, 30, 100, 110))
                with self.assertRaises(KeyboardInterrupt):
                    controller._act(control, RUN, hold=hold)
                client.adb_shell.assert_not_called()
                reader._bounded_shell.assert_not_called()
                reader.top_activity.assert_not_called()

    def test_stop_during_pending_activity_check_prevents_following_input(self):
        flag = {"stop": False}
        controller, client, reader = self.fixture(flag)

        def delayed_activity_read():
            flag["stop"] = True
            return RUN

        reader.top_activity.side_effect = delayed_activity_read
        control = UIElement("暂停", SPORTS_WORLD.package + ":id/run_pause", (20, 30, 100, 110))
        with self.assertRaises(KeyboardInterrupt):
            controller._act(control, RUN)
        client.adb_shell.assert_not_called()
        reader._bounded_shell.assert_not_called()

    def test_start_wait_loop_checks_stop_before_repeating_reader_calls(self):
        flag = {"stop": False}
        controller, client, reader = self.fixture(flag)
        reader.recording_status.return_value = "unknown"
        clock = VirtualClock(on_sleep=lambda: flag.update(stop=True))
        with patch.object(sports_world, "time", clock), self.assertRaises(KeyboardInterrupt):
            controller._wait_running()
        reader.read_state.assert_not_called()
        self.assertEqual(reader.recording_status.call_count, 1)
        client.adb_shell.assert_not_called()

    def test_pause_confirmation_loop_honours_stop_without_finishing_record(self):
        flag = {"stop": False}
        controller, client, reader = self.fixture(flag)
        clock = VirtualClock(on_sleep=lambda: flag.update(stop=True))
        with patch.object(sports_world, "time", clock), self.assertRaises(KeyboardInterrupt):
            controller._wait_paused_native(clock.monotonic() + 20)
        self.assertEqual(reader.recording_status.call_count, 1)
        client.adb_shell.assert_not_called()
        reader._bounded_shell.assert_not_called()


if __name__ == "__main__":
    unittest.main()
