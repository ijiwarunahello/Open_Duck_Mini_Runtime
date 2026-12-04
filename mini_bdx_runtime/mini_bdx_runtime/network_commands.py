"""Walk commands from the network, for visitor experiences (fork addition, off by default).

A booth PC (tools/mpd_receipt) turns a visitor's input into a "mood" and sends the walk
loop a 7-element command plus events over UDP, 20 times per second:

    {"v": 1, "seq": 812, "cmd": [vx, vy, wz, neck_pitch, head_pitch, head_yaw, head_roll],
     "pff": 1.05, "ears": [0.2, 0.8],
     "events": [{"id": 17, "type": "eyes", "mode": "on"}]}

The visitor never drives the duck directly. Safety lives here, on the robot:

- Visitor limits: forward 0..0.08 m/s, no backward or sideways motion, turn +-0.5 rad/s,
  each head axis within 60 % of the controller's range, phase_frequency_factor 1.0..1.15.
- The head moves at a limited speed (command_ramp only limits the walk axes).
- Walking needs the operator's permission (Y on the controller). The default is head only,
  and nothing on the network can grant it.
- The operator's controller wins: any non-neutral input keeps it in charge for 2 s.
  Pause (A) stays on the controller only.
- No packet for 0.5 s: the network command falls back to neutral, and the walk loop's
  deceleration ramp brings the duck to a stop.
- Events of the same type run at most once per second.

Events are repeated in a few consecutive packets (UDP may drop one) and carry an
increasing id, so each one runs once.
"""

from __future__ import annotations

import json
import socket
import time

import numpy as np

NEUTRAL = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

# Visitor limits. The head bounds are 60 % of the controller's ranges
# (xbox_controller.py: head pitch -0.3..0.15, yaw and roll +-0.5). The controller never
# moves neck_pitch (it stays 0), so visitors cannot either.
VISITOR_MAX_FORWARD = 0.08  # m/s, the controller allows 0.15
VISITOR_MAX_YAW_RATE = 0.5  # rad/s, the controller allows 1.0
HEAD_SHARE = 0.6
VISITOR_HEAD_RANGES = (
    (0.0, 0.0),  # neck_pitch
    (-0.3 * HEAD_SHARE, 0.15 * HEAD_SHARE),  # head_pitch
    (-0.5 * HEAD_SHARE, 0.5 * HEAD_SHARE),  # head_yaw
    (-0.5 * HEAD_SHARE, 0.5 * HEAD_SHARE),  # head_roll
)
VISITOR_PFF_RANGE = (1.0, 1.15)  # LB on the controller gives 1.3

NETWORK_WATCHDOG_S = 0.5
GAMEPAD_PRIORITY_S = 2.0
EVENT_MIN_INTERVAL_S = 1.0
DEFAULT_PORT = 8093
MAX_STEP_DT_S = 0.1
DEFAULT_MAX_HEAD_RATE = 1.0  # rad/s per head axis
EVENT_TYPES = ("gesture", "eyes", "projector", "sound")
EYE_MODES = ("blink", "on", "off")
# A sender that restarts counts from 0 again; accept that instead of ignoring it forever.
SEQ_RESTART_GAP = 1000


def clip(value, low, high):
    return float(min(max(float(value), low), high))


def clip_visitor_command(cmd, walk_allowed: bool) -> list[float]:
    """Visitor limits for a 7-element command. Never moves backward or sideways."""
    cmd = [float(c) for c in cmd]
    out = [0.0] * 7
    if walk_allowed:
        out[0] = clip(cmd[0], 0.0, VISITOR_MAX_FORWARD)
        out[2] = clip(cmd[2], -VISITOR_MAX_YAW_RATE, VISITOR_MAX_YAW_RATE)
    for i, (low, high) in enumerate(VISITOR_HEAD_RANGES):
        out[3 + i] = clip(cmd[3 + i], low, high)
    return out


def clip_visitor_pff(pff, walk_allowed: bool) -> float:
    if not walk_allowed or pff is None:
        return 1.0
    return clip(pff, *VISITOR_PFF_RANGE)


class HeadRateLimiter:
    """Moves the head commands (indices 3..6) toward the target at max_rate rad/s.

    dt is the time since the previous call (the walk loop runs at 50 Hz, 10 Hz when paused).
    """

    def __init__(self, max_rate: float):
        self.max_rate = max_rate
        self.current = [0.0] * 4

    def apply(self, cmd, dt: float) -> list[float]:
        cmd = [float(c) for c in cmd]
        max_step = self.max_rate * max(dt, 0.0) if self.max_rate > 0 else None
        for i in range(4):
            target = cmd[3 + i]
            if max_step is None:
                self.current[i] = target
            else:
                delta = target - self.current[i]
                if abs(delta) <= max_step * (1 + 1e-9):
                    self.current[i] = target
                else:
                    self.current[i] += max_step * float(np.sign(delta))
            cmd[3 + i] = self.current[i]
        return cmd


class EventLimiter:
    """At most one event of each type per min_interval seconds."""

    def __init__(self, min_interval: float = EVENT_MIN_INTERVAL_S, clock=time.monotonic):
        self.min_interval = min_interval
        self.clock = clock
        self._last: dict[str, float] = {}

    def allow(self, kind: str) -> bool:
        now = self.clock()
        last = self._last.get(kind)
        if last is not None and now - last < self.min_interval:
            return False
        self._last[kind] = now
        return True


