"""Tilt report from the walk loop's lean records (W65).

Reads the JSONL files written by `--lean_log` / `$DUCK_LEAN_LOG`
(mini_bdx_runtime/lean_log.py) and writes a Markdown table and a single HTML file
with SVG lines:

- stand: stretches of at least STAND_MIN_S seconds with all walk commands zero, from
  SETTLE_S seconds after the last move, upright only, walking (policy running) and
  paused (servos holding) apart;
- stops: each time the stick's forward command goes from beyond MOVE_VX back to zero,
  forward or backward, with the largest backward and forward tilt from
  WINDOW[0] to WINDOW[1] seconds around it and whether the duck fell.

Tilt is `pitch_body` (positive = leaning backward, accelerometer bias removed) so
runs with a different imu_accel_bias compare directly. While walking, foot impacts
swing the accelerometer between about 0.4 g and 2.5 g, so a single sample can read
40 degrees without the duck tilting: every tilt here is first smoothed with a moving
median over +-SMOOTH_S seconds, and a fall is a smoothed tilt beyond FALL_DEG in any
direction held for at least FALL_HOLD_S seconds. Standard library only.
"""

import argparse
import glob
import html
import json
import math
import os
import statistics

FALL_DEG = 35.0
FALL_HOLD_S = 0.3
FALL_MERGE_S = 3.0  # tilt beyond FALL_DEG again within this many seconds: the same fall
SMOOTH_S = 0.1
STAND_CMD = 0.005
STAND_MIN_S = 2.0
MOVE_VX = 0.03
STOP_VX = 0.01
WINDOW = (-0.5, 2.0)
SETTLE_S = WINDOW[1]  # standing starts this long after the last walk command
GAP_S = 0.5  # a hole in the record longer than this splits stretches and stop detection


# ---------------------------------------------------------------- reading


def expand(paths):
    files = []
    for p in paths:
        if os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "*.jsonl"))))
        else:
            files.append(p)
    return files


def load(path):
    """Records of one file, sorted by time. Broken lines (power cut mid-write) are skipped."""
    records = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
                float(r["t"])
                float(r["pitch_body"])
            except (ValueError, KeyError, TypeError):
                continue
            records.append(r)
    records.sort(key=lambda r: r["t"])
    smooth(records)
    return records


def smooth(records, half=SMOOTH_S):
    """Add pitch_s / roll_s: median of pitch_body / roll_body within +-half seconds."""
    lo = hi = 0
    n = len(records)
    for i, r in enumerate(records):
        while records[lo]["t"] < r["t"] - half:
            lo += 1
        while hi < n and records[hi]["t"] <= r["t"] + half:
            hi += 1
        near = records[lo:hi]
        r["pitch_s"] = statistics.median(x["pitch_body"] for x in near)
        r["roll_s"] = statistics.median(x.get("roll_body", 0.0) for x in near)
    return records


def pitch(r):
    return r.get("pitch_s", r["pitch_body"])


def roll(r):
    return r.get("roll_s", r.get("roll_body", 0.0))


def held_beyond(window, value, limit, hold=FALL_HOLD_S):
    """True when value(r) stays beyond limit (same sign as limit) for at least hold seconds."""
    start = None
    for r in window:
        v = value(r)
        if (v >= limit) if limit > 0 else (v <= limit):
            if start is None:
                start = r["t"]
            if r["t"] - start >= hold:
                return True
        else:
            start = None
    return False


def cmd_in(r):
    return r.get("cmd_in") or r.get("cmd") or [0.0, 0.0, 0.0]


# ---------------------------------------------------------------- analysis


def _stats(values):
    return {
        "mean": statistics.fmean(values),
        "min": min(values),
        "max": max(values),
    }


