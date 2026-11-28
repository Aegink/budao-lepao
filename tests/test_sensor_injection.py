"""Offline DI host lifecycle tests using real OS pipes, never ADB or an emulator."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from lepao.sensor_injection import (AndroidSensorFeeder, ARTIFACT_DIR, MAX_CADENCE,
                                    capability, parse_sensor_mode, validate_cadence)


class PipeHelper:
    def __init__(self, owner, token):
        self.owner, self.token = owner, token
        control_read, control_write = os.pipe()
        event_read, event_write = os.pipe()
        self.stdin = os.fdopen(control_write, "wb", buffering=0)
        self.stdout = os.fdopen(event_read, "rb", buffering=0)
        self._control_read, self._event_write = control_read, event_write
        self.code = None
        self.commands = []
        self._guard = threading.Lock()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def poll(self):
        return self.code

    def send(self, event, **values):
        message = {"protocol": 1, "token": self.token, "event": event, **values}
        os.write(self._event_write, (json.dumps(message) + "\n").encode())

    def finish(self, *, emit=True, restored=True, baseline=True, mode="NORMAL", cycles=0):
        with self._guard:
            if self.code is not None:
                return
            self.owner.mode = mode
            self.owner.result = {"protocol": 1, "token": self.token, "event": "stopped",
                                 "restored": restored, "mode": mode,
                                 "baseline_verified": baseline, "cycles": cycles}
            if emit:
                self.send("stopped", restored=restored, mode=mode, baseline_verified=baseline, cycles=cycles)
            self.code = 0
            os.close(self._event_write)

    def loop(self):
        self.owner.mode = "DATA_INJECTION"
        if self.owner.ready:
            self.send("ready", mode="DATA_INJECTION", watchdog=self.owner.watchdog)
        pending = b""
        try:
            while self.code is None:
                chunk = os.read(self._control_read, 256)
                if not chunk:
                    self.finish()
                    return
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    fields = line.decode().split()
                    self.commands.append(fields)
                    if fields[0] == "STOP":
                        if not self.owner.hang_stop:
                            self.finish(restored=self.owner.restore, baseline=self.owner.baseline,
                                        mode=self.owner.restore_mode)
                        return
                    if fields[0] == "PING":
                        continue
                    self.send("ack", id=int(fields[1]), ok=True,
                              command="WRONG" if self.owner.wrong_ack else fields[0])
        except (OSError, ValueError):
            pass
        finally:
            os.close(self._control_read)

    def close(self):
        if self.code is None:
            self.finish()
        for stream in (self.stdin, self.stdout):
            if not stream.closed:
                stream.close()
        self.thread.join(timeout=1)


class FakeADB:
    def __init__(self, *, mode="NORMAL", ready=True, watchdog=True, restore=True,
                 baseline=True, restore_mode="NORMAL", hang_stop=False, wrong_ack=False):
        self.mode, self.ready, self.watchdog = mode, ready, watchdog
        self.restore, self.baseline, self.restore_mode = restore, baseline, restore_mode
        self.hang_stop, self.wrong_ack = hang_stop, wrong_ack
        self.calls, self.children = [], []
        self.result = None

    def run(self, arguments, timeout):
        self.calls.append((list(arguments), timeout))
        if arguments[:3] == ["shell", "dumpsys", "sensorservice"]:
            return "Mode : " + self.mode + "\n\tOperating Mode: NORMAL\n"
        if arguments[:2] == ["shell", "cat"]:
            if self.result is None:
                raise RuntimeError("No session result yet")
            return json.dumps(self.result)
        return ""

    def spawn(self, arguments):
        self.calls.append((list(arguments), None))
        token = arguments[arguments.index("run") + 2]
        child = PipeHelper(self, token)
        self.children.append(child)
        return child

    def close(self):
        for child in self.children:
            child.close()


class AndroidSensorFeederTests(unittest.TestCase):
    def feeder(self, **options):
        transport = options.pop("transport", None) or FakeADB()
        self.addCleanup(transport.close)
        feeder = AndroidSensorFeeder(Mock(), transport=transport, stop_timeout=.8,
                                     logger=Mock(), **options)
        return feeder, transport

    def wait_for(self, predicate, timeout=1):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(predicate())

    def test_cadence_limits_reject_before_any_transport(self):
        for value in (None, True, False, 44, 201, 130.0, "130", float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AndroidSensorFeeder(Mock(), cadence=value, transport=Mock())
        for value in (45, 130, MAX_CADENCE):
            self.assertEqual(validate_cadence(value), value)
        for cycles in (0, -1, True, 8.0, 1001):
            with self.subTest(cycles=cycles), self.assertRaises(ValueError):
                AndroidSensorFeeder(Mock(), max_cycles=cycles)
        self.assertEqual(capability()["default_spm"], 130)
        self.assertEqual(capability()["sample_hz"], 50)

    def test_packaged_dex_hash_and_source_are_consistent_without_jdk(self):
        manifest = json.loads((ARTIFACT_DIR / "manifest.json").read_text())
        payload = (ARTIFACT_DIR / "classes.dex").read_bytes()
        source = Path(__file__).resolve().parents[1] / "tools/android_sensor_helper/SensorInjectionHelper.java"
        self.assertTrue(payload.startswith(b"dex\n"))
        self.assertEqual(hashlib.sha256(payload).hexdigest(), manifest["sha256"])
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), manifest["source_sha256"])
        self.assertEqual(manifest["min_sdk"], 31)

    def test_corrupt_artifact_never_reaches_device(self):
        with tempfile.TemporaryDirectory() as directory:
            dex = Path(directory) / "classes.dex"
            dex.write_bytes(b"dex\ncorrupt")
            (Path(directory) / "manifest.json").write_text(json.dumps({"protocol": 1, "sha256": "bad"}))
            transport = FakeADB()
            feeder = AndroidSensorFeeder(Mock(), transport=transport, artifact_dir=directory)
            with self.assertRaisesRegex(RuntimeError, "完整性"):
                feeder.start()
            self.assertEqual(transport.calls, [])

    def test_mode_parser_uses_global_mode_not_a_normal_client(self):
        self.assertEqual(parse_sensor_mode("Mode : DATA_INJECTION\n\tOperating Mode: NORMAL\n"), "DATA_INJECTION")
        with self.assertRaises(RuntimeError):
            parse_sensor_mode("\tOperating Mode: NORMAL\n")

    def test_real_global_mode_annotations_are_accepted_without_accepting_arbitrary_suffixes(self):
        for line, expected in (("Mode : DATA_INJECTION : com.android.shell\n", "DATA_INJECTION"),
                               ("Mode : DATA_INJECTION : com.android.shell\r\n", "DATA_INJECTION"),
                               ("Mode : RESTRICTED : android.hardware.cts\n", "RESTRICTED"),
                               ("Mode : NORMAL\n", "NORMAL")):
            with self.subTest(line=line):
                self.assertEqual(parse_sensor_mode(line), expected)
        for line in ("Mode : DATA_INJECTION :\n", "Mode : NORMAL garbage\n",
                     "Mode : DATA_INJECTION : com.android.shell : extra\n"):
            with self.subTest(line=line), self.assertRaises(RuntimeError):
                parse_sensor_mode(line)

    def test_existing_di_or_restricted_session_is_not_adopted_or_enabled(self):
        for mode in ("DATA_INJECTION", "RESTRICTED"):
            feeder, transport = self.feeder(transport=FakeADB(mode=mode))
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "拒绝接管"):
                feeder.start()
            feeder.stop()
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(transport.children, [])

    def test_start_controls_are_idempotent_and_stop_confirms_exit_mode_and_baseline(self):
        feeder, transport = self.feeder()
        feeder.pause()
        feeder.start()
        self.assertTrue(feeder.paused)
        self.assertTrue(feeder.is_alive())
        child = transport.children[0]
        feeder.pause()  # Already quiet, no command.
        feeder.resume()
        feeder.resume()
        feeder.set_cadence(130)
        feeder.set_cadence(200)
        feeder.pause()
        feeder.pause()
        feeder.stop()
        feeder.stop()
        self.assertTrue(feeder.finished)
        self.assertFalse(feeder.is_alive())
        self.assertIsNone(feeder.fatal_error)
        self.assertEqual([q[0] for q in child.commands if q[0] != "PING"],
                         ["RESUME", "CADENCE", "PAUSE", "STOP"])
        mode_reads = [q for q, _ in transport.calls if q[:3] == ["shell", "dumpsys", "sensorservice"]]
        self.assertEqual(len(mode_reads), 3)
        self.assertTrue(any("已恢复" in call.args[0] and "XYZ" in call.args[0]
                            for call in feeder.log.call_args_list))
        self.assertFalse(any("enable" in q for q, _ in transport.calls))

    def test_same_values_never_mask_fatal_error(self):
        feeder, transport = self.feeder()
        problem = RuntimeError("known failure")
        feeder._fail(problem)
        for action in (feeder.resume, feeder.pause, lambda: feeder.set_cadence(130)):
            with self.assertRaisesRegex(RuntimeError, "known failure"):
                action()
        self.assertEqual(transport.calls, [])

    def test_ready_without_independent_watchdog_is_rejected_and_restored(self):
        feeder, transport = self.feeder(transport=FakeADB(watchdog=False))
        with self.assertRaisesRegex(RuntimeError, "监护"):
            feeder.start()
        self.assertEqual(transport.mode, "NORMAL")
        self.assertTrue(feeder.finished)

    def test_bad_ack_stops_lease_and_failure_is_retained_after_verified_restore(self):
        feeder, transport = self.feeder(transport=FakeADB(wrong_ack=True))
        feeder.start()
        with self.assertRaisesRegex(RuntimeError, "未确认"):
            feeder.pause()
        self.assertTrue(feeder._heartbeat_stop.is_set())
        with self.assertRaisesRegex(RuntimeError, "已恢复 NORMAL"):
            feeder.stop()
        self.assertEqual(transport.mode, "NORMAL")

    def test_normal_mode_alone_is_not_baseline_restoration_evidence(self):
        feeder, transport = self.feeder(transport=FakeADB(baseline=False))
        feeder.start()
        with self.assertRaisesRegex(RuntimeError, "恢复失败"):
            feeder.stop()
        self.assertFalse(feeder.finished)
        self.assertIsNotNone(feeder.fatal_error)

    def test_stopped_event_does_not_substitute_for_fresh_normal_readback(self):
        feeder, transport = self.feeder()
        feeder.start()
        child = transport.children[0]
        child.finish()
        self.wait_for(lambda: feeder._result is not None)
        transport.mode = "DATA_INJECTION"  # A conflicting later observation wins.
        with self.assertRaisesRegex(RuntimeError, "NORMAL"):
            feeder.stop()
        self.assertFalse(feeder._finished)

    def test_stop_is_bounded_when_helper_does_not_exit(self):
        transport = FakeADB(hang_stop=True)
        self.addCleanup(transport.close)
        feeder = AndroidSensorFeeder(Mock(), transport=transport, stop_timeout=.12, logger=Mock())
        feeder.start()
        begun = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "期限内退出"):
            feeder.stop()
        self.assertLess(time.monotonic() - begun, .5)
        self.assertIsNotNone(feeder.fatal)
        self.assertTrue(any(q[:2] == ["shell", "touch"] for q, _ in transport.calls))
        calls_before = len(transport.calls)
        begun = time.monotonic()
        with self.assertRaises(RuntimeError) as second:
            feeder.stop()
        self.assertIs(second.exception, feeder._stop_error)
        self.assertLess(time.monotonic() - begun, .05)
        self.assertEqual(len(transport.calls), calls_before)
        self.assertFalse(feeder.finished)

    def test_failed_start_cleanup_budget_is_not_repeated_by_outer_finally(self):
        transport = FakeADB(watchdog=False, hang_stop=True)
        self.addCleanup(transport.close)
        feeder = AndroidSensorFeeder(Mock(), transport=transport, stop_timeout=.12, logger=Mock())
        with self.assertRaisesRegex(RuntimeError, "启动失败"):
            feeder.start()
        calls_before = len(transport.calls)
        begun = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "期限内退出") as again:
            feeder.stop()
        self.assertIs(again.exception, feeder._stop_error)
        self.assertLess(time.monotonic() - begun, .05)
        self.assertEqual(len(transport.calls), calls_before)

    def test_finite_completion_updates_cycles_but_does_not_claim_app_steps(self):
        feeder, transport = self.feeder(max_cycles=8)
        feeder.start()
        transport.children[0].send("status", cycles=7)
        transport.children[0].finish(cycles=8)
        self.wait_for(lambda: feeder.finished)
        self.assertEqual(feeder.steps, 8)
        feeder.stop()
        self.assertIsNone(feeder.fatal)

    def test_foreign_token_and_protocol_cannot_confirm_restoration(self):
        feeder, _ = self.feeder()
        # This exercises the actual raw-pipe JSON filter, not a direct _receive mock.
        feeder.start()
        child = feeder._process
        forged = {"protocol": 1, "token": "f" * 32, "event": "stopped", "restored": True,
                  "mode": "NORMAL", "baseline_verified": True}
        os.write(child._event_write, (json.dumps(forged) + "\n").encode())
        child.send("status", cycles=2)
        self.wait_for(lambda: feeder.steps == 2)
        self.assertIsNone(feeder._result)
        feeder.stop()

    def test_cancel_before_start_never_calls_device(self):
        feeder, transport = self.feeder(stop_requested=lambda: True)
        with self.assertRaises(KeyboardInterrupt):
            feeder.start()
        self.assertEqual(transport.calls, [])
        self.assertIsNone(feeder.fatal)

    def test_cancel_while_waiting_ready_restores_before_raising_interrupt(self):
        cancelled = threading.Event()
        feeder, transport = self.feeder(transport=FakeADB(ready=False), stop_requested=cancelled.is_set)
        timer = threading.Timer(.05, cancelled.set)
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaises(KeyboardInterrupt):
            feeder.start()
        self.assertTrue(feeder.finished)
        self.assertEqual(transport.mode, "NORMAL")
        self.assertIsNone(feeder.fatal)


if __name__ == "__main__":
    unittest.main()
