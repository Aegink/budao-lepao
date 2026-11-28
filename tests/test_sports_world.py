"""Offline fixtures derived from APK resource names, not captured app screens."""
import unittest
from unittest.mock import Mock, patch
from xml.sax.saxutils import escape

from app_profiles import SPORTS_WORLD
from sports_world import (
    UIElement, SportsWorldController, SportsWorldReader, parse_run_view_state,
    parse_sports_world_xml, parse_sports_world_ocr, parse_ui_xml,
)


PACKAGE = SPORTS_WORLD.package
RUN = PACKAGE + "/.mvi.run.RunRandomActivity"
HOME = PACKAGE + "/.mvi.home.HomeActivity"
RESULT = PACKAGE + "/.mvi.run.RunHistoryDetailActivity"
LOGIN = PACKAGE + "/.mvi.login.LoginActivity"


def hierarchy(fields, package=PACKAGE):
    return '<hierarchy>' + ''.join(
        '<node package="%s" resource-id="%s:id/%s" text="%s" bounds="[10,20][110,120]" enabled="true" />'
        % (package, package, name, escape(text, {'"': '&quot;'}))
        for name, text in fields.items()) + '</hierarchy>'


def run_fields(paused=False):
    return {
        "tvValidDistance2": "1.25", "tvValidTime": "00:07:30",
        "run_sequence_five_number": "2/5", "run_random_five_number": "1/1",
        "run_keep" if paused else "run_pause": "",
        "pass_icon_tip": "图书馆（距您26.4米）", "next_pass_tip": "下一点位",
    }


def hit(text, x, y, width=100, height=30):
    return UIElement(text, bounds=(x, y, x + width, y + height))


def ocr_fixture(paused=False):
    # Box positions are synthetic parser inputs; they are not screenshots.
    return [hit("1.25", 100, 400, 180, 70), hit("公里", 140, 480),
            hit("00:07:30", 400, 600, 200, 50), hit("用时", 440, 660),
            hit("06'00''", 100, 600), hit("平均配速", 100, 660),
            hit("2/5", 800, 150), hit("已打卡", 800, 200),
            hit("1/1", 650, 150), hit("必经点", 650, 200),
            hit("继续" if paused else "暂停", 450, 1000),
            hit("图书馆（距您26.4米）", 200, 100, 400)]


