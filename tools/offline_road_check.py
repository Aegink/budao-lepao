"""Replay a fresh RoadPlan through the real GPS output code, entirely offline.

This checks geometry and coordinate output, not App counters, GPS-provider
delivery, server acceptance or the actual accessibility of the source map.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import re
from pathlib import Path
import sys
from unittest.mock import patch


PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import campus_run  # noqa: E402
from campus_road_planner import RoadPlan, plan_road_route  # noqa: E402
from lepao.geo import haversine, meters_per_degree  # noqa: E402
from lepao.sensors import validate_cadence_request  # noqa: E402
from sports_world_follow import RoadPolylineCursor  # noqa: E402
from sports_world_route import PreparedRoute  # noqa: E402
from web_road_plans import read_road_plan, validate_manual_waypoints  # noqa: E402


STEP_M = .4
MAX_INPUT_BYTES = 24 * 1024 * 1024
MAX_STEPS = 1_000_000
_CADENCE_UNSET = object()


def _forbidden(*_args, **_kwargs):
    raise AssertionError("离线道路检查禁止连接设备、创建控制客户端或访问网络")


def offline_guard():
    stack = ExitStack()
    for target in ("subprocess.run", "subprocess.Popen", "socket.socket",
                   "campus_run.discover_mumu", "campus_run.MuMuLocationClient",
                   "campus_run.StepFeeder", "campus_run.SportsWorldReader",
                   "campus_run.SportsWorldController", "campus_run.make_sensor_feeder"):
        stack.enter_context(patch(target, side_effect=_forbidden))
    return stack


def _json_file(path):
    with Path(path).open("rb") as stream:
        payload = stream.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError("离线输入文件超过读取限制")

    def invalid(value):
        raise ValueError("离线输入含非有限数值：" + value)
    return json.loads(payload.decode("utf-8"), parse_constant=invalid)


def _resolve(project, value):
    path = Path(value)
    return (path if path.is_absolute() else project / path).resolve()


def load_plan(*, project_dir=PROJECT_DIR, cache=None, config=None, route=None,
              road_network=None, routing_mode=None, jitter_m=None, km=None, cps=None,
              expected_plan_sha256=None, planning_method=None, manual_waypoints=None,
              cadence_spm=_CADENCE_UNSET, sensor_mode=None):
    """Prefer a fresh cache; explicit parameters compute without saving cache."""
    project = Path(project_dir).resolve()
    explicit = any(value is not None for value in (config, route, road_network, routing_mode, jitter_m,
                                                  km, cps, planning_method, manual_waypoints))
    if cache is not None and explicit:
        raise ValueError("--cache 与重新规划参数请分别使用")
    with offline_guard():
        if not explicit:
            path = _resolve(project, cache) if cache is not None else project / ".webui" / "road-plan.json"
            if path.name != "road-plan.json" or path.parent.name != ".webui":
                raise ValueError("缓存必须是项目 .webui/road-plan.json，以便核验源文件和算法指纹")
            project = path.parent.parent
            container = _json_file(path)
            cached = container.get("result") if isinstance(container, dict) else None
            settings = cached.get("config") if isinstance(cached, dict) else None
            if not isinstance(settings, dict):
                raise ValueError("道路缓存没有可核验的配置快照")
            settings = dict(settings)
            settings.setdefault("cadence_spm", 130)
            settings.setdefault("sensor_mode", "shake")
            if cadence_spm is not _CADENCE_UNSET:
                settings["cadence_spm"] = validate_cadence_request(cadence_spm)
            if sensor_mode is not None:
                settings["sensor_mode"] = campus_run.validate_sensor_mode(sensor_mode)
            envelope = read_road_plan(project, settings, route_verified=False)
            if not envelope["available"] or envelope["status"] != "ready":
                raise ValueError("道路缓存不再有效，请先重新规划：" + str(envelope.get("error") or envelope["status"]))
            plan = RoadPlan.from_dict(envelope["plan"])
            digest = hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest()
            if digest != envelope["plan_sha256"]:
                raise ValueError("缓存道路计划哈希与实际解析结果不一致")
            _check_expected(digest, expected_plan_sha256)
            return plan, {"kind": "fresh-cache", "path": str(path), "project_dir": str(project),
                          "config": settings, "signature": envelope["signature"], "plan_sha256": digest}

        settings = {"app": "sports-world", "route_path": ".sports-world-route.json",
                    "road_path": "data/campus-example.geojson", "routing_mode": "obstacle_avoidance",
                    "jitter_m": 3.0, "km": 2.05, "cps": 3,
                    "planning_method": "automatic", "manual_waypoints": [], "cadence_spm": 130,
                    "sensor_mode": "shake"}
        if config is not None:
            loaded = _json_file(_resolve(project, config))
            loaded = loaded.get("config", loaded) if isinstance(loaded, dict) else loaded
            if not isinstance(loaded, dict):
                raise ValueError("--config 必须包含配置对象")
            settings.update(loaded)
        for key, value in (("route_path", route), ("road_path", road_network), ("routing_mode", routing_mode),
                           ("jitter_m", jitter_m), ("km", km), ("cps", cps),
                           ("planning_method", planning_method), ("manual_waypoints", manual_waypoints)):
            if value is not None:
                settings[key] = value
        if settings["app"] != "sports-world":
            raise ValueError("本工具仅检查运动世界道路计划")
        if cadence_spm is not _CADENCE_UNSET:
            settings["cadence_spm"] = validate_cadence_request(cadence_spm)
        if sensor_mode is not None:
            settings["sensor_mode"] = campus_run.validate_sensor_mode(sensor_mode)
        settings["manual_waypoints"] = validate_manual_waypoints(settings["manual_waypoints"], settings["planning_method"])
        prepared = PreparedRoute.load(_resolve(project, settings["route_path"]))
        plan = plan_road_route(prepared, _resolve(project, settings["road_path"]),
                               count=settings["cps"], target_m=settings["km"] * 1000,
                               mode=settings["routing_mode"], jitter_m=settings["jitter_m"],
                               planning_method=settings["planning_method"], manual_waypoints=settings["manual_waypoints"])
        digest = hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest()
        _check_expected(digest, expected_plan_sha256)
        return plan, {"kind": "explicit-offline-plan", "project_dir": str(project), "config": settings,
                      "plan_sha256": digest}


def _check_expected(actual, expected):
    if expected is not None and (not re.fullmatch(r"[0-9a-fA-F]{64}", expected) or actual != expected.lower()):
        raise ValueError("离线计划与当前控制台计划哈希不一致，请重新规划；未执行任何模拟或设备动作")


def _cadence_argument(value):
    if value == "auto":
        return None
    try:
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError("步频必须为整数或auto")
        return validate_cadence_request(int(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


class _SafetyAudit:
    """Bind each accepted GPS coordinate to actual in-memory safety checks."""
    def __init__(self, safety):
        self.safety = safety
        self.last_point = None
        self.last_segment = None

    def contains_safe(self, position, mode=None):
        passed = self.safety.contains_safe(position, mode=mode)
        self.last_point = (tuple(position), passed, mode)
        return passed

    def segment_allowed(self, start, end, mode=None):
        passed = self.safety.segment_allowed(start, end, mode=mode)
        self.last_segment = (tuple(start), tuple(end), passed, mode)
        return passed


class _CoordinatesOnly:
    def __init__(self, origin):
        self.position = tuple(origin)
        self.writes = []

    def set_wgs84(self, latitude, longitude):
        self.position = (latitude, longitude)
        self.writes.append(self.position)
        return True


class _Feeder:
    def __init__(self):
        self.paused = False

    def pause(self):
        self.paused = True


def _length(path):
    return sum(haversine(*a, *b) for a, b in zip(path, path[1:]))


def run_checks(plan):
    """Replay the entire displayed path plus one identical extension loop."""
    geometry = {"完整主路径": True, "同一扩展环完整一圈": True,
                "跨越拐角保留顶点": True, "理想弧长没有跨弯抄近路": True}
    jitter = {"浮动不超过三米及计划上限": True, "偏移位于前方正负50度": True,
              "相邻GPS输出没有反向位移": True, "拐点浮动归零": True}
    safety_checks = {"每个输出通过真实点位安全检查": True,
                     "相邻输出整段通过真实安全检查": True, "接入后所有落点和整段仅走真实道路": True,
                     "扩展环全程只走真实道路": True, "未调用设备或网络": True}
    total_steps = writes = held = vertices = 0
    maximum_offset = maximum_angle = 0.0
    minimum_forward = None
    failure = None
    ideal_distance = 0.0
    client = _CoordinatesOnly(plan.origin)
    audit = _SafetyAudit(plan.safety)
    road_audit = _SafetyAudit(plan.road_safety)
    runner = campus_run.CampusRunner.__new__(campus_run.CampusRunner)
    runner.stop_requested = None
    runner.road_safety = audit
    runner.road_only_safety = road_audit
    runner.road_plan = plan
    runner._road_join_distance_m = campus_run.CampusRunner._validated_road_join(plan)
    runner.jitter_m = plan.jitter_m
    runner.lat, runner.lon = plan.origin
    runner._last_output_fix = tuple(plan.origin)
    runner.c = client
    runner.feeder = _Feeder()
    cursor = RoadPolylineCursor(plan)
    main_m, loop_m = _length(plan.path), _length(plan.extension_loop)
    target = main_m + loop_m
    expected_vertices = [end for path in (plan.path, plan.extension_loop)
                         for start, end in zip(path, path[1:]) if haversine(*start, *end) > 1e-8]
    observed_vertices = []
    step = None
    try:
        with offline_guard():
            while cursor.distance_m < target - 1e-7:
                total_steps += 1
                if total_steps > MAX_STEPS:
                    raise RuntimeError("离线步进超过上限，可能存在无法推进的路径")
                before = cursor.distance_m
                cursor.advance(min(STEP_M, target - before))
                if not cursor.last_steps or cursor.distance_m <= before:
                    raise RuntimeError("折线路径没有按弧长推进")
                for step in cursor.last_steps:
                    ideal_distance = step.distance_m
                    previous = client.position
                    old_count = len(client.writes)
                    campus_run.CampusRunner._apply_road_position(runner, step)
                    outputs = client.writes[old_count:]
                    point_mode = "roads_only" if step.distance_m >= runner._road_join_distance_m - 1e-6 else "obstacle_avoidance"
                    segment_mode = "roads_only" if step.distance_m > runner._road_join_distance_m + 1e-6 else "obstacle_avoidance"
                    point_audit = road_audit if point_mode == "roads_only" else audit
                    segment_audit = road_audit if segment_mode == "roads_only" else audit
                    if not outputs:
                        held += 1
                    for output in outputs:
                        writes += 1
                        mlat, mlon = meters_per_degree(step.position[0])
                        dn, de = ((output[0] - step.position[0]) * mlat,
                                  (output[1] - step.position[1]) * mlon)
                        offset = math.hypot(dn, de)
                        forward = dn * step.north_unit + de * step.east_unit
                        angle = math.degrees(math.acos(max(-1.0, min(1.0, forward / offset)))) if offset > 1e-6 else 0.0
                        actual_forward = ((output[0] - previous[0]) * mlat * step.north_unit
                                          + (output[1] - previous[1]) * mlon * step.east_unit)
                        maximum_offset, maximum_angle = max(maximum_offset, offset), max(maximum_angle, angle)
                        minimum_forward = actual_forward if minimum_forward is None else min(minimum_forward, actual_forward)
                        jitter["浮动不超过三米及计划上限"] &= offset <= min(3.0, plan.jitter_m) + 1e-5
                        jitter["偏移位于前方正负50度"] &= angle <= 50.0001
                        jitter["相邻GPS输出没有反向位移"] &= actual_forward >= -1e-6
                        point_verified = point_audit.last_point == (tuple(output), True, point_mode)
                        segment_verified = segment_audit.last_segment == (tuple(previous), tuple(output), True, segment_mode)
                        safety_checks["每个输出通过真实点位安全检查"] &= point_verified
                        safety_checks["相邻输出整段通过真实安全检查"] &= segment_verified
                        if step.distance_m > runner._road_join_distance_m + 1e-6:
                            safety_checks["接入后所有落点和整段仅走真实道路"] &= point_verified and segment_verified
                        if step.distance_m > main_m + 1e-6:
                            safety_checks["扩展环全程只走真实道路"] &= point_verified and segment_verified
                        previous = output
                    if step.remaining_m <= 1e-7:
                        vertices += 1
                        observed_vertices.append(tuple(step.position))
                        jitter["拐点浮动归零"] &= bool(outputs) and haversine(*client.position, *step.position) <= .001
                    if not all((*jitter.values(), *safety_checks.values())):
                        raise RuntimeError("GPS 输出约束检查失败")
            geometry["完整主路径"] = cursor.distance_m >= main_m
            geometry["同一扩展环完整一圈"] = (cursor.on_extension and abs(cursor.distance_m - target) <= 1e-5
                                                   and haversine(*cursor.position, *plan.extension_loop[-1]) <= .001)
            geometry["跨越拐角保留顶点"] = (len(observed_vertices) == len(expected_vertices)
                                                 and all(haversine(*a, *b) <= .001
                                                         for a, b in zip(observed_vertices, expected_vertices)))
            geometry["理想弧长没有跨弯抄近路"] = abs(cursor.distance_m - target) <= 1e-5
    except Exception as exc:
        failure = {"message": "%s: %s" % (type(exc).__name__, exc),
                   "ideal_distance_m": round(ideal_distance, 6), "step": total_steps,
                   "ideal_position": list(step.position) if step is not None else None,
                   "last_output": list(client.position)}
        if isinstance(exc, AssertionError) and "禁止" in str(exc):
            safety_checks["未调用设备或网络"] = False
        geometry["完整主路径"] = cursor.distance_m >= main_m
        geometry["同一扩展环完整一圈"] = False
    stats = {"mode": plan.mode, "jitter_m": plan.jitter_m, "step_m": STEP_M,
             "main_distance_m": round(main_m, 6), "extension_loop_m": round(loop_m, 6),
             "ideal_distance_m": round(cursor.distance_m, 6), "gps_write_count": writes,
             "held_steps": held, "vertices_observed": vertices,
             "max_offset_m": round(maximum_offset, 6), "max_cone_angle_degrees": round(maximum_angle, 6),
             "min_actual_forward_m": round(minimum_forward, 6) if minimum_forward is not None else None}
    results = []
    for scenario, checks in (("完整路线与同一扩展环逐段执行", geometry),
                              ("计划上限内前向浮动、转角收缩与不倒退", jitter),
                              ("建筑净空、校园边界与整段通行约束", safety_checks)):
        results.append({"scenario": scenario, "passed": failure is None and all(checks.values()),
                        "checks": checks, "error": failure["message"] if failure else None,
                        "statistics": stats, "failure": failure})
    return {"offline_only": True, "validation_kind": "road-execution",
            "overall_pass": all(result["passed"] for result in results),
            "scope": "仅验证离线几何与GPS输出模型；不证明App计数、系统定位交付、服务端成绩或实际校园通行状态。",
            "model": {"step_m": STEP_M, "extension_laps": 1, "jitter_max_m": plan.jitter_m,
                      "forward_cone_total_degrees": 100, "mode": plan.mode,
                      "planning_method": plan.planning_method,
                      "clearance_m": plan.geometry_metadata.get("clearance_m"),
                      "road_join_path_index": plan.road_join_path_index,
                      "road_join_distance_m": plan.road_join_distance_m,
                      "road_join_position": list(plan.road_join_position)},
            "plan_sha256": hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest(),
            "source": plan.source_metadata, "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线道路执行检查：不连接设备、不访问网络、不开始跑步")
    parser.add_argument("--project-dir", default=str(PROJECT_DIR))
    parser.add_argument("--cache", "--plan-cache", dest="cache", help="项目 .webui/road-plan.json；默认读取当前项目缓存")
    parser.add_argument("--expected-plan-sha256", help="要求匹配控制台当前计划哈希；不符立即退出")
    parser.add_argument("--config", help="明确重新离线规划使用的配置 JSON，不改控制台缓存")
    parser.add_argument("--route", help="明确重新规划使用的校准路线")
    parser.add_argument("--road-network", "--network", dest="road_network", help="道路/障碍 GeoJSON")
    parser.add_argument("--routing-mode", choices=("obstacle_avoidance", "roads_only"))
    parser.add_argument("--jitter-m", type=float)
    parser.add_argument("--km", type=float)
    parser.add_argument("--cps", type=int)
    parser.add_argument("--cadence-spm", type=_cadence_argument, default=_CADENCE_UNSET,
                        help="本次执行步频快照45～200或auto；仅更新报告元数据，不重算几何或发送shake")
    parser.add_argument("--sensor-mode", choices=campus_run.SENSOR_MODES,
                        help="本次传感器通道快照；仅更新报告元数据，不访问任何传感器")
    parser.add_argument("--planning-method", choices=("automatic", "manual"))
    parser.add_argument("--manual-waypoints-json", help="完整手动路线点的 JSON 数组，最多64点")
    parser.add_argument("--report", help="输出 JSON；默认 .offline-reports/road-execution.json")
    args = parser.parse_args(argv)
    project = Path(args.project_dir).resolve()
    invalid_input = False
    try:
        plan, input_info = load_plan(project_dir=project, cache=args.cache, config=args.config,
                                     route=args.route, road_network=args.road_network,
                                     routing_mode=args.routing_mode, jitter_m=args.jitter_m,
                                     km=args.km, cps=args.cps, expected_plan_sha256=args.expected_plan_sha256,
                                     planning_method=args.planning_method,
                                     manual_waypoints=json.loads(args.manual_waypoints_json) if args.manual_waypoints_json is not None else None,
                                     cadence_spm=args.cadence_spm, sensor_mode=args.sensor_mode)
        report = run_checks(plan)
        report["input"] = input_info
        report["config"] = input_info["config"]
        project = Path(input_info["project_dir"])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        invalid_input = True
        report = {"offline_only": True, "validation_kind": "road-execution", "overall_pass": False,
                  "config": {}, "plan_sha256": None,
                  "results": [{"scenario": "道路计划输入与缓存新鲜度", "passed": False,
                               "checks": {"有效输入": False}, "error": str(exc)}]}
    destination = _resolve(project, args.report) if args.report else project / ".offline-reports" / "road-execution.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print("纯离线道路检查：不连接设备、不开始或提交跑步记录。", flush=True)
    for result in report["results"]:
        print(("通过 " if result["passed"] else "失败 ") + result["scenario"], flush=True)
        if result.get("error"):
            print("  " + result["error"], flush=True)
    print("报告：" + str(destination), flush=True)
    return 2 if invalid_input else (0 if report["overall_pass"] else 1)


if __name__ == "__main__":
    raise SystemExit(main())
