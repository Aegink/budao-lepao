"""Pure offline accelerometer delivery analysis; no emulator or network APIs.

CSV: READY,<CLOCK_MONOTONIC ns>, followed by timestamp_ns,x,y,z events using
CLOCK_BOOTTIME. An optional fifth column receipt_ns is the independently
observed CLOCK_MONOTONIC time immediately after dequeuing each event. Metadata
must declare clock_offset_ns (boottime-monotonic),
or --observer-log must contain the two start clocks. Phase times are seconds
relative to READY after this clock correction, not HTTP response timestamps.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import statistics


MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_SAMPLES = 1_000_000
HIGH_DELTA = 2.0
LOW_DELTA = .5
BASELINE_VECTOR_TOLERANCE = .5
LOW_HOLD_S = .04
LOW_HOLD_TOLERANCE_S = .001  # Nominal 40ms at 50Hz includes dequeue/scheduling jitter.
REFRACTORY_S = .25
RECOVERY_HOLD_S = 1.0
MIN_COMPLETE_PERIODS = 6


def _number(value, name, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("%s must be a finite number" % name)
    if minimum is not None and value < minimum:
        raise ValueError("%s is below its minimum" % name)
    return float(value)


def _json(path):
    def invalid(value):
        raise ValueError("non-finite JSON number: " + value)
    return json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=invalid)


def load_csv(path):
    """Validate all raw events; never silently discard or sort bad samples."""
    payload = Path(path).read_bytes()
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError("sensor CSV exceeds the offline size limit")
    rows = csv.reader(io.StringIO(payload.decode("utf-8-sig")))
    first = next(rows, None)
    if not first or len(first) != 2 or first[0] != "READY" or not re.fullmatch(r"[0-9]+", first[1]):
        raise ValueError("first CSV row must be READY,<monotonic timestamp_ns>")
    samples, receipts = [], []
    previous = previous_receipt = -1
    columns = None
    for line, row in enumerate(rows, 2):
        if not row:
            continue
        if row in (["timestamp_ns", "x", "y", "z"],
                   ["timestamp_ns", "x", "y", "z", "receipt_ns"]) and not samples:
            columns = len(row)
            continue
        if columns is None:
            columns = len(row)
        if len(row) != columns or columns not in (4, 5) or not re.fullmatch(r"[0-9]+", row[0]):
            raise ValueError("invalid sensor CSV row %d" % line)
        stamp = int(row[0])
        try:
            xyz = tuple(float(value) for value in row[1:4])
        except ValueError as exc:
            raise ValueError("invalid vector at CSV row %d" % line) from exc
        if not all(math.isfinite(value) for value in xyz) or stamp <= previous:
            raise ValueError("non-finite vector or non-increasing timestamp at CSV row %d" % line)
        if columns == 5:
            if not re.fullmatch(r"[0-9]+", row[4]):
                raise ValueError("invalid receipt_ns at CSV row %d" % line)
            receipt = int(row[4])
            if receipt < previous_receipt or receipt < int(first[1]):
                raise ValueError("receipt_ns decreases or precedes READY at CSV row %d" % line)
            receipts.append(receipt)
            previous_receipt = receipt
        samples.append((stamp, *xyz))
        previous = stamp
        if len(samples) > MAX_SAMPLES:
            raise ValueError("too many sensor samples")
    if len(samples) < 2:
        raise ValueError("at least two sensor events are required")
    return {"ready_ns": int(first[1]), "samples": samples, "receipts_ns": receipts or None,
            "sha256": hashlib.sha256(payload).hexdigest()}


def _offset(metadata, observer_log):
    declared = metadata.get("clock_offset_ns")
    if declared is not None and type(declared) is not int:
        raise ValueError("clock_offset_ns must be an explicit integer")
    observed = None
    if observer_log is not None:
        text = Path(observer_log).read_text(encoding="utf-8")
        match = re.search(r"start_monotonic_ns=(\d+)\s+start_boottime_ns=(\d+)", text)
        if not match:
            raise ValueError("observer log lacks the two start clocks")
        observed = int(match[2]) - int(match[1])
    if declared is not None and observed is not None and declared != observed:
        raise ValueError("metadata and observer log clock offsets disagree")
    if declared is None and observed is None:
        raise ValueError("declare clock_offset_ns or supply an existing observer log; never assume clock alignment")
    return declared if declared is not None else observed


def _legacy_phases(metadata):
    """Adapt the completed bounded shake experiment without running its code."""
    bursts = metadata.get("bursts")
    if not isinstance(bursts, list) or not bursts:
        raise ValueError("metadata requires phases or non-empty legacy bursts")
    phases = []
    ready_host = _number(metadata.get("ready_host_monotonic"), "ready_host_monotonic")
    for index, burst in enumerate(bursts):
        requests = burst.get("requests") if isinstance(burst, dict) else None
        if not isinstance(requests, list) or not requests:
            raise ValueError("legacy burst has no requests")
        times = [_number(row.get("relative_to_ready_s"), "request time") for row in requests]
        stop = _number(burst.get("stopped_host"), "stopped_host") - ready_host
        if index == 0:
            phases.append({"name": "初始静止基线", "kind": "baseline", "start_s": 0,
                           "end_s": max(.1, times[0] - .25)})
        phases.append({"name": "%s次/分请求交付" % burst["requested_spm"], "kind": "stimulus",
                       "start_s": times[0] - .2,
                       "end_s": stop + _number(burst.get("tail_observation_s"), "tail_observation_s", 0),
                       "stop_s": stop, "target_spm": burst["requested_spm"],
                       "request_count": len(times), "http_success_count": sum(row.get("accepted_http") is True for row in requests),
                       "request_times_s": times, "alignment_uncertainty_s": .2})
    return phases


def _phases(metadata):
    phases = metadata.get("phases")
    if phases is None:
        phases = _legacy_phases(metadata)
    if not isinstance(phases, list) or not phases:
        raise ValueError("phases must be a non-empty array")
    result = []
    for index, phase in enumerate(phases):
        if not isinstance(phase, dict) or phase.get("kind") not in ("baseline", "stimulus", "recovery"):
            raise ValueError("invalid phase kind")
        row = dict(phase)
        row["name"] = str(row.get("name") or "phase-%d" % index)
        row["start_s"] = _number(row.get("start_s"), "phase start")
        row["end_s"] = _number(row.get("end_s"), "phase end")
        if row["end_s"] <= row["start_s"]:
            raise ValueError("phase end must be after its start")
        if "target_spm" in row:
            row["target_spm"] = _number(row["target_spm"], "target_spm", .001)
        if "stop_s" in row:
            row["stop_s"] = _number(row["stop_s"], "stop_s")
            if not row["start_s"] <= row["stop_s"] <= row["end_s"]:
                raise ValueError("stop_s must lie within its phase")
        if "request_count" in row and (type(row["request_count"]) is not int or row["request_count"] < 1):
            raise ValueError("request_count must be a positive integer")
        result.append(row)
    if not any(row["kind"] == "baseline" for row in result):
        raise ValueError("an explicit baseline phase is required")
    return result


def _median(values):
    return statistics.median(values) if values else None


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))]


def _norm(vector):
    return math.hypot(*vector)


def _angle(left, right):
    scale = _norm(left) * _norm(right)
    return math.degrees(math.acos(max(-1, min(1, sum(a * b for a, b in zip(left, right)) / scale)))) if scale > 1e-8 else 0.0


def _pulse_segments(events, high, low):
    pulses, unfinished, rejected = [], [], 0
    start = None
    low_start = None
    for index, (stamp, magnitude, _xyz) in enumerate(events):
        if start is None:
            if magnitude >= high:
                start, low_start = index, None
            continue
        if magnitude <= low:
            if low_start is None:
                low_start = index
            if (index - low_start + 1 >= 2
                    and stamp - events[low_start][0] >= LOW_HOLD_S - LOW_HOLD_TOLERANCE_S - 1e-8):
                section = events[start:index + 1]
                peak = max(section, key=lambda item: item[1])
                high_samples = sum(item[1] >= high for item in section)
                if high_samples >= 2:
                    record = {"onset_s": events[start][0], "peak_s": peak[0], "end_s": events[low_start][0],
                              "onset_index": start, "peak_index": start + section.index(peak),
                              "end_index": low_start, "baseline_confirmed_index": index,
                              "baseline_confirmed_at_s": stamp, "peak_magnitude": peak[1], "high_samples": high_samples,
                              "rising_steps": sum(right[1] > left[1] + 1e-8 for left, right in zip(section, section[1:])),
                              "falling_steps": sum(right[1] < left[1] - 1e-8 for left, right in zip(section, section[1:]))}
                    if not pulses or record["onset_s"] - pulses[-1]["onset_s"] >= REFRACTORY_S:
                        pulses.append(record)
                    else:
                        rejected += 1
                else:
                    rejected += 1
                start = low_start = None
        else:
            low_start = None
    if start is not None:
        unfinished.append({"onset_s": events[start][0], "reason": "no confirmed low-baseline return before capture ended"})
    return pulses, unfinished, rejected


def _restoration(events, start, end, baseline, vector, tolerance):
    rows = [row for row in events if start <= row[0] <= end]
    if not rows:
        return {"restored": False, "quiet_tail_s": 0, "reason": "no recovery samples"}
    last_bad_magnitude = last_bad_vector = None
    for index, row in enumerate(rows):
        if abs(row[1] - baseline) > tolerance:
            last_bad_magnitude = index
        if _norm(tuple(a - b for a, b in zip(row[2], vector))) > BASELINE_VECTOR_TOLERANCE:
            last_bad_vector = index

    def quiet(last_bad):
        first = 0 if last_bad is None else last_bad + 1
        return max(0.0, rows[-1][0] - rows[first][0]) if first < len(rows) else 0.0

    magnitude_tail, vector_tail = quiet(last_bad_magnitude), quiet(last_bad_vector)
    quiet_tail = min(magnitude_tail, vector_tail)
    return {"restored": quiet_tail >= RECOVERY_HOLD_S - 1e-8,
            "magnitude_restored": magnitude_tail >= RECOVERY_HOLD_S - 1e-8,
            "xyz_restored": vector_tail >= RECOVERY_HOLD_S - 1e-8,
            "quiet_tail_s": quiet_tail, "magnitude_quiet_tail_s": magnitude_tail,
            "xyz_quiet_tail_s": vector_tail,
            "settled_after_stop_s": max(0.0, rows[-1][0] - quiet_tail - start),
            "magnitude_tolerance": tolerance, "xyz_vector_tolerance": BASELINE_VECTOR_TOLERANCE}


def _receipt_timing(events, rows, pulses, phase, baseline, vector, low_delta, high_delta):
    """Use exactly the event detector's indices, never select more convenient peaks."""
    gaps = [right[0] - left[0] for left, right in zip(rows, rows[1:])]
    duration = rows[-1][0] - rows[0][0]
    hz = (len(rows) - 1) / duration if duration > 0 else None
    target = phase.get("target_spm")
    target_period = 60 / target if target else None
    checks = {"sampling_sufficient": bool(hz and hz >= 50 - 1e-8
              and max(gaps) <= min(.05, target_period / 4 if target_period else .05) + 1e-8)}
    result = {"available": True, "clock": "CLOCK_MONOTONIC", "sample_hz": hz,
              "observed_start_s": rows[0][0], "observed_end_s": rows[-1][0],
              "observed_duration_s": duration,
              "event_intervals_s": {"min": min(gaps), "median": _median(gaps), "max": max(gaps)}}
    for label in ("onset", "peak"):
        times = [events[pulse[label + "_index"]][0] for pulse in pulses]
        intervals = [right - left for left, right in zip(times, times[1:])]
        mean_period = statistics.mean(intervals) if intervals else None
        median_period = _median(intervals)
        mean_rate = 60 / mean_period if mean_period and mean_period > 0 else None
        median_rate = 60 / median_period if median_period and median_period > 0 else None
        cv = statistics.pstdev(intervals) / mean_period if mean_period and mean_period > 0 else None
        result.update({label + "_times_s": times, label + "_intervals_s": intervals,
                       label + "_spm_mean_period": mean_rate, label + "_spm_median_period": median_rate,
                       label + "_period_cv": cv})
        if phase["kind"] == "stimulus":
            checks.update({label + "_mean_rate_near_target": bool(target and mean_rate and abs(mean_rate / target - 1) <= .10),
                           label + "_median_rate_near_target": bool(target and median_rate and abs(median_rate / target - 1) <= .10),
                           label + "_no_skipped_cycle": bool(target_period and intervals and min(intervals) > 0
                                                              and max(intervals) <= 1.5 * target_period),
                           label + "_regular_periods": cv is not None and cv <= .15})
    if phase["kind"] == "stimulus":
        # Compressed waveform batches must not pass solely because their peak
        # batches happen to recur at the requested rate.
        high_spans, low_holds = [], []
        for pulse in pulses:
            section = events[pulse["onset_index"]:pulse["baseline_confirmed_index"] + 1]
            highs = [row[0] for row in section if row[1] >= baseline + high_delta]
            high_spans.append(highs[-1] - highs[0] if len(highs) >= 2 else 0)
            low_holds.append(events[pulse["baseline_confirmed_index"]][0] - events[pulse["end_index"]][0])
        result.update(high_sample_spans_s=high_spans, low_hold_spans_s=low_holds)
        checks["waveform_has_real_time_extent"] = bool(high_spans and min(high_spans) >= .01 - 1e-8
                                                       and min(low_holds) >= LOW_HOLD_S - LOW_HOLD_TOLERANCE_S - 1e-8)
    if "stop_s" in phase or phase["kind"] == "recovery":
        restoration = _restoration(events, phase.get("stop_s", phase["start_s"]), phase["end_s"],
                                   baseline, vector, low_delta)
        result["baseline_restoration"] = restoration
        checks["baseline_and_xyz_restored"] = restoration["restored"]
    result.update(checks=checks, verified=all(checks.values()),
                  status="verified" if all(checks.values()) else "failed")
    return result


