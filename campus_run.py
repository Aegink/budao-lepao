# -*- coding: utf-8 -*-
"""Campus-running controller with explicit route and sensor settings.

Distance, pace and checkpoint goals are command-line parameters; the example
map does not describe any actual campus or its rules. Sports World uses a
calibrated checkpoint map and a complete offline path, followed by verified
App counters and real distance/time readings. GPS and sensor output begin only
after those readings are ready. Shake remains the default sensor channel;
Android data injection is an explicit option with owned-session restoration.

Read-only checks, route preparation, offline geometry replay and the finite
non-recording sensor test are separate actions. Automatic start/finish require
their respective flags, and a stopped controller does not itself end an App
record. Sensor delivery is distinct from the App's measured step count.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "assistant"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "assistant", "src"))

from lepao.geo import haversine, meters_per_degree, offset_meters  # noqa: E402
from lepao.mumu import MuMuLocationClient, discover_mumu # noqa: E402
from lepao.sensors import StepFeeder, cadence_capability, cadence_metadata, validate_cadence_request  # noqa: E402

from campus_state import RunState, read_run_xml          # noqa: E402
from screen_state import ScreenReader, read_screen_state  # noqa: E402
from app_profiles import APP_KEYS, LEPAO_KEY, SPORTS_WORLD_KEY, get_app_profile  # noqa: E402
from sports_world import FinishPendingError, SportsWorldController, SportsWorldReader  # noqa: E402
from sports_world_follow import RoadPolylineCursor, RouteFollower  # noqa: E402
from sports_world_route import PreparedRoute  # noqa: E402

MANAGER = r"D:\Program Files\Netease\MuMu\nx_main\MuMuManager.exe"

PACE_MIN_S = 180.0
PACE_MAX_S = 480.0
V_MIN, V_MAX = 2.30, 4.40

PROBE_M = 20.0
STEP_MAX_M = 60.0
CP_ARRIVE_M = 20.0
CP_DWELL_S = 12.0
READ_INTERVAL_S = 0.5
STATE_MISSING_TIMEOUT_S = 15.0
STARTUP_METRICS_TIMEOUT_S = 60.0
STARTUP_LOG_INTERVAL_S = 5.0
DEFAULT_ROAD_NETWORK = Path(__file__).resolve().parent / "data" / "campus-example.geojson"
SENSOR_MODES = ("android-di", "shake")
ROAD_START_TOLERANCE_M = 2.0
ROAD_POSITION_TOLERANCE_M = 15.0
LAST_ERROR = None


_PARENT_INPUT_WATCHES = set()
_PARENT_INPUT_LOCK = threading.Lock()


def _read_parent_pipe(descriptor, stopping):
    """Poll a raw descriptor without holding a Python buffered-stream lock."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        handle = msvcrt.get_osfhandle(descriptor)
        peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
        peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                         ctypes.POINTER(wintypes.DWORD))
        peek.restype = wintypes.BOOL
        while not stopping.is_set():
            available = wintypes.DWORD()
            # False includes a broken parent pipe. A failed monitor requests
            # cancellation rather than allowing an unattended task to continue.
            if not peek(handle, None, 0, None, ctypes.byref(available), None):
                return
            if available.value:
                if not os.read(descriptor, min(4096, available.value)):
                    return
            else:
                stopping.wait(0.05)
    else:
        import select

        while not stopping.is_set():
            ready, _, _ = select.select([descriptor], [], [], 0.05)
            if ready and not os.read(descriptor, 4096):
                return


class _ParentInputWatch(threading.Event):
    """EOF cancellation event with bounded, explicit monitor cleanup."""

    def __init__(self, descriptor=None):
        super().__init__()
        self._descriptor = descriptor
        self._stopping = threading.Event()
        self._thread = None
        if descriptor is None:
            self.set()
            return
        self._thread = threading.Thread(target=self._watch, daemon=True,
                                        name="console-parent-watch")
        with _PARENT_INPUT_LOCK:
            _PARENT_INPUT_WATCHES.add(self)
        try:
            self._thread.start()
        except BaseException:
            with _PARENT_INPUT_LOCK:
                _PARENT_INPUT_WATCHES.discard(self)
            os.close(descriptor)
            self.set()
            raise

    def _watch(self):
        try:
            _read_parent_pipe(self._descriptor, self._stopping)
        except (OSError, ValueError):
            pass
        finally:
            # Only the monitor thread closes its duplicated descriptor. Closing
            # a descriptor from another thread while CRT read is blocked can
            # itself block on Windows, so close() only signals and joins.
            try:
                os.close(self._descriptor)
            except OSError:
                pass
            self.set()
            with _PARENT_INPUT_LOCK:
                _PARENT_INPUT_WATCHES.discard(self)

    def close(self):
        self._stopping.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=0.5)
            except RuntimeError:
                # A late interpreter shutdown may no longer allow joins. The
                # daemon uses raw OS I/O, never sys.stdin's buffered lock.
                pass


def _close_parent_input_watches():
    with _PARENT_INPUT_LOCK:
        watches = tuple(_PARENT_INPUT_WATCHES)
    for watch in watches:
        watch.close()


atexit.register(_close_parent_input_watches)


def _watch_parent_input(stream=None):
    """Watch the WebUI's stdin pipe; EOF or monitor failure requests stop.

    Duplicate the underlying descriptor before starting the monitor. It never
    calls BufferedReader.read(), preventing _enter_buffered_busy at shutdown.
    Inputs without a usable descriptor fail closed immediately.
    """
    source = getattr(sys.stdin, "buffer", sys.stdin) if stream is None else stream
    try:
        descriptor = os.dup(source.fileno())
    except (AttributeError, OSError, TypeError, ValueError):
        return _ParentInputWatch()
    return _ParentInputWatch(descriptor)


