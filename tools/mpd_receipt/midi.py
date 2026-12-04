"""MPD218 input (mido + python-rtmidi on ALSA) and the raw MIDI monitor.

Every message is kept, as received, in a ring buffer for the screen's monitor (M) and in
DATA/midi.jsonl, so the pad and knob numbers can be checked whenever someone hits them.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections import deque

IGNORED_TYPES = {"clock", "active_sensing", "start", "stop", "continue", "songpos"}
RECONNECT_S = 2.0


class MidiMap:
    def __init__(self, pads: list[int], knobs: dict[str, int]):
        self.pads = {int(n): i for i, n in enumerate(pads)}
        self.knobs = {int(cc): name for name, cc in knobs.items()}

    @classmethod
    def load(cls, path: str) -> "MidiMap":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return cls(data["pads"], data["knobs"])

    def lookup(self, msg: dict) -> tuple | None:
        """("pad", index, velocity) | ("knob", name, 0..1) | None"""
        kind = msg.get("type")
        if kind == "note_on" and msg.get("velocity", 0) > 0 and msg.get("note") in self.pads:
            return ("pad", self.pads[msg["note"]], msg["velocity"])
        if kind == "control_change" and msg.get("control") in self.knobs:
            return ("knob", self.knobs[msg["control"]], msg.get("value", 0) / 127.0)
        return None


def to_dict(msg) -> dict:
    """mido.Message -> plain dict (channel 1-based, as printed on devices)."""
    d = msg.dict() if hasattr(msg, "dict") else dict(msg)
    if "channel" in d:
        d["channel"] = d["channel"] + 1
    return d


def describe(d: dict) -> str:
    kind = d.get("type", "?")
    ch = f"ch{d['channel']}" if "channel" in d else ""
    if kind in ("note_on", "note_off"):
        return f"{kind} {ch} note {d.get('note')} vel {d.get('velocity')}"
    if kind == "control_change":
        return f"cc {ch} #{d.get('control')} = {d.get('value')}"
    if kind == "polytouch":
        return f"polytouch {ch} note {d.get('note')} = {d.get('value')}"
    if kind == "aftertouch":
        return f"aftertouch {ch} = {d.get('value')}"
    if kind == "program_change":
        return f"program {ch} {d.get('program')}"
    return " ".join(f"{k}={v}" for k, v in d.items())


class MidiLog:
    def __init__(self, path: str | None, size: int = 40, clock=time.time):
        self.path = path
        self.entries: deque = deque(maxlen=size)
        self.lock = threading.Lock()
        self.clock = clock
        self.count = 0
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def add(self, d: dict, meaning: str = "", port: str = "") -> dict:
        entry = {"t": round(self.clock(), 3), "port": port, "raw": describe(d), "msg": d, "meaning": meaning}
        with self.lock:
            self.entries.append(entry)
            self.count += 1
            if self.path:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def note(self, text: str) -> None:
        """A line that is not a MIDI message (port found / lost, monitor toggled)."""
        self.add({"type": "info", "text": text}, meaning=text)

    def recent(self) -> list[dict]:
        with self.lock:
            return list(self.entries)


class MidiInput(threading.Thread):
    """Opens the first input port whose name contains `name`; reopens it after a replug.

    Messages go to `out` (a queue) as plain dicts with "port" added.
    """

    def __init__(self, name: str, out: queue.Queue, log=print):
        super().__init__(daemon=True)
        self.name = name
        self.out = out
        self.log = log
        self.port_name: str | None = None
        self.error: str | None = None
        self.stop_event = threading.Event()

    def run(self) -> None:
        try:
            import mido
        except ImportError as e:
            self.error = f"mido is not installed ({e})"
            self.log(f"midi: {self.error}")
            return
        while not self.stop_event.is_set():
            try:
                names = mido.get_input_names()
            except Exception as e:  # backend missing (python-rtmidi) or ALSA trouble
                self.error = f"no MIDI backend: {e}"
                self.stop_event.wait(RECONNECT_S)
                continue
            match = next((n for n in names if self.name.lower() in n.lower()), None)
            if match is None:
                if self.port_name is not None or self.error is None:
                    self.log(f"midi: no input port with '{self.name}' (ports: {names})")
                self.port_name = None
                self.error = f"'{self.name}' が みつからない"
                self.stop_event.wait(RECONNECT_S)
                continue
            try:
                with mido.open_input(match) as port:
                    self.port_name, self.error = match, None
                    self.log(f"midi: listening on '{match}'")
                    checked = time.monotonic()
                    while not self.stop_event.is_set():
                        for msg in port.iter_pending():
                            if msg.type in IGNORED_TYPES:
                                continue
                            d = to_dict(msg)
                            d["port"] = match
                            self.out.put(d)
                        if time.monotonic() - checked > 1.0:  # listing ports is not free
                            checked = time.monotonic()
                            if match not in mido.get_input_names():
                                raise OSError("port disappeared")
                        time.sleep(0.003)
            except Exception as e:
                self.log(f"midi: '{match}' lost ({e})")
                self.port_name = None
                self.error = f"'{self.name}' が はずれた"
                self.stop_event.wait(RECONNECT_S)
