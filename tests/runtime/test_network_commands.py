import json
import socket

import pytest

from mini_bdx_runtime.mini_bdx_runtime.network_commands import (
    CommandArbiter,
    EventLimiter,
    HeadRateLimiter,
    NetworkCommandSource,
    VISITOR_HEAD_RANGES,
    clip_visitor_command,
    clip_visitor_pff,
)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class FakeButton:
    def __init__(self, pressed=False):
        self.is_pressed = pressed


class FakeButtons:
    def __init__(self, **pressed):
        for name in ("A", "B", "X", "Y", "LB", "RB", "dpad_up", "dpad_down"):
            setattr(self, name, FakeButton(pressed.get(name, False)))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def link(clock):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    source = NetworkCommandSource(clock=clock, sock=rx)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    seq = [0]

    def send(cmd=(0, 0, 0, 0, 0, 0, 0), seq_no=None, **fields):
        seq[0] = seq[0] + 1 if seq_no is None else seq_no
        msg = {"v": 1, "seq": seq[0], "cmd": list(cmd), **fields}
        tx.sendto(json.dumps(msg).encode(), rx.getsockname())
        # loopback delivery is immediate but not synchronous
        import time

        time.sleep(0.01)

    yield source, send
    tx.close()
    source.close()


def test_visitor_command_is_clipped_and_never_goes_backward_or_sideways():
    wild = [0.5, 0.3, -2.0, 1.0, -1.0, 1.0, -1.0]
    out = clip_visitor_command(wild, walk_allowed=True)
    assert out[0] == 0.08
    assert out[1] == 0.0
    assert out[2] == -0.5
    assert out[3] == 0.0  # neck pitch: the controller never moves it either
    assert out[4] == pytest.approx(-0.18)
    assert out[5] == pytest.approx(0.3)
    assert out[6] == pytest.approx(-0.3)
    assert clip_visitor_command([-0.1, 0, 0, 0, 0, 0, 0], True)[0] == 0.0


def test_head_limits_are_60_percent_of_the_controller_ranges():
    from mini_bdx_runtime.mini_bdx_runtime import network_commands as nc

    pitch = (-0.3, 0.15)
    assert VISITOR_HEAD_RANGES[1] == pytest.approx((pitch[0] * 0.6, pitch[1] * 0.6))
    assert VISITOR_HEAD_RANGES[2] == pytest.approx((-0.3, 0.3))
    assert nc.VISITOR_PFF_RANGE == (1.0, 1.15)


def test_without_walk_permission_only_the_head_moves():
    out = clip_visitor_command([0.08, 0, 0.4, 0, 0.05, 0.2, 0.1], walk_allowed=False)
    assert out[:3] == [0.0, 0.0, 0.0]
    assert out[4:] == pytest.approx([0.05, 0.2, 0.1])
    assert clip_visitor_pff(1.15, walk_allowed=False) == 1.0
    assert clip_visitor_pff(1.4, walk_allowed=True) == 1.15
    assert clip_visitor_pff(0.5, walk_allowed=True) == 1.0


def test_head_speed_is_limited():
    head = HeadRateLimiter(max_rate=1.0)
    target = [0, 0, 0, 0, 0.3, -0.3, 0]
    out = head.apply(target, dt=0.02)
    assert out[4] == pytest.approx(0.02) and out[5] == pytest.approx(-0.02)
    for _ in range(14):
        out = head.apply(target, dt=0.02)
    assert out[4] == pytest.approx(0.3) and out[5] == pytest.approx(-0.3)
    # walk axes are left to command_ramp
    assert head.apply([0.08, 0, 0.5, 0, 0.3, -0.3, 0], dt=0.02)[:3] == [0.08, 0, 0.5]


def test_event_limiter_allows_one_per_type_per_second(clock):
    limiter = EventLimiter(clock=clock)
    assert limiter.allow("eyes")
    clock.t += 0.5
    assert not limiter.allow("eyes")
    assert limiter.allow("sound")
    clock.t += 0.6
    assert limiter.allow("eyes")