def stand_segments(records, min_s=STAND_MIN_S):
    """Stretches with all walk commands zero, split by paused state and holes.

    The first SETTLE_S seconds after the duck last moved (the stop's swing, which the
    stop table already shows) and fallen records are left out."""
    segments = []
    current = []
    kind = None

    def close():
        if current and current[-1]["t"] - current[0]["t"] >= min_s:
            segments.append(
                {
                    "kind": kind,
                    "start": current[0]["t"],
                    "end": current[-1]["t"],
                    "n": len(current),
                    "pitch": _stats([pitch(r) for r in current]),
                    "roll": _stats([roll(r) for r in current]),
                }
            )

    last_move = None
    for r in records:
        still = all(abs(c) <= STAND_CMD for c in r.get("cmd", [0, 0, 0])[:3]) and all(
            abs(c) <= STAND_CMD for c in cmd_in(r)[:3]
        )
        if not still:
            last_move = r["t"]
        settled = last_move is None or r["t"] - last_move >= SETTLE_S
        upright = abs(pitch(r)) < FALL_DEG and abs(roll(r)) < FALL_DEG
        k = ("paused" if r.get("paused") else "stand") if still and settled and upright else None
        if current and (k != kind or r["t"] - current[-1]["t"] > GAP_S):
            close()
            current = []
        kind = k
        if k is not None:
            current.append(r)
    close()
    return segments


def stop_events(records):
    """Each release of the forward/backward stick, with the tilt around it."""
    events = []
    direction = 0
    last_t = None
    for r in records:
        if r.get("paused") or (last_t is not None and r["t"] - last_t > GAP_S):
            direction = 0
        last_t = r["t"]
        if r.get("paused"):
            continue
        vx = cmd_in(r)[0]
        if abs(vx) > MOVE_VX:
            # A reversal without passing through zero is not a stop: just follow it
            direction = 1 if vx > 0 else -1
        elif direction and abs(vx) <= STOP_VX:
            events.append({"t": r["t"], "direction": "forward" if direction > 0 else "backward"})
            direction = 0

    for e in events:
        window = [r for r in records if WINDOW[0] <= r["t"] - e["t"] <= WINDOW[1]]
        before = [pitch(r) for r in window if r["t"] < e["t"]]
        pitches = [pitch(r) for r in window]
        rolls = [roll(r) for r in window]
        e["before"] = statistics.fmean(before) if before else float("nan")
        e["max_back"] = max(pitches)
        e["max_forward"] = min(pitches)
        e["max_roll"] = max(abs(x) for x in rolls)
        e["fall_side"] = (
            "backward" if held_beyond(window, pitch, FALL_DEG)
            else "forward" if held_beyond(window, pitch, -FALL_DEG)
            else "side" if held_beyond(window, roll, FALL_DEG) or held_beyond(window, roll, -FALL_DEG)
            else ""
        )
        e["fell"] = bool(e["fall_side"])
        e["paused_after"] = any(r.get("paused") for r in window if r["t"] > e["t"])
        e["trace"] = [(r["t"] - e["t"], pitch(r)) for r in window]
    return events


def fall_list(records, merge_s=FALL_MERGE_S):
    """Each physical fall once: smoothed tilt beyond FALL_DEG held for FALL_HOLD_S.

    Stretches closer than merge_s are one fall (the duck rocking on its back, being
    picked up). For each: the walk stick at the onset and 1 s before, and how long
    after the last forward/backward stick it began (0 = the stick was still pushed)."""
    spans = []
    start = None
    for i, r in enumerate(records):
        over = abs(pitch(r)) >= FALL_DEG or abs(roll(r)) >= FALL_DEG
        if over and start is None:
            start = i
        if start is not None and (not over or i == len(records) - 1):
            end = i if over else i - 1
            if records[end]["t"] - records[start]["t"] >= FALL_HOLD_S:
                if spans and records[start]["t"] - records[spans[-1][1]]["t"] < merge_s:
                    spans[-1] = (spans[-1][0], end)
                else:
                    spans.append((start, end))
            start = None
    falls = []
    for a, b in spans:
        onset = records[a]
        # The axis that crossed first: on its back the roll angle is meaningless
        # (Z is near zero), so the worst sample would often say "side".
        side = (
            "side" if abs(pitch(onset)) < FALL_DEG
            else "backward" if pitch(onset) > 0 else "forward"
        )
        before = [r for r in records[:a] if onset["t"] - r["t"] <= 1.0]
        pushed = [r for r in records[: a + 1] if abs(cmd_in(r)[0]) > MOVE_VX]
        since = onset["t"] - pushed[-1]["t"] if pushed else None
        falls.append(
            {
                "t": onset["t"],
                "side": side,
                "seconds": records[b]["t"] - onset["t"],
                "stick": cmd_in(onset)[0],
                "stick_1s": cmd_in(before[0])[0] if before else float("nan"),
                "since_stick": since,
                "walking": since is not None and since <= 2 / 50,
                "lean_1s": pitch(before[0]) if before else float("nan"),
            }
        )
    return falls