class StateWatcher(threading.Thread):
    """后台持续读取跑步页，主循环只取最新快照。"""

    def __init__(self, read_fn, interval=READ_INTERVAL_S, invalidate_on_miss=False):
        super().__init__(daemon=True)
        self.read_fn = read_fn
        self.interval = interval
        self.invalidate_on_miss = invalidate_on_miss
        self.latest = None
        self.stamp = 0.0
        self.fatal = None
        self._stop = threading.Event()

    def run(self):
        misses = 0
        while not self._stop.is_set():
            shot_at = time.monotonic()
            try:
                st = self.read_fn()
            except Exception as exc:
                st = None
                self.fatal = "%s: %s" % (type(exc).__name__, exc) if misses >= 4 else None
            if st is not None:
                self.latest, self.stamp = st, shot_at
                misses = 0
            else:
                if self.invalidate_on_miss:
                    self.latest = None
                misses += 1
                if misses >= 12 and self.fatal:
                    return
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()

    def wait_fresh(self, since: float, timeout: float = 10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.stamp >= since and self.latest is not None:
                return self.latest
            if self.fatal:
                raise RuntimeError("界面读取失败：%s" % self.fatal)
            time.sleep(0.2)
        return self.latest


class CampusRunner:
    def __init__(self, client, pace_min_km: float, target_km: float, cp_needed: int,
                 log=lambda s: print(s, flush=True), watcher: bool = True, source: str = "screen",
                 auto_start: bool = False, auto_finish: bool = False,
                 start_lat: float | None = None, start_lon: float | None = None,
                 adb_serial: str | None = None, app: str = LEPAO_KEY,
                 mandatory_needed: int | None = None, route=None, stop_requested=None,
                 console_state: bool = False, road_plan=None, jitter_m: float = 3.0,
                 legacy_simulation: bool = False, cadence_spm: int | None = 130,
                 sensor_mode: str = "shake"):
        self.app = get_app_profile(app)
        self.stop_requested = stop_requested
        self._check_cancel()
        self.cadence_spm = validate_cadence_request(cadence_spm)
        self.sensor_mode = validate_sensor_mode(sensor_mode)
        if app == SPORTS_WORLD_KEY and source != "screen":
            raise ValueError("运动世界需使用截图/界面读取，不支持乐跑 XML 仿真源")
        if app == SPORTS_WORLD_KEY and not legacy_simulation and (road_plan is None or route is None):
            raise ValueError("运动世界真实执行必须提供已校准五点与离线道路规划，不能降级为点位直连")
        if road_plan is not None and app != SPORTS_WORLD_KEY:
            raise ValueError("道路规划仅适用于运动世界")
        if isinstance(jitter_m, bool) or not isinstance(jitter_m, (int, float)) or not math.isfinite(jitter_m) or not 0 <= jitter_m <= 3:
            raise ValueError("GPS 浮动必须为 0～3 米的有限数字")
        self.c = client
        self.log = log
        self.console_state = console_state
        self._console_state_at = None
        self.target_pace_s = max(PACE_MIN_S + 30, min(PACE_MAX_S - 30, pace_min_km * 60.0))
        self.base_v = 1000.0 / self.target_pace_s
        self.v = self.base_v
        self.target_km = target_km
        self.cp_needed = cp_needed
        self.mandatory_needed = (1 if app == SPORTS_WORLD_KEY and cp_needed > 0 else 0) if mandatory_needed is None else mandatory_needed
        self.sports_route = route
        if route is not None and app != SPORTS_WORLD_KEY:
            raise ValueError("地图校准路线仅适用于运动世界")
        self.road_plan = road_plan
        self.road_cursor = RoadPolylineCursor(road_plan) if road_plan is not None else None
        self.road_safety = road_plan.safety if road_plan is not None else None
        self.road_only_safety = road_plan.road_safety if road_plan is not None else None
        self._road_join_distance_m = self._validated_road_join(road_plan) if road_plan is not None else None
        self.jitter_m = min(float(jitter_m), float(road_plan.jitter_m)) if road_plan is not None else 0.0
        self._road_move_limit = None
        self._last_output_fix = None
        self.route_follower = RouteFollower(route, count=cp_needed, mandatory_needed=self.mandatory_needed,
                                            road_plan=road_plan) if route is not None else None
        self._cruise_route_index = 0
        self.punched = 0
        self.source = source
        self._recording_seen = False
        self._missing_state_since = None
        self.auto_start = auto_start
        self.auto_finish = auto_finish
        reader_type = SportsWorldReader if app == SPORTS_WORLD_KEY else ScreenReader
        reader_args = {"client": client} if app == SPORTS_WORLD_KEY else {}
        self.reader = reader_type(
            adb_path=getattr(client, "adb_path", None),
            serial=adb_serial,
            **reader_args,
        ) if source == "screen" else None
        self.app_controller = SportsWorldController(client, self.reader, log=log, stop_requested=stop_requested) if app == SPORTS_WORLD_KEY else None

        # 默认校园田径场起点 (支持参数传入或环境变量，默认提供示例坐标)
        def_lat = start_lat if start_lat is not None else float(os.environ.get("LEPAO_START_LAT", "31.638994"))
        def_lon = start_lon if start_lon is not None else float(os.environ.get("LEPAO_START_LON", "118.896724"))
        self.default_start = (def_lat, def_lon)
        already_in_run = False
        if source == "screen":
            try:
                top_lines = [l for l in client.adb_shell("dumpsys", "activity", "activities").splitlines()
                             if "topResumedActivity" in l or "mResumedActivity" in l]
                already_in_run = self.app.is_run_activity("\n".join(top_lines))
            except Exception:
                pass
        if source == "screen" and not already_in_run and app == LEPAO_KEY:
            client.set_wgs84(*self.default_start)
            self.lat, self.lon = self.default_start
        else:
            fix = client.gps_status().get("location")
            if app == SPORTS_WORLD_KEY and fix is None:
                if start_lat is None or start_lon is None:
                    raise RuntimeError("运动世界尚无 GPS 定位，请先在 App 获取定位，或同时指定 --start-lat 和 --start-lon")
                fix = (start_lat, start_lon)
            fix = fix or self.default_start
            self.lat, self.lon = fix
            if app == SPORTS_WORLD_KEY:
                self.default_start = fix
                if route is not None:
                    if self.road_cursor is not None:
                        if haversine(*fix, *self.road_cursor.position) > ROAD_START_TOLERANCE_M:
                            raise RuntimeError("当前位置偏离道路计划起点，请重新校准并规划；不会直线移动到旧起点")
                        self._last_output_fix = tuple(fix)
                        self.lat, self.lon = self.road_cursor.position
                    elif haversine(*fix, *route.origin) > 35:
                        raise RuntimeError("当前位置已离开路线校准起点，请在校园跑准备页重新执行 --prepare-route")
        self.bearing = 0.0
        self.last = time.monotonic()
        self.cruise_heading = 0.0
        self.cruise_left = 120.0
        self.feeder = make_sensor_feeder(client, self.sensor_mode,
                                         cadence=self._cadence_setting()["requested_spm"],
                                         logger=log, adb_path=getattr(client, "adb_path", None),
                                         serial=adb_serial, stop_requested=stop_requested)
        self.watcher = StateWatcher(self._read, invalidate_on_miss=app == SPORTS_WORLD_KEY) if watcher else None

    # ---------- 状态 ----------
    def _check_cancel(self):
        stop_requested = getattr(self, "stop_requested", None)
        if stop_requested is not None and stop_requested():
            raise KeyboardInterrupt("控制台请求停止任务")
        feeder = getattr(self, "feeder", None)
        fatal = getattr(feeder, "fatal_error", None)
        if isinstance(fatal, BaseException):
            raise RuntimeError("步频注入已停止，禁止继续移动：%s" % fatal) from fatal
        if isinstance(fatal, str) and fatal.strip():
            raise RuntimeError("步频注入已停止，禁止继续移动：%s" % fatal)

    def _stop_outputs(self):
        if getattr(self, "_outputs_stop_attempted", False):
            failure = getattr(self, "_outputs_stop_error", None)
            if failure is not None:
                raise failure
            return
        self._outputs_stop_attempted = True
        try:
            try:
                if self.watcher is not None:
                    self.watcher.stop()
            finally:
                self.feeder.stop()
        except BaseException as exc:
            # Nested recording/main finally blocks must preserve the first
            # failure and must not start a second full restoration timeout.
            self._outputs_stop_error = exc
            raise
        self._outputs_stopped = True

    def _checkpoints_satisfied(self, st):
        if max(self.punched, st.punched) < self.cp_needed:
            return False
        if self.app.key == SPORTS_WORLD_KEY and self.mandatory_needed:
            if st.mandatory_punched is None or st.mandatory_punched < self.mandatory_needed:
                return False
        plan = getattr(self, "road_plan", None)
        if plan is not None and plan.planning_method == "manual" and not self.route_follower.complete:
            return False
        return True

    def _road_completion_ready(self):
        if self.road_plan is None:
            return True
        return self.road_cursor.distance_m >= self.road_plan.planned_distance_m - 1e-6

    def _require_checkpoint_distance(self, st):
        if (self.app.key == SPORTS_WORLD_KEY and not self._checkpoints_satisfied(st)
                and st.cp_dist_m is None):
            raise RuntimeError(
                "运动世界尚有未确认的打卡要求，但当前页面没有可读的目标距离；"
                "不能套用乐跑梯度寻路，已停止移动。请先完成随机五点地图定位校准。"
            )

    def _read(self):
        if self.app.key == SPORTS_WORLD_KEY:
            st = self.reader.read_state()
            self._check_cancel()
            if st is not None and self.route_follower is not None:
                fix = self.c.gps_status().get("location")
                if fix is None:
                    return None
                tolerance = ROAD_POSITION_TOLERANCE_M if self.road_cursor is not None else 25
                if haversine(self.lat, self.lon, *fix) > tolerance:
                    if self.road_cursor is not None:
                        raise RuntimeError("模拟器 GPS 偏离道路控制位置超过 15 米，已停止；不会用直线追赶路线")
                    raise RuntimeError("模拟器 GPS 与控制位置偏差超过 25 米，已停止；请检查其他定位程序或重做路线校准")
                st = self.route_follower.update(st, fix)
        elif self.reader is not None:
            st = read_screen_state(self.reader)
        else:
            st = read_run_xml(self.c)
        self._publish_console_state(st)
        return st

    def _publish_console_state(self, st):
        """Send actual observations to the local console, including during navigation."""
        if st is None or not getattr(self, "console_state", False):
            return
        now = time.monotonic()
        previous = self._console_state_at
        if previous is not None and now - previous < READ_INTERVAL_S:
            return
        payload = {"distance_m": st.distance_m, "elapsed_s": st.elapsed_s,
                   "pace_s_per_km": st.avg_pace_s, "punched": st.punched,
                   "mandatory_punched": st.mandatory_punched,
                   "mandatory_total": st.mandatory_total}
        self.log("@console-state " + json.dumps(payload, ensure_ascii=False, allow_nan=False))
        self._console_state_at = now

    def state(self):
        self._check_cancel()
        if self.watcher is not None:
            if self.watcher.fatal:
                raise RuntimeError("界面读取失败：%s" % self.watcher.fatal)
            if self.app.key == SPORTS_WORLD_KEY and time.monotonic() - self.watcher.stamp > 8.0:
                st = None
            else:
                st = self.watcher.latest
        else:
            st = self._read()
        self._check_cancel()
        if self.app.key == SPORTS_WORLD_KEY and getattr(self, "_recording_seen", False):
            if st is None:
                self.feeder.pause()
                now = time.monotonic()
                if self._missing_state_since is None:
                    self._missing_state_since = now
                elif now - self._missing_state_since >= STATE_MISSING_TIMEOUT_S:
                    raise RuntimeError("运动世界连续 15 秒没有有效读数，已停止移动和步频；请检查界面与定位")
            else:
                self._missing_state_since = None
                if st.paused:
                    self.feeder.pause()
        return st

    def fresh_state(self, since: float):
        if self.watcher is not None:
            if self.app.key == SPORTS_WORLD_KEY:
                # Keep the same missing-data deadline while awaiting a new
                # frame inside checkpoint navigation, not only in run().
                end = time.monotonic() + 10.0
                while time.monotonic() < end:
                    st = self.state()
                    if st is not None and self.watcher.stamp >= since:
                        return st
                    time.sleep(0.2)
                return self.state()
            return self.watcher.wait_fresh(since)
        return self.state()

    # ---------- 运动学 ----------
    @staticmethod
    def _validated_road_join(plan):
        index = plan.road_join_path_index
        distance = plan.road_join_distance_m
        if (type(index) is not int or not 0 <= index < len(plan.path)
                or isinstance(distance, bool) or not isinstance(distance, (int, float))
                or not math.isfinite(distance) or distance < 0):
            raise ValueError("道路接入阶段元数据无效，请重新规划")
        actual = sum(haversine(*left, *right) for left, right in zip(plan.path[:index], plan.path[1:index + 1]))
        if (abs(actual - distance) > .05
                or haversine(*plan.path[index], *plan.road_join_position) > .01
                or not plan.road_safety.contains_safe(plan.road_join_position, mode="roads_only")):
            raise ValueError("道路接入点与折线路径或真实道路不一致，请重新规划")
        return actual

    def _road_safety_modes(self, step):
        # At the join vertex the incoming segment can cross safe open space,
        # while its endpoint must already lie on a real road. Every later
        # segment, including the extension loop, has strict road constraints.
        distance = self._road_join_distance_m
        point_mode = "roads_only" if step.distance_m >= distance - 1e-6 else "obstacle_avoidance"
        segment_mode = "roads_only" if step.distance_m > distance + 1e-6 else "obstacle_avoidance"
        return point_mode, segment_mode

    def _apply(self, dt: float):
        self._check_cancel()
        if self.app.key == SPORTS_WORLD_KEY:
            st = self.state()
            self._check_cancel()
            if st is None or st.paused:
                self.feeder.pause()
                return
            if not self._checkpoints_satisfied(st) and st.cp_dist_m is None:
                self.feeder.pause()
                return
            self.feeder.resume()
            if self.road_cursor is not None:
                limit = self._road_move_limit
                target = self.route_follower.current_target
                if target is not None:
                    limit = target.distance_m if limit is None else min(limit, target.distance_m)
                self.road_cursor.advance(self.v * max(0.0, dt), stop_at=limit)
                for step in self.road_cursor.last_steps:
                    self._check_cancel()
                    self._apply_road_position(step)
                return
        dn = math.cos(math.radians(self.bearing)) * self.v * dt
        de = math.sin(math.radians(self.bearing)) * self.v * dt
        self.lat, self.lon = offset_meters(self.lat, self.lon, dn, de)
        self._check_cancel()
        self.c.set_wgs84(self.lat, self.lon)

    def _apply_road_position(self, step):
        # Stay within the forward +/-50 degree cone, shrinking to zero before
        # corners/stops. Both offset and actual output movement must be forward.
        position = step.position
        angle = math.radians(45) * math.sin(step.distance_m / 29.0)
        radius = min(self.jitter_m * (.55 + .20 * math.sin(step.distance_m / 19.0)),
                     step.remaining_m * .4)
        forward = radius * math.cos(angle)
        side = radius * math.sin(angle)
        dn = step.north_unit * forward - step.east_unit * side
        de = step.east_unit * forward + step.north_unit * side
        previous = self._last_output_fix or (self.lat, self.lon)
        point_mode, segment_mode = self._road_safety_modes(step)
        point_safety = self.road_only_safety if point_mode == "roads_only" else self.road_safety
        segment_safety = self.road_only_safety if segment_mode == "roads_only" else self.road_safety
        mlat, mlon = meters_per_degree(position[0])

        def forward_m(candidate):
            return ((candidate[0] - previous[0]) * mlat * step.north_unit
                    + (candidate[1] - previous[1]) * mlon * step.east_unit)

        for scale in (1.0, .5, .25, 0.0):
            candidate = offset_meters(*position, dn * scale, de * scale)
            if (forward_m(candidate) >= -1e-7
                    and point_safety.contains_safe(candidate, mode=point_mode)
                    and segment_safety.segment_allowed(previous, candidate, mode=segment_mode)):
                self._check_cancel()
                if self.c.set_wgs84(*candidate) is False:
                    raise RuntimeError("模拟器没有接受道路定位，已停止执行")
                self.lat, self.lon = position
                self._last_output_fix = candidate
                return
        if (forward_m(position) < 0 and haversine(*previous, *position) <= self.jitter_m + .01
                and point_safety.contains_safe(previous, mode=point_mode)
                and point_safety.contains_safe(position, mode=point_mode)):
            # Removing an earlier offset must not inject a backward GPS step.
            # Keep the last output while ideal arc progress catches up.
            self.lat, self.lon = position
            return
        self.feeder.pause()
        raise RuntimeError("下一道路定位或连接线段不安全，已停止；不会抄近路或穿过障碍")

    def move_for(self, seconds: float, control: bool = True):
        end = time.monotonic() + max(0.0, seconds)
        next_ctrl = 0.0
        while True:
            now = time.monotonic()
            dt = now - self.last
            self.last = now
            if dt > 0:
                self._apply(min(dt, 2.0))
            if control and now >= next_ctrl:
                st = self.state()
                if st is not None:
                    self.update_speed(st)
                next_ctrl = now + 2.0
            if now >= end:
                break
            time.sleep(max(0.0, min(0.2, end - now)))

    def move_meters(self, meters: float, bearing: float | None = None):
        if bearing is not None:
            self.bearing = bearing % 360.0
        self.move_for(abs(meters) / max(self.v, 0.5))

    # ---------- 配速闭环 ----------
    def _cadence_setting(self):
        return cadence_metadata(getattr(self, "cadence_spm", None), self.v * 3.6)

    def _log_cadence(self):
        setting = self._cadence_setting()
        mode = getattr(self, "sensor_mode", "shake")
        capability = sensor_capability(mode)
        self.log("步频模式：%s，目标 %d 次/分；当前 %s 请求频率设置 %d 次/分，"
                 "程序请求上限 %d 次/分，最短间隔 %.2f 秒（不是 App 实测步频）。%s" % (
                     "自动" if setting["mode"] == "automatic" else "自定义",
                     setting["requested_spm"], "Android DI" if mode == "android-di" else "shake", setting["effective_spm"],
                     capability["output_cap_spm"], capability["min_interval_s"],
                     ("目标已限幅；" if setting["limited"] else "") + capability["cap_reason"]))

    def update_speed(self, st: RunState):
        if st.elapsed_s <= 2:
            return
        desired_m = st.elapsed_s * self.base_v
        err = desired_m - st.distance_m
        v = self.base_v + max(-0.9, min(1.6, err / 25.0))
        avg = st.avg_pace_s
        if avg is not None:
            if avg < PACE_MIN_S + 30:
                v = min(v, self.base_v * 0.90)
            elif avg > PACE_MAX_S - 45:
                v = max(v, 4.15)
        self.v = max(V_MIN, min(V_MAX, v))
        self.feeder.set_cadence(self._cadence_setting()["requested_spm"])

    # ---------- 导航 ----------
    def bearing_to_checkpoint(self, dist: float) -> float:
        if self.route_follower is not None:
            bearing = self.route_follower.bearing((self.lat, self.lon))
            return self.bearing if bearing is None else bearing
        s0 = self.fresh_state(time.monotonic() + 0.1) if self.watcher else None
        d0 = s0.cp_dist_m if s0 and s0.cp_dist_m is not None else dist
        self.move_meters(PROBE_M, 0.0)
        s1 = self.fresh_state(time.monotonic() + (0.4 if self.watcher else 0.0))
        d1 = s1.cp_dist_m if s1 and s1.cp_dist_m is not None else d0
        self.move_meters(PROBE_M, 90.0)
        s2 = self.fresh_state(time.monotonic() + (0.4 if self.watcher else 0.0))
        d2 = s2.cp_dist_m if s2 and s2.cp_dist_m is not None else d1
        g_n = (d1 - d0) / PROBE_M
        g_e = (d2 - d1) / PROBE_M
        if math.hypot(g_n, g_e) < 0.08:
            self.move_meters(PROBE_M, 180.0)
            s3 = self.fresh_state(time.monotonic() + (0.4 if self.watcher else 0.0))
            d3 = s3.cp_dist_m if s3 and s3.cp_dist_m is not None else d2
            self.move_meters(PROBE_M, 270.0)
            s4 = self.fresh_state(time.monotonic() + (0.4 if self.watcher else 0.0))
            d4 = s4.cp_dist_m if s4 and s4.cp_dist_m is not None else d3
            g_n = (d3 - d2) / PROBE_M
            g_e = (d4 - d3) / PROBE_M
        if math.hypot(g_n, g_e) < 0.05:
            b = (self.bearing + 137.0) % 360.0
        else:
            b = math.degrees(math.atan2(-g_e, -g_n)) % 360.0
        self.log("探测方位：%.1f° (ΔN=%.1fm, ΔE=%.1fm)" % (b, d1 - d0, d2 - d1))
        return b

    def cruise(self, meters: float):
        if self.road_cursor is not None:
            goal = self.road_cursor.distance_m + max(0.0, meters)
            self._road_move_limit = goal
            try:
                while self.road_cursor.distance_m < goal - 1e-6:
                    self.move_for(.2)
            finally:
                self._road_move_limit = None
            return
        if self.sports_route is not None:
            from lepao.geo import haversine
            while meters > 0:
                point = self.sports_route.points[self._cruise_route_index % len(self.sports_route.points)]
                distance = haversine(self.lat, self.lon, point.latitude, point.longitude)
                if distance <= 15:
                    self._cruise_route_index += 1
                    continue
                north = (point.latitude - self.lat) * 111320.0
                east = (point.longitude - self.lon) * 111320.0 * math.cos(math.radians(self.lat))
                step = min(meters, max(1.0, distance - 10), 25.0)
                self.move_meters(step, math.degrees(math.atan2(east, north)) % 360)
                meters -= step
            return
        if self.app.key == LEPAO_KEY and not (31.6358 <= self.lat <= 31.6412 and 118.8940 <= self.lon <= 118.9005):
            # 如果当前在校区外，直接朝校园田径场中心方向行进
            dlat = (self.default_start[0] - self.lat) * 111320.0
            dlon = (self.default_start[1] - self.lon) * 111320.0 * math.cos(math.radians(self.lat))
            self.cruise_heading = math.degrees(math.atan2(dlon, dlat)) % 360.0

        while meters > 0:
            step = min(self.cruise_left, meters)
            self.move_meters(step, self.cruise_heading)
            meters -= step
            self.cruise_left -= step
            if self.cruise_left <= 1:
                self.cruise_heading = (self.cruise_heading + 60.0) % 360.0
                self.cruise_left = 100.0

    def _punch_signal(self, st: RunState, name: str, cand):
        """判断是否已过点：目标行变成"待分配"，或目标换成另一个名字，或已打卡数增加，或打卡点距离消失。"""
        if st is None:
            return False, cand
        if st.punched > self.punched:
            return True, cand
        if self.app.key == SPORTS_WORLD_KEY:
            # A disappearing map label is not evidence of a completed checkpoint.
            return False, cand
        if st.pending_m:
            return True, cand
        if st.cp_name and st.cp_name != name:
            return (cand == st.cp_name), st.cp_name
        if st.cp_dist_m is None and not st.cp_name:
            return True, cand
        return False, cand

    def _go_road_checkpoint(self, st):
        target = self.route_follower.current_target
        if target is None:
            return True
        name = target.name
        self.log("→ 沿道路前往打卡点「%s」，停留道路位置 %.6f, %.6f" % (
            name, target.approach_latitude, target.approach_longitude))
        dwelling_since = None
        while True:
            self._check_cancel()
            current = self.state()
            if current is None or current.paused:
                self.feeder.pause()
                self.last = time.monotonic()
                time.sleep(.2)
                continue
            self.update_speed(current)
            confirmed = {point.name for point in self.route_follower.confirmed_points}
            if name in confirmed or self._checkpoints_satisfied(current):
                self.punched = current.punched
                if name in confirmed:
                    self.log("✔ 打卡成功（%s），累计 %d 个" % (name, self.punched))
                else:
                    self.log("App 已确认打卡要求，继续原道路计划，累计 %d 个" % self.punched)
                return True
            if self.road_cursor.distance_m >= target.distance_m - 1e-6:
                now = time.monotonic()
                if dwelling_since is None:
                    dwelling_since = now
                    self.log("已到道路停留位置，等待 App 真实确认「%s」；不会离开道路直连点位。" % name)
                elif now - dwelling_since >= CP_DWELL_S:
                    raise RuntimeError("已到道路停留位置，但 App 尚未确认打卡「%s」；已停止，未推断通过" % name)
                self.feeder.resume()
                self.last = now
                time.sleep(.2)
            else:
                # _apply consumes geometric arc length, including every corner,
                # and caps its final step at this checkpoint's approach node.
                self.move_for(.2)

    def go_to_checkpoint(self, st: RunState) -> bool:
        if self.road_cursor is not None:
            return self._go_road_checkpoint(st)
        name, dist = st.cp_name, st.cp_dist_m
        self.log("→ 前往打卡点「%s」，距 %.1f 米" % (name, dist))
        confirm, cand = 0, None
        need_probe = True
        for _ in range(60):
            cur = self.state()
            if cur is None:
                self.move_for(2.0)
                continue
            hit, cand = self._punch_signal(cur, name, cand)
            if self.route_follower is not None and hit:
                self.punched = cur.punched
                self.log("✔ 打卡成功（%s），累计 %d 个" % (name, self.punched))
                return True
            confirm = confirm + 1 if hit else 0
            if confirm >= 2:
                self.punched += 1
                self.log("✔ 打卡成功（%s），累计 %d 个" % (name, self.punched))
                return True
            if dist is not None and dist <= CP_ARRIVE_M:
                break
            if cur.cp_dist_m is None:
                self.move_for(2.0)
                continue
            dist = cur.cp_dist_m
            if dist <= CP_ARRIVE_M:
                break
            if need_probe:
                self.bearing = self.bearing_to_checkpoint(dist)
                need_probe = False
                cur_after_probe = self.fresh_state(time.monotonic() + (0.2 if self.watcher else 0.0))
                if cur_after_probe and cur_after_probe.cp_dist_m is not None:
                    dist = cur_after_probe.cp_dist_m
                if dist <= CP_ARRIVE_M:
                    break
            step = min(max(dist - CP_ARRIVE_M * 0.6, 15.0), STEP_MAX_M)
            self.move_meters(step)
            nxt = self.fresh_state(time.monotonic() + (0.4 if self.watcher else 0.0))
            if nxt is not None and nxt.cp_dist_m is not None:
                pace_s = nxt.avg_pace_s
                pace_str = "%d'%02d\"" % (pace_s // 60, pace_s % 60) if pace_s else "--"
                self.log("→ 逼近「%s」：距 %.1f m (原 %.1f m) | %.2fkm 均速%s" % (
                    name, nxt.cp_dist_m, dist, nxt.distance_m / 1000.0, pace_str))
                if nxt.cp_dist_m > dist - (step * 0.3):
                    self.log("距离未明显缩短 (%.1f -> %.1f)，重新校准方向" % (dist, nxt.cp_dist_m))
                    need_probe = True

        self.log("已进入打卡半径，原地停留 %.0f 秒等待系统打卡" % CP_DWELL_S)
        end = time.monotonic() + CP_DWELL_S
        while time.monotonic() < end:
            cur = self.state()
            if self.route_follower is not None:
                if cur is None or cur.paused:
                    self.feeder.pause()
                    self.last = time.monotonic()
                    time.sleep(0.2)
                    continue
                self.feeder.resume()
            hit, cand = self._punch_signal(cur, name, cand)
            if self.route_follower is not None and hit:
                self.punched = cur.punched
                self.log("✔ 打卡成功（%s），累计 %d 个" % (name, self.punched))
                return True
            confirm = confirm + 1 if hit else 0
            if confirm >= 2:
                self.punched += 1
                self.log("✔ 打卡成功（%s），累计 %d 个" % (name, self.punched))
                return True
            if self.route_follower is not None:
                time.sleep(0.4)
                self.last = time.monotonic()
            else:
                self.move_for(1.0)
        if self.route_follower is not None:
            raise RuntimeError("已到校准点位附近，但运动世界尚未确认打卡；已停止，不能把到达坐标当作打卡成功")
        return False

    # ---------- 辅助操作 ----------
    def _top_activity(self):
        self._check_cancel()
        lines = [l for l in self.c.adb_shell("dumpsys", "activity", "activities").splitlines()
                 if "topResumedActivity" in l or "mResumedActivity" in l]
        return "\n".join(lines)

    def _ensure_screen_awake(self):
        try:
            pw = self.c.adb_shell("dumpsys", "power")
            if "mWakefulness=Awake" not in pw:
                self.log("检测到模拟器屏幕未唤醒，正在唤醒屏幕…")
                self.c.adb_shell("input", "keyevent", "224")
                time.sleep(1.0)
        except Exception:
            pass

    def _launch_main_activity(self) -> str:
        """启动步道乐跑并确认进入 MainActivity（解决 SplashActivity 偶发闪退回桌面）。"""
        for launch_try in range(3):
            self.c.set_wgs84(*self.default_start)
            self.lat, self.lon = self.default_start
            self.c.adb_shell("am", "force-stop", "com.lptiyu.tanke")
            time.sleep(1.0)
            try:
                self.c.adb_shell("am", "start", "-W", "-n", "com.lptiyu.tanke/.activities.splash.SplashActivity")
            except Exception:
                self.c.adb_shell("monkey", "-p", "com.lptiyu.tanke", "-c", "android.intent.category.LAUNCHER", "1")
            ad_skipped = False
            for tick in range(16):
                time.sleep(1.5)
                top = self._top_activity()
                if "MainActivity" in top or "MapRunActivity" in top:
                    time.sleep(1.5)
                    return top
                # 若掉回桌面或未在前台，说明开屏闪退，立即重试启动
                if "com.lptiyu.tanke" not in top and tick >= 1:
                    self.log("检测到步道乐跑启动闪退回桌面，重试第 %d 次…" % (launch_try + 2))
                    break
                # 若长时间停留在开屏页（广告），尝试点右上角跳过
                if "SplashActivity" in top and tick >= 4 and not ad_skipped:
                    ad_skipped = True
                    self.c.adb_shell("input", "tap", "960", "120")
            else:
                top = self._top_activity()
                if "MainActivity" in top or "MapRunActivity" in top:
                    return top
        raise RuntimeError("连续 3 次启动步道乐跑均未进入 MainActivity（当前：%s）" % self._top_activity())

    def _wait_home_ready(self, timeout: float = 25.0) -> bool:
        """等待 MainActivity 首页脱离「加载中...」并渲染出「开始乐跑」按钮。"""
        if self.reader is None:
            time.sleep(3.0)
            return True
        end = time.monotonic() + timeout
        logged_loading = False
        while time.monotonic() < end:
            if "MainActivity" not in self._top_activity():
                return False
            try:
                img = self.reader.shot()
                home_txt = " ".join(self.reader._ocr_crop(img, (100, 700, 980, 1450)))
                if "开始乐跑" in home_txt:
                    return True
                if "加载中" in home_txt and not logged_loading:
                    self.log("首页仍在「加载中...」，等待界面渲染完成…")
                    logged_loading = True
            except Exception:
                pass
            time.sleep(1.5)
        return False

    def _check_run_anomaly(self) -> str | None:
        """长时间读不到跑步数据时，检查是否弹出「跑步行为异常」等风控终止提示。"""
        if self.reader is None:
            return None
        try:
            img = self.reader.shot()
            txt = " ".join(self.reader._ocr_crop(img, (60, 450, 1020, 1550)))
            if "跑步行为异常" in txt or "行为异常" in txt or "已结束跑步" in txt:
                return txt
        except Exception:
            pass
        return None

    def auto_start_if_needed(self):
        if self.app_controller is not None:
            return self.app_controller.start()
        self._ensure_screen_awake()
        top = self._top_activity()
        if "MapRunActivity" in top:
            if self.reader is not None:
                img = self.reader.shot()
                btns = " ".join(self.reader._ocr_crop(img, (150, 1740, 950, 1890)))
                if "继续" in btns:
                    self.log("检测到跑步处于暂停状态，点击继续恢复记录…")
                    self.c.adb_shell("input", "tap", "290", "1813")
                    time.sleep(1.0)
                    return
                if "长按暂停" in btns:
                    self.log("检测到跑步正在进行中，直接接管控制…")
                    return
            self.c.set_wgs84(*self.default_start)
            self.lat, self.lon = self.default_start
            time.sleep(1.0)
            if self.reader is not None:
                img = self.reader.shot()
                dlg = " ".join(self.reader._ocr_crop(img, (350, 1240, 750, 1450)))
                if "我知道了" in dlg:
                    self.c.adb_shell("input", "tap", "540", "1349")
                    time.sleep(1.0)
            self.c.adb_shell("input", "tap", "559", "1812")
            time.sleep(1.0)
            return

        if "MainActivity" not in top:
            self.log("未在乐跑主页面，正在启动步道乐跑 App…")
            top = self._launch_main_activity()

        if "MainActivity" in top:
            self.c.set_wgs84(*self.default_start)
            self.lat, self.lon = self.default_start
            self.log("检测到在乐跑首页，等待首页加载完成…")
            self._wait_home_ready(timeout=25.0)
            self.log("首页已就绪，正在自动进入乐跑…")
            entered = False
            for attempt in range(3):
                if "MainActivity" not in self._top_activity():
                    top = self._launch_main_activity()
                    if "MapRunActivity" in top:
                        entered = True
                        break
                    self._wait_home_ready(timeout=20.0)
                # 先确保切到「乐跑」标签页，等待按钮就绪后再点击「开始乐跑」
                self.c.adb_shell("input", "tap", "540", "1833")
                time.sleep(1.0)
                self._wait_home_ready(timeout=10.0)
                self.c.adb_shell("input", "tap", "540", "1209")
                time.sleep(2.0)
                if self.reader is not None:
                    img = self.reader.shot()
                    dlg = " ".join(self.reader._ocr_crop(img, (50, 750, 1030, 1880)))
                    if "加载中" in dlg and "进入乐跑" not in dlg:
                        time.sleep(2.5)
                        img = self.reader.shot()
                        dlg = " ".join(self.reader._ocr_crop(img, (50, 750, 1030, 1880)))
                    if "暂不开启" in dlg or "必要权限" in dlg or "重要提示" in dlg:
                        self.log("检测到权限提示弹窗，自动点击「暂不开启继续跑步」…")
                        if "重要提示" in dlg:
                            self.c.adb_shell("input", "tap", "540", "1320")
                        else:
                            self.c.adb_shell("input", "tap", "540", "1525")
                        time.sleep(1.2)
                        img = self.reader.shot()
                        dlg = " ".join(self.reader._ocr_crop(img, (50, 750, 1030, 1880)))
                        if "暂不开启" in dlg or "重要提示" in dlg:
                            self.c.adb_shell("input", "tap", "540", "1320")
                            time.sleep(1.2)
                            img = self.reader.shot()
                            dlg = " ".join(self.reader._ocr_crop(img, (50, 750, 1030, 1880)))

                    if "进入乐跑" in dlg:
                        self.c.adb_shell("input", "tap", "690", "1775")
                    elif "自由跑" in dlg:
                        if self.cp_needed == 0:
                            self.c.adb_shell("input", "tap", "735", "1165")
                        else:
                            self.c.adb_shell("input", "tap", "344", "1165")
                            raise RuntimeError("当前不在学校规定锻炼时段（弹窗为自由跑），停止自动起跑")
                    elif "发现新版本" in dlg or "立即更新" in dlg or "版本更新" in dlg:
                        raise RuntimeError("检测到 App 版本更新弹窗（%s），请使用官方 v4.3.1 版本" % dlg[:80])
                    elif attempt < 2:
                        self.log("未检测到「进入乐跑」弹窗（当前OCR：%s），尝试返回消除遮挡后重试…" % (dlg[:60] or "空"))
                        self.c.adb_shell("input", "keyevent", "4")
                        time.sleep(1.5)
                        continue
                    else:
                        raise RuntimeError("未能触发「进入乐跑」弹窗，当前可能被弹窗/公告遮挡（OCR：%s）" % (dlg[:80] or "空"))
                else:
                    self.c.adb_shell("input", "tap", "690", "1775")
                # 等待 MapRunActivity 加载完成
                for _ in range(10):
                    time.sleep(1.0)
                    if "MapRunActivity" in self._top_activity():
                        entered = True
                        break
                if entered:
                    break
                if attempt < 2:
                    self.log("未成功进入跑步页，返回重试一次…")
                    self.c.adb_shell("input", "keyevent", "4")
                    time.sleep(1.5)
            if not entered:
                raise RuntimeError("点击后未能进入 MapRunActivity 跑步页")
            time.sleep(1.5)
            if self.reader is not None:
                img = self.reader.shot()
                dlg = " ".join(self.reader._ocr_crop(img, (350, 1240, 750, 1450)))
                if "我知道了" in dlg:
                    self.c.adb_shell("input", "tap", "540", "1349")
                    time.sleep(1.0)
            self.c.adb_shell("input", "tap", "559", "1812")
            time.sleep(1.0)

    def auto_finish_record(self):
        if self.app_controller is not None:
            return self.app_controller.finish()
        self.log("正在自动长按结束跑步并保存…")
        try:
            for _ in range(2):
                self.c.adb_shell("input", "swipe", "559", "1812", "559", "1812", "2500")
                time.sleep(1.5)
                if self.reader is None:
                    break
                img = self.reader.shot()
                btns = " ".join(self.reader._ocr_crop(img, (50, 1730, 1030, 1900)))
                if "继续" in btns or "结束" in btns:
                    break

            for _ in range(2):
                self.c.adb_shell("input", "swipe", "792", "1812", "792", "1812", "2600")
                time.sleep(2.0)
                if "MapRunActivity" not in self._top_activity():
                    break
                if self.reader is not None:
                    img = self.reader.shot()
                    dlg = " ".join(self.reader._ocr_crop(img, (150, 800, 950, 1300)))
                    if "结束" in dlg or "确定" in dlg:
                        self.c.adb_shell("input", "tap", "735", "1165")
                        time.sleep(3.0)
                        break
                    btns = " ".join(self.reader._ocr_crop(img, (50, 1730, 1030, 1900)))
                    if "结束" not in btns and "继续" not in btns:
                        break
            else:
                time.sleep(2.0)
            try:
                if self.reader is not None:
                    self.reader.shot().save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_run_finish.png"))
            except Exception:
                pass
            self.log("已保存本次成绩！")
        except Exception as exc:
            self.log("自动结束失败，请手动在手机上长按结束：%s" % exc)

    # ---------- 主循环 ----------
    def _wait_start_state(self):
        began = time.monotonic()
        deadline = began + STARTUP_METRICS_TIMEOUT_S
        next_log = began
        sports = self.app.key == SPORTS_WORLD_KEY
        if sports:
            self.log("等待运动世界完整真实读数（最多 60 秒）；不会重复点击 GO，也不会发送定位或启动步频。")
        else:
            self.log("等待 %s 开始记录…" % self.app.name)
        while True:
            self._check_cancel()
            st = self.state()
            now = time.monotonic()
            self._check_cancel()
            terminal = getattr(self.reader, "last_read_terminal_issue", None) if sports else None
            if isinstance(terminal, str) and terminal.strip():
                raise RuntimeError("运动世界记录已退出，已停止等待读数；未发送定位或启动步频，"
                                   "不会重复 GO 或自动结束。确认情况：" + terminal.strip()[:400])
            if sports and now >= deadline:
                issue = getattr(self.reader, "last_read_issue", None)
                issue = issue.strip()[:400] if isinstance(issue, str) and issue.strip() else "完整里程、用时或打卡读数尚未就绪"
                raise RuntimeError("运动世界完整读数等待超过 60 秒，已停止控制；App 可能已在记录，"
                                   "不会重新开始或自动结束。未发送定位或启动步频。最近读取情况：" + issue)
            if st is not None and st.elapsed_s >= 1 and not st.paused:
                return st
            if sports and now >= next_log:
                issue = getattr(self.reader, "last_read_issue", None)
                issue = issue.strip()[:400] if isinstance(issue, str) and issue.strip() else "正在等待完整里程、用时和打卡读数"
                self.log("启动读数等待 %.0f/60 秒：%s；未移动、未启动步频，不会重复 GO。" % (now - began, issue))
                next_log = now + STARTUP_LOG_INTERVAL_S
            time.sleep(min(.5, max(0.0, deadline - now)) if sports else .5)

    def run(self):
        try:
            self._run_recording()
        finally:
            self._stop_outputs()

    def _run_recording(self):
        self._check_cancel()
        self._log_cadence()
        if self.road_plan is not None:
            self.log("道路模式：%s；计划 %.1f 米；GPS 浮动上限 %.1f 米；达标前沿备用延长路线补足。" % (
                self.road_plan.mode, self.road_plan.planned_distance_m, self.jitter_m))
        if self.auto_start:
            self.auto_start_if_needed()
        if self.watcher is not None:
            self.watcher.start()
        st = self._wait_start_state()

        self.log("记录已开始：%s" % st)
        self._recording_seen = True
        try:
            self._require_checkpoint_distance(st)
        except Exception:
            self._stop_outputs()
            raise
        self.log("目标配速 %d'%02d\"/km，目标里程 %.2f km，需打卡 %d 个" % (
            self.target_pace_s // 60, self.target_pace_s % 60,
            self.target_km, self.cp_needed))
        self.last = time.monotonic()
        self.feeder.start()
        none_since = None
        try:
            while True:
                st = self.state()
                if st is None:
                    now = time.monotonic()
                    if self.app.key == SPORTS_WORLD_KEY:
                        self.feeder.pause()
                        self.last = now
                        if none_since is None:
                            none_since = now
                        if now - none_since >= STATE_MISSING_TIMEOUT_S:
                            raise RuntimeError("无法确认运动世界正在记录，已停止移动和步频；请展开跑步数据面板并检查界面")
                        time.sleep(0.2)
                        continue
                    if none_since is None:
                        none_since = now
                    elif now - none_since >= 12.0:
                        anomaly = self._check_run_anomaly()
                        if anomaly:
                            raise RuntimeError(
                                "检测到 App 弹出异常终止提示（%s）。请运行 `python campus_run.py --check` 检查模拟器环境、"
                                "Android 12 版本、ROOT/模拟定位开关及加速度计步频注入状态。" % anomaly[:80]
                            )
                        none_since = now
                    self.move_for(2.0, control=False)
                    continue
                none_since = None
                if self.app.key == SPORTS_WORLD_KEY:
                    if st.paused:
                        self.feeder.pause()
                        self.last = time.monotonic()
                        time.sleep(0.2)
                        continue
                    self.feeder.resume()

                self._require_checkpoint_distance(st)

                if st.punched > self.punched:
                    self.punched = st.punched
                self.update_speed(st)
                if st.cp_dist_m is not None and not self._checkpoints_satisfied(st):
                    if self.go_to_checkpoint(st):
                        continue

                if (self._checkpoints_satisfied(st) and st.distance_m >= self.target_km * 1000
                        and self._road_completion_ready()):
                    pace = st.avg_pace_s
                    if pace is not None:
                        if pace > PACE_MAX_S - 30:  # 大于 7'30"/km，偏慢
                            self.log("里程已达标但均速偏慢 (当前 %d'%02d\"/km)，正在加速拉低平均配速…" % (pace // 60, pace % 60))
                            self.v = V_MAX
                            self.cruise(25.0)
                            continue
                        elif pace < PACE_MIN_S + 20:  # 小于 3'20"/km，偏快
                            self.log("里程已达标但均速偏快 (当前 %d'%02d\"/km)，正在减速稳定配速…" % (pace // 60, pace % 60))
                            self.v = V_MIN
                            self.cruise(25.0)
                            continue
                    self.log("✔ 打卡点数已满 (%d/%d)、里程达标 (%.2fkm)、平均配速在合格区间！" % (
                        self.punched, self.cp_needed, st.distance_m / 1000.0))
                    break
                if st.distance_m >= 9.9 * 1000:
                    break

                self.log(str(st))
                self.cruise(8.0)
        finally:
            self._stop_outputs()

        st = self.state() or st
        self.log("=" * 46)
        self.log("收尾状态：%s" % st)
        pace = st.avg_pace_s
        if pace:
            self.log("平均配速：%d'%02d\"" % (pace // 60, pace % 60))
        if self.auto_finish:
            self.auto_finish_record()
        else:
            self.log("里程与打卡点已满足规则，请回到 App 长按结束记录（本脚本不代按）。")


def _acquire_run_lock():
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "campus_run.lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        fh.seek(0)
        fh.truncate()
        fh.write("%d\n" % os.getpid())
        fh.flush()
    except OSError:
        fh.seek(0)
        holder = fh.read().strip()
        fh.close()
        raise RuntimeError("已有另一份 campus_run.py 正在运行 (PID=%s)，已阻止重复启动" % (holder or "unknown"))
    return fh


def _parse_vm_info(raw: str, vm_index: int) -> dict:
    """兼容 MuMuManager.exe info 返回的单对象、字典映射或列表结构。"""
    data = json.loads(raw)
    if isinstance(data, list):
        for item in data:
            if str(item.get("index")) == str(vm_index):
                return item
        return data[0] if data else {}
    if isinstance(data, dict) and "index" not in data:
        return data.get(str(vm_index), {})
    return data if isinstance(data, dict) else {}


def _android_major_version(ver_str: str) -> int | None:
    try:
        return int(str(ver_str).strip().split(".")[0])
    except Exception:
        return None


def _version_tuple(ver_str: str) -> tuple[int, ...] | None:
    nums = re.findall(r"\d+", str(ver_str or ""))
    return tuple(int(n) for n in nums[:3]) if nums else None


def run_preflight_check(client, vm_index: int = 0, log=lambda s: print(s, flush=True), app: str = LEPAO_KEY) -> dict:
    """启动前环境与设备特征自检（Android 版本、App 版本、ROOT、模拟定位、传感器、设备指纹）。"""
    profile = get_app_profile(app)
    warnings: list[str] = []
    errors: list[str] = []
    info: dict = {"vm_index": vm_index, "app": profile.key, "package": profile.package}

    try:
        release = client.adb_shell("getprop", "ro.build.version.release").strip()
    except Exception as exc:
        err = f"无法通过 ADB 连接到 MuMu 实例 #{vm_index}（{exc}），请确认该实例已启动完成。"
        log("=" * 56)
        log(f"[错误] {err}")
        log("=" * 56)
        return {"ok": False, "warnings": [], "errors": [err], "info": info}

    def _safe_shell(*cmd_args) -> str:
        try:
            return client.adb_shell(*cmd_args).strip()
        except Exception:
            return ""

    sdk_raw = _safe_shell("getprop", "ro.build.version.sdk")
    sdk = int(sdk_raw) if sdk_raw.isdigit() else None
    abi = _safe_shell("getprop", "ro.product.cpu.abilist")
    brand = _safe_shell("getprop", "ro.product.brand")
    model = _safe_shell("getprop", "ro.product.model")
    hardware = _safe_shell("getprop", "ro.hardware")
    fingerprint = _safe_shell("getprop", "ro.build.fingerprint")
    qemu = _safe_shell("getprop", "ro.kernel.qemu")
    debuggable = _safe_shell("getprop", "ro.debuggable")
    android_id = _safe_shell("settings", "get", "secure", "android_id")
    su_path = _safe_shell("which", "su")
    mock_setting = _safe_shell("settings", "get", "secure", "mock_location")
    mock_ops = _safe_shell("cmd", "appops", "query-op", "--user", "0", "MOCK_LOCATION", "allow")
    sensors_dump = _safe_shell("dumpsys", "sensorservice")
    pkg_dump = _safe_shell("dumpsys", "package", profile.package)

    ver_m = re.search(r"versionName=([^\s]+)", pkg_dump)
    code_m = re.search(r"versionCode=(\d+)", pkg_dump)
    app_ver = ver_m.group(1) if ver_m else None
    app_code = int(code_m.group(1)) if code_m else None
    has_accel = "accelerometer" in sensors_dump.lower()

    try:
        loc_on = client.location_enabled()
    except Exception:
        loc_on = None

    info.update({
        "android": release,
        "sdk": sdk,
        "abi": abi,
        "brand": brand,
        "model": model,
        "hardware": hardware,
        "fingerprint": fingerprint,
        "android_id_present": bool(android_id and android_id.lower() != "null"),
        "app_version": app_ver,
        "app_version_code": app_code,
        "root_detected": bool(su_path) or debuggable == "1",
        "mock_location_active": mock_setting == "1" or (
            bool(mock_ops) and "no operations" not in mock_ops.lower() and "error" not in mock_ops.lower()
        ),
        "has_accelerometer": has_accel,
        "location_enabled": loc_on,
    })

    if app == LEPAO_KEY and sdk is not None and sdk >= 35:
        warnings.append(
            f"当前系统为 Android {release} (API {sdk})：官方包易因 ART ABI 变更闪退或触发更高风控，"
            f"强烈建议切换为 MuMu Android 12 实例。"
        )

    if not app_ver:
        errors.append("未检测到%s (%s)，请确认在所选 MuMu 实例中安装了对应 APK。" % (profile.name, profile.package))
    elif app == SPORTS_WORLD_KEY:
        if app_ver != profile.version_name or app_code != profile.version_code:
            warnings.append("运动世界适配基于 v%s (versionCode=%s)，当前安装 v%s (versionCode=%s)，请先用 --read-state 验证页面。" % (
                profile.version_name, profile.version_code, app_ver, app_code))
    else:
        vt = _version_tuple(app_ver)
        if (app_code is not None and app_code >= 233) or (vt is not None and vt >= (4, 3, 3)):
            warnings.append(
                f"检测到步道乐跑 v{app_ver} (versionCode={app_code})：4.3.3+ 新增 libkadp.so 壳与 KwProtectSDK "
                f"模拟器检测（UniverseSecNo2 -> SIGKILL），即使在 Android 12 + DirectX + 关闭 ROOT 下官方原版也会闪退！"
                f"建议卸载后安装官方历史版本 v4.3.1 (versionCode=231)。"
            )
        elif (app_code is not None and app_code <= 226) or (vt is not None and vt <= (4, 2, 6)):
            warnings.append(
                f"检测到步道乐跑旧版 v{app_ver} (versionCode={app_code})：服务端已强制弹窗要求更新，"
                f"建议安装官方 v4.3.1 (versionCode=231)。"
            )

    if info["root_detected"]:
        warnings.append("检测到 ROOT 或调试模式（su/ro.debuggable=1），易触发风控或闪退，请在 MuMu 设置中关闭 ROOT。")

    if info["mock_location_active"]:
        warnings.append(
            "检测到系统启用了模拟定位（Mock Location / addTestProvider）：定位会携带 isFromMockProvider 标记，"
            "极易在跑步数分钟后触发「跑步行为异常」。请关闭第三方模拟定位，仅使用本项目 MuMu 网关定位 + 步频脉冲。"
        )

    emu_tokens = ("generic", "goldfish", "ranchu", "vbox", "sdk_gphone", "emulator", "test-keys")
    fp_blob = f"{brand} {model} {hardware} {fingerprint}".lower()
    if qemu == "1" or any(tok in fp_blob for tok in emu_tokens) or not info["android_id_present"]:
        warnings.append(
            f"设备特征疑似暴露模拟器标识（brand={brand!r}, model={model!r}, hw={hardware!r}, qemu={qemu!r}），"
            f"建议在 MuMu 设备设置中选择常见真机型号并生成随机 IMEI。"
        )

    if not has_accel:
        warnings.append(
            "未检测到加速度计传感器（TYPE_ACCELEROMETER）：步数为 0 / MAD 静止会触发「跑步行为异常」，"
            "请先在非记录页面执行 --sensor-test 核对所选传感器通道；本自检不会启动注入。"
        )

    if loc_on is False:
        warnings.append("模拟器定位总开关未开启（脚本运行前将自动尝试开启）。")

    log("=" * 56)
    log(
        f"[自检] 实例 #{vm_index} | Android {release or '?'} (API {sdk or '?'}) | "
        f"{profile.name} {app_ver or '未安装'} (code={app_code or '?'})"
    )
    log(
        f"[自检] 机型: {brand or '?'} {model or '?'} | ROOT: {'是' if info['root_detected'] else '否'} | "
        f"Mock定位: {'是' if info['mock_location_active'] else '否'} | "
        f"加速度计: {'正常' if has_accel else '异常'} | GPS开关: {'开' if loc_on else '关'}"
    )
    for err in errors:
        log(f"[错误] {err}")
    for w in warnings:
        log(f"[警告] {w}")
    if not errors and not warnings:
        log("[自检] ✔ 全部关键项通过（%s v%s）" % (profile.name, app_ver))
    log("=" * 56)
    return {"ok": len(errors) == 0, "warnings": warnings, "errors": errors, "info": info}


def validate_sensor_mode(mode):
    if not isinstance(mode, str) or mode not in SENSOR_MODES:
        raise ValueError("传感器模式必须为 android-di 或 shake")
    return mode


def sensor_capability(mode="shake"):
    mode = validate_sensor_mode(mode)
    if mode == "android-di":
        from lepao.sensor_injection import capability
        result = dict(capability())
        result["reference_test"] = {"target_spm": 130, "platform": "MuMu Android 12",
                                    "timing_verification": "event_and_receipt",
                                    "scope": "非记录短测已独立验证130附近传感器交付；不是当前设备或 App 计步保证"}
    else:
        result = cadence_capability()
    result["sensor_mode"] = mode
    return result


def make_sensor_feeder(client, mode, *, cadence, logger, adb_path=None, serial=None, max_cycles=None,
                       stop_requested=None):
    if validate_sensor_mode(mode) == "android-di":
        from lepao.sensor_injection import AndroidSensorFeeder
        return AndroidSensorFeeder(client, cadence=cadence, logger=logger, adb_path=adb_path,
                                   serial=serial, max_cycles=max_cycles, stop_requested=stop_requested)
    return StepFeeder(client, cadence=cadence, logger=logger)


def _sensor_test_page(client):
    raw = client.adb_shell("dumpsys", "activity", "activities")
    lines = [line for line in raw.splitlines() if "topResumedActivity" in line or "mResumedActivity" in line]
    components = set()
    for package, activity in re.findall(r"([\w.]+)/([\w.$]+)", "\n".join(lines)):
        components.add(package + activity if activity.startswith(".") else activity)
    package = get_app_profile(SPORTS_WORLD_KEY).package
    allowed = {package + ".mvi.home.HomeActivity", package + ".mvi.run.RunHistoryDetailActivity"}
    if len(components) != 1 or not components.issubset(allowed):
        raise RuntimeError("非记录传感器自检只允许在运动世界已知首页或历史详情页执行；"
                           "记录页、登录页和未知页面均拒绝，不会点击 GO 或修改 GPS")


def run_sensor_test(client, *, sensor_mode="shake", cadence_spm=130, app=SPORTS_WORLD_KEY,
                    adb_path=None, serial=None, stop_requested=None, log=print):
    """Explicit bounded non-recording test. This function never creates a runner."""
    mode = validate_sensor_mode(sensor_mode)
    requested = validate_cadence_request(cadence_spm)
    cadence = 130 if requested is None else requested
    if app != SPORTS_WORLD_KEY:
        raise ValueError("非记录传感器自检仅支持运动世界已知首页/历史页")

    def check_cancel():
        if stop_requested is not None and stop_requested():
            raise KeyboardInterrupt("控制台请求停止传感器自检")

    check_cancel()
    _sensor_test_page(client)
    check_cancel()
    feeder = make_sensor_feeder(client, mode, cadence=cadence, logger=log,
                                adb_path=adb_path, serial=serial, max_cycles=8, stop_requested=stop_requested)
    log("非记录传感器自检：%s，目标 %d 次/分，有限 8 个逻辑周期；不会点击 GO 或发送 GPS。" % (mode, cadence))
    try:
        feeder.start()
        deadline = time.monotonic() + max(30.0, 8 * 60.0 / cadence + 15.0)
        next_page = time.monotonic()
        while True:
            check_cancel()
            fatal = getattr(feeder, "fatal_error", None)
            if isinstance(fatal, BaseException):
                raise RuntimeError("传感器自检失败：%s" % fatal) from fatal
            if isinstance(fatal, str) and fatal.strip():
                raise RuntimeError("传感器自检失败：%s" % fatal)
            now = time.monotonic()
            if now >= next_page:
                _sensor_test_page(client)
                check_cancel()
                next_page = time.monotonic() + 1.0
            if mode == "android-di" and getattr(feeder, "finished", False) is True:
                break
            if mode == "shake" and feeder.steps >= 8:
                break
            if now >= deadline:
                raise RuntimeError("传感器自检超时，正在停止输出并恢复传感器")
            time.sleep(.1)
    finally:
        feeder.stop()
    fatal = getattr(feeder, "fatal_error", None)
    if isinstance(fatal, BaseException) or isinstance(fatal, str) and fatal.strip():
        raise RuntimeError("传感器自检或恢复失败：%s" % fatal)
    log("非记录传感器自检完成；%s。逻辑周期/请求数不是 App 实测步数。" % (
        "已由 DI 驱动核对 NORMAL 与原始 XYZ 恢复" if mode == "android-di" else "shake 请求已停止"))


def _cadence_cli(value):
    if value == "auto":
        return None
    try:
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError("步频必须为 45～200 的整数或 auto")
        return validate_cadence_request(int(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def main():
    ap = argparse.ArgumentParser(description="校园定向打卡 + 配速闭环")
    ap.add_argument("--app", choices=APP_KEYS, default=LEPAO_KEY, help="目标应用：lepao（步道乐跑）或 sports-world（运动世界 7.4.01）")
    ap.add_argument("--pace", type=float, default=6.0, help="目标平均配速，分钟/公里（默认 6.0）")
    ap.add_argument("--cadence-spm", type=_cadence_cli, default=130, help="步频目标45～200，默认130；auto使用自动目标，均非App实测步频")
    ap.add_argument("--sensor-mode", choices=SENSOR_MODES, default="shake", help="传感器通道，默认原shake；android-di需明确选择，失败不自动切换")
    ap.add_argument("--sensor-test", action="store_true", help="仅在运动世界首页/历史详情页执行8周期非记录传感器自检，不点击GO或发送GPS")
    ap.add_argument("--km", type=float, default=2.05, help="目标里程（默认 2.05）")
    ap.add_argument("--cps", type=int, default=None, help="已打卡计数目标（乐跑默认 2，运动世界默认 3；请按学校规则调整）")
    ap.add_argument("--mandatory-cps", type=int, default=None, help="运动世界必经点目标（默认 1；自由跑 --cps 0 时默认 0）")
    ap.add_argument("--auto-start", action="store_true", help="若在首页则自动点击开始乐跑")
    ap.add_argument("--auto-finish", action="store_true", help="达标后自动长按结束并保存")
    ap.add_argument("--start-lat", type=float, default=None, help="起始点纬度（WGS-84，默认读环境变量 LEPAO_START_LAT 或内置示例）")
    ap.add_argument("--start-lon", type=float, default=None, help="起始点经度（WGS-84，默认读环境变量 LEPAO_START_LON 或内置示例）")
    ap.add_argument("--vm-index", type=int, default=None, help="MuMu 模拟器多开实例编号（默认读环境变量 MUMU_VM_INDEX，未设置则为 0）")
    ap.add_argument("--check", action="store_true", help="仅执行启动前环境与设备特征自检，不启动跑步")
    ap.add_argument("--read-state", action="store_true", help="只读取当前跑步页，不移动、不注入步频、不开始或结束记录")
    ap.add_argument("--prepare-route", action="store_true", help="在未记录的运动世界准备页校准五点地图，探测后恢复定位，不点击 GO")
    ap.add_argument("--apk", help="用于读取地图图标的运动世界 7.4.01 APK 路径")
    ap.add_argument("--route", help="运动世界起跑前生成的五点路线 JSON")
    ap.add_argument("--road-network", help="运动世界道路/障碍 GeoJSON（默认虚构示例 data/campus-example.geojson；请替换为适用地图）")
    ap.add_argument("--routing-mode", choices=("roads_only", "obstacle_avoidance"), default="obstacle_avoidance",
                    help="道路规划：严格沿路 roads_only；避开建筑 obstacle_avoidance")
    ap.add_argument("--jitter-m", type=float, default=3.0, help="GPS 相关浮动上限，0～3 米（默认 3）")
    ap.add_argument("--planning-method", choices=("automatic", "manual"), default="automatic",
                    help="自动完整规划或按手动路线点依次通行")
    ap.add_argument("--manual-waypoints-json", default="[]", help="手动路线点 JSON 数组 [[纬度,经度],...]，最多64点")
    ap.add_argument("--expected-plan-sha256", help=argparse.SUPPRESS)
    ap.add_argument("--route-output", default=".sports-world-route.json", help="地图校准输出文件（默认 .sports-world-route.json）")
    ap.add_argument("--skip-check", action="store_true", help="跳过启动前环境与设备特征自检")
    ap.add_argument("--stop-file", help=argparse.SUPPRESS)
    ap.add_argument("--parent-stdin", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--console-state", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    try:
        validate_cadence_request(args.cadence_spm)
    except ValueError as exc:
        ap.error(str(exc))
    profile = get_app_profile(args.app)
    if args.cps is None:
        args.cps = 3 if args.app == SPORTS_WORLD_KEY else 2
    if args.cps < 0 or not all(math.isfinite(value) and value > 0 for value in (args.km, args.pace)):
        ap.error("--cps 不能为负数，--km 和 --pace 必须大于 0")
    if args.mandatory_cps is not None and args.mandatory_cps < 0:
        ap.error("--mandatory-cps 不能为负数")
    if args.app == SPORTS_WORLD_KEY and args.mandatory_cps is not None and (
            args.mandatory_cps not in (0, 1) or args.mandatory_cps > args.cps):
        ap.error("运动世界 --mandatory-cps 必须为 0 或 1，且不能大于 --cps")
    if args.app == LEPAO_KEY and args.mandatory_cps not in (None, 0):
        ap.error("--mandatory-cps 仅适用于运动世界")
    if not math.isfinite(args.jitter_m) or not 0 <= args.jitter_m <= 3:
        ap.error("--jitter-m 必须为 0～3 米的有限数字")
    if sum((args.check, args.read_state, args.prepare_route, args.sensor_test)) > 1:
        ap.error("--check、--read-state、--prepare-route 和 --sensor-test 请分别执行")
    if args.sensor_test and args.app != SPORTS_WORLD_KEY:
        ap.error("--sensor-test 仅支持 --app sports-world 已知首页/历史页")
    if (args.prepare_route or args.route or args.road_network) and args.app != SPORTS_WORLD_KEY:
        ap.error("地图路线参数仅适用于 --app sports-world")
    if args.prepare_route and not args.apk:
        ap.error("--prepare-route 需要 --apk 指定本次适配的 APK")
    if (args.prepare_route and not 1 <= args.cps <= 5) or (args.route and not 0 <= args.cps <= 5):
        ap.error("五点校准的 --cps 必须为 1～5，道路执行可为 0～5")
    if args.app == SPORTS_WORLD_KEY and not (args.check or args.read_state or args.prepare_route or args.sensor_test or args.route):
        ap.error("运动世界请先 --prepare-route，再用 --route 指定起点和五点校准；自由跑也必须离线规划路线")
    if (args.start_lat is None) != (args.start_lon is None):
        ap.error("--start-lat 和 --start-lon 必须同时指定")
    try:
        from web_road_plans import validate_manual_waypoints
        manual_waypoints = validate_manual_waypoints(json.loads(args.manual_waypoints_json), args.planning_method)
    except (ValueError, TypeError) as exc:
        ap.error("手动路线参数无效：%s" % exc)

    # Validate the final --route value before discovering or starting a device.
    # Batch launchers may supply a default followed by a user override.
    route = None
    road_plan = None
    if args.route and not (args.check or args.read_state or args.prepare_route or args.sensor_test):
        try:
            route = PreparedRoute.load(args.route)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            ap.error("无法读取校准路线 %s：%s" % (args.route, exc))
        try:
            from campus_road_planner import plan_road_route
            road_plan = plan_road_route(route, args.road_network or DEFAULT_ROAD_NETWORK,
                                       count=args.cps, target_m=args.km * 1000, mode=args.routing_mode,
                                       jitter_m=args.jitter_m, planning_method=args.planning_method,
                                       manual_waypoints=manual_waypoints)
            if args.expected_plan_sha256:
                actual_hash = hashlib.sha256(road_plan.to_json().encode("utf-8")).hexdigest()
                if not re.fullmatch(r"[0-9a-fA-F]{64}", args.expected_plan_sha256) or not hmac.compare_digest(actual_hash, args.expected_plan_sha256.lower()):
                    ap.error("道路计划与控制台预览不一致，请重新规划后再启动；尚未连接设备")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            ap.error("道路规划失败（尚未连接设备）：%s" % exc)

    stop_path = Path(args.stop_file) if args.stop_file else None
    parent_closed = _watch_parent_input() if args.parent_stdin else None
    stop_requested = (lambda: (stop_path is not None and stop_path.is_file()) or
                       (parent_closed is not None and parent_closed.is_set())) if stop_path is not None or parent_closed is not None else None

    def check_cancel():
        if stop_requested is not None and stop_requested():
            raise KeyboardInterrupt("控制台请求停止任务")

    check_cancel()

    _lock_fh = None if args.check or args.read_state else _acquire_run_lock()

    vm_index = args.vm_index if args.vm_index is not None else int(os.environ.get("MUMU_VM_INDEX", "0"))
    os.environ["MUMU_VM_INDEX"] = str(vm_index)

    disc = discover_mumu()
    check_cancel()
    manager = disc.get("manager") or (MANAGER if os.path.exists(MANAGER) else None)

    # 1. 检测实例版本并确保模拟器已启动
    adb_host = "127.0.0.1"
    adb_port = 16384 + vm_index * 32
    if manager:
        try:
            chk = subprocess.run([manager, "info", "-v", str(vm_index)], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=15)
            info = _parse_vm_info(chk.stdout, vm_index)
            android_ver = str(info.get("android_version") or "").strip()
            major = _android_major_version(android_ver)
            if args.app == LEPAO_KEY and major is not None and major >= 15:
                print(
                    f"[警告] 当前 MuMu 实例 #{vm_index} 的系统版本为 Android {android_ver}。\n"
                    f"       官方版步道乐跑在 Android 15 上因加固壳 ART ABI 变更极易闪退！\n"
                    f"       强烈建议在 MuMu 多开器中新建 Android 12 实例（关闭 ROOT），并通过 --vm-index <编号> 指定该实例。",
                    flush=True,
                )
            adb_host = info.get("adb_host_ip") or adb_host
            adb_port = info.get("adb_port") or adb_port
            if not info.get("is_android_started"):
                check_cancel()
                ver_label = f"Android {android_ver}" if android_ver else "Android"
                if not info.get("is_process_started"):
                    print(f"正在唤醒 MuMu 模拟器实例 #{vm_index} ({ver_label})…", flush=True)
                    subprocess.run([manager, "control", "-v", str(vm_index), "launch"], capture_output=True, timeout=30)
                else:
                    print(f"MuMu 模拟器实例 #{vm_index} ({ver_label}) 正在启动中，等待就绪…", flush=True)
                for _ in range(60):
                    check_cancel()
                    time.sleep(2)
                    chk = subprocess.run([manager, "info", "-v", str(vm_index)], capture_output=True, text=True,
                                         encoding="utf-8", errors="replace", timeout=15)
                    info = _parse_vm_info(chk.stdout, vm_index)
                    if info.get("is_android_started"):
                        adb_host = info.get("adb_host_ip") or adb_host
                        adb_port = info.get("adb_port") or adb_port
                        break
                time.sleep(3)
        except Exception as exc:
            print(f"[提示] 查询或唤醒 MuMu 实例 #{vm_index} 异常：{exc}", flush=True)

    # 2. 确保 ADB 已连接且系统启动完成
    adb_bin = disc.get("adb")
    serial = f"{adb_host}:{adb_port}"
    if adb_bin:
        for _ in range(30):
            check_cancel()
            try:
                subprocess.run([adb_bin, "connect", serial], capture_output=True, timeout=15)
                boot = subprocess.run([adb_bin, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                                      capture_output=True, text=True, timeout=15)
                if boot.stdout.strip() == "1":
                    break
            except (subprocess.TimeoutExpired, Exception):
                pass
            time.sleep(2)

    client = MuMuLocationClient(vm_index=vm_index, manager_path=manager, adb_path=adb_bin)
    check_cancel()
    client._adb_serial = serial
    if args.sensor_test:
        try:
            run_sensor_test(client, sensor_mode=args.sensor_mode, cadence_spm=args.cadence_spm,
                            app=args.app, adb_path=adb_bin, serial=serial, stop_requested=stop_requested)
        finally:
            if _lock_fh is not None:
                _lock_fh.close()
        return
    if args.prepare_route:
        from sports_world_prepare import HomeMapPreparer
        from sports_world_vision import SportsWorldMapVision
        reader = SportsWorldReader(client, adb_path=adb_bin, serial=serial)
        preparer = HomeMapPreparer(client, reader, SportsWorldMapVision(args.apk), stop_requested=stop_requested)
        try:
            route = preparer.prepare(args.route_output)
        except (RuntimeError, ValueError) as exc:
            print("[校准失败] %s" % exc, flush=True)
            raise SystemExit(2) from None
        print("校准完成，已恢复原定位。路线只适用于当前这组五点；刷新点位后请重新校准。", flush=True)
        for point in route.plan(args.cps):
            print("  %s (%s)" % (point.name, "必经点" if point.mandatory else "普通点"), flush=True)
        return
    if args.check:
        res = run_preflight_check(client, vm_index=vm_index, app=args.app)
        raise SystemExit(0 if res["ok"] else 1)
    if args.read_state:
        if args.app == SPORTS_WORLD_KEY:
            reader = SportsWorldReader(client, adb_path=adb_bin, serial=serial)
            state = reader.read_state()
        else:
            state = read_screen_state(ScreenReader(adb_path=adb_bin, serial=serial))
        if state is None:
            print("未识别到 %s 正在记录的跑步数据；请进入跑步页并展开数据面板。" % profile.name, flush=True)
        else:
            print(state, flush=True)
        raise SystemExit(0 if state is not None else 2)
    if not args.skip_check:
        res = run_preflight_check(client, vm_index=vm_index, app=args.app)
        if not res["ok"]:
            raise RuntimeError("启动前自检未通过：%s" % "；".join(res["errors"]))
    check_cancel()
    client.ensure_gps_enabled()
    output_lock = threading.Lock()

    def console_log(message):
        # The state reader and control loop can log at the same time.
        with output_lock:
            print(message, flush=True)

    runner = CampusRunner(client, args.pace, args.km, args.cps,
                          auto_start=args.auto_start, auto_finish=args.auto_finish,
                          start_lat=args.start_lat, start_lon=args.start_lon,
                          adb_serial=serial, app=args.app, mandatory_needed=args.mandatory_cps, route=route,
                          stop_requested=stop_requested, console_state=args.console_state,
                          road_plan=road_plan, jitter_m=args.jitter_m,
                          cadence_spm=args.cadence_spm,
                          sensor_mode=args.sensor_mode,
                          log=console_log)
    try:
        runner.run()
    except FinishPendingError as exc:
        print("[结束待核对] %s" % exc, flush=True)
        raise SystemExit(3) from None
    except KeyboardInterrupt:
        runner._stop_outputs()
        print("\n已中断，定位停留在当前位置。")
    finally:
        if _lock_fh is not None:
            try:
                _lock_fh.close()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已取消任务。", flush=True)
    finally:
        _close_parent_input_watches()
