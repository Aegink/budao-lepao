"""Map calibration must pair GPS with an acknowledged, stable App map frame."""
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_profiles import SPORTS_WORLD
from lepao.geo import haversine, meters_per_degree, offset_meters
from sports_world import UIElement
from sports_world_prepare import HomeMapPreparer
from sports_world_route import PreparedRoute, calibrate_route
from sports_world_vision import MapMarker


ORIGIN = (0.1, 0.1)
HOME = SPORTS_WORLD.package + "/.mvi.home.HomeActivity"
RUN = SPORTS_WORLD.package + "/.mvi.run.RunRandomActivity"
# Fixed world positions, independent of the location marker and camera updates.
PINS = ((45, 20), (30, -55), (10, 60), (-50, -30), (-55, 45))


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.after_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 120:
            raise AssertionError("map synchronization exceeded the virtual time limit")
        if self.after_sleep is not None:
            self.after_sleep()


class MapModel:
    """System GPS applies immediately; the App can keep rendering older fixes.

    Screenshots contain a snapshot, so a slow detector cannot retroactively
    change the position represented by their pixels. Pins are projected from
    fixed world coordinates; only the location arrow follows the App's fix.
    """
    def __init__(self, *, delays=None, frozen=False, pixels_per_meter=2.0,
                 return_residual=(0, 0)):
        self.clock = FakeClock()
        self.position = self.displayed = ORIGIN
        self.delays = delays or {}
        self.frozen = frozen
        self.pixels_per_meter = pixels_per_meter
        self.return_residual = return_residual
        self.writes = []
        self.frames = []
        self.stage_frames = Counter()
        self.events = []
        self.display_override = None
        self.filter_markers = None
        self.after_detect = None
        self.cancelled = False
        self.activity = HOME
        self.log = Mock()
        self.client = Mock()
        self.client.gps_status.side_effect = self.gps_status
        self.client.set_wgs84.side_effect = self.set_wgs84
        self.reader = Mock()
        self.reader.top_activity.side_effect = lambda: self.activity
        self.reader.ui_nodes.return_value = [
            UIElement("学校要求", SPORTS_WORLD.package + ":id/tvTarget"),
            UIElement("", SPORTS_WORLD.package + ":id/img_start_btn"),
        ]
        self.reader.shot.side_effect = self.shot
        self.vision = Mock()
        self.vision.detect.side_effect = self.detect
        self.preparer = HomeMapPreparer(
            self.client, self.reader, self.vision, log=self.log,
            sleep=self.clock.sleep, clock=self.clock,
            stop_requested=lambda: self.cancelled)

    def gps_status(self):
        self.events.append("gps")
        return {"location": self.position}

    def set_wgs84(self, latitude, longitude):
        target = (latitude, longitude)
        self.writes.append((target, self.clock()))
        self.position = (offset_meters(*target, *self.return_residual)
                         if len(self.writes) == 3 else target)

    def shot(self):
        self.events.append("shot")
        stage = len(self.writes)
        self.stage_frames[stage] += 1
        index = self.stage_frames[stage]
        if self.display_override is not None:
            self.displayed = self.display_override(stage, index)
        elif not (self.frozen and stage) and index > self.delays.get(stage, 0):
            self.displayed = self.position
        image = SimpleNamespace(size=(1080, 1920), stage=stage, index=index,
                                displayed=self.displayed, gps=self.position,
                                captured_at=self.clock())
        self.frames.append(image)
        return image

    def project(self, north, east):
        return (540 + east * self.pixels_per_meter,
                960 - north * self.pixels_per_meter)

    def detect(self, image):
        self.events.append("detect")
        markers = []
        for index, (north, east) in enumerate(PINS):
            x, y = self.project(north, east)
            markers.append(MapMarker("mandatory" if index == 0 else "ordinary",
                                     False, (x - 20, y - 56, x + 20, y), .999))
        mlat, mlon = meters_per_degree(ORIGIN[0])
        north = (image.displayed[0] - ORIGIN[0]) * mlat
        east = (image.displayed[1] - ORIGIN[1]) * mlon
        x, y = self.project(north, east)
        markers.append(MapMarker("location", False, (x - 20, y - 20, x + 20, y + 20), .999))
        if self.filter_markers is not None:
            markers = self.filter_markers(image, markers)
        if self.after_detect is not None:
            self.after_detect(image)
        return markers


