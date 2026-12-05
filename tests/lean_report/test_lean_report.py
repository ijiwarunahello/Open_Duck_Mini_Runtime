"""lean_report on synthetic logs: stand stretches, stop detection, direction, falls."""

import json
import math

import pytest

from tools.lean_report import report

DT = 0.02


def rec(t, vx_in, vx, pitch, paused=False, roll=0.0):
    return {
        "t": round(t, 3),
        "paused": paused,
        "cmd_in": [vx_in, 0.0, 0.0],
        "cmd": [vx, 0.0, 0.0],
        "pitch_body": pitch,
        "roll_body": roll,
    }


def walk_then_stop(t0, speed, seconds, after, peak, decel=0.4):
    """Walk at `speed`, release the stick, ramp down, then stand; the tilt swings to 3 + peak."""
    out = []
    t = t0
    for _ in range(int(seconds / DT)):
        out.append(rec(t, speed, speed, 1.0))
        t += DT
    release = t
    for i in range(int(after / DT)):
        k = i * DT
        ramped = max(0.0, abs(speed) * (1 - k / decel)) * math.copysign(1, speed)
        swing = peak * math.sin(math.pi * min(k, 1.0))  # one half swing over 1 s
        out.append(rec(t, 0.0, ramped, 3.0 + swing))
        t += DT
    return out, release, t


