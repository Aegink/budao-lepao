"""MuMu 模拟器控制层。

已探明的三条通道（全部无需鼠标、无需前台窗口）：

1) 虚拟定位
   POST http://127.0.0.1:<gateway_port>/player/window
   {"id": uuid, "action": "location", "params": {"address":"", "latitude":.., "longitude":..}}
   注意：MuMu 按 BD-09 解释该坐标，内部做 BD09->GCJ02->WGS84。本层接收 WGS-84，发送前预补偿。

2) 摇一摇（= 加速度计脉冲 = App 记 1 步）
   POST .../player/window {"id": uuid, "action": "tool_click", "params": {"type": "shake"}}
   一次 shake 让加速度计产生 9.81 -> ~40 -> ~30 -> 9.81 的完整峰谷，
   步道乐跑 z9.a 的峰值检测正好判为 1 步，同时把"运动状态"从静止拉到跑步。

3) 回退通道  MuMuManager.exe control -v <idx> tool location --longitude <> --latitude <>
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .geo import wgs84_to_bd09

APP_NAME = "MuMuPlayer"
DEFAULT_GATEWAY_PORT = 24576
MANAGER_REL = os.path.join("nx_main", "MuMuManager.exe")


def _candidate_roots():
    roots = []
    env = os.environ.get("MUMU_HOME")
    if env:
        roots.append(env)
    if sys.platform == "win32":
        try:
            import winreg
            for hive, key in (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Netease\MuMuPlayer"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Netease\MuMuPlayer"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Netease\MuMuPlayer"),
            ):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        val, _ = winreg.QueryValueEx(k, "InstallDir")
                        if val:
                            roots.append(val)
                except OSError:
                    pass
        except Exception:
            pass
        for drive in ("C:", "D:", "E:", "F:"):
            for sub in (r"\Program Files\NetEase\MuMu", r"\Program Files\MuMuPlayer-12.0",
                        r"\Program Files (x86)\Netease\MuMuPlayer-12.0", r"\MuMuPlayer-12.0",
                        r"\Netease\MuMu"):
                roots.append(drive + sub)
    roots.append(r"C:\Program Files\NetEase\MuMu")
    seen, out = set(), []
    for r in roots:
        if r and r not in seen and os.path.isdir(r):
            seen.add(r)
            out.append(r)
    return out


def _find_first(*patterns):
    for root in _candidate_roots():
        for pat in patterns:
            p = os.path.join(root, pat)
            if os.path.exists(p):
                return p
    return None


def discover_mumu():
    """自动定位 MuMu 安装、adb、MuMuManager、网关端口。"""
    selected_index = int(os.environ.get("MUMU_VM_INDEX", "0"))
    info = {"root": None, "manager": None, "adb": None, "gateway_port": None, "vm_index": selected_index, "vms": []}

    manager = _find_first(MANAGER_REL)
    if not manager:
        for root in _candidate_roots():
            for dp, _dn, fn in os.walk(root):
                if "MuMuManager.exe" in fn:
                    manager = os.path.join(dp, "MuMuManager.exe")
                    break
            if manager:
                break
    info["manager"] = manager
    if manager:
        info["root"] = os.path.dirname(os.path.dirname(manager))

    adb = find_adb(_candidate_roots())
    if adb:
        info["adb"] = adb

    for root in _candidate_roots():
        vms = os.path.join(root, "vms")
        if os.path.isdir(vms):
            for name in sorted(os.listdir(vms)):
                if not name.endswith("-%d" % selected_index):
                    continue
                cfg = os.path.join(vms, name, "configs", "vm_config.json")
                if os.path.exists(cfg):
                    info["vms"].append(cfg)

    for cfg in info["vms"]:
        try:
            with open(cfg, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            port = data.get("vm", {}).get("nat", {}).get("port_forward", {}).get("gateway", {}).get("host_port")
            if port:
                info["gateway_port"] = int(port)
                break
        except Exception:
            continue
    if info["gateway_port"] is None:
        info["gateway_port"] = DEFAULT_GATEWAY_PORT

    if manager:
        try:
            out = subprocess.run([manager, "info", "-v", "all"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=20)
            data = json.loads(out.stdout)
            items = data if isinstance(data, list) else ([data] if "index" in data else data.values())
            for item in items:
                if str(item.get("index")) == str(selected_index):
                    info["vm_index"] = int(item.get("index", 0))
                    break
        except Exception:
            pass
    return info


def find_adb(roots):
    """MuMu's device directory is versioned; do not enumerate Android releases."""
    for root in roots:
        root = Path(root)
        candidates = [root / "nx_main/adb.exe", root / "adb.exe"]
        candidates.extend(sorted(root.glob("nx_device/*/shell/adb.exe"), reverse=True))
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


