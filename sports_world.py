# -*- coding: utf-8 -*-
"""运动世界 7.4.01 的原生界面读取和有状态操作。

Resource names come from the supplied APK's resources.arsc and
base_run_fragment layout. Dynamic checkpoint text still needs a visible distance;
this adapter never substitutes a coordinate or a distance from another app.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

from PIL import Image

from app_profiles import SPORTS_WORLD
from campus_state import RunState
from screen_state import ScreenReader, _OCR_LOCK, _ocr


UI_DUMP_PATH = "/sdcard/codex-sports-world-ui.xml"
_COMPONENT = re.compile(r"([A-Za-z_][\w.]*)/(\.?[A-Za-z_][\w.$]*)")
_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_ACTIVITY_BLOCK = re.compile(r"(?m)^\s{0,6}ACTIVITY\s+([^\s]+)[^\n]*")
_VIEW_LINE = re.compile(
    r"^(\s*)[\w.$]+\{\S+\s+([VIG])\S*\s+\S+\s+"
    r"(-?\d+),(-?\d+)-(-?\d+),(-?\d+)([^}]*)\}"
)
_FINISH_OCR_GUARD = threading.Lock()
_FINISH_OCR_TASK = None


def _finish_ocr_crop(model, crop, deadline):
    """Wait only until deadline; one worker owns the shared model until done."""
    global _FINISH_OCR_TASK
    with _FINISH_OCR_GUARD:
        if _FINISH_OCR_TASK is not None and not _FINISH_OCR_TASK["done"].is_set():
            crop.close()
            raise RuntimeError("上次结束确认识别尚未完成，未启动重复识别")
        task = {"done": threading.Event(), "result": None, "error": None}
        _FINISH_OCR_TASK = task

        def work():
            acquired = False
            try:
                left = deadline - time.monotonic()
                if left <= 0 or not _OCR_LOCK.acquire(timeout=left):
                    raise RuntimeError("结束确认截图识别繁忙，未发送位置点击")
                acquired = True
                if time.monotonic() >= deadline:
                    raise RuntimeError("结束确认截图识别已过期")
                task["result"] = model(crop)
            except BaseException as exc:
                task["error"] = exc
            finally:
                if acquired:
                    _OCR_LOCK.release()
                crop.close()
                task["done"].set()

        try:
            threading.Thread(target=work, name="finish-sheet-ocr", daemon=True).start()
        except BaseException:
            _FINISH_OCR_TASK = None
            crop.close()
            raise
    if not task["done"].wait(max(0.0, deadline - time.monotonic())):
        raise RuntimeError("结束确认截图识别超时，已丢弃本次结果")
    if task["error"] is not None:
        raise RuntimeError("结束确认截图识别失败：" + str(task["error"])) from task["error"]
    return task["result"]


class FinishPendingError(RuntimeError):
    """Recording exit is confirmed, but submission/saving remains unverified."""


@dataclass(frozen=True)
class RunViewState:
    status: str = "unknown"
    component: str = ""
    panel_expanded: bool | None = None
    screen_bounds: tuple[int, int, int, int] | None = None
    bottom_sheet_bounds: tuple[int, int, int, int] | None = None
    drag_handle_bounds: tuple[int, int, int, int] | None = None
    expanded_sheet_top: int | None = None
    collapsed_sheet_top: int | None = None
    pause_bounds: tuple[int, int, int, int] | None = None
    resume_bounds: tuple[int, int, int, int] | None = None
    finish_bounds: tuple[int, int, int, int] | None = None


def _intersect(a, b):
    if not a or not b:
        return None
    bounds = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return bounds if bounds[0] < bounds[2] and bounds[1] < bounds[3] else None


def parse_run_view_state(dump):
    """Read logical recording state and panel geometry from one resumed activity.

    Android prints child visibility independently of hidden parents. The pause
    button remains V under a G maxInfo panel while recording is collapsed; that
    is useful state evidence, but cannot supply a tappable screen coordinate.
    """
    headings = list(_ACTIVITY_BLOCK.finditer(dump or ""))
    resumed = []
    for index, heading in enumerate(headings):
        block = dump[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(dump)]
        state = re.search(r"(?m)^\s*mResumed=(true|false)\b", block)
        if state and state[1] == "true":
            resumed.append((heading[1], block))
    if len(resumed) != 1 or not SPORTS_WORLD.is_run_activity(resumed[0][0]):
        return RunViewState()
    component, block = resumed[0]
    canonical = _component(component)
    visibility = re.search(r"\bmWindowVisibility=(\d+)", block)
    if visibility and visibility[1] != "0":
        return RunViewState(component=canonical)
    frame = re.search(r"mDisplayFrame=Rect\((-?\d+),\s*(-?\d+)\s*-\s*(-?\d+),\s*(-?\d+)\)", block)
    screen = tuple(map(int, frame.groups())) if frame else None
    if screen and (screen[0] >= screen[2] or screen[1] >= screen[3]):
        screen = None
    hierarchy = block.split("View Hierarchy:", 1)
    if len(hierarchy) != 2:
        return RunViewState(component=canonical, screen_bounds=screen)
    # Store own visibility separately from effective ancestor visibility.
    views = {}
    stack = []
    countdown = False
    for line in hierarchy[1].splitlines():
        match = _VIEW_LINE.match(line)
        if not match:
            continue
        depth, own = len(match[1]), match[2]
        while stack and stack[-1][0] >= depth:
            stack.pop()
        left, top, right, bottom = map(int, match.group(3, 4, 5, 6))
        offset_x, offset_y = stack[-1][1][:2] if stack else (0, 0)
        bounds = (left + offset_x, top + offset_y, right + offset_x, bottom + offset_y)
        effective = own == "V" and (stack[-1][2] if stack else True)
        clipped = _intersect(bounds, stack[-1][3] if stack else screen)
        stack.append((depth, bounds, effective, clipped))
        rid = re.search(r"(?:app|" + re.escape(SPORTS_WORLD.package) + r"):id/([\w]+)", match[7])
        if not rid:
            continue
        name = rid[1]
        views[name] = (own, effective, bounds, clipped)
        # V flags alone can survive a removed countdown's zero-sized or
        # off-screen layout. Only an actually clipped on-screen area counts.
        if "countdown" in name.lower().replace("_", "") and effective and clipped:
            countdown = True
    own = {name: item[0] for name, item in views.items()}
    status = "unknown"
    # Without a valid display frame, countdown visibility cannot be established.
    if screen is not None and not countdown and own.get("run_unlock_view") == "G":
        if all(own.get(name) == visibility for name, visibility in
               (("run_pause", "V"), ("run_keep", "G"), ("run_finish", "G"), ("llPause", "G"))):
            status = "running"
        elif (own.get("run_pause") in ("I", "G") and
              all(own.get(name) == "V" for name in ("run_keep", "run_finish", "llPause"))):
            status = "paused"
    expanded = None
    maximum, compact = views.get("maxInfo"), views.get("mixInfo")
    if maximum and compact:
        if maximum[1] and not compact[1]:
            expanded = True
        elif compact[1] and not maximum[1]:
            expanded = False
    sheet = views.get("bottom_sheet")
    sheet_bounds = sheet[2] if sheet and sheet[1] else None
    handle = views.get("maxDrawer" if expanded else "mixDrawer") if expanded is not None else None
    handle_bounds = handle[3] if handle and handle[1] else None
    # Measured hidden panel sizes remain useful to calculate a drag destination.
    maximum_height = maximum[2][3] - maximum[2][1] if maximum else 0
    compact_height = compact[2][3] - compact[2][1] if compact else 0
    expanded_top = max(screen[1], screen[3] - maximum_height) if screen and maximum_height > 0 else None
    collapsed_top = max(screen[1], screen[3] - compact_height) if screen and compact_height > 0 else None
    def control_bounds(name):
        control = views.get(name)
        return control[3] if control and control[1] else None

    return RunViewState(status, canonical, expanded, screen, sheet_bounds, handle_bounds,
                        expanded_top, collapsed_top, control_bounds("run_pause"),
                        control_bounds("run_keep"), control_bounds("run_finish"))


@dataclass(frozen=True)
class UIElement:
    text: str
    resource_id: str = ""
    bounds: tuple[int, int, int, int] | None = None
    enabled: bool = True
    package: str = ""

    @property
    def name(self):
        return self.resource_id.rsplit("/", 1)[-1]


def _normal(text):
    return re.sub(r"\s+", "", text or "").replace("：", ":").replace("（", "(").replace("）", ")")


def _component(top):
    for package, activity in _COMPONENT.findall(top or ""):
        if package == SPORTS_WORLD.package:
            return package + activity if activity.startswith(".") else activity
    return ""


def _is_result(top):
    return _component(top) == SPORTS_WORLD.package + ".mvi.run.RunHistoryDetailActivity"


def _is_end_run(top):
    # RunEndActivity also implements an actual end-point running mode. Entering
    # it alone is not proof that the previous record has been submitted.
    return _component(top) == SPORTS_WORLD.package + ".mvi.run.RunEndActivity"


def _is_login(top):
    return _component(top) in {
        SPORTS_WORLD.package + ".mvi.login.LoginActivity",
        SPORTS_WORLD.package + ".mvi.register.TouristAccountActivity",
    }


def parse_ui_xml(xml):
    """Parse visible app nodes; unrelated permission/ad overlays are excluded."""
    root = ET.fromstring(xml)
    out = []
    for node in root.iter("node"):
        if node.get("visible-to-user") == "false":
            continue
        rid = node.get("resource-id", "")
        package = node.get("package", "")
        if package != SPORTS_WORLD.package and not rid.startswith(SPORTS_WORLD.package + ":id/"):
            continue
        match = _BOUNDS.fullmatch(node.get("bounds", ""))
        bounds = tuple(map(int, match.groups())) if match else None
        if bounds and (bounds[2] <= bounds[0] or bounds[3] <= bounds[1]):
            continue
        out.append(UIElement(node.get("text", "").strip(), rid, bounds,
                             node.get("enabled", "true") != "false", package))
    return out


def _distance(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(km|公里|千米|m|米)?", _normal(text), re.I)
    if not m:
        return None
    value = float(m.group(1))
    if not math.isfinite(value):
        return None
    return value if (m.group(2) or "").lower() in ("m", "米") else value * 1000.0


def _elapsed(text):
    m = re.fullmatch(r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})", _normal(text))
    if not m:
        return None
    h, minutes, seconds = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    if minutes >= 60 or seconds >= 60:
        return None
    return h * 3600 + minutes * 60 + seconds


def _fraction(text):
    m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", _normal(text))
    if not m:
        return None
    passed, total = map(int, m.groups())
    return (passed, total) if total > 0 and passed <= total else None


def _count(text):
    fraction = _fraction(text)
    return fraction[0] if fraction is not None else None


def _point(text):
    text = re.sub(r"\s+", " ", text or "").strip()
    pending = re.search(r"再跑\s*(\d+(?:\.\d+)?)\s*(公里|千米|km|米|m)", text, re.I)
    if pending:
        value = float(pending.group(1))
        return "", None, value * (1000 if pending.group(2).lower() in ("公里", "千米", "km") else 1)
    m = re.search(r"(?:距离?[您你]?|距离)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(公里|千米|km|米|m)", text, re.I)
    if m:
        name = re.sub(r"^(?:下一点位|下一个点位)\s*[:：]?", "", text[:m.start()]).strip(" ()（）:：")
        value = float(m.group(1)) * (1000 if m.group(2).lower() in ("公里", "千米", "km") else 1)
        return name, value, None
    return re.sub(r"^(?:下一点位|下一个点位)\s*[:：]?", "", text).strip(), None, None


def parse_sports_world_xml(xml, top):
    return state_from_nodes(parse_ui_xml(xml), top)


def state_from_nodes(nodes, top):
    if not SPORTS_WORLD.is_run_activity(top):
        return None
    by_id = {n.name: n for n in nodes if n.enabled}
    distance = next((v for key in ("tvValidDistance2", "tvValidDistance")
                     if key in by_id and (v := _distance(by_id[key].text)) is not None), None)
    elapsed = _elapsed(by_id["tvValidTime"].text) if "tvValidTime" in by_id else None
    resume = by_id.get("run_keep")
    pause = by_id.get("run_pause")
    if distance is None or elapsed is None or not (resume or pause):
        return None
    # Zero-valued default views can exist during the start countdown.
    if distance == 0 and elapsed == 0 and not resume:
        return None
    # The separate 0/1 "必经点" counter is not a completed five-point route.
    punched = next((v for key in ("run_sequence_five_number",)
                    if key in by_id and (v := _count(by_id[key].text)) is not None), 0)
    mandatory_node = by_id.get("run_random_five_number")
    mandatory = _fraction(mandatory_node.text) if mandatory_node else None
    target = " ".join(by_id[k].text for k in ("pass_icon_tip", "next_pass_tip")
                      if k in by_id and by_id[k].text and _normal(by_id[k].text) != "下一点位")
    name, cp_distance, pending = _point(target)
    return RunState(distance, elapsed, punched, target, name, cp_distance, pending,
                    "继续" if resume else "暂停",
                    mandatory_punched=mandatory[0] if mandatory else None,
                    mandatory_total=mandatory[1] if mandatory else None)


def _center(element):
    a, b, c, d = element.bounds
    return ((a + c) / 2.0, (b + d) / 2.0)


def _near_label(nodes, labels, parser):
    """Find a value immediately above, or on the same row left of its label."""
    candidates = []
    for label in nodes:
        if _normal(label.text) not in labels or not label.bounds:
            continue
        lx, ly = _center(label)
        lw, lh = label.bounds[2] - label.bounds[0], label.bounds[3] - label.bounds[1]
        for value in nodes:
            parsed = parser(value.text)
            if parsed is None or not value.bounds or value is label:
                continue
            vx, vy = _center(value)
            vw = value.bounds[2] - value.bounds[0]
            above = 0 <= label.bounds[1] - value.bounds[3] <= max(lh * 8, 120) and abs(vx - lx) <= max(lw, vw) * 0.8
            left = value.bounds[2] <= label.bounds[0] + lh and abs(vy - ly) <= lh * 1.2 and label.bounds[0] - value.bounds[2] <= max(lw * 2, 100)
            if above or left:
                candidates.append((abs(vx - lx) + abs(vy - ly), parsed))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def _sports_world_ocr_result(nodes, top, native_status=None):
    """Keep actual metric parsing separate from independently verified controls."""
    if not SPORTS_WORLD.is_run_activity(top):
        return None, "当前不是支持的跑步页面"
    if native_status not in (None, "running", "paused"):
        return None, "原生记录状态尚未确认"
    texts = {_normal(n.text) for n in nodes}
    resume = bool(texts & {"继续", "继续跑步"})
    pause = "暂停" in texts
    if native_status is not None:
        if ((native_status == "running" and resume)
                or (native_status == "paused" and pause and not resume)):
            return None, "OCR 控件文字与原生记录状态不一致，等待新画面"
        paused = native_status == "paused"
    else:
        if not resume and not pause:
            return None, "未确认暂停或继续控件，不能单凭数字判断正在记录"
        paused = resume
    distance = _near_label(nodes, {"公里", "里程(公里)", "里程公里"}, _distance)
    elapsed = _near_label(nodes, {"用时", "跑步时长"}, _elapsed)
    missing = [name for name, value in (("公里数字及标签", distance), ("用时数字及标签", elapsed))
               if value is None]
    if missing:
        return None, "数据面板尚未读全：未识别" + "、".join(missing)
    if distance == 0 and elapsed == 0 and not paused:
        return None, "公里与用时仍为初始零值，等待真实计时读数"
    # Random runs use "途径点" initially and "打卡成功" briefly after a pass.
    punched = _near_label(nodes, {"已打卡", "途径点", "打卡成功"}, _count)
    if punched is None:
        if _component(top).endswith(".RunRandomActivity"):
            return None, "数据面板尚未读全：未识别随机五点打卡计数，不能假定为零"
        punched = 0
    mandatory = _near_label(nodes, {"必经点"}, _fraction)
    targets = [n.text for n in nodes if re.search(r"(?:距[您你]|距离[您你]?)\s*[:：]?\s*\d", n.text)
               and not any(word in n.text for word in ("里程", "已跑", "累计"))]
    target = targets[0] if len(targets) == 1 else ""
    name, cp_distance, pending = _point(target)
    return RunState(distance, elapsed, punched, target, name, cp_distance, pending,
                    "继续" if paused else "暂停",
                    mandatory_punched=mandatory[0] if mandatory else None,
                    mandatory_total=mandatory[1] if mandatory else None), None


def parse_sports_world_ocr(nodes, top, native_status=None):
    """Read real numbers; optional native evidence replaces OCR control captions.

    A caller supplying native_status must verify it before and after the frame.
    Neither native evidence nor a missing OCR field supplies metric defaults.
    """
    return _sports_world_ocr_result(nodes, top, native_status)[0]


class SportsWorldReader(ScreenReader):
    def __init__(self, client, adb_path=None, serial=None, expand_panel=True):
        self.client = client
        self.adb = adb_path or getattr(client, "adb_path", None)
        if serial is None and not getattr(client, "_adb_serial", None):
            resolver = getattr(client, "_resolve_adb_serial", None)
            if resolver:
                resolver()
        self.serial = serial or getattr(client, "_adb_serial", None)
        if not self.adb or not self.serial:
            raise RuntimeError("运动世界读取器需要所选模拟器的 adb 路径和设备序列号")
        self._last_dist_m = 0.0
        self._last_elapsed_s = 0
        self._dump_retry_at = 0.0
        self.expand_panel = expand_panel
        self.panel_is_expanded = None
        self._last_view_state = RunViewState()
        self._collapsed_sheet_top = None
        self.last_read_issue = "尚未读取跑步数据"
        self.last_read_terminal_issue = None
        self.last_panel_issue = None
        self._recording_observed = False
        self._away_page = None
        self._away_reads = 0
        self._last_view_dump = None
        self._last_ocr_image = None
        self._diagnostic_kinds = set()
        self.last_finish_dialog_issue = None
        self.diagnostic_dir = Path(__file__).resolve().parent / ".webui" / "diagnostics"

    def top_activity(self, timeout=None):
        out = (self.client.adb_shell("dumpsys", "activity", "activities") if timeout is None else
               self._bounded_shell("dumpsys", "activity", "activities", timeout=timeout))
        return "\n".join(line for line in out.splitlines()
                         if "topResumedActivity" in line or "mResumedActivity" in line)

    def _bounded_shell(self, *args, timeout=4):
        out = subprocess.run([self.adb, "-s", self.serial, "shell", *args],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if out.returncode:
            raise RuntimeError((out.stderr or out.stdout).strip() or "ADB 读取失败")
        return out.stdout

    def ui_nodes(self):
        if time.monotonic() < self._dump_retry_at:
            return []
        try:
            out = self._bounded_shell("uiautomator", "dump", "--compressed", UI_DUMP_PATH)
            if "dumped to" not in out.lower():
                raise RuntimeError("UI dump 未完成")
            return parse_ui_xml(self._bounded_shell("cat", UI_DUMP_PATH))
        except (subprocess.TimeoutExpired, RuntimeError, ET.ParseError):
            # Busy timer views may never become idle. Do not read an older dump.
            self._dump_retry_at = time.monotonic() + 30.0
            return []

    def finish_dialog_nodes(self, timeout=2.0):
        """Read a fresh modal under one shared budget, bypassing busy-run cache.

        Called only after the finish hold. Never OCRs or reuses an older dump;
        the caller retains the original pause deadline before any confirmation.
        """
        end = time.monotonic() + max(0.0, timeout)
        path = "/sdcard/codex-sports-world-finish-%d.xml" % time.monotonic_ns()

        def remaining():
            value = end - time.monotonic()
            if value <= 0:
                raise RuntimeError("结束弹窗读取预算已用尽")
            return value

        try:
            out = self._bounded_shell("uiautomator", "dump", "--compressed", path, timeout=remaining())
            if "dumped to" not in out.lower():
                return []
            xml = self._bounded_shell("cat", path, timeout=remaining())
            if time.monotonic() > end:
                return []
            return parse_ui_xml(xml)
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ET.ParseError):
            return []

    def finish_position_nodes(self, timeout=2.5):
        """Read the pictured bottom sheet without waiting for UI idle.

        The supplied layout has 继续跑步 on the left and 确定 on the right.
        OCR must actually see both labels in those regions; coordinates are
        taken from this fresh image, never from a fixed desktop screenshot.
        """
        end = time.monotonic() + max(0.0, timeout)
        self.last_finish_dialog_issue = None

        def remaining():
            value = end - time.monotonic()
            if value <= 0:
                raise RuntimeError("结束确认截图读取超时，未使用过期坐标")
            return value

        try:
            views = self._checked_run_views(timeout=min(.8, remaining()))
            if (views.component != SPORTS_WORLD.package + ".mvi.run.RunRandomActivity"
                    or views.status != "paused" or not views.screen_bounds):
                self.last_finish_dialog_issue = "截图位置兼容仅适用于随机跑的原生暂停页"
                return []
            # Do not initialize an OCR model inside the limited pause phase.
            # read_state() has already read the real run metrics before pausing.
            import screen_state
            model = screen_state._OCR
            if model is None:
                self.last_finish_dialog_issue = "结束确认截图识别尚未预热"
                return []
            result = subprocess.run([self.adb, "-s", self.serial, "exec-out", "screencap", "-p"],
                                    capture_output=True, timeout=remaining(),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode or not result.stdout or len(result.stdout) > 16 * 1024 * 1024:
                raise RuntimeError("未取得本次结束确认截图")
            with Image.open(io.BytesIO(result.stdout)) as source:
                image = source.convert("RGB")
            width, height = image.size
            left, top, right, bottom = views.screen_bounds
            if (left != 0 or top != 0 or (right, bottom) != image.size or width < 320
                    or not .48 <= width / height <= .65):
                self.last_finish_dialog_issue = "截图尺寸或窗口方向与原生屏幕不一致，未使用位置兼容"
                return []
            y0, y1 = round(height * .60), round(height * .98)
            remaining()
            recognized, _ = _finish_ocr_crop(model, image.crop((0, y0, width, y1)), end)
            remaining()  # A late inference must never authorize a stale tap.
            current = self._checked_run_views(timeout=min(.8, remaining()))
            if (current.component != views.component or current.status != "paused"
                    or current.screen_bounds != views.screen_bounds):
                self.last_finish_dialog_issue = "截图识别期间暂停状态或屏幕尺寸已改变，未使用旧坐标"
                return []
            remaining()
            nodes = []
            for polygon, text, confidence in recognized or []:
                if confidence < .75:
                    continue
                xs, ys = zip(*polygon)
                nodes.append(UIElement(text, bounds=(round(min(xs)), round(min(ys)) + y0,
                                                     round(max(xs)), round(max(ys)) + y0)))
            confirms = [n for n in nodes if _normal(n.text) == "确定"]
            continues = [n for n in nodes if _normal(n.text) == "继续跑步"]
            if len(confirms) != 1 or len(continues) != 1:
                self.last_finish_dialog_issue = "截图未同时识别到右侧确定与左侧继续跑步，未发送位置点击"
                return []
            cx, cy = _center(confirms[0])
            lx, ly = _center(continues[0])
            if not (.52 * width < cx < .97 * width and .03 * width < lx < .48 * width
                    and .84 * height < cy < .97 * height and abs(cy - ly) < .04 * height):
                self.last_finish_dialog_issue = "确认按钮位置不符合截图中的左右布局，未发送位置点击"
                return []
            return nodes
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.last_finish_dialog_issue = str(exc)[:180]
            return []

    def ocr_nodes(self):
        image = self.shot()
        self._last_ocr_image = image
        with _OCR_LOCK:
            result, _ = _ocr()(image)
        nodes = []
        for polygon, text, confidence in result or []:
            if confidence < 0.5:
                continue
            xs, ys = zip(*polygon)
            nodes.append(UIElement(text, bounds=(int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))))
        return nodes

    def _run_views(self, top, timeout=None):
        self._last_view_dump = (self.client.adb_shell("dumpsys", "activity", "top") if timeout is None else
                                self._bounded_shell("dumpsys", "activity", "top", timeout=timeout))
        state = parse_run_view_state(self._last_view_dump)
        if state.component != _component(top):
            state = RunViewState()
        return self._remember_views(state)

    def _remember_views(self, state):
        self._last_view_state = state
        self.panel_is_expanded = state.panel_expanded
        if state.status in ("running", "paused"):
            self._recording_observed = True
            self._away_page, self._away_reads = None, 0
            self.last_read_terminal_issue = None
        if self._panel_ready(state, False):
            self._collapsed_sheet_top = state.bottom_sheet_bounds[1]
        return state

    @staticmethod
    def _panel_ready(views, expanded):
        if (views.panel_expanded is not expanded or not views.screen_bounds or
                not views.bottom_sheet_bounds):
            return False
        expected = views.expanded_sheet_top if expanded else views.collapsed_sheet_top
        tolerance = max(3, round((views.screen_bounds[3] - views.screen_bounds[1]) * .02))
        # Visibility changes during the bottom sheet animation. A partial panel
        # must not count as a full read, or replace the remembered collapsed top.
        return expected is not None and abs(views.bottom_sheet_bounds[1] - expected) <= tolerance

    def _note_page(self, top):
        """Require separate fresh page reads before declaring a record gone."""
        if SPORTS_WORLD.is_run_activity(top):
            self._away_page, self._away_reads = None, 0
            self.last_read_terminal_issue = None
            return
        page = ("首页" if SPORTS_WORLD.is_home_activity(top) else
                "记录结束页" if _is_result(top) else "登录页" if _is_login(top) else None)
        if not self._recording_observed or page is None:
            self._away_page, self._away_reads = None, 0
            return
        self._away_reads = self._away_reads + 1 if self._away_page == page else 1
        self._away_page = page
        if self._away_reads >= 2:
            self.last_read_terminal_issue = "连续两次读取确认 App 已返回%s；不会重复开始或自动保存。" % page

    def _save_read_diagnostic(self, kind):
        """Save existing observations locally, without extra device reads."""
        if self.diagnostic_dir is None or kind in self._diagnostic_kinds:
            return
        self._diagnostic_kinds.add(kind)
        try:
            folder = Path(self.diagnostic_dir)
            folder.mkdir(parents=True, exist_ok=True)
            stem = folder / ("sports-world-%s-%s-%d" % (kind, time.strftime("%Y%m%d-%H%M%S"), os.getpid()))
            if self._last_view_dump:
                stem.with_suffix(".txt").write_text(self._last_view_dump, encoding="utf-8")
            if kind == "ocr" and self._last_ocr_image is not None:
                self._last_ocr_image.save(stem.with_suffix(".png"))
            stem.with_suffix(".json").write_text(json.dumps({
                "issue": self.last_read_issue, "panel_issue": self.last_panel_issue,
                "panel_expanded": self.panel_is_expanded,
                "note": "仅保存已有原生布局与已有截图，不额外操作设备；文件只在本机保存。",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, AttributeError):
            pass

    def _checked_run_views(self, timeout=None):
        end = time.monotonic() + timeout if timeout is not None else None

        def remaining():
            if end is None:
                return None
            left = end - time.monotonic()
            if left <= 0:
                raise RuntimeError("运动世界原生界面读取超时")
            return left

        try:
            top = self.top_activity(timeout=remaining())
            if not SPORTS_WORLD.is_run_activity(top):
                return self._remember_views(RunViewState())
            views = self._run_views(top, timeout=remaining())
            if views.component != _component(top) or _component(self.top_activity(timeout=remaining())) != _component(top):
                views = RunViewState()
            return self._remember_views(views)
        except (RuntimeError, subprocess.TimeoutExpired):
            return self._remember_views(RunViewState())

    def recording_status(self, timeout=None):
        return self._checked_run_views(timeout).status

    def run_controls(self, timeout=None):
        """Native controls only: no OCR or UIAutomator idle wait."""
        views = self._checked_run_views(timeout)
        if views.status not in ("running", "paused"):
            return []
        return [UIElement("", SPORTS_WORLD.package + ":id/" + name, bounds,
                          package=SPORTS_WORLD.package)
                for name, bounds in (("run_pause", views.pause_bounds),
                                     ("run_keep", views.resume_bounds),
                                     ("run_finish", views.finish_bounds)) if bounds]

    def _move_panel(self, expanded, top, views):
        self.last_panel_issue = None
        if (views.status not in ("running", "paused") or views.panel_expanded is None or
                not views.drag_handle_bounds or not views.bottom_sheet_bounds or not views.screen_bounds):
            self.last_panel_issue = "原生面板或拖动区域尚未就绪"
            return False
        if self._panel_ready(views, expanded):
            return True
        if _component(top) != views.component:
            self.last_panel_issue = "页面已切换，未发送面板手势"
            return False
        # The APK starts with maxInfo GONE. On the very first run its height can
        # be zero: no expanded_sheet_top exists until the first successful drag.
        # Drag the visible header far enough upwards instead of waiting for a
        # hidden panel to measure itself. All coordinates come from this frame.
        for _ in range(2):
            current = self._checked_run_views(timeout=1.5)
            if current.component != views.component or current.status != views.status:
                self.last_panel_issue = "记录状态或页面已改变，已停止面板手势"
                return False
            if self._panel_ready(current, expanded):
                return True
            handle, sheet, screen = current.drag_handle_bounds, current.bottom_sheet_bounds, current.screen_bounds
            if not handle or not sheet or not screen or current.panel_expanded is None:
                self.last_panel_issue = "未识别到可见的面板拖动区域"
                return False
            x = (handle[0] + handle[2]) // 2
            y = min(screen[3] - 2, handle[3] + max(handle[3] - handle[1], 2))
            if not (sheet[0] < x < sheet[2] and sheet[1] < y < min(sheet[3], screen[3])):
                self.last_panel_issue = "面板拖动区域超出屏幕，未发送手势"
                return False
            offset = y - sheet[1]
            if expanded:
                target = screen[1] + round((screen[3] - screen[1]) * .25)
                if current.expanded_sheet_top is not None:
                    target = min(target, current.expanded_sheet_top + offset)
            else:
                destination = (self._collapsed_sheet_top if self._collapsed_sheet_top is not None
                               else current.collapsed_sheet_top)
                if destination is None:
                    self.last_panel_issue = "尚无可用的折叠位置，未发送手势"
                    return False
                target = destination + offset
            target = max(screen[1] + 1, min(screen[3] - 2, target))
            if (expanded and target >= y) or (not expanded and target <= y):
                self.last_panel_issue = "没有足够的面板拖动距离"
                return False
            self._bounded_shell("input", "swipe", str(x), str(y), str(x), str(target), "650", timeout=2.0)
            end, stable_top = time.monotonic() + 2.0, None
            while time.monotonic() < end:
                changed = self._checked_run_views(timeout=min(1.0, end - time.monotonic()))
                if changed.component != views.component or changed.status != views.status:
                    self.last_panel_issue = "手势后记录状态或页面已改变，已停止展开"
                    return False
                if self._panel_ready(changed, expanded):
                    new_top = changed.bottom_sheet_bounds[1]
                    if stable_top is not None and abs(stable_top - new_top) <= 2:
                        return True
                    stable_top = new_top
                else:
                    stable_top = None
                time.sleep(min(.12, max(0.0, end - time.monotonic())))
        self.last_panel_issue = "已上拉两次，但原生面板尚未到达稳定位置" if expanded else "面板尚未稳定折叠"
        return False

    def collapse_panel(self):
        top = self.top_activity()
        if not SPORTS_WORLD.is_run_activity(top):
            return False
        views = self._run_views(top)
        return self._move_panel(False, top, views)

    def read_state(self):
        try:
            return self._read_state_frame()
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            self.last_read_issue = "读取跑步界面失败：%s；等待后重试" % exc
            return None

    def _read_state_frame(self):
        top = self.top_activity()
        self._note_page(top)
        if not SPORTS_WORLD.is_run_activity(top):
            self.last_read_issue = "当前不是跑步记录页面"
            return None
        views = self._run_views(top)
        if views.component and views.status == "unknown":
            self.last_read_issue = "原生记录状态尚未就绪，请检查倒计时、锁屏或页面切换"
            return None
        if views.status in ("running", "paused"):
            if self.expand_panel and not self._panel_ready(views, True):
                if not self._move_panel(True, top, views):
                    self.last_read_issue = "尚未确认跑步数据面板展开：" + (self.last_panel_issue or "等待界面稳定后重试")
                    self._save_read_diagnostic("panel")
                    return None
            # A ticking run page never idles reliably for UIAutomator. Its raw
            # view flags supply recording status; OCR supplies the actual text.
            state, issue = _sports_world_ocr_result(self.ocr_nodes(), top, native_status=views.status)
            self.last_read_issue = issue
            if state is None:
                self._save_read_diagnostic("ocr")
            if state is not None and state.paused != (views.status == "paused"):
                self.last_read_issue = "画面与原生记录状态不一致，等待新画面"
                return None
            if state is not None:
                # The user can pause or lock without changing the Activity.
                latest = self._run_views(top)
                if latest.status != ("paused" if state.paused else "running"):
                    self.last_read_issue = "截图期间记录状态发生变化，旧读数已丢弃"
                    return None
        else:
            nodes = self.ui_nodes()
            state = state_from_nodes(nodes, top)
            if state is not None and _component(top).endswith(".RunRandomActivity"):
                counter = next((node for node in nodes if node.name == "run_sequence_five_number"), None)
                if counter is None or _count(counter.text) is None:
                    state = None
            if state is None:
                state, issue = _sports_world_ocr_result(self.ocr_nodes(), top)
                self.last_read_issue = issue
        # Reject a screenshot or hierarchy captured across an activity change.
        if _component(self.top_activity()) != _component(top):
            self.last_read_issue = "读取期间页面发生变化，旧读数已丢弃"
            return None
        if state is not None:
            self.last_read_issue = None
        return state


class SportsWorldController:
    ACTION_TIMEOUT_S = 30.0
    PAUSE_PHASE_TIMEOUT_S = 20.0
    PAUSE_CONFIRM_TIMEOUT_S = 4.0
    HOLD_REQUIRED_S = 3.5

    def __init__(self, client, reader, log=print, stop_requested=None):
        self.client, self.reader, self.log = client, reader, log
        self.stop_requested = stop_requested

    def _check_cancel(self):
        if self.stop_requested is not None and self.stop_requested():
            raise KeyboardInterrupt("控制台请求停止任务")

    def _snapshot(self):
        self._check_cancel()
        top = self.reader.top_activity()
        if _is_login(top):
            raise RuntimeError("运动世界尚未登录，请先在模拟器内完成登录")
        if not (SPORTS_WORLD.is_run_activity(top) or SPORTS_WORLD.is_home_activity(top)
                or _is_result(top) or _is_end_run(top)):
            raise RuntimeError("运动世界处于未支持的页面，请先打开已选择跑步模式的开始页：" + top)
        nodes = self.reader.ui_nodes()
        return top, nodes

    def _control(self, top, nodes, names, texts):
        matches = [n for n in nodes if n.enabled and n.bounds and
                   (n.name in names or _normal(n.text) in texts)]
        # Prefer resource IDs: parent containers and text children can overlap.
        named = [n for n in matches if n.name in names]
        if len(named) == 1:
            return named[0]
        if not matches:
            matches = [n for n in self.reader.ocr_nodes() if n.bounds and _normal(n.text) in texts]
        return matches[0] if len(matches) == 1 else None

    def _act(self, element, top, hold=False, deadline=None):
        self._check_cancel()
        if not element or not element.bounds:
            raise RuntimeError("未识别到可操作的运动世界控件")
        if deadline is None:
            current_top = self.reader.top_activity()
        else:
            remaining = deadline - time.monotonic()
            if remaining < self.HOLD_REQUIRED_S:
                raise RuntimeError("运动世界暂停阶段剩余时间不足，已取消后续操作")
            current_top = self.reader.top_activity(timeout=min(1.0, remaining))
            if deadline - time.monotonic() < self.HOLD_REQUIRED_S:
                raise RuntimeError("运动世界暂停阶段剩余时间不足，已取消后续操作")
        if _component(current_top) != _component(top):
            raise RuntimeError("运动世界页面已切换，已取消本次点击")
        x, y = map(lambda value: str(int(value)), _center(element))
        args = ("input", "swipe", x, y, x, y, "2600") if hold else ("input", "tap", x, y)
        self._check_cancel()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            self.reader._bounded_shell(*args, timeout=min(self.HOLD_REQUIRED_S if hold else 1.5, remaining))
        else:
            self.client.adb_shell(*args)

    def _native_control(self, name, timeout):
        if timeout <= 0:
            return None
        controls = self.reader.run_controls(timeout=timeout)
        matches = [control for control in controls if control.enabled and control.bounds and
                   control.resource_id == SPORTS_WORLD.package + ":id/" + name]
        return matches[0] if len(matches) == 1 else None

    def _wait_paused_native(self, deadline):
        end = min(deadline - self.HOLD_REQUIRED_S, time.monotonic() + self.PAUSE_CONFIRM_TIMEOUT_S)
        while True:
            self._check_cancel()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("未在 4 秒内确认运动世界暂停状态，已停止自动结束")
            status = self.reader.recording_status(timeout=min(1.0, remaining))
            if status == "paused" and time.monotonic() <= end:
                return
            if time.monotonic() >= end:
                raise RuntimeError("未在 4 秒内确认运动世界暂停状态，已停止自动结束")
            time.sleep(min(0.1, max(0.0, end - time.monotonic())))

    def _wait_recording_exit(self, deadline):
        dialog_reader = getattr(self.reader, "finish_dialog_nodes", None)
        position_reader = getattr(self.reader, "finish_position_nodes", None)
        end = min(deadline, time.monotonic() + (10.0 if callable(dialog_reader) else 2.0))
        clicked, saved = set(), False
        last_issue, logged_issue = "尚未读取到结束确认弹窗", None
        while True:
            self._check_cancel()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("长按结束后仍未确认离开跑步页，请立即手动核对记录。最近情况：" + last_issue)
            top = self.reader.top_activity(timeout=min(1.0, remaining))
            if not SPORTS_WORLD.is_run_activity(top) and not _is_end_run(top):
                if SPORTS_WORLD.is_home_activity(top) or _is_result(top):
                    return saved
                raise RuntimeError("结束记录后进入未支持页面，请手动核对记录")
            # A successful hold opens a BottomSelectDialog in the SAME running
            # Activity. Do not wait for an impossible exit before confirming it.
            nodes = []
            from_position = False
            # A ticking paused page can keep UIAutomator permanently non-idle.
            # First inspect just the pictured bottom sheet using the warmed OCR.
            budget = min(2.5, end - time.monotonic(), deadline - time.monotonic() - self.HOLD_REQUIRED_S)
            if callable(position_reader) and budget > 0 and not any(key[0] == _component(top) for key in clicked):
                nodes = position_reader(timeout=budget)
                from_position = bool(nodes)
            budget = min(2.0, end - time.monotonic(), deadline - time.monotonic() - self.HOLD_REQUIRED_S)
            need_native = not nodes or (not self._invalid(nodes) and self._finish_confirmation(top, nodes) is None)
            if need_native and callable(dialog_reader) and budget > 0:
                native_nodes = dialog_reader(timeout=budget)
                if native_nodes:
                    nodes, from_position = native_nodes, False
            elif not nodes and _is_end_run(top) and not callable(dialog_reader):
                nodes = self.reader.ui_nodes()
            self._check_cancel()
            if self._invalid(nodes):
                raise RuntimeError("运动世界结束确认提示未完成或无法保存，未点击强行提交；请在 App 核对记录")
            saved = saved or self._success(nodes)
            control = self._finish_confirmation(top, nodes)
            if control is not None:
                # Native and screenshot readers share one action gate. A later
                # native read must not duplicate the preceding screenshot tap.
                key = (_component(top), _normal(control.text))
                if key not in clicked:
                    clicked.add(key)
                    self._act(control, top, deadline=deadline)
                    self.log(("已按截图布局识别并点击右侧“确定”" if from_position else "已确认有明确跑步结束语境的提交弹窗")
                             + "，继续核对记录保存结果。")
                last_issue = "已发送结束确认，仍在等待 App 离开跑步页；不会重复点击"
            elif clicked:
                last_issue = "已发送结束确认，仍在等待 App 离开跑步页；不会重复点击"
            elif nodes:
                last_issue = "已读到界面，但尚未同时确认完成文案和成对的结束按钮"
            else:
                last_issue = getattr(self.reader, "last_finish_dialog_issue", None) or "本次未读取到结束弹窗，继续有限核对"
            if last_issue != logged_issue:
                self.log("结束确认核对：" + last_issue)
                logged_issue = last_issue
            time.sleep(min(0.1, max(0.0, end - time.monotonic())))

    def _wait_running(self, paused=False):
        end = time.monotonic() + self.ACTION_TIMEOUT_S
        last_issue = "倒计时、权限提示或原生控件尚未就绪"
        while True:
            self._check_cancel()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("30 秒内未确认运动世界原生记录状态：%s；未重复点击 GO，请在 App 核对记录。" % last_issue)
            try:
                top = self.reader.top_activity(timeout=min(1.0, remaining))
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                top = ""
                last_issue = "原生页面读取失败：%s" % exc
            self._check_cancel()
            if _is_login(top):
                raise RuntimeError("运动世界返回登录页，请先完成登录；未重复点击开始")
            if SPORTS_WORLD.is_run_activity(top):
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("30 秒内未确认运动世界原生记录状态：原生页面读取已超过等待预算；未重复点击 GO。")
                try:
                    status = self.reader.recording_status(timeout=min(1.0, remaining))
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    status = "unknown"
                    last_issue = "原生记录状态读取失败：%s" % exc
                self._check_cancel()
                if time.monotonic() > end:
                    raise RuntimeError("30 秒内未确认运动世界原生记录状态：原生状态读数迟于等待预算返回；未重复点击 GO。")
                if status == ("paused" if paused else "running"):
                    self.log("已确认运动世界原生%s状态；完整跑步数据将由后台读取，不再点击开始。" % (
                        "暂停" if paused else "正在记录"))
                    return None
                if status == "paused":
                    last_issue = "App 已进入暂停状态，请手动核对；不会重复开始"
                else:
                    last_issue = "已在跑步页，倒计时或原生记录控件尚未就绪"
            elif SPORTS_WORLD.is_home_activity(top):
                last_issue = "App 仍在准备页，请核对定位、运动权限和开始倒计时"
            elif top and any(word in top.lower() for word in ("permissioncontroller", "grantpermissionsactivity", "requestpermissionsactivity")):
                raise RuntimeError("运动世界启动后出现系统权限页面，请手动处理定位或运动权限；未重复点击 GO。")
            elif top:
                raise RuntimeError("运动世界启动后进入未支持页面，已停止核对；不会重复开始：" + top)
            if time.monotonic() >= end:
                raise RuntimeError("30 秒内未确认运动世界原生记录状态：%s；未重复点击 GO，请在 App 核对记录。" % last_issue)
            time.sleep(min(.4, max(0.0, end - time.monotonic())))

    def _start_tap(self, control, top):
        """One bounded start/resume attempt, independent of finish's budget."""
        self._check_cancel()
        if control is None or not control.bounds:
            raise RuntimeError("未识别到运动世界开始或继续控件")
        if _component(self.reader.top_activity(timeout=2.0)) != _component(top):
            raise RuntimeError("运动世界页面已切换，未发送开始或继续点击")
        self._check_cancel()
        x, y = (str(int(value)) for value in _center(control))
        self.reader._bounded_shell("input", "tap", x, y, timeout=2.0)
        self._check_cancel()

    def start(self):
        """Return optional metrics; None means native running is confirmed.

        Native confirmation never creates a zero-filled RunState. The runner
        separately waits for real metrics before starting movement or cadence.
        """
        self._check_cancel()
        top = self.reader.top_activity(timeout=2.0)
        self._check_cancel()
        if _is_login(top):
            raise RuntimeError("运动世界尚未登录，请先在模拟器内完成登录")
        if SPORTS_WORLD.is_run_activity(top):
            try:
                status = self.reader.recording_status(timeout=2.0)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                status = "unknown"
            self._check_cancel()
            if status == "running":
                self.log("运动世界已在记录；不会重复点击 GO，正在等待真实跑步读数。")
                return None
            if status != "paused":
                self.log("已在运动世界跑步页，等待原生记录状态；不会再次点击 GO。")
                return self._wait_running()
            control = self._native_control("run_keep", timeout=2.0)
            if control is None:
                raise RuntimeError("运动世界已暂停，但没有可见原生继续控件；未发送开始点击")
            action = "继续"
        else:
            if not SPORTS_WORLD.is_home_activity(top):
                raise RuntimeError("运动世界处于未支持的开始页面，请先打开校园跑准备页：" + top)
            nodes = self.reader.ui_nodes()
            self._check_cancel()
            by_id = {node.name: node for node in nodes}
            target, go = by_id.get("tvTarget"), by_id.get("img_start_btn")
            if not target or "学校要求" not in target.text:
                raise RuntimeError("请先在运动世界手动选择校园跑，并确认学校要求页面")
            blockers = ("准备中", "定位中", "开启位置权限", "开启定位权限", "开启运动权限", "权限未开启")
            if not go or not go.enabled or not go.bounds or any(any(word in node.text for word in blockers) for node in nodes):
                raise RuntimeError("运动世界校园跑尚未准备完成，请先处理定位、运动权限或“跑步准备中”提示")
            starts = [node for node in nodes if node.enabled and node.bounds and node.name == "sport_type_start_btn"]
            if len(starts) > 1:
                raise RuntimeError("运动世界开始控件不唯一，未发送点击")
            control = starts[0] if starts else go
            action = "开始"
        sent = False
        try:
            self._start_tap(control, top)
            sent = True
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # A timed-out ADB tap may already have reached the App. Check its
            # state instead of resending a potentially duplicate action.
            self.log("%s请求未获得明确回执：%s；只核对原生状态，不重复点击。" % (action, exc))
        self.log(("已发送%s请求，" % action if sent else "正在核对 App，")
                 + "等待原生记录状态（最多 30 秒）；不等待 OCR，也不重复点击 GO。")
        return self._wait_running()

    @staticmethod
    def _success(nodes):
        return any(any(phrase in _normal(n.text) for phrase in
                       ("跑步已完成，成绩已上传", "成绩已上传", "跑步记录已保存", "运动记录已保存",
                        "跑步记录已提交", "跑步成绩已提交", "成绩提交成功", "成绩上传成功", "跑步记录保存成功"))
                   for n in nodes)

    @staticmethod
    def _invalid(nodes):
        return any(any(phrase in n.text for phrase in
                       ("无法保存", "无法计算成绩", "成绩无效", "未达标", "未完成跑步标准",
                        "未完成提醒", "本次跑步还未完成"))
                   for n in nodes)

    @staticmethod
    def _finish_confirmation(top, nodes):
        """Match exact APK dialog roles plus run-specific content, never 确定 alone."""
        if not (SPORTS_WORLD.is_run_activity(top) or _is_result(top) or _is_end_run(top)):
            return None
        if SportsWorldController._invalid(nodes):
            return None
        usable = [node for node in nodes if node.enabled and node.bounds]
        content = _normal(" ".join(_normal(node.text) for node in nodes
                           if (node.name in ("tv_content", "tvContent", "tv_message", "message")
                               and node.resource_id.startswith(SPORTS_WORLD.package + ":id/"))
                           or not node.resource_id))
        complete = ("恭喜完成" in content or "你已完成跑步标准" in content or
                    "本次跑步已完成" in content or "跑步已完成" in content)
        explicit_end = bool(re.search(r"(?:确定|确认|是否).{0,8}结束.{0,8}(?:跑步|记录)|结束.{0,8}(?:跑步|记录).{0,8}提交", content))
        saved = SportsWorldController._success(nodes)
        matches = []
        for node in usable:
            text = _normal(node.text)
            native = (node.name in ("tv_ui_confirm", "tv_ui_cancel")
                      and node.resource_id == SPORTS_WORLD.package + ":id/" + node.name)
            ocr = not node.resource_id
            if not (native or ocr):
                continue
            other_name = "tv_ui_cancel" if node.name == "tv_ui_confirm" else "tv_ui_confirm"
            continues = any(_normal(other.text) == "继续跑步" and (
                other.resource_id == SPORTS_WORLD.package + ":id/" + other_name if native else not other.resource_id)
                for other in usable)
            if (text == "确定" and (node.name == "tv_ui_confirm" or ocr)
                    and (saved or complete and continues)):
                matches.append(node)
            elif (text == "结束并提交" and (node.name == "tv_ui_cancel" or ocr)
                  and continues and (complete or explicit_end)):
                matches.append(node)
        return matches[0] if len(matches) == 1 else None

    def finish(self):
        self._check_cancel()
        top = self.reader.top_activity(timeout=3.0)
        if not SPORTS_WORLD.is_run_activity(top):
            raise RuntimeError("当前不是运动世界跑步页，无法自动结束记录")
        initial = self.reader.recording_status(timeout=3.0)
        if initial != "running":
            raise RuntimeError("自动结束需从正在记录的状态进入；已有暂停时长未知，请手动结束")
        # Read metrics while still active. Once paused, the school's 30-second
        # limit leaves no room for OCR retries or UIAutomator idle waits.
        state = self.reader.read_state()
        if state is None or state.paused:
            raise RuntimeError("未确认运动世界有效跑步状态，无法自动结束；请展开数据面板")
        control = self._native_control("run_pause", timeout=3.0)
        if control is None:
            raise RuntimeError("未识别到可见的运动世界原生暂停控件")
        pause_deadline = time.monotonic() + self.PAUSE_PHASE_TIMEOUT_S
        self._act(control, top, deadline=pause_deadline)
        self._wait_paused_native(pause_deadline)
        remaining = pause_deadline - time.monotonic() - self.HOLD_REQUIRED_S
        control = self._native_control("run_finish", timeout=min(1.0, remaining))
        if control is None:
            raise RuntimeError("未识别到可见的运动世界原生结束控件，或暂停时间预算已不足")
        self._act(control, top, hold=True, deadline=pause_deadline)
        saved_during_confirmation = self._wait_recording_exit(pause_deadline)
        if saved_during_confirmation:
            self.log("运动世界界面已明确确认成绩上传或记录保存")
            return True
        # Only after leaving the recording page may stable UI/OCR confirmation
        # use its normal timeout. An Activity transition alone is not success.
        end = time.monotonic() + self.ACTION_TIMEOUT_S
        clicked = set()
        while True:
            self._check_cancel()
            top = self.reader.top_activity(timeout=2.0)
            if SPORTS_WORLD.is_run_activity(top) or _is_end_run(top):
                raise RuntimeError("提交核对期间重新进入跑步记录页面，无法确认结束；未重复结束或提交，请手动核对。")
            if not (SPORTS_WORLD.is_home_activity(top) or _is_result(top)):
                raise RuntimeError("记录退出后进入未支持页面，请手动核对提交结果。")
            nodes = self.reader.ui_nodes()
            evidence = nodes or self.reader.ocr_nodes()
            latest_top = self.reader.top_activity(timeout=2.0)
            if SPORTS_WORLD.is_run_activity(latest_top) or _is_end_run(latest_top):
                raise RuntimeError("提交核对期间重新进入跑步记录页面，无法确认结束；未重复结束或提交，请手动核对。")
            if _component(latest_top) != _component(top):
                continue
            if self._invalid(evidence):
                raise RuntimeError("运动世界提示本次记录未达标或无法保存，请在模拟器中处理")
            if self._success(evidence):
                self.log("运动世界界面已明确确认成绩上传或记录保存")
                return True
            control = self._finish_confirmation(top, evidence)
            if control is not None:
                key = (_component(top), control.resource_id, control.text)
                if key not in clicked:
                    self._act(control, top)
                    clicked.add(key)
            if time.monotonic() >= end:
                raise FinishPendingError("已确认离开跑步记录页，但尚未确认提交或保存成功；记录已结束，提交待核对，请在 App 查看本条记录。")
            time.sleep(0.4)
