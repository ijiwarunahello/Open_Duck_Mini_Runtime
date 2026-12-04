import base64
import io
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image

from tools.mpd_receipt import receipt
from tools.mpd_receipt.experience import Session
from tools.mpd_receipt.fake_runtime import make_frame
from tools.mpd_receipt.printer import CliPrinter, FilePrinter, PrinterRouter, PrintError, ServePrinter
from tools.mpd_receipt.spool import PrintWorker, Spool


def session(**kw):
    s = Session(started_wall=1764826320.0)  # 2025-12-04 14:32 JST
    s.hits = [(1.0 + i * 0.95, i % 7, "", True) for i in range(59)]
    s.energy = [(i * 0.25, 0.3 + 0.5 * ((i // 40) % 2)) for i in range(240)]
    s.moods = [(1.0, "happy"), (20.0, "surprised"), (33.0, None), (47.0, "sleepy")]
    s.duration_s = 60.0  # the default play (experience.PLAY_S)
    s.dist_m = 5.19
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def image(source):
    assert source.startswith("base64://")
    return Image.open(io.BytesIO(base64.b64decode(source[len("base64://"):])))


def test_layout_has_the_shape_of_sample_b():
    s = session(frames=[(45.0, make_frame(1.0, __import__("random").Random(0)))])
    layout = receipt.receipt_for(s, 42)
    printable = receipt.printable(layout)
    types = [e["type"] for e in printable["elements"]]
    assert types == ["text", "text", "separator", "image", "text", "spacer", "text", "text", "text",
                     "separator", "text", "image", "columns", "separator", "qr", "spacer"]
    assert printable["width"] == 384 and printable["margin"] == {"left": 8, "right": 8}
    els = printable["elements"]
    assert els[0]["content"] == "duck の にっき"
    assert els[1]["content"].endswith("No.0042")
    assert els[6]["content"] == "きょう、だれかが 59 かい パッドを たたいて くれた。"
    assert "びっくり" in els[7]["content"] and "ねむい" in els[7]["content"]
    assert els[8]["content"] == "5.19 m くらい あるいたよ。"
    assert image(els[3]["source"]).size == (320, 320)  # the fake camera sends 64x64, like the real one
    assert els[3]["width"] == 320
    assert image(els[11]["source"]).size == (368, 56)
    assert layout["_meta"]["camera"] is True
    assert "_meta" not in printable
    json.dumps(printable)  # serializable as is


def marked_frame(size=(64, 64)):
    """A frame as the sideways camera sends it (the real one: 64x64): dark, with a bright
    block in the top-left corner."""
    img = Image.new("L", size, 0)
    img.paste(255, (0, 0, size[0] // 4, size[1] // 4))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def inked_share(img, box):
    region = img.convert("L").crop(box)
    return sum(1 for p in region.tobytes() if p < 128) / (region.width * region.height)


@pytest.mark.parametrize("source, rotate, size, corner", [
    ((64, 64), 90, (320, 320), "top_right"),  # the real camera, the default: turned clockwise
    ((64, 64), 0, (320, 320), "top_left"),
    ((64, 64), 180, (320, 320), "bottom_right"),
    ((64, 64), 270, (320, 320), "bottom_left"),
    ((64, 48), 90, (240, 320), "top_right"),  # what pi_stream asks for: upright, not stretched
    ((64, 48), 0, (320, 240), "top_left"),
    ((64, 48), 180, (320, 240), "bottom_right"),
    ((64, 48), 270, (240, 320), "bottom_left"),
    ((128, 96), 90, (240, 320), "top_right"),  # larger: scaled down to 64 a side
])  # fmt: skip
def test_receipt_picture_is_turned_like_duck_vision(source, rotate, size, corner):
    from tools.mpd_receipt.link import rotate_jpeg

    frame = rotate_jpeg(marked_frame(source), rotate)
    layout = receipt.receipt_for(session(frames=[(45.0, frame)]), 7)
    el = receipt.printable(layout)["elements"][3]
    eye = image(el["source"])
    assert eye.size == size
    assert el["width"] == size[0]  # printed at its own width: not stretched to 320
    w, h = size
    boxes = {"top_left": (0, 0, w // 5, h // 5), "top_right": (w - w // 5, 0, w, h // 5),
             "bottom_left": (0, h - h // 5, w // 5, h), "bottom_right": (w - w // 5, h - h // 5, w, h)}
    shares = {name: inked_share(eye, box) for name, box in boxes.items()}
    assert shares[corner] > 0.3, shares  # bright is inked
    assert all(v < 0.05 for name, v in shares.items() if name != corner), shares


def test_duck_link_rotates_each_frame_once(monkeypatch):
    from tools.mpd_receipt import link

    with pytest.raises(ValueError):
        link.DuckLink("http://x", rotate=45)
    duck = link.DuckLink("http://x")  # default 90
    raw = marked_frame()
    duck.frames.put(raw)
    calls = []
    real = link.rotate_jpeg
    monkeypatch.setattr(link, "rotate_jpeg", lambda j, d: calls.append(d) or real(j, d))
    first = duck.frame()
    assert duck.frame() is first and calls == [90]
    assert Image.open(io.BytesIO(first)).size == (64, 64)
    assert first != raw  # turned, even though the square keeps its size


def test_no_camera_draws_the_pet_and_head_only_play_says_so():
    s = session(dist_m=0.0, frames=[])
    layout = receipt.receipt_for(s, 7)
    assert layout["_meta"]["camera"] is False
    assert layout["elements"][4]["content"] == "きょうの duck"  # not "you": there was no camera
    assert image(layout["elements"][3]["source"]).size == (320, 240)
    assert layout["elements"][8]["content"] == "きょうは くびを ふって あそんだよ。"


def test_receipt_carries_only_a_serial_number():
    layout = receipt.printable(receipt.receipt_for(session(), 3))
    texts = [e.get("content", "") for e in layout["elements"] if e["type"] == "text"]
    assert any("No.0003" in t for t in texts)
    assert layout["elements"][14]["content"] == receipt.DEFAULT_QR


def test_mood_story_variants():
    assert receipt.mood_story(session(moods=[(1, "happy")])) == "ずっと うれしい きもち だった。"
    assert receipt.mood_story(session(moods=[], gestures={"nod": 4})) == "いっしょに うなずく を 4 かい したよ。"
    assert "さいごは ねむい" in receipt.mood_story(session(moods=[(1, "happy"), (9, "sleepy")]))


# ------------------------------------------------------------------ spool


def test_spool_numbers_queue_and_failures(tmp_path):
    sp = Spool(str(tmp_path))
    assert [sp.next_number() for _ in range(3)] == [1, 2, 3]
    assert Spool(str(tmp_path)).next_number() == 4  # survives a restart
    sp.enqueue(2, {"elements": []})
    sp.enqueue(1, {"elements": []})
    job = sp.next_job()
    assert job["number"] == 1  # oldest number first
    sp.finish(job, ok=False, error="boom")
    assert sp.summary()["failed"] == [1] and sp.summary()["pending"] == [2]
    assert sp.load("failed", 1)["errors"][0].endswith("boom")
    assert sp.requeue_failed() == [1]
    assert sp.summary()["pending"] == [1, 2]
    sp.finish(sp.next_job(), ok=True)
    assert sp.state_of(1) == "done"


def test_worker_prints_in_order_and_keeps_failures(tmp_path):
    sp = Spool(str(tmp_path / "spool"))
    printer = FilePrinter(str(tmp_path / "out"), fail_first=3)
    router = PrinterRouter(None, printer, attempts=3, sleep=lambda s: None)
    worker = PrintWorker(sp, router, log=lambda m: None, auto_retry_s=0)
    sp.enqueue(1, {"elements": [], "_meta": {}})
    sp.enqueue(2, {"elements": []})
    assert worker.step()  # three attempts, all fail
    assert sp.summary()["failed"] == [1]
    assert worker.step()
    assert sp.state_of(2) == "done"
    assert os.path.exists(tmp_path / "out" / "receipt-0002.json")
    assert "_meta" not in json.load(open(tmp_path / "out" / "receipt-0002.json"))
    sp.requeue_failed(1)
    assert worker.step() and sp.state_of(1) == "done"


def test_worker_retries_failed_automatically(tmp_path, monkeypatch):
    sp = Spool(str(tmp_path / "spool"))
    router = PrinterRouter(None, FilePrinter(str(tmp_path / "out"), fail_first=1), attempts=1, sleep=lambda s: None)
    worker = PrintWorker(sp, router, log=lambda m: None, auto_retry_s=60)
    sp.enqueue(1, {"elements": []})
    worker.step()
    assert sp.state_of(1) == "failed"
    worker.last_failure_at -= 61
    worker.step()
    assert sp.state_of(1) == "done"


def test_printed_jobs_keep_no_camera_frame(tmp_path):
    sp = Spool(str(tmp_path))
    layout = receipt.receipt_for(session(frames=[(45.0, make_frame(1.0, __import__("random").Random(0)))]), 5)
    sp.enqueue(5, layout)
    sp.finish(sp.next_job(), ok=True)
    assert sp.load("done", 5)["layout"] == {"_meta": layout["_meta"]}
    assert "base64" not in json.dumps(sp.load("done", 5))


# ------------------------------------------------------------------ printers


class FakeServe:
    def __init__(self, final="done"):
        self.jobs = {}
        self.final = final
        self.posted = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/status":
                    self._json(200, {"connected": True, "battery": 15, "paper_ok": True, "queue": [1, 2]})
                elif self.path.startswith("/jobs/"):
                    self._json(200, {"id": self.path[6:], "state": outer.final})
                else:
                    self._json(404, {})

            def do_POST(self):
                n = int(self.headers["Content-Length"])
                outer.posted.append(json.loads(self.rfile.read(n)))
                self._json(202, {"job_id": "j1", "state": "queued"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_serve_is_preferred_and_status_warns_on_low_battery():
    serve = FakeServe()
    try:
        router = PrinterRouter(ServePrinter(serve.url, poll_s=0.01), FilePrinter("/nonexistent"))
        assert router.print_layout({"elements": [1]}, log=lambda m: None) == "serve"
        assert serve.posted == [{"elements": [1]}]
        s = router.refresh_status()
        assert s["via"] == "serve" and s["queue"] == 2 and s["battery"] == 15
        assert "でんち 15%" in s["warnings"]
    finally:
        serve.close()


def test_serve_job_failure_is_a_print_error():
    serve = FakeServe(final="failed")
    try:
        with pytest.raises(PrintError):
            ServePrinter(serve.url, poll_s=0.01).print_layout({"elements": []}, log=lambda m: None)
    finally:
        serve.close()


def fake_phomemo(tmp_path, body):
    path = tmp_path / "phomemo"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_without_serve_the_cli_is_tried_three_times(tmp_path):
    calls = tmp_path / "calls"
    binary = fake_phomemo(tmp_path, f'echo "$@" >> {calls}\necho \'{{"status":"error","error":"device not found within timeout"}}\'\nexit 1\n')
    sleeps = []
    router = PrinterRouter(ServePrinter("http://127.0.0.1:9"), CliPrinter(binary, "08:B1:63:AD:C5:CD", str(tmp_path)),
                           sleep=sleeps.append)
    with pytest.raises(PrintError, match="device not found"):
        router.print_layout({"elements": []}, log=lambda m: None)
    lines = calls.read_text().splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("print --spec ") and lines[0].endswith("--json-output --device 08:B1:63:AD:C5:CD")
    assert sleeps == [5.0, 15.0]
    assert router.status()["warnings"] == ["プリンタに つながらない"]


def test_cli_success_and_status(tmp_path):
    binary = fake_phomemo(tmp_path, 'case "$1" in status) echo \'{"status":"ok","battery":41,"paper_ok":true,"cover_closed":true,"temp_ok":true}\';; *) echo \'{"status":"ok"}\';; esac\n')
    cli = CliPrinter(binary, None, str(tmp_path))
    router = PrinterRouter(None, cli, sleep=lambda s: None)
    assert router.print_layout({"elements": []}, log=lambda m: None) == "cli"
    s = router.refresh_status()
    assert s["battery"] == 41 and s["paper_ok"] is True and s["warnings"] == []
    assert not [p for p in os.listdir(tmp_path) if p.startswith("receipt-")]  # temp spec removed
