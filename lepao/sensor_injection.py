"""Owned Android DATA_INJECTION sessions; no shake, GPS or application actions.

The bundled dex needs Android 12's system testing APIs, not an installed APK or
a JDK. Sensor delivery and application step counting are separate observations.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

DEFAULT_CADENCE = 130
MIN_CADENCE = 45
MAX_CADENCE = 200
SAMPLE_HZ = 50
PROTOCOL_VERSION = 1
DEVICE_ROOT = "/data/local/tmp/budao-sensor-injection"
HELPER_CLASS = "SensorInjectionHelper"
ARTIFACT_DIR = Path(__file__).with_name("android_sensor")


def validate_cadence(cadence):
    if type(cadence) is not int or not MIN_CADENCE <= cadence <= MAX_CADENCE:
        raise ValueError("传感器步频必须为 45～200 的整数")
    return cadence


def capability():
    return {"channel": "android-data-injection", "default_spm": DEFAULT_CADENCE,
            "custom_min_spm": MIN_CADENCE, "custom_max_spm": MAX_CADENCE,
            "output_cap_spm": MAX_CADENCE, "sample_hz": SAMPLE_HZ,
            "min_interval_s": 60.0 / MAX_CADENCE,
            "cap_reason": "标准 Android 加速度计注入；实际步数以 App 为准"}


def parse_sensor_mode(dump):
    match = re.search(r"(?m)^Mode[ \t]*:[ \t]*([A-Z_]+)(?:[ \t]*:[ \t]*[A-Za-z_][A-Za-z0-9_.]*)?[ \t]*\r?$", dump)
    if not match:
        raise RuntimeError("无法确认 Android 传感器当前模式")
    return match[1]


class _ADBTransport:
    def __init__(self, adb_path, serial):
        self.prefix = [str(adb_path), "-s", str(serial)]

    def run(self, arguments, timeout):
        result = subprocess.run(self.prefix + list(arguments), capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError("传感器 ADB 命令失败：" + (result.stderr or result.stdout)[-1200:].strip())
        return result.stdout

    def spawn(self, arguments):
        return subprocess.Popen(self.prefix + list(arguments), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


class AndroidSensorFeeder:
    """A bounded host controller backed by an independently supervised helper.

    pause() before start() selects an initially quiet session. stop() raises if
    NORMAL mode and the sampled original baseline cannot both be confirmed.
    max_cycles is for a finite sensor test; steps counts generated cycles only.
    transport is an internal test seam; it must implement run(args, timeout) and
    spawn(args). It never changes which device the production ADB client uses.
    """

    def __init__(self, client, cadence=DEFAULT_CADENCE, logger=print, *, adb_path=None,
                 serial=None, start_timeout=15.0, stop_timeout=12.0, max_cycles=None,
                 stop_requested=None, transport=None, artifact_dir=None):
        self.cadence = validate_cadence(cadence)
        if max_cycles is not None and (type(max_cycles) is not int or not 1 <= max_cycles <= 1000):
            raise ValueError("传感器测试周期必须为 1～1000 的整数")
        for value in (start_timeout, stop_timeout):
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("传感器等待时间必须为正数")
        self.client, self.log = client, logger
        self.adb_path, self.serial = adb_path, serial
        self.start_timeout, self.stop_timeout = float(start_timeout), float(stop_timeout)
        self.max_cycles = max_cycles
        self.stop_requested = stop_requested
        self._transport = transport
        self._artifact_dir = Path(artifact_dir) if artifact_dir else ARTIFACT_DIR
        self._token = uuid.uuid4().hex
        self._session = DEVICE_ROOT + "/session-" + self._token
        self._process = None
        self._condition = threading.Condition()
        self._write_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._heartbeat_stop = threading.Event()
        self._reader_done = threading.Event()
        self._paused = False
        self._ready = False
        self._finished = False
        self._attempted = False
        self._stop_attempted = False
        self._stop_error = None
        self._fatal = None
        self._result = None
        self._acks = {}
        self._sequence = 0
        self._last_status = time.monotonic()
        self.steps = 0

    @property
    def paused(self):
        return self._paused

    @property
    def fatal(self):
        return self._fatal

    @property
    def fatal_error(self):
        return self._fatal

    @property
    def finished(self):
        return self._finished or bool(self._result and self._valid_restore(self._result)
                                      and self._process is not None and self._process.poll() is not None)

    def is_alive(self):
        return self._process is not None and self._process.poll() is None

    def _fail(self, error):
        with self._condition:
            if self._fatal is None:
                self._fatal = error if isinstance(error, Exception) else RuntimeError(str(error))
            self._condition.notify_all()

    def _log(self, message):
        try:
            self.log(message)
        except Exception:
            pass  # A broken UI log sink must not interrupt sensor restoration.

    @staticmethod
    def _remaining(deadline, cap=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("等待传感器驱动超时")
        return min(remaining, cap) if cap else remaining

    def _resolve_transport(self, deadline):
        if self._transport is not None:
            return
        adb = self.adb_path or getattr(self.client, "adb_path", None)
        serial = self.serial or getattr(self.client, "_adb_serial", None) or getattr(self.client, "serial", None)
        if not isinstance(serial, str) or not serial:
            manager = getattr(self.client, "manager", None)
            if callable(manager):
                index = getattr(self.client, "vm_index", 0)
                data = json.loads(manager("info", "-v", str(index), timeout=self._remaining(deadline, 3)))
                if isinstance(data, list):
                    data = next((item for item in data if str(item.get("index")) == str(index)), {})
                elif "index" not in data:
                    data = data.get(str(index), {})
                if data.get("adb_port"):
                    serial = "%s:%s" % (data.get("adb_host_ip", "127.0.0.1"), data["adb_port"])
        if not isinstance(adb, (str, os.PathLike)) or not isinstance(serial, str) or not serial:
            raise RuntimeError("传感器注入需要明确的 ADB 路径和所选模拟器 serial")
        self._transport = _ADBTransport(adb, serial)

    def _artifact(self):
        dex = self._artifact_dir / "classes.dex"
        try:
            manifest = json.loads((self._artifact_dir / "manifest.json").read_text(encoding="utf-8"))
            payload = dex.read_bytes()
        except (OSError, ValueError) as exc:
            raise RuntimeError("缺少可分发的 Android 传感器 helper，请使用完整项目发行文件") from exc
        if (manifest.get("protocol") != PROTOCOL_VERSION or not payload.startswith(b"dex\n")
                or hashlib.sha256(payload).hexdigest() != manifest.get("sha256")):
            raise RuntimeError("Android 传感器 helper 完整性或协议校验失败")
        return dex

    def _mode(self, deadline):
        return parse_sensor_mode(self._transport.run(["shell", "dumpsys", "sensorservice"],
                                                     timeout=self._remaining(deadline, 3.0)))

    def _check_cancel(self):
        if self.stop_requested is not None and self.stop_requested():
            raise KeyboardInterrupt("已请求停止传感器驱动")

    def start(self):
        with self._lifecycle_lock:
            if self._attempted:
                if self._ready and self.is_alive() and self._fatal is None:
                    return
                raise RuntimeError("传感器驱动实例不能重复启动")
            self._attempted = True
            deadline = time.monotonic() + self.start_timeout
            try:
                self._check_cancel()
                dex = self._artifact()
                self._resolve_transport(deadline)
                if self._mode(deadline) != "NORMAL":
                    raise RuntimeError("传感器已处于非 NORMAL 模式，拒绝接管其它注入会话")
                self._check_cancel()
                self._transport.run(["shell", "mkdir", "-p", self._session], timeout=self._remaining(deadline, 3))
                self._check_cancel()
                remote_dex = self._session + "/classes.dex"
                self._transport.run(["push", str(dex), remote_dex], timeout=self._remaining(deadline, 4))
                self._check_cancel()
                self._last_status = time.monotonic()
                self._process = self._transport.spawn([
                    "shell", "app_process", "-Djava.class.path=" + remote_dex,
                    "/system/bin", HELPER_CLASS, "run", DEVICE_ROOT, self._token,
                    str(self.cadence), str(self._paused).lower(), str(self.max_cycles or 0)])
                threading.Thread(target=self._read_events, name="sensor-helper-output", daemon=True).start()
                threading.Thread(target=self._heartbeat, name="sensor-helper-heartbeat", daemon=True).start()
                with self._condition:
                    while not self._ready:
                        self._check_cancel()
                        if self._fatal:
                            raise self._fatal
                        if self._reader_done.is_set():
                            raise RuntimeError("传感器 helper 未就绪便退出")
                        self._condition.wait(min(.1, self._remaining(deadline)))
                if self._mode(deadline) != "DATA_INJECTION":
                    raise RuntimeError("传感器 helper 就绪后未读回 DATA_INJECTION")
                self._check_cancel()
                self._log("DI已就绪：独立设备监护运行，生成周期不是 App 实测步数")
            except BaseException as exc:
                if not isinstance(exc, KeyboardInterrupt):
                    self._fail(exc)
                if self._process is not None:
                    try:
                        self.stop()
                    except Exception as cleanup:
                        raise RuntimeError("传感器启动失败；清理结果：" + str(cleanup)) from exc
                raise

    def _read_events(self):
        # Raw os.read avoids a daemon holding a BufferedReader lock at Python exit.
        pending = b""
        try:
            while True:
                chunk = os.read(self._process.stdout.fileno(), 4096)
                if not chunk:
                    break
                pending += chunk
                if len(pending) > 65536:
                    raise RuntimeError("传感器 helper 输出行过长")
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    try:
                        event = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue  # app_process may print platform diagnostics.
                    if not isinstance(event, dict) or event.get("protocol") != PROTOCOL_VERSION or event.get("token") != self._token:
                        continue
                    self._receive(event)
        except Exception as exc:
            self._fail(exc)
        finally:
            self._reader_done.set()
            self._heartbeat_stop.set()
            # Close on the reader thread after os.read returned. On Windows a
            # different thread closing the same CRT fd can block behind read().
            try:
                self._process.stdout.close()
            except OSError:
                pass
            if not self._result and self._fatal is None:
                self._fail(RuntimeError("传感器 helper 连接异常中断，等待设备监护恢复"))
            with self._condition:
                self._condition.notify_all()

    def _receive(self, event):
        with self._condition:
            kind = event.get("event")
            if kind == "ready":
                if event.get("mode") != "DATA_INJECTION" or event.get("watchdog") is not True:
                    self._fail(RuntimeError("传感器 helper 缺少注入模式或独立监护确认"))
                else:
                    self._ready = True
            elif kind == "ack":
                self._acks[event.get("id")] = event
            elif kind == "error":
                self._fail(RuntimeError("传感器驱动：" + str(event.get("message", "未知错误"))))
            elif kind == "stopped":
                self._result = event
                if type(event.get("cycles")) is int and event["cycles"] >= self.steps:
                    self.steps = event["cycles"]
                if not self._valid_restore(event):
                    self._fail(RuntimeError("传感器驱动未能确认恢复 NORMAL 和原始基线"))
            elif kind == "status":
                steps = event.get("cycles")
                if type(steps) is int and steps >= self.steps:
                    self.steps = steps
            self._last_status = time.monotonic()
            self._condition.notify_all()

    def _write(self, command):
        with self._write_lock:
            if self._process is None or self._process.poll() is not None:
                raise RuntimeError("传感器 helper 已退出")
            payload = (command + "\n").encode("ascii")
            if os.write(self._process.stdin.fileno(), payload) != len(payload):
                raise RuntimeError("传感器控制命令未完整写入")

    def _heartbeat(self):
        while not self._heartbeat_stop.wait(.5):
            try:
                if self._ready and time.monotonic() - self._last_status > 4:
                    raise RuntimeError("传感器 helper 超过4秒未报告进展，停止续租")
                self._write("PING")
            except Exception as exc:
                self._fail(exc)
                self._heartbeat_stop.set()
                break

    def _command(self, command, value=None):
        if self._fatal:
            raise self._fatal
        self._sequence += 1
        sequence = self._sequence
        self._write("%s %d%s" % (command, sequence, " " + str(value) if value is not None else ""))
        deadline = time.monotonic() + 3
        with self._condition:
            while sequence not in self._acks:
                if self._fatal:
                    raise self._fatal
                if self._reader_done.is_set():
                    raise RuntimeError("传感器控制尚未确认，helper 已退出")
                self._condition.wait(min(.1, self._remaining(deadline)))
            event = self._acks.pop(sequence)
        if event.get("command") != command or event.get("ok") is not True:
            raise RuntimeError("传感器 helper 未确认控制命令 " + command)

    def pause(self):
        with self._lifecycle_lock:
            if self._fatal:
                raise self._fatal
            if self._paused:
                return
            if self._process is not None and not self.finished:
                try:
                    self._command("PAUSE")
                except Exception as exc:
                    self._fail(exc)
                    self._heartbeat_stop.set()
                    raise
            self._paused = True

    def resume(self):
        with self._lifecycle_lock:
            if self._fatal:
                raise self._fatal
            if not self._paused:
                return
            if self._process is not None and not self.finished:
                try:
                    self._command("RESUME")
                except Exception as exc:
                    self._fail(exc)
                    self._heartbeat_stop.set()
                    raise
            self._paused = False

    def set_cadence(self, cadence):
        cadence = validate_cadence(cadence)
        with self._lifecycle_lock:
            if self._fatal:
                raise self._fatal
            if self.cadence == cadence:
                return
            if self._process is not None and not self.finished:
                try:
                    self._command("CADENCE", cadence)
                except Exception as exc:
                    self._fail(exc)
                    self._heartbeat_stop.set()
                    raise
            self.cadence = cadence

    @staticmethod
    def _valid_restore(result):
        return (result.get("restored") is True and result.get("mode") == "NORMAL"
                and (result.get("baseline_verified") is True or result.get("untouched") is True))

    def stop(self):
        with self._lifecycle_lock:
            if self._stop_attempted:
                if self._stop_error is not None:
                    raise self._stop_error
                return
            if self._process is None:
                return
            self._stop_attempted = True
            try:
                self._stop_once()
            except BaseException as error:
                # Multiple runner/startup finally blocks share one cleanup
                # budget. An unconfirmed recovery remains an error on retry.
                self._stop_error = error
                raise

    def _stop_once(self):
        with self._lifecycle_lock:
            if self._finished or self._process is None:
                return
            deadline = time.monotonic() + self.stop_timeout
            self._heartbeat_stop.set()
            if self.is_alive():
                try:
                    self._write("STOP")
                except Exception:
                    pass  # The independent device lease must also expire.
            signaled = False
            while time.monotonic() < deadline:
                if self._result and self._process.poll() is not None:
                    break
                if not signaled:
                    try:
                        self._transport.run(["shell", "touch", self._session + "/stop"],
                                            timeout=self._remaining(deadline, 2))
                    except Exception:
                        pass
                    signaled = True
                if self._process.poll() is not None and self._result is None:
                    try:
                        raw = self._transport.run(["shell", "cat", self._session + "/result.json"],
                                                  timeout=self._remaining(deadline, 2))
                        result = json.loads(raw)
                        if result.get("token") == self._token and result.get("protocol") == PROTOCOL_VERSION:
                            self._result = result
                    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
                        pass
                with self._condition:
                    self._condition.wait(min(.1, max(0, deadline - time.monotonic())))
            try:
                if self._process.poll() is None:
                    raise RuntimeError("传感器 helper 未在期限内退出；设备监护仍应恢复，须人工核对")
                if not self._result or not self._valid_restore(self._result):
                    raise RuntimeError("无法确认传感器原始基线已恢复")
                if self._mode(deadline) != "NORMAL":
                    raise RuntimeError("清理后未读回传感器 NORMAL 模式")
                self._finished = True
                self._paused = True
                if self._result.get("untouched") is True:
                    self._log("DI已退出：未改变原始传感器状态，当前为 NORMAL")
                else:
                    self._log("DI已恢复：NORMAL，原始 XYZ 基线已重新采样核对")
            except Exception as exc:
                self._fail(exc)
                raise RuntimeError("传感器恢复失败：" + str(exc)) from exc
            finally:
                # Never terminate arbitrary device processes or enable an unknown DI session.
                streams = [self._process.stdin]
                if self._reader_done.is_set():
                    streams.append(self._process.stdout)
                for stream in streams:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if self._fatal:
                raise RuntimeError("传感器运行失败，已恢复 NORMAL：" + str(self._fatal)) from self._fatal