class ParsingTests(unittest.TestCase):
    def test_zero_time_paused_record_is_not_a_countdown(self):
        fields = run_fields(True)
        fields.update(tvValidDistance2="0", tvValidTime="00:00:00")
        state = parse_sports_world_xml(hierarchy(fields), RUN)
        self.assertTrue(state.paused)
        self.assertEqual((state.distance_m, state.elapsed_s), (0, 0))
    def test_native_expanded_metrics_and_checkpoint(self):
        state = parse_sports_world_xml(hierarchy(run_fields()), RUN)
        self.assertEqual((state.distance_m, state.elapsed_s, state.punched), (1250, 450, 2))
        self.assertEqual((state.cp_name, state.cp_dist_m), ("图书馆", 26.4))
        self.assertEqual((state.mandatory_punched, state.mandatory_total), (1, 1))
        self.assertFalse(state.paused)

    def test_native_custom_resume_id_without_text_marks_paused(self):
        self.assertTrue(parse_sports_world_xml(hierarchy(run_fields(True)), RUN).paused)

    def test_login_home_result_and_unknown_activity_are_not_run_states(self):
        for top in (LOGIN, HOME, RESULT, RUN + "Extra", "", "com.other/.RunRandomActivity"):
            with self.subTest(top=top):
                self.assertIsNone(parse_sports_world_xml(hierarchy(run_fields()), top))

    def test_countdown_defaults_are_not_a_running_record(self):
        fields = run_fields()
        fields.update(tvValidDistance2="0", tvValidTime="00:00:00")
        self.assertIsNone(parse_sports_world_xml(hierarchy(fields), RUN))

    def test_compact_view_cannot_invent_elapsed_time(self):
        fields = {"tvValidDistance": "1.25", "tvSpeed": "06'00''", "run_pause": ""}
        self.assertIsNone(parse_sports_world_xml(hierarchy(fields), RUN))

    def test_mandatory_point_count_does_not_fulfill_five_point_route(self):
        fields = run_fields()
        del fields["run_sequence_five_number"]
        state = parse_sports_world_xml(hierarchy(fields), RUN)
        self.assertEqual(state.punched, 0)
        self.assertEqual((state.mandatory_punched, state.mandatory_total), (1, 1))

    def test_native_mandatory_fraction_zero_complete_missing_and_invalid(self):
        cases = [("0/1", (0, 1)), ("1/1", (1, 1)), (None, (None, None)),
                 ("2/1", (None, None)), ("1/0", (None, None)), ("已完成", (None, None))]
        for value, expected in cases:
            with self.subTest(value=value):
                fields = run_fields()
                if value is None:
                    del fields["run_random_five_number"]
                else:
                    fields["run_random_five_number"] = value
                state = parse_sports_world_xml(hierarchy(fields), RUN)
                self.assertEqual((state.mandatory_punched, state.mandatory_total), expected)
                self.assertEqual(state.punched, 2)

    def test_missing_checkpoint_distance_stays_unknown(self):
        fields = run_fields()
        fields["pass_icon_tip"] = "图书馆"
        state = parse_sports_world_xml(hierarchy(fields), RUN)
        self.assertEqual(state.cp_name, "图书馆")
        self.assertIsNone(state.cp_dist_m)

    def test_other_package_nodes_and_bad_time_are_rejected(self):
        self.assertIsNone(parse_sports_world_xml(hierarchy(run_fields(), "com.other"), RUN))
        fields = run_fields()
        fields["tvValidTime"] = "00:99:99"
        self.assertIsNone(parse_sports_world_xml(hierarchy(fields), RUN))

    def test_ocr_associates_values_with_labels_and_not_other_numbers(self):
        state = parse_sports_world_ocr(ocr_fixture(), RUN)
        self.assertEqual((state.distance_m, state.elapsed_s, state.punched), (1250, 450, 2))
        self.assertAlmostEqual(state.cp_dist_m, 26.4)
        self.assertEqual((state.mandatory_punched, state.mandatory_total), (1, 1))

    def test_ocr_mandatory_fraction_is_separate_and_requires_its_label(self):
        for value, expected in (("0/1", (0, 1)), ("1/1", (1, 1)), ("2/1", (None, None))):
            with self.subTest(value=value):
                nodes = [hit(value, 650, 150) if n.text == "1/1" else n for n in ocr_fixture()]
                state = parse_sports_world_ocr(nodes, RUN)
                self.assertEqual((state.mandatory_punched, state.mandatory_total), expected)
                self.assertEqual(state.punched, 2)
        nodes = [n for n in ocr_fixture() if n.text not in ("必经点", "1/1")]
        state = parse_sports_world_ocr(nodes, RUN)
        self.assertEqual((state.mandatory_punched, state.mandatory_total), (None, None))

    def test_ocr_random_route_and_transient_success_count_captions(self):
        for caption in ("途径点", "打卡成功"):
            with self.subTest(caption=caption):
                nodes = [hit(caption, 800, 200) if n.text == "已打卡" else n for n in ocr_fixture()]
                self.assertEqual(parse_sports_world_ocr(nodes, RUN).punched, 2)

    def test_ocr_paused_and_rejection_cases(self):
        self.assertTrue(parse_sports_world_ocr(ocr_fixture(True), RUN).paused)
        self.assertIsNone(parse_sports_world_ocr(ocr_fixture(), LOGIN))
        without_time_label = [n for n in ocr_fixture() if n.text != "用时"]
        self.assertIsNone(parse_sports_world_ocr(without_time_label, RUN))

    def test_hidden_control_does_not_mark_a_running_state(self):
        xml = hierarchy(run_fields()).replace('text="" bounds=', 'visible-to-user="false" text="" bounds=')
        self.assertIsNone(parse_sports_world_xml(xml, RUN))


