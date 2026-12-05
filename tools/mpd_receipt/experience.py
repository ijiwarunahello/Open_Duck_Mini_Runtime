"""One visitor's turn: idle -> play (60 s, or 10 s without input) -> print -> idle.

The record of the play (hits, mood energy, estimated distance, a duck's-eye frame) is what
the receipt is drawn from. While the duck is paused or fallen the play goes on, degraded:
only eyes, ears and sound respond (mood.py), and the receipt is still printed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

PLAY_S = 60.0
IDLE_END_S = 10.0
LAST_NOTICE_S = 10.0
HANDOFF_S = 8.0
ENERGY_PERIOD_S = 0.25
FRAME_PERIOD_S = 3.0


@dataclass
class Session:
    started_wall: float
    hits: list = field(default_factory=list)  # (t, lane, label, accepted)
    energy: list = field(default_factory=list)  # (t, 0..1)
    moods: list = field(default_factory=list)  # (t, mood key) when the mood changes
    gestures: dict = field(default_factory=dict)  # key -> count
    knob_turns: int = 0
    dist_m: float = 0.0
    duration_s: float = 0.0
    ended_by: str = ""
    degraded_s: float = 0.0
    walk_allowed_s: float = 0.0
    frames: list = field(default_factory=list)  # (t, jpeg bytes), in memory only

    def frame_near(self, t: float) -> bytes | None:
        if not self.frames:
            return None
        return min(self.frames, key=lambda f: abs(f[0] - t))[1]


class Experience:
    def __init__(self, clock=time.monotonic, wall=time.time, play_s=PLAY_S,
                 idle_end_s=IDLE_END_S, handoff_s=HANDOFF_S):
        self.clock = clock
        self.wall = wall
        self.play_s = play_s
        self.idle_end_s = idle_end_s
        self.handoff_s = handoff_s
        self.state = "idle"
        self.session: Session | None = None
        self.started_at = 0.0
        self.last_input_at = 0.0
        self.print_until = 0.0
        self.last_tick = None
        self.notified_last = False
        self.last_mood = None
        self._next_energy = 0.0
        self._next_frame = 0.0
        self.finished: Session | None = None  # the last finished session (for the screen)

    def elapsed(self) -> float:
        return self.clock() - self.started_at if self.state == "play" else 0.0

    def remaining(self) -> float:
        return max(0.0, self.play_s - self.elapsed()) if self.state == "play" else 0.0

    def input(self, hit: dict | None = None) -> None:
        """A pad or a knob. hit: mood.MoodEngine.press() result for pads, None for knobs."""
        now = self.clock()
        if self.state == "print":
            return
        if self.state == "idle":
            if hit is None:
                return  # turning a knob does not start a play
            self.start(now)
        self.last_input_at = now
        if hit is None:
            self.session.knob_turns += 1
            return
        t = round(now - self.started_at, 2)
        self.session.hits.append((t, hit["lane"], hit["label"], hit["accepted"]))
        if hit["accepted"] and hit["kind"] == "gesture":
            self.session.gestures[hit["key"]] = self.session.gestures.get(hit["key"], 0) + 1

    def start(self, now: float) -> None:
        self.state = "play"
        self.session = Session(started_wall=self.wall())
        self.started_at = self.last_input_at = now
        self.last_tick = now
        self.notified_last = False
        self.last_mood = None
        self._next_energy = self._next_frame = now

    def end_now(self, why: str = "operator") -> Session | None:
        if self.state != "play":
            return None
        return self._finish(self.clock(), why)

    def _finish(self, now: float, why: str) -> Session:
        session = self.session
        session.duration_s = round(min(now - self.started_at, self.play_s), 1)
        session.ended_by = why
        self.state = "print"
        self.print_until = now + self.handoff_s
        self.finished = session
        self.session = None
        return session

    def update(self, duck: dict, mood: str | None, energy: float, frame: bytes | None = None) -> dict:
        """Call every tick. Returns {"finished": Session | None, "notify_last": bool}."""
        now = self.clock()
        out = {"finished": None, "notify_last": False}
        if self.state == "print":
            if now >= self.print_until:
                self.state = "idle"
            return out
        if self.state != "play":
            return out

        s = self.session
        dt = now - self.last_tick if self.last_tick is not None else 0.0
        self.last_tick = now
        t = now - self.started_at
        if duck.get("status") == "ok":
            s.dist_m += abs(float(duck["cmd"][0])) * dt  # the command, not the real motion
            if duck.get("walk_allowed"):
                s.walk_allowed_s += dt
        elif duck.get("status") in ("paused", "fallen"):
            s.degraded_s += dt
        if mood != self.last_mood:
            s.moods.append((round(t, 2), mood))
            self.last_mood = mood
        if now >= self._next_energy:
            s.energy.append((round(t, 2), round(energy, 3)))
            self._next_energy = now + ENERGY_PERIOD_S
        if frame is not None and now >= self._next_frame:
            s.frames.append((round(t, 2), frame))
            self._next_frame = now + FRAME_PERIOD_S

        if not self.notified_last and t >= self.play_s - LAST_NOTICE_S:
            self.notified_last = True
            out["notify_last"] = True
        if t >= self.play_s:
            out["finished"] = self._finish(now, "time")
        elif now - self.last_input_at >= self.idle_end_s:
            out["finished"] = self._finish(now, "idle")
        return out
