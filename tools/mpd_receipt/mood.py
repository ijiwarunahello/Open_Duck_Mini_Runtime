"""MPD218 pads and knobs -> the duck's mood -> a 7-element command and events (W57 §2).

The visitor never drives the duck: pads pick a mood, a one-shot gesture or an expression;
knobs set parameters. The engine turns that into a smooth command 20 times per second.
The Runtime clips it again (network_commands.py); the numbers here stay inside those
limits so that what the screen shows is what the duck does.
"""

from __future__ import annotations

import math
import random
import time

from tools.mpd_receipt.runtime_modules import network_commands

VISITOR_HEAD_RANGES = network_commands.VISITOR_HEAD_RANGES
VISITOR_MAX_FORWARD = network_commands.VISITOR_MAX_FORWARD
VISITOR_MAX_YAW_RATE = network_commands.VISITOR_MAX_YAW_RATE
VISITOR_PFF_RANGE = network_commands.VISITOR_PFF_RANGE

MOOD_HOLD_S = 8.0  # a mood falls back to neutral after this long
PAD_COOLDOWN_S = 1.0  # the same pad does nothing again for this long
GESTURE_S = 2.0
EAR_FLICK_S = 0.5

# Pads, bottom row first (the MPD218's pad 1 is bottom left). kind, key, label
PAD_ROWS = [
    [("mood", "happy", "うれしい"), ("mood", "sleepy", "ねむい"),
     ("mood", "curious", "きょうみ"), ("mood", "surprised", "びっくり")],
    [("gesture", "nod", "うなずく"), ("gesture", "look_around", "みまわす"),
     ("gesture", "tilt", "かしげる"), ("gesture", "bow", "おじぎ")],
    [("eyes", "eyes", "め"), ("ears", "ears", "みみ"),
     ("projector", "light", "ひかり"), ("sound", "voice", "なく")],
    [("walk", "teku", "てくてく"), ("walk", "kuru", "くるくる"),
     ("walk", "jitto", "じっと"), ("walk", "kimagure", "きまぐれ")],
]  # fmt: skip
PADS = [pad for row in PAD_ROWS for pad in row]
MOOD_LABELS = {key: label for kind, key, label in PADS if kind == "mood"}
GESTURE_LABELS = {key: label for kind, key, label in PADS if kind == "gesture"}

# Lanes of the score on the screen: one per mood, then one per pad row above it
LANES = ["うれしい", "ねむい", "きょうみ", "びっくり", "しぐさ", "ひょうじょう", "あるく"]

KNOB_DEFAULTS = {
    "energy": 0.6,  # 元気: forward speed cap
    "curiosity": 0.5,  # 好奇心: head sway size and speed
    "whim": 0.3,  # 気まぐれ: turn wobble
    "gesture_size": 0.7,  # 仕草の大きさ
    "tempo": 0.0,  # テンポ: phase_frequency_factor
    "blink": 0.5,  # まばたき: blink interval 1..4 s
}

MOOD_ENERGY = {None: 0.35, "happy": 0.8, "sleepy": 0.12, "curious": 0.6, "surprised": 1.0}
EYE_CYCLE = ("blink", "on", "off")

PITCH_LOW, PITCH_HIGH = VISITOR_HEAD_RANGES[1]
YAW_MAX = VISITOR_HEAD_RANGES[2][1]
ROLL_MAX = VISITOR_HEAD_RANGES[3][1]


def pad_lane(kind: str, key: str) -> int:
    if kind == "mood":
        return LANES.index(MOOD_LABELS[key])
    return {"gesture": 4, "eyes": 5, "ears": 5, "projector": 5, "sound": 5, "walk": 6}[kind]


def blink_interval(knob: float) -> tuple[float, float]:
    mid = 1.0 + 3.0 * knob
    return round(mid * 0.75, 2), round(mid * 1.25, 2)


def wobble(t: float, seed: float) -> float:
    """Smooth noise in -1..1."""
    return (math.sin(t * 0.73 + seed) + math.sin(t * 1.31 + 2 * seed) * 0.6) / 1.6


