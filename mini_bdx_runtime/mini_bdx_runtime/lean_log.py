"""Optional lean record from the walk loop (fork addition, W65).

One JSON line per walk cycle (50 Hz; 10 Hz while paused) with the walk commands before
and after the deceleration ramp and the forward/backward and sideways tilt from the
accelerometer. tools/lean_report reads the files.

Tilt signs: `pitch` is positive when the duck leans backward, `roll` is positive when it
leans to its right. Both are in degrees.
- `pitch` / `roll` come from the accelerometer as the policy sees it (imu_accel_bias added).
- `pitch_body` / `roll_body` subtract the bias again: the tilt of the body itself, which
  is what to compare when the bias changes between runs.

Like telemetry.py, it never raises after opening: a full disk or a bad value must not
disturb the 50 Hz loop.
"""

import json
import math
import os
import time


def tilt_deg(acc):
    """(pitch, roll) in degrees from an accelerometer reading in the policy frame.

    X forward, Y left, Z up: leaning backward makes X positive, leaning right makes Y
    positive (README "Check the IMU axes").
    """
    ax, ay, az = (float(a) for a in acc[:3])
    return math.degrees(math.atan2(ax, az)), math.degrees(math.atan2(ay, az))


def resolve_path(spec: str, now=None) -> str:
    """A .jsonl path is used as is; anything else is a directory that gets one dated file
    per start (lean-YYYYmmdd-HHMMSS.jsonl)."""
    if spec.endswith(".jsonl"):
        return spec
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return os.path.join(spec, f"lean-{stamp}.jsonl")


class LeanLog:
    def __init__(self, spec: str, accel_bias=(0.0, 0.0, 0.0), clock=time.time):
        self.path = resolve_path(spec, clock())
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.bias = [float(b) for b in accel_bias]
        self.clock = clock
        # Line-buffered: each record reaches the file even if the service is killed.
        self._file = open(self.path, "a", buffering=1)

    def write(self, paused: bool, cmd_in, cmd_out, imu_data) -> None:
        try:
            acc = [float(a) for a in imu_data["accelero"][:3]]
            body = [a - b for a, b in zip(acc, self.bias)]
            pitch, roll = tilt_deg(acc)
            pitch_body, roll_body = tilt_deg(body)
            record = {
                "t": round(self.clock(), 3),
                "paused": bool(paused),
                "cmd_in": [round(float(c), 4) for c in list(cmd_in)[:3]],
                "cmd": [round(float(c), 4) for c in list(cmd_out)[:3]],
                "acc": [round(a, 3) for a in acc],
                "pitch": round(pitch, 2),
                "roll": round(roll, 2),
                "pitch_body": round(pitch_body, 2),
                "roll_body": round(roll_body, 2),
            }
            self._file.write(json.dumps(record) + "\n")
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._file.close()
        except Exception:
            pass
