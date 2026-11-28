"""Real reader/parser startup gates using native/OCR fixtures, never a device."""
import subprocess
import unittest
from unittest.mock import Mock

from sports_world import RunViewState, SportsWorldReader, parse_run_view_state, parse_sports_world_ocr, parse_ui_xml
from tests.test_sports_world import HOME, RUN, ViewReaderClient, hierarchy, hit, ocr_fixture, run_fields, run_view_dump


def metric_nodes(*, paused=False, zero=False):
    nodes = [node for node in ocr_fixture(paused) if node.text not in ("暂停", "继续")]
    if zero:
        nodes = [hit("0.00", 100, 400, 180, 70) if node.text == "1.25" else
                 hit("00:00:02", 400, 600, 200, 50) if node.text == "00:07:30" else node
                 for node in nodes]
        nodes = [hit("0/5", 800, 150) if node.text == "2/5" else node for node in nodes]
    return nodes


class NativeMetricParsingTests(unittest.TestCase):
    def test_native_running_accepts_real_zero_distance_and_elapsed_without_ocr_pause_caption(self):
        nodes = metric_nodes(zero=True)
        self.assertIsNone(parse_sports_world_ocr(nodes, RUN))
        state = parse_sports_world_ocr(nodes, RUN, native_status="running")
        self.assertEqual((state.distance_m, state.elapsed_s, state.punched), (0, 2, 0))
        self.assertFalse(state.paused)

    def test_native_paused_accepts_metrics_without_an_ocr_resume_caption(self):
        state = parse_sports_world_ocr(metric_nodes(paused=True), RUN, native_status="paused")
        self.assertTrue(state.paused)
        self.assertEqual((state.distance_m, state.elapsed_s), (1250, 450))

    def test_native_evidence_never_supplies_missing_metrics_or_accepts_a_different_page(self):
        for missing in ("1.25", "公里", "00:07:30", "用时"):
            with self.subTest(missing=missing):
                nodes = [node for node in metric_nodes() if node.text != missing]
                self.assertIsNone(parse_sports_world_ocr(nodes, RUN, native_status="running"))
        self.assertIsNone(parse_sports_world_ocr(metric_nodes(), HOME, native_status="running"))
        self.assertIsNone(parse_sports_world_ocr(metric_nodes(), RUN, native_status="unknown"))

    def test_visible_ocr_controls_conflicting_with_native_status_are_rejected(self):
        self.assertIsNone(parse_sports_world_ocr(ocr_fixture(True), RUN, native_status="running"))
        self.assertIsNone(parse_sports_world_ocr(ocr_fixture(False), RUN, native_status="paused"))

    def test_all_zero_defaults_are_still_not_accepted_as_a_running_timer(self):
        nodes = [hit("00:00:00", 400, 600, 200, 50) if node.text == "00:00:02" else node
                 for node in metric_nodes(zero=True)]
        self.assertIsNone(parse_sports_world_ocr(nodes, RUN, native_status="running"))

    def test_native_random_run_requires_an_actual_checkpoint_counter(self):
        nodes = [node for node in metric_nodes() if node.text not in ("2/5", "已打卡")]
        self.assertIsNone(parse_sports_world_ocr(nodes, RUN, native_status="running"))
        self.assertIsNone(parse_sports_world_ocr([*nodes, hit("暂停", 450, 1000)], RUN))


class StartupReaderDiagnosticsTests(unittest.TestCase):
    def reader(self, **options):
        client = ViewReaderClient(**options)
        reader = SportsWorldReader(client, adb_path="offline-adb", serial="offline-startup")
        reader.diagnostic_dir = None
        reader._bounded_shell = Mock(side_effect=lambda *args, timeout: client.adb_shell(*args))
        reader.ui_nodes = Mock(side_effect=AssertionError("busy recording must not wait for UIAutomator"))
        reader.ocr_nodes = Mock(return_value=metric_nodes(zero=True))
        return reader, client

    def test_real_reader_uses_verified_native_control_state_instead_of_ocr_button_text(self):
        reader, client = self.reader(expanded=True)
        state = reader.read_state()
        self.assertEqual((state.distance_m, state.elapsed_s), (0, 2))
        self.assertIsNone(reader.last_read_issue)
        self.assertEqual(client.actions, [])

    def test_incomplete_metrics_report_the_missing_field_without_faking_a_value(self):
        reader, client = self.reader(expanded=True)
        reader.ocr_nodes.return_value = [node for node in metric_nodes() if node.text != "用时"]
        self.assertIsNone(reader.read_state())
        self.assertIn("用时", reader.last_read_issue)
        self.assertEqual(client.actions, [])

    def test_random_run_missing_count_does_not_invent_a_zero_count_on_startup(self):
        reader, client = self.reader(expanded=True)
        reader.ocr_nodes.return_value = [node for node in metric_nodes() if node.text != "2/5"]
        self.assertIsNone(reader.read_state())
        self.assertIn("打卡计数", reader.last_read_issue)
        self.assertEqual(client.actions, [])

    def test_xml_fallback_cannot_turn_an_unread_counter_into_zero_either(self):
        reader, client = self.reader(expanded=True)
        reader._run_views = Mock(return_value=RunViewState())
        fields = run_fields()
        del fields["run_sequence_five_number"]
        reader.ui_nodes = Mock(return_value=parse_ui_xml(hierarchy(fields)))
        reader.ocr_nodes.return_value = [node for node in ocr_fixture() if node.text != "2/5"]
        self.assertIsNone(reader.read_state())
        self.assertIn("打卡计数", reader.last_read_issue)
        self.assertEqual(client.actions, [])

    def test_unknown_native_state_and_failed_panel_expansion_have_distinct_reasons(self):
        reader, _ = self.reader()
        reader._run_views = Mock(return_value=parse_run_view_state(run_view_dump(countdown=True)))
        self.assertIsNone(reader.read_state())
        self.assertIn("原生记录状态", reader.last_read_issue)
        reader.ocr_nodes.assert_not_called()
        reader, _ = self.reader()
        reader._move_panel = Mock(return_value=False)
        self.assertIsNone(reader.read_state())
        self.assertIn("面板展开", reader.last_read_issue)
        reader.ocr_nodes.assert_not_called()

    def test_transient_adb_failure_can_retry_then_clear_its_diagnostic(self):
        reader, client = self.reader(expanded=True)
        reader._run_views = Mock(side_effect=[subprocess.TimeoutExpired("offline-dumpsys", 1),
                                             parse_run_view_state(run_view_dump(expanded=True)),
                                             parse_run_view_state(run_view_dump(expanded=True))])
        self.assertIsNone(reader.read_state())
        self.assertIn("读取跑步界面失败", reader.last_read_issue)
        self.assertIsNotNone(reader.read_state())
        self.assertIsNone(reader.last_read_issue)
        self.assertEqual(client.actions, [])

    def test_pause_during_captionless_ocr_still_discards_the_previous_frame(self):
        reader, client = self.reader(expanded=True)

        def capture_then_pause():
            client.status = "paused"
            return metric_nodes()

        reader.ocr_nodes.side_effect = capture_then_pause
        self.assertIsNone(reader.read_state())
        self.assertIn("状态发生变化", reader.last_read_issue)
        self.assertEqual(client.actions, [])


if __name__ == "__main__":
    unittest.main()
