"""A pretend duck for rehearsals and tests: the walk loop's network input plus pi_stream.

It receives the booth's UDP commands with the real network_commands.CommandArbiter (the
same clipping, head speed limit, watchdog and event limits as the Runtime), ramps them like
the walk loop, and serves pi_stream's /state.json, /frame.jpg and /stream.mjpg with
made-up 64x64 frames (the real camera sends 64x64, sideways).

    python -m tools.mpd_receipt.fake_runtime                       # head only
    python -m tools.mpd_receipt.fake_runtime --walk --script "pause@20-30,fall@40-45"
    python -m tools.mpd_receipt --duck 127.0.0.1 --pi http://127.0.0.1:8091 ...
"""

from __future__ import annotations

import argparse
import io
import math
import random
import threading
import time

from tools.duck_vision.mjpeg import LatestFrame
from tools.duck_vision.pi_stream import RobotState, make_server
from tools.mpd_receipt.runtime_modules import command_ramp, network_commands

DecelRamp = command_ramp.DecelRamp
CommandArbiter = network_commands.CommandArbiter
NetworkCommandSource = network_commands.NetworkCommandSource
DEFAULT_PORT = network_commands.DEFAULT_PORT

CONTROL_HZ = 50
TELEMETRY_HZ = 10
UPRIGHT = [0.0, 0.0, 9.81]
ON_ITS_SIDE = [9.81, 0.0, 0.5]


def parse_script(spec: str | None) -> list[tuple[str, float, float]]:
    """"pause@20-30,fall@40-45" -> [("pause", 20, 30), ("fall", 40, 45)] (seconds from start)."""
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        what, _, span = part.partition("@")
        start, _, end = span.partition("-")
        if what not in ("pause", "fall"):
            raise ValueError(f"unknown script item {what!r} (pause or fall)")
        out.append((what, float(start), float(end)))
    return out


def scripted(script, t: float) -> tuple[bool, bool]:
    paused = any(w == "pause" and a <= t < b for w, a, b in script)
    fallen = any(w == "fall" and a <= t < b for w, a, b in script)
    return paused, fallen


def make_frame(t: float, rng: random.Random) -> bytes:
    from PIL import Image, ImageDraw

    # Like the real camera: 64x64 (pi_stream asks rpicam-vid for 64x48, the MJPEG comes out
    # square) and sideways, as the camera is mounted on its side. Drawn upright, then turned
    # counterclockwise; the booth's --camera-rotate 90 turns it upright again.
    img = Image.new("L", (64, 64), 30)
    d = ImageDraw.Draw(img)
    x = 32 + 14 * math.sin(t * 0.7)
    y = 26 + 6 * math.sin(t * 1.3)
    d.ellipse((x - 11, y - 13, x + 11, y + 13), fill=200)  # a visitor's head, roughly
    d.rectangle((x - 16, y + 12, x + 16, 64), fill=150)
    for _ in range(40):
        img.putpixel((rng.randrange(64), rng.randrange(64)), rng.randrange(20, 90))
    img = img.transpose(Image.Transpose.ROTATE_90)  # counterclockwise: the sideways mount
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class FakeDuck:
    def __init__(self, udp_port: int, walk: bool, script, max_head_rate: float = 1.0,
                 decel_time: float = 0.4, log=print, host: str = "0.0.0.0"):
        self.source = NetworkCommandSource(port=udp_port, host=host)
        self.arbiter = CommandArbiter(self.source, max_head_rate=max_head_rate)
        self.arbiter.walk_allowed = walk
        self.ramp = DecelRamp(decel_time, 1 / CONTROL_HZ)
        self.script = script
        self.robot = RobotState()
        self.log = log
        self.started = time.monotonic()
        self.executed: list[dict] = []

    def run(self, stop: threading.Event) -> None:
        next_tel = 0.0
        next_report = time.monotonic() + 5.0
        while not stop.is_set():
            now = time.monotonic()
            t = now - self.started
            paused, fallen = scripted(self.script, t)
            out = self.arbiter.step([0.0] * 7)
            for e in out["events"]:
                self.executed.append(e)
                self.log(f"fake duck: event {e}")
            cmd = out["cmd"] if paused else self.ramp.apply(out["cmd"])
            if now >= next_tel:
                next_tel = now + 1 / TELEMETRY_HZ
                self.robot.put({
                    "t": time.time(), "paused": paused, "cmd": [round(c, 3) for c in cmd],
                    "acc": ON_ITS_SIDE if fallen else UPRIGHT, "gyro": [0.0, 0.0, 0.0],
                    "source": out["source"], "walk_allowed": self.arbiter.walk_allowed,
                    "events": list(self.arbiter.recent_events),
                })
            if now >= next_report:
                next_report = now + 5.0
                self.log(f"fake duck: t={t:.0f}s source={out['source']} seq={self.source.last_seq} "
                         f"paused={paused} fallen={fallen} cmd={[round(c, 3) for c in cmd]}")
            stop.wait(1 / CONTROL_HZ)


def run_frames(latest: LatestFrame, stop: threading.Event, fps: int = 10) -> None:
    rng = random.Random(1)
    t0 = time.monotonic()
    while not stop.is_set():
        latest.put(make_frame(time.monotonic() - t0, rng))
        stop.wait(1 / fps)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--udp-port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--http-port", type=int, default=8091)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--walk", action="store_true", help="as if the operator pressed Y (walking allowed)")
    ap.add_argument("--script", help='e.g. "pause@20-30,fall@40-45" (seconds from start)')
    ap.add_argument("--no-camera", action="store_true", help="serve no frames (the receipt falls back to the pet)")
    args = ap.parse_args(argv)

    stop = threading.Event()
    duck = FakeDuck(args.udp_port, args.walk, parse_script(args.script), host=args.host)
    latest = LatestFrame()
    if not args.no_camera:
        threading.Thread(target=run_frames, args=(latest, stop), daemon=True).start()
    threading.Thread(target=duck.run, args=(stop,), daemon=True).start()
    server = make_server(latest, args.http_port, host=args.host, robot=duck.robot)
    print(f"fake duck: UDP {args.host}:{args.udp_port}, pi_stream http://{args.host}:{args.http_port} "
          f"walk={args.walk} script={args.script or '-'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
