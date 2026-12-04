"""MPD218 x duck x receipt booth (runs on the booth Linux laptop).

    uv run --no-project --with-requirements tools/mpd_receipt/requirements.txt \\
        python -m tools.mpd_receipt --duck ducktronics.local --printer-device 08:B1:63:AD:C5:CD

Open http://localhost:8094 (tools/mpd_receipt/kiosk.sh shows it full screen on the second
display). Pads and knobs -> mood (mood.py) -> UDP 20 Hz to the walk loop
(network_commands.py); the play is recorded (experience.py), its receipt queued on disk
(spool.py) and printed by a worker through phomemo serve or the phomemo CLI (printer.py).

Operator keys on the page: M = MIDI monitor, R = reprint the failed receipts,
E = end the current play now, F = full screen.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tools.mpd_receipt import receipt
from tools.mpd_receipt.experience import PLAY_S, Experience
from tools.mpd_receipt.link import CommandSender, DuckLink
from tools.mpd_receipt.midi import MidiInput, MidiLog, MidiMap
from tools.mpd_receipt.mood import LANES, PAD_ROWS, PADS, MoodEngine
from tools.mpd_receipt.printer import CliPrinter, FilePrinter, PrinterRouter, ServePrinter
from tools.mpd_receipt.spool import PrintWorker, Spool

HERE = os.path.dirname(__file__)
STATIC_DIR = os.path.join(HERE, "static")
TICK_HZ = 20
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
}


class Booth:
    def __init__(self, engine: MoodEngine, experience: Experience, sender: CommandSender,
                 duck_link, spool: Spool, printer: PrinterRouter, midi_map: MidiMap,
                 midi_log: MidiLog, pet_sheet: str | None = None, qr: str = receipt.DEFAULT_QR,
                 log=print, clock=time.monotonic):
        self.engine = engine
        self.exp = experience
        self.sender = sender
        self.duck_link = duck_link
        self.spool = spool
        self.printer = printer
        self.midi_map = midi_map
        self.midi_log = midi_log
        self.pet_sheet = pet_sheet
        self.qr = qr
        self.log = log
        self.clock = clock
        self.inbox: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.monitor = False
        self.midi_inputs: list[MidiInput] = []
        self.last_pad: dict | None = None
        self.last_pad_at = -1e9
        self.handoff: int | None = None
        self.duck = {"status": "offline", "walk_allowed": False, "cmd": [0.0] * 7, "source": None,
                     "events": [], "age_s": None}
        self.last_out: dict = {}
        self.seen_duck_events: set = set()
        self.duck_events: list = []

    # -- inputs ----------------------------------------------------------------

    def handle_midi(self, d: dict) -> None:
        mapped = self.midi_map.lookup(d)
        meaning = ""
        degraded = self.duck["status"] in ("paused", "fallen")
        if mapped and mapped[0] == "pad":
            hit = self.engine.press(mapped[1], walk_allowed=self.duck["walk_allowed"], degraded=degraded)
            meaning = f"pad {mapped[1] + 1} {hit['label']}" + ("" if hit["accepted"] else f" ({hit['why']})")
            self.exp.input(hit)
            self.last_pad, self.last_pad_at = hit, self.clock()
        elif mapped and mapped[0] == "knob":
            self.engine.knob(mapped[1], mapped[2])
            meaning = f"knob {mapped[1]} {mapped[2]:.2f}"
            self.exp.input(None)
        self.midi_log.add({k: v for k, v in d.items() if k != "port"}, meaning, d.get("port", ""))

    def action(self, name: str) -> dict:
        if name == "monitor":
            self.monitor = not self.monitor
            self.midi_log.note(f"monitor {'on' if self.monitor else 'off'}")
            return {"monitor": self.monitor}
        if name == "reprint":
            moved = self.spool.requeue_failed()
            self.log(f"operator: reprint {moved}")
            return {"requeued": moved}
        if name == "end":
            session = self.exp.end_now("operator")
            if session is not None:
                self.finish(session)
            return {"ended": session is not None}
        return {"error": f"unknown action {name}"}

    # -- loop ------------------------------------------------------------------

    def tick(self) -> None:
        while True:
            try:
                self.handle_midi(self.inbox.get_nowait())
            except queue.Empty:
                break
        self.duck = self.duck_link.duck()
        for e in self.duck.get("events", []):
            key = e.get("id")
            if key is not None and key not in self.seen_duck_events:
                self.seen_duck_events.add(key)
                self.duck_events = (self.duck_events + [e])[-8:]
        degraded = self.duck["status"] in ("paused", "fallen")
        mode = self.exp.state
        if mode == "play" and degraded:
            mode = "degraded"
        out = self.engine.tick(mode, walk_allowed=self.duck["walk_allowed"])
        result = self.exp.update(self.duck, out["mood"], out["energy"], self.duck_link.frame())
        if result["notify_last"]:
            self.engine.notify_last_seconds()
        if result["finished"] is not None:
            self.finish(result["finished"])
        self.sender.send(out["cmd"], out["pff"], out["ears"], out["events"])
        with self.lock:
            self.last_out = out

    def finish(self, session) -> None:
        number = self.spool.next_number()
        try:
            layout = receipt.receipt_for(session, number, self.pet_sheet, self.qr)
        except Exception as e:  # never lose the play over a drawing bug: say so and go on
            self.log(f"receipt: No.{number:04d} could not be drawn: {e!r}")
            return
        self.spool.enqueue(number, layout)
        self.handoff = number
        self.engine.reset()
        self.engine.start_gesture("bow")
        self.log(f"play: No.{number:04d} ended ({session.ended_by}), {len(session.hits)} hits, "
                 f"{session.dist_m:.2f} m, camera={layout['_meta']['camera']}")

    def run(self, stop: threading.Event) -> None:
        period = 1.0 / TICK_HZ
        while not stop.is_set():
            started = time.monotonic()
            try:
                self.tick()
            except Exception as e:  # keep the booth alive; the duck's watchdog stops it meanwhile
                self.log(f"booth: tick failed: {e!r}")
            stop.wait(max(0.0, period - (time.monotonic() - started)))

    # -- screen ----------------------------------------------------------------

    def handoff_state(self) -> dict | None:
        if self.handoff is None:
            return None
        state = self.spool.state_of(self.handoff)
        summary = self.spool.summary()
        ahead = [n for n in summary["pending"] if n < self.handoff]
        if summary["printing"] is not None and summary["printing"] != self.handoff:
            ahead.append(summary["printing"])
        later = state == "failed" or (state == "pending" and len(ahead) > 0)
        return {"number": self.handoff, "state": state, "later": later, "ahead": len(ahead)}

    def snapshot(self) -> dict:
        with self.lock:
            out = dict(self.last_out)
        session = self.exp.session or (self.exp.finished if self.exp.state == "print" else None)
        hits = [[t, lane, ok] for t, lane, _, ok in session.hits] if session else []
        active = []
        mood = out.get("mood")
        for i, (kind, key, _) in enumerate(PADS):
            if (kind == "mood" and key == mood) or (kind == "walk" and key == self.engine.walk_style):
                active.append(i)
            if kind == "gesture" and key == self.engine.gesture:
                active.append(i)
        last_pad = None
        if self.last_pad is not None and self.clock() - self.last_pad_at < 0.6:
            last_pad = {"pad": self.last_pad["pad"], "accepted": self.last_pad["accepted"]}
        printer = self.printer.status()
        summary = self.spool.summary()
        printer.update({"pending": summary["pending"], "failed": summary["failed"],
                        "printing": summary["printing"]})
        if self.midi_inputs:
            ports = [m.port_name for m in self.midi_inputs if m.port_name]
            errors = [m.error for m in self.midi_inputs if m.error]
            midi = {"port": ", ".join(ports) or None, "error": " / ".join(errors) or None}
        else:
            midi = {"port": None, "error": "midi off"}
        midi.update({"count": self.midi_log.count, "recent": self.midi_log.recent()})
        return {
            "state": self.exp.state,
            "play_s": self.exp.play_s,
            "elapsed": round(self.exp.elapsed(), 2),
            "remaining": round(self.exp.remaining(), 1),
            "duration": session.duration_s if session and self.exp.state == "print" else None,
            "hits": hits,
            "count": len(hits),
            "lanes": LANES,
            "pads": [[label for _, _, label in row] for row in PAD_ROWS],
            "mood": mood,
            "active_pads": active,
            "last_pad": last_pad,
            "walk_allowed": self.duck["walk_allowed"],
            "camera_rotate": getattr(self.duck_link, "rotate", 0),
            "duck": {"status": self.duck["status"], "source": self.duck["source"],
                     "age_s": self.duck["age_s"], "events": self.duck_events},
            "handoff": self.handoff_state() if self.exp.state != "play" else None,
            "printer": printer,
            "midi": midi,
            "monitor": self.monitor,
            "knobs": dict(self.engine.knobs),
            "sent": {"cmd": out.get("cmd"), "pff": out.get("pff"), "ears": out.get("ears"),
                     "seq": self.sender.seq},
        }


def make_server(booth: Booth, port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                path = "/static/index.html"
            if path.startswith("/static/"):
                name = path[len("/static/"):]
                if name in os.listdir(STATIC_DIR):
                    with open(os.path.join(STATIC_DIR, name), "rb") as f:
                        body = f.read()
                    self._send(200, body, CONTENT_TYPES.get(os.path.splitext(name)[1], "application/octet-stream"))
                    return
            elif path == "/state.json":
                self._send(200, json.dumps(booth.snapshot(), ensure_ascii=False).encode(), CONTENT_TYPES[".json"])
                return
            elif path == "/frame.jpg":
                frame = booth.duck_link.frame()
                if frame is None:
                    self._send(204, b"", "image/jpeg")
                else:
                    self._send(200, frame, "image/jpeg")
                return
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path.startswith("/action/"):
                result = booth.action(path[len("/action/"):])
                self._send(200, json.dumps(result).encode(), CONTENT_TYPES[".json"])
                return
            self._send(404, b"not found", "text/plain")

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def build_printer(args, data_dir: str) -> PrinterRouter:
    serve = ServePrinter(args.serve) if args.serve else None
    cli = None
    if args.printer.startswith("file:"):
        cli = FilePrinter(os.path.expanduser(args.printer[5:]), phomemo=args.phomemo)
    elif args.printer == "phomemo" and args.phomemo:
        cli = CliPrinter(os.path.expanduser(args.phomemo), args.printer_device, os.path.join(data_dir, "tmp"))
    return PrinterRouter(serve, cli, attempts=args.print_attempts)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--duck", default="ducktronics.local", help="duck's host (walk loop UDP and pi_stream)")
    ap.add_argument("--duck-port", type=int, default=8093, help="walk loop's network_commands port")
    ap.add_argument("--pi", help="pi_stream base URL (default http://DUCK:8091)")
    ap.add_argument("--midi-port", default="MPD218", help="MIDI input names (substrings, comma separated)")
    ap.add_argument("--midi-map", default=os.path.join(HERE, "mpd218.json"))
    ap.add_argument("--serve", default="http://127.0.0.1:8095", help="phomemo serve URL ('' to skip)")
    ap.add_argument("--printer", default="phomemo", help="fallback: 'phomemo' (CLI), 'file:DIR' (no paper), or 'none'")
    ap.add_argument("--phomemo", default=os.environ.get("PHOMEMO", "phomemo"), help="phomemo binary for the CLI fallback")
    ap.add_argument("--printer-device", default=os.environ.get("PHOMEMO_DEVICE"), help="printer name or address")
    ap.add_argument("--print-attempts", type=int, default=3)
    ap.add_argument("--auto-retry", type=float, default=180.0, help="seconds before failed receipts are retried (0: only R)")
    ap.add_argument("--data-dir", default="~/mpd_receipt", help="spool, MIDI log, booth log")
    ap.add_argument("--pet", metavar="DIR", help="Codex pet folder: its face replaces the camera when there is none")
    ap.add_argument("--qr", default=receipt.DEFAULT_QR)
    ap.add_argument("--camera-rotate", type=int, default=90, choices=(0, 90, 180, 270),
                    help="turn the camera frame clockwise (the camera is mounted sideways; as duck_vision's rot)")
    ap.add_argument("--play-seconds", type=float, default=PLAY_S)
    ap.add_argument("--idle-end-seconds", type=float, default=10.0)
    ap.add_argument("--port", type=int, default=8094)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args(argv)

    data_dir = os.path.expanduser(args.data_dir)
    os.makedirs(data_dir, exist_ok=True)
    log_path = os.path.join(data_dir, "booth.log")

    def log(msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    if args.phomemo and os.path.sep not in args.phomemo:
        import shutil

        args.phomemo = shutil.which(args.phomemo) or args.phomemo
    pet_sheet = None
    if args.pet:
        from tools.duck_vision.booth_server import load_pet

        _, pet_sheet = load_pet(args.pet)

    duck_link = DuckLink(args.pi or f"http://{args.duck}:8091", rotate=args.camera_rotate)
    duck_link.start(log=log)
    spool = Spool(os.path.join(data_dir, "spool"))
    printer = build_printer(args, data_dir)
    booth = Booth(
        engine=MoodEngine(),
        experience=Experience(play_s=args.play_seconds, idle_end_s=args.idle_end_seconds),
        sender=CommandSender((args.duck, args.duck_port)),
        duck_link=duck_link,
        spool=spool,
        printer=printer,
        midi_map=MidiMap.load(args.midi_map),
        midi_log=MidiLog(os.path.join(data_dir, "midi.jsonl")),
        pet_sheet=pet_sheet,
        qr=args.qr,
        log=log,
    )
    for name in [n.strip() for n in args.midi_port.split(",") if n.strip()]:
        booth.midi_inputs.append(MidiInput(name, booth.inbox, log=log))
    for m in booth.midi_inputs:
        m.start()
    worker = PrintWorker(spool, printer, log=log, auto_retry_s=args.auto_retry)
    worker.start()
    stop = threading.Event()
    threading.Thread(target=booth.run, args=(stop,), daemon=True).start()
    server = make_server(booth, args.port, args.host)
    log(f"mpd_receipt: http://{args.host}:{args.port}  duck {args.duck}:{args.duck_port}  "
        f"pi {duck_link.pi_url}  printer serve={args.serve or '-'} fallback={args.printer}  data {data_dir}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
