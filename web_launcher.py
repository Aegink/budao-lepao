"""Start one local console, reusing or gracefully updating a verified instance."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request
import webbrowser

import web_console as console


class LauncherError(RuntimeError):
    pass


class ConsoleHTTPError(LauncherError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


class ConsoleClient:
    def __init__(self, url):
        self.url = url
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, path, *, data=None, token=None):
        headers = {}
        payload = None
        if data is not None:
            headers = {"Content-Type": "application/json", "Origin": self.url,
                       "X-Console-Token": token or ""}
            payload = json.dumps(data).encode("utf-8")
        request = urllib.request.Request(self.url + path, data=payload, headers=headers)
        try:
            with self.opener.open(request, timeout=2.0) as response:
                body = response.read(16 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise ConsoleHTTPError(exc.code, "本地控制台拒绝请求（HTTP %s）" % exc.code) from None
        except urllib.error.URLError as exc:
            raise ConnectionError(str(exc.reason)) from None
        if len(body) > 16 * 1024 * 1024:
            raise LauncherError("本地控制台响应过大，无法确认服务身份")
        try:
            result = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise LauncherError("该端口未返回可识别的控制台数据") from None
        if not isinstance(result, dict):
            raise LauncherError("该端口未返回可识别的控制台数据")
        return result


def _project_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _identity_matches(first, second):
    return all(first.get(key) == second.get(key)
               for key in ("api_version", "build_id", "project_path", "pid"))


def _verify_service(health, project_dir):
    if health.get("app") != console.CONSOLE_ID:
        raise LauncherError("端口已被其他程序占用；未关闭任何程序，请使用 --port 8766 选择其他端口")
    if (not isinstance(health.get("project_path"), str)
            or not isinstance(health.get("build_id"), str)
            or type(health.get("pid")) is not int
            or type(health.get("api_version")) is not int):
        raise LauncherError("端口上仍有无法自动识别的旧版控制台。请关闭该项目原来的命令窗口后再启动；"
                            "关闭网页不会停止后台。本次没有启动重复服务。")
    if _project_key(health["project_path"]) != _project_key(project_dir):
        raise LauncherError("端口被另一份项目的控制台占用，未关闭它；请使用 --port 8766 选择其他端口")


def prepare_launch(client, project_dir, *, build_id=None, clock=time.monotonic,
                   sleep=time.sleep):
    """Return 'start' or 'reuse'; never terminate a process by PID or name."""
    expected = build_id or console.source_build_id(project_dir)
    try:
        health = client.request("/health")
    except (ConnectionError, OSError):
        return "start"
    _verify_service(health, project_dir)
    if health["api_version"] == console.API_VERSION and health["build_id"] == expected:
        return "reuse"

    session = client.request("/api/bootstrap")
    if not _identity_matches(health, session):
        raise LauncherError("同一端口返回了不同的后台身份；未关闭任何程序，请先关闭项目的旧命令窗口")
    status = session.get("status")
    job = status.get("job") if isinstance(status, dict) else None
    job_status = job.get("status") if isinstance(job, dict) else None
    if job_status in ("starting", "running", "stopping"):
        raise LauncherError("旧版控制台仍有任务运行，已保留该任务；请等待任务完成或先停止任务，再重新启动控制台")
    if job_status not in ("idle", "completed", "failed", "stopped"):
        raise LauncherError("无法确认旧控制台是否空闲，未关闭该服务；请检查原命令窗口")
    token = session.get("token")
    if not isinstance(token, str) or not token:
        raise LauncherError("无法确认旧控制台会话，未关闭该服务")
    try:
        client.request("/api/shutdown", data={}, token=token)
    except ConsoleHTTPError as exc:
        if exc.status == 409:
            raise LauncherError("控制台刚开始了新任务，已保留该任务；请稍后重新启动") from None
        if exc.status != 503:
            raise
        # A concurrent launcher may already be shutting down this idle server.

    deadline = clock() + 8.0
    for _ in range(80):
        try:
            current = client.request("/health")
        except (ConnectionError, OSError):
            return "start"
        _verify_service(current, project_dir)
        if current["pid"] != health["pid"]:
            if current["api_version"] == console.API_VERSION and current["build_id"] == expected:
                return "reuse"
            raise LauncherError("端口已被另一份后台接管，未继续重启；请检查原命令窗口")
        if clock() >= deadline:
            break
        sleep(0.1)
    raise LauncherError("旧控制台尚未退出，未启动重复服务；请稍后重试")


def main(argv=None):
    parser = argparse.ArgumentParser(description="启动或复用当前项目的本地 Web 控制台")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须为 1～65535")
    url = "http://%s:%s" % (args.host, args.port)
    client = ConsoleClient(url)
    try:
        expected = console.source_build_id(console.PROJECT_DIR)
        decision = prepare_launch(client, console.PROJECT_DIR, build_id=expected)
        if decision == "start":
            try:
                server = console.create_server(host=args.host, port=args.port)
            except OSError:
                # Two double-clicks may both see an unused port. Exclusive bind
                # lets only one win; the other must reuse the winner.
                for _ in range(20):
                    if prepare_launch(client, console.PROJECT_DIR, build_id=expected) == "reuse":
                        decision = "reuse"
                        break
                    time.sleep(0.1)
                else:
                    raise LauncherError("端口已占用，未启动重复服务；请检查原命令窗口或选择其他端口")
            else:
                return console.serve_server(server, open_browser=args.open_browser)
        print("已复用当前版本的本地控制台：" + url, flush=True)
        if args.open_browser:
            webbrowser.open(url)
        return 0
    except (LauncherError, ConnectionError, OSError) as exc:
        print("[启动失败] " + str(exc), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
