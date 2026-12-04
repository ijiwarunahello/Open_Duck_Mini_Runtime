"""Receipts wait on disk; a worker prints them one by one. The play never waits for paper.

    DATA/spool/pending/0042.json   queued (oldest number first)
    DATA/spool/done/0042.json      printed
    DATA/spool/failed/0042.json    every attempt failed: stays until the operator reprints (R)
                                   or the worker retries it automatically
    DATA/spool/counter             last serial number

Each file is {"number", "created", "attempts", "errors", "layout"}; files are written to a
temporary name and renamed, so a crash never leaves half a job.
"""

from __future__ import annotations

import json
import os
import threading
import time

from tools.mpd_receipt.printer import PrintError, PrinterRouter

STATES = ("pending", "done", "failed")
KEEP_DONE = 200


class Spool:
    def __init__(self, root: str):
        self.root = root
        for s in STATES:
            os.makedirs(os.path.join(root, s), exist_ok=True)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.printing: int | None = None
        # a crash while printing leaves nothing behind: jobs are moved only when finished

    def _path(self, state: str, number: int) -> str:
        return os.path.join(self.root, state, f"{number:04d}.json")

    def _write(self, path: str, job: dict) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        os.replace(tmp, path)

    def next_number(self) -> int:
        with self.lock:
            path = os.path.join(self.root, "counter")
            try:
                with open(path) as f:
                    n = int(f.read().strip() or 0)
            except (OSError, ValueError):
                n = 0
            n += 1
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write(str(n))
            os.replace(tmp, path)
            return n

    def enqueue(self, number: int, layout: dict) -> str:
        job = {"number": number, "created": time.time(), "attempts": 0, "errors": [], "layout": layout}
        path = self._path("pending", number)
        with self.lock:
            self._write(path, job)
        self.wake.set()
        return path

    def numbers(self, state: str) -> list[int]:
        out = []
        for name in os.listdir(os.path.join(self.root, state)):
            if name.endswith(".json"):
                try:
                    out.append(int(name[:-5]))
                except ValueError:
                    pass
        return sorted(out)

    def load(self, state: str, number: int) -> dict:
        with open(self._path(state, number), encoding="utf-8") as f:
            return json.load(f)

    def next_job(self) -> dict | None:
        with self.lock:
            pending = self.numbers("pending")
            if not pending:
                return None
            return self.load("pending", pending[0])

    def finish(self, job: dict, ok: bool, error: str | None = None) -> None:
        number = job["number"]
        job["attempts"] += 1
        if error:
            job["errors"] = (job.get("errors") or [])[-4:] + [f"{time.strftime('%H:%M:%S')} {error}"]
        if ok:
            # The layout holds the 64x48 camera frame: once printed, keep only the numbers
            job["layout"] = {"_meta": job["layout"].get("_meta", {})}
        with self.lock:
            target = self._path("done" if ok else "failed", number)
            self._write(target, job)
            src = self._path("pending", number)
            if os.path.exists(src):
                os.unlink(src)
            if ok:
                done = self.numbers("done")
                for old in done[:-KEEP_DONE]:
                    os.unlink(self._path("done", old))

    def requeue_failed(self, number: int | None = None) -> list[int]:
        moved = []
        with self.lock:
            for n in self.numbers("failed"):
                if number is not None and n != number:
                    continue
                os.replace(self._path("failed", n), self._path("pending", n))
                moved.append(n)
        if moved:
            self.wake.set()
        return moved

    def summary(self) -> dict:
        with self.lock:
            return {"pending": self.numbers("pending"), "failed": self.numbers("failed"),
                    "printing": self.printing, "done": self.numbers("done")[-5:]}

    def state_of(self, number: int) -> str | None:
        if self.printing == number:
            return "printing"
        for s in STATES:
            if os.path.exists(self._path(s, number)):
                return s
        return None


class PrintWorker(threading.Thread):
    """Prints pending jobs in order. Failed jobs go to failed/ and come back automatically
    every `auto_retry_s` (0: only when the operator presses R)."""

    def __init__(self, spool: Spool, printer: PrinterRouter, log=print, auto_retry_s: float = 180.0,
                 status_period_s: float = 5.0, cli_status_period_s: float = 120.0):
        super().__init__(daemon=True)
        self.spool = spool
        self.printer = printer
        self.log = log
        self.auto_retry_s = auto_retry_s
        self.status_period_s = status_period_s
        self.cli_status_period_s = cli_status_period_s
        self.stop_event = threading.Event()
        self.last_failure_at: float | None = None
        self.last_status_at = 0.0
        self.durations: list[float] = []

    def run(self) -> None:
        while not self.stop_event.is_set():
            self.step()
            self.spool.wake.wait(1.0)
            self.spool.wake.clear()

    def step(self) -> bool:
        """Print one job if there is one. Returns True when a job was handled."""
        now = time.monotonic()
        if (self.auto_retry_s > 0 and self.last_failure_at is not None
                and now - self.last_failure_at >= self.auto_retry_s and self.spool.numbers("failed")):
            moved = self.spool.requeue_failed()
            self.last_failure_at = None
            self.log(f"printer: retrying {moved} automatically")
        job = self.spool.next_job()
        if job is None:
            self.maybe_refresh_status(now)
            return False
        number = job["number"]
        self.spool.printing = number
        started = time.monotonic()
        self.log(f"printer: No.{number:04d} printing")
        try:
            layout = {k: v for k, v in job["layout"].items() if not k.startswith("_")}
            via = self.printer.print_layout(layout, log=self.log, name=f"receipt-{number:04d}")
        except PrintError as e:
            self.spool.printing = None
            self.spool.finish(job, ok=False, error=str(e))
            self.last_failure_at = time.monotonic()
            self.log(f"printer: No.{number:04d} failed: {e}")
            return True
        took = time.monotonic() - started
        self.durations = (self.durations + [took])[-20:]
        self.spool.printing = None
        self.spool.finish(job, ok=True)
        self.log(f"printer: No.{number:04d} printed via {via} in {took:.1f} s")
        return True

    def maybe_refresh_status(self, now: float) -> None:
        backend = self.printer.backend()
        period = self.cli_status_period_s if getattr(backend, "via", None) == "cli" else self.status_period_s
        if now - self.last_status_at >= period:
            self.last_status_at = now
            self.printer.refresh_status()
