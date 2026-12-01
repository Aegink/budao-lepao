"""Local browser console for the existing campus-running command line tools.

Child processes are launched by explicit POST actions or saved schedules.
Reading or polling the console has no device side effects.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hmac
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import webbrowser

from web_maps import MAX_MAP_BYTES, import_map, list_maps
from web_schedules import ScheduleStore


PROJECT_DIR = Path(__file__).resolve().parent
CONSOLE_ID = "sports-world-console"
API_VERSION = 2
# Explicit source inputs make launcher comparisons deterministic and exclude
# changing runtime files, saved settings, routes, logs and test fixtures.
BUILD_FILES = tuple(sorted((
    "app_profiles.py", "campus_run.py", "campus_run_sim.py", "campus_state.py",
    "screen_state.py", "sports_world.py", "sports_world_follow.py",
    "sports_world_prepare.py", "sports_world_route.py", "sports_world_vision.py",
    "web_console.py", "web_launcher.py", "campus_road_planner.py", "web_road_plans.py", "web_schedules.py", "web_maps.py",
    "project_info.py", "project_updates.py", "data/campus-example.geojson", "lepao/__init__.py", "lepao/autolink.py",
    "lepao/geo.py", "lepao/location_guard.py", "lepao/mumu.py", "lepao/routes.py",
    "lepao/sensors.py", "lepao/sensor_injection.py", "lepao/sim.py", "lepao/startup_location.py", "lepao/track.py",
    "lepao/android_sensor/classes.dex", "lepao/android_sensor/manifest.json",
    "tools/android_sensor_helper/SensorInjectionHelper.java", "tools/build_sensor_helper.ps1",
    "tools/offline_sports_world_check.py", "tools/offline_road_check.py",
    "webui/index.html", "webui/style.css", "webui/app.js",
)))
CONSOLE_STATE_PREFIX = "@console-state "
MAX_JSON_BYTES = 32 * 1024
MAX_MAP_REQUEST_BYTES = 2 * MAX_MAP_BYTES + 4096
MAX_REPORT_BYTES = 512 * 1024
LOCAL_ZONE = timezone(timedelta(hours=8))
ACTIONS = frozenset(("run", "check", "read-state", "prepare-route", "offline", "sensor-test"))
SCHEDULE_POLL_SECONDS = 0.25
SCHEDULE_MAX_GAP_SECONDS = 5
CONFIG_FIELDS = frozenset((
    "app", "vm_index", "pace", "km", "cps", "mandatory_cps", "auto_start",
    "auto_finish", "skip_check", "start_lat", "start_lon", "apk_path", "route_path",
    "road_path", "routing_mode", "jitter_m", "planning_method", "manual_waypoints", "cadence_spm", "sensor_mode",
))
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
METRIC_LINE = re.compile(
    r"(?P<distance>\d+(?:\.\d+)?)km\s+"
    r"(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2})\s+"
    r"均速(?P<pace>\d+'\d{2}\"|--)\s+打卡(?P<punched>\d+)"
    r"(?:\s+必经点(?P<mandatory>\d+)/(?P<mandatory_total>\d+))?"
)
PROGRESS_LINE = re.compile(r"\|\s*(?P<distance>\d+(?:\.\d+)?)km\s+均速(?P<pace>\d+'\d{2}\"|--)")
PUNCH_LINE = re.compile(r"✔\s*打卡成功[（(](?P<name>[^)）]+)[)）]，累计\s*(?P<punched>\d+)\s*个")


class ConsoleError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def source_build_id(project_dir=PROJECT_DIR):
    """Fingerprint a source snapshot using the same algorithm as the launcher."""
    digest = hashlib.sha256()
    for relative in BUILD_FILES:
        digest.update(relative.encode("utf-8") + b"\0")
        try:
            fingerprint = hashlib.sha256((Path(project_dir) / relative).read_bytes()).digest()
        except FileNotFoundError:
            fingerprint = b"<missing>"
        digest.update(fingerprint + b"\0")
    return "sha256:" + digest.hexdigest()


def _iso_time(stamp=None):
    return datetime.fromtimestamp(time.time() if stamp is None else stamp, LOCAL_ZONE).isoformat(timespec="seconds")


def default_config(project_dir=PROJECT_DIR):
    return {
        "app": "sports-world", "vm_index": 1, "pace": 6.0, "km": 2.05,
        "cps": 3, "mandatory_cps": 1, "auto_start": True, "auto_finish": True,
        "skip_check": False, "start_lat": None, "start_lon": None,
        "apk_path": "",
        "route_path": ".sports-world-route.json",
        "road_path": "data/campus-example.geojson", "routing_mode": "obstacle_avoidance", "jitter_m": 3.0,
        "planning_method": "automatic", "manual_waypoints": [],
        "cadence_spm": 130, "sensor_mode": "shake",
    }


def _integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConsoleError(f"{name} 必须为 {minimum}～{maximum} 的整数")
    return value


def _number(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConsoleError(f"{name} 必须是有限数字")
    if not minimum <= value <= maximum:
        raise ConsoleError(f"{name} 必须在 {minimum}～{maximum} 之间")
    return float(value)


def _path_text(value, name):
    if not isinstance(value, str) or len(value) > 4096 or any(char in value for char in ("\0", "\r", "\n")):
        raise ConsoleError(f"{name} 必须为有效文件路径")
    value = value.strip()
    if value.startswith("-"):
        raise ConsoleError(f"{name} 不能以命令行选项开头")
    return value


def validate_config(value, base=None):
    if not isinstance(value, dict):
        raise ConsoleError("config 必须为对象")
    unknown = set(value) - CONFIG_FIELDS
    if unknown:
        raise ConsoleError("未知配置项：" + ", ".join(sorted(unknown)))
    result = dict(default_config() if base is None else base)
    result.update(value)
    if result["app"] not in ("sports-world", "lepao"):
        raise ConsoleError("应用必须为 sports-world 或 lepao")
    if "app" in value and (base is None or value["app"] != base.get("app")):
        if "cps" not in value:
            result["cps"] = 3 if result["app"] == "sports-world" else 2
        if "mandatory_cps" not in value:
            result["mandatory_cps"] = 1 if result["app"] == "sports-world" else 0
    result["vm_index"] = _integer(result["vm_index"], "模拟器编号", 0, 99)
    result["pace"] = _number(result["pace"], "目标配速", 3.5, 7.5)
    result["km"] = _number(result["km"], "目标里程", 0.1, 9.9)
    result["cps"] = _integer(result["cps"], "打卡目标", 0, 5 if result["app"] == "sports-world" else 20)
    if result["cps"] == 0 and "mandatory_cps" not in value:
        result["mandatory_cps"] = 0
    result["mandatory_cps"] = _integer(result["mandatory_cps"], "必经点目标", 0, 1)
    if result["app"] == "lepao" and result["mandatory_cps"] != 0:
        raise ConsoleError("步道乐跑不使用独立必经点目标")
    if result["mandatory_cps"] > result["cps"]:
        raise ConsoleError("必经点目标不能大于打卡目标")
    for key in ("auto_start", "auto_finish", "skip_check"):
        if type(result[key]) is not bool:
            raise ConsoleError(f"{key} 必须为布尔值")
    if (result["start_lat"] is None) != (result["start_lon"] is None):
        raise ConsoleError("起始纬度和经度必须同时填写")
    if result["start_lat"] is not None:
        result["start_lat"] = _number(result["start_lat"], "起始纬度", -90, 90)
        result["start_lon"] = _number(result["start_lon"], "起始经度", -180, 180)
    result["apk_path"] = _path_text(result["apk_path"], "APK 路径")
    result["route_path"] = _path_text(result["route_path"], "路线文件")
    result["road_path"] = _path_text(result["road_path"], "道路地图文件")
    if result["routing_mode"] not in ("obstacle_avoidance", "roads_only"):
        raise ConsoleError("通行模式必须为 obstacle_avoidance 或 roads_only")
    result["jitter_m"] = _number(result["jitter_m"], "前向位置浮动", 0, 3)
    result["cadence_spm"] = (None if result.get("cadence_spm") is None
                              else _integer(result["cadence_spm"], "自定义步频", 45, 200))
    result.setdefault("sensor_mode", "shake")
    if not isinstance(result["sensor_mode"], str) or result["sensor_mode"] not in ("android-di", "shake"):
        raise ConsoleError("传感器模式必须为 android-di 或 shake")
    from web_road_plans import validate_manual_waypoints
    result.setdefault("planning_method", "automatic")
    try:
        result["manual_waypoints"] = validate_manual_waypoints(result.get("manual_waypoints", []), result["planning_method"])
    except ValueError as exc:
        raise ConsoleError(str(exc)) from exc
    return result


def resolve_path(project_dir, value):
    path = Path(value)
    return path if path.is_absolute() else Path(project_dir) / path


def _bounded_json(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("文件超过读取限制")
    def reject_constant(value):
        raise ValueError("JSON 含有非有限数字：" + value)
    return json.loads(data.decode("utf-8"), parse_constant=reject_constant)


def _route_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _route_records_path(project_dir):
    return Path(project_dir) / ".webui" / "route-calibrations.json"


def _load_route_records(project_dir):
    path = _route_records_path(project_dir)
    if not path.is_file():
        return {}
    data = _bounded_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("routes"), dict):
        raise ValueError("路线校准状态文件无效")
    return data["routes"]


def _route_file(project_dir, config):
    """Read file contents without treating a historical file as current proof."""
    result = {"available": False, "app": "sports-world", "path": config["route_path"],
              "origin": None, "points": [], "error": None, "fingerprint": None}
    if not config["route_path"]:
        result["error"] = "尚未选择路线文件"
        return result
    path = resolve_path(project_dir, config["route_path"])
    try:
        from sports_world_route import PreparedRoute
        with path.open("rb") as stream:
            payload = stream.read(MAX_REPORT_BYTES + 1)
            stat = os.fstat(stream.fileno())
        if len(payload) > MAX_REPORT_BYTES:
            raise ValueError("路线文件超过读取限制")
        result["fingerprint"] = {"sha256": hashlib.sha256(payload).hexdigest(),
                                 "mtime_ns": stat.st_mtime_ns, "size": len(payload)}
        route = PreparedRoute.from_json(payload.decode("utf-8"))
        order = {point.name: index + 1 for index, point in enumerate(route.plan(5))}
        result.update({"available": True, "origin": list(route.origin),
                       "screen_size": list(route.screen_size),
                       "points": [{"name": point.name, "latitude": point.latitude,
                                   "longitude": point.longitude, "mandatory": point.mandatory,
                                   "order": order[point.name]} for point in route.points],
                       "updated_at": _iso_time(path.stat().st_mtime)})
    except (OSError, ValueError, TypeError, ImportError) as exc:
        result["error"] = str(exc)
    return result


def read_route(project_dir, config):
    raw = _route_file(project_dir, config)
    result = {"available": False, "app": "sports-world", "path": config["route_path"],
              "origin": None, "points": [], "error": raw["error"],
              "status": "missing", "stale": False, "file_available": raw["available"],
              "calibrated_at": None, "updated_at": raw.get("updated_at"), "last_attempt": None,
              "source": {"kind": "unverified-file", "vm_index": None, "apk_path": None,
                         "route_path": config["route_path"]}, "historical": None}
    if not config["route_path"]:
        return result
    try:
        records = _load_route_records(project_dir)
        record = records.get(_route_key(resolve_path(project_dir, config["route_path"])))
        if not isinstance(record, dict):
            record = None
    except (OSError, ValueError, TypeError):
        record = None
    attempt = record.get("last_attempt") if record else None
    if not isinstance(attempt, dict):
        attempt = None
    result["last_attempt"] = attempt
    success = record.get("last_success") if record else None
    if isinstance(success, dict) and success.get("fingerprint") == raw["fingerprint"] and raw["available"]:
        source = success.get("source")
        if isinstance(source, dict):
            result["source"].update({"kind": "webui-calibration", "vm_index": source.get("vm_index"),
                                     "apk_path": source.get("apk_path")})
        result["calibrated_at"] = success.get("calibrated_at")
    if raw["available"]:
        result["historical"] = {"origin": raw["origin"], "points": raw["points"], "path": raw["path"],
                                "calibrated_at": result["calibrated_at"], "updated_at": raw.get("updated_at")}
        result["stale"] = True
    if record and record.get("status") == "calibrating":
        result.update(status="calibrating", error="正在校准当前点位，历史路线暂不可用于启动")
    elif record and (record.get("status") == "invalid" or
                     (attempt and attempt.get("status") in ("failed", "cancelled", "interrupted"))):
        reason = (attempt or {}).get("message") or "校准没有成功完成"
        result.update(status="invalid", error="当前路线不可运行，请重新校准。" + str(reason))
    elif (record and record.get("status") == "ready" and attempt and attempt.get("status") == "succeeded"):
        source = record.get("source", {})
        if not raw["available"]:
            result.update(status="invalid", error="已校准路线文件已丢失或损坏，请重新校准")
        elif record.get("fingerprint") != raw["fingerprint"]:
            result.update(status="invalid", error="路线文件在校准后发生变化，当前内容尚未验证，请重新校准")
        elif not isinstance(source, dict) or type(source.get("vm_index")) is not int:
            result.update(status="unverified", error="路线缺少可验证的校准来源，请重新校准")
        elif source["vm_index"] != config["vm_index"]:
            result.update(status="invalid", error="路线由实例 #%s 校准，当前选择实例 #%s；请切回原实例或重新校准" %
                          (source["vm_index"], config["vm_index"]))
        else:
            result.update(available=True, status="ready", stale=False, origin=raw["origin"], points=raw["points"],
                          screen_size=raw.get("screen_size"), error=None, historical=None)
    elif raw["available"]:
        result.update(status="unverified", error="存在历史路线文件，但没有本控制台的成功校准记录；请重新校准后再启动")
    return result


def read_offline_report(project_dir):
    path = Path(project_dir) / ".offline-reports" / "sports-world.json"
    result = {"available": False, "app": "sports-world", "path": str(path),
              "overall_pass": None, "results": [], "passed_count": 0, "total_count": 0, "error": None}
    try:
        data = _bounded_json(path)
        if (not isinstance(data, dict) or data.get("offline_only") is not True
                or not isinstance(data.get("results"), list)):
            raise ValueError("离线报告格式无效")
        rows = data["results"]
        if len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
            raise ValueError("离线报告场景列表无效")
        result.update(data)
        result.update({"available": True, "app": "sports-world", "path": str(path),
                       "passed_count": sum(row.get("passed") is True for row in rows),
                       "total_count": len(rows), "updated_at": _iso_time(path.stat().st_mtime), "error": None})
    except (OSError, ValueError, TypeError) as exc:
        result["error"] = str(exc)
    return result


@dataclass
class Job:
    id: str
    action: str
    process: object
    command: list[str]
    config: dict
    stop_file: Path | None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    status: str = "running"
    exit_code: int | None = None
    stop_requested: bool = False
    last_output: str | None = None
    outcome: str | None = None


class ConsoleState:
    """Own at most one child, the saved schedules, and a bounded log stream."""

    def __init__(self, project_dir=PROJECT_DIR, *, popen_factory=None, stop_grace=18.0):
        self.project_dir = Path(project_dir).resolve()
        # Capture once: an old process must never claim a new on-disk build.
        self.identity = {"api_version": API_VERSION, "build_id": source_build_id(self.project_dir),
                         "project_path": str(self.project_dir), "pid": os.getpid()}
        self.runtime_dir = self.project_dir / ".webui"
        self.config_path = self.runtime_dir / "config.json"
        self.schedules = ScheduleStore(self.runtime_dir / "schedules.json")
        self.route_records = {}
        venv_python = self.project_dir / ".venv" / "Scripts" / "python.exe"
        self.python = str(venv_python if venv_python.is_file() else Path(sys.executable))
        self.defaults = default_config(self.project_dir)
        self.config = dict(self.defaults)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.closing = False
        self.planning = False
        self.logs = deque(maxlen=1500)
        self.cursor = 0
        self.job = None
        self.metrics = self._empty_metrics()
        self._telemetry_seen = False
        self.popen_factory = popen_factory or subprocess.Popen
        self.stop_grace = float(stop_grace)
        if self.config_path.is_file():
            try:
                self.config = validate_config(_bounded_json(self.config_path), self.defaults)
            except (OSError, ValueError, TypeError) as exc:
                self._log("已忽略无效的本地配置：" + str(exc), "warning")
        try:
            self.route_records = _load_route_records(self.project_dir)
            interrupted = False
            for record in self.route_records.values():
                if isinstance(record, dict) and record.get("status") == "calibrating":
                    record["status"] = "invalid"
                    attempt = record.get("last_attempt")
                    if not isinstance(attempt, dict):
                        attempt = record["last_attempt"] = {}
                    attempt.update(status="interrupted", message="上次校准过程未正常完成，请重新校准",
                                   finished_at=_iso_time())
                    interrupted = True
            if interrupted:
                self._save_route_records()
        except (OSError, ValueError, TypeError) as exc:
            self.route_records = {}
            self._log("路线校准状态无法确认，历史路线保持未验证：" + str(exc), "warning")

    def _save_route_records(self):
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        path = _route_records_path(self.project_dir)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"schema_version": 1, "routes": self.route_records},
                                         ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        os.replace(temporary, path)

    def _begin_calibration(self, identifier, config):
        try:
            self.route_records = _load_route_records(self.project_dir)
        except (OSError, ValueError, TypeError):
            self.route_records = {}
        key = _route_key(resolve_path(self.project_dir, config["route_path"]))
        old = self.route_records.get(key)
        record = dict(old) if isinstance(old, dict) else {}
        record.update(status="calibrating", baseline=_route_file(self.project_dir, config)["fingerprint"],
                      source={"vm_index": config["vm_index"], "apk_path": config["apk_path"]},
                      last_attempt={"id": identifier, "status": "running", "message": "正在校准当前点位",
                                    "started_at": _iso_time(), "finished_at": None})
        self.route_records[key] = record
        try:
            self._save_route_records()
        except OSError as exc:
            record["status"] = "invalid"
            raise ConsoleError("无法保存路线失效状态，已取消校准启动：" + str(exc), 500) from exc

    def _finish_calibration(self, identifier, config, code, cancelled=False, message=None):
        key = _route_key(resolve_path(self.project_dir, config["route_path"]))
        record = self.route_records.get(key)
        if not isinstance(record, dict) or (record.get("last_attempt") or {}).get("id") != identifier:
            return False, "校准来源状态不一致，路线保持未验证"
        raw = _route_file(self.project_dir, config)
        success = not cancelled and code == 0 and raw["available"] and raw["fingerprint"] != record.get("baseline")
        finished_at = _iso_time()
        if cancelled:
            status, reason = "cancelled", "校准任务已取消，历史路线不可用于启动"
        elif success:
            status, reason = "succeeded", "当前路线已成功校准"
        elif code != 0:
            status, reason = "failed", message or "校准进程失败，退出码 %s" % code
        elif not raw["available"]:
            status, reason = "failed", "校准结束但输出路线无效：" + str(raw["error"])
        else:
            status, reason = "failed", "校准进程没有生成新的路线文件，历史路线不可用于启动"
        record["status"] = "ready" if success else "invalid"
        record["last_attempt"].update(status=status, message=reason, finished_at=finished_at)
        if success:
            record["fingerprint"] = raw["fingerprint"]
            record["last_success"] = {"fingerprint": raw["fingerprint"], "calibrated_at": finished_at,
                                      "source": dict(record["source"])}
        try:
            self._save_route_records()
        except OSError as exc:
            record["status"] = "invalid"
            return False, "无法保存成功校准状态，路线保持不可运行：" + str(exc)
        return success, reason

    @staticmethod
    def _empty_metrics():
        return {"distance_km": None, "elapsed_s": None, "pace_s_per_km": None,
                "punched": None, "mandatory_punched": None, "mandatory_total": None}

    def _log(self, text, level=None):
        clean = ANSI_ESCAPE.sub("", str(text)).replace("\0", "")[:8192].rstrip("\r\n")
        if not clean:
            return
        if self._consume_console_state(clean):
            return
        if level is None:
            if any(word in clean for word in ("Traceback", "ERROR", "FAIL", "[错误]", "失败")):
                level = "error"
            elif any(word in clean for word in ("WARNING", "警告", "超时", "请手动")):
                level = "warning"
            elif any(word in clean for word in ("PASS", "通过", "✔", "校准完成")):
                level = "success"
            else:
                level = "info"
        with self.lock:
            self.cursor += 1
            self.logs.append({"seq": self.cursor, "ts": _iso_time(), "text": clean, "level": level})
            if self._telemetry_seen:
                # A foreground message can describe an older frame than a
                # background snapshot already delivered through the pipe.
                return
            match = METRIC_LINE.search(clean)
            if match:
                values = match.groupdict()
                pace = values["pace"]
                self.metrics.update({
                    "distance_km": float(values["distance"]),
                    "elapsed_s": int(values["h"]) * 3600 + int(values["m"]) * 60 + int(values["s"]),
                    "pace_s_per_km": None if pace == "--" else int(pace.split("'")[0]) * 60 + int(pace.split("'")[1][:-1]),
                    "punched": int(values["punched"]),
                    "mandatory_punched": int(values["mandatory"]) if values["mandatory"] is not None else None,
                    "mandatory_total": int(values["mandatory_total"]) if values["mandatory_total"] is not None else None,
                })
            else:
                progress = PROGRESS_LINE.search(clean)
                if progress:
                    pace = progress["pace"]
                    self.metrics.update({"distance_km": float(progress["distance"]),
                                         "pace_s_per_km": None if pace == "--" else
                                         int(pace.split("'")[0]) * 60 + int(pace.split("'")[1][:-1])})
                punch = PUNCH_LINE.search(clean)
                if punch:
                    self.metrics["punched"] = int(punch["punched"])

    def _consume_console_state(self, line):
        """Accept actual reader snapshots without exposing protocol rows as logs."""
        if not line.startswith(CONSOLE_STATE_PREFIX):
            return False
        fields = {"distance_m", "elapsed_s", "pace_s_per_km", "punched",
                  "mandatory_punched", "mandatory_total"}

        def number(value, nullable=False, integer=False):
            if value is None and nullable:
                return None
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError("invalid console state number")
            if integer and (not isinstance(value, int)):
                raise ValueError("invalid console state count")
            return value

        try:
            payload = json.loads(line[len(CONSOLE_STATE_PREFIX):])
            if not isinstance(payload, dict) or set(payload) != fields:
                raise ValueError("invalid console state schema")
            distance = number(payload["distance_m"])
            elapsed = number(payload["elapsed_s"])
            pace = number(payload["pace_s_per_km"], nullable=True)
            punched = number(payload["punched"], integer=True)
            mandatory = number(payload["mandatory_punched"], nullable=True, integer=True)
            total = number(payload["mandatory_total"], nullable=True, integer=True)
            if mandatory is not None and total is not None and mandatory > total:
                raise ValueError("invalid mandatory count")
        except (ValueError, TypeError, OverflowError, RecursionError):
            # Malformed internal rows never overwrite a good snapshot or flood
            # the human log. They are not interpreted as normal running text.
            return True
        with self.lock:
            self._telemetry_seen = True
            self.metrics.update({"distance_km": distance / 1000.0, "elapsed_s": elapsed,
                                 "pace_s_per_km": pace, "punched": punched,
                                 "mandatory_punched": mandatory, "mandatory_total": total})
        return True

    def save_config(self, value):
        with self.lock:
            self._require_open()
            if self.planning:
                raise ConsoleError("正在规划路线，请等待完成后再修改参数", 409)
            config = validate_config(value, self.config)
            if config["road_path"] != self.config["road_path"]:
                from web_road_plans import clear_road_plan
                clear_road_plan(self.project_dir)
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            temporary = self.config_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
            os.replace(temporary, self.config_path)
            self.config = config
            return dict(config)

    def build_command(self, action, config, stop_file=None):
        if not isinstance(action, str) or action not in ACTIONS:
            raise ConsoleError("未知任务类型")
        config = validate_config(config, self.defaults)
        if action == "offline":
            if config["app"] == "lepao":
                return [self.python, "-u", str(self.project_dir / "campus_run_sim.py")]
            plan = self.road_plan_snapshot(config)
            if not plan["available"] or plan["status"] != "ready":
                raise ConsoleError("请先规划当前参数的完整路线，再进行道路离线验证：" + str(plan.get("error") or "尚无规划"))
            return [self.python, "-u", str(self.project_dir / "tools" / "offline_road_check.py"),
                    "--plan-cache", str(self.runtime_dir / "road-plan.json"),
                    "--expected-plan-sha256", plan["plan_sha256"],
                    "--cadence-spm", "auto" if config["cadence_spm"] is None else str(config["cadence_spm"]),
                    "--sensor-mode", config["sensor_mode"],
                    "--report", str(self.project_dir / ".offline-reports" / "sports-world.json")]
        command = [self.python, "-u", str(self.project_dir / "campus_run.py"),
                   "--app", config["app"], "--vm-index", str(config["vm_index"]),
                   "--console-state"]
        if stop_file is not None:
            command += ["--stop-file", str(stop_file), "--parent-stdin"]
        if action == "sensor-test":
            if config["app"] != "sports-world":
                raise ConsoleError("非记录传感器自检仅支持运动世界首页/历史详情页")
            return command + ["--sensor-test", "--sensor-mode", config["sensor_mode"],
                              "--cadence-spm", "130" if config["cadence_spm"] is None else str(config["cadence_spm"])]
        if action in ("check", "read-state"):
            return command + ["--" + action]
        if action == "prepare-route":
            if config["app"] != "sports-world":
                raise ConsoleError("五点地图校准仅适用于运动世界")
            apk = resolve_path(self.project_dir, config["apk_path"]) if config["apk_path"] else None
            if apk is None or not apk.is_file() or apk.suffix.lower() != ".apk":
                raise ConsoleError("请先填写存在的运动世界 APK 文件路径")
            if not config["route_path"]:
                raise ConsoleError("请填写校准路线输出文件")
            destination = resolve_path(self.project_dir, config["route_path"])
            if not destination.parent.is_dir():
                raise ConsoleError("校准路线输出目录不存在")
            return command + ["--prepare-route", "--apk", str(apk), "--route-output", str(destination),
                              "--cps", str(config["cps"] or 3)]
        command += ["--pace", str(config["pace"]), "--km", str(config["km"]), "--cps", str(config["cps"])]
        command += ["--cadence-spm", "auto" if config["cadence_spm"] is None else str(config["cadence_spm"]),
                    "--sensor-mode", config["sensor_mode"]]
        if config["app"] == "sports-world":
            command += ["--mandatory-cps", str(config["mandatory_cps"])]
            route = read_route(self.project_dir, config)
            if not route["available"]:
                raise ConsoleError("请先完成五点路线校准：" + str(route["error"]))
            from web_road_plans import read_road_plan
            road_plan = read_road_plan(self.project_dir, config, route_verified=True)
            if not road_plan["available"] or road_plan["status"] != "ready":
                raise ConsoleError("请先规划当前参数的完整路线：" + str(road_plan.get("error") or "尚无规划"))
            command += ["--route", str(resolve_path(self.project_dir, config["route_path"])),
                        "--road-network", str(resolve_path(self.project_dir, config["road_path"])),
                        "--routing-mode", config["routing_mode"], "--jitter-m", str(config["jitter_m"]),
                        "--planning-method", config["planning_method"],
                        "--manual-waypoints-json", json.dumps(config["manual_waypoints"], separators=(",", ":"), allow_nan=False),
                        "--expected-plan-sha256", road_plan["plan_sha256"]]
        if config["start_lat"] is not None:
            command += ["--start-lat", str(config["start_lat"]), "--start-lon", str(config["start_lon"])]
        for key, flag in (("auto_start", "--auto-start"), ("auto_finish", "--auto-finish"), ("skip_check", "--skip-check")):
            if config[key]:
                command.append(flag)
        return command

    def _job_snapshot(self):
        job = self.job
        if job is None:
            return {"id": None, "action": None, "status": "idle", "pid": None,
                    "started_at": None, "finished_at": None, "elapsed_s": 0, "exit_code": None,
                    "stop_requested": False, "config": None, "command_display": [], "outcome": None}
        return {"id": job.id, "action": job.action, "status": job.status, "pid": job.process.pid,
                "started_at": _iso_time(job.started), "finished_at": _iso_time(job.finished) if job.finished else None,
                "elapsed_s": round((job.finished or time.time()) - job.started, 1),
                "exit_code": job.exit_code, "stop_requested": job.stop_requested,
                "config": dict(job.config), "command_display": list(job.command), "outcome": job.outcome}

    def snapshot(self, after=0):
        with self.lock:
            config = dict(self.config)
            result = {"job": self._job_snapshot(), "logs": [dict(row) for row in self.logs if row["seq"] > after],
                      "cursor": self.cursor, "metrics": dict(self.metrics),
                      "logs_truncated": bool(self.logs and after and after < self.logs[0]["seq"] - 1)}
            result.update(self._schedule_snapshot())
            cadence_config = self.job.config if self.job is not None and self.job.status in ("running", "stopping") else config
            result.update(self.cadence_response(cadence_config))
        result["route"] = read_route(self.project_dir, config)
        result["road_plan"] = self.road_plan_snapshot(config, result["route"])
        result["offline_report"] = read_offline_report(self.project_dir)
        return result

    def bootstrap(self):
        from project_info import VERSION, PROJECT_URL, UPSTREAM_URL, LICENSE
        from project_updates import get_update_status
        status = self.snapshot()
        with self.lock:
            config = dict(self.config)
        return {**self.identity, "capabilities": status["capabilities"], "cadence": status["cadence"],
                "token": self.token, "config": config, "defaults": dict(self.defaults),
                "project": {"name": "运动世界 · 运行控制台", "path": str(self.project_dir),
                            "python": self.python, "app_version": "7.4.01", "version": VERSION,
                            "repository_url": PROJECT_URL, "upstream_url": UPSTREAM_URL, "license": LICENSE},
                "update": get_update_status(),
                "status": status, "route": status["route"], "road_plan": status["road_plan"],
                "offline_report": status["offline_report"], "schedules": status["schedules"],
                "schedule_error": status["schedule_error"], "map_library": self.map_library()}

    def map_library(self):
        with self.lock:
            selected = self.config["road_path"]
        return {"ok": True, "selected": selected, "maps": list_maps(self.project_dir, selected)}

    def import_campus_map(self, filename, text):
        try:
            with self.lock:
                self._require_open()
                imported = import_map(self.project_dir, filename, text)
                return {**self.map_library(), "imported": imported}
        except ConsoleError:
            raise
        except ValueError as exc:
            raise ConsoleError(str(exc)) from exc
        except OSError as exc:
            raise ConsoleError(f"无法在本机保存地图：{exc}", 500) from exc

    def select_campus_map(self, path):
        with self.lock:
            self._require_open()
            if self.planning or (self.job is not None and self.job.status in ("running", "stopping")):
                raise ConsoleError("等当前任务结束后再切换地图。", 409)
            library = self.map_library()
            if not isinstance(path, str) or not any(item["path"] == path for item in library["maps"]):
                raise ConsoleError("请选择地图库中现有的地图。")
            if path != library["selected"]:
                self.save_config({"road_path": path})
            return {**library, "selected": path, "road_plan": self.road_plan_snapshot()}

    def _schedule_snapshot(self):
        try:
            return {"schedules": self.schedules.snapshot(), "schedule_error": None}
        except (OSError, ValueError) as exc:
            return {"schedules": [], "schedule_error": f"无法读取本地定时任务：{exc}"}

    def change_schedule(self, data):
        with self.lock:
            self._require_open()
            now = datetime.now().astimezone()
            try:
                if set(data) == {"time", "action", "config"}:
                    config = validate_config(data["config"], self.config)
                    self.schedules.add(data["time"], data["action"], config, now)
                elif set(data) == {"id", "enabled"}:
                    self.schedules.set_enabled(data["id"], data["enabled"], now)
                elif set(data) == {"id", "delete"} and data["delete"] is True:
                    self.schedules.delete(data["id"])
                else:
                    raise ConsoleError("定时任务请求格式无效")
                return {"ok": True, "schedules": self.schedules.snapshot()}
            except ConsoleError:
                raise
            except ValueError as exc:
                raise ConsoleError(str(exc)) from exc
            except OSError as exc:
                raise ConsoleError(f"无法保存本地定时任务：{exc}", 500) from exc

    def dispatch_schedules(self, now, *, expired=False):
        """Claim due tasks while holding the same lock as manual job launches."""
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if self.closing:
                return True
            try:
                due = self.schedules.claim_due(now)
            except (OSError, ValueError) as exc:
                self._log(f"无法读取或更新定时任务：{exc}", "error")
                return True
            for task in due:
                if expired:
                    result, message = "skipped", "后台忙碌，已错过本次启动时间"
                else:
                    try:
                        self.start_job(task["action"], task["config"], scheduled=True)
                        result, message = "started", "已启动，执行结果请查看实时日志。"
                    except ConsoleError as exc:
                        result = "skipped" if exc.status < 500 else "failed"
                        message = str(exc)
                    except Exception as exc:
                        result, message = "failed", f"启动失败：{exc}"
                self._log(f"定时任务 {now:%H:%M} ({task['action']})：{message}",
                          {"started": "info", "skipped": "warning", "failed": "error"}[result])
                try:
                    self.schedules.finish(task["id"], task["date"], result, message)
                except (OSError, ValueError) as exc:
                    self._log(f"无法保存定时任务结果：{exc}", "error")
            return True
        finally:
            self.lock.release()

    @staticmethod
    def cadence_response(config):
        from lepao.sensors import cadence_capability, cadence_metadata
        mode = config.get("sensor_mode", "shake")
        if mode == "android-di":
            from lepao.sensor_injection import capability
            capabilities = dict(capability())
            capabilities["reference_test"] = {"target_spm": 130, "platform": "MuMu Android 12",
                                                "timing_verification": "event_and_receipt",
                                                "scope": "非记录短测已独立验证130附近传感器交付；不是当前设备或 App 计步保证"}
        else:
            capabilities = cadence_capability()
        capabilities["sensor_mode"] = mode
        return {"capabilities": {"cadence": capabilities},
                "cadence": cadence_metadata(config.get("cadence_spm"), 60.0 / config["pace"])}

    def road_plan_snapshot(self, config=None, route=None):
        from web_road_plans import read_road_plan
        with self.lock:
            config = dict(self.config) if config is None else config
            planning = self.planning
        route = read_route(self.project_dir, config) if route is None else route
        result = read_road_plan(self.project_dir, config, route_verified=bool(route["available"]))
        if planning:
            result.update(available=False, status="planning", plan=None, error="正在离线规划完整路线，请等待完成")
        return result

    def plan_roads(self, value):
        from web_road_plans import build_road_plan
        with self.lock:
            self._require_open()
            if self.planning or (self.job is not None and self.job.status in ("running", "stopping")):
                raise ConsoleError("已有任务正在执行，请完成后再规划路线", 409)
            config = validate_config(value, self.config)
            if config["app"] != "sports-world":
                raise ConsoleError("校园完整路线规划适用于运动世界")
            config = self.save_config(config)
            self.planning = True
        try:
            route = read_route(self.project_dir, config)
            result = build_road_plan(self.project_dir, config, route_verified=bool(route["available"]))
            if result.get("available"):
                self._log("完整路线规划完成（%s），计划 %.3f 公里；未操作设备。" % (
                    "避障通行" if config["routing_mode"] == "obstacle_avoidance" else "严格沿路",
                    result["plan"]["planned_distance_m"] / 1000.0), "success")
            else:
                self._log("完整路线规划未完成：" + str(result.get("error") or "未知原因"), "warning")
            return result
        finally:
            with self.lock:
                self.planning = False

    def _require_open(self):
        if self.closing:
            raise ConsoleError("控制台正在关闭，请重新打开控制台后操作", 409)

    def request_shutdown(self):
        with self.lock:
            if self.planning:
                raise ConsoleError("完整路线仍在规划中，请等待完成后再关闭控制台", 409)
            if self.job is not None and (self.job.status not in ("completed", "failed", "stopped")
                                         or self.job.process.poll() is None):
                raise ConsoleError("任务仍在运行或清理中，请等待完成后再关闭控制台", 409)
            self.closing = True
            return {"ok": True, "shutting_down": True, **self.identity}

    def start_job(self, action, value, *, scheduled=False):
        with self.lock:
            self._require_open()
            if self.planning:
                raise ConsoleError("正在规划完整路线，请等待完成后再启动任务", 409)
            if self.job is not None and self.job.status in ("running", "stopping"):
                raise ConsoleError("已有任务正在执行，请等待完成或先停止", 409)
            config = validate_config(value, self.defaults if scheduled else self.config)
            identifier = uuid.uuid4().hex
            stop_file = self.runtime_dir / "jobs" / (identifier + ".stop") if action != "offline" else None
            command = self.build_command(action, config, stop_file)
            if not scheduled:
                self.save_config(config)
            if stop_file is not None:
                stop_file.parent.mkdir(parents=True, exist_ok=True)
            if action == "prepare-route":
                self._begin_calibration(identifier, config)
            env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            options = {"cwd": str(self.project_dir), "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
                       "stdin": subprocess.PIPE if stop_file is not None else subprocess.DEVNULL,
                       "text": True, "encoding": "utf-8", "errors": "replace",
                       "bufsize": 1, "env": env, "shell": False}
            if os.name == "nt":
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            try:
                process = self.popen_factory(command, **options)
            except OSError as exc:
                if action == "prepare-route":
                    self._finish_calibration(identifier, config, -1, message="校准进程无法启动：" + str(exc))
                self._log("启动任务失败：" + str(exc), "error")
                raise ConsoleError("无法启动控制进程：" + str(exc), 500) from exc
            job = Job(identifier, action, process, command, config, stop_file)
            self.job = job
            self.metrics = self._empty_metrics()
            self._telemetry_seen = False
            self._log("启动任务：" + action)
            if action == "run":
                self._log("控制程序已启动；停止任务只停止控制，不会自动结束或保存 App 记录。")
            elif action == "sensor-test":
                self._log("开始有限非记录传感器自检；仅首页/历史详情页允许执行，不会点击 GO 或发送 GPS。")
            threading.Thread(target=self._read_process, args=(job,), daemon=True, name="console-log-" + identifier[:6]).start()
            return {"ok": True, "job": self._job_snapshot(), "command_display": list(command)}

    def _read_process(self, job):
        try:
            if job.process.stdout is not None:
                for line in job.process.stdout:
                    if line.strip() and not line.startswith(CONSOLE_STATE_PREFIX):
                        job.last_output = ANSI_ESCAPE.sub("", line).strip()[:1000]
                    self._log(line)
        except (OSError, ValueError) as exc:
            self._log("读取任务输出失败：" + str(exc), "warning")
        finally:
            code = job.process.wait()
            parent_pipe = getattr(job.process, "stdin", None)
            if parent_pipe is not None:
                try:
                    parent_pipe.close()
                except OSError:
                    pass
            with self.lock:
                job.exit_code = code
                job.finished = time.time()
                pending = (not job.stop_requested and code == 3 and job.action == "run"
                           and job.config["app"] == "sports-world")
                job.outcome = "finish_pending" if pending else None
                restore_unconfirmed = (job.stop_requested and code != 0
                                       and job.config.get("sensor_mode") == "android-di"
                                       and job.action in ("run", "sensor-test"))
                job.status = ("failed" if restore_unconfirmed else "stopped" if job.stop_requested else
                              "completed" if code == 0 or pending else "failed")
                if restore_unconfirmed:
                    self._log("控制进程未正常退出；DI 的 NORMAL 与原始 XYZ 恢复尚未确认，请核对设备监护结果。", "warning")
                if job.action == "prepare-route":
                    verified, reason = self._finish_calibration(job.id, job.config, code, job.stop_requested, job.last_output)
                    if not verified and not job.stop_requested:
                        job.status = "failed"
                    self._log(reason, "success" if verified else "warning")
                self._log("任务退出且 DI 恢复未确认，请核对设备状态。" if restore_unconfirmed else
                          "任务已停止；App 内记录请按需要手动处理。" if job.stop_requested else
                          ("记录已结束，提交/保存待核对" if pending else
                           "任务完成" if code == 0 else "任务退出，退出码 %s" % code),
                          "error" if restore_unconfirmed else "warning" if job.stop_requested or pending else
                          "success" if code == 0 else "error")

    def stop_job(self):
        with self.lock:
            job = self.job
            if job is None or job.status not in ("running", "stopping") or job.process.poll() is not None:
                return {"ok": True, "job": self._job_snapshot()}
            if job.stop_requested:
                return {"ok": True, "job": self._job_snapshot()}
            job.stop_requested = True
            job.status = "stopping"
            if job.stop_file is not None:
                try:
                    job.stop_file.write_text("stop\n", encoding="utf-8")
                except OSError as exc:
                    self._log("停止标记写入失败，改用父进程通道请求停止：" + str(exc), "warning")
                parent_pipe = getattr(job.process, "stdin", None)
                if parent_pipe is not None:
                    try:
                        parent_pipe.close()
                    except OSError:
                        pass
                if job.config.get("sensor_mode") == "android-di" and job.action in ("run", "sensor-test"):
                    message = "已请求停止，正在等待 DI 清理并核对 NORMAL 与原始 XYZ 恢复；请等待恢复证据。"
                else:
                    message = "已请求停止，正在等待控制程序清理；校准任务会先尝试恢复原定位。"
                self._log(message, "warning")
            else:
                self._log("正在停止离线验证进程。", "warning")
            threading.Thread(target=self._stop_process, args=(job,), daemon=True, name="console-stop-" + job.id[:6]).start()
            return {"ok": True, "job": self._job_snapshot()}

    def _stop_process(self, job):
        try:
            job.process.wait(timeout=self.stop_grace if job.stop_file else 0.1)
            return
        except subprocess.TimeoutExpired:
            if job.stop_file:
                message = "清理等待超时，正在终止本控制进程；请检查 App 状态及虚拟定位。"
                if job.config.get("sensor_mode") == "android-di" and job.action in ("run", "sensor-test"):
                    message += "DI 恢复尚需核对，请确认传感器 NORMAL 与原始 XYZ。"
                self._log(message, "warning")
        try:
            job.process.terminate()
            job.process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            job.process.kill()
            job.process.wait(timeout=2.0)
        except OSError:
            pass

    def close(self):
        with self.lock:
            self.stop_job()
            self.closing = True
            job = self.job
        if job is not None and job.process.poll() is None:
            try:
                job.process.wait(timeout=self.stop_grace + 3.0)
            except subprocess.TimeoutExpired:
                job.process.kill()


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    allow_reuse_port = False

    def __init__(self, address, state=None, project_dir=PROJECT_DIR):
        if address[0] not in ("127.0.0.1", "localhost"):
            raise ValueError("Web 控制台仅允许绑定本机回环地址")
        self.state = state
        self._schedule_observation = None
        self._schedule_pending = None
        super().__init__(address, ConsoleHandler)
        try:
            # Bind before recovery mutates persistent calibration state. A
            # second launcher losing the bind race must be side-effect free.
            if self.state is None:
                self.state = ConsoleState(project_dir)
        except BaseException:
            self.server_close()
            raise

    def server_bind(self):
        if os.name == "nt":
            # SO_REUSEADDR on Windows permits another process to steal or
            # share a listening address. Exclusive ownership must precede bind.
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def service_actions(self):
        # serve_forever calls this even without a browser. Observe a clock
        # transition before dispatching so restart, sleep and clock jumps do
        # not trigger entries whose time has already passed.
        tick = time.monotonic()
        previous = self._schedule_observation
        if previous is not None and tick - previous[0] < SCHEDULE_POLL_SECONDS:
            return
        now = datetime.now().astimezone()
        self._schedule_observation = (tick, now)
        if (previous is None or tick - previous[0] >= SCHEDULE_MAX_GAP_SECONDS
                or not 0 < now.timestamp() - previous[1].timestamp() < SCHEDULE_MAX_GAP_SECONDS):
            self._schedule_pending = None
            return
        minute = now.replace(second=0, microsecond=0)
        expired = now.second >= SCHEDULE_MAX_GAP_SECONDS
        if minute != previous[1].replace(second=0, microsecond=0):
            self._schedule_pending = None if expired else minute
        if self._schedule_pending == minute and self.state.dispatch_schedules(now, expired=expired):
            self._schedule_pending = None


class ConsoleHandler(BaseHTTPRequestHandler):
    server_version = "SportsWorldConsole/1"

    @property
    def state(self):
        return self.server.state

    def log_message(self, *_):
        # Browser polling should not bury the actual task log.
        return

    def _host(self):
        try:
            parsed = urlsplit("http://" + self.headers.get("Host", ""))
            if (parsed.hostname not in ("localhost", "127.0.0.1") or parsed.username is not None
                    or parsed.password is not None or parsed.path not in ("", "/")
                    or parsed.port != self.server.server_port):
                raise ValueError
            return parsed.hostname
        except ValueError:
            raise ConsoleError("请求必须来自本机控制台地址", 403) from None

    def _authorize(self):
        host = self._host()
        token = self.headers.get("X-Console-Token", "")
        if not hmac.compare_digest(token, self.state.token):
            raise ConsoleError("控制台会话已失效，请刷新页面", 403)
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed = urlsplit(origin)
                if (parsed.scheme != "http" or parsed.hostname != host
                        or parsed.port != self.server.server_port or parsed.username is not None
                        or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
                    raise ValueError
            except ValueError:
                raise ConsoleError("拒绝跨站控制请求", 403) from None
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ConsoleError("拒绝跨站控制请求", 403)

    def _headers(self, status, content_type, length):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()

    def _json(self, data, status=200):
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(payload))
        self.wfile.write(payload)

    def do_GET(self):
        try:
            self._host()
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            if path == "/health":
                return self._json({"ok": True, "app": CONSOLE_ID, **self.state.identity})
            if path == "/api/bootstrap":
                return self._json(self.state.bootstrap())
            if path == "/api/status":
                query = parse_qs(parsed.query)
                try:
                    after = int(query.get("after", ["0"])[0])
                    if after < 0:
                        raise ValueError
                except (ValueError, IndexError):
                    raise ConsoleError("日志游标必须为非负整数") from None
                return self._json(self.state.snapshot(after))
            if path == "/api/road-plan":
                return self._json(self.state.road_plan_snapshot())
            if path == "/api/maps":
                return self._json(self.state.map_library())
            assets = {"/": "index.html", "/index.html": "index.html", "/style.css": "style.css", "/app.js": "app.js",
                      "/webui/index.html": "index.html", "/webui/style.css": "style.css", "/webui/app.js": "app.js"}
            if path not in assets:
                raise ConsoleError("页面不存在", 404)
            asset = self.state.project_dir / "webui" / assets[path]
            try:
                payload = asset.read_bytes()
            except OSError:
                raise ConsoleError("界面文件尚未准备完成", 404) from None
            content_type = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            if content_type.startswith("text/") or asset.suffix == ".js":
                content_type += "; charset=utf-8"
            self._headers(200, content_type, len(payload))
            self.wfile.write(payload)
        except ConsoleError as exc:
            self._json({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._json({"error": "读取控制台数据失败：" + str(exc)}, 500)

    def _body(self, limit=MAX_JSON_BYTES):
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
            raise ConsoleError("请求必须使用 application/json", 415)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ConsoleError("请求缺少有效 Content-Length", 411) from None
        if not 0 < length <= limit or self.headers.get("Transfer-Encoding"):
            raise ConsoleError("请求正文过大或格式无效", 413)
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ConsoleError("JSON 请求无效") from None
        if not isinstance(data, dict):
            raise ConsoleError("请求正文必须为对象")
        return data

    def do_POST(self):
        try:
            # Consume the bounded request body before rejecting authorization.
            # Closing with unread bytes can reset a Windows TCP connection and
            # discard the useful 403 response. No action runs before auth.
            path = urlsplit(self.path).path
            data = self._body(MAX_MAP_REQUEST_BYTES if path == "/api/maps" else MAX_JSON_BYTES)
            self._authorize()
            if path != "/api/shutdown":
                with self.state.lock:
                    self.state._require_open()
            if path == "/api/config":
                if set(data) != {"config"}:
                    raise ConsoleError("保存请求仅接受 config")
                config = self.state.save_config(data["config"])
                return self._json({"ok": True, "config": config, **self.state.cadence_response(config)})
            if path in ("/api/maps", "/api/maps/select"):
                if not self.headers.get("Origin"):
                    raise ConsoleError("地图操作需要本机控制台 Origin", 403)
                if path == "/api/maps" and set(data) == {"filename", "text"}:
                    return self._json(self.state.import_campus_map(data["filename"], data["text"]))
                if path == "/api/maps/select" and set(data) == {"path"}:
                    return self._json(self.state.select_campus_map(data["path"]))
                raise ConsoleError("地图请求格式无效")
            if path == "/api/schedules":
                if not self.headers.get("Origin"):
                    raise ConsoleError("定时任务需要本机控制台 Origin", 403)
                return self._json(self.state.change_schedule(data))
            if path == "/api/update-check":
                if data:
                    raise ConsoleError("更新检查不接受额外参数")
                if not self.headers.get("Origin"):
                    raise ConsoleError("更新检查需要本机控制台 Origin", 403)
                from project_updates import check_for_updates
                return self._json({"ok": True, "update": check_for_updates()})
            if path == "/api/road-plan":
                if set(data) != {"config"}:
                    raise ConsoleError("路线规划请求仅接受 config")
                if not self.headers.get("Origin"):
                    raise ConsoleError("路线规划需要本机控制台 Origin", 403)
                return self._json(self.state.plan_roads(data["config"]))
            if path == "/api/jobs":
                if set(data) != {"action", "config"}:
                    raise ConsoleError("任务请求需要 action 和 config")
                return self._json(self.state.start_job(data["action"], data["config"]), 202)
            if path == "/api/stop":
                if data:
                    raise ConsoleError("停止请求不接受额外参数")
                return self._json(self.state.stop_job())
            if path == "/api/shutdown":
                if data:
                    raise ConsoleError("关闭请求不接受额外参数")
                result = self.state.request_shutdown()
                try:
                    self._json(result, 202)
                finally:
                    # shutdown must run outside the serve_forever thread and
                    # after responding, including when the client disconnects.
                    threading.Thread(target=self.server.shutdown, daemon=True,
                                     name="console-shutdown").start()
                return
            raise ConsoleError("接口不存在", 404)
        except ConsoleError as exc:
            self._json({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._json({"error": "控制请求失败：" + str(exc)}, 500)


def create_server(project_dir=PROJECT_DIR, host="127.0.0.1", port=8765, *, state=None):
    return ConsoleServer((host, port), state=state, project_dir=project_dir)


def serve_server(server, *, open_browser=False):
    """Run an already-bound console and always clean up its owned resources."""
    url = f"http://{server.server_address[0]}:{server.server_port}"
    print("运动世界 Web 控制台：" + url, flush=True)
    print("关闭此程序会停止它管理的控制任务；App 内记录请单独确认。", flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n正在关闭控制台…", flush=True)
    finally:
        server.state.close()
        server.server_close()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="运动世界本地 Web 控制台")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须为 1～65535")
    try:
        server = create_server(host=args.host, port=args.port)
    except OSError as exc:
        parser.error("无法启动本地控制台（端口可能已占用）：" + str(exc))
    return serve_server(server, open_browser=args.open_browser)


if __name__ == "__main__":
    raise SystemExit(main())
