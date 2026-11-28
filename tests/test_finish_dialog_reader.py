"""Fresh, time-bounded modal reads must not reuse a busy-run UI dump."""
import subprocess
import io
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from sports_world import RunViewState, SportsWorldReader
import sports_world
from tests.test_sports_world import PACKAGE, ViewReaderClient, hierarchy


class FinishDialogReaderTests(unittest.TestCase):
    def reader(self):
        reader = SportsWorldReader(ViewReaderClient(), adb_path="offline-adb", serial="offline-modal")
        reader.diagnostic_dir = None
        reader.client.adb_shell = Mock(side_effect=AssertionError("No unbounded device command"))
        reader.ui_nodes = Mock(side_effect=AssertionError("No busy-run dump cache"))
        reader.ocr_nodes = Mock(side_effect=AssertionError("No OCR in the paused modal phase"))
        return reader

    def test_a_fresh_modal_bypasses_the_busy_page_retry_cache_without_any_input(self):
        reader = self.reader()
        reader._dump_retry_at = float("inf")
        reader._bounded_shell = Mock(side_effect=[
            "UI hierchary dumped to: fresh-modal.xml",
            hierarchy({"tv_content": "恭喜完成", "tv_ui_confirm": "确定", "tv_ui_cancel": "继续跑步"}),
        ])
        nodes = reader.finish_dialog_nodes(timeout=2)
        self.assertEqual({node.text for node in nodes}, {"恭喜完成", "确定", "继续跑步"})
        calls = reader._bounded_shell.call_args_list
        self.assertEqual(calls[0].args[:3], ("uiautomator", "dump", "--compressed"))
        self.assertEqual(calls[1].args, ("cat", calls[0].args[3]))
        self.assertTrue(all(0 < call.kwargs["timeout"] <= 2 for call in calls))
        reader.client.adb_shell.assert_not_called()
        reader.ui_nodes.assert_not_called()
        reader.ocr_nodes.assert_not_called()

    def test_incomplete_or_timed_out_dump_never_reads_a_previous_file(self):
        for result in ("ERROR: could not get idle state", subprocess.TimeoutExpired("offline-dump", .5),
                       OSError("offline transport unavailable"), RuntimeError("dump failed")):
            with self.subTest(result=type(result).__name__):
                reader = self.reader()
                reader._bounded_shell = Mock(side_effect=[result])
                self.assertEqual(reader.finish_dialog_nodes(timeout=.5), [])
                self.assertEqual(reader._bounded_shell.call_count, 1)
                self.assertEqual(reader._bounded_shell.call_args.args[:2], ("uiautomator", "dump"))

    def test_dump_and_cat_share_one_budget_instead_of_two_full_timeouts(self):
        reader, now, budgets = self.reader(), [0.0], []

        def shell(*args, timeout):
            budgets.append(timeout)
            if args[0] == "uiautomator":
                now[0] += .6
                return "UI hierchary dumped to: fresh-modal.xml"
            now[0] += .3
            return hierarchy({"tv_content": "恭喜完成"})

        reader._bounded_shell = Mock(side_effect=shell)
        with patch("sports_world.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(len(reader.finish_dialog_nodes(timeout=1)), 1)
        self.assertEqual(len(budgets), 2)
        self.assertAlmostEqual(budgets[0], 1)
        self.assertAlmostEqual(budgets[1], .4)

    def test_dump_consuming_the_whole_budget_prevents_cat(self):
        reader, now = self.reader(), [0.0]

        def slow_dump(*args, timeout):
            now[0] = 1.01
            return "UI hierchary dumped to: fresh-modal.xml"

        reader._bounded_shell = Mock(side_effect=slow_dump)
        with patch("sports_world.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(reader.finish_dialog_nodes(timeout=1), [])
        self.assertEqual(reader._bounded_shell.call_count, 1)

    def test_late_valid_xml_is_discarded_instead_of_authorizing_a_stale_tap(self):
        reader, now = self.reader(), [0.0]

        def shell(*args, timeout):
            if args[0] == "uiautomator":
                return "UI hierchary dumped to: fresh-modal.xml"
            now[0] = 1.01
            return hierarchy({"tv_content": "恭喜完成", "tv_ui_confirm": "确定"})

        reader._bounded_shell = Mock(side_effect=shell)
        with patch("sports_world.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(reader.finish_dialog_nodes(timeout=1), [])

    def test_zero_budget_and_malformed_xml_cannot_authorize_confirmation(self):
        reader = self.reader()
        reader._bounded_shell = Mock(side_effect=AssertionError("Expired budget cannot read device"))
        self.assertEqual(reader.finish_dialog_nodes(timeout=0), [])
        reader._bounded_shell.assert_not_called()
        reader._bounded_shell = Mock(side_effect=["UI hierchary dumped to: modal.xml", "<broken>"])
        self.assertEqual(reader.finish_dialog_nodes(timeout=1), [])

    def test_each_call_uses_a_distinct_path_and_filters_other_packages(self):
        reader = self.reader()
        reader._bounded_shell = Mock(side_effect=[
            "UI hierchary dumped to: modal.xml", hierarchy({"tv_ui_confirm": "确定"}, package="com.other"),
            "UI hierchary dumped to: modal.xml", hierarchy({"tv_ui_confirm": "确定"}, package=PACKAGE),
        ])
        with patch("sports_world.time.monotonic_ns", side_effect=[100, 200]):
            self.assertEqual(reader.finish_dialog_nodes(), [])
            self.assertEqual(reader.finish_dialog_nodes()[0].text, "确定")
        calls = reader._bounded_shell.call_args_list
        self.assertNotEqual(calls[0].args[3], calls[2].args[3])


class FinishPositionReaderTests(unittest.TestCase):
    """Invented pixels/boxes; the user's screenshot is never a public fixture."""

    def setUp(self):
        self.reader = FinishDialogReaderTests().reader()
        self.reader._checked_run_views = Mock(return_value=RunViewState(
            status="paused", component=PACKAGE + ".mvi.run.RunRandomActivity",
            screen_bounds=(0, 0, 1080, 1920)))
        self.reader.shot = Mock(side_effect=AssertionError("No unbounded screenshot"))
        self.reader._bounded_shell = Mock(side_effect=AssertionError("No UIA/idle wait"))
        stream = io.BytesIO()
        Image.new("RGB", (1080, 1920), "white").save(stream, format="PNG")
        self.capture = patch("sports_world.subprocess.run", return_value=subprocess.CompletedProcess(
            ["offline-screencap"], 0, stdout=stream.getvalue(), stderr=b""))
        self.process = self.capture.start()
        self.addCleanup(self.capture.stop)

    @staticmethod
    def recognized(confirm="确定", continues="继续跑步", swapped=False):
        def box(x, y, width, height):
            return [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
        return [
            (box(40, 180, 900, 40), "恭喜完成上传后的数据我们将会存储，并提供给校方。", .99),
            (box(40, 290, 140, 35), "《隐私政策》", .99),
            (box(700 if not swapped else 180, 570, 200, 50), confirm, .99),
            (box(180 if not swapped else 700, 570, 200, 50), continues, .99),
        ]

    def read(self, model=None, **kwargs):
        model = model or Mock(return_value=(self.recognized(), None))
        with patch("screen_state._OCR", model):
            return self.reader.finish_position_nodes(**kwargs)

    def test_fresh_crop_finds_right_confirm_and_maps_back_to_actual_screen(self):
        model = Mock(return_value=(self.recognized(), None))
        nodes = self.read(model)
        confirm = next(node for node in nodes if node.text == "确定")
        self.assertEqual(confirm.bounds, (700, 1722, 900, 1772))
        self.assertFalse(confirm.resource_id)  # Do not claim OCR came from a native ID.
        crop = model.call_args.args[0]
        self.assertEqual(crop.size, (1080, 730))
        self.assertEqual(self.process.call_args.args[0][-3:], ["exec-out", "screencap", "-p"])
        self.assertLessEqual(self.process.call_args.kwargs["timeout"], 2.5)
        self.reader.shot.assert_not_called()
        self.reader._bounded_shell.assert_not_called()

    def test_missing_or_swapped_labels_cannot_authorize_the_position(self):
        for kwargs in ({"confirm": "继续跑步", "continues": "仍然结束"},
                       {"confirm": "是否确定"}, {"swapped": True}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.read(Mock(return_value=(self.recognized(**kwargs), None))), [])

    def test_only_same_random_run_paused_frame_is_supported(self):
        for status, component in (("running", ".mvi.run.RunRandomActivity"),
                                  ("paused", ".mvi.home.HomeActivity"),
                                  ("paused", ".mvi.run.RunEndActivity")):
            self.reader._checked_run_views.return_value = RunViewState(
                status=status, component=PACKAGE + component, screen_bounds=(0, 0, 1080, 1920))
            self.assertEqual(self.read(), [])
        self.process.assert_not_called()

    def test_mismatched_window_geometry_does_not_use_desktop_or_old_image_coordinates(self):
        self.reader._checked_run_views.return_value = RunViewState(
            status="paused", component=PACKAGE + ".mvi.run.RunRandomActivity",
            screen_bounds=(0, 40, 1080, 1920))
        model = Mock()
        self.assertEqual(self.read(model), [])
        model.assert_not_called()
        self.assertIn("尺寸或窗口方向", self.reader.last_finish_dialog_issue)

    def test_timeout_or_cold_ocr_never_uses_a_cached_screenshot(self):
        with patch("screen_state._OCR", None):
            self.assertEqual(self.reader.finish_position_nodes(), [])
        self.process.assert_not_called()
        self.process.side_effect = subprocess.TimeoutExpired("offline-screenshot", .2)
        self.assertEqual(self.read(), [])
        self.reader.shot.assert_not_called()

    def test_late_ocr_result_is_discarded(self):
        now = [0.0]
        def late_model(_image):
            now[0] = 2.6
            return self.recognized(), None
        with patch("sports_world.time.monotonic", side_effect=lambda: now[0]):
            self.assertEqual(self.read(late_model), [])
        self.assertTrue(any(word in self.reader.last_finish_dialog_issue for word in ("过期", "超时")))

    def test_same_activity_resume_or_resize_during_ocr_discards_the_coordinates(self):
        before = self.reader._checked_run_views.return_value
        for after in (RunViewState(status="running", component=before.component, screen_bounds=before.screen_bounds),
                      RunViewState(status="paused", component=before.component, screen_bounds=(0, 0, 1920, 1080))):
            self.reader._checked_run_views.side_effect = [before, after]
            self.assertEqual(self.read(), [])
            self.assertIn("已改变", self.reader.last_finish_dialog_issue)

    def test_stalled_inference_returns_on_deadline_and_keeps_lock_owned_by_the_worker(self):
        release, started = threading.Event(), threading.Event()
        def stalled(_image):
            started.set()
            release.wait(2)
            return self.recognized(), None
        began = time.monotonic()
        try:
            self.assertEqual(self.read(stalled, timeout=.15), [])
            self.assertTrue(started.is_set())
            self.assertLess(time.monotonic() - began, .8)
            second = Mock()
            self.assertEqual(self.read(second, timeout=.1), [])
            second.assert_not_called()
            self.assertFalse(sports_world._OCR_LOCK.acquire(blocking=False))
        finally:
            release.set()
            self.assertTrue(sports_world._FINISH_OCR_TASK["done"].wait(1))

    def test_busy_ocr_has_a_bounded_lock_wait_and_does_not_infer(self):
        model, lock = Mock(), Mock()
        lock.acquire.return_value = False
        with patch("sports_world._OCR_LOCK", lock):
            self.assertEqual(self.read(model), [])
        model.assert_not_called()
        lock.release.assert_not_called()
        self.assertLessEqual(lock.acquire.call_args.kwargs["timeout"], 2.5)


if __name__ == "__main__":
    unittest.main()