class PreparationFrameTests(unittest.TestCase):
    def assert_position(self, actual, expected, *, tolerance=.001):
        self.assertLess(haversine(*actual, *expected), tolerance)

    def assert_route_geometry(self, route, model):
        self.assert_position(route.origin, ORIGIN)
        expected = [offset_meters(*ORIGIN, *point) for point in PINS]
        for point in route.points:
            nearest = min(haversine(point.latitude, point.longitude, *target)
                          for target in expected)
            self.assertLess(nearest, .001)
        mandatory = next(point for point in route.points if point.mandatory)
        self.assert_position((mandatory.latitude, mandatory.longitude), expected[0])
        scale = model.pixels_per_meter
        for actual, target in zip(route.pixel_jacobian, ((0, -scale), (scale, 0))):
            for component, wanted in zip(actual, target):
                self.assertAlmostEqual(component, wanted, places=6)

    def test_reported_missing_location_and_offscreen_pins_fail_before_first_gps_write(self):
        model = MapModel()
        model.filter_markers = lambda _image, markers: markers[:3]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "route.json"
            output.write_text("previous calibration", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "普通点 2/4，定位箭头 0/1"):
                model.preparer.prepare(output)
            self.assertEqual(output.read_text(encoding="utf-8"), "previous calibration")
        model.client.set_wgs84.assert_not_called()
        self.assertEqual(model.vision.detect.call_count, 3)
        self.assertTrue(any("模拟器 GPS" in call.args[0] for call in model.log.call_args_list))

    def test_ambiguous_frame_cannot_trigger_a_probe(self):
        model = MapModel()
        model.filter_markers = lambda _image, markers: markers + [markers[0]]
        with self.assertRaisesRegex(RuntimeError, "必经点 2/1"):
            model.preparer.prepare()
        model.client.set_wgs84.assert_not_called()
        self.assertEqual(model.vision.detect.call_count, 3)

    def test_transient_redraw_is_retried_without_moving(self):
        model = MapModel()
        model.filter_markers = lambda image, markers: [] if image.index == 1 else markers
        sample = model.preparer._capture()
        self.assertEqual(len(sample.markers), 6)
        self.assertEqual(model.vision.detect.call_count, 2)
        model.client.set_wgs84.assert_not_called()

    def test_capture_reads_gps_after_screenshot_before_slow_vision(self):
        model = MapModel()

        def detector_finishes_later(_image):
            model.clock.sleep(4)
            model.position = offset_meters(*ORIGIN, 2.5, 0)

        model.after_detect = detector_finishes_later
        sample = model.preparer._capture()
        self.assertEqual(model.events[:4], ["gps", "shot", "gps", "detect"])
        self.assertEqual(sample.position, ORIGIN)
        self.assertNotEqual(model.position, sample.position)

    def test_initial_complete_map_waits_at_least_one_update_interval(self):
        model = MapModel()
        sample = model.preparer._wait_for_map("起始地图")
        self.assertGreaterEqual(model.clock(), 5)
        self.assertGreaterEqual(len(model.frames), 2)
        self.assertEqual(sample.position, ORIGIN)
        model.client.set_wgs84.assert_not_called()

    def test_slow_vision_cannot_make_an_early_initial_screenshot_fresh(self):
        model = MapModel()
        model.after_detect = lambda _image: model.clock.sleep(4)
        model.preparer._wait_for_map("起始地图")
        # After two detections the host clock exceeds 8 seconds, but their
        # screenshots were taken at t=0 and t=4.5: neither is old enough.
        self.assertGreaterEqual(len(model.frames), 3)
        self.assertGreaterEqual(model.frames[-1].captured_at, 5)
        model.client.set_wgs84.assert_not_called()

    def test_initial_unstable_arrow_never_permits_a_gps_probe(self):
        model = MapModel()
        model.display_override = lambda _stage, index: offset_meters(
            *ORIGIN, 1 if index % 2 else -1, 0)
        with self.assertRaisesRegex(RuntimeError, "起始地图.*超时"):
            model.preparer.prepare()
        model.client.set_wgs84.assert_not_called()
        self.assertLessEqual(len(model.frames), 32)

    def test_missing_probe_frame_restores_original_gps_and_preserves_route(self):
        model = MapModel()
        model.filter_markers = lambda image, markers: markers[:-1] if image.stage else markers
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "route.json"
            output.write_text("old route", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "向北探测无法校准"):
                model.preparer.prepare(output)
            self.assertEqual(output.read_text(encoding="utf-8"), "old route")
        self.assertEqual(model.position, ORIGIN)
        self.assertEqual(len(model.writes), 2)
        self.assertEqual(model.writes[-1][0], ORIGIN)
        self.assertEqual(model.stage_frames[1], 3)

    def test_complete_but_stale_probe_times_out_restores_gps_and_preserves_route(self):
        model = MapModel(frozen=True)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "route.json"
            output.write_text("old route", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "向北探测.*超时.*未更新"):
                model.preparer.prepare(output)
            self.assertEqual(output.read_text(encoding="utf-8"), "old route")
        self.assertEqual(model.position, ORIGIN)
        self.assertEqual(len(model.writes), 2)
        self.assertEqual(model.writes[-1][0], ORIGIN)
        probe_frames = [image for image in model.frames if image.stage == 1]
        self.assertGreater(len(probe_frames), 2)
        self.assertLessEqual(len(probe_frames), 32)
        self.assertTrue(all(image.displayed == ORIGIN for image in probe_frames))
        self.assertTrue(all(image.gps != image.displayed for image in probe_frames))
        self.assertLessEqual(model.clock(), 36)

    def test_delayed_probe_requires_changed_frame_then_consecutive_stability(self):
        model = MapModel(delays={1: 4})
        base = model.preparer._wait_for_map("起始地图")
        north = offset_meters(*ORIGIN, 20, 0)
        model.preparer._move(north)
        sample = model.preparer._wait_for_map("向北探测", previous=base)
        probe_frames = [image for image in model.frames if image.stage == 1]
        self.assertEqual([image.displayed for image in probe_frames[:4]], [ORIGIN] * 4)
        self.assertGreaterEqual(len(probe_frames), 6)
        self.assertTrue(all(image.displayed == north for image in probe_frames[-2:]))
        self.assertEqual(sample.position, north)
        self.assertEqual(sample.markers, model.detect(probe_frames[-1]))

    def test_visual_stability_does_not_hide_gps_change_between_frames(self):
        model = MapModel()
        base = model.preparer._wait_for_map("起始地图")
        north = offset_meters(*ORIGIN, 20, 0)
        model.preparer._move(north)
        adjusted = offset_meters(*north, 2.5, 0)
        model.display_override = lambda _stage, _index: north

        def shift_system_fix_after_first_probe_frame(image):
            if image.stage == 1 and image.index == 1:
                model.position = adjusted

        model.after_detect = shift_system_fix_after_first_probe_frame
        sample = model.preparer._wait_for_map("向北探测", previous=base)
        probe_frames = [image for image in model.frames if image.stage == 1]
        self.assertGreaterEqual(len(probe_frames), 3)
        self.assertEqual(probe_frames[0].gps, north)
        self.assertEqual(probe_frames[-2].gps, adjusted)
        self.assertEqual(probe_frames[-1].gps, adjusted)
        self.assertEqual(sample.position, adjusted)

    def test_delayed_north_west_and_return_frames_produce_correct_world_route(self):
        model = MapModel(delays={1: 3, 2: 4, 3: 5})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "route.json"
            with patch("sports_world_prepare.calibrate_route", wraps=calibrate_route) as calibrate:
                route = model.preparer.prepare(output)
            self.assertEqual(PreparedRoute.load(output), route)
        self.assert_route_geometry(route, model)
        samples = calibrate.call_args.args[0]
        self.assertEqual(len(samples), 4)
        self.assertEqual(len(model.writes), 3)
        self.assertGreaterEqual(model.writes[0][1], 5)
        self.assertEqual(model.position, ORIGIN)
        previous = ORIGIN
        for stage, delay in model.delays.items():
            frames = [image for image in model.frames if image.stage == stage]
            actual = model.writes[stage - 1][0]
            self.assertEqual([image.displayed for image in frames[:delay]], [previous] * delay)
            self.assertGreaterEqual(len(frames), delay + 2)
            self.assertTrue(all(image.displayed == actual for image in frames[-2:]))
            self.assertEqual(samples[stage].position, actual)
            self.assertEqual(samples[stage].markers, model.detect(frames[-1]))
            previous = actual

    def test_return_rejects_old_west_and_changed_but_wrong_location_before_closure(self):
        model = MapModel()
        west = offset_meters(*ORIGIN, 0, -20)
        wrong = offset_meters(*ORIGIN, 10, 0)

        def displayed(stage, index):
            if stage == 3:
                return west if index <= 3 else wrong if index <= 7 else ORIGIN
            return model.position

        model.display_override = displayed
        route = model.preparer.prepare()
        self.assert_route_geometry(route, model)
        frames = [image for image in model.frames if image.stage == 3]
        self.assertEqual([image.displayed for image in frames[:3]], [west] * 3)
        self.assertEqual([image.displayed for image in frames[3:7]], [wrong] * 4)
        self.assertGreaterEqual(len(frames), 9)
        self.assertEqual([image.displayed for image in frames[-2:]], [ORIGIN, ORIGIN])
        self.assertTrue(all(image.gps == ORIGIN for image in frames))

    def test_return_that_never_closes_cannot_overwrite_route(self):
        model = MapModel()
        model.display_override = lambda stage, _index: (
            offset_meters(*ORIGIN, 10, 0) if stage == 3 else model.position)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "route.json"
            output.write_text("old route", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "返回起点的地图.*超时.*偏移"):
                model.preparer.prepare(output)
            self.assertEqual(output.read_text(encoding="utf-8"), "old route")
        self.assertEqual(model.position, ORIGIN)
        self.assertEqual(len(model.writes), 3)

    def test_return_closure_compensates_real_gps_residual_in_pixels(self):
        # A 2.5 m actual GPS residual is 12.5 px at this map scale. The App
        # correctly draws that fix; raw pixel closure alone would reject it.
        model = MapModel(pixels_per_meter=5, return_residual=(2.5, 0))
        route = model.preparer.prepare()
        self.assert_route_geometry(route, model)
        self.assert_position(model.position, offset_meters(*ORIGIN, 2.5, 0))
        self.assertGreater(haversine(*ORIGIN, *model.position), 2)

    def test_cancel_during_delayed_map_wait_restores_gps_despite_stop_flag(self):
        model = MapModel(frozen=True)

        def cancel_wait():
            if len(model.writes) == 1 and model.stage_frames[1]:
                model.cancelled = True

        model.clock.after_sleep = cancel_wait
        with self.assertRaises(KeyboardInterrupt):
            model.preparer.prepare()
        self.assertTrue(model.cancelled)
        self.assertEqual(model.position, ORIGIN)
        self.assertEqual(len(model.writes), 2)
        self.assertFalse(model.preparer._restoring)

    def test_cancel_and_new_record_during_map_wait_never_restore_into_run(self):
        model = MapModel(frozen=True)

        def start_record_and_cancel():
            if len(model.writes) == 1 and model.stage_frames[1]:
                model.cancelled = True
                model.activity = RUN

        model.clock.after_sleep = start_record_and_cancel
        with self.assertRaises(KeyboardInterrupt):
            model.preparer.prepare()
        self.assertEqual(len(model.writes), 1)
        self.assertNotEqual(model.position, ORIGIN)
        self.assertFalse(model.preparer._restoring)

    def test_started_record_during_missing_frame_retry_does_not_restore_gps(self):
        model = MapModel()
        model.filter_markers = lambda image, markers: [] if image.stage else markers

        def start_record():
            if len(model.writes) == 1 and model.stage_frames[1]:
                model.activity = RUN

        model.clock.after_sleep = start_record
        with self.assertRaisesRegex(RuntimeError, "准备页"):
            model.preparer.prepare()
        self.assertEqual(len(model.writes), 1)
        self.assertNotEqual(model.position, ORIGIN)


if __name__ == "__main__":
    unittest.main()
