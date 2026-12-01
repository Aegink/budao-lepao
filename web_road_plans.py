"""Explicit offline road planning and lightweight, provenance-bound previews.

Reading a preview never plans a route, validates all geometric segments, uses
the network, or communicates with a device. Cache readiness is independent of
the caller's current calibration verification; it cannot grant that permission.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading


CACHE_SCHEMA_VERSION = 1
PLAN_SCHEMA_VERSION = 1
MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_CACHE_BYTES = 24 * 1024 * 1024
PLANNER_SOURCE = Path(__file__).resolve().with_name("campus_road_planner.py")
CACHE_LOGIC_SOURCE = Path(__file__).resolve()
_BUILD_LOCK = threading.Lock()
_ERROR_LOCK = threading.Lock()
_UNPERSISTED_ERRORS = {}


def _canonical(value, *, indent=None):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      indent=indent, separators=None if indent is not None else (",", ":"))


def validate_manual_waypoints(value, planning_method="automatic"):
    if planning_method not in ("automatic", "manual"):
        raise ValueError("规划方式必须为 automatic 或 manual")
    if not isinstance(value, list) or len(value) > 64:
        raise ValueError("手动路线必须为最多 64 个经纬度点的数组")
    points = []
    for point in value:
        if not _coordinate(point) or abs(point[0]) > 85:
            raise ValueError("手动路线点必须为有限且非布尔值的 [纬度, 经度]，规划纬度范围为 -85～85")
        points.append([float(point[0]), float(point[1])])
    if planning_method == "manual" and not points:
        raise ValueError("手动规划至少需要 1 个路线点")
    return points


def _snapshot(config):
    if not isinstance(config, dict):
        raise ValueError("道路规划配置必须为对象")
    result = json.loads(_canonical(config))
    result.setdefault("planning_method", "automatic")
    result["manual_waypoints"] = validate_manual_waypoints(result.get("manual_waypoints", []), result["planning_method"])
    if result.get("app") != "sports-world":
        raise ValueError("道路规划仅适用于运动世界")
    for name in ("road_path", "route_path"):
        value = result.get(name)
        if (not isinstance(value, str) or not value.strip() or len(value) > 4096
                or any(char in value for char in ("\0", "\r", "\n"))):
            raise ValueError("请填写有效的 %s 文件路径" % name)
    if result.get("routing_mode") not in ("obstacle_avoidance", "roads_only"):
        raise ValueError("道路模式必须为 obstacle_avoidance 或 roads_only")
    if type(result.get("cps")) is not int or not 0 <= result["cps"] <= 5:
        raise ValueError("道路规划打卡数必须为 0～5")
    for name, minimum, maximum in (("km", .001, 100), ("jitter_m", 0, 3)):
        value = result.get(name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not minimum <= value <= maximum):
            raise ValueError("%s 必须为范围内的有限数字" % name)
    return result


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _config_key(config):
    return _sha(_canonical(geometry_config(config)).encode("utf-8"))


def geometry_config(config):
    """Sensor transport and cadence do not alter the path geometry."""
    return {key: value for key, value in config.items() if key not in ("cadence_spm", "sensor_mode")}


def _path(project_dir, value):
    path = Path(value)
    return (path if path.is_absolute() else Path(project_dir) / path).resolve()


def _cache_path(project_dir):
    return Path(project_dir).resolve() / ".webui" / "road-plan.json"


def _read_bytes(path, limit):
    with Path(path).open("rb") as stream:
        data = stream.read(limit + 1)
        stat = os.fstat(stream.fileno())
    if len(data) > limit:
        raise ValueError("文件超过道路规划读取限制：%s" % path)
    return data, stat


def _json(data):
    def invalid_constant(value):
        raise ValueError("JSON 含非有限数值：" + value)

    def finite_float(value):
        number = float(value)
        return number if math.isfinite(number) else invalid_constant(value)

    return json.loads(data.decode("utf-8-sig"), parse_constant=invalid_constant, parse_float=finite_float)


def _inputs(project_dir, config):
    fingerprints, payloads = {}, {}
    for name, field in (("route", "route_path"), ("road", "road_path")):
        path = _path(project_dir, config[field])
        payload, stat = _read_bytes(path, MAX_SOURCE_BYTES)
        fingerprints[name] = {"path": str(path), "sha256": _sha(payload),
                               "mtime_ns": stat.st_mtime_ns, "size": len(payload)}
        payloads[name] = payload
    planner_payload, _ = _read_bytes(PLANNER_SOURCE, MAX_SOURCE_BYTES)
    fingerprints["planner_sha256"] = _sha(planner_payload)
    cache_payload, _ = _read_bytes(CACHE_LOGIC_SOURCE, MAX_SOURCE_BYTES)
    fingerprints["cache_logic_sha256"] = _sha(cache_payload)
    signature = _sha(_canonical({"config": geometry_config(config), "inputs": fingerprints}).encode("utf-8"))
    return signature, fingerprints, payloads


def _empty(config, route_verified, status="missing", error=None):
    return {"available": False, "status": status, "signature": None,
            "plan_sha256": None, "config_key": _config_key(config), "config": config,
            "plan": None, "map": {"type": "FeatureCollection", "features": []},
            "error": error, "source": {}, "route_verified": route_verified is True}


def _map(payload):
    result = _json(payload)
    if (not isinstance(result, dict) or result.get("type") != "FeatureCollection"
            or not isinstance(result.get("features"), list)):
        raise ValueError("道路背景必须为 GeoJSON FeatureCollection")
    return result


def _background(project_dir, config):
    try:
        payload, _ = _read_bytes(_path(project_dir, config["road_path"]), MAX_SOURCE_BYTES)
        return _map(payload)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {"type": "FeatureCollection", "features": []}


def _source(map_data, config, fingerprints=None):
    properties = map_data.get("properties")
    result = dict(properties) if isinstance(properties, dict) else {}
    result.setdefault("notice", "本地平面道路与灰色建筑近似数据，不代表官方校道测绘或实时通行信息。")
    result["network_path"] = config.get("road_path")
    if fingerprints:
        result.update(network_path=fingerprints["road"]["path"],
                      network_sha256=fingerprints["road"]["sha256"],
                      planner_sha256=fingerprints["planner_sha256"])
    return result


def _coordinate(value):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(not isinstance(item, bool) and isinstance(item, (int, float))
                    and math.isfinite(item) for item in value)
            and abs(value[0]) <= 90 and abs(value[1]) <= 180)


def _basic_plan(plan, config):
    """Check cache shape/metadata and its digest, without geometric planning."""
    if (not isinstance(plan, dict) or plan.get("schema_version") != PLAN_SCHEMA_VERSION
            or plan.get("coordinate_system") != "WGS-84"
            or plan.get("mode") != config["routing_mode"]
            or type(plan.get("count")) is not int or plan["count"] != config["cps"]
            or plan.get("jitter_m") != config["jitter_m"]
            or plan.get("planning_method") != config["planning_method"]
            or plan.get("manual_waypoints") != config["manual_waypoints"]
            or plan.get("target_m") != config["km"] * 1000):
        raise ValueError("缓存道路计划元数据与配置不一致")
    path, loop = plan.get("path"), plan.get("extension_loop")
    if (not isinstance(path, (list, tuple)) or len(path) < 2
            or not isinstance(loop, (list, tuple)) or len(loop) < 3
            or any(not _coordinate(point) for point in (*path, *loop))
            or not _coordinate(plan.get("origin"))
            or list(path[0]) != list(plan["origin"])
            or list(path[-1]) != list(loop[0]) or list(loop[0]) != list(loop[-1])
            or all(list(point) == list(loop[0]) for point in loop[1:])):
        raise ValueError("缓存道路折线无效或不连续")
    checkpoints = plan.get("checkpoints")
    manual = config["planning_method"] == "manual"
    if (not isinstance(checkpoints, (list, tuple))
            or (not config["cps"] <= len(checkpoints) <= 5 if manual else len(checkpoints) != config["cps"])
            or any(not isinstance(stop, dict) for stop in checkpoints)
            or not isinstance(plan.get("source_metadata"), dict)):
        raise ValueError("缓存道路点位或来源元数据无效")
    join_index, join_distance = plan.get("road_join_path_index"), plan.get("road_join_distance_m")
    if (type(join_index) is not int or not 0 <= join_index < len(path)
            or isinstance(join_distance, bool) or not isinstance(join_distance, (int, float))
            or not math.isfinite(join_distance) or join_distance < 0
            or not _coordinate(plan.get("road_join_position"))
            or list(plan["road_join_position"]) != list(path[join_index])):
        raise ValueError("缓存道路接入阶段元数据无效")
    return _sha(_canonical(plan, indent=2).encode("utf-8"))


def _atomic_save(project_dir, envelope):
    destination = _cache_path(project_dir)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = _canonical({"cache_schema_version": CACHE_SCHEMA_VERSION,
                          "result_sha256": _sha(_canonical(envelope).encode("utf-8")),
                          "result": envelope}, indent=2).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix="road-plan-", suffix=".tmp",
                                         dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    with _ERROR_LOCK:
        _UNPERSISTED_ERRORS.pop(str(destination), None)


def _save_or_error(project_dir, envelope):
    try:
        # New plan metadata can contain tuples; return the same JSON value
        # shapes as subsequent cached GETs rather than leaking Python types.
        envelope = _json(_canonical(envelope).encode("utf-8"))
        _atomic_save(project_dir, envelope)
        return envelope
    except (OSError, ValueError) as exc:
        failed = dict(envelope, available=False, status="error", plan=None, plan_sha256=None,
                      error="无法保存道路规划状态：%s；请修复本地缓存权限后重新规划" % exc)
        # Never reveal the previous ready cache after a failed explicit attempt
        # in this process, even when the filesystem cannot persist invalidation.
        with _ERROR_LOCK:
            _UNPERSISTED_ERRORS[str(_cache_path(project_dir))] = failed
        return failed


def _unavailable(envelope, status, reason, route_verified):
    return dict(envelope, available=False, status=status, error=reason,
                plan=None, plan_sha256=None, route_verified=route_verified is True)


def _current_map_preview(project_dir, config, route_verified, status="missing", reason=None):
    result = _empty(config, route_verified, status, reason)
    result["map"] = _background(project_dir, config)
    result["source"] = _source(result["map"], config)
    return result


def clear_road_plan(project_dir):
    """Discard the derived plan when the user explicitly changes maps."""
    destination = _cache_path(project_dir)
    with _BUILD_LOCK, _ERROR_LOCK:
        destination.unlink(missing_ok=True)
        _UNPERSISTED_ERRORS.pop(str(destination), None)


def read_road_plan(project_dir, config, route_verified=False):
    """Read cached preview only; changed inputs hide all executable geometry."""
    try:
        config = _snapshot(config)
    except (ValueError, TypeError, OverflowError) as exc:
        return _empty({}, route_verified, "error", str(exc))
    destination = _cache_path(project_dir)
    try:
        with _ERROR_LOCK:
            memory_error = _UNPERSISTED_ERRORS.get(str(destination))
            payload = _read_bytes(destination, MAX_CACHE_BYTES)[0] if memory_error is None else None
        if memory_error is not None:
            cached = _json(_canonical(memory_error).encode("utf-8"))
        else:
            container = _json(payload)
            if not isinstance(container, dict) or container.get("cache_schema_version") != CACHE_SCHEMA_VERSION:
                raise ValueError("道路规划缓存格式无效")
            cached = container.get("result")
            if container.get("result_sha256") != _sha(_canonical(cached).encode("utf-8")):
                raise ValueError("道路规划缓存内容指纹无效")
        if (not isinstance(cached, dict) or cached.get("status") not in ("ready", "error")
                or not isinstance(cached.get("config"), dict)
                or not isinstance(cached.get("map"), dict) or cached["map"].get("type") != "FeatureCollection"
                or not isinstance(cached["map"].get("features"), list)
                or not isinstance(cached.get("source"), dict)):
            raise ValueError("道路规划缓存内容无效")
        if cached.get("config_key") != _config_key(cached["config"]):
            raise ValueError("道路规划缓存配置指纹无效")
        if geometry_config(cached["config"]) != geometry_config(config):
            return _current_map_preview(project_dir, config, route_verified, "stale",
                                        "运行参数已变化，请重新规划完整路线")
        if cached["status"] == "error" and cached.get("signature") is None:
            return _current_map_preview(project_dir, config, route_verified, "error",
                                        cached.get("error") or "上次规划未完成")
        try:
            signature, _, _ = _inputs(project_dir, config)
        except (OSError, ValueError, UnicodeError) as exc:
            return _current_map_preview(project_dir, config, route_verified, "stale",
                                        "校准或道路来源不可读取，请重新规划：%s" % exc)
        if cached.get("signature") != signature:
            return _current_map_preview(project_dir, config, route_verified, "stale",
                                        "校准、道路文件或规划算法已变化，请重新规划完整路线")
        if cached["status"] == "error":
            return _unavailable(cached, "error", cached.get("error") or "上次道路规划失败", route_verified)
        if cached.get("available") is not True or _basic_plan(cached.get("plan"), config) != cached.get("plan_sha256"):
            raise ValueError("缓存道路计划完整性校验失败，请重新规划")
        # Geometry bindings are equal here. Expose the current execution-only
        # settings in the response without rewriting cached plan provenance.
        return dict(cached, config=dict(config), route_verified=route_verified is True)
    except FileNotFoundError:
        return _current_map_preview(project_dir, config, route_verified)
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError) as exc:
        return _current_map_preview(project_dir, config, route_verified, "error",
                                    "道路规划缓存无法确认：%s" % exc)


def build_road_plan(project_dir, config, route_verified=False):
    """Explicitly plan locally and atomically replace this attempt's cache."""
    with _BUILD_LOCK:
        try:
            config = _snapshot(config)
        except (ValueError, TypeError, OverflowError) as exc:
            return _save_or_error(project_dir, _empty({}, route_verified, "error", str(exc)))
        result = _empty(config, route_verified, "error", "本次道路规划尚未成功完成，旧计划已停用")
        result["map"] = _background(project_dir, config)
        result["source"] = _source(result["map"], config)
        try:
            signature, fingerprints, payloads = _inputs(project_dir, config)
            result.update(signature=signature, map=_map(payloads["road"]))
            result["source"] = _source(result["map"], config, fingerprints)
            pending = _save_or_error(project_dir, result)
            if pending["error"] != result["error"]:
                return pending
            from campus_road_planner import plan_road_route
            from sports_world_route import PreparedRoute

            prepared = PreparedRoute.load(fingerprints["route"]["path"])
            plan = plan_road_route(prepared, fingerprints["road"]["path"], count=config["cps"],
                                   target_m=config["km"] * 1000, mode=config["routing_mode"],
                                   jitter_m=config["jitter_m"], planning_method=config["planning_method"],
                                   manual_waypoints=config["manual_waypoints"])
            after_signature, _, _ = _inputs(project_dir, config)
            if after_signature != signature:
                raise ValueError("规划期间校准、道路文件或算法发生变化；本次结果未保存，请重新规划")
            serialized = plan.to_json()
            plan_data = _json(serialized.encode("utf-8"))
            if _basic_plan(plan_data, config) != _sha(serialized.encode("utf-8")):
                raise ValueError("规划结果没有使用可核验的确定性 JSON")
            source = dict(result["source"], **plan.source_metadata)
            result.update(available=True, status="ready", plan_sha256=_sha(serialized.encode("utf-8")),
                          plan=plan_data, source=source, error=None)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError) as exc:
            result.update(available=False, status="error", plan=None, plan_sha256=None, error=str(exc))
        return _save_or_error(project_dir, result)
