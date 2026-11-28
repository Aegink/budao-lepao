"""Reproducible offline stress checks; never connects to an emulator or server.

Example:
    python tools/offline_sports_world_check.py --route .sports-world-route.json \
        --report .offline-reports/sports-world.json

The event loop keeps moving the simulated device while a background screenshot
is pending. App metrics are captured at read start and delivered later, whereas
CampusRunner._read obtains its independent GPS readback at delivery time.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import heapq
import json
import math
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import campus_run
from app_profiles import SPORTS_WORLD
from campus_state import RunState
from lepao.geo import haversine, offset_meters
from sports_world_route import PreparedRoute, RoutePoint


@dataclass(frozen=True)
class Scenario:
    name: str
    latency: float = 1.65
    startup_delay: float = 0.0
    gps_lag: float = 0.0
    gps_bias_north: float = 0.0
    missing_start: float | None = None
    missing_duration: float = 0.0
    pause_start: float | None = None
    pause_duration: float = 0.0
    confirm_points: bool = True
    expected: str = "completed"


SCENARIOS = (
    Scenario("normal_read_1.65s"),
    Scenario("slow_read_3s", latency=3.0),
    Scenario("late_takeover_60s", startup_delay=60.0),
    Scenario("gps_bias_1.3m_lag_1s", gps_lag=1.0, gps_bias_north=1.3),
    Scenario("missing_6s_recovery", missing_start=40.0, missing_duration=6.0),
    Scenario("prolonged_missing", missing_start=40.0, missing_duration=1200.0, expected="stopped"),
    Scenario("pause_10s_resume", pause_start=40.0, pause_duration=10.0),
    Scenario("app_withholds_checkpoint", confirm_points=False, expected="stopped"),
)


class VirtualClock:
    def __init__(self):
        self.now = 1000.0
        self.start = self.now
        self.events = []
        self.serial = 0
        self.operations = 0

    def _guard(self):
        self.operations += 1
        if self.now - self.start > 35 * 60 or self.operations > 400000:
            raise AssertionError("offline simulation exceeded its time/iteration budget")

    def monotonic(self):
        self._guard()
        return self.now

    def time(self):
        return self.monotonic()

    def schedule(self, delay, callback):
        self.serial += 1
        heapq.heappush(self.events, (self.now + delay, self.serial, callback))

    def sleep(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise AssertionError("invalid virtual sleep")
        target = self.now + seconds
        while self.events and self.events[0][0] <= target:
            self.now, _, callback = heapq.heappop(self.events)
            self._guard()
            callback()
        self.now = target
        self._guard()


class SimulatedApp:
    def __init__(self, clock, route, scenario):
        self.clock, self.route, self.scenario = clock, route, scenario
        self.position = route.origin
        self.path = 0.0
        self.passed = set()
        self.entered = {}

    @property
    def wall_elapsed(self):
        return self.clock.now - self.clock.start

    @property
    def paused(self):
        start = self.scenario.pause_start
        return start is not None and start <= self.wall_elapsed < start + self.scenario.pause_duration

    @property
    def missing(self):
        start = self.scenario.missing_start
        return start is not None and start <= self.wall_elapsed < start + self.scenario.missing_duration

    @property
    def elapsed(self):
        paused_time = 0.0
        if self.scenario.pause_start is not None:
            paused_time = min(self.scenario.pause_duration,
                              max(0.0, self.wall_elapsed - self.scenario.pause_start))
        return int(self.scenario.startup_delay + self.wall_elapsed - paused_time)

    def tick(self):
        if self.paused:
            return
        for index, point in enumerate(self.route.points):
            if index in self.passed:
                continue
            if haversine(*self.position, point.latitude, point.longitude) > 25.0:
                self.entered.pop(index, None)
                continue
            entered = self.entered.setdefault(index, self.clock.now)
            if self.scenario.confirm_points and self.clock.now - entered >= 1.0:
                self.passed.add(index)

    def apply_gps(self, latitude, longitude):
        position = offset_meters(latitude, longitude, self.scenario.gps_bias_north, 0)
        if not self.paused:
            self.path += haversine(*self.position, *position)
        self.position = position
        self.tick()

    def capture(self):
        self.tick()
        if self.missing:
            return None
        return RunState(distance_m=math.floor(self.path / 10) * 10,
                        elapsed_s=self.elapsed, punched=len(self.passed),
                        control="继续跑步" if self.paused else "暂停")


class FakeClient:
    """Only activity inspection and in-memory GPS are implemented."""
    def __init__(self, app):
        self.app = app
        self.writes = []
        self.observed_status = "unknown"

    def gps_status(self):
        return {"location": self.app.position, "enabled": True, "satellites": 12}

    def set_wgs84(self, latitude, longitude):
        if self.observed_status != "running":
            raise AssertionError("GPS write occurred after a paused/missing state was delivered")
        self.writes.append((self.app.clock.now, latitude, longitude))
        apply = lambda: self.app.apply_gps(latitude, longitude)
        if self.app.scenario.gps_lag:
            self.app.clock.schedule(self.app.scenario.gps_lag, apply)
        else:
            apply()

    def adb_shell(self, *args):
        if args == ("dumpsys", "activity", "activities"):
            return ("topResumedActivity=ActivityRecord{offline u0 "
                    f"{SPORTS_WORLD.package}/.mvi.run.RunRandomActivity t1}}")
        raise AssertionError(f"unexpected device command: {args!r}")


class FakeReader:
    def __init__(self, *args, **kwargs):
        self.pending = None

    def read_state(self):
        return self.pending


class FakeFeeder:
    def __init__(self, *args, **kwargs):
        self.started = False
        self.stopped = False
        self.paused = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def set_cadence(self, cadence):
        pass


class EventWatcher:
    """Production watcher interface backed by deterministic scheduled reads."""
    def __init__(self, read_fn, app, client, interval=0.5, invalidate_on_miss=False):
        self.read_fn, self.app, self.client = read_fn, app, client
        self.interval, self.invalidate_on_miss = interval, invalidate_on_miss
        self.latest = None
        self.stamp = 0.0
        self.fatal = None
        self.stopped = False
        self.misses = 0
        self.first_missing_delivery = None
        self.read_count = 0
        self.pause_deliveries = 0

    def start(self):
        self._begin_read()

    def stop(self):
        self.stopped = True

    def _begin_read(self):
        if self.stopped:
            return
        captured = self.app.capture()
        started = self.app.clock.now

        def deliver():
            if self.stopped:
                return
            self.read_count += 1
            self.read_fn.__self__.reader.pending = captured
            try:
                state = self.read_fn()
            except Exception as exc:
                state = None
                self.fatal = f"{type(exc).__name__}: {exc}" if self.misses >= 4 else None
            if state is not None:
                self.latest, self.stamp = state, started
                self.misses = 0
                self.client.observed_status = "paused" if state.paused else "running"
                self.pause_deliveries += int(state.paused)
            else:
                if self.invalidate_on_miss:
                    self.latest = None
                self.misses += 1
                self.client.observed_status = "missing"
                if self.first_missing_delivery is None:
                    self.first_missing_delivery = self.app.clock.now
                if self.misses >= 12 and self.fatal:
                    return
            self.app.clock.schedule(self.interval, self._begin_read)

        self.app.clock.schedule(self.app.scenario.latency, deliver)

    def wait_fresh(self, since, timeout=10.0):
        end = self.app.clock.now + timeout
        while self.app.clock.now < end:
            if self.stamp >= since and self.latest is not None:
                return self.latest
            if self.fatal:
                raise RuntimeError("界面读取失败：" + self.fatal)
            self.app.clock.sleep(min(0.2, end - self.app.clock.now))
        return self.latest


def synthetic_route():
    origin = (0.1, 0.1)
    offsets = ((100, -220), (-80, -250), (-180, -250), (80, 50), (-100, 50))
    points = tuple(RoutePoint("mandatory" if index == 0 else f"ordinary-{index}",
                              *offset_meters(*origin, *offset), index == 0)
                   for index, offset in enumerate(offsets))
    return PreparedRoute(origin, points, (1080, 1920), ((0.0255, -2.014), (2.052, -0.0095)))


def _forbidden(*args, **kwargs):
    raise AssertionError("real subprocess, network, or device access is forbidden in this checker")


def run_case(route, scenario):
    clock = VirtualClock()
    app = SimulatedApp(clock, route, scenario)
    client = FakeClient(app)
    logs = []
    watcher = None
    runner = None
    error = None
    outcome = "error"

    def make_watcher(read_fn, interval=0.5, invalidate_on_miss=False):
        nonlocal watcher
        watcher = EventWatcher(read_fn, app, client, interval, invalidate_on_miss)
        return watcher

    with patch.object(campus_run, "time", clock), \
            patch.object(campus_run, "SportsWorldReader", FakeReader), \
            patch.object(campus_run, "SportsWorldController", lambda *a, **k: None), \
            patch.object(campus_run, "StepFeeder", FakeFeeder), \
            patch.object(campus_run, "StateWatcher", make_watcher), \
            patch.object(campus_run, "discover_mumu", side_effect=_forbidden), \
            patch.object(campus_run, "MuMuLocationClient", side_effect=_forbidden), \
            patch("subprocess.run", side_effect=_forbidden), \
            patch("subprocess.Popen", side_effect=_forbidden), \
            patch("socket.socket", side_effect=_forbidden):
        try:
            runner = campus_run.CampusRunner(client, 6.0, 2.05, 3, app="sports-world", route=route,
                                              legacy_simulation=True, sensor_mode="shake",
                                              watcher=True, auto_start=False, auto_finish=False,
                                              log=logs.append)
            runner.run()
            outcome = "completed"
        except RuntimeError as exc:
            outcome, error = "stopped", str(exc)
        except Exception as exc:
            outcome, error = "error", f"{type(exc).__name__}: {exc}"
        finally:
            if watcher is not None:
                watcher.stop()

    mandatory = any(route.points[index].mandatory for index in app.passed)
    pace = app.elapsed / (app.path / 1000) if app.path > 0 else None
    checks = {"outcome_matches": outcome == scenario.expected,
              "feeder_stopped": bool(runner is not None and runner.feeder.stopped)}
    stop_latency = None
    if scenario.expected == "completed":
        checks.update({"at_least_three_app_points": len(app.passed) >= 3,
                       "mandatory_app_point": mandatory,
                       "actual_distance_at_least_2050m": app.path >= 2050,
                       "pace_within_3_to_8_min_km": pace is not None and 180 <= pace <= 480})
        if scenario.pause_start is not None:
            checks["paused_snapshot_was_observed"] = bool(watcher and watcher.pause_deliveries)
    else:
        checks["no_false_success_log"] = not any("里程达标" in line for line in logs)
        if scenario.name == "prolonged_missing":
            if watcher and watcher.first_missing_delivery is not None:
                stop_latency = clock.now - watcher.first_missing_delivery
            checks["stopped_within_20s_of_missing_delivery"] = stop_latency is not None and stop_latency <= 20
        if not scenario.confirm_points:
            checks["no_unconfirmed_app_points"] = not app.passed
            checks["explicit_checkpoint_error"] = bool(error and "尚未确认打卡" in error)
    return {"scenario": scenario.name, "parameters": asdict(scenario),
            "expected_outcome": scenario.expected, "outcome": outcome,
            "passed": all(checks.values()), "checks": checks, "error": error,
            "actual_km": round(app.path / 1000, 4), "elapsed_s": app.elapsed,
            "pace_s_per_km": round(pace, 2) if pace is not None else None,
            "app_checkpoint_count": len(app.passed), "mandatory_app_confirmed": mandatory,
            "virtual_wall_s": round(clock.now - clock.start, 2),
            "first_missing_delivery_s": round(watcher.first_missing_delivery - clock.start, 2)
            if watcher and watcher.first_missing_delivery is not None else None,
            "stop_latency_s": round(stop_latency, 2) if stop_latency is not None else None,
            "last_gps_write_s": round(client.writes[-1][0] - clock.start, 2) if client.writes else None,
            "gps_write_count": len(client.writes), "read_count": watcher.read_count if watcher else 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline virtual-clock Sports World stress checks; no device or network")
    parser.add_argument("--route", help="Prepared route JSON; omission uses a clearly labelled synthetic route")
    parser.add_argument("--report", help="Optional output JSON report path")
    args = parser.parse_args(argv)
    try:
        route = PreparedRoute.load(args.route) if args.route else synthetic_route()
    except (OSError, ValueError) as exc:
        parser.error(f"cannot load route: {exc}")
    source = str(Path(args.route).resolve()) if args.route else "SYNTHETIC FALLBACK (not an observed campus map)"
    print("OFFLINE ONLY: no emulator, network, server, OCR, or sensor commands.", flush=True)
    print("Route: " + source, flush=True)
    results = []
    for scenario in SCENARIOS:
        result = run_case(route, scenario)
        results.append(result)
        pace = result["pace_s_per_km"]
        pace_text = f"{pace / 60:.2f} min/km" if pace is not None else "n/a"
        print(f"{'PASS' if result['passed'] else 'FAIL'} {scenario.name}: {result['outcome']} | "
              f"{result['actual_km']:.3f} km | {result['elapsed_s']} s | {pace_text} | "
              f"points={result['app_checkpoint_count']} mandatory={result['mandatory_app_confirmed']} | "
              f"reads={result['read_count']}", flush=True)
        if not result["passed"] or result["error"]:
            print("  " + (result["error"] or "failed checks: " + ", ".join(
                key for key, passed in result["checks"].items() if not passed)), flush=True)
        if result["stop_latency_s"] is not None:
            print(f"  stop_latency={result['stop_latency_s']:.2f}s last_gps_write={result['last_gps_write_s']}s", flush=True)
    report = {"offline_only": True, "route_source": source,
              "model": {"app_point_radius_m": 25, "app_dwell_s": 1,
                        "metric_resolution_m": 10, "watcher": "asynchronous virtual event queue",
                        "target_km": 2.05, "target_pace_min_km": 6, "target_points": 3,
                        "required_mandatory_points": 1},
              "overall_pass": all(result["passed"] for result in results), "results": results}
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print("Report: " + str(path.resolve()), flush=True)
    print("Overall: " + ("PASS" if report["overall_pass"] else "FAIL"), flush=True)
    return 0 if report["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
