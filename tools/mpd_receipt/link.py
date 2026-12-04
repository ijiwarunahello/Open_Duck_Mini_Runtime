"""Talking to the duck: commands out (UDP, network_commands.py), state and frames in (pi_stream)."""

from __future__ import annotations

import io
import json
import math
import socket
import threading
import time

from tools.duck_vision.booth_server import StateRelay, poll_state, pull_stream
from tools.duck_vision.mjpeg import LatestFrame

EVENT_REPEAT_S = 0.3  # each event rides in every packet for this long (UDP may drop one)
STATE_STALE_S = 2.0
FALL_TILT_DEG = 55.0
FALL_HOLD_S = 0.3
UPRIGHT_TILT_DEG = 20.0
UPRIGHT_HOLD_S = 1.0
CAMERA_ROTATIONS = (0, 90, 180, 270)


def rotate_jpeg(jpeg: bytes, degrees: int) -> bytes:
    """Rotates a JPEG clockwise by 0/90/180/270 degrees (duck_vision's `rot` convention:
    the camera is mounted sideways, so 90 turns its frame (64x64 on the real duck) upright)."""
    if degrees % 360 == 0:
        return jpeg
    from PIL import Image

    turn = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
            270: Image.Transpose.ROTATE_90}[degrees % 360]  # PIL turns counterclockwise
    img = Image.open(io.BytesIO(jpeg))
    buf = io.BytesIO()
    img.convert("RGB").transpose(turn).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class CommandSender:
    """Sends {"seq", "cmd", "pff", "ears", "events"} to the walk loop's UDP port."""

    def __init__(self, address: tuple[str, int], clock=time.monotonic):
        self.address = address
        self.clock = clock
        self.seq = 0
        self.next_event_id = int(time.time() * 1000) % 1_000_000_000  # restarts count up too
        self.recent: list[tuple[float, dict]] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.errors = 0

    def packet(self, cmd, pff=None, ears=None, events=()) -> dict:
        now = self.clock()
        for event in events:
            self.next_event_id += 1
            self.recent.append((now, {**event, "id": self.next_event_id}))
        self.recent = [(t, e) for t, e in self.recent if now - t <= EVENT_REPEAT_S]
        self.seq += 1
        msg = {"v": 1, "seq": self.seq, "cmd": [float(c) for c in cmd],
               "events": [e for _, e in self.recent]}
        if pff is not None:
            msg["pff"] = float(pff)
        if ears is not None:
            msg["ears"] = [float(e) for e in ears]
        return msg

    def send(self, cmd, pff=None, ears=None, events=()) -> dict:
        msg = self.packet(cmd, pff, ears, events)
        try:
            self.sock.sendto(json.dumps(msg).encode(), self.address)
        except OSError:
            self.errors += 1
        return msg


def tilt_deg(acc) -> float | None:
    try:
        x, y, z = (float(a) for a in acc)
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(x * x + y * y + z * z)
    if norm < 1e-6:
        return None
    return math.degrees(math.acos(min(max(abs(z) / norm, -1.0), 1.0)))


class FallDetector:
    """Same rule as the duck_vision page: tilted over 55 deg for 0.3 s; upright 1 s to recover."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.fallen = False
        self._since: float | None = None

    def update(self, acc) -> bool:
        now = self.clock()
        tilt = tilt_deg(acc)
        if tilt is None:
            return self.fallen
        condition = tilt < UPRIGHT_TILT_DEG if self.fallen else tilt > FALL_TILT_DEG
        if not condition:
            self._since = None
        elif self._since is None:
            self._since = now
        elif now - self._since >= (UPRIGHT_HOLD_S if self.fallen else FALL_HOLD_S):
            self.fallen = not self.fallen
            self._since = None
        return self.fallen


def read_duck(snapshot: dict, falls: FallDetector) -> dict:
    """pi_stream's /state.json -> {"status", "walk_allowed", "cmd", "source", "events", "age_s"}.

    status: offline (no telemetry), fallen, paused, ok.
    """
    state = snapshot.get("state") if isinstance(snapshot, dict) else None
    age = snapshot.get("age_s") if isinstance(snapshot, dict) else None
    if not isinstance(state, dict) or age is None or age > STATE_STALE_S:
        return {"status": "offline", "walk_allowed": False, "cmd": [0.0] * 7,
                "source": None, "events": [], "age_s": age}
    fallen = falls.update(state.get("acc"))
    status = "fallen" if fallen else "paused" if state.get("paused") else "ok"
    return {
        "status": status,
        "walk_allowed": bool(state.get("walk_allowed", False)),
        "cmd": state.get("cmd") or [0.0] * 7,
        "source": state.get("source"),
        "events": state.get("events") or [],
        "age_s": age,
    }


class DuckLink:
    """Polls pi_stream's /state.json and /stream.mjpg in the background."""

    def __init__(self, pi_url: str, clock=time.monotonic, rotate: int = 90):
        if rotate % 360 not in CAMERA_ROTATIONS:
            raise ValueError(f"camera rotation must be one of {CAMERA_ROTATIONS}, not {rotate}")
        self.pi_url = pi_url.rstrip("/")
        self.rotate = rotate % 360
        self._rotated = (None, None)  # (raw frame, rotated frame): rotate each frame once
        self.relay = StateRelay()
        self.frames = LatestFrame()
        self.falls = FallDetector(clock)
        self.stop = threading.Event()

    def start(self, log=print) -> None:
        threading.Thread(target=poll_state, args=(self.pi_url + "/state.json", self.relay, self.stop),
                         daemon=True).start()
        threading.Thread(target=pull_stream, args=(self.pi_url + "/stream.mjpg", self.frames, self.stop),
                         kwargs={"log": log}, daemon=True).start()

    def duck(self) -> dict:
        try:
            snapshot = json.loads(self.relay.get())
        except ValueError:
            snapshot = {}
        return read_duck(snapshot, self.falls)

    def frame(self, max_age_s: float = 1.0) -> bytes | None:
        _, frame = self.frames.get()
        age = self.frames.age()
        if frame is None or age is None or age > max_age_s:
            return None
        raw, rotated = self._rotated
        if raw is not frame:
            try:
                rotated = rotate_jpeg(frame, self.rotate)
            except OSError:  # not a JPEG we can read: pass it on as it came
                rotated = frame
            self._rotated = (frame, rotated)
        return rotated
