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


def press_a_on(rl, cycle):
    """Make the A button 'triggered' only on the given controller cycle."""
    inner = rl.xbox_controller.get_last_command

    def get_last_command():
        rl.xbox_controller.buttons.A.triggered = rl.xbox_controller.calls == cycle
        return inner()

    rl.xbox_controller.get_last_command = get_last_command


def test_a_while_the_imu_is_still_frozen_restarts_the_walk(monkeypatch, events, capsys):
    rl, seen = walk_with_imu(
        monkeypatch, events, [[0.0] * 7] * 5,
        clock_times=[10.0, 10.5, 11.0, 11.5, 12.0], read_times=[10.0] * 5,
    )
    press_a_on(rl, 3)

    rl.run()  # leaves through the normal cleanup instead of raising

    assert rl.restart_requested is True
    assert len(seen) == 1
    assert "restarting the walk (exit 75" in capsys.readouterr().out


def test_a_after_the_imu_is_back_just_resumes(monkeypatch, events):
    # frozen on cycles 1-2, back (fresh reads) from cycle 3, A on cycle 3
    rl, seen = walk_with_imu(
        monkeypatch, events, [[0.0] * 7] * 5,
        clock_times=[10.0, 10.5, 11.0, 11.5, 12.0], read_times=[10.0, 10.0, 11.0, 11.5, 12.0],
    )
    press_a_on(rl, 3)

    rl.run()

    assert rl.restart_requested is False
    assert rl.paused is False
    assert len(seen) == 3  # cycle 1, then cycles 4 and 5 after A


def test_usable_rejects_what_a_reset_sensor_returns():
    from mini_bdx_runtime.mini_bdx_runtime.imu_health import usable

    assert usable((0.1, 0.0, -0.2), (0.3, 0.0, 9.8))
    assert not usable((None, None, None), (None, None, None))  # CONFIG mode
    assert not usable((0.1, 0.0, -0.2), (None, None, None))
    assert not usable(None, (0.3, 0.0, 9.8))


def test_recovery_ignores_a_single_bad_read_then_retries_every_half_second():
    from mini_bdx_runtime.mini_bdx_runtime.imu_health import ImuRecovery

    clock = Clock(0.0)
    rec = ImuRecovery(min_fail_s=0.1, retry_s=0.5, clock=clock)
    assert rec.failed() is False  # t=0, first failure
    clock.t = 0.05
    assert rec.failed() is False
    clock.t = 0.12
    assert rec.failed() is True  # failing for 0.1 s: set it up
    clock.t = 0.4
    assert rec.failed() is False  # too soon after the last try
    clock.t = 0.63
    assert rec.failed() is True
    assert rec.failures == 5
    clock.t = 1.2
    assert rec.ok() == pytest.approx(1.2)
    assert rec.failures == 0
    assert rec.ok() is None  # already fine


def test_recovery_after_a_blip_starts_counting_again():
    from mini_bdx_runtime.mini_bdx_runtime.imu_health import ImuRecovery

    clock = Clock(0.0)
    rec = ImuRecovery(clock=clock)
    rec.failed()
    clock.t = 0.02
    assert rec.ok() == pytest.approx(0.02)
    clock.t = 5.0
    assert rec.failed() is False  # a new failure needs its own 0.1 s
