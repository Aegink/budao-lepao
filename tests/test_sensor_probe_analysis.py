"""Independent sensor events, never HTTP acknowledgements, prove a waveform."""
import contextlib
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tools.analyze_sensor_probe import _pulse_segments, analyze_capture, load_csv, main


class SensorProbeAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.csv = self.folder / "accelerometer.csv"
        self.ready = 12_000_000_000
        self.offset = 120
        self.period = 60 / 130
        self.onsets = [1.2 + index * self.period for index in range(8)]
        self.stop = self.onsets[-1] + .18
        self.metadata = {
            "clock_offset_ns": self.offset,
            "phases": [
                {"name": "静止基线", "kind": "baseline", "start_s": 0, "end_s": 1},
                {"name": "130次幅值输入", "kind": "stimulus", "start_s": 1.1,
                 "end_s": 7, "target_spm": 130, "request_count": 8,
                 "http_success_count": 8, "stop_s": self.stop},
                {"name": "静止恢复", "kind": "recovery", "start_s": self.stop, "end_s": 7},
            ],
        }

    def write_capture(self, waveform=None, *, onsets=None, skip_times=(), sample_hz=100, receipt=None):
        selected = self.onsets if onsets is None else onsets
        lines = ["READY,%d" % self.ready]
        for index in range(7 * sample_hz + 1):
            stamp = index / sample_hz
            if any(start <= stamp <= end for start, end in skip_times):
                continue
            if waveform:
                xyz = waveform(stamp)
            else:
                magnitude = 9.8
                for onset in selected:
                    phase = stamp - onset
                    if 0 <= phase < .16:
                        magnitude += 6 * math.sin(math.pi * phase / .16)
                xyz = (0, magnitude, 0)
            row = "%d,%.10f,%.10f,%.10f" % (
                self.ready + self.offset + round(stamp * 1e9), *xyz)
            if receipt is not None:
                row += ",%d" % (self.ready + round(receipt(stamp) * 1e9))
            lines.append(row)
        self.csv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def stimulus(self, report):
        return next(phase for phase in report["phases"] if phase["kind"] == "stimulus")

    def test_130_multisample_amplitude_cycles_and_recovery(self):
        self.write_capture()
        report = analyze_capture(self.csv, self.metadata)
        phase = self.stimulus(report)
        self.assertTrue(report["overall_pass"])
        self.assertTrue(report["offline_only"])
        self.assertEqual(report["clock_offset_ns"], 120)
        self.assertAlmostEqual(report["sample_hz"], 100)
        self.assertAlmostEqual(report["event_intervals_s"]["median"], .01)
        self.assertEqual(phase["pulse_count"], 8)
        self.assertEqual(phase["complete_periods"], 7)
        self.assertAlmostEqual(phase["observed_spm_mean_period"], 130, delta=1)
        self.assertGreater(phase["magnitude_range"], 5.9)
        self.assertTrue(all(pulse["high_samples"] >= 2 and pulse["rising_steps"] >= 2
                            and pulse["falling_steps"] >= 2 for pulse in phase["pulses"]))
        self.assertTrue(phase["baseline_restoration"]["xyz_restored"])
        self.assertTrue(phase["baseline_restoration"]["magnitude_restored"])
        self.assertGreaterEqual(phase["baseline_restoration"]["quiet_tail_s"], 1)
        self.assertFalse(report["absolute_delivery_latency_measured"])
        self.assertEqual(report["timing_verification"], "event_time_only")
        self.assertFalse(report["receipt_timing"]["available"])
        self.assertEqual(phase["receipt_timing"]["status"], "unverified")

    def test_actual_50hz_delivery_verifies_130_on_both_clocks(self):
        self.write_capture(sample_hz=50, receipt=lambda stamp: stamp + .002)
        report = analyze_capture(self.csv, self.metadata)
        phase = self.stimulus(report)
        timing = phase["receipt_timing"]
        self.assertTrue(report["overall_pass"])
        self.assertEqual(report["timing_verification"], "event_and_receipt")
        self.assertTrue(report["receipt_timing"]["verified"])
        self.assertEqual(phase["pulse_count"], 8)
        self.assertAlmostEqual(report["sample_hz"], 50)
        self.assertAlmostEqual(timing["sample_hz"], 50)
        self.assertAlmostEqual(timing["peak_spm_mean_period"], 130, delta=1)
        self.assertTrue(phase["checks"]["receipt_clock_verified"])
        for pulse, received_peak in zip(phase["pulses"], timing["peak_times_s"]):
            self.assertAlmostEqual(received_peak, pulse["peak_s"] + .002)
        self.assertEqual(len(timing["peak_intervals_s"]), 7)

    def test_invented_event_130_cannot_hide_batched_or_slow_receipt(self):
        for name, receipt in (("single_batch", lambda stamp: 1),
                              ("slow_delivery", lambda stamp: stamp * 2 + .002)):
            with self.subTest(name=name):
                self.write_capture(sample_hz=50, receipt=receipt)
                report = analyze_capture(self.csv, self.metadata)
                phase = self.stimulus(report)
                self.assertTrue(phase["checks"]["mean_rate_near_target"])
                self.assertTrue(phase["checks"]["median_rate_near_target"])
                self.assertEqual(phase["pulse_count"], 8)
                self.assertFalse(report["overall_pass"])
                self.assertEqual(report["timing_verification"], "receipt_failed")
                self.assertEqual(phase["receipt_timing"]["status"], "failed")
                self.assertFalse(phase["checks"]["receipt_clock_verified"])
                self.assertFalse(phase["receipt_timing"]["checks"]["peak_mean_rate_near_target"])

    def test_receipt_must_not_decrease_and_columns_cannot_be_mixed(self):
        for content in ("READY,1\n10,0,9.8,0,15\n11,0,9.8,0,14\n",
                        "READY,1\n10,0,9.8,0,15\n11,0,9.8,0\n",
                        "READY,1\n10,0,9.8,0\n11,0,9.8,0,15\n"):
            with self.subTest(content=content):
                self.csv.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_csv(self.csv)

    def test_nominal_40ms_low_hold_allows_only_small_scheduling_jitter(self):
        for hold, expected_pulses in ((.0399, 2), (.030, 1), (.020, 1)):
            with self.subTest(low_hold_s=hold):
                times_magnitudes = [(0, 9.8), (.01, 14), (.02, 16), (.27, 14),
                                    (.29, 9.8), (.29 + hold / 2, 9.8), (.29 + hold, 9.8),
                                    (.291 + hold, 14), (.301 + hold, 16),
                                    (.311 + hold, 9.8), (.331 + hold, 9.8), (.351 + hold, 9.8)]
                events = [(stamp, magnitude, (0, magnitude, 0)) for stamp, magnitude in times_magnitudes]
                pulses, unfinished, rejected = _pulse_segments(events, 11.8, 10.3)
                self.assertEqual(len(pulses), expected_pulses)
                self.assertFalse(unfinished)
                self.assertEqual(rejected, 0)

    def test_direction_changes_at_constant_gravity_are_not_amplitude_pulses(self):
        def rotation(stamp):
            angle = (stamp - 1.1) * 2 * math.pi / self.period if 1.1 <= stamp <= self.stop else 0
            return 9.8 * math.sin(angle), 9.8 * math.cos(angle), 0

        self.write_capture(rotation)
        phase = self.stimulus(analyze_capture(self.csv, self.metadata))
        self.assertEqual(phase["classification"], "direction_only")
        self.assertLess(phase["magnitude_range"], 1e-8)
        self.assertGreater(phase["max_angle_from_baseline_degrees"], 170)
        self.assertEqual(phase["pulse_count"], 0)
        self.assertFalse(phase["passed"])
        self.assertEqual(phase["http_success_count"], 8)

    def test_half_delivered_http_success_is_not_130(self):
        self.write_capture(onsets=self.onsets[::2])
        phase = self.stimulus(analyze_capture(self.csv, self.metadata))
        self.assertEqual(phase["http_success_count"], 8)
        self.assertEqual(phase["pulse_count"], 4)
        self.assertEqual(phase["waveforms_per_request"], .5)
        self.assertAlmostEqual(phase["observed_spm_mean_period"], 65, delta=.5)
        self.assertEqual(phase["estimated_missing_cycles"], 3)
        self.assertFalse(phase["checks"]["no_skipped_cycle"])
        self.assertFalse(phase["passed"])

    def test_median_frequency_cannot_hide_a_missing_cycle(self):
        self.write_capture(onsets=self.onsets[:4] + self.onsets[5:])
        phase = self.stimulus(analyze_capture(self.csv, self.metadata))
        self.assertTrue(phase["checks"]["median_rate_near_target"])
        self.assertFalse(phase["checks"]["mean_rate_near_target"])
        self.assertFalse(phase["checks"]["no_skipped_cycle"])
        self.assertEqual(phase["estimated_missing_cycles"], 1)
        self.assertFalse(phase["passed"])

    def test_constant_magnitude_after_stop_does_not_prove_xyz_recovery(self):
        def unfinished_rotation(stamp):
            if stamp > self.stop:
                return 9.8, 0, 0
            magnitude = 9.8 + sum(6 * math.sin(math.pi * (stamp - onset) / .16)
                                  for onset in self.onsets if 0 <= stamp - onset < .16)
            return 0, magnitude, 0

        self.write_capture(unfinished_rotation)
        report = analyze_capture(self.csv, self.metadata)
        recovery = self.stimulus(report)["baseline_restoration"]
        self.assertTrue(recovery["magnitude_restored"])
        self.assertFalse(recovery["xyz_restored"])
        self.assertFalse(recovery["restored"])
        self.assertFalse(report["overall_pass"])

    def test_unfinished_elevated_magnitude_cannot_count_as_a_complete_pulse(self):
        self.write_capture(lambda stamp: (0, 12.8 if stamp >= 1.2 else 9.8, 0))
        report = analyze_capture(self.csv, self.metadata)
        self.assertEqual(report["complete_pulse_count"], 0)
        self.assertEqual(len(report["unfinished_pulses"]), 1)
        self.assertFalse(self.stimulus(report)["baseline_restoration"]["magnitude_restored"])
        self.assertFalse(report["overall_pass"])

    def test_sampling_hole_rejects_otherwise_good_periods(self):
        self.write_capture(skip_times=[(5.1, 5.25)])
        phase = self.stimulus(analyze_capture(self.csv, self.metadata))
        self.assertEqual(phase["pulse_count"], 8)
        self.assertFalse(phase["checks"]["sampling_sufficient"])
        self.assertGreater(phase["event_intervals_s"]["max"], .15)
        self.assertFalse(phase["passed"])

    def test_truncated_observation_cannot_claim_the_requested_recovery_period(self):
        self.write_capture()
        lines = self.csv.read_text(encoding="utf-8").splitlines()
        self.csv.write_text("\n".join(lines[:602]) + "\n", encoding="utf-8")
        report = analyze_capture(self.csv, self.metadata)
        phase = self.stimulus(report)
        self.assertEqual(phase["pulse_count"], 8)
        self.assertTrue(phase["baseline_restoration"]["restored"])
        self.assertFalse(phase["checks"]["observation_covers_phase"])
        self.assertAlmostEqual(report["observed_end_s"], 6)
        self.assertAlmostEqual(report["observed_duration_s"], 6)
        self.assertFalse(report["overall_pass"])

    def test_clock_alignment_must_be_explicit_and_consistent(self):
        self.write_capture()
        metadata = dict(self.metadata)
        del metadata["clock_offset_ns"]
        with self.assertRaisesRegex(ValueError, "clock_offset_ns"):
            analyze_capture(self.csv, metadata)
        observer = self.folder / "observer.stderr.txt"
        observer.write_text("start_monotonic_ns=12000000000 start_boottime_ns=12000000120\n", encoding="utf-8")
        self.assertEqual(analyze_capture(self.csv, metadata, observer)["clock_offset_ns"], 120)
        with self.assertRaisesRegex(ValueError, "disagree"):
            analyze_capture(self.csv, dict(self.metadata, clock_offset_ns=0), observer)
        with self.assertRaisesRegex(ValueError, "integer"):
            analyze_capture(self.csv, dict(self.metadata, clock_offset_ns=True))

    def test_corrupt_csv_is_rejected_instead_of_sorted_or_dropped(self):
        for content in ("READY,1\n10,0,9.8,0\n10,0,9.8,0\n",
                        "READY,1\n11,0,9.8,0\n10,0,9.8,0\n",
                        "READY,1\n10,0,9.8,0\n11,NaN,9.8,0\n",
                        "timestamp_ns,x,y,z\n10,0,9.8,0\n11,0,9.8,0\n"):
            with self.subTest(content=content):
                self.csv.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_csv(self.csv)

    def test_cli_is_only_local_analysis_and_does_not_modify_inputs(self):
        self.write_capture()
        metadata_path = self.folder / "phases.json"
        metadata_path.write_text(json.dumps(self.metadata), encoding="utf-8")
        report_path = self.folder / "report.json"
        original_csv, original_metadata = self.csv.read_bytes(), metadata_path.read_bytes()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("device process forbidden")), \
                mock.patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()):
            result = main(["--csv", str(self.csv), "--metadata", str(metadata_path),
                           "--report", str(report_path)])
        self.assertEqual(result, 0)
        self.assertTrue(json.loads(report_path.read_text(encoding="utf-8"))["overall_pass"])
        self.assertEqual(self.csv.read_bytes(), original_csv)
        self.assertEqual(metadata_path.read_bytes(), original_metadata)


if __name__ == "__main__":
    unittest.main()
