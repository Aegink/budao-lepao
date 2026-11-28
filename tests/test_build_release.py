"""Tiny invented source trees only; no release export of the user's checkout."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools import build_release as release


MINIMAL_PUBLIC = ("project_info.py", "README.md", "install.bat", "data/campus-example.geojson")


class ReleaseBuilderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="release-builder-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.write("project_info.py", b'VERSION = "1.2.3-rc.4"\nraise RuntimeError("metadata is parsed, never imported")\n')
        self.write("README.md", "Synthetic public fixture.\nhttps://github.com/xiyuchengxu/budao-lepao\nCredit: wmuj.\n".encode())
        self.write("install.bat", b"\xef\xbb\xbf@echo off\necho Synthetic installer\n")
        self.write("data/campus-example.geojson", b'{"type":"FeatureCollection","features":[]}\n')
        self.allowlist = patch.object(release, "PUBLIC_FILES", MINIMAL_PUBLIC)
        self.allowlist.start()
        self.addCleanup(self.allowlist.stop)

    def write(self, relative, payload):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return target

    def test_whitelist_export_keeps_original_bytes_and_hashes_without_private_files_or_deletion(self):
        private = (".webui/config.json", ".runtime/state.txt", ".offline-reports/report.json", ".venv/private.txt",
                   ".git/config", "data/real-private.geojson", "assets/screenshot.png", "quickrun.py", "app.apk")
        for relative in private:
            self.write(relative, b"private fixture; must remain local")
        readme = (self.root / "README.md").read_bytes()
        result = release.build_release(self.root)
        source = Path(result["source_dir"])
        manifest = json.loads(Path(result["manifest_path"]).read_bytes())
        self.assertEqual(result["version"], "1.2.3-rc.4")
        self.assertEqual({entry["path"] for entry in manifest["files"]}, set(MINIMAL_PUBLIC))
        self.assertEqual((source / "README.md").read_bytes(), readme)
        self.assertEqual((source / "install.bat").read_bytes(), b"@echo off\r\necho Synthetic installer\r\n")
        self.assertEqual((self.root / "install.bat").read_bytes(), b"\xef\xbb\xbf@echo off\necho Synthetic installer\n", "source is never rewritten")
        for entry in manifest["files"]:
            payload = (source / entry["path"]).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(entry["git_blob_sha1"], hashlib.sha1(b"blob " + str(len(payload)).encode() + b"\0" + payload).hexdigest())
        with zipfile.ZipFile(result["zip_path"]) as archive:
            expected = {"budao-lepao-1.2.3-rc.4/" + name for name in (*MINIMAL_PUBLIC, release.MANIFEST_NAME)}
            self.assertEqual(set(archive.namelist()), expected)
            for name in MINIMAL_PUBLIC:
                self.assertEqual(archive.read("budao-lepao-1.2.3-rc.4/" + name), (source / name).read_bytes())
        for row in Path(result["sha256sums_path"]).read_text(encoding="ascii").splitlines():
            digest, relative = row.split("  ", 1)
            self.assertEqual(hashlib.sha256((Path(result["artifact_dir"]) / relative).read_bytes()).hexdigest(), digest)
        for relative in private:
            self.assertEqual((self.root / relative).read_bytes(), b"private fixture; must remain local")
        again = release.build_release(self.root)
        self.assertNotEqual(again["artifact_dir"], result["artifact_dir"])
        self.assertTrue(Path(result["zip_path"]).is_file())

    def test_traversal_private_types_case_collisions_and_external_outputs_are_rejected(self):
        for name in ("../private.py", "/absolute.py", "C:/private.py", "dir\\..\\private.py", "a/../b.py",
                     "a//b.py", ".webui/config.json", "assets/image.png", "data/user.geojson", "CON.txt"):
            with self.subTest(name=name), self.assertRaises(release.ReleaseError):
                release.safe_relative_path(name)
        with self.assertRaises(release.ReleaseError):
            release.build_release(self.root, output_dir="../external-output")
        with patch.object(release, "PUBLIC_FILES", ("README.md", "readme.md")), self.assertRaises(release.ReleaseError):
            release.collect_snapshot(self.root)
        with patch.object(release, "PUBLIC_FILES", ("../private.py",)), self.assertRaises(release.ReleaseError):
            release.build_release(self.root)
        self.assertFalse((self.root / "dist").exists())
        self.assertFalse((self.root / ".release-staging").exists())

    def test_sensitive_payloads_fail_before_export_and_findings_never_echo_the_match(self):
        # Split test inputs keep this public test source free of blocked payloads.
        fixtures = (("github_token", "gh" + "p_" + "A" * 36),
                    ("windows_user_home", "C:" + "\\" + "Users" + "\\release-fixture\\secret"),
                    ("private_latitude", "31." + "267890"),
                    ("private_longitude", "120." + "557890"),
                    ("private_record_id", "1495" + "6110"),
                    ("temporary_apk_path", "D:" + "\\" + "Download" + "\\temp\\fixture.apk"))
        for rule, secret in fixtures:
            with self.subTest(rule=rule):
                self.write("README.md", ("fixture\n" + secret).encode())
                with self.assertRaises(release.ReleaseError) as caught:
                    release.build_release(self.root)
                self.assertTrue(any(item["rule"] == rule for item in caught.exception.findings))
                self.assertNotIn(secret, json.dumps(caught.exception.findings))
                self.assertNotIn(secret, str(caught.exception))
                self.assertFalse((self.root / "dist").exists())
                self.assertFalse((self.root / ".release-staging").exists())

    def test_helper_manifest_and_java_bytes_are_preserved_and_mismatch_blocks_export(self):
        dex_path = "lepao/android_sensor/classes.dex"
        java_path = "tools/android_sensor_helper/SensorInjectionHelper.java"
        manifest_path = "lepao/android_sensor/manifest.json"
        dex, java = b"dex\n039\0synthetic non-executable fixture", b"// invented helper fixture\r\n"
        metadata = {"sha256": hashlib.sha256(dex).hexdigest(), "source_sha256": hashlib.sha256(java).hexdigest()}
        original_manifest = json.dumps(metadata, indent=2).encode() + b"\n"
        for relative, payload in ((dex_path, dex), (java_path, java), (manifest_path, original_manifest)):
            self.write(relative, payload)
        with patch.object(release, "PUBLIC_FILES", (*MINIMAL_PUBLIC, dex_path, java_path, manifest_path)):
            result = release.build_release(self.root)
            source = Path(result["source_dir"])
            self.assertTrue(result["android_helper"]["verified"])
            self.assertEqual((source / java_path).read_bytes(), java)
            self.assertEqual((source / manifest_path).read_bytes(), original_manifest)
            self.write(java_path, java + b"// changed\n")
            with self.assertRaisesRegex(release.ReleaseError, "source_sha256"):
                release.build_release(self.root)

    def test_check_only_returns_parseable_summary_without_creating_artifacts(self):
        output = io.StringIO()
        with patch("sys.stdout", output):
            result = release.main(["--project-dir", str(self.root), "--check-only"])
        self.assertEqual(result, 0)
        summary = json.loads(output.getvalue())
        self.assertTrue(summary["check_only"])
        self.assertEqual(summary["file_count"], len(MINIMAL_PUBLIC))
        self.assertFalse((self.root / "dist").exists())
        self.assertFalse((self.root / ".release-staging").exists())

    def test_linked_public_source_is_rejected_when_platform_allows_symlinks(self):
        target = self.write("private.txt", b"linked private fixture")
        readme = self.root / "README.md"
        readme.unlink()
        try:
            readme.symlink_to(target)
        except OSError:
            self.skipTest("symlink creation requires Windows developer mode or privilege")
        with self.assertRaises(release.ReleaseError):
            release.build_release(self.root)


if __name__ == "__main__":
    unittest.main()
