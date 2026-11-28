import dataclasses
import json
import math
import unittest

import numpy as np

from lepao.geo import haversine, offset_meters
from sports_world_route import (
    MapSample, PreparedRoute, RoutePoint, calibrate_route, return_map_error, sample_relative,
)
from sports_world_vision import MapMarker


ORIGIN = (31.64, 118.89)
TRANSFORM = np.asarray(((0.8, 1.2), (-1.2, 0.8)))
PIN_NE = ((80, -60), (100, 90), (-100, 70), (160, -90), (-80, -150))


def marker(kind, anchor, width=40, height=60):
    x, y = anchor
    top = y - height / 2 if kind == "location" else y - height
    bottom = y + height / 2 if kind == "location" else y
    return MapMarker(kind, False, (x - width / 2, top, x + width / 2, bottom), 0.999)


def samples_for(transform=TRANSFORM):
    samples = []
    for displacement in ((0, 0), (20, 0), (0, 20), (0, 0)):
        # Pan the camera differently each time. Only the relative geometry is
        # meaningful, and north does not point straight up in this test map.
        pan = np.asarray((12 * len(samples), -8 * len(samples)))
        location = np.asarray((800.0, 1000.0)) + pan
        markers = [marker("location", location, width=50, height=50)]
        for i, point in enumerate(PIN_NE):
            pixel = location + transform @ (np.asarray(point) - displacement)
            markers.append(marker("mandatory" if i == 0 else "ordinary", pixel))
        samples.append(MapSample(offset_meters(*ORIGIN, *displacement), markers, (1920, 2560)))
    return samples


def replace_marker(sample, index, **kwargs):
    markers = list(sample.markers)
    markers[index] = dataclasses.replace(markers[index], **kwargs)
    return dataclasses.replace(sample, markers=markers)


def shift_pins(sample, delta):
    markers = []
    for pin in sample.markers:
        if pin.kind == "location":
            markers.append(pin)
            continue
        left, top, right, bottom = pin.bounds
        markers.append(dataclasses.replace(pin, bounds=(left + delta[0], top + delta[1],
                                                        right + delta[0], bottom + delta[1])))
    return dataclasses.replace(sample, markers=markers)


