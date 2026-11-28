"""Calibrate the five map pins on the idle campus screen, before recording."""
from __future__ import annotations

import time

import numpy as np

from app_profiles import SPORTS_WORLD
from lepao.geo import haversine, offset_meters
from sports_world_route import MapSample, calibrate_route


class HomeMapPreparer:
    def __init__(self, client, reader, vision, log=print, sleep=time.sleep, stop_requested=None,
                 clock=time.monotonic):
        self.client, self.reader, self.vision = client, reader, vision
        self.log, self.sleep = log, sleep
        self.stop_requested = stop_requested
        self.clock = clock
        self._restoring = False

    def _check_cancel(self):
        if not self._restoring and self.stop_requested is not None and self.stop_requested():
            raise KeyboardInterrupt("控制台请求取消地图校准")

    def _require_home(self, ready=False):
        self._check_cancel()
        if not SPORTS_WORLD.is_home_activity(self.reader.top_activity()):
            raise RuntimeError("地图校准只允许在未记录的校园跑准备页执行；已取消定位调整")
        # Once the idle page has been verified, activity checks are enough to
        # catch a user starting a recording. Never make GPS restoration depend
        # on UIAutomator becoming idle during a map redraw.
        if not ready:
            return
        nodes = self.reader.ui_nodes()
        by_id = {node.name: node for node in nodes}
        target, go = by_id.get("tvTarget"), by_id.get("img_start_btn")
        if not target or "学校要求" not in target.text or not go:
            raise RuntimeError("请先打开运动世界的校园跑准备页；校准不会点击 GO")
        text = " ".join(node.text for node in nodes)
        if any(word in text for word in ("继续跑步", "正在跑步", "返回跑步", "恢复跑步")):
            raise RuntimeError("已有跑步记录正在进行，不能执行起跑前定位校准")
        if ready and (not go.enabled or any(word in text for word in ("准备中", "权限提醒", "开启位置权限"))):
            raise RuntimeError("校园跑尚未准备完成，请先处理定位和权限提示")

    def _position(self):
        position = self.client.gps_status().get("location")
        if position is None:
            raise RuntimeError("尚未获取模拟器 GPS，请先设置校园内的虚拟定位")
        return tuple(position)

    def _capture(self, label="地图采样", attempts=3):
        for attempt in range(attempts):
            self._require_home()
            before = self._position()
            image = self.reader.shot()
            captured_at = self.clock()
            # Bind the GPS to the screenshot, not to a later moment after the
            # potentially slow visual matcher has finished.
            after = self._position()
            self._require_home()
            if haversine(*before, *after) > 2:
                raise RuntimeError("截图期间定位发生变化，请停止其他定位脚本后重试")
            markers = self.vision.detect(image)
            self._require_home()
            counts = {kind: sum(marker.kind == kind and not marker.passed for marker in markers)
                      for kind in ("mandatory", "ordinary", "location")}
            if (counts == {"mandatory": 1, "ordinary": 4, "location": 1}
                    and len(markers) == 6):
                self._last_capture_at = captured_at
                return MapSample(position=after, markers=markers, screen_size=image.size)
            details = "必经点 %d/1，普通点 %d/4，定位箭头 %d/1" % (
                counts["mandatory"], counts["ordinary"], counts["location"])
            if attempt + 1 < attempts:
                self.log("%s未识别完整：%s；等待地图稳定后重试 %d/%d。" % (
                    label, details, attempt + 1, attempts - 1))
                self.sleep(0.65)
        raise RuntimeError(
            "%s无法校准：%s。请在未起跑的准备页拖动或缩小地图，让 1 个必经点、"
            "4 个普通点和定位箭头同时清晰可见，并在四周留出余量；"
            "如定位箭头被打卡点遮挡，请先在未起跑时调整虚拟起点，再重新校准。"
            "本次未保存新路线。" % (label, details))

    def _wait_for_map(self, label, previous=None, return_samples=None):
        """A new system GPS fix does not mean the App has rendered that fix."""
        from sports_world_route import return_map_error, sample_relative

        began = self.clock()
        previous_relative = sample_relative(previous) if previous is not None else None
        candidate = None
        candidate_relative = None
        stable = 0
        last_reason = "地图尚未稳定"
        # The deadline controls real devices; the count also bounds fake clocks
        # and unexpectedly fast/no-op readers.
        for _ in range(32):
            self._check_cancel()
            sample = self._capture(label)
            relative = sample_relative(sample)
            changed = (previous_relative is None or
                       np.linalg.norm(relative - previous_relative) >= 5.0)
            ready = changed
            if not changed:
                last_reason = "系统 GPS 已到位，App 地图仍未更新到新位置"
            if return_samples is not None:
                try:
                    error = return_map_error([*return_samples, sample])
                except ValueError as exc:
                    raise RuntimeError("地图几何在等待过程中发生变化，已停止校准：%s" % exc) from None
                ready = ready and error <= 8.0
                if error > 8.0:
                    last_reason = "App 地图尚未返回起点，扣除 GPS 误差后仍偏移 %.1f 像素" % error
            if ready:
                if (candidate is not None and
                        np.linalg.norm(relative - candidate_relative) <= 2.0 and
                        haversine(*sample.position, *candidate.position) <= 2.0):
                    stable += 1
                else:
                    stable = 1
                candidate, candidate_relative = sample, relative
                # Observe the initial page for at least one normal location
                # update interval too; two rapidly repeated stale frames alone
                # cannot demonstrate that a just-changed starting GPS is ready.
                baseline_ready = (previous is not None or return_samples is not None or
                                  self._last_capture_at - began >= 5.0)
                if stable >= 2 and baseline_ready:
                    self.log("%s已同步并连续稳定，采样完成（%.1f 秒）。" % (label, self.clock() - began))
                    return sample
                last_reason = "已看到新地图位置，等待连续稳定" if previous is not None else "等待初始地图连续稳定"
            else:
                stable = 0
                candidate = candidate_relative = None
            self.log("%s：%s。" % (label, last_reason))
            if self.clock() - began >= 30.0:
                break
            self.sleep(0.5)
        raise RuntimeError("%s等待 App 地图同步超时：%s；本次未保存新路线。" % (label, last_reason))

    def _move(self, position):
        self._require_home()
        self._check_cancel()
        self.client.set_wgs84(*position)
        for _ in range(8):
            self.sleep(0.35)
            self._require_home()
            if haversine(*self._position(), *position) <= 3:
                return
        raise RuntimeError("模拟器未确认校准定位，已停止校准")

    def prepare(self, output=None, probe_m=20.0):
        if not 5 <= probe_m <= 30:
            raise ValueError("校准探测距离必须为 5～30 米")
        self._require_home(ready=True)
        origin = self._position()
        self.log("校准起点（模拟器 GPS，非历史路线）：%.6f, %.6f" % origin)
        base = self._wait_for_map("起始地图")
        if haversine(*origin, *base.position) > 2:
            raise RuntimeError("初始采样前定位发生变化，本次尚未移动；请停止其他定位程序后重试")
        samples = [base]
        attempted_move = False
        restored = False
        self.log("正在未记录的准备页校准地图：向北和向西各探测 %.0f 米，随后恢复原定位；不会点击 GO。" % probe_m)
        try:
            # West leaves room for the pins already close to the left edge.
            for label, north, east in (("向北探测", probe_m, 0), ("向西探测", 0, -probe_m)):
                attempted_move = True
                self._move(offset_meters(*origin, north, east))
                samples.append(self._wait_for_map(label, previous=samples[-1]))
            self._move(origin)
            restored = True
            samples.append(self._wait_for_map("返回起点的地图", previous=samples[-1], return_samples=samples))
            try:
                route = calibrate_route(samples)
            except ValueError as exc:
                raise RuntimeError("地图校准未通过几何一致性检查，本次未保存新路线；"
                                   "请保持地图缩放和方向稳定，确保全部点位可见后重试。原因：%s" % exc) from None
            if output is not None:
                route.save(output)
                self.log("五点地图校准已保存：%s" % output)
            return route
        finally:
            if attempted_move and not restored:
                # A user starting a record interrupts calibration. Never jump
                # the GPS back through that new recording to restore a setting.
                self._restoring = True
                try:
                    try:
                        self._require_home()
                    except RuntimeError:
                        self.log("页面已离开准备状态，已停止校准；未向正在记录的页面发送恢复定位。")
                    else:
                        self._move(origin)
                        self.log("已恢复校准前的虚拟定位。")
                finally:
                    self._restoring = False
