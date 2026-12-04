import io
import json
import os
import socket
import threading
import time
import urllib.request

import pytest
from PIL import Image

from tools.mpd_receipt.app import Booth, make_server
from tools.mpd_receipt.experience import Experience
from tools.mpd_receipt.fake_runtime import FakeDuck, run_frames
from tools.mpd_receipt.link import CommandSender, DuckLink, FallDetector, read_duck
from tools.mpd_receipt.midi import MidiLog, MidiMap, describe
from tools.mpd_receipt.mood import MoodEngine
from tools.mpd_receipt.printer import FilePrinter, PrinterRouter
from tools.mpd_receipt.spool import PrintWorker, Spool
from tools.duck_vision.mjpeg import LatestFrame
from tools.duck_vision.pi_stream import make_server as pi_server

HERE = os.path.dirname(__file__)
MAP = os.path.join(HERE, "..", "..", "tools", "mpd_receipt", "mpd218.json")


class Clock:
    def __init__(self):
        self.t = 50.0

    def __call__(self):
        return self.t


def test_sender_repeats_each_event_for_a_moment_with_one_id():
    clock = Clock()
    s = CommandSender(("127.0.0.1", 9), clock=clock)
    first = s.packet([0] * 7, events=[{"type": "sound"}])
    clock.t += 0.1
    second = s.packet([0] * 7)
    clock.t += 0.25
    third = s.packet([0] * 7)
    assert first["events"] == second["events"] and len(first["events"]) == 1
    assert third["events"] == []
    assert [first["seq"], second["seq"], third["seq"]] == [1, 2, 3]


def test_read_duck_states():
    falls = FallDetector(clock=Clock())
    assert read_duck({"state": None, "age_s": None}, falls)["status"] == "offline"
    assert read_duck({"state": {"paused": False}, "age_s": 5.0}, falls)["status"] == "offline"
    ok = read_duck({"state": {"paused": False, "acc": [0, 0, 9.8], "walk_allowed": True,
                              "cmd": [0.05, 0, 0, 0, 0, 0, 0], "source": "network"}, "age_s": 0.1}, falls)
    assert ok["status"] == "ok" and ok["walk_allowed"] and ok["source"] == "network"
    assert read_duck({"state": {"paused": True, "acc": [0, 0, 9.8]}, "age_s": 0.1}, falls)["status"] == "paused"


def test_fall_needs_0_3_s_and_recovery_1_s():
    clock = Clock()
    f = FallDetector(clock=clock)
    assert not f.update([9.8, 0, 0])
    clock.t += 0.31
    assert f.update([9.8, 0, 0])
    clock.t += 0.5
    assert f.update([0, 0, 9.8])
    clock.t += 1.01
    assert not f.update([0, 0, 9.8])


def test_midi_map_and_log(tmp_path):
    m = MidiMap.load(MAP)
    assert m.lookup({"type": "note_on", "note": 36, "velocity": 100, "channel": 10}) == ("pad", 0, 100)
    assert m.lookup({"type": "note_on", "note": 51, "velocity": 1}) == ("pad", 15, 1)
    assert m.lookup({"type": "note_on", "note": 36, "velocity": 0}) is None  # a note off
    assert m.lookup({"type": "control_change", "control": 14, "value": 127}) == ("knob", "tempo", 1.0)
    assert m.lookup({"type": "control_change", "control": 1, "value": 3}) is None
    assert describe({"type": "note_on", "channel": 10, "note": 37, "velocity": 90}) == "note_on ch10 note 37 vel 90"
    assert describe({"type": "control_change", "channel": 1, "control": 3, "value": 64}) == "cc ch1 #3 = 64"
    log = MidiLog(str(tmp_path / "midi.jsonl"), size=2)
    for n in (36, 37, 38):
        log.add({"type": "note_on", "channel": 10, "note": n, "velocity": 1}, f"pad {n}")
    assert [e["meaning"] for e in log.recent()] == ["pad 37", "pad 38"]
    lines = (tmp_path / "midi.jsonl").read_text().splitlines()
    assert len(lines) == 3 and json.loads(lines[0])["raw"] == "note_on ch10 note 36 vel 1"