def parse_packet(data: bytes) -> dict | None:
    try:
        msg = json.loads(data)
        if not isinstance(msg, dict):
            return None
        seq = int(msg["seq"])
        cmd = [float(c) for c in msg["cmd"]]
        if len(cmd) != 7 or not all(np.isfinite(cmd)):
            return None
        pff = msg.get("pff")
        pff = float(pff) if pff is not None and np.isfinite(float(pff)) else None
        ears = msg.get("ears")
        if ears is not None:
            ears = [clip(e, 0.0, 1.0) for e in ears][:2]
            if len(ears) != 2:
                ears = None
        events = [e for e in msg.get("events", []) if isinstance(e, dict) and "id" in e]
        return {"seq": seq, "cmd": cmd, "pff": pff, "ears": ears, "events": events}
    except (ValueError, TypeError, KeyError):
        return None


class NetworkCommandSource:
    """Non-blocking UDP receiver. poll() once per control cycle."""

    def __init__(self, port: int = DEFAULT_PORT, host: str = "0.0.0.0", clock=time.monotonic,
                 sock: socket.socket | None = None):
        self.clock = clock
        if sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((host, port))
        sock.setblocking(False)
        self.sock = sock
        self.last_seq: int | None = None
        self.last_event_id: int | None = None
        self.last_packet_at: float | None = None
        self.latest: dict | None = None
        self.peer = None

    def poll(self) -> list[dict]:
        """Read every pending datagram. Returns the new events, in order."""
        new_events = []
        while True:
            try:
                data, peer = self.sock.recvfrom(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            msg = parse_packet(data)
            if msg is None:
                continue
            seq = msg["seq"]
            restarted = self.last_seq is not None and seq < self.last_seq - SEQ_RESTART_GAP
            if self.last_seq is not None and seq <= self.last_seq and not restarted:
                continue  # late or duplicated datagram
            if restarted or peer != self.peer:
                self.last_event_id = None
            self.peer = peer
            self.last_seq = seq
            self.latest = msg
            self.last_packet_at = self.clock()
            for event in sorted(msg["events"], key=lambda e: int(e["id"])):
                event_id = int(event["id"])
                if self.last_event_id is None or event_id > self.last_event_id:
                    self.last_event_id = event_id
                    new_events.append(event)
        return new_events

    def fresh(self) -> bool:
        return (
            self.last_packet_at is not None
            and self.clock() - self.last_packet_at <= NETWORK_WATCHDOG_S
        )

    def command(self) -> tuple[list[float], float | None, list[float] | None]:
        """(cmd, pff, ears) of the latest packet, or neutral when it is older than 0.5 s."""
        if not self.fresh() or self.latest is None:
            return list(NEUTRAL), None, None
        return list(self.latest["cmd"]), self.latest["pff"], self.latest["ears"]

    def close(self) -> None:
        self.sock.close()


def gamepad_is_neutral(cmd, left_trigger=0.0, right_trigger=0.0, buttons=None) -> bool:
    if any(abs(float(c)) > 1e-6 for c in cmd):
        return False
    if left_trigger or right_trigger:
        return False
    if buttons is not None:
        for name in ("A", "B", "X", "Y", "LB", "RB", "dpad_up", "dpad_down"):
            button = getattr(buttons, name, None)
            if button is not None and button.is_pressed:
                return False
    return True


class CommandArbiter:
    """Chooses between the operator's controller and the network, every control cycle."""

    def __init__(self, source: NetworkCommandSource,
                 max_head_rate: float = DEFAULT_MAX_HEAD_RATE, clock=time.monotonic,
                 event_limiter: EventLimiter | None = None, max_recent_events: int = 8):
        self.source = source
        self.clock = clock
        self.head = HeadRateLimiter(max_head_rate)
        self.last_step_at: float | None = None
        self.events = event_limiter or EventLimiter(clock=clock)
        self.walk_allowed = False
        self.gamepad_active_until = -1.0
        self.active = "idle"
        self.recent_events: list[dict] = []
        self.max_recent_events = max_recent_events

    def toggle_walk(self) -> bool:
        self.walk_allowed = not self.walk_allowed
        return self.walk_allowed

    def step(self, gamepad_cmd, left_trigger=0.0, right_trigger=0.0, buttons=None) -> dict:
        """Returns {"cmd", "pff", "ears", "source", "events"}.

        pff is None when the caller keeps its own phase frequency (controller in charge);
        ears is None when the caller keeps the triggers.
        """
        now = self.clock()
        new_events = self.source.poll()
        if not gamepad_is_neutral(gamepad_cmd, left_trigger, right_trigger, buttons):
            self.gamepad_active_until = now + GAMEPAD_PRIORITY_S

        pff = None
        ears = None
        if now < self.gamepad_active_until:
            self.active = "gamepad"
            cmd = [float(c) for c in gamepad_cmd]
        elif self.source.fresh():
            self.active = "network"
            net_cmd, net_pff, ears = self.source.command()
            cmd = clip_visitor_command(net_cmd, self.walk_allowed)
            pff = clip_visitor_pff(net_pff, self.walk_allowed)
        else:
            # Nobody is driving: the controller's (neutral) command, ramped down by the loop
            self.active = "idle"
            cmd = [float(c) for c in gamepad_cmd]

        # A long gap (start-up, a stall) must not let the head jump: at most 0.1 s per step
        dt = 0.0 if self.last_step_at is None else min(now - self.last_step_at, MAX_STEP_DT_S)
        self.last_step_at = now
        cmd = self.head.apply(cmd, dt)

        executed = []
        for event in new_events:
            kind = str(event.get("type", ""))
            if kind not in EVENT_TYPES:
                continue
            if not self.events.allow(kind):
                continue
            record = {k: v for k, v in event.items() if isinstance(v, (str, int, float, bool))}
            executed.append(record)
            self.recent_events.append(record)
        del self.recent_events[: -self.max_recent_events]
        return {"cmd": cmd, "pff": pff, "ears": ears, "source": self.active, "events": executed}
