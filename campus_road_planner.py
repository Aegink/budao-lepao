"""Offline campus geometry planning; never discovers devices or fetches maps.

Input GeoJSON uses longitude/latitude. Public plan coordinates use latitude /
longitude. Routes are geometric estimates; only the App can confirm mileage and
checkpoint passage. A reviewed map is required in both supported routing modes.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import cached_property, lru_cache
import hashlib
import heapq
from itertools import permutations
import json
import math
from pathlib import Path

from lepao.geo import haversine, meters_per_degree


SCHEMA_VERSION = 1
MODES = ("roads_only", "obstacle_avoidance")
EPS = 1e-6
NODE_TOLERANCE_M = 0.001
MAX_JITTER_M = 3.0
CLEARANCE_M = 2.0
# The App may count any pin within 35 m. Reserve room for the output jitter and
# the small difference between the local projection and spherical distances.
APP_CHECKPOINT_RADIUS_M = 35.0
GPS_ERROR_MARGIN_M = 1.5
MIN_EXTENSION_M = 40.0


def _number(value, name, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ValueError(f"{name} is outside its allowed range")
    return value


def _position(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("position must contain latitude and longitude")
    return (_number(value[0], "latitude", -85, 85), _number(value[1], "longitude", -180, 180))


def _mode(mode):
    if mode not in MODES:
        raise ValueError("mode must be roads_only or obstacle_avoidance")
    return mode


def _add(a, b):
    return a[0] + b[0], a[1] + b[1]


def _sub(a, b):
    return a[0] - b[0], a[1] - b[1]


def _scale(a, t):
    return a[0] * t, a[1] * t


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def _cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _project(point, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / length2)) if length2 else 0.0
    return (a[0] + dx * t, a[1] + dy * t), t


def _on_segment(point, a, b):
    if (point[0] < min(a[0], b[0]) - EPS or point[0] > max(a[0], b[0]) + EPS
            or point[1] < min(a[1], b[1]) - EPS or point[1] > max(a[1], b[1]) + EPS):
        return False
    length = _distance(a, b)
    return abs(_cross(_sub(b, a), _sub(point, a))) <= EPS * length if length else _distance(point, a) <= EPS


def _intersections(a, b, c, d):
    """Return parameters on both segments, including collinear overlap ends."""
    if (max(a[0], b[0]) < min(c[0], d[0]) - EPS or max(c[0], d[0]) < min(a[0], b[0]) - EPS
            or max(a[1], b[1]) < min(c[1], d[1]) - EPS or max(c[1], d[1]) < min(a[1], b[1]) - EPS):
        return []
    ab, cd, ac = _sub(b, a), _sub(d, c), _sub(c, a)
    denominator = _cross(ab, cd)
    if abs(denominator) > EPS * max(1.0, _distance(a, b), _distance(c, d)):
        t, u = _cross(ac, cd) / denominator, _cross(ac, ab) / denominator
        if -EPS <= t <= 1 + EPS and -EPS <= u <= 1 + EPS:
            return [(max(0.0, min(1.0, t)), max(0.0, min(1.0, u)))]
        return []
    if abs(_cross(ac, ab)) > EPS * max(1.0, _distance(a, b)):
        return []
    result = []
    for point in (a, b, c, d):
        if _on_segment(point, a, b) and _on_segment(point, c, d):
            result.append((_project(point, a, b)[1], _project(point, c, d)[1]))
    return result


def _ring_state(point, ring):
    """1 inside, 0 boundary, -1 outside."""
    inside = False
    x, y = point
    for a, b in zip(ring, ring[1:]):
        if _on_segment(point, a, b):
            return 0
        if (a[1] > y) != (b[1] > y):
            crossing = a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if x < crossing:
                inside = not inside
    return 1 if inside else -1


def _polygon_state(point, polygon):
    outer = _ring_state(point, polygon[0])
    if outer <= 0:
        return outer
    for hole in polygon[1:]:
        state = _ring_state(point, hole)
        if state == 0:
            return 0
        if state == 1:
            return -1
    return 1


def _bounds(polygon):
    points = [point for ring in polygon for point in ring]
    return min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)


def _in_bounds(point, bounds):
    return bounds[0] - EPS <= point[0] <= bounds[2] + EPS and bounds[1] - EPS <= point[1] <= bounds[3] + EPS


def _segment_hits_bounds(a, b, bounds):
    x = _linear_interval(a[0], b[0] - a[0], bounds[0] - EPS, bounds[2] + EPS)
    y = _linear_interval(a[1], b[1] - a[1], bounds[1] - EPS, bounds[3] + EPS)
    return x is not None and y is not None and max(x[0], y[0]) <= min(x[1], y[1]) + EPS


def _expanded(bounds, margin):
    return bounds[0] - margin, bounds[1] - margin, bounds[2] + margin, bounds[3] + margin


def _segment_distance(a, b, c, d):
    if _intersections(a, b, c, d):
        return 0.0
    return min(_distance(a, _project(a, c, d)[0]), _distance(b, _project(b, c, d)[0]),
               _distance(c, _project(c, a, b)[0]), _distance(d, _project(d, a, b)[0]))


class _Projection:
    def __init__(self, origin):
        self.origin = _position(origin)
        self.mlat, self.mlon = meters_per_degree(self.origin[0])

    def xy(self, position):
        latitude, longitude = _position(position)
        result = ((longitude - self.origin[1]) * self.mlon,
                  (latitude - self.origin[0]) * self.mlat)
        if math.hypot(*result) > 20000:
            raise ValueError("campus geometry is more than 20 km from the origin")
        return result

    def position(self, point):
        return (self.origin[0] + point[1] / self.mlat,
                self.origin[1] + point[0] / self.mlon)


def _parse_polygon(coordinates, projection):
    if not isinstance(coordinates, list) or not coordinates:
        raise ValueError("Polygon must contain a closed outer ring")
    rings = []
    for ring in coordinates:
        if not isinstance(ring, list) or len(ring) < 4:
            raise ValueError("Polygon rings need at least four coordinates")
        points = [projection.xy(_lonlat(point)) for point in ring]
        if _distance(points[0], points[-1]) > EPS:
            raise ValueError("Polygon rings must be closed")
        if abs(sum(_cross(a, b) for a, b in zip(points, points[1:]))) < EPS:
            raise ValueError("Polygon ring has no area")
        segments = list(zip(points, points[1:]))
        for i, (a, b) in enumerate(segments):
            if _distance(a, b) <= EPS:
                raise ValueError("Polygon ring contains a zero-length edge")
            for j in range(i + 1, len(segments)):
                if j == i + 1 or i == 0 and j == len(segments) - 1:
                    continue
                if _intersections(a, b, *segments[j]):
                    raise ValueError("Polygon ring self-intersects")
        rings.append(points)
    for hole in rings[1:]:
        if any(_ring_state(point, rings[0]) != 1 for point in hole[:-1]):
            raise ValueError("Polygon hole must lie inside its outer ring")
    return rings


def _lonlat(value):
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise ValueError("GeoJSON coordinate must contain longitude and latitude")
    return _position((value[1], value[0]))


def _circle_interval(a, b, center, radius):
    delta, start = _sub(b, a), _sub(a, center)
    aa = _dot(delta, delta)
    if aa <= EPS * EPS:
        return (0.0, 1.0) if _distance(a, center) <= radius + EPS else None
    bb, cc = 2 * _dot(start, delta), _dot(start, start) - radius * radius
    discriminant = bb * bb - 4 * aa * cc
    if discriminant < 0:
        return None
    root = math.sqrt(max(0.0, discriminant))
    left, right = max(0.0, (-bb - root) / (2 * aa)), min(1.0, (-bb + root) / (2 * aa))
    return (left, right) if left <= right + EPS else None


def _linear_interval(start, change, low, high):
    if abs(change) <= EPS:
        return (0.0, 1.0) if low - EPS <= start <= high + EPS else None
    bounds = sorted(((low - start) / change, (high - start) / change))
    left, right = max(0.0, bounds[0]), min(1.0, bounds[1])
    return (left, right) if left <= right + EPS else None


def _capsule_intervals(a, b, c, d, radius):
    """Exact coverage of AB by the radius corridor around CD."""
    intervals = [interval for center in (c, d)
                 if (interval := _circle_interval(a, b, center, radius)) is not None]
    length = _distance(c, d)
    if length <= EPS:
        return intervals
    axis, delta, start = _scale(_sub(d, c), 1 / length), _sub(b, a), _sub(a, c)
    along = _linear_interval(_dot(start, axis), _dot(delta, axis), 0, length)
    normal = _linear_interval(_cross(axis, start), _cross(axis, delta), -radius, radius)
    if along and normal:
        left, right = max(along[0], normal[0]), min(along[1], normal[1])
        if left <= right + EPS:
            intervals.append((left, right))
    return intervals


class RoadSafety:
    """In-memory point and whole-segment checks for ideal or jittered output."""
    def __init__(self, origin, geometry_metadata, mode="roads_only"):
        self.mode = _mode(mode)
        self.projection = _Projection(origin)
        self.boundary = _parse_polygon(geometry_metadata["campus_boundary"], self.projection)
        self.obstacles = [_parse_polygon(polygon, self.projection)
                          for polygon in geometry_metadata.get("obstacles", [])]
        self.boundary_bounds = _bounds(self.boundary)
        self.obstacle_bounds = [_bounds(polygon) for polygon in self.obstacles]
        self.clearance_m = _number(geometry_metadata.get("clearance_m", 0), "clearance_m", 0, 10)
        self._contains_area = lru_cache(maxsize=8192)(self._contains_area)
        self.roads = []
        for line in geometry_metadata.get("roads", []):
            points = [self.projection.xy(_lonlat(point)) for point in line]
            self.roads.extend((a, b) for a, b in zip(points, points[1:]) if _distance(a, b) > EPS)
        self.road_tolerance_m = _number(geometry_metadata.get("road_tolerance_m", MAX_JITTER_M),
                                        "road_tolerance_m", 0, MAX_JITTER_M)

    def _contains_area(self, point):
        if (not _in_bounds(point, self.boundary_bounds) or _polygon_state(point, self.boundary) < 0
                or any(_in_bounds(point, bounds) and _polygon_state(point, polygon) > 0
                       for polygon, bounds in zip(self.obstacles, self.obstacle_bounds))):
            return False
        if not self.clearance_m:
            return True
        relevant = [polygon for polygon, bounds in zip(self.obstacles, self.obstacle_bounds)
                    if _in_bounds(point, _expanded(bounds, self.clearance_m))]
        return all(_distance(point, _project(point, a, b)[0]) >= self.clearance_m - EPS
                   for polygon in (self.boundary, *relevant) for ring in polygon
                   for a, b in zip(ring, ring[1:]))

    def _segment_area(self, a, b):
        if not self._contains_area(a) or not self._contains_area(b):
            return False
        if not self._contains_area(_scale(_add(a, b), 0.5)):
            return False
        if self.clearance_m:
            relevant = [polygon for polygon, bounds in zip(self.obstacles, self.obstacle_bounds)
                        if _segment_hits_bounds(a, b, _expanded(bounds, self.clearance_m))]
            for polygon in (self.boundary, *relevant):
                for ring in polygon:
                    for c, d in zip(ring, ring[1:]):
                        bounds = (min(c[0], d[0]), min(c[1], d[1]), max(c[0], d[0]), max(c[1], d[1]))
                        if (_segment_hits_bounds(a, b, _expanded(bounds, self.clearance_m))
                                and _segment_distance(a, b, c, d) < self.clearance_m - EPS):
                            return False
            return True
        cuts = [0.0, 1.0]
        relevant = [polygon for polygon, bounds in zip(self.obstacles, self.obstacle_bounds)
                    if _segment_hits_bounds(a, b, bounds)]
        for polygon in (self.boundary, *relevant):
            for ring in polygon:
                for c, d in zip(ring, ring[1:]):
                    cuts.extend(t for t, _ in _intersections(a, b, c, d))
        cuts = sorted(set(cuts))
        return all(self._contains_area(_add(a, _scale(_sub(b, a), (left + right) / 2)))
                   for left, right in zip(cuts, cuts[1:]))

    def contains_safe(self, position, mode=None):
        mode = _mode(self.mode if mode is None else mode)
        try:
            point = self.projection.xy(position)
        except (TypeError, ValueError):
            return False
        return (self._contains_area(point) and (mode == "obstacle_avoidance" or
                any(_distance(point, _project(point, a, b)[0]) <= max(self.road_tolerance_m, NODE_TOLERANCE_M) + EPS
                    for a, b in self.roads)))

    def segment_allowed(self, start, end, mode=None):
        mode = _mode(self.mode if mode is None else mode)
        try:
            a, b = self.projection.xy(start), self.projection.xy(end)
        except (TypeError, ValueError):
            return False
        if not self._segment_area(a, b):
            return False
        if mode == "obstacle_avoidance":
            return True
        intervals = sorted(interval for c, d in self.roads
                           for interval in _capsule_intervals(a, b, c, d,
                                                             max(self.road_tolerance_m, NODE_TOLERANCE_M)))
        covered = 0.0
        for left, right in intervals:
            if left > covered + EPS:
                return False
            covered = max(covered, right)
            if covered >= 1.0 - EPS:
                return True
        return False


@dataclass(frozen=True)
class RoadCheckpoint:
    name: str
    mandatory: bool
    latitude: float
    longitude: float
    approach_latitude: float
    approach_longitude: float
    path_index: int
    distance_m: float


RoadStop = RoadCheckpoint


@dataclass(frozen=True)
class ResolvedWaypoint:
    index: int
    latitude: float
    longitude: float
    resolved_latitude: float
    resolved_longitude: float
    path_index: int
    distance_m: float
    checkpoint_name: str | None
    phase: str


@dataclass(frozen=True)
class RoadPlan:
    origin: tuple[float, float]
    path: tuple[tuple[float, float], ...]
    checkpoints: tuple[RoadCheckpoint, ...]
    extension_loop: tuple[tuple[float, float], ...]
    target_m: float
    planned_distance_m: float
    checkpoint_distance_m: float
    source_metadata: dict
    warnings: tuple[str, ...]
    mode: str
    geometry_metadata: dict
    network_fingerprint: str
    prepared_route_fingerprint: str
    count: int
    checkpoint_radius_m: float
    road_join_path_index: int
    road_join_distance_m: float
    road_join_position: tuple[float, float]
    planning_method: str
    manual_waypoints: tuple[tuple[float, float], ...]
    resolved_waypoints: tuple[ResolvedWaypoint, ...]
    jitter_m: float = MAX_JITTER_M

    @cached_property
    def safety(self):
        return RoadSafety(self.origin, self.geometry_metadata, self.mode)

    @cached_property
    def road_safety(self):
        return RoadSafety(self.origin, self.geometry_metadata, "roads_only")

    def segment_mode(self, path_index):
        if type(path_index) is not int or path_index < 0:
            raise ValueError("path_index must be a nonnegative integer")
        return "roads_only" if path_index >= self.road_join_path_index else "obstacle_avoidance"

    def to_dict(self):
        return {"schema_version": SCHEMA_VERSION, "coordinate_system": "WGS-84", **asdict(self)}

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)

    @classmethod
    def from_dict(cls, data):
        if (not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION
                or data.get("coordinate_system") != "WGS-84"):
            raise ValueError("unsupported road plan schema")
        try:
            values = {key: value for key, value in data.items()
                      if key not in ("schema_version", "coordinate_system")}
            values["origin"] = _position(values["origin"])
            values["path"] = tuple(_position(point) for point in values["path"])
            values["extension_loop"] = tuple(_position(point) for point in values["extension_loop"])
            values["road_join_position"] = _position(values["road_join_position"])
            values["manual_waypoints"] = tuple(_position(point) for point in values["manual_waypoints"])
            values["checkpoints"] = tuple(RoadCheckpoint(**stop) for stop in values["checkpoints"])
            values["resolved_waypoints"] = tuple(ResolvedWaypoint(**point) for point in values["resolved_waypoints"])
            values["warnings"] = tuple(values["warnings"])
            result = cls(**values)
            _validate_plan(result)
            return result
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid road plan data") from exc

    @classmethod
    def from_json(cls, text):
        try:
            return cls.from_dict(json.loads(text))
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("invalid road plan JSON") from exc

    def save(self, path):
        Path(path).write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def load(cls, path):
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


def _path_length(path):
    return sum(haversine(*a, *b) for a, b in zip(path, path[1:]))


def _validate_plan(plan):
    _mode(plan.mode)
    if (type(plan.count) is not int or not 0 <= plan.count <= 5
            or plan.planning_method not in ("automatic", "manual")
            or not plan.count <= len(plan.checkpoints) <= 5
            or plan.planning_method == "automatic" and len(plan.checkpoints) != plan.count):
        raise ValueError("road plan checkpoint count is invalid")
    _number(plan.target_m, "target_m", 1, 100000)
    _number(plan.checkpoint_radius_m, "checkpoint_radius_m", 1, 30)
    _number(plan.jitter_m, "jitter_m", 0, MAX_JITTER_M)
    if not plan.path or len(plan.extension_loop) < 3 or _path_length(plan.extension_loop) <= EPS:
        raise ValueError("road plan needs a path and a nonempty closed extension route")
    if (haversine(*plan.origin, *plan.path[0]) > 0.01
            or haversine(*plan.path[-1], *plan.extension_loop[0]) > 0.01
            or haversine(*plan.extension_loop[0], *plan.extension_loop[-1]) > 0.01):
        raise ValueError("road plan path and extension loop do not join")
    if plan.source_metadata.get("reviewed") is not True:
        raise ValueError("road plan map must be reviewed")
    if abs(_path_length(plan.path) - _number(plan.planned_distance_m, "planned_distance_m", 0)) > 0.05:
        raise ValueError("road plan length does not match its geometry")
    previous = -1
    for stop in plan.checkpoints:
        if (type(stop.path_index) is not int or not previous <= stop.path_index < len(plan.path)
                or type(stop.mandatory) is not bool or not isinstance(stop.name, str) or not stop.name):
            raise ValueError("road plan checkpoint is invalid")
        approach = _position((stop.approach_latitude, stop.approach_longitude))
        if (haversine(*approach, *plan.path[stop.path_index]) > 0.01
                or haversine(stop.latitude, stop.longitude, *approach) > plan.checkpoint_radius_m + 0.01
                or abs(_path_length(plan.path[:stop.path_index + 1]) - stop.distance_m) > 0.05):
            raise ValueError("road plan checkpoint does not match its path")
        previous = stop.path_index
    if plan.checkpoints and not any(stop.mandatory for stop in plan.checkpoints):
        raise ValueError("road plan must include the mandatory checkpoint")
    if plan.planning_method == "automatic" and plan.checkpoints and not plan.checkpoints[0].mandatory:
        raise ValueError("road plan must visit the mandatory checkpoint first")
    if len({stop.name for stop in plan.checkpoints}) != len(plan.checkpoints):
        raise ValueError("road plan checkpoints must be unique")
    expected = plan.checkpoints[-1].distance_m if plan.checkpoints else 0.0
    if abs(_number(plan.checkpoint_distance_m, "checkpoint_distance_m", 0) - expected) > 0.05:
        raise ValueError("road plan checkpoint length is invalid")
    join = plan.road_join_path_index
    if (type(join) is not int or not 0 <= join < len(plan.path)
            or haversine(*plan.road_join_position, *plan.path[join]) > 0.01
            or abs(_path_length(plan.path[:join + 1]) - plan.road_join_distance_m) > 0.05
            or plan.mode == "obstacle_avoidance" and plan.checkpoints and join < plan.checkpoints[-1].path_index
            or not plan.road_safety.contains_safe(plan.road_join_position)):
        raise ValueError("road join does not match the actual road path")
    for index, (a, b) in enumerate(zip(plan.path, plan.path[1:])):
        if not plan.safety.segment_allowed(a, b, plan.segment_mode(index)):
            raise ValueError("road plan contains an unsafe segment or off-road mileage segment")
    if any(not plan.road_safety.segment_allowed(a, b) for a, b in zip(plan.extension_loop, plan.extension_loop[1:])):
        raise ValueError("extension loop must follow real roads")
    if len(plan.manual_waypoints) > 64 or (plan.planning_method == "manual" and
                                         len(plan.resolved_waypoints) != len(plan.manual_waypoints)):
        raise ValueError("invalid manual waypoint metadata")
    previous = -1
    for index, waypoint in enumerate(plan.resolved_waypoints):
        if (waypoint.index != index or not previous <= waypoint.path_index < len(plan.path)
                or waypoint.phase not in ("checkpoint", "road")
                or haversine(waypoint.resolved_latitude, waypoint.resolved_longitude,
                             *plan.path[waypoint.path_index]) > 0.01
                or abs(_path_length(plan.path[:waypoint.path_index + 1]) - waypoint.distance_m) > 0.05):
            raise ValueError("resolved manual waypoint does not match its path")
        previous = waypoint.path_index


def _load_network(path, origin):
    payload = Path(path).read_bytes()
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("road network is not valid GeoJSON") from exc
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        raise ValueError("road network must be a GeoJSON FeatureCollection")
    metadata = data.get("properties")
    if isinstance(metadata, dict) and metadata.get("reviewed") is False:
        raise ValueError("地图待核对（reviewed=false），可以预览，核对后才能规划路线。")
    if (not isinstance(metadata, dict) or metadata.get("reviewed") is not True
            or any(not isinstance(metadata.get(key), str) or not metadata[key].strip()
                   for key in ("source", "attribution", "provenance"))):
        raise ValueError("road network needs source, attribution, provenance and reviewed=true")
    geometry = {"obstacles": [], "roads": [], "road_tolerance_m": MAX_JITTER_M}
    features = data.get("features")
    if not isinstance(features, list):
        raise ValueError("road network features must be a list")
    for feature in features:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError("invalid road network Feature")
        properties, shape = feature.get("properties", {}), feature.get("geometry", {})
        if not isinstance(properties, dict) or not isinstance(shape, dict):
            raise ValueError("invalid road network properties or geometry")
        kind = properties.get("kind")
        coordinates = shape.get("coordinates")
        if kind == "campus_boundary":
            if shape.get("type") != "Polygon" or "campus_boundary" in geometry:
                raise ValueError("exactly one Polygon campus_boundary is required")
            geometry["campus_boundary"] = coordinates
        elif kind in ("building", "obstacle"):
            if shape.get("type") != "Polygon":
                raise ValueError("buildings and obstacles must be Polygons")
            geometry["obstacles"].append(coordinates)
        elif kind == "road":
            if shape.get("type") != "LineString" or not isinstance(coordinates, list) or len(coordinates) < 2:
                raise ValueError("roads must be LineStrings with at least two coordinates")
            # This first implementation is a planar graph, not a bridge/tunnel
            # network. Refuse such inputs instead of silently joining levels.
            if (properties.get("bridge") not in (None, False, "no", "false", 0)
                    or properties.get("tunnel") not in (None, False, "no", "false", 0)
                    or properties.get("layer", 0) not in (0, "0")
                    or properties.get("level", 0) not in (0, "0")):
                raise ValueError("grade-separated roads are unsupported; provide a reviewed planar network")
            for point in coordinates:
                _lonlat(point)
            geometry["roads"].append(coordinates)
        else:
            raise ValueError("unsupported map feature kind; classify it as road, building, obstacle or campus_boundary")
    if "campus_boundary" not in geometry:
        raise ValueError("a Polygon campus_boundary is required")
    # Validate polygons even when none of their edges is used by the route.
    safety = RoadSafety(origin, geometry)
    return metadata, geometry, safety, hashlib.sha256(payload).hexdigest()


class _Graph:
    def __init__(self):
        self.points, self.edges, self.lookup = [], [], {}

    def node(self, point):
        key = math.floor(point[0] / NODE_TOLERANCE_M), math.floor(point[1] / NODE_TOLERANCE_M)
        for x in range(key[0] - 1, key[0] + 2):
            for y in range(key[1] - 1, key[1] + 2):
                for index in self.lookup.get((x, y), ()):
                    if _distance(point, self.points[index]) <= NODE_TOLERANCE_M:
                        return index
        index = len(self.points)
        self.lookup.setdefault(key, []).append(index)
        self.points.append(tuple(point))
        self.edges.append({})
        return index

    def edge(self, a, b):
        if a != b:
            length = _distance(self.points[a], self.points[b])
            self.edges[a][b] = self.edges[b][a] = length


def _road_graph(safety, pins, radius, *, connect_origin=True):
    segments = [(a, b) for a, b in safety.roads if safety._segment_area(a, b)]
    removed = len(safety.roads) - len(segments)
    if not segments:
        raise ValueError("校园内没有满足障碍及校界净空要求的安全道路线段；未改用直线。")
    cuts = [{0.0, 1.0} for _ in segments]
    for i, (a, b) in enumerate(segments):
        for j in range(i + 1, len(segments)):
            for t, u in _intersections(a, b, *segments[j]):
                cuts[i].add(t)
                cuts[j].add(u)
    origin = (0.0, 0.0)
    connections = []
    for i, (a, b) in enumerate(segments):
        projection, t = _project(origin, a, b)
        if connect_origin and _distance(origin, projection) <= 15.0 + EPS and safety._segment_area(origin, projection):
            cuts[i].add(t)
            connections.append(projection)
        for point in pins:
            projection, t = _project(point, a, b)
            if _distance(point, projection) <= radius + EPS:
                cuts[i].add(t)
                interval = _circle_interval(a, b, point, radius * 0.99)
                if interval:
                    cuts[i].update(interval)
    if connect_origin and not connections:
        raise ValueError("起点附近 15 米内没有安全道路连接；请在未记录时把起点移到道路附近并重新校准。")
    graph = _Graph()
    for (a, b), values in zip(segments, cuts):
        nodes = [graph.node(_add(a, _scale(_sub(b, a), t))) for t in sorted(values)]
        for left, right in zip(nodes, nodes[1:]):
            graph.edge(left, right)
    origin_id = graph.node(origin) if connect_origin else None
    origin_is_road = any(_on_segment(origin, a, b) for a, b in segments)
    connectors = []
    if not origin_is_road:
        for point in connections:
            graph.edge(origin_id, graph.node(point))
            connectors.append([list(reversed(safety.projection.position(origin))),
                               list(reversed(safety.projection.position(point)))])
    warnings = ([f"已丢弃 {removed} 条距障碍或校界不足 {safety.clearance_m:g} 米的路段；未降低安全余量。"]
                if removed else [])
    return graph, origin_id, origin_is_road, connectors, warnings


def _offset_ring(ring, margin, inside):
    sign = 1 if sum(_cross(a, b) for a, b in zip(ring, ring[1:])) > 0 else -1
    side = sign if inside else -sign
    vertices = ring[:-1]
    for index, vertex in enumerate(vertices):
        before, after = vertices[index - 1], vertices[(index + 1) % len(vertices)]
        first, second = _sub(vertex, before), _sub(after, vertex)
        first = _scale((-first[1], first[0]), side / math.hypot(*first))
        second = _scale((-second[1], second[0]), side / math.hypot(*second))
        normal = _add(first, second)
        denominator = _dot(normal, first)
        if denominator > EPS:
            offset = _scale(normal, margin / denominator)
            if math.hypot(*offset) <= margin * 8:
                yield _add(vertex, offset)


def _visibility_graph(safety, pins, radius):
    graph = _Graph()
    origin_id = graph.node((0.0, 0.0))
    candidates = [(0.0, 0.0)]
    for polygon_index, polygon in enumerate((safety.boundary, *safety.obstacles)):
        for ring_index, ring in enumerate(polygon):
            inside = (polygon_index == 0) == (ring_index == 0)
            contour = (list(_offset_ring(ring, safety.clearance_m + 0.05, inside))
                       if safety.clearance_m else ring[:-1])
            candidates.extend(contour)
            for pin in pins:
                for a, b in zip(contour, (*contour[1:], contour[0]) if contour else ()):
                    point, _ = _project(pin, a, b)
                    if _distance(point, pin) <= radius:
                        candidates.append(point)
    for pin in pins:
        candidates.append(pin)
        for i in range(16):
            angle = i * math.tau / 16
            candidates.append(_add(pin, (radius * 0.99 * math.cos(angle), radius * 0.99 * math.sin(angle))))
    # Safe local points allow a real closed free-space loop even if the input
    # contains no roads. Segment visibility, not a diagonal grid shortcut,
    # determines whether any pair can be connected.
    for center in ((0.0, 0.0), *pins):
        for reach in (20.0, 40.0):
            for delta in ((reach, 0), (0, reach), (-reach, 0), (0, -reach)):
                candidates.append(_add(center, delta))
    for point in candidates:
        if safety._contains_area(point):
            graph.node(point)
    for i, a in enumerate(graph.points):
        for j in range(i + 1, len(graph.points)):
            if safety._segment_area(a, graph.points[j]):
                graph.edge(i, j)
    return graph, origin_id, True, [], []


def _adjacency(graph, forbidden, excluded_origin=None, *, exclusion_radius_m):
    key = tuple(forbidden), excluded_origin, exclusion_radius_m
    cache = getattr(graph, "_adjacency_cache", None)
    if cache is None:
        cache = graph._adjacency_cache = {}
    if key in cache:
        return cache[key]
    result = []
    for i, a in enumerate(graph.points):
        neighbors = {}
        if i != excluded_origin:
            for j, length in graph.edges[i].items():
                if j == excluded_origin:
                    continue
                b = graph.points[j]
                if all(_distance(pin, _project(pin, a, b)[0]) >= exclusion_radius_m
                       for pin in forbidden):
                    neighbors[j] = length
        result.append(neighbors)
    cache[key] = result
    return result


def _shortest(adjacency, sources):
    distances, previous, roots = dict(sources), {}, {node: node for node in sources}
    queue = [(distance, node) for node, distance in sources.items()]
    heapq.heapify(queue)
    while queue:
        distance, node = heapq.heappop(queue)
        if distance != distances.get(node):
            continue
        for neighbor, length in adjacency[node].items():
            candidate = distance + length
            if candidate < distances.get(neighbor, math.inf) - EPS:
                distances[neighbor] = candidate
                previous[neighbor] = node
                roots[neighbor] = roots[node]
                heapq.heappush(queue, (candidate, neighbor))
    return distances, previous, roots


def _trace(previous, node):
    result = [node]
    while node in previous:
        node = previous[node]
        result.append(node)
    return tuple(reversed(result))


def _checkpoint_path(graph, origin_id, origin_is_road, points, pins, radius, count, projection,
                     exclusion_radius_m):
    candidates = [[i for i, location in enumerate(graph.points)
                   if haversine(*projection.position(location), point.latitude, point.longitude) <= radius + EPS]
                  for point in points]
    mandatory = next(i for i, point in enumerate(points) if point.mandatory)
    ordinary = [i for i, point in enumerate(points) if not point.mandatory]
    if count == 0:
        return (origin_id,), (), set()
    origin_conflicts = [(i, _distance(graph.points[origin_id], pins[i])) for i in ordinary
                        if _distance(graph.points[origin_id], pins[i]) < exclusion_radius_m]
    if origin_conflicts:
        details = "；".join(f"「{points[index].name}」局部几何距离 {distance:.2f} 米"
                           for index, distance in sorted(origin_conflicts, key=lambda item: item[1]))
        raise ValueError(f"起点落入未确认普通点的排除圈：{details}；"
                         f"当前设置要求至少 {exclusion_radius_m:.2f} 米"
                         f"（{APP_CHECKPOINT_RADIUS_M:g} 米打卡范围 + 本次位置浮动 + "
                         f"{GPS_ERROR_MARGIN_M:g} 米定位误差余量）。"
                         "请在未开始记录时调整起点并重新校准，或减小位置浮动后重新规划。")
    best = None
    failed_targets = set()
    for tail in permutations(ordinary, count - 1):
        order = (mandatory, *tail)
        records = {origin_id: (0.0, (origin_id,), ())}
        passed = set()
        for target in order:
            forbidden = [pin for i, pin in enumerate(pins) if i not in passed and i != target]
            adjacency = _adjacency(graph, forbidden,
                                   origin_id if passed and not origin_is_road else None,
                                   exclusion_radius_m=exclusion_radius_m)
            sources = {node: record[0] for node, record in records.items()
                       if all(_distance(graph.points[node], pin) >= exclusion_radius_m for pin in forbidden)}
            if not sources:
                failed_targets.add(target)
                records = {}
                break
            distances, previous, roots = _shortest(adjacency, sources)
            next_records = {}
            for node in candidates[target]:
                if node not in distances:
                    continue
                old = records[roots[node]]
                path = old[1] + _trace(previous, node)[1:]
                next_records[node] = (distances[node], path, (*old[2], (target, len(path) - 1)))
            records = next_records
            if not records:
                failed_targets.add(target)
                break
            passed.add(target)
        if records:
            record = min(records.values(), key=lambda item: item[0])
            if best is None or record[0] < best[0] - EPS:
                best = (*record, set(order))
    if best is None:
        names = "、".join(points[index].name for index in sorted(failed_targets))
        missing = [point.name for i, point in enumerate(points) if not candidates[i]]
        details = ("；以下点在打卡半径内没有安全候选位置：" + "、".join(missing)) if missing else ""
        raise ValueError(f"安全几何路径不可达，无法按计划到达打卡点「{names}」："
                         f"路径必须避开其他未确认点周围 {exclusion_radius_m:.2f} 米的排除圈，"
                         f"并保留 {CLEARANCE_M:g} 米障碍及校界净空{details}。"
                         "未退回直线；请核对点位、路网、起点和打卡数量。")
    return best[1], best[2], best[3]


def _road_walks(graph, adjacency):
    """Trace the faces of the noded road graph, including its outer perimeter.

    A bridge is visited once in each direction along the same face. This also
    produces a reversible itinerary for a tree of roads without a true cycle.
    """
    turns = {}
    for node, neighbors in enumerate(adjacency):
        def bearing(neighbor):
            dx, dy = _sub(graph.points[neighbor], graph.points[node])
            return math.atan2(dy, dx), neighbor

        ordered = sorted(neighbors, key=bearing)
        for index, neighbor in enumerate(ordered):
            turns[neighbor, node] = node, ordered[index - 1]
    visited = set()
    for start in sorted(turns):
        if start in visited:
            continue
        edge, walk = start, [start[0]]
        while edge not in visited:
            visited.add(edge)
            walk.append(edge[1])
            edge = turns[edge]
        yield tuple(walk)


def _walk_area(graph, walk):
    # Reversing a road on the return leg cancels its contribution to area.
    return abs(sum(_cross(graph.points[a], graph.points[b]) for a, b in zip(walk, walk[1:]))) / 2


def _road_circuits(graph, adjacency):
    for walk in _road_walks(graph, adjacency):
        yield walk
        # Retain the same perimeter without side trips as an alternative when
        # its roads are already sufficient. A two-edge excursion is not a ring.
        if len(set(walk[:-1])) == len(walk) - 1:
            continue
        path, indices = [], {}
        for node in walk:
            if node not in indices:
                indices[node] = len(path)
                path.append(node)
                continue
            index = indices[node]
            if len(path) - index >= 3:
                yield (*path[index:], node)
            for tail in path[index + 1:]:
                del indices[tail]
            del path[index + 1:]


def _walk_coverage(adjacency, walk, budget_m):
    remaining, new_distance = budget_m, 0.0
    visited = set()
    for a, b in zip(walk, walk[1:]):
        length = adjacency[a][b]
        key = (min(a, b), max(a, b))
        if key not in visited:
            new_distance += min(length, remaining)
            visited.add(key)
        remaining -= length
        if remaining <= EPS:
            break
    return new_distance


def _extension(graph, current, adjacency, remaining_m):
    distances, previous, _ = _shortest(adjacency, {current: 0.0})
    budget_m = remaining_m if remaining_m > EPS else math.inf
    best = None
    for face in _road_circuits(graph, adjacency):
        if face[0] not in distances:
            continue
        length = sum(adjacency[a][b] for a, b in zip(face, face[1:]))
        if length < MIN_EXTENSION_M:
            continue
        area = _walk_area(graph, face)
        unique = _walk_coverage(adjacency, face, math.inf)
        attach = min(face[:-1], key=lambda node: (distances[node], node))
        access = _trace(previous, attach)
        for circuit in (face[:-1], tuple(reversed(face[1:]))):
            for index, node in enumerate(circuit):
                if node != attach:
                    continue
                rotated = (*circuit[index:], *circuit[:index], attach)
                walk = (*access[:-1], *rotated, *reversed(access[:-1]))
                coverage = _walk_coverage(adjacency, walk, budget_m)
                rank = (round(coverage, 3), round(area, 2), -round(length - unique, 3),
                        round(unique, 3), -distances[attach])
                if best is None or rank > best[0]:
                    best = rank, walk
    if best is None:
        raise ValueError("没有可达的校园闭合补程路线：需要至少 40 米的安全道路行程，可沿断头路折返。")
    return best[1]


def _append_to_target(path, loop, target_m):
    """Consume the closed route by arc length and rotate it to the displayed endpoint."""
    remaining = target_m - _path_length(path)
    if remaining <= EPS:
        return path, loop
    while True:
        for index, (a, b) in enumerate(zip(loop, loop[1:])):
            length = haversine(*a, *b)
            if remaining > length + EPS:
                path.append(b)
                remaining -= length
                continue
            if remaining >= length - EPS:
                path.append(b)
                rotated = [*loop[index + 1:-1], *loop[:index + 1], b]
                return path, rotated
            # Linear interpolation stays on the original edge. Bisection makes
            # the spherical distance meet, rather than undershoot, the target.
            low, high = 0.0, 1.0
            for _ in range(45):
                fraction = (low + high) / 2
                point = (a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction)
                if haversine(*a, *point) < remaining:
                    low = fraction
                else:
                    high = fraction
            point = (a[0] + (b[0] - a[0]) * high, a[1] + (b[1] - a[1]) * high)
            path.append(point)
            rotated = [point, *loop[index + 1:-1], *loop[:index + 1], point]
            return path, rotated


def _road_component_options(graph, adjacency):
    """Classify road components for joining, preferring a true ring when available."""
    suitable, cyclic = set(), set()
    for walk in _road_walks(graph, adjacency):
        if sum(adjacency[a][b] for a, b in zip(walk, walk[1:])) >= MIN_EXTENSION_M:
            suitable.update(walk)
            if _walk_area(graph, walk) > EPS:
                cyclic.update(walk)
    _, _, roots = _shortest(adjacency, dict.fromkeys(suitable, 0.0))
    _, _, cycle_roots = _shortest(adjacency, dict.fromkeys(cyclic, 0.0))
    return set(cycle_roots), set(roots) - set(cycle_roots)


def _insert_road_point(graph, left, right, point):
    node = graph.node(point)
    if node not in (left, right):
        graph.edges[left].pop(right, None)
        graph.edges[right].pop(left, None)
        graph.edge(left, node)
        graph.edge(node, right)
        graph._adjacency_cache = {}
    return node


def _connect_real_road(visibility, current, roads, safety):
    """Prefer safe access to a road component with a ring, then a return route."""
    cycle_nodes, return_nodes = _road_component_options(roads, roads.edges)
    if not cycle_nodes and not return_nodes:
        raise ValueError("补里程需要至少 40 米的安全道路闭合行程，可沿断头路折返。")
    distances, previous, _ = _shortest(visibility.edges, {current: 0.0})
    best = None
    for usable in (cycle_nodes, return_nodes):
        road_edges = [(a, b) for a in sorted(usable) for b in roads.edges[a] if b > a and b in usable]
        if not road_edges:
            continue
        for node in sorted(distances, key=lambda item: (distances[item], item)):
            if best is not None and distances[node] > best[0] + EPS:
                break
            start = visibility.points[node]
            for left, right in road_edges:
                approach, _ = _project(start, roads.points[left], roads.points[right])
                cost = distances[node] + _distance(start, approach)
                if best is not None and cost >= best[0] - EPS:
                    continue
                if safety._segment_area(start, approach):
                    best = cost, node, left, right, approach
        if best is not None:
            break
    if best is None:
        raise ValueError("最后打卡位置无法在保留 2 米净空的情况下安全接入可用道路。")
    _, node, left, right, approach = best
    join = _insert_road_point(roads, left, right, approach)
    access = [visibility.points[index] for index in _trace(previous, node)]
    real = roads.points[join]
    if _distance(access[-1], real) > EPS:
        access.append(real)
    else:
        access[-1] = real
    return access, join


def _road_snap_nodes(graph, position, projection, limit=10.0):
    point = projection.xy(position)
    edges = [(left, right) for left, neighbors in enumerate(graph.edges)
             for right in neighbors if left < right]
    nodes = set()
    for left, right in edges:
        closest, _ = _project(point, graph.points[left], graph.points[right])
        if (haversine(*position, *projection.position(closest)) <= limit + EPS):
            nodes.add(_insert_road_point(graph, left, right, closest))
    return nodes


def _manual_intents(manual, points, radius, count):
    intents, unique = [], set()
    last = -1
    for index, position in enumerate(manual):
        near = sorted((haversine(*position, point.latitude, point.longitude), i)
                      for i, point in enumerate(points))
        target = near[0][1] if near[0][0] <= radius else None
        if target is not None and len(near) > 1 and near[1][0] <= radius and near[1][0] - near[0][0] < 1.0:
            raise ValueError(f"手动第 {index + 1} 点同时靠近多个打卡点，请更明确地点选目标。")
        first = target is not None and target not in unique
        intents.append((target, first))
        if first:
            unique.add(target)
            last = index
    missing = []
    if count and not any(points[index].mandatory for index in unique):
        missing.append("缺少必经点「" + next(point.name for point in points if point.mandatory) + "」")
    if len(unique) < count:
        label = "普通打卡点" if any(points[index].mandatory for index in unique) else "独立打卡点"
        missing.append(f"还缺 {count - len(unique)} 个{label}（当前 {len(unique)}/{count}）")
    if missing:
        raise ValueError("手动路线未满足打卡要求：" + "；".join(missing) + "。请在手动点中依次选择所需校准点。")
    return intents, last if count else -1


def _add_visible_point(graph, position, safety):
    point = safety.projection.xy(position)
    if not safety._contains_area(point):
        raise ValueError("控制点位于障碍、校界外或 2 米净空内")
    old_length = len(graph.points)
    node = graph.node(point)
    if node == old_length:
        for other in range(old_length):
            if safety._segment_area(graph.points[other], point):
                graph.edge(node, other)
        graph._adjacency_cache = {}
    return node


def _manual_checkpoint_path(graph, origin_id, origin_is_road, points, pins, radius, manual,
                            intents, last, safety, mode, exclusion_radius_m):
    if last < 0:
        return (origin_id,), (), set(), ()
    candidates = [[node for node, location in enumerate(graph.points)
                   if haversine(*safety.projection.position(location), point.latitude, point.longitude) <= radius + EPS]
                  for point in points]
    controls = {}
    for index in range(last + 1):
        target, first = intents[index]
        if target is not None:
            continue
        try:
            controls[index] = (_road_snap_nodes(graph, manual[index], safety.projection)
                               if mode == "roads_only" else {_add_visible_point(graph, manual[index], safety)})
        except ValueError as exc:
            raise ValueError(f"手动第 {index + 1} 个控制点无效：{exc}。") from None
        if not controls[index]:
            raise ValueError(f"手动第 {index + 1} 点离安全道路超过 10 米，无法沿路解析该控制点。")
    # Node insertions above can change the graph but preserve the original IDs.
    records = {origin_id: (0.0, (origin_id,), (), ())}
    passed = set()
    for index in range(last + 1):
        target, first = intents[index]
        expected = next((intents[j][0] for j in range(index, last + 1) if intents[j][1]), None)
        forbidden = [pin for i, pin in enumerate(pins) if i not in passed and i != expected]
        adjacency = _adjacency(graph, forbidden,
                               origin_id if index and not origin_is_road else None,
                               exclusion_radius_m=exclusion_radius_m)
        sources = {node: record[0] for node, record in records.items()
                   if all(_distance(graph.points[node], pin) >= exclusion_radius_m for pin in forbidden)}
        if not sources:
            names = "、".join(points[i].name for i, pin in enumerate(pins) if i != expected and i not in passed
                             and any(_distance(graph.points[node], pin) < exclusion_radius_m for node in records))
            raise ValueError(f"手动第 {index + 1} 段起点落入其他未确认点「{names}」的 {exclusion_radius_m:g} 米排除圈。")
        distances, previous, roots = _shortest(adjacency, sources)
        possible = candidates[target] if target is not None else controls[index]
        next_records = {}
        for node in possible:
            if node not in distances:
                continue
            old = records[roots[node]]
            path = old[1] + _trace(previous, node)[1:]
            stops = (*old[2], (target, len(path) - 1)) if first else old[2]
            resolved = (*old[3], (index, len(path) - 1, points[target].name if first else None, "checkpoint"))
            next_records[node] = distances[node], path, stops, resolved
        if not next_records:
            label = points[target].name if target is not None else f"控制点 {index + 1}"
            raise ValueError(f"手动第 {index + 1} 点「{label}」不可达；保留 2 米净空和其他未确认点 {exclusion_radius_m:g} 米排除圈，未改顺序或退回直线。")
        records = next_records
        if first:
            passed.add(target)
    best = min(records.values(), key=lambda record: record[0])
    return best[1], best[2], passed, best[3]


def plan_road_route(prepared_route, road_network_path, count=3, target_m=2050,
                    checkpoint_radius_m=20, mode="obstacle_avoidance", jitter_m=3.0,
                    planning_method="automatic", manual_waypoints=()) -> RoadPlan:
    """Plan reviewed campus geometry without a straight-line fallback.

    roads_only splits planar road intersections and follows road edges.
    obstacle_avoidance uses a visibility graph inside the campus polygon; open
    space is allowed, but complete segments must avoid building/obstacle interiors.
    Neither mode models bridges, doors, entrances or unpublished map changes.
    """
    mode = _mode(mode)
    if type(count) is not int or not 0 <= count <= 5:
        raise ValueError("count must be an integer from 0 to 5")
    target_m = _number(target_m, "target_m", 1, 100000)
    radius = _number(checkpoint_radius_m, "checkpoint_radius_m", 1, 30)
    jitter_m = _number(jitter_m, "jitter_m", 0, MAX_JITTER_M)
    if planning_method not in ("automatic", "manual"):
        raise ValueError("规划方式必须为 automatic 或 manual。")
    if not isinstance(manual_waypoints, (tuple, list)) or len(manual_waypoints) > 64:
        raise ValueError("手动点必须为经纬度列表，最多 64 个点。")
    manual = tuple(_position(point) for point in manual_waypoints)
    if planning_method == "manual" and not manual:
        raise ValueError("手动规划需要至少 1 个点；校准起点已作为隐含起点。")
    exclusion_radius_m = APP_CHECKPOINT_RADIUS_M + jitter_m + GPS_ERROR_MARGIN_M
    origin = _position(prepared_route.origin)
    points = tuple(prepared_route.points)
    if len(points) != 5 or sum(bool(point.mandatory) for point in points) != 1:
        raise ValueError("prepared route needs one mandatory and four ordinary checkpoints")
    intents, last_manual_checkpoint = (_manual_intents(manual, points, radius, count)
                                       if planning_method == "manual" else ((), -1))
    metadata, geometry, _, fingerprint = _load_network(road_network_path, origin)
    geometry = dict(geometry, clearance_m=CLEARANCE_M)
    safety = RoadSafety(origin, geometry, mode)
    if not safety.contains_safe(origin, "obstacle_avoidance"):
        raise ValueError("起点位于校界外、障碍内或距障碍/校界不足 2 米；请调整起点后重新校准。")
    pins = [safety.projection.xy((point.latitude, point.longitude)) for point in points]
    roads, road_origin, road_origin_is_road, _, warnings = _road_graph(
        safety, pins, radius, connect_origin=mode == "roads_only")
    if mode == "roads_only":
        graph, origin_id, origin_is_road = roads, road_origin, road_origin_is_road
    else:
        graph, origin_id, origin_is_road, _, _ = _visibility_graph(safety, pins, radius)
    geometry = dict(geometry,
                    road_tolerance_m=jitter_m, max_jitter_m=jitter_m, jitter_sector_degrees=50,
                    checkpoint_exclusion_radius_m=exclusion_radius_m)
    if planning_method == "manual":
        path_nodes, stops, selected, resolved_indices = _manual_checkpoint_path(
            graph, origin_id, origin_is_road, points, pins, radius, manual, intents,
            last_manual_checkpoint, safety, mode, exclusion_radius_m)
    else:
        path_nodes, stops, selected = _checkpoint_path(graph, origin_id, origin_is_road,
                                                      points, pins, radius, count, safety.projection,
                                                      exclusion_radius_m)
        resolved_indices = ()
    path = [safety.projection.position(graph.points[node]) for node in path_nodes]
    road_adjacency = _adjacency(roads, (), None if road_origin_is_road else road_origin,
                                exclusion_radius_m=exclusion_radius_m)
    if mode == "obstacle_avoidance":
        join_access, current_road = _connect_real_road(graph, path_nodes[-1], roads, safety)
        road_adjacency = roads.edges  # Joining may split the selected edge.
        positions = [safety.projection.position(point) for point in join_access]
        path[-1] = positions[0]
        path.extend(positions[1:])
        join_index = len(path) - 1
    else:
        current_road = path_nodes[-1]
        if not origin_is_road and current_road == origin_id:
            cycle_nodes, return_nodes = _road_component_options(roads, road_adjacency)
            eligible = [node for node in roads.edges[origin_id] if node in cycle_nodes]
            if not eligible:
                eligible = [node for node in roads.edges[origin_id] if node in return_nodes]
            if not eligible:
                raise ValueError("起点的安全短连接没有接到可用的补距道路。")
            current_road = min(eligible, key=lambda node: (roads.edges[origin_id][node], node))
            path.append(safety.projection.position(roads.points[current_road]))
        join_index = 0 if origin_is_road else 1
    join_position = path[join_index]
    join_distance = _path_length(path[:join_index + 1])
    resolved_indices = list(resolved_indices)
    if planning_method == "manual":
        for index in range(last_manual_checkpoint + 1, len(manual)):
            candidates = _road_snap_nodes(roads, manual[index], safety.projection)
            distances, previous, _ = _shortest(road_adjacency, {current_road: 0.0})
            reachable = [node for node in candidates if node in distances]
            if not reachable:
                raise ValueError(f"手动第 {index + 1} 点在打卡完成后离可达安全道路超过 10 米；"
                                 "后续手动路线必须沿道路，请调整该点，不能走空地捷径。")
            node = min(reachable, key=lambda item: (distances[item], item))
            path.extend(safety.projection.position(roads.points[item]) for item in _trace(previous, node)[1:])
            current_road = node
            resolved_indices.append((index, len(path) - 1, None, "road"))
    checkpoints = []
    for index, path_index in stops:
        point, approach = points[index], path[path_index]
        checkpoints.append(RoadCheckpoint(point.name, point.mandatory, point.latitude, point.longitude,
                                           *approach, path_index, _path_length(path[:path_index + 1])))
    checkpoint_distance = checkpoints[-1].distance_m if checkpoints else 0.0
    route_nodes = _extension(roads, current_road, road_adjacency, target_m - _path_length(path))
    loop = [safety.projection.position(roads.points[node]) for node in route_nodes]
    path, loop = _append_to_target(path, loop, target_m)
    resolved = tuple(ResolvedWaypoint(index, *manual[index], *path[path_index], path_index,
                                      _path_length(path[:path_index + 1]), checkpoint_name, phase)
                     for index, path_index, checkpoint_name, phase in resolved_indices)
    warnings.extend(("展示距离是几何估计，结束仍以 App 实读里程与打卡确认为准。",
                     f"未确认点周围保留 {exclusion_radius_m:g} 米排除圈（35 米加本次浮动和定位误差余量），避免提前触发其他打卡。",
                     "与建筑、灰色障碍和校界保留 2 米余量；地图遗漏、围栏及临时封路仍需现场确认。",
                     "打卡完成后先安全接入可达道路，补里程和备用延长路线均沿道路。",
                     "优先覆盖更多道路和较大的闭环，必要时沿断头路原路折返。",
                     "所有计划打卡已确认后，沿路可能经过未选点；App 打卡计数仍可继续增加。"))
    prepared_fingerprint = hashlib.sha256(prepared_route.to_json().encode("utf-8")).hexdigest()
    metadata = dict(metadata, network_path=str(Path(road_network_path).resolve()),
                    network_sha256=fingerprint, prepared_route_sha256=prepared_fingerprint,
                    mode=mode, jitter_m=jitter_m, clearance_m=CLEARANCE_M,
                    checkpoint_exclusion_radius_m=exclusion_radius_m,
                    planning_method=planning_method, manual_waypoints=manual,
                    mileage_mode="roads_only")
    result = RoadPlan(origin, tuple(path), tuple(checkpoints), tuple(loop), target_m,
                      _path_length(path), checkpoint_distance, metadata, tuple(warnings), mode,
                      geometry, fingerprint, prepared_fingerprint, count, radius,
                      road_join_path_index=join_index, road_join_distance_m=join_distance,
                      road_join_position=join_position, planning_method=planning_method,
                      manual_waypoints=manual, resolved_waypoints=resolved, jitter_m=jitter_m)
    _validate_plan(result)
    return result