class MuMuGateway:
    """网关直连客户端。"""

    def __init__(self, gateway_port=None, manager_path=None, adb_path=None,
                 vm_index=None, timeout=3.0, address=""):
        self.timeout = timeout
        self.address = address
        self._disc = None
        if gateway_port is None or manager_path is None or adb_path is None or vm_index is None:
            self._disc = discover_mumu()
        self.gateway_port = gateway_port or (self._disc or {}).get("gateway_port") or DEFAULT_GATEWAY_PORT
        self.manager_path = manager_path or (self._disc or {}).get("manager")
        self.adb_path = adb_path or (self._disc or {}).get("adb")
        self.vm_index = vm_index if vm_index is not None else (self._disc or {}).get("vm_index", 0)
        self.last_transport = None
        # The emulator gateway is local; system HTTP proxies must not intercept it.
        self._local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ---------- low level ----------
    def post(self, action, params):
        payload = {"id": str(uuid.uuid4()), "action": action, "params": params}
        data = json.dumps(payload).encode("utf-8")
        url = "http://127.0.0.1:%d/player/window" % int(self.gateway_port)
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with self._local_http.open(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        try:
            obj = json.loads(body)
            if obj.get("errcode") not in (0, None):
                raise RuntimeError("MuMu 返回错误: %s" % body)
        except ValueError:
            pass
        return body

    def manager(self, *args, timeout=20.0):
        if not self.manager_path or not os.path.exists(self.manager_path):
            raise RuntimeError("未找到 MuMuManager.exe，请确认已安装 MuMu 模拟器")
        out = subprocess.run([self.manager_path, *args], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout)
        text = (out.stdout or "") + (out.stderr or "")
        if out.returncode != 0:
            raise RuntimeError("MuMuManager 失败: %s" % text.strip())
        return text

    # ---------- high level ----------
    def set_location_bd(self, lat_bd, lon_bd):
        """直接下发 BD-09 坐标。"""
        try:
            self.post("location", {"address": self.address, "latitude": lat_bd, "longitude": lon_bd})
            self.last_transport = "http"
            return True
        except Exception:
            self.manager("control", "-v", str(self.vm_index), "tool", "location",
                         "--longitude", "%.7f" % lon_bd, "--latitude", "%.7f" % lat_bd)
            self.last_transport = "cli"
            return True

    def shake(self):
        """触发一次摇一摇，产生一个加速度计峰谷。"""
        try:
            self.post("tool_click", {"type": "shake"})
            self.last_transport = "http"
            return True
        except Exception:
            self.manager("control", "-v", str(self.vm_index), "tool", "func", "--name", "shake")
            self.last_transport = "cli"
            return True

    def main_window_handle(self):
        """取 MuMu 窗口句柄（用于置顶/取消置顶等宿主侧操作）。"""
        try:
            out = self.manager("info", "-v", str(self.vm_index))
            data = json.loads(out)
            item = data[0] if isinstance(data, list) else data
            h = item.get("main_wnd")
            return int(str(h), 16) if h else None
        except Exception:
            return None

    def set_not_topmost(self):
        """把 MuMu 窗口取消置顶，避免挡住桌面。"""
        if sys.platform != "win32":
            return False
        hwnd = self.main_window_handle()
        if not hwnd:
            return False
        try:
            import ctypes
            HWND_NOTOPMOST = -2
            SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
            ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(HWND_NOTOPMOST),
                                              0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
            return True
        except Exception:
            return False

    # ---------- 窗口"后台化"：移到屏幕外 ----------
    _saved_rect = None

    def _win(self):
        try:
            import ctypes
            return ctypes.windll.user32
        except Exception:
            return None

    def park_window(self):
        """把 MuMu 窗口挪到屏幕外。

        为什么不用 hide_window：shake 会把隐藏的窗口重新显示并置顶。
        窗口移到屏幕外后，shake 依然能产生加速度计波形，但用户完全看不到，
        也不挡桌面、不抢焦点。
        """
        if sys.platform != "win32":
            return False
        u32 = self._win()
        hwnd = self.main_window_handle()
        if not u32 or not hwnd:
            return False
        try:
            import ctypes

            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            rc = RECT()
            u32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc))
            # 已经不在屏幕内时不要覆盖已保存的位置，否则"显示"会失效
            if rc.left > -30000 and rc.top > -30000:
                self._saved_rect = (rc.left, rc.top)
            SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
            u32.SetWindowPos(ctypes.c_void_p(hwnd), None, -32000, -32000, 0, 0,
                             SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            return True
        except Exception:
            return False

    def unpark_window(self):
        """把 MuMu 窗口挪回原位。"""
        if sys.platform != "win32":
            return False
        u32 = self._win()
        hwnd = self.main_window_handle()
        if not u32 or not hwnd:
            return False
        try:
            import ctypes
            SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
            x, y = self._saved_rect or (120, 120)
            if x <= -30000 or y <= -30000:
                x, y = 120, 120
            u32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, 0, 0,
                             SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            self._saved_rect = None
            return True
        except Exception:
            return False

    def hide_window(self):
        """把模拟器窗口藏到后台：不影响 guest 运行，也不占用桌面/键鼠。"""
        ok = False
        try:
            self.manager("control", "-v", str(self.vm_index), "hide_window")
            ok = True
        except Exception:
            ok = False
        try:
            self.set_not_topmost()
        except Exception:
            pass
        return ok

    def show_window(self):
        try:
            self.manager("control", "-v", str(self.vm_index), "show_window")
            return True
        except Exception:
            return False

    def _resolve_adb_serial(self):
        data = json.loads(self.manager("info", "-v", str(self.vm_index)))
        if isinstance(data, list):
            data = next(i for i in data if str(i.get("index")) == str(self.vm_index))
        elif "index" not in data:
            data = data.get(str(self.vm_index), {})
        if not data.get("adb_port"):
            raise RuntimeError("所选模拟器尚未启动或未提供 ADB 端口，请启动该实例")
        self._adb_serial = "%s:%s" % (data.get("adb_host_ip", "127.0.0.1"), data["adb_port"])

    def _adb(self, *args):
        return subprocess.run([self.adb_path, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=15,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def adb_shell(self, *args):
        """Resolve/reconnect only the selected instance; never restart the ADB server."""
        if not self.adb_path or not os.path.exists(self.adb_path):
            raise RuntimeError("未找到 adb")
        if not getattr(self, "_adb_serial", None):
            self._resolve_adb_serial()
        try:
            out = self._adb("-s", self._adb_serial, "shell", *args)
        except subprocess.TimeoutExpired:
            # A stale socket after reboot can hang despite adb listing 'device'.
            # Retry reads only; never repeat an action with an unknown outcome.
            if not args or args[0] not in ("getprop", "dumpsys", "cat", "uiautomator"):
                raise
            self._resolve_adb_serial()
            self._adb("disconnect", self._adb_serial)
            self._adb("connect", self._adb_serial)
            out = self._adb("-s", self._adb_serial, "shell", *args)
        error = (out.stderr or out.stdout).strip()
        if out.returncode and re.search(r"device .*not found|device offline|device not found|closed|cannot connect", error, re.I):
            self._resolve_adb_serial()
            # 'connect' alone may say 'already connected' for an offline socket
            # left by the previous boot. Replace only this instance's transport.
            self._adb("disconnect", self._adb_serial)
            self._adb("connect", self._adb_serial)
            out = self._adb("-s", self._adb_serial, "shell", *args)
        if out.returncode:
            # Some Android 15 images crash uiautomator's shutdown thread *after*
            # it successfully writes XML. Accept only this exact dump completion;
            # the caller still reads/parses that XML. Other failures remain errors.
            if (len(args) >= 3 and args[:2] == ("uiautomator", "dump") and
                    ("UI hierchary dumped to: " + args[-1]) in out.stdout):
                return out.stdout.strip()
            raise RuntimeError("模拟器 ADB 连接失败：%s" % (out.stderr or out.stdout).strip())
        return out.stdout.strip()

    def location_enabled(self):
        try:
            answer = self.adb_shell("cmd", "location", "is-location-enabled").lower()
        except RuntimeError:
            answer = ""
        if answer in ("true", "false"):
            return answer == "true"
        # Some system images omit the shell subcommand but retain the secure setting.
        answer = self.adb_shell("settings", "get", "secure", "location_mode").strip()
        if answer in ("0", "1", "2", "3"):
            return answer != "0"
        raise RuntimeError("无法读取位置开关状态，请检查所选系统镜像的定位服务")

    def set_location_enabled(self, enabled):
        try:
            self.adb_shell("cmd", "location", "set-location-enabled", str(enabled).lower())
            changed = self.location_enabled() == enabled
        except RuntimeError:
            changed = False
        if not changed:
            self.adb_shell("settings", "put", "secure", "location_mode", "3" if enabled else "0")
        if self.location_enabled() != enabled:
            raise RuntimeError("GPS 开关未成功切换，请检查模拟器的位置设置")

    def ensure_gps_enabled(self):
        self.set_location_enabled(True)

    def gps_status(self):
        enabled = self.location_enabled()
        dump = self.adb_shell("dumpsys", "location")
        # Passive provider may retain an old GPS fix after the active GPS
        # provider has moved. Never accept that first matching cache entry.
        provider = re.search(r"(?m)^([ \t]*)gps provider:\s*\n", dump)
        if provider:
            rest = dump[provider.end():]
            end = re.search(r"(?m)^" + re.escape(provider[1]) + r"\S", rest)
            dump = rest[:end.start()] if end else rest
        elif re.search(r"(?m)^\s*\w+ provider:", dump):
            dump = ""
        fix = re.search(r"last\s*location\s*[:=]\s*Location\[gps\s+(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)[^\n]*", dump, re.I)
        sat = re.search(r"satellites=(\d+)", fix.group(0)) if fix else None
        return {"enabled": enabled,
                "location": (float(fix[1]), float(fix[2])) if fix else None,
                "satellites": int(sat[1]) if sat else None}

    def device_info(self):
        release = self.adb_shell("getprop", "ro.build.version.release")
        sdk = int(self.adb_shell("getprop", "ro.build.version.sdk"))
        abi = self.adb_shell("getprop", "ro.product.cpu.abilist")
        package = self.adb_shell("dumpsys", "package", "com.lptiyu.tanke")
        version = re.search(r"versionName=([^\s]+)", package)
        return {"android": release, "sdk": sdk, "android_12_or_newer": sdk >= 31,
                "abi": abi, "app_version": version[1] if version else None,
                "location_enabled": self.location_enabled()}

    def kick_location(self, delay_s=0.9):
        """关/开位置总开关，强制 GNSS 引擎重取当前虚拟位置。"""
        try:
            self.set_location_enabled(False)
            time.sleep(delay_s)
        finally:
            self.ensure_gps_enabled()
        return True


class MuMuLocationClient(MuMuGateway):
    """兼容层：接收 WGS-84，内部转 BD-09 下发。"""

    def __init__(self, vm_index=None, manager_path=None, gateway_port=None,
                 vm_config_path=None, timeout=3.0, prefer_http=True, address="", adb_path=None):
        super().__init__(gateway_port=gateway_port, manager_path=manager_path,
                         adb_path=adb_path, vm_index=vm_index, timeout=timeout, address=address)
        self.prefer_http = prefer_http
        self.errors = 0
        self.position_correction = (0.0, 0.0)

    def set_wgs84(self, lat, lon):
        lat += self.position_correction[0]
        lon += self.position_correction[1]
        lon_bd, lat_bd = wgs84_to_bd09(lon, lat)
        try:
            return self.set_location_bd(lat_bd, lon_bd)
        except Exception:
            self.errors += 1
            raise