def write(path, records):
    with open(path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
        f.write('{"t": 1, "broken\n')  # power cut mid-write
    return path


def test_stand_stretch_needs_two_seconds_of_zero_commands_and_splits_on_pause():
    recs = [rec(i * DT, 0, 0, 3.0 + (i % 2) * 0.4) for i in range(150)]  # 3 s standing
    recs += [rec(3.0 + i * 0.1, 0, 0, -1.0, paused=True) for i in range(30)]  # 3 s paused
    recs += [rec(6.0 + i * DT, 0, 0, 2.0) for i in range(50)]  # 1 s: too short
    segs = report.stand_segments(recs)
    assert [s["kind"] for s in segs] == ["stand", "paused"]
    assert segs[0]["pitch"]["mean"] == pytest.approx(3.2, abs=0.01)
    assert (segs[0]["pitch"]["min"], segs[0]["pitch"]["max"]) == (3.0, 3.4)
    assert segs[1]["pitch"]["mean"] == -1.0


def test_stops_are_found_and_split_forward_backward_with_falls():
    fwd, t_fwd, t = walk_then_stop(0.0, 0.15, 2.0, 2.5, peak=10.0)
    back, t_back, t = walk_then_stop(t, -0.15, 2.0, 2.5, peak=40.0)  # falls backward
    events = report.stop_events(fwd + back)
    assert [e["direction"] for e in events] == ["forward", "backward"]
    assert events[0]["t"] == pytest.approx(t_fwd) and events[1]["t"] == pytest.approx(t_back)
    assert events[0]["fell"] is False and events[0]["max_back"] == pytest.approx(13.0, abs=0.2)
    assert events[1]["fell"] is True and events[1]["fall_side"] == "backward"
    assert events[0]["before"] == pytest.approx(1.0)


def test_small_stick_wobble_and_paused_release_are_not_stops():
    recs = [rec(i * DT, 0.02, 0.02, 1.0) for i in range(100)]  # below MOVE_VX
    recs += [rec(2 + i * DT, 0.0, 0.0, 1.0) for i in range(50)]
    recs += [rec(3 + i * DT, 0.15, 0.15, 1.0) for i in range(50)]
    recs += [rec(4 + i * 0.1, 0.0, 0.0, 1.0, paused=True) for i in range(10)]  # paused first
    recs += [rec(5 + i * DT, 0.0, 0.0, 1.0) for i in range(50)]
    assert report.stop_events(recs) == []


def test_side_fall_counts():
    recs, release, _ = walk_then_stop(0.0, 0.15, 1.0, 2.5, peak=0.0)
    for r in recs:
        if release + 0.5 <= r["t"] <= release + 1.2:
            r["roll_body"] = -50.0  # lying on its left side for 0.7 s
    (e,) = report.stop_events(report.smooth(recs))
    assert e["fell"] and e["fall_side"] == "side"


def test_walking_impact_spikes_are_not_falls():
    """Real log 13:15:02: single samples at +-36..45 deg while |acc| was 4..6 m/s2."""
    recs, release, _ = walk_then_stop(0.0, 0.15, 2.0, 2.5, peak=5.0)
    for i, r in enumerate(recs):
        if release - 0.4 <= r["t"] <= release + 1.0 and i % 6 == 0:
            r["pitch_body"] = 45.0 if i % 12 == 0 else -40.0
            r["roll_body"] = 50.0
    (e,) = report.stop_events(report.smooth(recs))
    assert not e["fell"]
    assert e["max_back"] < 15  # the median keeps the swing (3 + 5), not the spikes


def test_held_backward_fall_counts_after_smoothing():
    recs, release, _ = walk_then_stop(0.0, 0.15, 2.0, 2.5, peak=0.0)
    for r in recs:
        if r["t"] >= release + 0.3:
            r["pitch_body"] = 100.0  # on its back, as at 13:15:05 in the real log
    (e,) = report.stop_events(report.smooth(recs))
    assert e["fell"] and e["fall_side"] == "backward"


def test_cli_writes_markdown_and_html_per_run(tmp_path):
    fwd, _, t = walk_then_stop(0.0, 0.15, 2.0, 3.0, peak=8.0)
    stand = [rec(t + i * DT, 0, 0, 3.0) for i in range(150)]
    write(tmp_path / "lean-a.jsonl", fwd + stand)
    report.main([str(tmp_path), "--out", str(tmp_path / "out"), "--note", "floor: rug"])
    md = (tmp_path / "out" / "lean_report.md").read_text()
    page = (tmp_path / "out" / "lean_report.html").read_text()
    assert "floor: rug" in md and "| lean-a.jsonl | 50.0 |" in md
    assert "| 1 / 0 | 0 / 0 |" in md
    assert page.startswith("<!DOCTYPE html>") and page.count("<svg") == 2


def test_stand_leaves_out_the_stop_swing_and_falls():
    fwd, release, t = walk_then_stop(0.0, 0.15, 2.0, 5.0, peak=10.0)  # swing in the first 1 s
    segs = report.stand_segments(fwd)
    (seg,) = segs
    # The ramp ends 0.4 s after release; standing counts from 2 s after that
    assert seg["start"] >= release + 0.4 - DT + report.SETTLE_S - 1e-6
    assert seg["pitch"]["max"] == pytest.approx(3.0)
    fallen = [rec(i * DT, 0, 0, 80.0) for i in range(200)]
    assert report.stand_segments(fallen) == []


def test_falls_are_listed_once_with_the_stick_at_the_onset():
    walk = [rec(i * DT, 0.15, 0.15, 2.0) for i in range(100)]  # 2 s at full speed
    lean = [rec(2 + i * DT, 0.15, 0.15, 2.0 + i * 4.0) for i in range(25)]  # leans back while pushed
    down = [rec(2.5 + i * DT, 0.0, 0.0, 100.0) for i in range(50)]  # on its back
    rock = [rec(3.5 + i * DT, 0.0, 0.0, 20.0) for i in range(25)]  # rocks below 35 briefly
    again = [rec(4.0 + i * DT, 0.0, 0.0, 90.0) for i in range(50)]  # same fall
    (f,) = report.fall_list(report.smooth(walk + lean + down + rock + again))
    assert f["side"] == "backward" and f["walking"] is True
    assert f["stick"] == 0.15 and f["seconds"] > 2.0


def test_fall_after_release_reports_the_delay():
    walk = [rec(i * DT, 0.15, 0.15, 2.0) for i in range(100)]
    stand = [rec(2 + i * DT, 0.0, 0.0, 2.0) for i in range(15)]  # 0.3 s after release
    down = [rec(2.3 + i * DT, 0.0, 0.0, 100.0) for i in range(50)]
    (f,) = report.fall_list(report.smooth(walk + stand + down))
    assert f["walking"] is False and 0.25 < f["since_stick"] < 0.4
