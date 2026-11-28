"""Countdown geometry regressions using an existing sanitized native fixture."""
import re
import unittest

from sports_world import parse_run_view_state
from tests.test_sports_world import run_view_dump


def countdown_dump(bounds, *, status="running", visibility="V", parent=None):
    """Construct variants; these are not claimed to be new device captures."""
    dump = run_view_dump(status=status)
    depth = 10
    if parent is not None:
        parent_visibility, parent_bounds = parent
        a, b, c, d = parent_bounds
        dump += ("\n" + " " * depth + "android.view.View{parent " + parent_visibility
                 + f".E...... ........ {a},{b}-{c},{d} app:id/overlay_host}}")
        depth += 2
    a, b, c, d = bounds
    dump += ("\n" + " " * depth + "android.view.View{timer " + visibility
             + f".E...... ........ {a},{b}-{c},{d} app:id/run_count_down}}")
    return dump


class RunCountdownVisibilityTests(unittest.TestCase):
    def test_zero_sized_visible_flag_does_not_hide_a_running_record(self):
        for bounds in ((450, 600, 450, 900), (450, 600, 680, 600), (450, 600, 450, 600)):
            with self.subTest(bounds=bounds):
                self.assertEqual(parse_run_view_state(countdown_dump(bounds)).status, "running")

    def test_fully_offscreen_visible_flag_does_not_hide_a_running_record(self):
        for bounds in ((-200, 600, -20, 800), (1100, 600, 1300, 800),
                       (400, -300, 600, -100), (400, 1950, 600, 2100)):
            with self.subTest(bounds=bounds):
                self.assertEqual(parse_run_view_state(countdown_dump(bounds)).status, "running")

    def test_partly_or_fully_onscreen_countdown_still_blocks_running(self):
        for bounds in ((400, 600, 680, 900), (-20, 600, 20, 800), (400, 1900, 600, 1950)):
            with self.subTest(bounds=bounds):
                self.assertEqual(parse_run_view_state(countdown_dump(bounds)).status, "unknown")

    def test_hidden_or_invisible_countdown_ancestor_cannot_block_running(self):
        for visibility in ("G", "I"):
            with self.subTest(visibility=visibility):
                dump = countdown_dump((0, 0, 100, 100), parent=(visibility, (400, 600, 600, 900)))
                self.assertEqual(parse_run_view_state(dump).status, "running")

    def test_countdown_clipped_out_by_visible_parent_cannot_block_running(self):
        dump = countdown_dump((200, 200, 300, 300), parent=("V", (0, 0, 100, 100)))
        self.assertEqual(parse_run_view_state(dump).status, "running")
        # Even if the child's own global bounds come back on-screen, its
        # off-screen parent still clips it completely.
        dump = countdown_dump((-1000, 0, -800, 200), parent=("V", (1100, 600, 1250, 850)))
        self.assertEqual(parse_run_view_state(dump).status, "running")

    def test_partially_clipped_countdown_under_visible_parent_still_blocks(self):
        dump = countdown_dump((90, 90, 110, 110), parent=("V", (400, 600, 500, 700)))
        self.assertEqual(parse_run_view_state(dump).status, "unknown")

    def test_countdown_own_invisible_or_gone_flag_is_not_a_visible_overlay(self):
        for visibility in ("G", "I"):
            with self.subTest(visibility=visibility):
                self.assertEqual(parse_run_view_state(countdown_dump((400, 600, 680, 900),
                                                                    visibility=visibility)).status, "running")

    def test_ignored_stale_countdown_never_promotes_locked_or_incomplete_controls(self):
        stale = (400, 600, 400, 600)
        self.assertEqual(parse_run_view_state(countdown_dump(stale, status="locked")).status, "unknown")
        incomplete = countdown_dump(stale).replace("app:id/llPause", "app:id/other")
        self.assertEqual(parse_run_view_state(incomplete).status, "unknown")

    def test_paused_controls_remain_paused_and_real_countdown_still_blocks_them(self):
        self.assertEqual(parse_run_view_state(countdown_dump((400, 600, 400, 600),
                                                            status="paused")).status, "paused")
        self.assertEqual(parse_run_view_state(countdown_dump((400, 600, 680, 900),
                                                            status="paused")).status, "unknown")

    def test_missing_or_invalid_display_frame_remains_unknown(self):
        for status in ("running", "paused"):
            for replacement in ("", "mDisplayFrame=Rect(0, 0 - 0, 1920)",
                                "mDisplayFrame=Rect(1080, 0 - 0, 1920)"):
                with self.subTest(status=status, replacement=replacement):
                    dump = re.sub(r"mDisplayFrame=Rect\([^\n]+", replacement,
                                  countdown_dump((400, 600, 400, 600), status=status))
                    state = parse_run_view_state(dump)
                    self.assertEqual(state.status, "unknown")
                    self.assertIsNone(state.screen_bounds)


if __name__ == "__main__":
    unittest.main()
