"""Independent page-exit evidence and local cached-diagnostic contracts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from sports_world import RunViewState, SportsWorldReader
from tests.test_reader_startup_diagnostics import metric_nodes
from tests.test_sports_world import HOME, LOGIN, RESULT, RUN, ViewReaderClient


class MemoryPages(ViewReaderClient):
    def __init__(self, **kwargs):
        super().__init__(expanded=True, **kwargs)
        self.commands = []

    def adb_shell(self, *args):
        self.commands.append(args)
        return super().adb_shell(*args)


def reader_fixture(*, status="running"):
    client = MemoryPages(status=status)
    reader = SportsWorldReader(client, adb_path="memory-adb", serial="memory-pages", expand_panel=False)
    reader.diagnostic_dir = None
    reader.ui_nodes = Mock(side_effect=AssertionError("page evidence must not dump UIAutomator"))
    reader.ocr_nodes = Mock(return_value=metric_nodes(paused=status == "paused", zero=True))
    return reader, client


class ReaderPageExitTests(unittest.TestCase):
    def observe_native_record(self, reader, status):
        self.assertEqual(reader.recording_status(), status)
        self.assertTrue(reader._recording_observed)
        self.assertIsNone(reader.last_read_terminal_issue)

    def test_each_known_exit_requires_two_fresh_page_reads_after_native_running_or_paused(self):
        for native in ("running", "paused"):
            for page, label in ((HOME, "首页"), (RESULT, "记录结束页"), (LOGIN, "登录页")):
                with self.subTest(native=native, destination=page):
                    reader, client = reader_fixture(status=native)
                    self.observe_native_record(reader, native)
                    client.top = page
                    client.commands.clear()
                    reader.ocr_nodes.reset_mock()
                    self.assertIsNone(reader.read_state())
                    self.assertIsNone(reader.last_read_terminal_issue)
                    self.assertEqual(reader._away_reads, 1)
                    self.assertIsNone(reader.read_state())
                    self.assertIn(label, reader.last_read_terminal_issue)
                    self.assertIn("连续两次", reader.last_read_terminal_issue)
                    self.assertEqual(client.commands, [("dumpsys", "activity", "activities")] * 2)
                    reader.ocr_nodes.assert_not_called()
                    reader.ui_nodes.assert_not_called()
                    self.assertEqual(client.actions, [])

    def test_initial_home_result_or_login_never_invents_an_exited_record(self):
        for page in (HOME, RESULT, LOGIN):
            with self.subTest(page=page):
                reader, client = reader_fixture()
                client.top = page
                for _ in range(3):
                    self.assertIsNone(reader.read_state())
                    self.assertIsNone(reader.last_read_terminal_issue)
                self.assertFalse(reader._recording_observed)
                self.assertEqual(client.actions, [])

    def test_run_activity_or_unknown_view_state_alone_is_not_recording_evidence(self):
        reader, client = reader_fixture()
        reader._note_page(RUN)
        reader._remember_views(RunViewState(component=RUN, status="unknown"))
        client.top = HOME
        reader.read_state()
        reader.read_state()
        self.assertFalse(reader._recording_observed)
        self.assertIsNone(reader.last_read_terminal_issue)

    def test_a_single_home_misread_followed_by_run_resets_the_two_sample_threshold(self):
        reader, client = reader_fixture()
        self.observe_native_record(reader, "running")
        client.top = HOME
        self.assertIsNone(reader.read_state())
        self.assertIsNone(reader.last_read_terminal_issue)
        client.top = RUN
        self.assertIsNotNone(reader.read_state())
        self.assertIsNone(reader.last_read_terminal_issue)
        self.assertEqual(reader._away_reads, 0)
        client.top = HOME
        reader.read_state()
        self.assertIsNone(reader.last_read_terminal_issue)
        reader.read_state()
        self.assertIn("首页", reader.last_read_terminal_issue)

    def test_different_known_pages_cannot_be_combined_into_two_matching_samples(self):
        reader, client = reader_fixture()
        self.observe_native_record(reader, "running")
        for page in (HOME, RESULT, LOGIN, HOME):
            client.top = page
            self.assertIsNone(reader.read_state())
            self.assertIsNone(reader.last_read_terminal_issue)
            self.assertEqual(reader._away_reads, 1)
        reader.read_state()
        self.assertIn("首页", reader.last_read_terminal_issue)

    def test_unknown_and_foreign_pages_do_not_set_terminal_and_break_away_sequence(self):
        for unknown in ("", "app.lawnchair/.LawnchairLauncher", "com.other/.mvi.run.RunEndActivity",
                        "com.other/.mvi.login.LoginActivity", "unparseable activity output"):
            with self.subTest(unknown=unknown):
                reader, client = reader_fixture()
                self.observe_native_record(reader, "running")
                client.top = HOME
                reader.read_state()
                client.top = unknown
                reader.read_state()
                reader.read_state()
                self.assertIsNone(reader.last_read_terminal_issue)
                self.assertEqual(reader._away_reads, 0)
                client.top = HOME
                reader.read_state()
                self.assertIsNone(reader.last_read_terminal_issue)

    def test_verified_run_recovery_clears_previously_confirmed_exit_metadata(self):
        reader, client = reader_fixture()
        self.observe_native_record(reader, "running")
        client.top = RESULT
        reader.read_state()
        reader.read_state()
        self.assertIsNotNone(reader.last_read_terminal_issue)
        client.top = RUN
        self.assertIsNotNone(reader.read_state())
        self.assertIsNone(reader.last_read_terminal_issue)
        self.assertIsNone(reader._away_page)
        self.assertEqual(reader._away_reads, 0)


class CachedReaderDiagnosticTests(unittest.TestCase):
    def forbid_new_observations(self, reader, client):
        reader.shot = Mock(side_effect=AssertionError("diagnostic cannot capture a new screenshot"))
        reader.top_activity = Mock(side_effect=AssertionError("diagnostic cannot query the foreground"))
        reader._run_views = Mock(side_effect=AssertionError("diagnostic cannot dump native views"))
        reader.ocr_nodes = Mock(side_effect=AssertionError("diagnostic cannot run OCR"))
        client.commands.clear()

    def assert_no_observations(self, reader, client):
        self.assertEqual(client.commands, [])
        self.assertEqual(client.actions, [])
        reader.shot.assert_not_called()
        reader.top_activity.assert_not_called()
        reader._run_views.assert_not_called()
        reader.ocr_nodes.assert_not_called()
        reader.ui_nodes.assert_not_called()

    def test_cached_dump_and_real_png_are_saved_once_per_kind_without_reading_any_device(self):
        reader, client = reader_fixture()
        self.assertEqual(reader.recording_status(), "running")
        cached_dump = reader._last_view_dump
        self.assertTrue(cached_dump)
        reader._last_ocr_image = Image.new("RGB", (5, 4), color=(12, 34, 56))
        reader.last_read_issue = "缺少用时数字"
        reader.last_panel_issue = "展开状态尚未确认"
        self.forbid_new_observations(reader, client)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / ".webui" / "diagnostics"
            reader.diagnostic_dir = folder
            with patch("subprocess.run", side_effect=AssertionError("diagnostic cannot run ADB")), \
                    patch("subprocess.Popen", side_effect=AssertionError("diagnostic cannot launch a helper")), \
                    patch("socket.socket", side_effect=AssertionError("diagnostic cannot use the network")):
                reader._save_read_diagnostic("ocr")
                metadata = next(folder.glob("sports-world-ocr-*.json"))
                original = {path.name: path.read_bytes() for path in folder.iterdir()}
                self.assertEqual(len(original), 3)
                self.assertEqual(next(folder.glob("*.txt")).read_text(encoding="utf-8"), cached_dump)
                with Image.open(next(folder.glob("*.png"))) as image:
                    self.assertEqual(image.size, (5, 4))
                    self.assertEqual(image.getpixel((0, 0)), (12, 34, 56))
                data = json.loads(metadata.read_text(encoding="utf-8"))
                self.assertEqual(data["issue"], "缺少用时数字")
                self.assertEqual(data["panel_issue"], "展开状态尚未确认")
                self.assertIn("只在本机保存", data["note"])
                reader.last_read_issue = "second issue must not overwrite the first capture"
                reader._last_ocr_image = Image.new("RGB", (1, 1), color="red")
                reader._save_read_diagnostic("ocr")
                self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir()}, original)
                reader._save_read_diagnostic("panel")
                self.assertEqual(len(list(folder.glob("*.json"))), 2)
                self.assertEqual(len(list(folder.glob("*.png"))), 1)
                reader._save_read_diagnostic("panel")
                self.assertEqual(len(list(folder.iterdir())), 5)
            self.assertEqual(reader._diagnostic_kinds, {"ocr", "panel"})
        self.assert_no_observations(reader, client)

    def test_missing_cached_views_or_image_only_writes_metadata_without_capturing_them(self):
        reader, client = reader_fixture()
        self.forbid_new_observations(reader, client)
        with tempfile.TemporaryDirectory() as directory:
            reader.diagnostic_dir = Path(directory)
            reader._save_read_diagnostic("ocr")
            self.assertEqual(len(list(Path(directory).glob("*.json"))), 1)
            self.assertEqual(len(list(Path(directory).glob("*.txt"))), 0)
            self.assertEqual(len(list(Path(directory).glob("*.png"))), 0)
        self.assert_no_observations(reader, client)

    def test_disabled_or_unwritable_diagnostics_do_not_break_reader_state_or_touch_device(self):
        reader, client = reader_fixture()
        self.forbid_new_observations(reader, client)
        reader._save_read_diagnostic("panel")  # Disabled by fixture.
        self.assertEqual(reader._diagnostic_kinds, set())
        with tempfile.TemporaryDirectory() as directory:
            reader.diagnostic_dir = Path(directory) / "forbidden"
            issue = reader.last_read_issue
            with patch.object(Path, "mkdir", side_effect=PermissionError("offline fixture permission denied")):
                reader._save_read_diagnostic("panel")
            self.assertEqual(reader.last_read_issue, issue)
            self.assertFalse(reader.diagnostic_dir.exists())
        self.assert_no_observations(reader, client)


if __name__ == "__main__":
    unittest.main()