def free_port(kind=socket.SOCK_DGRAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def get_json(url):
    with urllib.request.urlopen(url, timeout=2) as r:
        return json.loads(r.read())


def test_play_spool_print_against_the_fake_runtime(tmp_path):
    """MIDI -> mood -> UDP -> (fake) Runtime -> telemetry back; play ends -> spool -> printed."""
    stop = threading.Event()
    udp_port = free_port()
    duck = FakeDuck(udp_port, walk=True, script=[], log=lambda m: None, host="127.0.0.1")
    frames = LatestFrame()
    threading.Thread(target=run_frames, args=(frames, stop), daemon=True).start()
    threading.Thread(target=duck.run, args=(stop,), daemon=True).start()
    pi = pi_server(frames, 0, host="127.0.0.1", robot=duck.robot)
    threading.Thread(target=pi.serve_forever, daemon=True).start()

    link = DuckLink(f"http://127.0.0.1:{pi.server_address[1]}")
    link.start(log=lambda m: None)
    spool = Spool(str(tmp_path / "spool"))
    printer = PrinterRouter(None, FilePrinter(str(tmp_path / "out")), sleep=lambda s: None)
    booth = Booth(MoodEngine(), Experience(play_s=3.0, idle_end_s=10.0, handoff_s=1.0),
                  CommandSender(("127.0.0.1", udp_port)), link, spool, printer, MidiMap.load(MAP),
                  MidiLog(str(tmp_path / "midi.jsonl")), log=lambda m: None)
    worker = PrintWorker(spool, printer, log=lambda m: None, auto_retry_s=0)
    worker.start()
    threading.Thread(target=booth.run, args=(stop,), daemon=True).start()
    web = make_server(booth, 0)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{web.server_address[1]}"
    try:
        deadline = time.time() + 5
        while booth.duck["status"] != "ok" and time.time() < deadline:
            time.sleep(0.05)
        assert booth.duck["status"] == "ok" and booth.duck["walk_allowed"]

        for note in (36, 40, 44, 48):  # happy, nod, eyes, teku
            booth.inbox.put({"type": "note_on", "channel": 10, "note": note, "velocity": 100, "port": "test"})
            time.sleep(0.2)
        booth.inbox.put({"type": "control_change", "channel": 1, "control": 3, "value": 127, "port": "test"})
        time.sleep(0.5)

        s = get_json(base + "/state.json")
        assert s["state"] == "play" and s["count"] == 4
        assert s["duck"]["source"] == "network"
        assert 0 in s["active_pads"]  # happy is lit
        assert s["midi"]["recent"][-1]["meaning"].startswith("knob energy")
        executed = {e["type"] for e in duck.executed}
        assert {"gesture", "eyes"} <= executed
        assert booth.duck_link.frame() is not None
        # the camera is mounted sideways: screen and receipt get the turned frame (64x64, like the real camera)
        assert s["camera_rotate"] == 90
        with urllib.request.urlopen(base + "/frame.jpg") as r:
            assert Image.open(io.BytesIO(r.read())).size == (64, 64)

        deadline = time.time() + 8
        while spool.state_of(1) != "done" and time.time() < deadline:
            time.sleep(0.1)
        assert spool.state_of(1) == "done"
        printed = json.load(open(tmp_path / "out" / "receipt-0001.json"))
        texts = [e.get("content", "") for e in printed["elements"]]
        assert any("No.0001" in t for t in texts)
        assert "4 かい" in texts[6]
        assert spool.load("done", 1)["layout"]["_meta"]["camera"] is True
        assert spool.load("done", 1)["layout"]["_meta"]["dist_m"] > 0  # walking was allowed

        with urllib.request.urlopen(urllib.request.Request(base + "/action/monitor", method="POST")) as r:
            assert json.loads(r.read()) == {"monitor": True}
        with urllib.request.urlopen(base + "/") as r:
            assert b"booth.js" in r.read()
    finally:
        stop.set()
        worker.stop_event.set()
        link.stop.set()
        for srv in (web, pi):
            srv.shutdown()
            srv.server_close()
        duck.source.close()
