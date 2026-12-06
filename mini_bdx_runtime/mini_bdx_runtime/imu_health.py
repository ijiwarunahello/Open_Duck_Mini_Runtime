"""Notice when the IMU stops giving new data (fork addition).

On 2026-12-06 a backward fall knocked the BNO055 off the I2C bus ("[Errno 6] No such
device or address"). The reader thread stopped producing samples and the walk loop kept
feeding the policy the last one, taken mid-fall: a constant backward tilt and spin. The
duck held its head up and flailed slowly with bent knees until the service was restarted.

raw_imu.Imu records when it last read the sensor; the walk loop pauses the policy when
that is older than ``imu_max_age_s`` (duck_config.json). Pressing A then resumes the walk
if the IMU is back; if it is not, the walk script exits with RESTART_EXIT_CODE and systemd
starts it again (systemd/duck-walk.service: RestartForceExitStatus), which opens the IMU
again.
"""

from __future__ import annotations

import time
from queue import Empty, Full

# Exit status that asks systemd to start duck-walk again (EX_TEMPFAIL)
RESTART_EXIT_CODE = 75


class RestartRequested(Exception):
    """Raised in the walk loop to leave through the normal cleanup and restart."""


def put_latest(q, item):
    """Put item in a maxsize=1 queue, replacing an unread one instead of blocking.

    A blocking put() stalls the reader thread while nobody consumes the queue (the walk
    loop while paused), which would make the IMU look stale on unpause."""
    try:
        q.put_nowait(item)
        return
    except Full:
        pass
    try:
        q.get_nowait()
    except Empty:
        pass
    try:
        q.put_nowait(item)
    except Full:
        pass  # the consumer and another put raced us; a newer sample is there anyway


class ImuWatchdog:
    """Trips when the IMU's last successful read is older than max_age_s (0 disables)."""

    def __init__(self, max_age_s, clock=time.monotonic):
        if max_age_s < 0:
            raise ValueError("imu_max_age_s must be >= 0")
        self.max_age_s = max_age_s
        self.clock = clock

    def age(self, last_read_t):
        return self.clock() - last_read_t

    def stale(self, last_read_t):
        return self.max_age_s > 0 and self.age(last_read_t) > self.max_age_s
