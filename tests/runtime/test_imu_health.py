"""A frozen IMU must pause the walk instead of feeding the policy an old sample."""

from queue import Queue

import pytest

from mini_bdx_runtime.mini_bdx_runtime.imu_health import ImuWatchdog, put_latest

from test_walk_network_commands import make_walk  # noqa: E402  (tests/runtime is on sys.path)


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def test_put_latest_replaces_an_unread_sample_instead_of_blocking():
    q = Queue(maxsize=1)
    put_latest(q, "old")
    put_latest(q, "new")  # a blocking put() would hang here
    assert q.get_nowait() == "new"
    assert q.empty()


def test_watchdog_trips_only_after_max_age():
    clock = Clock()
    dog = ImuWatchdog(0.25, clock=clock)
    assert not dog.stale(100.0)
    clock.t = 100.25
    assert not dog.stale(100.0)
    clock.t = 100.26
    assert dog.stale(100.0)
    assert dog.age(100.0) == pytest.approx(0.26)


def test_watchdog_zero_disables_and_negative_is_rejected():
    clock = Clock(1e6)
    assert not ImuWatchdog(0, clock=clock).stale(0.0)
    with pytest.raises(ValueError):
        ImuWatchdog(-0.1)


@pytest.fixture
def events():
    return []


def walk_with_imu(monkeypatch, events, script, clock_times, read_times):
    """Walk loop where, on cycle i, the clock reads clock_times[i] and the IMU last read the
    sensor at read_times[i]."""
    rl, seen = make_walk(monkeypatch, events, script=script)
    clock = Clock(clock_times[0])
    rl.imu_watchdog = ImuWatchdog(0.25, clock=clock)
    rl.imu.last_read_t = read_times[0]
    original = rl.xbox_controller.get_last_command

    def get_last_command():
        i = min(rl.xbox_controller.calls, len(script) - 1)
        clock.t = clock_times[i]
        rl.imu.last_read_t = read_times[i]
        return original()

    rl.xbox_controller.get_last_command = get_last_command
    return rl, seen


def test_frozen_imu_pauses_the_walk(monkeypatch, events, capsys):
    # the IMU last read the sensor at t=10.0; the clock runs on to 10.5
    rl, seen = walk_with_imu(
        monkeypatch, events, [[0.1, 0, 0, 0, 0, 0, 0]] * 4,
        clock_times=[10.0, 10.1, 10.5, 10.6], read_times=[10.0] * 4,
    )

    rl.run()

    assert len(seen) == 2  # cycles 3 and 4 never reach the policy
    assert rl.paused is True
    assert "IMU gave no new data for 0.50 s: PAUSE" in capsys.readouterr().out


def test_fresh_imu_keeps_walking(monkeypatch, events):
    rl, seen = walk_with_imu(
        monkeypatch, events, [[0.1, 0, 0, 0, 0, 0, 0]] * 3,
        clock_times=[10.0, 10.5, 11.0], read_times=[10.0, 10.5, 11.0],
    )

    rl.run()

    assert len(seen) == 3
    assert rl.paused is False
