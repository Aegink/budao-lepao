"""Exact-APK dialog text/roles replayed without starting or ending any record."""
import unittest
from unittest.mock import Mock, patch

from app_profiles import SPORTS_WORLD
from campus_state import RunState
from sports_world import FinishPendingError, SportsWorldController, UIElement, _is_result


PACKAGE = SPORTS_WORLD.package
RUN = PACKAGE + "/.mvi.run.RunRandomActivity"
END = PACKAGE + "/.mvi.run.RunEndActivity"
HISTORY = PACKAGE + "/.mvi.run.RunHistoryDetailActivity"
HOME = PACKAGE + "/.mvi.home.HomeActivity"
COMPLETE = "恭喜完成上传后的数据我们将会存储，并提供给校方。"


def node(text, name, bounds=(100, 200, 980, 400), enabled=True):
    return UIElement(text, PACKAGE + ":id/" + name, bounds, enabled, PACKAGE)


def dialog(kind="random", *, content=COMPLETE):
    first = "确定" if kind == "random" else "继续跑步"
    second = "继续跑步" if kind == "random" else "结束并提交"
    return [node(content, "tv_content"),
            node(first, "tv_ui_confirm", (100, 1400, 980, 1500)),
            node(second, "tv_ui_cancel", (100, 1520, 980, 1620))]


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FinishReader:
    def __init__(self, clock, flow=("random", "end"), saved=True, content=COMPLETE):
        self.clock, self.flow, self.saved, self.content = clock, tuple(flow), saved, content
        self.stage = "running"
        self.actions, self.reads = [], []
        self.dialog_index = 0
        self.dialog_delay = 0.15
        self.after_dialog_read = None

    def top_activity(self, timeout=None):
        return END if self.stage == "end" else HISTORY if self.stage == "result" else HOME if self.stage == "home" else RUN

    def recording_status(self, timeout=None):
        return self.stage if self.stage in ("running", "paused") else "unknown"

    def read_state(self):
        self.reads.append(("metrics", self.stage))
        if self.stage != "running":
            raise AssertionError("Metrics must be read before pausing")
        return RunState(2050, 798, 4, control="暂停", mandatory_punched=1, mandatory_total=1)

    def run_controls(self, timeout=None):
        if self.stage == "running":
            return [node("", "run_pause", (400, 1500, 680, 1780))]
        if self.stage == "paused":
            return [node("", "run_finish", (700, 1500, 980, 1780))]
        return []

    def _bounded_shell(self, *args, timeout):
        self.actions.append((args, self.clock.now, timeout))
        if args[:2] == ("input", "swipe"):
            self.clock.now += 2.6
            self.stage = self.flow[0] if self.flow else "result"
        elif self.stage == "running":
            self.clock.now += 0.1
            self.stage = "paused"
        elif self.stage in ("random", "end"):
            expected_y = "1450" if self.stage == "random" else "1570"
            if args != ("input", "tap", "540", expected_y):
                raise AssertionError("Wrong dialog role was clicked: " + repr(args))
            self.dialog_index += 1
            self.stage = self.flow[self.dialog_index] if self.dialog_index < len(self.flow) else "result"
        return ""

    def finish_dialog_nodes(self, timeout=2):
        self.reads.append(("dialog", self.stage))
        self.clock.now += self.dialog_delay
        result = dialog(self.stage, content=self.content) if self.stage in ("random", "end") else []
        if self.after_dialog_read:
            self.after_dialog_read()
        return result

    def ui_nodes(self):
        self.reads.append(("ui", self.stage))
        if self.stage in ("running", "paused"):
            raise AssertionError("Do not enter the slow UI path while paused")
        return [node("跑步记录已保存" if self.saved else "运动详情", "tv_content")]

    def ocr_nodes(self):
        self.reads.append(("ocr", self.stage))
        if self.stage in ("running", "paused"):
            raise AssertionError("Do not OCR while paused")
        return []


