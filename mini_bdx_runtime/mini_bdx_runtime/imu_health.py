"""Notice when the IMU stops giving new data (fork addition).

On 2026-12-06 a backward fall knocked the BNO055 off the I2C bus ("[Errno 6] No such
device or address"). The reader thread stopped producing samples and the walk loop kept
feeding the policy the last one, taken mid-fall: a constant backward tilt and spin. The
duck held its head up and flailed slowly with bent knees until the service was restarted.

raw_imu.Imu records when it last read the sensor; the walk loop pauses the policy when
that is older than ``imu_max_age_s`` (duck_config.json). The reader thread meanwhile sets
the sensor up again (ImuRecovery): a BNO055 knocked into a reset comes back in CONFIG mode
and gives no data until its mode is set again. Pressing A then resumes the walk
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


def usable(gyro, accelero):
    """False for what adafruit_bno055 returns in CONFIG mode (a reset sensor): Nones."""
    values = list(gyro or ()) + list(accelero or ())
    return len(values) == 6 and all(v is not None for v in values)


class ImuRecovery:
    """When the sensor keeps failing, say when to set it up again (raw_imu.Imu.recover).

    A single bad read is ignored; after failing for min_fail_s, a setup is tried every
    retry_s (a BNO055 needs about 0.65 s to boot after a reset and refuses writes until
    then)."""

    def __init__(self, min_fail_s=0.1, retry_s=0.5, clock=time.monotonic):
        self.min_fail_s = min_fail_s
        self.retry_s = retry_s
        self.clock = clock
        self.failures = 0
        self.first_fail_t = None
        self.last_try_t = None

    def failed(self):
        """Count a failed read; True when a setup should be tried now."""
        now = self.clock()
        self.failures += 1
        if self.first_fail_t is None:
            self.first_fail_t = now
        if now - self.first_fail_t < self.min_fail_s:
            return False
        if self.last_try_t is not None and now - self.last_try_t < self.retry_s:
            return False
        self.last_try_t = now
        return True

    def ok(self):
        """A good read. Returns how long the sensor was failing, or None if it was not."""
        if self.first_fail_t is None:
            return None
        lasted = self.clock() - self.first_fail_t
        self.failures = 0
        self.first_fail_t = None
        self.last_try_t = None
        return lasted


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