def analyse(path):
    records = load(path)
    return {
        "path": path,
        "name": os.path.basename(path),
        "records": records,
        "rate_hz": walk_rate(records),
        "stands": stand_segments(records),
        "stops": stop_events(records),
        "falls": fall_list(records),
    }


def walk_rate(records):
    """Median cycle rate while walking, from the time stamps (paused records come at 10 Hz)."""
    dts = [
        b["t"] - a["t"]
        for a, b in zip(records, records[1:])
        if not a.get("paused") and not b.get("paused") and 0 < b["t"] - a["t"] < GAP_S
    ]
    return 1 / statistics.median(dts) if dts else None


def summary(run):
    out = {"name": run["name"]}
    for kind in ("stand", "paused"):
        segs = [s for s in run["stands"] if s["kind"] == kind]
        if segs:
            n = sum(s["n"] for s in segs)
            out[kind] = {
                "seconds": sum(s["end"] - s["start"] for s in segs),
                "mean": sum(s["pitch"]["mean"] * s["n"] for s in segs) / n,
                "min": min(s["pitch"]["min"] for s in segs),
                "max": max(s["pitch"]["max"] for s in segs),
            }
    for d in ("forward", "backward"):
        evs = [e for e in run["stops"] if e["direction"] == d]
        out[d] = {
            "stops": len(evs),
            "falls": sum(e["fell"] for e in evs),
            "max_back": max((e["max_back"] for e in evs), default=None),
        }
    return out


# ---------------------------------------------------------------- output


def f1(x, signed=True):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    return f"{x:+.1f}" if signed else f"{x:.1f}"


def clock(t):
    import time

    return time.strftime("%H:%M:%S", time.localtime(t))


