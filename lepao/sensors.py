"""步数 / 运动状态模拟（对抗 cheatMonitoringPlan1/4/5/6）。

逆向结论（com.lptiyu.tanke）：
  z9.a.onSensorChanged  监听 TYPE_ACCELEROMETER，取幅值 sqrt(x^2+y^2+z^2)
  z9.a.b(幅值)          相邻采样"先升后降"且 (连续下降>=2 或 峰值>=18) 视为一个峰
                        再要求 距上一步 >=250ms 且 (峰-谷) >= 动态阈值(1.3~4.3) -> 记 1 步
  RunHelper.f43775o1    180 个幅值样本的平均绝对偏差 MAD -> 运动状态
                        >5 跑步 / (2,5] 走路 / <1.5 静止 / [1.5,2] 异常
  cheatMonitoringPlan1  状态均值==3 累计作弊
  cheatMonitoringPlan4/5/6  新增步数 <= step_num 累计作弊

MuMu 默认加速度计恒为 9.81 -> 0 步 + 静止 -> 必被抓。
实测可行的注入方式只有"摇一摇"，它会让加速度计产生
9.8 -> 31 -> 48 -> 21 -> 38 -> 11 的完整波形（约 500ms），正好判为 1 步。

历史测试曾观察到 shake 动画和请求排队；该结果不作为当前设备固定上限。
程序允许45～200次/分的请求，实际接受频率以设备实测为准。
调度使用单调时钟且不追帧，实际发出请求的间隔至少0.30秒；
这不保证设备接受每个请求，也不把成功发送请求数当作 App 实测步数。
"""
import random
import threading
import time

# 程序请求频率上限；设备接受能力由独立实测确认。
MIN_SHAKE_INTERVAL_S = 0.30
MAX_CADENCE = 200
MIN_CADENCE = 45
MAX_REQUESTED_CADENCE = 200


def validate_cadence_request(cadence):
    """None selects automatic; a custom target is distinct from output limits."""
    if cadence is not None and (type(cadence) is not int or not MIN_CADENCE <= cadence <= MAX_REQUESTED_CADENCE):
        raise ValueError("自定义步频必须为 45～200 的整数，或留空使用自动步频")
    return cadence


def cadence_capability():
    return {"channel": "mumu-shake", "custom_min_spm": MIN_CADENCE,
            "custom_max_spm": MAX_REQUESTED_CADENCE, "output_cap_spm": MAX_CADENCE,
            "min_interval_s": MIN_SHAKE_INTERVAL_S,
            "cap_reason": "程序请求上限200，实际接受频率以设备实测为准"}


def cadence_metadata(cadence, speed_kmh):
    requested = validate_cadence_request(cadence)
    target = cadence_for_speed(speed_kmh) if requested is None else requested
    effective = max(MIN_CADENCE, min(MAX_CADENCE, target))
    return {"mode": "automatic" if requested is None else "custom", "requested_spm": target,
            "effective_spm": effective, "limited": target != effective}


def cadence_for_speed(speed_kmh):
    """由配速推请求目标，并夹到程序请求范围内。"""
    c = 128.0 + speed_kmh * 5.0
    return int(max(MIN_CADENCE, min(MAX_CADENCE, c)))


class StepFeeder(threading.Thread):
    """按有间隔的频率发送 shake；steps 不是 App 实测步数。"""

    _instances = 0
    _guard = threading.Lock()

    def __init__(self, gateway, cadence=80, logger=print, start_delay=0.0):
        super().__init__(daemon=True)
        self.gateway = gateway
        self.requested_cadence = int(cadence)
        self.cadence = max(MIN_CADENCE, min(MAX_CADENCE, self.requested_cadence))
        self.log = logger
        self.start_delay = start_delay
        self._stop = threading.Event()
        self._paused = threading.Event()
        self.steps = 0
        self.failures = 0
        with StepFeeder._guard:
            StepFeeder._instances += 1
            if StepFeeder._instances > 1:
                self.log("警告：检测到多个步数发生器实例，已限流（不要同时开两个本程序）")

    def stop(self):
        self._stop.set()

    def pause(self):
        """临时暂停脉冲（例如用户要看模拟器画面时）。"""
        self._paused.set()

    def resume(self):
        self._paused.clear()

    @property
    def paused(self):
        return self._paused.is_set()

    def set_cadence(self, cadence):
        self.requested_cadence = int(cadence)
        self.cadence = max(MIN_CADENCE, min(MAX_CADENCE, self.requested_cadence))

    @property
    def interval(self):
        return max(MIN_SHAKE_INTERVAL_S, 60.0 / max(1, self.cadence))

    def run(self):
        if self.start_delay > 0:
            if self._stop.wait(self.start_delay):
                return
        while not self._stop.is_set():
            if self._paused.is_set():
                self._stop.wait(0.1)
                continue
            dispatched_at = time.monotonic()
            try:
                self.gateway.shake()
                self.steps += 1
            except Exception as exc:  # noqa: BLE001
                self.failures += 1
                if self.failures <= 3 or self.failures % 20 == 0:
                    self.log("步数脉冲失败 #%d: %s" % (self.failures, exc))
            iv = max(MIN_SHAKE_INTERVAL_S, self.interval * (1.0 + random.uniform(-0.02, 0.02)))
            # Anchor each delay to the actual dispatch, never to an old ideal
            # schedule. Host stalls must not create catch-up bursts in MuMu.
            self._stop.wait(max(0.0, dispatched_at + iv - time.monotonic()))
