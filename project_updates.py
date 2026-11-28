"""Read-only, anonymous release checks for this project's fixed public fork.

Importing or read() never connects. Only check() performs a bounded request;
downloads are links for the user, never fetched, installed or executed here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import total_ordering
from html.parser import HTMLParser
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from project_info import VERSION

FORK = "xiyuchengxu/budao-lepao"
API_URL = "https://api.github.com/repos/" + FORK + "/releases?per_page=100"
REQUEST_TIMEOUT_S = 4.0
CHECK_BUDGET_S = 4.0
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_NOTES_CHARS = 4000
CACHE_SECONDS = 60.0
_SEMVER = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
                     r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
                     r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\Z")


@total_ordering
@dataclass(frozen=True, eq=False)
class _Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]
    text: str

    def __eq__(self, other):
        if not isinstance(other, _Version):
            return NotImplemented
        return (self.major, self.minor, self.patch, self.prerelease) == (
            other.major, other.minor, other.patch, other.prerelease)

    def __lt__(self, other):
        if not isinstance(other, _Version):
            return NotImplemented
        core, other_core = (self.major, self.minor, self.patch), (other.major, other.minor, other.patch)
        if core != other_core:
            return core < other_core
        if not self.prerelease or not other.prerelease:
            return bool(self.prerelease) and not other.prerelease
        for left, right in zip(self.prerelease, other.prerelease):
            if left == right:
                continue
            if left.isdigit() and right.isdigit():
                return int(left) < int(right)
            if left.isdigit() != right.isdigit():
                return left.isdigit()
            return left < right
        return len(self.prerelease) < len(other.prerelease)


def _version(value):
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("Invalid semantic version")
    match = _SEMVER.fullmatch(value)
    if not match:
        raise ValueError("Invalid semantic version")
    prerelease = tuple(match.group(4).split(".")) if match.group(4) else ()
    if any(piece.isdigit() and len(piece) > 1 and piece.startswith("0") for piece in prerelease):
        raise ValueError("Numeric prerelease identifiers cannot have leading zeros")
    return _Version(*(int(match.group(index)) for index in (1, 2, 3)), prerelease,
                    value[1:] if value.startswith("v") else value)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are disabled", headers, fp)


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif tag in {"p", "br", "div", "li", "h1", "h2", "h3"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain_notes(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Release notes are not text")
    parser = _PlainText()
    parser.feed(value[:20000])
    text = "".join(parser.parts)
    text = re.sub(r"!?\[([^\]\n]{0,500})\]\([^\)\n]{0,1000}\)", r"\1", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = "".join(ch for ch in text if ch not in "<>" and
                   (ch in "\n\t" or unicodedata.category(ch) not in {"Cc", "Cf"}))
    text = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text).strip()
    return text if len(text) <= MAX_NOTES_CHARS else text[:MAX_NOTES_CHARS - 1] + "…"


def _github_url(value, expected_path):
    if not isinstance(value, str) or len(value) > 2000 or any(ord(ch) < 33 for ch in value):
        raise ValueError("Invalid release URL")
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query or parsed.fragment
            or "\\" in value or urllib.parse.unquote(parsed.path, errors="strict") != expected_path):
        raise ValueError("Release URL does not belong to the fixed fork/tag")
    return "https://github.com" + urllib.parse.quote(expected_path, safe="/-._~")


def _asset(asset, tag):
    if not isinstance(asset, dict):
        raise ValueError("Malformed release asset")
    name = asset.get("name")
    if (asset.get("state") != "uploaded" or not isinstance(name, str) or not 1 <= len(name) <= 200
            or name in {".", ".."} or any(ch in name for ch in "/\\")
            or any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in name)):
        return None
    size = asset.get("size")
    if type(size) is not int or size <= 0:
        return None
    try:
        url = _github_url(asset.get("browser_download_url"), "/" + FORK + "/releases/download/" + tag + "/" + name)
    except (ValueError, UnicodeError):
        return None
    digest = asset.get("digest")
    sha256 = digest[7:].lower() if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) else None
    return {"name": name, "url": url, "size": size, "sha256": sha256}


@dataclass
class _Flight:
    done: threading.Event
    result: dict | None = None


class ProjectUpdates:
    def __init__(self, current_version=VERSION, *, opener=None, clock=time.monotonic,
                 now=None, cache_seconds=CACHE_SECONDS):
        self._current = _version(current_version)
        if not isinstance(cache_seconds, (int, float)) or not 1 <= cache_seconds <= 3600:
            raise ValueError("Invalid update cache lifetime")
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self._clock, self._now = clock, now or (lambda: datetime.now(timezone.utc))
        self._cache_seconds = cache_seconds
        self._lock = threading.Lock()
        self._cached_at = None
        self._snapshot = self._state("current", checked=False)
        self._flight = None
        self._worker = None

    def _state(self, status, *, checked=True, notes="", **fields):
        return {"status": status, "current_version": self._current.text,
                "latest_version": None, "checked_at": self._now().astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if checked else None,
                "release_url": None, "download_url": None, "download_name": None,
                "download_size": None, "download_sha256": None, "checksums_url": None,
                "notes": notes, **fields}

    def read(self):
        """Return an isolated snapshot. This method never creates network work."""
        with self._lock:
            return dict(self._snapshot)

    def _fetch(self):
        request = urllib.request.Request(API_URL, method="GET", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "budao-lepao-release-check",
            "X-GitHub-Api-Version": "2026-03-10"})
        with self._opener.open(request, timeout=REQUEST_TIMEOUT_S) as response:
            if response.getcode() != 200 or response.geturl() != API_URL:
                raise ValueError("Unexpected GitHub response or redirect")
            declared = response.headers.get("Content-Length")
            if declared is not None and (not declared.isdigit() or int(declared) > MAX_RESPONSE_BYTES):
                raise ValueError("GitHub release response exceeds limit")
            content = response.read(MAX_RESPONSE_BYTES + 1)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ValueError("GitHub release response exceeds limit")
        payload = json.loads(content.decode("utf-8"))
        if not isinstance(payload, list) or len(payload) > 100:
            raise ValueError("Malformed GitHub releases list")
        candidates = []
        for release in payload:
            if (not isinstance(release, dict) or type(release.get("draft")) is not bool
                    or type(release.get("prerelease")) is not bool or not isinstance(release.get("tag_name"), str)):
                raise ValueError("Malformed GitHub release")
            if release["draft"]:
                continue
            try:
                version = _version(release["tag_name"])
            except ValueError:
                continue  # GitHub also supports non-semver tags such as nightly.
            if not self._current.prerelease and (release["prerelease"] or version.prerelease):
                continue
            release_url = _github_url(release.get("html_url"), "/" + FORK + "/releases/tag/" + release["tag_name"])
            notes = _plain_notes(release.get("body"))
            assets = release.get("assets")
            if not isinstance(assets, list) or len(assets) > 1000:
                raise ValueError("Malformed GitHub release assets")
            validated = [item for asset in assets if (item := _asset(asset, release["tag_name"])) is not None]
            zips = sorted((item for item in validated if item["name"].lower().endswith(".zip")), key=lambda item: item["name"].casefold())
            checksums = sorted((item for item in validated if item["name"].lower() in
                                {"sha256sums", "sha256sums.txt", "checksums.sha256", "sha256sum.txt"}), key=lambda item: item["name"])
            candidates.append((version, release_url, notes, zips[0] if zips else None, checksums[0] if checksums else None))
        if not candidates:
            return self._state("no_release", notes="暂未找到适用于当前版本通道的发布")
        version, release_url, notes, asset, checksums = max(candidates, key=lambda candidate: candidate[0])
        return self._state("update_available" if version > self._current else "up_to_date",
                           latest_version=version.text, release_url=release_url, notes=notes,
                           download_url=asset["url"] if asset else None,
                           download_name=asset["name"] if asset else None,
                           download_size=asset["size"] if asset else None,
                           download_sha256=asset["sha256"] if asset else None,
                           checksums_url=checksums["url"] if checksums else None)

    def _work(self, flight):
        try:
            try:
                result = self._fetch()
            except urllib.error.HTTPError as error:
                result = self._state("unavailable", notes="GitHub 更新检查暂不可用（HTTP %d）" % error.code)
            except Exception:
                result = self._state("unavailable", notes="GitHub 更新检查暂不可用，请稍后重试或查看发布页")
            with self._lock:
                if self._flight is flight:
                    self._snapshot = result
                    self._cached_at = self._clock()
                    self._flight = None
                    flight.result = result
                if self._worker is threading.current_thread():
                    self._worker = None
                flight.done.set()
        finally:
            # The lock is never held during an HTTP operation, including errors.
            with self._lock:
                if self._worker is threading.current_thread():
                    self._worker = None

    def check(self):
        """Explicit check with a 4-second caller budget and merged concurrent work."""
        with self._lock:
            if self._cached_at is not None and self._clock() - self._cached_at < self._cache_seconds:
                return dict(self._snapshot)
            flight = self._flight
            if flight is None:
                if self._worker is not None and self._worker.is_alive():
                    # A misbehaving socket/opener cannot accumulate abandoned threads.
                    self._snapshot = self._state("unavailable", notes="上次 GitHub 请求仍未结束，请稍后重试")
                    self._cached_at = self._clock()
                    return dict(self._snapshot)
                flight = _Flight(threading.Event())
                self._flight = flight
                self._worker = threading.Thread(target=self._work, args=(flight,), name="release-check", daemon=True)
                try:
                    self._worker.start()
                except Exception:
                    self._worker, self._flight = None, None
                    self._snapshot = self._state("unavailable", notes="暂时无法启动 GitHub 更新检查，请稍后重试")
                    self._cached_at = self._clock()
                    flight.result = self._snapshot
                    flight.done.set()
        if not flight.done.wait(CHECK_BUDGET_S):
            with self._lock:
                if self._flight is flight:
                    result = self._state("unavailable", notes="GitHub 更新检查超时，请稍后重试")
                    self._snapshot, self._cached_at = result, self._clock()
                    self._flight = None
                    flight.result = result
                    flight.done.set()
        with self._lock:
            return dict(flight.result if flight.result is not None else self._snapshot)


_DEFAULT = ProjectUpdates()


def get_update_status():
    return _DEFAULT.read()


def check_for_updates():
    return _DEFAULT.check()