class FinishDialogMatcherTests(unittest.TestCase):
    def test_pictured_horizontal_sheet_with_privacy_link_and_split_body(self):
        nodes = [UIElement("提示", bounds=(20, 1100, 100, 1150)),
                 UIElement("恭喜", bounds=(20, 1200, 100, 1240)),
                 UIElement("完成上传后的数据我们将会存储，并提供给校方。", bounds=(100, 1200, 900, 1280)),
                 UIElement("《隐私政策》", bounds=(400, 1450, 680, 1490)),
                 UIElement("继续跑步", bounds=(100, 1700, 440, 1800)),
                 UIElement("确定", bounds=(640, 1700, 980, 1800))]
        self.assertEqual(SportsWorldController._finish_confirmation(RUN, nodes).text, "确定")
        self.assertFalse(SportsWorldController._success(nodes))
    def test_completed_random_dialog_uses_confirm_and_end_dialog_uses_cancel_slot(self):
        self.assertEqual(SportsWorldController._finish_confirmation(RUN, dialog()).name, "tv_ui_confirm")
        self.assertEqual(SportsWorldController._finish_confirmation(END, dialog("end")).name, "tv_ui_cancel")
        self.assertFalse(_is_result(END))
        self.assertTrue(_is_result(HISTORY))

    def test_explicit_end_and_submit_question_requires_its_run_context(self):
        nodes = dialog("end", content="是否结束本次跑步并提交记录？")
        self.assertEqual(SportsWorldController._finish_confirmation(RUN, nodes).text, "结束并提交")
        self.assertIsNone(SportsWorldController._finish_confirmation(HOME, nodes))

    def test_generic_confirm_privacy_and_unfinished_dialogs_never_match(self):
        for content in ("是否开启运动权限？", "确定提交隐私协议？", "未完成提醒：本次跑步还未完成，是否确定提交？",
                        "本次跑步有效时长未达标，将无法计算成绩，仍要结束吗？", "恭喜完成，但成绩无效"):
            with self.subTest(content=content):
                self.assertIsNone(SportsWorldController._finish_confirmation(RUN, dialog(content=content)))
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, [node("确定", "tv_ui_confirm")]))

    def test_ambiguous_disabled_foreign_or_resume_only_controls_never_match(self):
        nodes = dialog()
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, [nodes[0], nodes[2]]))
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, [*nodes, nodes[1]]))
        disabled = [nodes[0], node("确定", "tv_ui_confirm", nodes[1].bounds, enabled=False), nodes[2]]
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, disabled))
        foreign = [nodes[0], UIElement("确定", "com.other:id/tv_ui_confirm", nodes[1].bounds), nodes[2]]
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, foreign))

    def test_completion_question_alone_is_not_submission_success(self):
        self.assertFalse(SportsWorldController._success(dialog()))
        self.assertTrue(SportsWorldController._success([node("跑步记录已提交", "tv_content")]))

    def test_exact_native_button_roles_and_opposite_continue_id_are_required(self):
        random = dialog()
        swapped = [random[0], node("确定", "tv_ui_cancel", random[1].bounds),
                   node("继续跑步", "tv_ui_confirm", random[2].bounds)]
        self.assertIsNone(SportsWorldController._finish_confirmation(RUN, swapped))
        end = dialog("end")
        swapped = [end[0], node("结束并提交", "tv_ui_confirm", end[2].bounds),
                   node("继续跑步", "tv_ui_cancel", end[1].bounds)]
        self.assertIsNone(SportsWorldController._finish_confirmation(END, swapped))


class FinishDialogFlowTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.clock_patch = patch("sports_world.time.monotonic", self.clock.monotonic)
        self.sleep_patch = patch("sports_world.time.sleep", self.clock.sleep)
        self.clock_patch.start()
        self.sleep_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    def controller(self, **kwargs):
        reader = FinishReader(self.clock, **kwargs)
        controller = SportsWorldController(Mock(), reader, log=lambda _: None)
        controller.ACTION_TIMEOUT_S = 1
        return controller, reader

    def test_hold_then_same_activity_confirm_then_end_submit_then_saved(self):
        controller, reader = self.controller()
        self.assertTrue(controller.finish())
        self.assertEqual(len(reader.actions), 4)
        self.assertEqual(reader.actions[1][0][:2], ("input", "swipe"))
        self.assertEqual(reader.actions[2][0], ("input", "tap", "540", "1450"))
        self.assertEqual(reader.actions[3][0], ("input", "tap", "540", "1570"))
        self.assertLess(reader.actions[-1][1] - reader.actions[0][1], controller.PAUSE_PHASE_TIMEOUT_S)
        self.assertEqual([kind for kind, stage in reader.reads if stage == "paused"], [])

    def test_pictured_position_reader_bypasses_busy_dump_and_waits_for_real_exit(self):
        controller, reader = self.controller(flow=("random",))
        reader.finish_position_nodes = lambda timeout: [UIElement(n.text, bounds=n.bounds) for n in dialog()]
        reader.finish_dialog_nodes = Mock(side_effect=AssertionError("No idle wait for the pictured sheet"))
        self.assertTrue(controller.finish())
        self.assertEqual(reader.actions[2][0], ("input", "tap", "540", "1450"))
        self.assertEqual(reader.stage, "result")

    def test_position_and_later_native_reads_share_one_confirmation_tap(self):
        controller, reader = self.controller(flow=("random",))
        reader.finish_position_nodes = lambda timeout: [UIElement(n.text, bounds=n.bounds) for n in dialog()]
        original = reader._bounded_shell
        def stay_on_same_sheet(*args, timeout):
            if reader.stage == "random" and args[:2] == ("input", "tap"):
                reader.actions.append((args, self.clock.now, timeout))
                return ""
            return original(*args, timeout=timeout)
        reader._bounded_shell = stay_on_same_sheet
        with self.assertRaisesRegex(RuntimeError, "未确认离开") as caught:
            controller.finish()
        self.assertNotIsInstance(caught.exception, FinishPendingError)
        self.assertEqual(len(reader.actions), 3)
        self.assertIn("不会重复点击", str(caught.exception))

    def test_partial_ocr_context_does_not_hide_a_valid_native_confirmation(self):
        controller, reader = self.controller(flow=("random",))
        reader.finish_position_nodes = lambda timeout: [UIElement("确定", bounds=(100, 1400, 980, 1500)),
                                                         UIElement("继续跑步", bounds=(100, 1520, 980, 1620))]
        self.assertTrue(controller.finish())
        self.assertEqual(len(reader.actions), 3)

    def test_confirmed_history_exit_without_saved_evidence_is_pending(self):
        controller, reader = self.controller(flow=("random",), saved=False)
        with self.assertRaisesRegex(FinishPendingError, "记录已结束，提交待核对"):
            controller.finish()
        self.assertEqual(reader.stage, "result")
        self.assertEqual(len(reader.actions), 3)

    def test_unfinished_prompt_is_not_forcibly_submitted_or_called_pending(self):
        controller, reader = self.controller(content="未完成提醒：本次跑步还未完成，是否确定提交？")
        with self.assertRaises(RuntimeError) as caught:
            controller.finish()
        self.assertNotIsInstance(caught.exception, FinishPendingError)
        self.assertIn("未点击强行提交", str(caught.exception))
        self.assertEqual(len(reader.actions), 2)

    def test_same_recording_page_after_confirm_is_not_mistaken_for_pending(self):
        controller, reader = self.controller(flow=("random",))
        original = reader._bounded_shell

        def stay_on_dialog(*args, timeout):
            if reader.stage == "random" and args[:2] == ("input", "tap"):
                reader.actions.append((args, self.clock.now, timeout))
                return ""
            return original(*args, timeout=timeout)

        reader._bounded_shell = stay_on_dialog
        with self.assertRaisesRegex(RuntimeError, "未确认离开") as caught:
            controller.finish()
        self.assertNotIsInstance(caught.exception, FinishPendingError)
        self.assertEqual(len(reader.actions), 3)  # The same dialog is never clicked twice.

    def test_generic_confirm_dialog_never_gets_an_action(self):
        controller, reader = self.controller(content="是否开启运动权限？")
        with self.assertRaises(RuntimeError):
            controller.finish()
        self.assertEqual(len(reader.actions), 2)

    def test_a_late_dialog_read_cannot_send_confirmation_after_pause_budget(self):
        controller, reader = self.controller()
        reader.dialog_delay = 18
        with self.assertRaisesRegex(RuntimeError, "剩余时间不足"):
            controller.finish()
        self.assertEqual(len(reader.actions), 2)

    def test_cancel_or_activity_change_between_read_and_confirm_prevents_tap(self):
        for kind in ("cancel", "page"):
            with self.subTest(kind=kind):
                controller, reader = self.controller()
                stopped = [False]
                if kind == "cancel":
                    controller.stop_requested = lambda: stopped[0]
                    reader.after_dialog_read = lambda: stopped.__setitem__(0, True)
                    error = KeyboardInterrupt
                else:
                    reader.after_dialog_read = lambda: setattr(reader, "stage", "home")
                    error = RuntimeError
                with self.assertRaises(error):
                    controller.finish()
                self.assertEqual(len(reader.actions), 2)

    def test_run_end_activity_without_real_exit_is_not_a_terminal_saved_page(self):
        controller, reader = self.controller(flow=("end",))
        original = reader._bounded_shell

        def remain_at_end(*args, timeout):
            if reader.stage == "end" and args[:2] == ("input", "tap"):
                reader.actions.append((args, self.clock.now, timeout))
                return ""
            return original(*args, timeout=timeout)

        reader._bounded_shell = remain_at_end
        with self.assertRaises(RuntimeError) as caught:
            controller.finish()
        self.assertNotIsInstance(caught.exception, FinishPendingError)
        self.assertIn("未确认离开", str(caught.exception))

    def test_returning_from_a_terminal_page_to_run_or_run_end_never_becomes_pending(self):
        for next_stage in ("running", "end"):
            with self.subTest(next_stage=next_stage):
                controller, reader = self.controller(flow=(), saved=False)
                original = reader.ui_nodes

                def ui_then_new_record():
                    result = original()
                    reader.stage = next_stage
                    return result

                reader.ui_nodes = ui_then_new_record
                with self.assertRaises(RuntimeError) as caught:
                    controller.finish()
                self.assertNotIsInstance(caught.exception, FinishPendingError)
                self.assertIn("重新进入", str(caught.exception))
                self.assertEqual(len(reader.actions), 2)

    def test_generic_history_detail_save_button_is_not_a_record_submission_control(self):
        controller, reader = self.controller(flow=("random",), saved=False)
        original = reader.ui_nodes
        reader.ui_nodes = lambda: [*original(), node("保存", "save_image")]
        with self.assertRaises(FinishPendingError):
            controller.finish()
        self.assertEqual(len(reader.actions), 3)


if __name__ == "__main__":
    unittest.main()
