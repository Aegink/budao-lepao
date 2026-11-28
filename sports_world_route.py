"""Offline map calibration and route planning for Sports World 7.4.01.

No device commands are issued here. Pixel coordinates must describe the full
sprite bounds returned by SportsWorldMapVision. All five pins and the location
marker must remain visible to verify camera geometry throughout sampling.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import permutations
import json
import math
from numbers import Real
from pathlib import Path

import numpy as np

from app_profiles import SPORTS_WORLD
from lepao.geo import haversine, meters_per_degree, offset_meters
from sports_world_vision import MapMarker


SCHEMA_VERSION = 1
MAX_RADIUS_M = 2000.0


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _position(value, label="position"):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(f"{label} must contain latitude and longitude")
    lat, lon = (_number(v, label) for v in value)
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError(f"{label} is outside WGS-84 coordinate bounds")
    return lat, lon


def _screen_size(value):
    if (not isinstance(value, (tuple, list)) or len(value) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in value)):
        raise ValueError("screen_size must contain two positive integers")
    return tuple(value)


def _matrix(value, label):
    try:
        if len(value) != 2 or any(len(row) != 2 for row in value):
            raise ValueError
        result = np.asarray([[_number(v, label) for v in row] for row in value], dtype=float)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a finite 2 by 2 matrix") from None
    condition = float(np.linalg.cond(result))
    if not math.isfinite(condition) or condition > 5.0:
        raise ValueError(f"{label} is singular or poorly conditioned")
    return result


@dataclass(frozen=True)
class MapSample:
    position: tuple[float, float]
    markers: list[MapMarker]
    screen_size: tuple[int, int]


@dataclass(frozen=True)
class RoutePoint:
    name: str
    latitude: float
    longitude: float
    mandatory: bool

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("route point name must be nonempty")
        if not isinstance(self.mandatory, bool):
            raise ValueError("route point mandatory must be boolean")
        _position((self.latitude, self.longitude), self.name)


@dataclass(frozen=True)
class PreparedRoute:
    origin: tuple[float, float]
    points: tuple[RoutePoint, ...]
    screen_size: tuple[int, int]
    pixel_jacobian: tuple[tuple[float, float], tuple[float, float]]

    def __post_init__(self):
        origin = _position(self.origin, "origin")
        size = _screen_size(self.screen_size)
        matrix = _matrix(self.pixel_jacobian, "pixel_jacobian")
        points = tuple(self.points)
        if len(points) != 5 or any(not isinstance(point, RoutePoint) for point in points):
            raise ValueError("route requires exactly five RoutePoints")
        if sum(point.mandatory for point in points) != 1:
            raise ValueError("route requires one mandatory and four ordinary points")
        if len({point.name for point in points}) != 5:
            raise ValueError("route point names must be unique")
        if len({(point.latitude, point.longitude) for point in points}) != 5:
            raise ValueError("route point coordinates must be unique")
        for point in points:
            if haversine(*origin, point.latitude, point.longitude) > MAX_RADIUS_M:
                raise ValueError("route point exceeds the 2 km campus radius")
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "points", points)
        object.__setattr__(self, "screen_size", size)
        object.__setattr__(self, "pixel_jacobian", tuple(tuple(float(v) for v in row) for row in matrix))

    def plan(self, count=3) -> tuple[RoutePoint, ...]:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 5:
            raise ValueError("count must be an integer from 1 to 5")
        mandatory = next(point for point in self.points if point.mandatory)
        result = [mandatory]
        remaining = [point for point in self.points if not point.mandatory]
        while len(result) < count:
            current = result[-1]
            nearest = min(remaining, key=lambda point: (
                haversine(current.latitude, current.longitude, point.latitude, point.longitude), point.name
            ))
            result.append(nearest)
            remaining.remove(nearest)
        return tuple(result)

    def to_json(self) -> str:
        return json.dumps({
            "schema_version": SCHEMA_VERSION,
            "package": SPORTS_WORLD.package,
            "version_name": SPORTS_WORLD.version_name,
            "version_code": SPORTS_WORLD.version_code,
            "coordinate_system": "WGS-84",
            "origin": self.origin,
            "screen_size": self.screen_size,
            "pixel_jacobian": self.pixel_jacobian,
            "points": [{"name": point.name, "latitude": point.latitude,
                        "longitude": point.longitude, "mandatory": point.mandatory}
                       for point in self.points],
        }, ensure_ascii=False, indent=2, allow_nan=False)

    @classmethod
    def from_json(cls, text: str) -> PreparedRoute:
        try:
            data = json.loads(text)
            expected = {"schema_version": SCHEMA_VERSION, "package": SPORTS_WORLD.package,
                        "version_name": SPORTS_WORLD.version_name, "version_code": SPORTS_WORLD.version_code,
                        "coordinate_system": "WGS-84"}
            if not isinstance(data, dict) or any(data.get(key) != value for key, value in expected.items()):
                raise ValueError("route metadata does not match Sports World 7.4.01")
            if not isinstance(data["points"], list):
                raise ValueError("points must be a list")
            points = tuple(RoutePoint(**point) for point in data["points"])
            return cls(data["origin"], points, data["screen_size"], data["pixel_jacobian"])
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid prepared route JSON") from exc

    def save(self, path):
        Path(path).write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def load(cls, path) -> PreparedRoute:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


def _anchor(marker, size):
    if not isinstance(marker, MapMarker) or marker.kind not in ("location", "mandatory", "ordinary"):
        raise ValueError("unsupported map marker")
    if not isinstance(marker.passed, bool) or marker.passed:
        raise ValueError("calibration requires unpassed map markers")
    score = _number(marker.score, "marker score")
    if not 0 <= score <= 1 or len(marker.bounds) != 4:
        raise ValueError("invalid marker score or bounds")
    left, top, right, bottom = (_number(v, "marker bounds") for v in marker.bounds)
    if right <= left or bottom <= top:
        raise ValueError("marker bounds must have positive width and height")
    anchor = np.asarray(((left + right) / 2, (top + bottom) / 2 if marker.kind == "location" else bottom))
    if not 0 <= anchor[0] <= size[0] or not 0 <= anchor[1] <= size[1]:
        raise ValueError("marker anchor is outside the screenshot")
    return anchor


def _sample(sample):
    if not isinstance(sample, MapSample):
        raise ValueError("calibration requires MapSamples")
    position, size = _position(sample.position), _screen_size(sample.screen_size)
    markers = list(sample.markers)
    anchors = [_anchor(marker, size) for marker in markers]
    mandatory = [i for i, marker in enumerate(markers) if marker.kind == "mandatory"]
    location = [i for i, marker in enumerate(markers) if marker.kind == "location"]
    if len(mandatory) != 1 or len(location) != 1:
        raise ValueError("each sample needs one unambiguous mandatory pin and location marker")
    mandatory, location = mandatory[0], location[0]
    return position, size, markers, anchors, mandatory, location


def sample_relative(sample: MapSample) -> np.ndarray:
    """Return the mandatory pin's pixel offset from the location icon.

    The location anchor is its sprite center; the pin anchor is its bottom
    center. Subtraction removes camera translation from repeated observations.
    """
    _, _, _, anchors, mandatory, location = _sample(sample)
    return anchors[mandatory] - anchors[location]


def _calibration_geometry(samples):
    samples = tuple(samples)
    if len(samples) != 4:
        raise ValueError("calibration needs base, north, east, and returned-base samples")
    parsed = [_sample(sample) for sample in samples]
    origin, size, markers, anchors, must, location = parsed[0]
    ordinary = [i for i, marker in enumerate(markers) if marker.kind == "ordinary"]
    if len(markers) != 6 or len(ordinary) != 4:
        raise ValueError("base sample requires one mandatory, four ordinary, and one location marker")
    pin_indices = [must] + sorted(ordinary, key=lambda i: tuple(anchors[i]))
    if len({tuple(anchors[i]) for i in pin_indices}) != 5:
        raise ValueError("base pin anchors must be unique")
    base_relative = anchors[must] - anchors[location]
    base_shape = np.asarray([anchors[i] - anchors[must] for i in ordinary])
    relative = []
    for _, sample_size, sample_markers, sample_anchors, sample_must, sample_location in parsed:
        if sample_size != size:
            raise ValueError("screenshot size changed during calibration")
        sample_ordinary = [i for i, marker in enumerate(sample_markers) if marker.kind == "ordinary"]
        if len(sample_markers) != 6 or len(sample_ordinary) != 4:
            raise ValueError("all samples require all five pins and the location marker")
        best_order = min(permutations(sample_ordinary), key=lambda order: max(
            np.linalg.norm(base_shape[i] - (sample_anchors[order[i]] - sample_anchors[sample_must]))
            for i in range(4)
        ))
        mismatch = max(np.linalg.norm(base_shape[i] - (sample_anchors[best_order[i]] - sample_anchors[sample_must]))
                       for i in range(4))
        if mismatch > 8.0:
            raise ValueError("map zoom, orientation, or point geometry changed during calibration")
        matched = [(markers[must], sample_markers[sample_must]),
                   (markers[location], sample_markers[sample_location])]
        matched.extend((markers[ordinary[i]], sample_markers[best_order[i]]) for i in range(4))
        for original, observed in matched:
            width, observed_width = original.bounds[2] - original.bounds[0], observed.bounds[2] - observed.bounds[0]
            if abs(observed_width / width - 1) > 0.08:
                raise ValueError("marker sprite width changed by more than 8 percent")
        relative.append(sample_anchors[sample_must] - sample_anchors[sample_location])
    if haversine(*origin, *parsed[3][0]) > 3.0:
        raise ValueError("returned GPS position differs from origin by more than 3 m")
    mlat, mlon = meters_per_degree(origin[0])
    displacements, responses = [], []
    for index in (1, 2):
        position = parsed[index][0]
        displacement = np.asarray(((position[0] - origin[0]) * mlat, (position[1] - origin[1]) * mlon))
        if not 5.0 <= np.linalg.norm(displacement) <= 40.0:
            raise ValueError("actual GPS probes must each be between 5 and 40 m")
        response = relative[index] - base_relative
        if np.linalg.norm(response) < 5.0:
            raise ValueError("GPS probe produced less than 5 pixels of map response")
        displacements.append(displacement)
        responses.append(response)
    displacement_matrix = _matrix(np.column_stack(displacements), "GPS probe matrix")
    jacobian = _matrix(np.column_stack(responses) @ np.linalg.inv(displacement_matrix), "pixel_jacobian")
    return parsed, pin_indices, jacobian


def _return_map_error(parsed, jacobian):
    origin, _, _, anchors, mandatory, location = parsed[0]
    position, _, _, returned_anchors, returned_mandatory, returned_location = parsed[3]
    mlat, mlon = meters_per_degree(origin[0])
    displacement = np.asarray(((position[0] - origin[0]) * mlat, (position[1] - origin[1]) * mlon))
    observed = (returned_anchors[returned_mandatory] - returned_anchors[returned_location]
                - (anchors[mandatory] - anchors[location]))
    return float(np.linalg.norm(observed - jacobian @ displacement))


def return_map_error(samples) -> float:
    """Return the GPS-compensated returned-frame error in pixels.

    The four samples must pass the same geometry and GPS checks as calibration.
    This helper does not apply the 8 pixel error limit, so callers can wait for
    the app's map to catch up and resample its returned frame. The actual return
    displacement, which may be up to 3 m, is predicted using the probe fit.
    """
    parsed, _, jacobian = _calibration_geometry(samples)
    return _return_map_error(parsed, jacobian)


def calibrate_route(samples) -> PreparedRoute:
    """Use base, north probe, east probe, and returned-base observations.

    J maps actual local north/east displacement to the change of a stationary
    mandatory pin relative to the location icon. This removes camera panning
    without assuming north-up or a particular map scale. All four ordinary pins
    must remain visible so camera deformation can be rejected independently.
    """
    parsed, pin_indices, jacobian = _calibration_geometry(samples)
    if _return_map_error(parsed, jacobian) > 8.0:
        raise ValueError("returned map position drifted by more than 8 pixels")
    origin, size, _, anchors, _, location = parsed[0]
    points = []
    for index, pin_index in enumerate(pin_indices):
        north, east = -np.linalg.solve(jacobian, anchors[pin_index] - anchors[location])
        if math.hypot(north, east) > MAX_RADIUS_M:
            raise ValueError("calibrated pin exceeds the 2 km campus radius")
        latitude, longitude = offset_meters(*origin, float(north), float(east))
        points.append(RoutePoint("必经点" if index == 0 else f"普通点{index}", latitude, longitude, index == 0))
    return PreparedRoute(origin, tuple(points), size, tuple(tuple(float(v) for v in row) for row in jacobian))
