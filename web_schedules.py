"""Persistent daily local-time schedules, without threads or job execution.

The console decides when a continuously observed new minute may be dispatched;
this store never scans missed minutes or reads the wall clock itself. Every
mutation takes a short cross-process file lock, reloads the latest document and
atomically saves before returning. A claimed date is never automatically retried.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
import errno
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid


SCHEMA_VERSION = 1
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_MESSAGE_CHARS = 2000
LOCK_TIMEOUT_S = 2.0
LOCK_POLL_S = .02
ACTIONS = frozenset(("run", "offline"))
RESULTS = frozenset(("started", "skipped", "failed"))
PUBLIC_FIELDS = ("id", "time", "action", "enabled", "last_date", "last_result", "last_message")
_RECORD_FIELDS = frozenset((*PUBLIC_FIELDS, "config", "blocked_minute"))
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_ID = re.compile(r"[0-9a-f]{32}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_MINUTE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2})\Z")


def _schedule_time(value):
    if not isinstance(value, str) or _TIME.fullmatch(value) is None:
        raise ValueError("定时时间必须为 HH:MM（00:00～23:59）")
    return value


def _identifier(value):
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise ValueError("定时任务编号无效")
    return value


def _date_text(value):
    if not isinstance(value, str) or _DATE.fullmatch(value) is None:
        raise ValueError("定时任务日期必须为 YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("定时任务日期无效") from exc
    return value


def _local_minute(now):
    if not isinstance(now, datetime):
        raise ValueError("定时判断需要本地 datetime")
    # The caller supplies local aware datetime. Do not convert its calendar
    # fields to UTC, which would change the promised daily HH:MM semantics.
    day = now.date().isoformat()
    clock = "%02d:%02d" % (now.hour, now.minute)
    return day, clock, day + "T" + clock


def _json_value(value, depth=0):
    if depth > 32:
        raise ValueError("定时配置嵌套层数过多")
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, list):
        return [_json_value(item, depth + 1) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _json_value(item, depth + 1) for key, item in value.items()}
    raise ValueError("定时配置必须仅包含有限数字和标准 JSON 类型")


def _config_snapshot(value):
    if not isinstance(value, dict):
        raise ValueError("定时配置快照必须为对象")
    return _json_value(value)


def _public(record):
    return {key: record[key] for key in PUBLIC_FIELDS}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("定时文件含重复 JSON 键")
        result[key] = value
    return result


def _invalid_number(_value):
    raise ValueError("定时文件含非有限数字")


class ScheduleStore:
    """Caller-serialized store; separate processes also share the lock file.

    Construction only remembers the path. Malformed documents are reported by
    snapshot()/mutations, so the console can still display a useful error.
    The lock file is deliberately retained across close/restart.
    """

    def __init__(self, path):
        self.path = Path(path).resolve()
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        stream = os.fdopen(descriptor, "r+b", buffering=0)
        acquired = False
        try:
            # Windows byte-range locks may extend beyond EOF. Do not seed the
            # file before locking: another process may already lock that byte.
            until = time.monotonic() + LOCK_TIMEOUT_S
            while True:
                stream.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= until:
                        raise OSError("定时文件正在被其他进程使用，请稍后重试") from exc
                    time.sleep(min(LOCK_POLL_S, max(0.0, until - time.monotonic())))
            yield
        finally:
            try:
                if acquired:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()

    def _read(self):
        try:
            with self.path.open("rb") as stream:
                payload = stream.read(MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return {"schema_version": SCHEMA_VERSION, "schedules": []}
        if len(payload) > MAX_FILE_BYTES:
            raise ValueError("定时文件超过大小限制，未修改原文件")
        try:
            document = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object,
                                  parse_constant=_invalid_number)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError("定时文件无法解析，未修改原文件：%s" % exc) from exc
        if (not isinstance(document, dict) or set(document) != {"schema_version", "schedules"}
                or type(document["schema_version"]) is not int
                or document["schema_version"] != SCHEMA_VERSION
                or not isinstance(document["schedules"], list)):
            raise ValueError("定时文件版本或结构无效，未修改原文件")
        identifiers = set()
        for record in document["schedules"]:
            if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
                raise ValueError("定时任务记录结构无效，未修改原文件")
            identifier = _identifier(record["id"])
            if identifier in identifiers:
                raise ValueError("定时文件含重复任务编号，未修改原文件")
            identifiers.add(identifier)
            _schedule_time(record["time"])
            if not isinstance(record["action"], str) or record["action"] not in ACTIONS:
                raise ValueError("定时任务仅支持 run 或 offline")
            if type(record["enabled"]) is not bool:
                raise ValueError("定时启用状态必须为布尔值")
            _config_snapshot(record["config"])
            blocked = record["blocked_minute"]
            match = _MINUTE.fullmatch(blocked) if isinstance(blocked, str) else None
            if match is None:
                raise ValueError("定时创建/启用分钟无效")
            _date_text(match[1])
            _schedule_time(match[2])
            if record["last_date"] is not None:
                _date_text(record["last_date"])
                if (not isinstance(record["last_result"], str)
                        or record["last_result"] not in RESULTS):
                    raise ValueError("定时触发结果无效")
            elif record["last_result"] is not None or record["last_message"] is not None:
                raise ValueError("定时结果缺少对应触发日期")
            message = record["last_message"]
            if message is not None and (not isinstance(message, str) or len(message) > MAX_MESSAGE_CHARS):
                raise ValueError("定时结果说明无效")
        return document

    def _write(self, document):
        payload = (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > MAX_FILE_BYTES:
            raise ValueError("定时文件超过大小限制，未修改原文件")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent,
                                             prefix=self.path.name + ".", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            # Windows antivirus/indexing or a just-closed reader can briefly
            # deny replacement. Keep the lock and the same full document;
            # retry only these sharing/access errors within a small budget.
            replace_until = time.monotonic() + .4
            while True:
                try:
                    os.replace(temporary, self.path)
                    break
                except OSError as exc:
                    if (os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33)
                            or time.monotonic() >= replace_until):
                        raise
                    time.sleep(min(LOCK_POLL_S, max(0.0, replace_until - time.monotonic())))
            temporary = None
            if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
                directory = os.open(str(self.path.parent), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    def _document_missing(self):
        try:
            self.path.stat()
        except FileNotFoundError:
            # Windows can report ERROR_PATH_NOT_FOUND even when an ancestor
            # exists as a regular file. Treat that as damage, not an empty
            # schedule list. Other access/stat errors also remain visible.
            ancestor = self.path.parent
            while True:
                try:
                    metadata = ancestor.stat()
                except FileNotFoundError:
                    if ancestor.parent == ancestor:
                        raise
                    ancestor = ancestor.parent
                    continue
                if not stat.S_ISDIR(metadata.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, "定时文件父路径不是目录", str(ancestor))
                return True
        return False

    def snapshot(self):
        if self._document_missing():
            return []
        # Readers share the tiny lock too: on Windows this avoids a reader's
        # open file handle transiently preventing the writer's atomic replace.
        with self._locked():
            return [_public(record) for record in self._read()["schedules"]]

    def add(self, time, action, validated_config, now):
        clock = _schedule_time(time)
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError("定时任务仅支持 run 或 offline")
        config = _config_snapshot(validated_config)
        _, _, minute = _local_minute(now)
        record = {"id": uuid.uuid4().hex, "time": clock, "action": action, "enabled": True,
                  "last_date": None, "last_result": None, "last_message": None,
                  "config": config, "blocked_minute": minute}
        with self._locked():
            document = self._read()
            document["schedules"].append(record)
            self._write(document)
        return _public(record)

    def set_enabled(self, id, enabled, now):
        identifier = _identifier(id)
        if type(enabled) is not bool:
            raise ValueError("定时启用状态必须为布尔值")
        _, _, minute = _local_minute(now)
        with self._locked():
            document = self._read()
            record = next((row for row in document["schedules"] if row["id"] == identifier), None)
            if record is None:
                raise ValueError("定时任务不存在")
            if record["enabled"] != enabled:
                record["enabled"] = enabled
                if enabled:
                    record["blocked_minute"] = minute
                self._write(document)
            return _public(record)

    def delete(self, id):
        identifier = _identifier(id)
        with self._locked():
            document = self._read()
            rows = document["schedules"]
            if not any(row["id"] == identifier for row in rows):
                raise ValueError("定时任务不存在")
            document["schedules"] = [row for row in rows if row["id"] != identifier]
            self._write(document)

    def claim_due(self, now):
        day, clock, minute = _local_minute(now)
        if self._document_missing():
            return []
        due = []
        with self._locked():
            document = self._read()
            for record in document["schedules"]:
                if (not record["enabled"] or record["time"] != clock or record["blocked_minute"] == minute
                        or record["last_date"] is not None and day <= record["last_date"]):
                    continue
                record.update(last_date=day, last_result="failed",
                              last_message="已登记本次触发，启动结果尚未确认；为避免重复，本日不会自动重试。")
                due.append({"id": record["id"], "date": day, "action": record["action"],
                            "config": _config_snapshot(record["config"])})
            if due:
                self._write(document)  # Persist ownership before allowing dispatch.
        return due

    def finish(self, id, date, result, message):
        identifier, day = _identifier(id), _date_text(date)
        if not isinstance(result, str) or result not in RESULTS:
            raise ValueError("定时结果必须为 started、skipped 或 failed")
        if message is not None and not isinstance(message, str):
            raise ValueError("定时结果说明必须为文本或 null")
        if message is not None:
            message = message[:MAX_MESSAGE_CHARS]
        with self._locked():
            document = self._read()
            record = next((row for row in document["schedules"] if row["id"] == identifier), None)
            if record is None or record["last_date"] != day:
                return False  # Deleted or superseded claims never resurrect/overwrite a task.
            record.update(last_result=result, last_message=message)
            self._write(document)
            return True
