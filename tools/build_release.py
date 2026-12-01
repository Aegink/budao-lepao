"""Export an audited public source snapshot; never publish or delete files.

Only PUBLIC_FILES can enter a release. Run after sources/docs are frozen:
    python tools/build_release.py --check-only
    python tools/build_release.py

Output is one JSON summary on stdout. Source bytes stay unchanged except BAT
files, which must be ASCII and are normalized to CRLF without a BOM. Staging
and output directories are unique, project-local, and deliberately retained.
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import uuid
import zipfile


PROJECT_DIR = Path(__file__).resolve().parents[1]
MANIFEST_NAME = "RELEASE-MANIFEST.json"
MAX_PUBLIC_FILE_BYTES = 16 * 1024 * 1024

# Deliberately no glob, Git tracked-file query, runtime tree or recursive copy.
# Legacy quickrun/punch scripts, start_assistant (external GUI dependency),
# real-recording shortcut BATs, original assets and local road data are omitted.
PUBLIC_FILES = tuple(sorted((
    ".gitattributes", ".gitignore", ".python-version", ".github/workflows/release.yml", "CHANGELOG.md", "LICENSE", "README.md", "requirements.txt",
    "app_profiles.py", "campus_road_planner.py", "campus_run.py", "campus_run_sim.py", "campus_state.py",
    "project_info.py", "project_updates.py", "screen_state.py", "sports_world.py", "sports_world_follow.py", "sports_world_prepare.py",
    "sports_world_route.py", "sports_world_vision.py", "web_console.py", "web_launcher.py", "web_road_plans.py",
    "web_schedules.py", "web_maps.py",
    "install.bat", "start_webui.bat", "start_sports_world.bat",
    "lepao/__init__.py", "lepao/autolink.py", "lepao/geo.py", "lepao/location_guard.py", "lepao/mumu.py",
    "lepao/routes.py", "lepao/sensor_injection.py", "lepao/sensors.py", "lepao/sim.py",
    "lepao/startup_location.py", "lepao/track.py", "lepao/android_sensor/classes.dex", "lepao/android_sensor/manifest.json",
    "webui/index.html", "webui/style.css", "webui/app.js", "data/README.md", "data/campus-example.geojson",
    "tools/offline_sports_world_check.py", "tools/offline_road_check.py", "tools/analyze_sensor_probe.py",
    "tools/sensor_observer.c", "tools/android_sensor_helper/SensorInjectionHelper.java",
    "tools/build_sensor_helper.ps1", "tools/bootstrap_python.ps1", "tools/build_release.py",
    "tests/test_app_profiles.py", "tests/test_cadence_settings.py", "tests/test_campus_app_selection.py",
    "tests/test_campus_road_planner.py", "tests/test_cli_route_preflight.py", "tests/test_finish_dialog_reader.py",
    "tests/test_finish_pending_outcome.py", "tests/test_manual_console_workflow.py", "tests/test_map_preparation.py",
    "tests/test_offline_road_check.py", "tests/test_panel_cold_start.py", "tests/test_reader_page_exit.py",
    "tests/test_reader_startup_diagnostics.py", "tests/test_road_execution.py", "tests/test_run_countdown_visibility.py",
    "tests/test_sensor_injection.py", "tests/test_sensor_mode_integration.py", "tests/test_sensor_probe_analysis.py",
    "tests/test_sports_world.py", "tests/test_sports_world_checkpoint_control.py",
    "tests/test_sports_world_finish_dialog.py", "tests/test_sports_world_follow.py",
    "tests/test_sports_world_integration.py", "tests/test_sports_world_missing_data.py",
    "tests/test_sports_world_route.py", "tests/test_sports_world_sim.py", "tests/test_sports_world_startup.py",
    "tests/test_sports_world_vision.py", "tests/test_web_console.py", "tests/test_web_launcher.py",
    "tests/test_web_road_api.py", "tests/test_web_road_plans.py", "tests/test_webui_cancellation.py",
    "tests/test_webui_parent_watch.py", "tests/test_webui_telemetry.py", "tests/webui_manual.test.cjs",
    "tests/test_project_updates.py", "tests/test_web_update_api.py",
    "tests/test_build_release.py",
)))

FORBIDDEN_PARTS = frozenset((
    ".git", ".venv", ".python-runtime", ".webui", ".runtime", ".offline-reports", ".release-staging", ".release-work",
    "dist", "assets", "__pycache__", "assistant", "mmkv_dump", "node_modules",
))
FORBIDDEN_EXTENSIONS = frozenset((".apk", ".png", ".jpg", ".jpeg", ".xml", ".db", ".sqlite3", ".har", ".pcap", ".pcapng", ".pem", ".key", ".pfx", ".p12"))
SENSITIVE_RULES = (
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{60,255})\b")),
    ("openai_key", re.compile(r"\bsk-(?:(?:proj|svcacct)-)?[A-Za-z0-9_-]{24,255}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{20,255}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:(?:RSA|EC|DSA|OPENSSH) )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("windows_user_home", re.compile(r"\b[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'<>]+", re.I)),
    ("unix_user_home", re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")),
    ("private_latitude", re.compile(r"(?<![\d.])31\.26\d+(?!\d)")),
    ("private_longitude", re.compile(r"(?<![\d.])120\.55\d+(?!\d)")),
    ("private_record_id", re.compile(r"(?<!\d)" + "1495" + "6110" + r"(?!\d)")),
    ("temporary_apk_path", re.compile(r"(?:\b[A-Za-z]:[\\/]+(?:Download(?:s)?|Temp|Users)[^\r\n\"<>]*\.apk|[\\/](?:AppData[\\/]+Local[\\/]+Temp|sdcard[\\/]+Download)[^\r\n\"<>]*\.apk)", re.I)),
)


class ReleaseError(ValueError):
    def __init__(self, message, *, findings=None):
        super().__init__(message)
        self.findings = findings or []


def safe_relative_path(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\x00" in value:
        raise ReleaseError("Release paths must be plain relative POSIX paths")
    pieces = value.split("/")
    if any(part in ("", ".", "..") or part.rstrip(" .") != part for part in pieces):
        raise ReleaseError("Release path traversal or ambiguous path rejected")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part.casefold() in FORBIDDEN_PARTS for part in pieces):
        raise ReleaseError("A private/runtime path cannot be exported")
    if path.suffix.casefold() in FORBIDDEN_EXTENSIONS:
        raise ReleaseError("Private/binary asset type cannot be exported")
    if path.suffix.casefold() == ".geojson" and value != "data/campus-example.geojson":
        raise ReleaseError("Only the fictional campus example may be exported")
    if path.name.casefold() in ("config.json", ".env", "start_assistant.py"):
        raise ReleaseError("Local configuration or legacy GUI entry point cannot be exported")
    if any(re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I) for part in pieces):
        raise ReleaseError("Windows reserved filename rejected")
    return path


def _not_link(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ReleaseError("Symlinks/junctions/reparse points are not exportable")


def _source_path(root, relative):
    pieces = safe_relative_path(relative).parts
    candidate = root
    for piece in pieces:
        candidate = candidate / piece
        _not_link(candidate)
    if not candidate.resolve().is_relative_to(root) or not candidate.is_file():
        raise ReleaseError("Public source is not a regular project-local file: " + relative)
    return candidate


def normalized_payload(relative, payload):
    if not relative.lower().endswith(".bat"):
        return payload
    if payload.startswith(b"\xef\xbb\xbf"):
        payload = payload[3:]
    try:
        text = payload.decode("ascii")
    except UnicodeDecodeError:
        raise ReleaseError("Release BAT must contain ASCII only: " + relative) from None
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n").encode("ascii")


def scan_payload(relative, payload):
    # Decode binary strings too: a DEX must not hide an embedded private path.
    text = payload.decode("utf-8", errors="ignore")
    findings = []
    for name, pattern in SENSITIVE_RULES:
        for match in pattern.finditer(text):
            findings.append({"path": relative, "line": text.count("\n", 0, match.start()) + 1, "rule": name})
            if len(findings) >= 50:
                return findings
    return findings


def git_blob_sha1(payload):
    return hashlib.sha1(b"blob " + str(len(payload)).encode("ascii") + b"\0" + payload).hexdigest()


def read_version(payload):
    try:
        tree = ast.parse(payload.decode("utf-8-sig"))
        version = next(ast.literal_eval(node.value) for node in tree.body
                       if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets))
    except (ValueError, SyntaxError, StopIteration, UnicodeError) as exc:
        raise ReleaseError("project_info.py must declare a literal VERSION") from exc
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?", version):
        raise ReleaseError("VERSION must be a safe semantic release version")
    return version


def _check_runtime_coverage(payloads):
    if "web_console.py" not in payloads:
        return
    tree = ast.parse(payloads["web_console.py"].decode("utf-8-sig"))
    assignment = next((node for node in tree.body if isinstance(node, ast.Assign) and
                       any(isinstance(target, ast.Name) and target.id == "BUILD_FILES" for target in node.targets)), None)
    if assignment is None:
        raise ReleaseError("web_console.BUILD_FILES is missing; review runtime allowlist")
    dependencies = {node.value for node in ast.walk(assignment.value) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    missing = sorted(dependencies - payloads.keys())
    if missing:
        raise ReleaseError("Runtime source missing from explicit release allowlist: " + ", ".join(missing))


def _check_android_helper(payloads):
    dex_path, manifest_path = "lepao/android_sensor/classes.dex", "lepao/android_sensor/manifest.json"
    java_path = "tools/android_sensor_helper/SensorInjectionHelper.java"
    required = (dex_path, manifest_path, java_path)
    if not any(relative in payloads for relative in required):
        return None
    if not all(relative in payloads for relative in required):
        raise ReleaseError("Android helper requires DEX, unchanged manifest and Java source together")
    try:
        manifest = json.loads(payloads[manifest_path])
    except (ValueError, UnicodeError):
        raise ReleaseError("Android helper manifest is not valid JSON") from None
    if not re.fullmatch(b"dex\n0[0-9]{2}\x00", payloads[dex_path][:8]):
        raise ReleaseError("Android helper DEX header is invalid")
    for field, relative in (("sha256", dex_path), ("source_sha256", java_path)):
        if manifest.get(field) != hashlib.sha256(payloads[relative]).hexdigest():
            raise ReleaseError("Android helper manifest hash does not match unchanged source bytes: " + field)
    return {"verified": True, "dex_sha256": manifest["sha256"], "source_sha256": manifest["source_sha256"]}


def collect_snapshot(project_dir):
    root = Path(project_dir).resolve()
    relatives = tuple(PUBLIC_FILES)
    if len({name.casefold() for name in relatives}) != len(relatives):
        raise ReleaseError("Duplicate/case-colliding public file paths")
    payloads, entries, findings = {}, [], []
    for relative in sorted(relatives):
        try:
            source = _source_path(root, relative)
            before = source.stat()
            if before.st_size > MAX_PUBLIC_FILE_BYTES:
                raise ReleaseError("Public source exceeds release size limit: " + relative)
            original = source.read_bytes()
            after = source.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ReleaseError("Source changed while snapshotting; freeze edits first: " + relative)
        except OSError as exc:
            raise ReleaseError("Required public source unavailable: " + relative) from exc
        payload = normalized_payload(relative, original)
        findings.extend(scan_payload(relative, payload))
        payloads[relative] = payload
        entries.append({"path": relative, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                        "git_blob_sha1": git_blob_sha1(payload), "bat_normalized": payload != original})
    if findings:
        raise ReleaseError("Privacy/credential scan rejected public source; no artifact was created", findings=findings)
    version = read_version(payloads["project_info.py"])
    _check_runtime_coverage(payloads)
    helper = _check_android_helper(payloads)
    return root, version, payloads, entries, helper


def _local_output_root(root, value):
    candidate = Path(value)
    candidate = candidate if candidate.is_absolute() else root / candidate
    resolved = candidate.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ReleaseError("Output/staging must be a child directory of the project")
    current = root
    for piece in resolved.relative_to(root).parts:
        current = current / piece
        if current.exists():
            _not_link(current)
    return resolved


def build_release(project_dir=PROJECT_DIR, *, output_dir="dist", staging_dir=".release-staging", check_only=False):
    root, version, payloads, entries, helper = collect_snapshot(project_dir)
    output = _local_output_root(root, output_dir)
    staging = _local_output_root(root, staging_dir)
    if output == staging or output.is_relative_to(staging) or staging.is_relative_to(output):
        raise ReleaseError("Output and staging directories must be separate")
    if check_only:
        return {"ok": True, "check_only": True, "version": version, "file_count": len(entries),
                "privacy_scan": "passed", "android_helper": helper}
    now = datetime.now(timezone.utc)
    slug = "budao-lepao-" + version
    unique = slug + "-" + now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    stage = staging / unique
    artifact = output / unique
    stage.mkdir(parents=True, exist_ok=False)
    artifact.mkdir(parents=True, exist_ok=False)
    stage_source = stage / slug
    source_dir = artifact / "source" / slug
    manifest = {"schema_version": 1, "version": version, "release_tag": "v" + version,
                "generated_at_utc": now.isoformat(), "privacy_scan": "passed", "android_helper": helper,
                "files": entries}
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    release_payloads = dict(payloads, **{MANIFEST_NAME: manifest_bytes})
    for relative, payload in release_payloads.items():
        target = stage_source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(payload)
        destination = source_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with target.open("rb") as source_stream, destination.open("xb") as destination_stream:
            shutil.copyfileobj(source_stream, destination_stream)
        if destination.read_bytes() != payload:
            raise ReleaseError("Exported source verification failed: " + relative)
    manifest_path = artifact / MANIFEST_NAME
    with manifest_path.open("xb") as stream:
        stream.write(manifest_bytes)
    zip_path = artifact / (slug + ".zip")
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relative, payload in sorted(release_payloads.items()):
            info = zipfile.ZipInfo(slug + "/" + relative, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, payload)
    zip_hash = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    checksum_rows = [(zip_path.name, zip_hash), (MANIFEST_NAME, manifest_hash)]
    checksum_rows.extend(("source/" + slug + "/" + relative, hashlib.sha256(payload).hexdigest())
                         for relative, payload in sorted(release_payloads.items()))
    sums_path = artifact / "SHA256SUMS"
    with sums_path.open("xb") as stream:
        stream.write("".join(digest + "  " + name + "\n" for name, digest in checksum_rows).encode("ascii"))
    return {"ok": True, "check_only": False, "version": version, "release_tag": "v" + version,
            "file_count": len(entries), "privacy_scan": "passed", "android_helper": helper,
            "artifact_dir": str(artifact), "source_dir": str(source_dir), "zip_path": str(zip_path),
            "manifest_path": str(manifest_path), "sha256sums_path": str(sums_path), "staging_dir": str(stage),
            "zip_sha256": zip_hash, "manifest_sha256": manifest_hash}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export an explicit, privacy-scanned public source release; never publish or delete")
    parser.add_argument("--project-dir", type=Path, default=PROJECT_DIR)
    parser.add_argument("--output-dir", default="dist")
    parser.add_argument("--staging-dir", default=".release-staging")
    parser.add_argument("--check-only", action="store_true", help="Audit current sources without creating any export directories")
    args = parser.parse_args(argv)
    try:
        result = build_release(args.project_dir, output_dir=args.output_dir, staging_dir=args.staging_dir, check_only=args.check_only)
    except (ReleaseError, OSError, SyntaxError, KeyError) as exc:
        result = {"ok": False, "error": str(exc)}
        if isinstance(exc, ReleaseError) and exc.findings:
            result["findings"] = exc.findings
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