def markdown(runs, note=""):
    lines = ["# Lean report", ""]
    if note:
        lines += [note, ""]
    lines += [
        f"Tilt in degrees, + = leaning backward (bias removed), median over ±{SMOOTH_S:g} s. "
        f"Fall = beyond {FALL_DEG:.0f}° for {FALL_HOLD_S:g} s or more. "
        f"Stop window {WINDOW[0]:+.1f} to {WINDOW[1]:+.1f} s.",
        "",
        "## Runs",
        "",
        "| run | walk Hz | stand mean (min..max) | paused mean | fwd stops / falls | back stops / falls | worst back lean at stop | falls (stick pushed) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for run in runs:
        s = summary(run)
        stand = s.get("stand")
        paused = s.get("paused")
        worst = max(
            (x for x in (s["forward"]["max_back"], s["backward"]["max_back"]) if x is not None),
            default=None,
        )
        lines.append(
            f"| {s['name']} | {f1(run['rate_hz'], False)} "
            f"| {f1(stand['mean']) + ' (' + f1(stand['min']) + '..' + f1(stand['max']) + ')' if stand else '-'} "
            f"| {f1(paused['mean']) if paused else '-'} "
            f"| {s['forward']['stops']} / {s['forward']['falls']} "
            f"| {s['backward']['stops']} / {s['backward']['falls']} | {f1(worst)} "
            f"| {len(run.get('falls', []))} ({sum(f['walking'] for f in run.get('falls', []))}) |"
        )
    lines += ["", "## Standing stretches", "", "| run | start | seconds | state | pitch mean | min | max | roll mean |", "|---|---|---|---|---|---|---|---|"]
    for run in runs:
        for seg in run["stands"]:
            lines.append(
                f"| {run['name']} | {clock(seg['start'])} | {seg['end'] - seg['start']:.1f} | {seg['kind']} "
                f"| {f1(seg['pitch']['mean'])} | {f1(seg['pitch']['min'])} | {f1(seg['pitch']['max'])} | {f1(seg['roll']['mean'])} |"
            )
    lines += [
        "",
        "## Falls",
        "",
        "Each fall once. stick = forward command (m/s) at the onset and 1 s before; "
        "after stick = seconds since the stick was last pushed (0 = still pushed).",
        "",
        "| run | onset | side | seconds | stick 1 s before | stick at onset | after stick | lean 1 s before |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for run in runs:
        for f in run.get("falls", []):
            lines.append(
                f"| {run['name']} | {clock(f['t'])} | {f['side']} | {f['seconds']:.1f} "
                f"| {f['stick_1s']:+.3f} | {f['stick']:+.3f} "
                f"| {'0 (pushed)' if f['walking'] else ('-' if f['since_stick'] is None else format(f['since_stick'], '.2f'))} "
                f"| {f1(f['lean_1s'])} |"
            )
    lines += ["", "## Stops", "", "| run | time | direction | lean before | max back | max forward | max roll | fell | paused after |", "|---|---|---|---|---|---|---|---|---|"]
    for run in runs:
        for e in run["stops"]:
            lines.append(
                f"| {run['name']} | {clock(e['t'])} | {e['direction']} | {f1(e['before'])} | {f1(e['max_back'])} "
                f"| {f1(e['max_forward'])} | {f1(e['max_roll'], False)} | {e['fall_side'] or 'no'} | {'yes' if e['paused_after'] else 'no'} |"
            )
    return "\n".join(lines) + "\n"


def svg_trace(trace, width=320, height=140, x_range=WINDOW, y_range=(-45.0, 45.0), title=""):
    """Small line chart of the tilt around one stop: 0 s = stick released."""
    pad_l, pad_r, pad_t, pad_b = 30, 6, 16, 18
    w, h = width - pad_l - pad_r, height - pad_t - pad_b

    def x(v):
        return pad_l + (v - x_range[0]) / (x_range[1] - x_range[0]) * w

    def y(v):
        v = max(y_range[0], min(y_range[1], v))
        return pad_t + (y_range[1] - v) / (y_range[1] - y_range[0]) * h

    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" xmlns="http://www.w3.org/2000/svg" font-family="sans-serif" font-size="9">']
    parts.append(f'<text x="{pad_l}" y="11" fill="#222">{html.escape(title)}</text>')
    for v in (-FALL_DEG, FALL_DEG):
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#d33" stroke-dasharray="3 3" stroke-width="0.8"/>')
    for v in (-30, -15, 0, 15, 30):
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="{"#888" if v == 0 else "#e4e4e4"}" stroke-width="0.6"/>')
        parts.append(f'<text x="{pad_l - 3}" y="{y(v) + 3:.1f}" text-anchor="end" fill="#666">{v:+d}</text>')
    parts.append(f'<line x1="{x(0):.1f}" x2="{x(0):.1f}" y1="{pad_t}" y2="{pad_t + h}" stroke="#888" stroke-width="0.6"/>')
    for v in (x_range[0], 0, 1, x_range[1]):
        parts.append(f'<text x="{x(v):.1f}" y="{height - 5}" text-anchor="middle" fill="#666">{v:g}s</text>')
    pts = " ".join(f"{x(t):.1f},{y(p):.1f}" for t, p in trace if x_range[0] <= t <= x_range[1])
    if pts:
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#1f5fbf" stroke-width="1.4"/>')
    parts.append("</svg>")
    return "".join(parts)


def svg_timeline(run, width=900, height=160, max_points=2000):
    """Whole run: tilt over time, paused stretches shaded, stops marked."""
    recs = run["records"]
    if len(recs) < 2:
        return ""
    t0, t1 = recs[0]["t"], recs[-1]["t"]
    span = max(t1 - t0, 1e-6)
    pad_l, pad_r, pad_t, pad_b = 30, 6, 8, 18
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    lo, hi = -45.0, 45.0

    def x(t):
        return pad_l + (t - t0) / span * w

    def y(v):
        v = max(lo, min(hi, v))
        return pad_t + (hi - v) / (hi - lo) * h

    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" xmlns="http://www.w3.org/2000/svg" font-family="sans-serif" font-size="9">']
    start = None
    for r in recs + [{"t": t1, "paused": False}]:
        if r.get("paused") and start is None:
            start = r["t"]
        elif not r.get("paused") and start is not None:
            parts.append(f'<rect x="{x(start):.1f}" y="{pad_t}" width="{max(x(r["t"]) - x(start), 0.5):.1f}" height="{h}" fill="#f1f1f1"/>')
            start = None
    for v in (-30, -15, 0, 15, 30):
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="{"#888" if v == 0 else "#e4e4e4"}" stroke-width="0.6"/>')
        parts.append(f'<text x="{pad_l - 3}" y="{y(v) + 3:.1f}" text-anchor="end" fill="#666">{v:+d}</text>')
    for v in (-FALL_DEG, FALL_DEG):
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + w}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#d33" stroke-dasharray="3 3" stroke-width="0.8"/>')
    step = max(1, len(recs) // max_points)
    pts = " ".join(f"{x(r['t']):.1f},{y(pitch(r)):.1f}" for r in recs[::step])
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#1f5fbf" stroke-width="1"/>')
    for e in run["stops"]:
        color = "#d33" if e["fell"] else ("#2a8a2a" if e["direction"] == "forward" else "#c77a00")
        parts.append(f'<line x1="{x(e["t"]):.1f}" x2="{x(e["t"]):.1f}" y1="{pad_t}" y2="{pad_t + h}" stroke="{color}" stroke-width="0.8"/>')
    parts.append(f'<text x="{pad_l}" y="{height - 5}" fill="#666">{clock(t0)}</text>')
    parts.append(f'<text x="{pad_l + w}" y="{height - 5}" text-anchor="end" fill="#666">{clock(t1)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _md_table_to_html(md_lines):
    rows = [l.strip().strip("|").split("|") for l in md_lines if l.startswith("|") and not l.startswith("|---")]
    if not rows:
        return ""
    head, body = rows[0], rows[1:]
    out = ['<div class="scroll"><table><thead><tr>']
    out += [f"<th>{html.escape(c.strip())}</th>" for c in head]
    out.append("</tr></thead><tbody>")
    for row in body:
        out.append("<tr>" + "".join(f"<td>{html.escape(c.strip())}</td>" for c in row) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def html_report(runs, note=""):
    md = markdown(runs, note).splitlines()
    sections = []
    block = []
    for line in md + ["## end"]:
        if line.startswith("## ") or line.startswith("# "):
            if block:
                sections.append(_md_table_to_html(block) or "".join(f"<p>{html.escape(l)}</p>" for l in block if l.strip()))
            block = []
            level = 1 if line.startswith("# ") else 2
            if line != "## end":
                sections.append(f"<h{level}>{html.escape(line.lstrip('# '))}</h{level}>")
        else:
            block.append(line)
    charts = []
    for run in runs:
        charts.append(f"<h3>{html.escape(run['name'])}</h3>{svg_timeline(run)}")
        if run["stops"]:
            charts.append('<div class="grid">')
            for e in run["stops"]:
                title = f"{clock(e['t'])} {e['direction']}{' FELL' if e['fell'] else ''} back {f1(e['max_back'])}"
                charts.append(f"<div>{svg_trace(e['trace'], title=title)}</div>")
            charts.append("</div>")
    style = (
        "body{font-family:-apple-system,sans-serif;margin:16px;color:#222;max-width:960px}"
        ".scroll{overflow-x:auto}table{border-collapse:collapse;font-size:13px}"
        "th,td{border-bottom:1px solid #ddd;padding:3px 8px;text-align:right;white-space:nowrap}"
        "th:first-child,td:first-child{text-align:left}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:8px}"
    )
    return (
        f'<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Lean report</title><style>{style}</style></head><body>"
        + "".join(sections)
        + "<h2>Tilt over time</h2><p>Blue: pitch (+ = backward). Grey: paused. Green/orange line: forward/backward stop, red: fall.</p>"
        + "".join(charts)
        + "</body></html>"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.lean_report", description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="+", help="lean JSONL files or directories of them (one run per file)")
    parser.add_argument("--out", default="lean_report", help="output directory (lean_report.md, lean_report.html)")
    parser.add_argument("--note", default="", help="free text put at the top, e.g. floor and config values")
    args = parser.parse_args(argv)

    runs = [analyse(p) for p in expand(args.paths)]
    os.makedirs(args.out, exist_ok=True)
    md = markdown(runs, args.note)
    with open(os.path.join(args.out, "lean_report.md"), "w") as f:
        f.write(md)
    with open(os.path.join(args.out, "lean_report.html"), "w") as f:
        f.write(html_report(runs, args.note))
    print(md)
    print(f"Wrote {args.out}/lean_report.md and lean_report.html")


if __name__ == "__main__":
    main()