class FakeReader:
    def __init__(self, stage="running", uploaded=True, invalid=False):
        self.stage, self.uploaded, self.invalid = stage, uploaded, invalid

    def top_activity(self, timeout=None):
        return {"running": RUN, "paused": RUN, "ready": HOME,
                "result": RESULT, "login": LOGIN}[self.stage]

    def ui_nodes(self):
        if self.stage in ("running", "paused"):
            fields = run_fields(self.stage == "paused")
            if self.stage == "paused":
                fields["run_finish"] = ""
            return parse_ui_xml(hierarchy(fields))
        if self.stage == "ready":
            return parse_ui_xml(hierarchy({"sport_type_start_btn": "", "img_start_btn": "", "tvTarget": "学校要求"}))
        text = "本次跑步里程太短，将无法保存，仍要结束吗？" if self.invalid else (
            "跑步已完成，成绩已上传" if self.uploaded else "运动详情")
        return [UIElement(text, bounds=(10, 20, 110, 120), package=PACKAGE)]

    def read_state(self):
        from sports_world import state_from_nodes
        return state_from_nodes(self.ui_nodes(), self.top_activity())

    def ocr_nodes(self):
        return []

    def recording_status(self, timeout=None):
        return self.stage if self.stage in ("running", "paused") else "unknown"

    def run_controls(self, timeout=None):
        fields = {"run_pause": ""} if self.stage == "running" else (
            {"run_keep": "", "run_finish": ""} if self.stage == "paused" else {})
        return parse_ui_xml(hierarchy(fields))

    def _bounded_shell(self, *args, timeout):
        return self.client.adb_shell(*args)


class FakeClient:
    def __init__(self, reader):
        self.reader, self.actions = reader, []
        reader.client = self

    def adb_shell(self, *args):
        self.actions.append(args)
        if args[:2] == ("input", "swipe"):
            self.reader.stage = "result"
        elif self.reader.stage == "ready":
            self.reader.stage = "running"
        elif self.reader.stage == "paused":
            self.reader.stage = "running"
        else:
            self.reader.stage = "paused"
        return ""