class RouteCalibrationTests(unittest.TestCase):
    def test_sample_relative_uses_pin_tip_and_location_center_without_camera_pan(self):
        samples = samples_for()
        expected = TRANSFORM @ np.asarray(PIN_NE[0])
        relative = sample_relative(samples[0])
        self.assertEqual(relative.shape, (2,))
        np.testing.assert_allclose(relative, expected)
        np.testing.assert_allclose(sample_relative(samples[3]), expected)
        relative[:] = 0
        np.testing.assert_allclose(sample_relative(samples[0]), expected)
        missing_location = dataclasses.replace(samples[0], markers=samples[0].markers[1:])
        with self.assertRaisesRegex(ValueError, "location"):
            sample_relative(missing_location)

    def test_recovers_rotated_scaled_map_without_assuming_north_up(self):
        route = calibrate_route(samples_for())
        np.testing.assert_allclose(route.pixel_jacobian, -TRANSFORM, atol=1e-8)
        self.assertEqual(route.origin, ORIGIN)
        self.assertEqual(route.screen_size, (1920, 2560))
        self.assertEqual(sum(point.mandatory for point in route.points), 1)
        expected_positions = [offset_meters(*ORIGIN, *point) for point in PIN_NE]
        for point in route.points:
            error = min(haversine(point.latitude, point.longitude, *expected) for expected in expected_positions)
            self.assertLess(error, 0.001)

    def test_accounts_for_nonorthogonal_actual_gps_probe_vectors(self):
        samples = samples_for()
        displacement = (7, 22)
        samples[2] = dataclasses.replace(samples[2], position=offset_meters(*ORIGIN, *displacement))
        # Generate matching image geometry for an imperfect eastward probe.
        old_delta = TRANSFORM @ (np.asarray((0, 20)) - displacement)
        markers = [samples[2].markers[0]]
        for pin in samples[2].markers[1:]:
            left, top, right, bottom = pin.bounds
            markers.append(dataclasses.replace(pin, bounds=(left + old_delta[0], top + old_delta[1],
                                                            right + old_delta[0], bottom + old_delta[1])))
        samples[2] = dataclasses.replace(samples[2], markers=markers)
        np.testing.assert_allclose(calibrate_route(samples).pixel_jacobian, -TRANSFORM, atol=1e-8)

    def test_accepts_westward_probe_and_permuted_ordinary_detections(self):
        samples = samples_for()
        original = samples[2]
        shift = TRANSFORM @ np.asarray((0, 40))
        markers = [original.markers[0]]
        for pin in original.markers[1:]:
            left, top, right, bottom = pin.bounds
            markers.append(dataclasses.replace(pin, bounds=(left + shift[0], top + shift[1],
                                                            right + shift[0], bottom + shift[1])))
        samples[2] = dataclasses.replace(original, position=offset_meters(*ORIGIN, 0, -20),
                                         markers=markers[:2] + list(reversed(markers[2:])))
        np.testing.assert_allclose(calibrate_route(samples).pixel_jacobian, -TRANSFORM, atol=1e-8)

    def test_probe_frame_must_retain_every_pin(self):
        samples = samples_for()
        samples[1] = dataclasses.replace(samples[1], markers=samples[1].markers[:-1])
        with self.assertRaisesRegex(ValueError, "all five"):
            calibrate_route(samples)

    def test_rejects_camera_zoom_change_even_when_sprite_size_stays_constant(self):
        samples = samples_for()
        changed = samples[1]
        location = np.asarray(((changed.markers[0].bounds[0] + changed.markers[0].bounds[2]) / 2,
                               (changed.markers[0].bounds[1] + changed.markers[0].bounds[3]) / 2))
        markers = [changed.markers[0]]
        for pin in changed.markers[1:]:
            anchor = np.asarray(((pin.bounds[0] + pin.bounds[2]) / 2, pin.bounds[3]))
            markers.append(marker(pin.kind, location + 1.25 * (anchor - location)))
        samples[1] = dataclasses.replace(changed, markers=markers)
        with self.assertRaisesRegex(ValueError, "zoom"):
            calibrate_route(samples)

    def test_rejects_singular_pixel_transform_and_collinear_probes(self):
        with self.assertRaises(ValueError):
            calibrate_route(samples_for(np.asarray(((1, 1), (1, 1)))))
        samples = samples_for()
        samples[2] = samples[1]
        with self.assertRaisesRegex(ValueError, "singular|conditioned"):
            calibrate_route(samples)

    def test_rejects_badly_conditioned_map_transform(self):
        with self.assertRaisesRegex(ValueError, "conditioned"):
            calibrate_route(samples_for(np.asarray(((0.5, 0), (0, 4.0)))))

    def test_rejects_missing_location_ambiguous_mandatory_and_wrong_point_count(self):
        for variation in ("missing_location", "duplicate_mandatory", "missing_ordinary"):
            with self.subTest(variation=variation):
                samples = samples_for()
                markers = list(samples[0].markers)
                if variation == "missing_location":
                    markers.pop(0)
                elif variation == "duplicate_mandatory":
                    markers.append(markers[1])
                else:
                    markers.pop()
                samples[0] = dataclasses.replace(samples[0], markers=markers)
                with self.assertRaises(ValueError):
                    calibrate_route(samples)

    def test_rejects_gps_or_pixel_return_drift(self):
        samples = samples_for()
        samples[3] = dataclasses.replace(samples[3], position=offset_meters(*ORIGIN, 5, 0))
        with self.assertRaisesRegex(ValueError, "GPS"):
            calibrate_route(samples)
        with self.assertRaisesRegex(ValueError, "GPS"):
            return_map_error(samples)
        samples = samples_for()
        left, top, right, bottom = samples[3].markers[0].bounds
        samples[3] = replace_marker(samples[3], 0, bounds=(left + 10, top, right + 10, bottom))
        with self.assertRaisesRegex(ValueError, "drifted"):
            calibrate_route(samples)

    def test_return_error_compensates_actual_gps_residual_at_high_map_scale(self):
        transform = np.asarray(((0.0, 4.0), (-4.0, 0.0)))
        for displacement in ((2.5, 0), (1.5, -2.0)):
            with self.subTest(displacement=displacement):
                samples = samples_for(transform)
                samples[3] = shift_pins(samples[3], -transform @ np.asarray(displacement))
                samples[3] = dataclasses.replace(samples[3], position=offset_meters(*ORIGIN, *displacement))
                # A valid <=3 m physical return can exceed the 8 px image limit.
                raw_error = np.linalg.norm(sample_relative(samples[3]) - sample_relative(samples[0]))
                self.assertAlmostEqual(raw_error, 10.0)
                self.assertLess(return_map_error(samples), 1e-7)
                route = calibrate_route(samples)
                np.testing.assert_allclose(route.pixel_jacobian, -transform, atol=1e-8)
                expected = [offset_meters(*ORIGIN, *point) for point in PIN_NE]
                for point in route.points:
                    self.assertLess(min(haversine(point.latitude, point.longitude, *position)
                                        for position in expected), 0.001)

    def test_return_error_keeps_rejecting_stale_probe_frame_after_gps_restores(self):
        transform = np.asarray(((0.0, 2.0), (-2.0, 0.0)))
        samples = samples_for(transform)
        # All pin geometry is intact, but the image still reflects a 20 m west
        # probe after the device's reported position has already returned home.
        samples[3] = shift_pins(samples[3], -transform @ np.asarray((0, -20)))
        self.assertAlmostEqual(return_map_error(samples), 40.0)
        with self.assertRaisesRegex(ValueError, "drifted"):
            calibrate_route(samples)
        # Waiting for a synchronized frame resolves the error without loosening
        # either the GPS return or map pixel tolerance.
        samples[3] = samples_for(transform)[3]
        self.assertAlmostEqual(return_map_error(samples), 0.0)
        calibrate_route(samples)

    def test_rejects_screen_and_sprite_size_changes(self):
        samples = samples_for()
        samples[1] = dataclasses.replace(samples[1], screen_size=(1920, 2559))
        with self.assertRaisesRegex(ValueError, "size"):
            calibrate_route(samples)
        samples = samples_for()
        left, top, right, bottom = samples[1].markers[0].bounds
        samples[1] = replace_marker(samples[1], 0, bounds=(left - 3, top, right + 3, bottom))
        with self.assertRaisesRegex(ValueError, "width"):
            calibrate_route(samples)

    def test_rejects_small_large_and_unresponsive_probes(self):
        for position in (offset_meters(*ORIGIN, 2, 0), offset_meters(*ORIGIN, 45, 0)):
            with self.subTest(position=position):
                samples = samples_for()
                samples[1] = dataclasses.replace(samples[1], position=position)
                with self.assertRaisesRegex(ValueError, "5 and 40"):
                    calibrate_route(samples)
        with self.assertRaisesRegex(ValueError, "5 pixels"):
            calibrate_route(samples_for(TRANSFORM * 0.05))


