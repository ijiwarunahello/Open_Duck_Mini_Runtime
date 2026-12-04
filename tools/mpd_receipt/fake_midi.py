"""A pretend MPD218: plays pad hits and knob turns into a virtual MIDI port (ALSA/CoreMIDI).

    python -m tools.mpd_receipt.fake_midi --seconds 40          # opens port "mpd-fake"
    python -m tools.mpd_receipt --midi-port mpd-fake ...

Uses the numbers in mpd218.json, so the booth goes through the same MIDI path as with the
real device.
"""

from __future__ import annotations

import argparse
import os
import random
import time

from tools.mpd_receipt.midi import MidiMap

HERE = os.path.dirname(__file__)


def plan(seconds: float, rng: random.Random, pads: list[int], knobs: dict[str, int]) -> list[tuple[float, str, int, int]]:
    """[(t, "note"|"cc", number, value)]: moods first, then gestures and expressions."""
    out = []
    t = 1.0
    while t < seconds:
        phase = t / seconds
        row = rng.choice([0, 0, 1] if phase < 0.4 else [0, 1, 2] if phase < 0.8 else [0, 2])
        out.append((round(t, 2), "note", pads[row * 4 + rng.randrange(4)], rng.randrange(60, 127)))
        if rng.random() < 0.15:
            name = rng.choice(list(knobs))
            out.append((round(t + 0.3, 2), "cc", knobs[name], rng.randrange(128)))
        t += rng.uniform(0.7, 2.4)
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port-name", default="mpd-fake")
    ap.add_argument("--seconds", type=float, default=40.0, help="how long to play (then stop: the booth ends the play 10 s later)")
    ap.add_argument("--wait", type=float, default=3.0, help="seconds before the first hit (let the booth find the port)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--midi-map", default=os.path.join(HERE, "mpd218.json"))
    args = ap.parse_args(argv)

    import json

    import mido

    with open(args.midi_map, encoding="utf-8") as f:
        data = json.load(f)
    MidiMap(data["pads"], data["knobs"])  # same validation as the booth
    steps = plan(args.seconds, random.Random(args.seed), data["pads"], data["knobs"])
    with mido.open_output(args.port_name, virtual=True) as port:
        print(f"fake MPD218: port '{args.port_name}', {len(steps)} messages over {args.seconds:.0f} s", flush=True)
        time.sleep(args.wait)
        t0 = time.monotonic()
        for t, kind, number, value in steps:
            time.sleep(max(0.0, t0 + t - time.monotonic()))
            if kind == "note":
                port.send(mido.Message("note_on", channel=9, note=number, velocity=value))
                time.sleep(0.05)
                port.send(mido.Message("note_off", channel=9, note=number, velocity=0))
            else:
                port.send(mido.Message("control_change", channel=0, control=number, value=value))
        print("fake MPD218: done", flush=True)
        time.sleep(1.0)


if __name__ == "__main__":
    main()