class ControllerTests(unittest.TestCase):
    def controller(self, **kwargs):
        reader = FakeReader(**kwargs)
        client = FakeClient(reader)
        controller = SportsWorldController(client, reader, log=lambda _: None)
        controller.ACTION_TIMEOUT_S = 0
        return controller, client

    def test_start_login_error_never_taps(self):
        controller, client = self.controller(stage="login")
        with self.assertRaisesRegex(RuntimeError, "登录"):
            controller.start()
        self.assertFalse(client.actions)

    def test_existing_record_is_not_started_again(self):
        controller, client = self.controller()
        self.assertIsNone(controller.start())  # Native confirmation carries no fabricated metrics.
        self.assertFalse(client.actions)

    def test_start_uses_actual_control_bounds(self):
        controller, client = self.controller(stage="ready")
        controller.ACTION_TIMEOUT_S = 1.0
        self.assertIsNone(controller.start())
        self.assertEqual(client.actions, [("input", "tap", "60", "70")])

    def test_start_rejects_disabled_go_even_with_enabled_parent(self):
        controller, client = self.controller(stage="ready")
        controller.reader.ui_nodes = lambda: [
            UIElement("学校要求", PACKAGE + ":id/tvTarget", (10, 20, 110, 120)),
            UIElement("", PACKAGE + ":id/sport_type_start_btn", (10, 20, 110, 120)),
            UIElement("", PACKAGE + ":id/img_start_btn", (10, 20, 110, 120), enabled=False),
            UIElement("跑步准备中", PACKAGE + ":id/tv_start_btn_state", (10, 20, 110, 120)),
        ]
        with self.assertRaisesRegex(RuntimeError, "准备完成"):
            controller.start()
        self.assertFalse(client.actions)

    def test_start_requires_campus_school_requirements(self):
        controller, client = self.controller(stage="ready")
        controller.reader.ui_nodes = lambda: parse_ui_xml(hierarchy({"sport_type_start_btn": "开始跑步", "img_start_btn": ""}))
        with self.assertRaisesRegex(RuntimeError, "手动选择校园跑"):
            controller.start()
        self.assertFalse(client.actions)

    def test_finish_requires_visible_uploaded_evidence(self):
        controller, client = self.controller()
        self.assertTrue(controller.finish())
        self.assertEqual(client.actions[0], ("input", "tap", "60", "70"))
        self.assertEqual(client.actions[1], ("input", "swipe", "60", "70", "60", "70", "2600"))

    def test_result_activity_alone_is_not_saved_confirmation(self):
        controller, client = self.controller(uploaded=False)
        with self.assertRaisesRegex(RuntimeError, "未确认"):
            controller.finish()
        self.assertEqual(len(client.actions), 2)

    def test_invalid_record_prompt_is_not_confirmed(self):
        controller, client = self.controller(invalid=True)
        with self.assertRaisesRegex(RuntimeError, "无法保存"):
            controller.finish()
        self.assertEqual(len(client.actions), 2)

    def test_finish_never_reads_ui_or_metrics_between_pause_and_hold(self):
        controller, client = self.controller()
        original_ui = controller.reader.ui_nodes

        def active_or_ended_ui():
            self.assertNotEqual(controller.reader.stage, "paused")
            return original_ui()

        controller.reader.ui_nodes = Mock(side_effect=active_or_ended_ui)
        controller.reader.ocr_nodes = Mock(side_effect=AssertionError("Pause phase must not OCR"))
        original_read = controller.reader.read_state
        controller.reader.read_state = Mock(side_effect=original_read)
        self.assertTrue(controller.finish())
        self.assertEqual(controller.reader.read_state.call_count, 1)
        self.assertEqual(len(client.actions), 2)
        controller.reader.ocr_nodes.assert_not_called()

    def test_already_paused_entry_is_rejected_before_slow_metrics(self):
        controller, client = self.controller(stage="paused")
        controller.reader.read_state = Mock(side_effect=AssertionError("No slow paused read"))
        with self.assertRaisesRegex(RuntimeError, "暂停时长未知"):
            controller.finish()
        self.assertEqual(client.actions, [])

    def test_finish_deadline_never_sends_a_late_hold(self):
        for delay in (17.0, 21.0):
            with self.subTest(delay=delay):
                controller, client = self.controller()
                clock = [100.0]
                controls = controller.reader.run_controls

                def delayed_controls(timeout=None):
                    result = controls(timeout)
                    if controller.reader.stage == "paused":
                        clock[0] += delay
                    return result

                controller.reader.run_controls = delayed_controls
                with patch("sports_world.time.monotonic", side_effect=lambda: clock[0]):
                    with self.assertRaisesRegex(RuntimeError, "剩余时间不足"):
                        controller.finish()
                self.assertEqual(client.actions, [("input", "tap", "60", "70")])

    def test_slow_active_metrics_do_not_consume_pause_budget(self):
        controller, client = self.controller()
        clock, actions = [100.0], []
        original_read = controller.reader.read_state

        def active_metrics():
            self.assertEqual(controller.reader.stage, "running")
            clock[0] += 12.0
            return original_read()

        def timed_action(*args, timeout):
            actions.append((args, clock[0], timeout))
            clock[0] += 2.6 if args[:2] == ("input", "swipe") else 0.25
            return client.adb_shell(*args)

        controller.reader.read_state = active_metrics
        controller.reader._bounded_shell = timed_action
        with patch("sports_world.time.monotonic", side_effect=lambda: clock[0]):
            self.assertTrue(controller.finish())
        self.assertEqual(len(actions), 2)
        self.assertGreaterEqual(actions[0][1], 112.0)
        self.assertLess(actions[1][1] - actions[0][1], controller.PAUSE_CONFIRM_TIMEOUT_S)
        self.assertLess(clock[0] - actions[0][1], controller.PAUSE_PHASE_TIMEOUT_S)
        self.assertGreaterEqual(actions[1][2], 2.6)

    def test_native_pause_confirmation_stops_after_four_seconds(self):
        controller, client = self.controller()
        clock = [100.0]
        status = controller.reader.recording_status
        controller.reader.recording_status = lambda timeout=None: (
            "unknown" if controller.reader.stage == "paused" else status(timeout))
        with patch("sports_world.time.monotonic", side_effect=lambda: clock[0]), patch(
                "sports_world.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            with self.assertRaisesRegex(RuntimeError, "4 秒"):
                controller.finish()
        self.assertLessEqual(clock[0], 104.01)
        self.assertEqual(client.actions, [("input", "tap", "60", "70")])

    def test_failed_hold_does_not_enter_slow_saved_confirmation(self):
        controller, client = self.controller()
        clock = [100.0]
        action = client.adb_shell

        def hold_without_leaving(*args):
            if args[:2] == ("input", "swipe"):
                client.actions.append(args)
                return ""
            return action(*args)

        client.adb_shell = hold_without_leaving
        original_ui = controller.reader.ui_nodes
        controller.reader.ui_nodes = Mock(side_effect=lambda: original_ui() if controller.reader.stage == "running" else
                                           self.fail("Paused record must not enter stable UI waits"))
        with patch("sports_world.time.monotonic", side_effect=lambda: clock[0]), patch(
                "sports_world.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            with self.assertRaisesRegex(RuntimeError, "离开跑步页"):
                controller.finish()
        self.assertLessEqual(clock[0], 102.01)
        self.assertEqual(len(client.actions), 2)


def run_view_dump(expanded=False, status="running", scale=1.0, resumed=True, countdown=False,
                  unmeasured=False, sheet_top=None):
    """Sanitized hierarchy geometry observed in the supplied live run capture.

    Text values/user identity are deliberately absent. Variant visibility and
    resized geometry are constructed inputs, rather than claimed captures.
    """
    def rect(left, top, right, bottom):
        return ",".join(map(str, (round(left * scale), round(top * scale)))) + "-" + ",".join(
            map(str, (round(right * scale), round(bottom * scale))))

    def view(depth, visibility, bounds, name="", cls="android.view.View"):
        resource = " #7f000000 app:id/" + name if name else ""
        return " " * depth + cls + "{fixture " + visibility + ".E...... ........ " + rect(*bounds) + resource + "}"

    width, height = round(1080 * scale), round(1920 * scale)
    top = (729 if expanded else 1611) if sheet_top is None else sheet_top
    pause, keep, finish, ll_pause, unlock = {
        "running": ("V", "G", "G", "G", "G"),
        "paused": ("I", "V", "V", "V", "G"),
        "locked": ("G", "G", "G", "G", "V"),
    }[status]
    lines = [
        "TASK null id=5 userId=0",
        "  ACTIVITY app.lawnchair/.LawnchairLauncher old pid=10",
        "      mResumed=false mStopped=true mFinished=false",
        "    View Hierarchy:",
        view(6, "V", (0, 0, 1080, 1920), "run_pause"),
        "TASK null id=6 userId=0",
        "  ACTIVITY " + RUN + " fixture pid=20",
        "      mResumed=" + str(resumed).lower() + " mStopped=false mFinished=false",
        "        mWindowVisibility=0",
        f"        mDisplayFrame=Rect(0, 0 - {width}, {height})",
        "    View Hierarchy:",
        view(6, "V", (0, 0, 1080, 1920)),
        view(8, "V", (0, 0, 1080, 1920), "run_fragment"),
        view(10, ll_pause, (43, 180, 1037, 300), "llPause"),
    ]
    if countdown:
        lines.append(view(10, "V", (400, 600, 680, 900), "run_count_down"))
    lines.extend([
        view(10, "V", (0, top, 1080, top + (1192 if expanded else 1029)), "bottom_sheet"),
        view(12, "V", (0, 0, 1080, 1192 if expanded else 1029)),
        view(14, "V" if expanded else "G", (0, 0, 0, 0) if unmeasured and not expanded else
             (0, 0, 1080, 1192), "maxInfo"),
        view(16, "V", (486, 15, 594, 30), "maxDrawer"),
        view(16, pause, (404, 840, 676, 1112), "run_pause"),
        view(16, keep, (130, 840, 402, 1112), "run_keep"),
        view(16, finish, (678, 840, 950, 1112), "run_finish"),
        view(16, unlock, (404, 840, 676, 1112), "run_unlock_view"),
        view(14, "G" if expanded else "V", (0, 0, 1080, 283), "mixInfo"),
        view(16, "V", (486, 15, 594, 30), "mixDrawer"),
    ])
    return "\n".join(lines)


class RunViewTests(unittest.TestCase):
    def test_collapsed_raw_pause_is_logical_state_not_tappable_control(self):
        state = parse_run_view_state(run_view_dump())
        self.assertEqual(state.status, "running")
        self.assertFalse(state.panel_expanded)
        self.assertEqual(state.bottom_sheet_bounds, (0, 1611, 1080, 2640))
        self.assertEqual(state.drag_handle_bounds, (486, 1626, 594, 1641))
        self.assertEqual(state.expanded_sheet_top, 728)
        self.assertIsNone(state.pause_bounds)
        self.assertIsNone(state.resume_bounds)
        self.assertIsNone(state.finish_bounds)

    def test_expanded_and_paused_combinations_are_classified(self):
        state = parse_run_view_state(run_view_dump(expanded=True, status="paused"))
        self.assertEqual(state.status, "paused")
        self.assertTrue(state.panel_expanded)
        self.assertEqual(state.drag_handle_bounds, (486, 744, 594, 759))
        self.assertIsNone(state.pause_bounds)
        self.assertEqual(state.resume_bounds, (130, 1569, 402, 1841))
        self.assertEqual(state.finish_bounds, (678, 1569, 950, 1841))

    def test_native_control_bounds_are_clipped_to_visible_ancestors(self):
        dump = run_view_dump(expanded=True).replace(
            "0,729-1080,1921 #7f000000 app:id/bottom_sheet", "0,729-1080,1729 #7f000000 app:id/bottom_sheet")
        self.assertEqual(parse_run_view_state(dump).pause_bounds, (404, 1569, 676, 1729))

    def test_locked_countdown_and_incomplete_controls_remain_unknown(self):
        self.assertEqual(parse_run_view_state(run_view_dump(status="locked")).status, "unknown")
        self.assertEqual(parse_run_view_state(run_view_dump(countdown=True)).status, "unknown")
        incomplete = run_view_dump().replace("app:id/llPause", "app:id/other")
        self.assertEqual(parse_run_view_state(incomplete).status, "unknown")

    def test_only_one_resumed_exact_sports_world_activity_is_eligible(self):
        self.assertEqual(parse_run_view_state(run_view_dump(resumed=False)).status, "unknown")
        foreign = run_view_dump().replace(RUN, "com.other/.mvi.run.RunRandomActivity")
        self.assertEqual(parse_run_view_state(foreign).status, "unknown")
        result = run_view_dump().replace(RUN, RESULT)
        self.assertEqual(parse_run_view_state(result).status, "unknown")
        two_resumed = run_view_dump().replace("mResumed=false mStopped=true", "mResumed=true mStopped=true")
        self.assertEqual(parse_run_view_state(two_resumed).status, "unknown")

    def test_hidden_ancestor_countdown_is_not_visible(self):
        hidden = run_view_dump()
        hidden += "\n" + " " * 10 + "android.view.View{hidden G.E...... ........ 0,0-100,100 app:id/hidden}\n"
        hidden += " " * 12 + "android.view.View{timer V.E...... ........ 0,0-100,100 app:id/run_count_down}"
        self.assertEqual(parse_run_view_state(hidden).status, "running")


class ViewReaderClient:
    def __init__(self, top=RUN, expanded=False, status="running", scale=1.0, unmeasured=False):
        self.top, self.expanded, self.status, self.scale = top, expanded, status, scale
        self.unmeasured = unmeasured
        self.actions = []
        self._adb_serial = "offline-test"

    def adb_shell(self, *args):
        if args == ("dumpsys", "activity", "activities"):
            return "topResumedActivity=ActivityRecord{test u0 " + self.top + " t1}"
        if args == ("dumpsys", "activity", "top"):
            return run_view_dump(self.expanded, self.status, self.scale,
                                 unmeasured=self.unmeasured).replace(RUN, self.top)
        if args[:2] == ("input", "swipe"):
            self.actions.append(args)
            self.expanded = int(args[3]) > int(args[5])
            return ""
        raise AssertionError("Unexpected command: " + repr(args))


class PanelReaderTests(unittest.TestCase):
    def reader(self, **kwargs):
        client = ViewReaderClient(**kwargs)
        reader = SportsWorldReader(client, adb_path="offline-adb", serial="offline-test")
        reader.diagnostic_dir = None
        reader._bounded_shell = Mock(side_effect=lambda *args, timeout: client.adb_shell(*args))
        reader.ui_nodes = Mock(side_effect=AssertionError("Busy run must not call UIAutomator"))
        reader.ocr_nodes = Mock(return_value=ocr_fixture(kwargs.get("status") == "paused"))
        return reader, client

    def test_busy_read_swipes_observed_header_and_skips_idle_dump(self):
        reader, client = self.reader()
        self.assertIsNotNone(reader.read_state())
        self.assertEqual(client.actions, [("input", "swipe", "540", "1656", "540", "480", "650")])
        self.assertTrue(reader.panel_is_expanded)
        reader.ui_nodes.assert_not_called()

    def test_collapse_uses_prior_measured_position_and_never_operate_buttons(self):
        reader, client = self.reader()
        reader.read_state()
        self.assertTrue(reader.collapse_panel())
        self.assertEqual(client.actions[-1], ("input", "swipe", "540", "774", "540", "1656", "650"))
        self.assertFalse(reader.panel_is_expanded)

    def test_scaled_geometry_does_not_reuse_1080_pixel_coordinates(self):
        reader, client = self.reader(scale=2 / 3)
        reader.read_state()
        self.assertEqual(client.actions, [("input", "swipe", "360", "1104", "360", "320", "650")])

    def test_collapsed_recording_status_never_expands_or_waits_for_idle(self):
        reader, client = self.reader()
        self.assertEqual(reader.recording_status(), "running")
        self.assertFalse(reader.panel_is_expanded)
        self.assertEqual(client.actions, [])

    def test_native_controls_never_expose_hidden_pause_button(self):
        reader, client = self.reader()
        self.assertEqual(reader.run_controls(), [])
        self.assertEqual(client.actions, [])
        reader.ui_nodes.assert_not_called()
        reader.ocr_nodes.assert_not_called()

    def test_bounded_native_controls_use_only_fast_dumpsys_reads(self):
        reader, client = self.reader(expanded=True, status="paused")
        reader._bounded_shell = Mock(side_effect=lambda *args, timeout: client.adb_shell(*args))
        controls = reader.run_controls(timeout=1.0)
        self.assertEqual({control.name for control in controls}, {"run_keep", "run_finish"})
        self.assertTrue(all(call.args[:2] == ("dumpsys", "activity") for call in reader._bounded_shell.call_args_list))
        reader.ui_nodes.assert_not_called()
        reader.ocr_nodes.assert_not_called()

    def test_activity_switch_before_drag_cancels_panel_action(self):
        reader, client = self.reader()
        reader.top_activity = Mock(side_effect=(RUN, HOME))
        self.assertIsNone(reader.read_state())
        self.assertEqual(client.actions, [])
        reader.ocr_nodes.assert_not_called()

    def test_pause_during_ocr_does_not_return_prior_running_state(self):
        reader, client = self.reader(expanded=True)

        def ocr_then_pause():
            client.status = "paused"
            return ocr_fixture()

        reader.ocr_nodes.side_effect = ocr_then_pause
        self.assertIsNone(reader.read_state())
        self.assertEqual(client.actions, [])

    def test_lock_before_drag_cancels_panel_action(self):
        reader, client = self.reader()
        reader._run_views = Mock(side_effect=(parse_run_view_state(run_view_dump()),
                                             parse_run_view_state(run_view_dump(status="locked"))))
        self.assertIsNone(reader.read_state())
        self.assertEqual(client.actions, [])
        reader.ocr_nodes.assert_not_called()

    def test_disabled_expansion_and_home_result_locked_pages_never_swipe(self):
        reader, client = self.reader()
        reader.expand_panel = False
        reader.read_state()
        self.assertEqual(client.actions, [])
        for top, status in ((HOME, "running"), (RESULT, "running"), (RUN, "locked")):
            with self.subTest(top=top, status=status):
                reader, client = self.reader(top=top, status=status)
                self.assertIsNone(reader.read_state())
                self.assertFalse(reader.collapse_panel())
                self.assertEqual(reader.recording_status(), "unknown")
                self.assertEqual(client.actions, [])


if __name__ == "__main__":
    unittest.main()
