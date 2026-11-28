"""Pure progress tracking for a previously prepared 运动世界 route.

Coordinates can provide a target's geometric distance; arrival alone never
confirms a checkpoint. Only a new app counter observed near the expected point
advances the plan. This module does not communicate with a device.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from campus_state import RunState
from lepao.geo import haversine, meters_per_degree


PASS_CONFIRM_RADIUS_M = 35.0


def _coordinate(position):
    try:
        latitude, longitude = position
        latitude, longitude = float(latitude), float(longitude)
    except (TypeError, ValueError) as exc:
        raise ValueError("position must be a (latitude, longitude) pair") from exc
    if not (math.isfinite(latitude) and math.isfinite(longitude)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("position must contain finite geographic coordinates")
    return latitude, longitude


def _metric(value, name):
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("运动世界状态中的%s无效" % name) from exc
    if not math.isfinite(result) or result < 0:
        raise RuntimeError("运动世界状态中的%s无效" % name)
    return result


class RouteFollower:
    def __init__(self, route, count=3, mandatory_needed=1, road_plan=None):
        minimum = 0 if road_plan is not None else 1
        if isinstance(count, bool) or not isinstance(count, int) or not minimum <= count <= 5:
            raise ValueError("count must be an integer from %d to 5" % minimum)
        if isinstance(mandatory_needed, bool) or mandatory_needed not in (0, 1):
            raise ValueError("mandatory_needed must be 0 or 1")
        if mandatory_needed > count:
            raise ValueError("mandatory_needed cannot exceed count")
        _coordinate(route.origin)
        self.route = route
        self.count = count
        self.mandatory_needed = mandatory_needed
        self.road_plan = road_plan
        self.manual = road_plan is not None and getattr(road_plan, "planning_method", "automatic") == "manual"
        self._plan = tuple(road_plan.checkpoints) if road_plan is not None else tuple(route.plan(count=count))
        if (not count <= len(self._plan) <= 5 if self.manual else len(self._plan) != count):
            raise ValueError("prepared route did not provide the requested number of points")
        if len({point.name for point in self._plan}) != len(self._plan):
            raise ValueError("prepared route checkpoint names must be unique")
        for point in self._plan:
            _coordinate((point.latitude, point.longitude))
        self.mandatory_total = sum(bool(point.mandatory) for point in route.points)
        mandatory_planned = any(point.mandatory for point in self._plan) if self.manual else bool(self._plan and self._plan[0].mandatory)
        if mandatory_needed and (self.mandatory_total < mandatory_needed or not mandatory_planned):
            raise ValueError("prepared route must begin with the required mandatory point")
        self._cursor = 0
        self._confirmed = []
        self._last_counter = None
        self._last_distance = None
        self._last_elapsed = None
        self.mandatory_punched = 0

    @property
    def current_target(self):
        return self._plan[self._cursor] if self._cursor < len(self._plan) else None

    @property
    def complete(self):
        return self.current_target is None

    @property
    def confirmed_points(self):
        """Only points confirmed by an app increment near their coordinates."""
        return tuple(self._confirmed)

    def update(self, state: RunState, position) -> RunState:
        position = _coordinate(position)
        distance = _metric(state.distance_m, "里程")
        elapsed = _metric(state.elapsed_s, "用时")
        counter_value = _metric(state.punched, "打卡计数")
        if isinstance(state.punched, bool) or not counter_value.is_integer():
            raise RuntimeError("运动世界打卡计数必须是非负整数")
        counter = int(counter_value)

        if self._last_counter is None:
            if counter != 0:
                raise RuntimeError("路线跟随必须从打卡计数0开始，不能推断已有记录的点位进度")
        else:
            if distance < self._last_distance or elapsed < self._last_elapsed:
                raise RuntimeError("运动世界里程或用时回退，可能已切换到新记录；请重新准备路线")
            if counter < self._last_counter:
                raise RuntimeError("运动世界打卡计数回退，不能继续沿用此前的点位进度")
            increment = counter - self._last_counter
            if self.road_plan is not None and not self.complete and increment:
                if increment != 1:
                    raise RuntimeError("运动世界打卡计数跳变，无法确认经过的是哪个点位")
                confirmed_names = {point.name for point in self._confirmed}
                nearby = [point for point in self.route.points if point.name not in confirmed_names
                          and haversine(*position, point.latitude, point.longitude) <= PASS_CONFIRM_RADIUS_M]
                if len(nearby) != 1:
                    raise RuntimeError("打卡计数增加时无法唯一匹配 35 米内未确认点位，已停止道路执行")
                target = nearby[0]
                if (self.manual and target.name != self.current_target.name
                        and any(point.name == target.name for point in self._plan)):
                    raise RuntimeError("手动路线打卡顺序与计划不一致，已停止；不能跳过尚未确认的手动打卡点")
                self._confirmed.append(target)
                if target.mandatory:
                    self.mandatory_punched += 1
                confirmed_names.add(target.name)
                while self._cursor < len(self._plan) and self._plan[self._cursor].name in confirmed_names:
                    self._cursor += 1
                if not self.manual and counter >= self.count and self.mandatory_punched >= self.mandatory_needed:
                    self._cursor = len(self._plan)
            elif not self.complete and increment:
                if increment != 1:
                    raise RuntimeError("运动世界打卡计数跳变，无法确认经过的是哪个点位")
                target = self.current_target
                target_distance = haversine(*position, target.latitude, target.longitude)
                if target_distance > PASS_CONFIRM_RADIUS_M:
                    raise RuntimeError("打卡计数增加时距预期点位“%s”仍有%.1f米，已停止匹配进度"
                                       % (target.name, target_distance))
                self._confirmed.append(target)
                self._cursor += 1
                if target.mandatory:
                    self.mandatory_punched += 1
        self._last_counter = counter
        self._last_distance = distance
        self._last_elapsed = elapsed

        target = self.current_target
        state.cp_name = target.name if target is not None else ""
        state.cp_dist_m = haversine(*position, target.latitude, target.longitude) if target is not None else None
        state.mandatory_punched = self.mandatory_punched
        state.mandatory_total = self.mandatory_total
        return state

    def bearing(self, position):
        """Initial geographic bearing: north=0°, east=90°; None at the target."""
        latitude, longitude = _coordinate(position)
        target = self.current_target
        if target is None or haversine(latitude, longitude, target.latitude, target.longitude) < 0.01:
            return None
        lat1, lat2 = math.radians(latitude), math.radians(target.latitude)
        delta_longitude = math.radians(target.longitude - longitude)
        east = math.sin(delta_longitude) * math.cos(lat2)
        north = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta_longitude)
        return math.degrees(math.atan2(east, north)) % 360.0


@dataclass(frozen=True)
class RoadStep:
    position: tuple[float, float]
    north_unit: float
    east_unit: float
    distance_m: float
    remaining_m: float


class RoadPolylineCursor:
    """Consume arc length through every vertex; never replace bends by a chord.

    Returned positions include all crossed vertices and the final interpolated
    point. The fixed extension loop begins exactly where the main path ends.
    This class tracks ideal progress only, independently from output jitter or
    the App's measured mileage.
    """
    def __init__(self, plan):
        self.plan = plan
        self.path = tuple(_coordinate(point) for point in plan.path)
        self.extension = tuple(_coordinate(point) for point in plan.extension_loop)
        if len(self.path) < 2 or len(self.extension) < 3:
            raise ValueError("road plan needs a path and a closed extension loop")
        if (haversine(*self.path[0], *_coordinate(plan.origin)) > .01
                or haversine(*self.path[-1], *self.extension[0]) > .01
                or haversine(*self.extension[0], *self.extension[-1]) > .01):
            raise ValueError("road plan path and extension loop must join without a connector")
        self._main_lengths = self._lengths(self.path)
        self._loop_lengths = self._lengths(self.extension)
        if sum(self._loop_lengths) <= .01:
            raise ValueError("extension loop must have positive length")
        cumulative = [0.0]
        for distance in self._main_lengths:
            cumulative.append(cumulative[-1] + distance)
        last = -1.0
        for stop in plan.checkpoints:
            index = stop.path_index
            distance = _metric(stop.distance_m, "道路停留位置")
            if type(index) is not int or not 0 <= index < len(self.path):
                raise ValueError("checkpoint path_index is outside the road path")
            if (abs(distance - cumulative[index]) > .2
                    or distance < last
                    or haversine(*self.path[index], stop.approach_latitude, stop.approach_longitude) > .1):
                raise ValueError("checkpoint stop does not match its road arc length")
            last = distance
        self.position = self.path[0]
        self.distance_m = 0.0
        self.on_extension = False
        self.extension_laps = 0
        self._segment = 0
        self._offset_m = 0.0
        self.last_steps = ()

    @staticmethod
    def _lengths(path):
        return tuple(haversine(*left, *right) for left, right in zip(path, path[1:]))

    def advance(self, meters, *, stop_at=None):
        meters = _metric(meters, "道路步进距离")
        if stop_at is not None:
            meters = min(meters, max(0.0, _metric(stop_at, "道路停留位置") - self.distance_m))
        positions = []
        steps = []
        while meters > 1e-8:
            path = self.extension if self.on_extension else self.path
            lengths = self._loop_lengths if self.on_extension else self._main_lengths
            if self._segment >= len(lengths):
                if self.on_extension:
                    self.extension_laps += 1
                self.on_extension = True
                self._segment = 0
                self._offset_m = 0.0
                continue
            length = lengths[self._segment]
            remaining = length - self._offset_m
            if remaining <= 1e-8:
                self._segment += 1
                self._offset_m = 0.0
                continue
            consumed = min(meters, remaining)
            self._offset_m += consumed
            self.distance_m += consumed
            meters -= consumed
            start, end = path[self._segment:self._segment + 2]
            mlat, mlon = meters_per_degree(start[0])
            north, east = (end[0] - start[0]) * mlat, (end[1] - start[1]) * mlon
            norm = math.hypot(north, east)
            fraction = min(1.0, self._offset_m / length)
            self.position = tuple(left + (right - left) * fraction for left, right in zip(start, end))
            if consumed >= remaining - 1e-8:
                self.position = end
                self._segment += 1
                self._offset_m = 0.0
            positions.append(self.position)
            steps.append(RoadStep(self.position, north / norm, east / norm,
                                  self.distance_m, max(0.0, remaining - consumed)))
        self.last_steps = tuple(steps)
        return tuple(positions)