def analyze_capture(csv_path, metadata=None, observer_log=None):
    capture = load_csv(csv_path)
    metadata = _json(metadata) if isinstance(metadata, (str, Path)) else metadata
    if not isinstance(metadata, dict):
        raise ValueError("phase metadata is required")
    offset = _offset(metadata, observer_log)
    phases = _phases(metadata)
    events = [((stamp - capture["ready_ns"] - offset) * 1e-9, _norm((x, y, z)), (x, y, z))
              for stamp, x, y, z in capture["samples"]]
    receipt_events = ([((stamp - capture["ready_ns"]) * 1e-9, event[1], event[2])
                       for stamp, event in zip(capture["receipts_ns"], events)]
                      if capture["receipts_ns"] is not None else None)
    reference = next(row for row in phases if row["kind"] == "baseline")
    baseline_rows = [row for row in events if reference["start_s"] <= row[0] <= reference["end_s"]]
    if len(baseline_rows) < 10:
        raise ValueError("baseline phase needs at least ten real sensor samples")
    baseline = _median([row[1] for row in baseline_rows])
    vector = tuple(_median([row[2][axis] for row in baseline_rows]) for axis in range(3))
    mad = _median([abs(row[1] - baseline) for row in baseline_rows])
    high_delta, low_delta = max(HIGH_DELTA, 6 * mad), max(LOW_DELTA, 3 * mad)
    baseline_stable = (max(abs(row[1] - baseline) for row in baseline_rows) <= LOW_DELTA
                       and max(_norm(tuple(a - b for a, b in zip(row[2], vector))) for row in baseline_rows) <= BASELINE_VECTOR_TOLERANCE)
    pulses, unfinished, rejected = _pulse_segments(events, baseline + high_delta, baseline + low_delta)
    gaps = [right[0] - left[0] for left, right in zip(events, events[1:])]
    results = []
    for phase in phases:
        row_indices = [index for index, row in enumerate(events) if phase["start_s"] <= row[0] <= phase["end_s"]]
        rows = [events[index] for index in row_indices]
        if len(rows) < 2:
            raise ValueError("phase %s has fewer than two sensor events" % phase["name"])
        complete = [pulse for pulse in pulses if phase["start_s"] <= pulse["onset_s"]
                    and pulse["baseline_confirmed_at_s"] <= phase["end_s"]]
        intervals = [right["onset_s"] - left["onset_s"] for left, right in zip(complete, complete[1:])]
        phase_gaps = [right[0] - left[0] for left, right in zip(rows, rows[1:])]
        hz = (len(rows) - 1) / (rows[-1][0] - rows[0][0])
        mean_period = statistics.mean(intervals) if intervals else None
        median_period = _median(intervals)
        mean_rate, median_rate = (60 / mean_period if mean_period else None, 60 / median_period if median_period else None)
        cv = statistics.pstdev(intervals) / mean_period if mean_period else None
        magnitude_range = max(row[1] for row in rows) - min(row[1] for row in rows)
        robust_range = _percentile([row[1] for row in rows], .95) - _percentile([row[1] for row in rows], .05)
        max_angle = max(_angle(row[2], vector) for row in rows)
        classification = ("amplitude_pulses" if complete else "direction_only" if robust_range < high_delta and max_angle >= 5
                          else "static" if magnitude_range < low_delta else "amplitude_changes_unresolved")
        recovery = _restoration(events, phase.get("stop_s", phase["start_s"]), phase["end_s"], baseline, vector, low_delta)
        target = phase.get("target_spm")
        period = 60 / target if target else None
        missed = sum(max(0, round(interval / period) - 1) for interval in intervals) if period else None
        coverage_tolerance = max(.02, 2 * _median(gaps))
        start_tolerance = max(.1, coverage_tolerance) if phase["kind"] == "baseline" else coverage_tolerance
        checks = {"baseline_stable": baseline_stable,
                  "observation_covers_phase": (events[0][0] <= phase["start_s"] + start_tolerance
                                                and events[-1][0] >= phase["end_s"] - coverage_tolerance),
                  "sampling_sufficient": hz >= 50 - 1e-8 and max(phase_gaps) <= min(.05, period / 4 if period else .05) + 1e-8}
        if phase["kind"] == "stimulus":
            checks.update(amplitude_pulses=bool(complete), minimum_complete_periods=len(intervals) >= MIN_COMPLETE_PERIODS,
                          mean_rate_near_target=bool(target and mean_rate and abs(mean_rate / target - 1) <= .10),
                          median_rate_near_target=bool(target and median_rate and abs(median_rate / target - 1) <= .10),
                          no_skipped_cycle=bool(period and intervals and max(intervals) <= 1.5 * period),
                          regular_periods=cv is not None and cv <= .15)
            if "request_count" in phase:
                checks["pulse_count_matches_requests"] = len(complete) == phase["request_count"]
            if "stop_s" in phase:
                checks["baseline_and_xyz_restored_after_stop"] = recovery["restored"]
        elif phase["kind"] == "recovery":
            checks["baseline_and_xyz_restored"] = recovery["restored"]
        receipt_timing = {"available": False, "verified": False, "status": "unverified",
                          "clock": "CLOCK_MONOTONIC", "reason": "四列CSV仅验证事件时间；未记录独立接收时间。"}
        if receipt_events is not None:
            receipt_timing = _receipt_timing(receipt_events, [receipt_events[index] for index in row_indices],
                                            complete, phase, baseline, vector, low_delta, high_delta)
            checks["receipt_clock_verified"] = receipt_timing["verified"]
        results.append({"name": phase["name"], "kind": phase["kind"], "start_s": phase["start_s"], "end_s": phase["end_s"],
                        "target_spm": target, "classification": classification, "passed": all(checks.values()), "checks": checks,
                        "sample_count": len(rows), "sample_hz": hz,
                        "observed_start_s": rows[0][0], "observed_end_s": rows[-1][0],
                        "observed_duration_s": rows[-1][0] - rows[0][0],
                        "event_intervals_s": {"min": min(phase_gaps), "median": _median(phase_gaps), "max": max(phase_gaps)},
                        "magnitude_min": min(row[1] for row in rows), "magnitude_max": max(row[1] for row in rows),
                        "magnitude_range": magnitude_range, "magnitude_p95_p05_range": robust_range,
                        "max_angle_from_baseline_degrees": max_angle, "pulse_count": len(complete), "complete_periods": len(intervals),
                        "onset_intervals_s": intervals, "observed_spm_mean_period": mean_rate,
                        "observed_spm_median_period": median_rate, "period_cv": cv, "estimated_missing_cycles": missed,
                        "request_count": phase.get("request_count"), "http_success_count": phase.get("http_success_count"),
                        "waveforms_per_request": len(complete) / phase["request_count"] if phase.get("request_count") else None,
                        "pulses": complete, "baseline_restoration": recovery, "receipt_timing": receipt_timing,
                        "pulse_onsets_after_stop": [pulse["onset_s"] for pulse in complete if "stop_s" in phase and pulse["onset_s"] > phase["stop_s"]],
                        "alignment_uncertainty_s": phase.get("alignment_uncertainty_s", metadata.get("alignment_uncertainty_s", 0))})
    stimulus = [row for row in results if row["kind"] == "stimulus"]
    receipt_available = receipt_events is not None
    receipt_verified = receipt_available and all(row["receipt_timing"]["verified"] for row in results)
    return {"schema_version": 1, "offline_only": True, "analysis_valid": True,
            "scope": "仅证明独立加速度计事件的幅值波形、周期和恢复；不是 App 步数或成绩验证，HTTP 成功不等于传感器交付。",
            "overall_pass": bool(stimulus) and all(row["passed"] for row in results),
            "timing_verification": ("event_and_receipt" if receipt_verified else
                                    "receipt_failed" if receipt_available else "event_time_only"),
            "receipt_timing": {"available": receipt_available, "verified": receipt_verified,
                               "status": "verified" if receipt_verified else "failed" if receipt_available else "unverified",
                               "clock": "CLOCK_MONOTONIC"},
            "csv_sha256": capture["sha256"], "ready_ns": capture["ready_ns"], "clock_offset_ns": offset,
            "absolute_delivery_latency_measured": False,
            "sample_count": len(events), "sample_hz": (len(events) - 1) / (events[-1][0] - events[0][0]),
            "observed_start_s": events[0][0], "observed_end_s": events[-1][0],
            "observed_duration_s": events[-1][0] - events[0][0],
            "event_intervals_s": {"min": min(gaps), "median": _median(gaps), "max": max(gaps)},
            "baseline": {"name": reference["name"], "magnitude": baseline, "xyz": list(vector), "mad": mad, "stable": baseline_stable},
            "detector": {"high_delta": high_delta, "low_delta": low_delta, "low_hold_s": LOW_HOLD_S,
                         "low_hold_tolerance_ms": LOW_HOLD_TOLERANCE_S * 1000,
                         "refractory_s": REFRACTORY_S, "minimum_complete_periods": MIN_COMPLETE_PERIODS,
                         "recovery_hold_s": RECOVERY_HOLD_S, "xyz_tolerance": BASELINE_VECTOR_TOLERANCE},
            "complete_pulse_count": len(pulses), "unfinished_pulses": unfinished,
            "rejected_spikes_or_refractory_segments": rejected, "phases": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description="纯离线分析独立加速度计CSV，不访问设备或网络")
    parser.add_argument("--csv", required=True)
    parser.add_argument("--metadata", required=True, help="phase metadata JSON or existing requests.json")
    parser.add_argument("--observer-log", help="existing observer stderr with MONOTONIC/BOOTTIME start clocks")
    parser.add_argument("--report", help="optional local output JSON")
    args = parser.parse_args(argv)
    try:
        report = analyze_capture(args.csv, args.metadata, args.observer_log)
        result = 0 if report["overall_pass"] else 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        report, result = {"offline_only": True, "analysis_valid": False, "overall_pass": False, "error": str(exc)}, 2
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("analysis_valid", "overall_pass")}, ensure_ascii=False))
    for row in report.get("phases", []):
        print("%s: %s, pulses=%d, observed_spm=%s, restored=%s, receipt_spm=%s, receipt_status=%s" % (
            row["name"], row["classification"], row["pulse_count"],
            row["observed_spm_mean_period"], row["baseline_restoration"]["restored"],
            row["receipt_timing"].get("peak_spm_mean_period"), row["receipt_timing"]["status"]))
    if "error" in report:
        print(report["error"])
    return result


if __name__ == "__main__":
    raise SystemExit(main())