def test_network_command_reaches_the_walk_loop_clipped(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    arbiter.walk_allowed = True
    send([0.3, 0.2, 0.9, 0.5, 0.1, 0.4, 0.0], pff=1.3, ears=[0.2, 1.5])
    out = arbiter.step([0.0] * 7)
    assert out["source"] == "network"
    assert out["cmd"][:3] == [0.08, 0.0, 0.5]
    assert out["pff"] == 1.15
    assert out["ears"] == [0.2, 1.0]


def test_watchdog_returns_to_neutral_after_half_a_second(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    arbiter.walk_allowed = True
    send([0.08, 0, 0.3, 0, 0, 0.2, 0])
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.08
    clock.t += 0.4
    assert arbiter.step([0.0] * 7)["source"] == "network"
    clock.t += 0.2
    out = arbiter.step([0.0] * 7)
    assert out["source"] == "idle"
    assert out["cmd"][:3] == [0.0, 0.0, 0.0]  # the loop's DecelRamp then slows the duck
    assert out["pff"] is None


def test_stale_or_duplicated_packets_are_ignored(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    arbiter.walk_allowed = True
    send([0.05, 0, 0, 0, 0, 0, 0], seq_no=10)
    send([0.01, 0, 0, 0, 0, 0, 0], seq_no=9)  # arrived late
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.05
    send([0.02, 0, 0, 0, 0, 0, 0], seq_no=1)  # sender restarted: seq jumps far back
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.05  # within the restart gap: still late
    send([0.03, 0, 0, 0, 0, 0, 0], seq_no=5000)
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.03
    send([0.04, 0, 0, 0, 0, 0, 0], seq_no=2)  # restart from far below
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.04


def test_malformed_packets_are_ignored(link, clock):
    source, send = link
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for junk in (b"not json", b"[]", b'{"seq": 1, "cmd": [1, 2]}', b'{"seq": 1, "cmd": [NaN,0,0,0,0,0,0]}'):
        tx.sendto(junk, source.sock.getsockname())
    tx.close()
    import time

    time.sleep(0.02)
    arbiter = CommandArbiter(source, clock=clock)
    assert arbiter.step([0.0] * 7)["source"] == "idle"


def test_gamepad_wins_for_two_seconds_after_any_input(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    arbiter.walk_allowed = True
    gamepad = [0.15, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    send([0.08, 0, 0, 0, 0, 0.2, 0])
    out = arbiter.step(gamepad)
    assert out["source"] == "gamepad" and out["cmd"][0] == 0.15  # operator is not clipped

    for _ in range(4):  # stick released; network keeps sending for 1.9 s
        clock.t += 0.45
        send([0.08, 0, 0, 0, 0, 0.2, 0])
        assert arbiter.step([0.0] * 7)["source"] == "gamepad"
    clock.t += 0.2
    send([0.08, 0, 0, 0, 0, 0.2, 0])
    assert arbiter.step([0.0] * 7)["source"] == "network"

    # a trigger (ears) or a held button also counts as the operator
    assert arbiter.step([0.0] * 7, left_trigger=0.5)["source"] == "gamepad"
    clock.t += 2.1
    send()
    assert arbiter.step([0.0] * 7, buttons=FakeButtons(A=True))["source"] == "gamepad"
    clock.t += 2.1
    send()
    assert arbiter.step([0.0] * 7, buttons=FakeButtons())["source"] == "network"


def test_network_cannot_grant_walking(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    assert arbiter.walk_allowed is False  # head only by default
    send([0.08, 0, 0.5, 0, 0, 0.2, 0], walk_allowed=True, events=[{"id": 1, "type": "walk"}])
    out = arbiter.step([0.0] * 7)
    assert out["cmd"][:3] == [0.0, 0.0, 0.0]
    assert out["events"] == []
    clock.t += 0.1
    send([0.08, 0, 0.5, 0, 0, 0.2, 0], walk_allowed=True)
    assert arbiter.step([0.0] * 7)["cmd"][5] == pytest.approx(0.2)  # the head still moves
    assert arbiter.walk_allowed is False
    arbiter.toggle_walk()
    send([0.08, 0, 0.5, 0, 0, 0.2, 0])
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.08


def test_network_head_moves_at_limited_speed(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, max_head_rate=1.0, clock=clock)
    send([0, 0, 0, 0, 0, 0.3, 0])
    arbiter.step([0.0] * 7)  # first step: no elapsed time yet
    clock.t += 0.02
    send([0, 0, 0, 0, 0, 0.3, 0])
    assert arbiter.step([0.0] * 7)["cmd"][5] == pytest.approx(0.02)
    clock.t += 5.0  # a stall must not let the head jump
    send([0, 0, 0, 0, 0, 0.3, 0])
    assert arbiter.step([0.0] * 7)["cmd"][5] == pytest.approx(0.12)


def test_events_run_once_and_at_most_once_per_second_per_type(link, clock):
    source, send = link
    arbiter = CommandArbiter(source, clock=clock)
    eyes = {"id": 1, "type": "eyes", "mode": "on"}
    send(events=[eyes])
    send(events=[eyes])  # repeated for UDP losses
    out = arbiter.step([0.0] * 7)
    assert [e["id"] for e in out["events"]] == [1]

    clock.t += 0.3
    send(events=[eyes, {"id": 2, "type": "eyes", "mode": "off"}, {"id": 3, "type": "sound"}])
    out = arbiter.step([0.0] * 7)
    assert [e["id"] for e in out["events"]] == [3]  # eyes again within 1 s: dropped

    clock.t += 1.0
    send(events=[{"id": 4, "type": "eyes", "mode": "blink"}])
    out = arbiter.step([0.0] * 7)
    assert out["events"] == [{"id": 4, "type": "eyes", "mode": "blink"}]
    assert [e["id"] for e in arbiter.recent_events] == [1, 3, 4]
