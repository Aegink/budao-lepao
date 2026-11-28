"""Fresh, time-bounded modal reads must not reuse a busy-run UI dump."""
import subprocess
import unittest
from unittest.mock import Mock, patch

from sports_world import SportsWorldReader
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


if __name__ == "__main__":
    unittest.main()