class MoodEngine:
    def __init__(self, clock=time.monotonic, rng: random.Random | None = None):
        self.clock = clock
        self.rng = rng or random.Random()
        self.knobs = dict(KNOB_DEFAULTS)
        self.mood: str | None = None
        self.mood_at = -1e9
        self.walk_style: str | None = None
        self.walk_at = -1e9
        self.gesture: str | None = None
        self.gesture_at = -1e9
        self.ear_flick_until = -1e9
        self.curious_dir = 1.0
        self.eye_mode = "blink"
        self.mood_set_eyes = False
        self.last_press: dict[int, float] = {}
        self.pending: list[dict] = []
        self.seed = self.rng.uniform(0, 100)
        self._blink_dirty_at: float | None = None

    # -- input -----------------------------------------------------------------

    def press(self, pad: int, walk_allowed: bool = False, degraded: bool = False) -> dict:
        """A pad hit. Returns {"pad", "kind", "key", "label", "lane", "accepted", "why"}."""
        kind, key, label = PADS[pad]
        now = self.clock()
        result = {"pad": pad, "kind": kind, "key": key, "label": label,
                  "lane": pad_lane(kind, key), "accepted": False, "why": ""}
        if now - self.last_press.get(pad, -1e9) < PAD_COOLDOWN_S:
            result["why"] = "cooldown"
            return result
        if degraded and kind in ("mood", "gesture", "walk"):
            result["why"] = "degraded"  # paused or fallen: eyes, ears and sound only
            return result
        if kind == "walk" and not walk_allowed:
            result["why"] = "walk not allowed"
            return result
        self.last_press[pad] = now
        result["accepted"] = True
        if kind == "mood":
            self.set_mood(key, now)
        elif kind == "gesture":
            self.start_gesture(key, now)
        elif kind == "eyes":
            self.eye_mode = EYE_CYCLE[(EYE_CYCLE.index(self.eye_mode) + 1) % len(EYE_CYCLE)]
            self.mood_set_eyes = False
            self.pending.append(self.eyes_event(self.eye_mode))
        elif kind == "ears":
            self.ear_flick_until = now + EAR_FLICK_S
        elif kind == "projector":
            self.pending.append({"type": "projector"})
        elif kind == "sound":
            self.pending.append({"type": "sound"})
        elif kind == "walk":
            self.walk_style, self.walk_at = key, now
        return result

    def knob(self, name: str, value: float) -> None:
        if name not in self.knobs:
            return
        self.knobs[name] = min(max(float(value), 0.0), 1.0)
        if name == "blink":
            self._blink_dirty_at = self.clock()

    def set_mood(self, key: str, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        self.mood, self.mood_at = key, now
        if key == "curious":
            self.curious_dir = self.rng.choice((-1.0, 1.0))
        eyes = {"sleepy": "off", "surprised": "on"}.get(key)
        if eyes:
            self.pending.append(self.eyes_event(eyes))
            self.mood_set_eyes = True
        elif self.mood_set_eyes:
            self.pending.append(self.eyes_event(self.eye_mode))
            self.mood_set_eyes = False

    def start_gesture(self, key: str, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        self.gesture, self.gesture_at = key, now
        self.pending.append({"type": "gesture", "name": key})

    def eyes_event(self, mode: str, interval: tuple[float, float] | None = None) -> dict:
        low, high = interval or blink_interval(self.knobs["blink"])
        return {"type": "eyes", "mode": mode, "min_interval": low, "max_interval": high}

    def notify_last_seconds(self) -> None:
        """Fast blinking: the play is about to end."""
        self.pending.append(self.eyes_event("blink", (0.25, 0.45)))

    def reset(self) -> None:
        if self.mood_set_eyes or self.eye_mode != "blink":
            self.pending.append(self.eyes_event("blink"))
        self.mood = self.walk_style = self.gesture = None
        self.eye_mode = "blink"
        self.mood_set_eyes = False

    # -- output ----------------------------------------------------------------

    def current_mood(self, now: float | None = None) -> str | None:
        now = self.clock() if now is None else now
        if self.mood is not None and now - self.mood_at >= MOOD_HOLD_S:
            self.mood = None
            if self.mood_set_eyes:
                self.pending.append(self.eyes_event(self.eye_mode))
                self.mood_set_eyes = False
        return self.mood

    def energy(self, now: float | None = None) -> float:
        now = self.clock() if now is None else now
        e = MOOD_ENERGY[self.current_mood(now)] + 0.2 * self.knobs["energy"]
        if self.gesture is not None and now - self.gesture_at < GESTURE_S:
            e += 0.15
        return min(e, 1.0)

    def tick(self, mode: str = "play", walk_allowed: bool = False) -> dict:
        """mode: idle | play | print | degraded. Returns cmd, pff, ears, events, mood, energy."""
        now = self.clock()
        mood = self.current_mood(now)
        c = self.knobs["curiosity"]
        sway_hz = 0.08 + 0.22 * c
        pitch = 0.0
        yaw = c * YAW_MAX * math.sin(2 * math.pi * sway_hz * now)
        roll = 0.0
        ears = [0.5, 0.5]
        vx = wz = 0.0

        if mode == "idle" or mode == "print":
            yaw = 0.6 * YAW_MAX * math.sin(2 * math.pi * now / 12.0)  # looking around slowly
            pitch = 0.3 * PITCH_HIGH * math.sin(2 * math.pi * now / 17.0)
        elif mood == "happy":
            pitch = 0.5 * PITCH_HIGH + 0.5 * PITCH_HIGH * math.sin(2 * math.pi * 1.5 * now)
            ears = [0.5 + 0.5 * math.sin(2 * math.pi * 1.2 * now),
                    0.5 - 0.5 * math.sin(2 * math.pi * 1.2 * now)]
            vx, wz = VISITOR_MAX_FORWARD * self.knobs["energy"], 0.15
        elif mood == "sleepy":
            pitch, yaw, ears = PITCH_LOW, 0.2 * yaw, [0.0, 0.0]
        elif mood == "curious":
            yaw = self.curious_dir * 0.8 * YAW_MAX
            roll = self.curious_dir * 0.5 * ROLL_MAX
            vx, wz = 0.4 * VISITOR_MAX_FORWARD * self.knobs["energy"], 0.2 * self.curious_dir
        elif mood == "surprised":
            pitch, yaw, ears = PITCH_HIGH, 0.0, [1.0, 1.0]

        if self.gesture is not None:
            tau = now - self.gesture_at
            if tau >= GESTURE_S:
                self.gesture = None
            elif mode != "degraded":
                a = 0.3 + 0.7 * self.knobs["gesture_size"]
                s = math.sin(math.pi * tau / GESTURE_S)  # 0 -> 1 -> 0 over the gesture
                if self.gesture == "nod":
                    pitch = a * PITCH_LOW * abs(math.sin(2 * math.pi * tau))
                elif self.gesture == "look_around":
                    yaw = a * YAW_MAX * math.sin(2 * math.pi * tau / GESTURE_S)
                elif self.gesture == "tilt":
                    roll = a * ROLL_MAX * s
                elif self.gesture == "bow":
                    pitch, yaw = a * PITCH_LOW * s, 0.0

        if now < self.ear_flick_until:
            ears = [1.0, 1.0]

        if self.walk_style is not None and now - self.walk_at >= MOOD_HOLD_S:
            self.walk_style = None
        if self.walk_style == "teku":
            vx, wz = VISITOR_MAX_FORWARD * self.knobs["energy"], 0.0
        elif self.walk_style == "kuru":
            vx, wz = 0.02, 0.8 * VISITOR_MAX_YAW_RATE
        elif self.walk_style == "jitto":
            vx, wz = 0.0, 0.0
        elif self.walk_style == "kimagure":
            vx = 0.02 + 0.5 * VISITOR_MAX_FORWARD * self.knobs["energy"]
            wz = 0.6 * VISITOR_MAX_YAW_RATE * wobble(now, self.seed)
        if vx > 0:
            wz += self.knobs["whim"] * VISITOR_MAX_YAW_RATE * wobble(now * 1.7, self.seed + 3)

        if mode != "play" or not walk_allowed:
            vx = wz = 0.0
        if mode == "degraded":
            pitch = yaw = roll = 0.0

        if self._blink_dirty_at is not None and now - self._blink_dirty_at > 0.5:
            self._blink_dirty_at = None
            if self.eye_mode == "blink" and not self.mood_set_eyes:
                self.pending.append(self.eyes_event("blink"))

        vx = min(max(vx, 0.0), VISITOR_MAX_FORWARD)
        wz = min(max(wz, -VISITOR_MAX_YAW_RATE), VISITOR_MAX_YAW_RATE)
        cmd = [vx, 0.0, wz, 0.0,
               min(max(pitch, PITCH_LOW), PITCH_HIGH),
               min(max(yaw, -YAW_MAX), YAW_MAX),
               min(max(roll, -ROLL_MAX), ROLL_MAX)]  # fmt: skip
        pff = VISITOR_PFF_RANGE[0] + (VISITOR_PFF_RANGE[1] - VISITOR_PFF_RANGE[0]) * self.knobs["tempo"]
        events, self.pending = self.pending, []
        return {"cmd": [round(v, 4) for v in cmd], "pff": round(pff, 3),
                "ears": [round(min(max(e, 0.0), 1.0), 3) for e in ears],
                "events": events, "mood": mood, "energy": self.energy(now)}
