"""Printing a receipt: `phomemo serve` (keeps the BLE link) first, `phomemo print` otherwise.

phomemo serve (W58 session 2):
    POST /print  (layout JSON)  -> {"id": ...}
    GET  /jobs/<id>             -> {"state": "queued" | "printing" | "done" | "failed", ...}
    GET  /status                -> connected, battery, paper, cover, temperature, queue
Field names are read loosely (id / job_id, state / status, ...) so that small differences
in the server do not break the booth.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

DONE_STATES = {"done", "printed", "ok", "completed", "complete", "success", "succeeded"}
FAILED_STATES = {"failed", "error", "canceled", "cancelled", "abandoned"}
SERVE_JOB_TIMEOUT_S = 240.0
CLI_TIMEOUT_S = 120.0
CLI_STATUS_TIMEOUT_S = 30.0


class PrintError(Exception):
    pass


def _http_json(url: str, body: dict | None = None, timeout: float = 3.0) -> dict:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    out = json.loads(raw or b"{}")
    return out if isinstance(out, dict) else {"value": out}


def normalize_status(raw: dict, via: str) -> dict:
    """phomemo status / serve status -> {"via", "connected", "battery", "paper_ok", ...}."""
    def pick(*keys, default=None):
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return default

    printer = raw.get("printer") if isinstance(raw.get("printer"), dict) else {}
    merged = {**raw, **printer}
    raw = merged
    connected = pick("connected")
    if connected is None:
        state = str(pick("state", "connection", default="")).lower()
        connected = state in ("connected", "ready", "idle", "printing") if state else None
    paper = pick("paper_ok", "paper")
    if isinstance(paper, str):
        paper = paper.lower() in ("ok", "present", "yes", "true")
    cover = pick("cover_closed", "cover")
    if isinstance(cover, str):
        cover = cover.lower() in ("closed", "ok", "true")
    temp = pick("temp_ok", "temperature_ok", "temperature")
    if isinstance(temp, str):
        temp = temp.lower() in ("ok", "normal", "true")
    queue = pick("queue", "queue_length", "queued", default=None)
    if isinstance(queue, list):
        queue = len(queue)
    elif isinstance(queue, dict):  # serve: {"pending": n, "done": n, "failed": n}
        queue = queue.get("pending")
    battery = pick("battery", "battery_percent")
    return {
        "via": via,
        "connected": None if connected is None else bool(connected),
        "battery": None if battery is None else int(battery),
        "paper_ok": None if paper is None else bool(paper),
        "cover_closed": None if cover is None else bool(cover),
        "temp_ok": None if temp is None else bool(temp),
        "queue": queue,
    }


class ServePrinter:
    via = "serve"

    def __init__(self, url: str, job_timeout_s: float = SERVE_JOB_TIMEOUT_S, poll_s: float = 1.0):
        self.url = url.rstrip("/")
        self.job_timeout_s = job_timeout_s
        self.poll_s = poll_s

    def available(self) -> bool:
        try:
            _http_json(self.url + "/status", timeout=1.5)
            return True
        except (OSError, ValueError):
            return False

    def status(self) -> dict:
        return normalize_status(_http_json(self.url + "/status", timeout=3.0), self.via)

    def print_layout(self, layout: dict, log=print, name: str = "receipt") -> None:
        try:
            r = _http_json(self.url + "/print", layout, timeout=10.0)
        except urllib.error.HTTPError as e:
            raise PrintError(f"serve refused the job: HTTP {e.code} {e.read()[:200]!r}") from e
        except (OSError, ValueError) as e:
            raise PrintError(f"serve unreachable: {e}") from e
        job = r.get("job") if isinstance(r.get("job"), dict) else r
        job_id = job.get("id", job.get("job_id"))
        if job_id is None:
            raise PrintError(f"serve gave no job id: {r}")
        log(f"printer: serve job {job_id}")
        deadline = time.monotonic() + self.job_timeout_s
        state = ""
        while time.monotonic() < deadline:
            try:
                j = _http_json(f"{self.url}/jobs/{job_id}", timeout=3.0)
            except (OSError, ValueError):
                time.sleep(self.poll_s)
                continue
            j = j.get("job") if isinstance(j.get("job"), dict) else j
            state = str(j.get("state", j.get("status", ""))).lower()
            if state in DONE_STATES:
                return
            if state in FAILED_STATES:
                raise PrintError(f"serve job {job_id} {state}: {j.get('error', '')}")
            time.sleep(self.poll_s)
        raise PrintError(f"serve job {job_id} not done after {self.job_timeout_s:.0f} s ({state})")


class CliPrinter:
    """`phomemo print --spec FILE --device ADDR --json-output`: scans and connects every time."""

    via = "cli"

    def __init__(self, binary: str, device: str | None, work_dir: str, timeout_s: float = CLI_TIMEOUT_S):
        self.binary = binary
        self.device = device
        self.work_dir = work_dir
        self.timeout_s = timeout_s
        self.lock = threading.Lock()  # one BLE user at a time

    def available(self) -> bool:
        return bool(self.binary) and os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)

    def _run(self, args: list[str], timeout: float) -> dict:
        cmd = [self.binary, *args, "--json-output"]
        if self.device:
            cmd += ["--device", self.device]
        with self.lock:
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired as e:
                raise PrintError(f"phomemo {args[0]} timed out after {timeout:.0f} s") from e
            except OSError as e:
                raise PrintError(f"phomemo not runnable: {e}") from e
        lines = [ln for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
        try:
            out = json.loads(lines[-1]) if lines else {}
        except ValueError:
            out = {}
        if p.returncode != 0 or out.get("status") != "ok":
            err = out.get("error") or p.stderr.strip().splitlines()[-1:] or [f"exit {p.returncode}"]
            raise PrintError(f"phomemo {args[0]}: {err if isinstance(err, str) else err[0]}")
        return out

    def status(self) -> dict:
        s = normalize_status(self._run(["status"], CLI_STATUS_TIMEOUT_S), self.via)
        s["connected"] = True  # it answered
        return s

    def print_layout(self, layout: dict, log=print, name: str = "receipt") -> None:
        os.makedirs(self.work_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="receipt-", suffix=".json", dir=self.work_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(layout, f, ensure_ascii=False)
            self._run(["print", "--spec", path], self.timeout_s)
        finally:
            os.unlink(path)


class FilePrinter:
    """No printer: writes the layout (and a PNG when phomemo is there) to a folder. For tests
    and rehearsals; `--printer file:DIR`."""

    via = "file"

    def __init__(self, out_dir: str, phomemo: str | None = None, fail_first: int = 0):
        self.out_dir = out_dir
        self.phomemo = phomemo
        self.fail_first = fail_first
        self.calls = 0

    def available(self) -> bool:
        return True

    def status(self) -> dict:
        return {"via": self.via, "connected": True, "battery": 100, "paper_ok": True,
                "cover_closed": True, "temp_ok": True, "queue": None}

    def print_layout(self, layout: dict, log=print, name: str = "receipt") -> None:
        self.calls += 1
        if self.calls <= self.fail_first:
            raise PrintError(f"rehearsal failure {self.calls}/{self.fail_first}")
        os.makedirs(self.out_dir, exist_ok=True)
        path = os.path.join(self.out_dir, f"{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(layout, f, ensure_ascii=False)
        if self.phomemo and os.path.isfile(self.phomemo):
            subprocess.run([self.phomemo, "render", "--spec", path, "-o", path[:-5] + ".png"],
                           capture_output=True, timeout=60)


class PrinterRouter:
    """serve when it answers, else the CLI with up to `attempts` tries spaced `retry_s` apart."""

    def __init__(self, serve: ServePrinter | None, cli: CliPrinter | FilePrinter | None,
                 attempts: int = 3, retry_s: tuple[float, ...] = (5.0, 15.0), sleep=time.sleep):
        self.serve = serve
        self.cli = cli
        self.attempts = attempts
        self.retry_s = retry_s
        self.sleep = sleep
        self._status = {"via": None, "connected": None, "battery": None, "paper_ok": None,
                        "cover_closed": None, "temp_ok": None, "queue": None,
                        "checked_at": None, "error": "not checked yet"}
        self._lock = threading.Lock()
        self.busy = False

    def backend(self):
        if self.serve is not None and self.serve.available():
            return self.serve
        if self.cli is not None and self.cli.available():
            return self.cli
        return None

    def print_layout(self, layout: dict, log=print, name: str = "receipt") -> str:
        """Returns the backend name. Raises PrintError after the last attempt."""
        self.busy = True
        try:
            last = None
            for attempt in range(self.attempts):
                backend = self.backend()
                if backend is None:
                    last = PrintError("no printer: phomemo serve does not answer and no phomemo binary")
                else:
                    try:
                        backend.print_layout(layout, log=log, name=name)
                        self.note_status(connected=True, via=backend.via, error=None)
                        return backend.via
                    except PrintError as e:
                        last = e
                        self.note_status(connected=False, via=backend.via, error=str(e))
                log(f"printer: attempt {attempt + 1}/{self.attempts} failed: {last}")
                if attempt + 1 < self.attempts:
                    self.sleep(self.retry_s[min(attempt, len(self.retry_s) - 1)])
            raise last
        finally:
            self.busy = False

    def note_status(self, **fields) -> None:
        with self._lock:
            self._status.update(fields)
            self._status["checked_at"] = time.time()

    def refresh_status(self) -> dict:
        backend = self.backend()
        if backend is None:
            self.note_status(via=None, connected=False, error="no printer")
            return self.status()
        try:
            s = backend.status()
            s["error"] = None
            self.note_status(**s)
        except (PrintError, OSError, ValueError) as e:
            self.note_status(via=backend.via, connected=False, error=str(e))
        return self.status()

    def status(self) -> dict:
        with self._lock:
            s = dict(self._status)
        warnings = []
        if s.get("connected") is False:
            warnings.append("プリンタに つながらない")
        if s.get("battery") is not None and s["battery"] < 20:
            warnings.append(f"でんち {s['battery']}%")
        if s.get("paper_ok") is False:
            warnings.append("かみ が ない")
        if s.get("cover_closed") is False:
            warnings.append("ふた が あいている")
        if s.get("temp_ok") is False:
            warnings.append("あつく なっている")
        s["warnings"] = warnings
        return s
