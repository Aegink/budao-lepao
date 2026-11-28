"""Offline cold-start and animation cases missing from the historical capture.

The APK declares maxInfo GONE initially. These constructed variants deliberately
remove its measured size; they are not represented as fresh device captures.
"""
import unittest
from unittest.mock import Mock, patch

from sports_world import SportsWorldReader, parse_run_view_state
from tests.test_sports_world import HOME, RUN, ViewReaderClient, ocr_fixture, run_view_dump


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class PanelColdStartTests(unittest.TestCase):
    def reader(self, client=None):
        client = client or ViewReaderClient(unmeasured=True)
        reader = SportsWorldReader(client, adb_path="offline-adb", serial="offline-test")
        reader.diagnostic_dir = None
        reader._bounded_shell = Mock(side_effect=lambda *args, timeout: client.adb_shell(*args))
        reader.ui_nodes = Mock(side_effect=AssertionError("No idle hierarchy wait during a run"))
        reader.ocr_nodes = Mock(return_value=ocr_fixture())
        return reader, client

    def test_zero_sized_hidden_panel_does_not_block_the_first_real_swipe(self):
        cold = parse_run_view_state(run_view_dump(unmeasured=True))
        self.assertEqual(cold.status, "running")
        self.assertFalse(cold.panel_expanded)
        self.assertIsNone(cold.expanded_sheet_top)
        self.assertIsNotNone(cold.drag_handle_bounds)
        reader, client = self.reader()

        def metrics_only_after_expansion():
            self.assertTrue(client.expanded, "OCR must wait for an actual expanded layout")
            self.assertEqual(len(client.actions), 1)
            return ocr_fixture()

        reader.ocr_nodes.side_effect = metrics_only_after_expansion
        self.assertIsNotNone(reader.read_state())
        action = client.actions[0]
        self.assertEqual(action[:2], ("input", "swipe"))
        start_x, start_y, end_x, end_y, duration = map(int, action[2:])
        self.assertEqual(start_x, end_x)
        self.assertLess(cold.drag_handle_bounds[3], start_y)
        self.assertLess(start_y, cold.bottom_sheet_bounds[1] + 67)  # compact metrics start here
        self.assertGreater(start_y - end_y, cold.screen_bounds[3] / 2)
        self.assertGreaterEqual(duration, 400)
        reader.ui_nodes.assert_not_called()

    def test_cold_start_at_smaller_resolution_also_expands(self):
        reader, client = self.reader(ViewReaderClient(scale=2 / 3, unmeasured=True))
        self.assertIsNotNone(reader.read_state())
        action = client.actions[0]
        self.assertTrue(0 < int(action[3]) < 1280)
        self.assertTrue(0 < int(action[5]) < int(action[3]))
        self.assertTrue(reader.panel_is_expanded)

    def test_geometry_is_refreshed_instead_of_rejecting_a_moving_drawer(self):
        reader, client = self.reader()
        original = client.adb_shell
        raw_reads = 0

        def shifted_header(*args):
            nonlocal raw_reads
            if args == ("dumpsys", "activity", "top") and not client.expanded:
                raw_reads += 1
                return run_view_dump(unmeasured=True, sheet_top=1611 if raw_reads == 1 else 1580)
            return original(*args)

        client.adb_shell = shifted_header
        self.assertIsNotNone(reader.read_state())
        self.assertEqual(int(client.actions[0][3]), 1580 + 45)

    def test_expanded_visibility_mid_animation_is_not_an_ocr_ready_panel(self):
        reader, client = self.reader()
        original = client.adb_shell
        positions = iter((1200, 900, 729, 729))
        expanded_reads = 0

        def animated_panel(*args):
            nonlocal expanded_reads
            if args == ("dumpsys", "activity", "top") and client.expanded:
                expanded_reads += 1
                return run_view_dump(expanded=True, sheet_top=next(positions, 729))
            return original(*args)

        client.adb_shell = animated_panel
        reader.ocr_nodes.side_effect = lambda: (self.assertGreaterEqual(expanded_reads, 4) or ocr_fixture())
        self.assertIsNotNone(reader.read_state())
        self.assertEqual(len(client.actions), 1)

    def test_partial_compact_layout_does_not_replace_the_collapsed_position(self):
        reader, _ = self.reader()
        reader._remember_views(parse_run_view_state(run_view_dump()))
        self.assertEqual(reader._collapsed_sheet_top, 1611)
        reader._remember_views(parse_run_view_state(run_view_dump(sheet_top=1100)))
        self.assertEqual(reader._collapsed_sheet_top, 1611)

    def test_rejected_first_drag_gets_one_bounded_retry(self):
        reader, client = self.reader()
        original = client.adb_shell

        def reject_first(*args):
            if args[:2] == ("input", "swipe") and not client.actions:
                client.actions.append(args)
                return ""
            return original(*args)

        client.adb_shell = reject_first
        clock = Clock()
        with patch("sports_world.time.monotonic", clock.monotonic), patch("sports_world.time.sleep", clock.sleep):
            self.assertIsNotNone(reader.read_state())
        self.assertEqual(len(client.actions), 2)
        self.assertLess(clock.now, 5)

    def test_rejected_drags_never_fabricate_data_or_repeat_start(self):
        reader, client = self.reader()
        original = client.adb_shell

        def reject_all(*args):
            if args[:2] == ("input", "swipe"):
                client.actions.append(args)
                return ""
            return original(*args)

        client.adb_shell = reject_all
        clock = Clock()
        with patch("sports_world.time.monotonic", clock.monotonic), patch("sports_world.time.sleep", clock.sleep):
            self.assertIsNone(reader.read_state())
        self.assertEqual(len(client.actions), 2)
        self.assertIn("已上拉两次", reader.last_read_issue)
        reader.ocr_nodes.assert_not_called()
        self.assertLessEqual(clock.now, 4.01)

    def test_exit_or_lock_after_drag_stops_further_actions(self):
        for change in ("home", "locked", "paused"):
            with self.subTest(change=change):
                reader, client = self.reader()
                original = client.adb_shell

                def changed_record(*args):
                    result = original(*args)
                    if args[:2] == ("input", "swipe"):
                        if change == "home":
                            client.top = HOME
                        else:
                            client.status = change
                    return result

                client.adb_shell = changed_record
                self.assertIsNone(reader.read_state())
                self.assertEqual(len(client.actions), 1)
                self.assertIn("状态或页面已改变", reader.last_read_issue)
                reader.ocr_nodes.assert_not_called()


if __name__ == "__main__":
    unittest.main()