class PreparedRouteTests(unittest.TestCase):
    def setUp(self):
        self.route = calibrate_route(samples_for())

    def test_json_roundtrip_preserves_version_coordinates_and_calibration(self):
        encoded = self.route.to_json()
        self.assertEqual(PreparedRoute.from_json(encoded), self.route)
        data = json.loads(encoded)
        self.assertEqual(data["version_name"], "7.4.01")
        self.assertEqual(data["version_code"], 409)
        self.assertEqual(data["coordinate_system"], "WGS-84")

    def test_rejects_invalid_json_coordinates_metadata_and_duplicate_points(self):
        for change in ("nan", "latitude", "duplicate", "mandatory", "package", "version", "matrix"):
            with self.subTest(change=change):
                data = json.loads(self.route.to_json())
                if change == "nan":
                    data["origin"][0] = math.nan
                elif change == "latitude":
                    data["points"][0]["latitude"] = 91
                elif change == "duplicate":
                    data["points"][1]["latitude"] = data["points"][0]["latitude"]
                    data["points"][1]["longitude"] = data["points"][0]["longitude"]
                elif change == "mandatory":
                    data["points"][1]["mandatory"] = True
                elif change == "package":
                    data["package"] = "another.app"
                elif change == "version":
                    data["version_name"] = "7.4.02"
                else:
                    data["pixel_jacobian"] = [[1, 1], [1, 1]]
                with self.assertRaises(ValueError):
                    PreparedRoute.from_json(json.dumps(data))

    def test_rejects_points_outside_campus_radius(self):
        points = list(self.route.points)
        lat, lon = offset_meters(*ORIGIN, 2500, 0)
        points[0] = RoutePoint("far", lat, lon, True)
        with self.assertRaisesRegex(ValueError, "2 km"):
            dataclasses.replace(self.route, points=tuple(points))

    def test_plans_mandatory_first_then_nearest_remaining_ordinary_points(self):
        plan = self.route.plan()
        self.assertEqual(len(plan), 3)
        self.assertTrue(plan[0].mandatory)
        remaining = [point for point in self.route.points if not point.mandatory]
        for current, following in zip(plan, plan[1:]):
            expected = min(remaining, key=lambda point: (
                haversine(current.latitude, current.longitude, point.latitude, point.longitude), point.name
            ))
            self.assertEqual(following, expected)
            remaining.remove(following)
        self.assertEqual(len(self.route.plan(5)), 5)
        self.assertTrue(self.route.plan(1)[0].mandatory)
        for count in (0, 6, True, 2.5):
            with self.assertRaises(ValueError):
                self.route.plan(count)


if __name__ == "__main__":
    unittest.main()
