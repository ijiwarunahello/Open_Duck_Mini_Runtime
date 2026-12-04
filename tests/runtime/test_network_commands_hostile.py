"""Hostile or broken input must never stop the walk loop (review of PR #17)."""

import json
import socket
import time

import pytest

from mini_bdx_runtime.mini_bdx_runtime import network_commands as nc
from mini_bdx_runtime.mini_bdx_runtime.network_commands import (
    CommandArbiter,
    NetworkCommandSource,
    parse_packet,
)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def source(clock):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    src = NetworkCommandSource(clock=clock, sock=rx)
    yield src
    src.close()


@pytest.fixture
def tx():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    yield s
    s.close()


def send(tx, source, data):
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    tx.sendto(data, source.sock.getsockname())
    time.sleep(0.01)


ZERO = [0, 0, 0, 0, 0, 0, 0]
BAD_DATAGRAMS = [
    b'{"seq": Infinity, "cmd": [0, 0, 0, 0, 0, 0, 0]}',  # OverflowError in int()
    b'{"seq": -Infinity, "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": NaN, "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": 1e400, "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": 1.5, "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": true, "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": "7", "cmd": [0, 0, 0, 0, 0, 0, 0]}',
    b'{"seq": 3, "cmd": "fast"}',
    b'{"seq": 3, "cmd": [0, 0, 0, 0, 0, 0, Infinity]}',
    b'{"seq": 3, "cmd": [0, 0, 0, 0, 0, 0, "0"]}',
    b'{"seq": 3, "cmd": [0, 0, 0, 0, 0, 0, 0], "events": {"id": 1}}',
    b"[" * 2000 + b"]" * 2000,  # RecursionError in json
    b"\xff\xfe\x00garbage",
]


@pytest.mark.parametrize("data", BAD_DATAGRAMS[:-3])
def test_parse_packet_rejects_without_raising(data):
    assert parse_packet(data) is None


def test_parse_packet_survives_deep_json_and_bad_bytes():
    assert parse_packet(b"[" * 100000 + b"]" * 100000) is None
    assert parse_packet(b"\xff\xfe\x00garbage") is None
    # events that are not a list are ignored; the command is kept
    assert parse_packet(BAD_DATAGRAMS[10])["events"] == []


def test_malformed_datagrams_are_ignored_by_the_arbiter(source, tx, clock):
    for data in BAD_DATAGRAMS[:10] + BAD_DATAGRAMS[11:]:  # [10] is a fine command
        send(tx, source, data)
    arbiter = CommandArbiter(source, clock=clock)
    out = arbiter.step([0.0] * 7)
    assert out["source"] == "idle" and source.last_seq is None
    send(tx, source, {"seq": 5, "cmd": [0, 0, 0, 0, 0, 0.1, 0]})  # a good one still gets through
    assert arbiter.step([0.0] * 7)["source"] == "network"


@pytest.mark.parametrize("bad_id", ['"x"', "null", "Infinity", "NaN", "1.5", "true", "[1]", '{"a": 1}'])
def test_events_with_bad_ids_are_dropped_not_fatal(source, tx, clock, bad_id):
    data = ('{"seq": 1, "cmd": [0, 0, 0, 0, 0, 0.1, 0], "events": [{"id": %s, "type": "eyes"},'
            ' {"id": 7, "type": "sound"}]}' % bad_id).encode()
    send(tx, source, data)
    out = CommandArbiter(source, clock=clock).step([0.0] * 7)
    assert out["source"] == "network"  # the command itself is fine
    assert [e["id"] for e in out["events"]] == [7]


def test_reported_packets_from_the_review(source, tx, clock):
    arbiter = CommandArbiter(source, clock=clock)
    send(tx, source, b'{"seq":Infinity,"cmd":[0,0,0,0,0,0,0]}')
    send(tx, source, {"seq": 1, "cmd": ZERO, "events": [{"id": "x", "type": "eyes"}]})
    send(tx, source, {"seq": 2, "cmd": ZERO, "events": [{"id": None}]})
    out = arbiter.step([0.0] * 7)
    assert out["events"] == [] and source.last_seq == 2


def test_non_finite_event_values_and_nan_ears_are_dropped(source, tx, clock):
    data = (b'{"seq": 1, "cmd": [0, 0, 0, 0, 0, 0, 0], "events": [{"type": "sound"},'
            b' {"id": 2, "type": 5}, {"id": 3, "type": "eyes", "mode": "blink", "min_interval": 1,'
            b' "max_interval": Infinity}, {"id": 4, "type": "eyes", "mode": "on"}], "ears": [NaN, 0.5]}')
    send(tx, source, data)
    out = CommandArbiter(source, clock=clock).step([0.0] * 7)
    assert out["events"] == [{"id": 4, "type": "eyes", "mode": "on"}]
    assert out["ears"] is None  # NaN does not slip through the clip


def test_internal_errors_fall_back_to_neutral(clock):
    class BrokenSource:
        def poll(self):
            raise OverflowError("boom")

        def fresh(self):
            raise RuntimeError("worse")

    logs = []
    arbiter = CommandArbiter(BrokenSource(), clock=clock, log=logs.append)
    arbiter.head.current = [0.0, 0.05, 0.1, 0.0]
    out = arbiter.step([0.0] * 7)
    assert out["cmd"] == [0.0, 0.0, 0.0, 0.0, 0.05, 0.1, 0.0]  # stop walking, head held
    assert out["source"] == "error" and out["events"] == []
    assert logs


def test_a_failing_poll_only_drops_that_cycles_input(source, clock):
    class Exploding:
        def recvfrom(self, n):
            raise ValueError("socket is weird")

        def close(self):
            pass

    real = source.sock
    source.sock = Exploding()
    real.close()
    out = CommandArbiter(source, clock=clock, log=lambda m: None).step([0.0] * 7)
    assert out["source"] == "idle"


class CountingSock:
    def __init__(self, sock):
        self.sock, self.reads = sock, 0

    def recvfrom(self, n):
        data = self.sock.recvfrom(n)
        self.reads += 1
        return data

    def close(self):
        self.sock.close()


def test_a_flood_costs_a_bounded_time_per_cycle(source, tx, clock):
    source.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    address = source.sock.getsockname()
    flood = json.dumps({"seq": 1, "cmd": ZERO,
                        "events": [{"id": i, "type": "eyes", "mode": "on"} for i in range(16)]}).encode()
    for _ in range(3000):
        tx.sendto(flood, address)
    time.sleep(0.05)

    counting = CountingSock(source.sock)
    source.sock = counting
    started = time.perf_counter()
    source.poll()
    took = time.perf_counter() - started
    assert counting.reads == nc.MAX_READS_PER_POLL  # the rest waits for later cycles
    assert source.dropped == nc.MAX_READS_PER_POLL - nc.MAX_DATAGRAMS_PER_POLL
    assert took < 0.02, f"one poll took {took * 1000:.1f} ms"

    # The flood stops; a real command arrives and is taken within a bounded number of cycles
    tx.sendto(json.dumps({"seq": 2, "cmd": [0, 0, 0, 0, 0, 0.2, 0]}).encode(), address)
    time.sleep(0.02)
    for _ in range(3000 // nc.MAX_READS_PER_POLL + 2):
        source.poll()
        if source.last_seq == 2:
            break
    assert source.last_seq == 2


def test_losing_the_operator_withdraws_walking_and_the_network(source, tx, clock):
    arbiter = CommandArbiter(source, max_head_rate=100.0, clock=clock)
    arbiter.walk_allowed = True
    walk = {"seq": 1, "cmd": [0.08, 0, 0.3, 0, 0, 0.2, 0]}
    send(tx, source, walk)
    assert arbiter.step([0.0] * 7)["cmd"][0] == 0.08
    clock.t += 0.05
    send(tx, source, {**walk, "seq": 2, "events": [{"id": 1, "type": "sound"}]})
    out = arbiter.step([0.0] * 7, operator_present=False)
    assert arbiter.walk_allowed is False
    assert out["source"] == "no_operator"
    assert out["cmd"][:3] == [0.0, 0.0, 0.0] and out["pff"] is None and out["events"] == []
    clock.t += 0.05
    send(tx, source, {**walk, "seq": 3})
    out = arbiter.step([0.0] * 7, operator_present=True)  # back, but walking stays off
    assert out["source"] == "network" and out["cmd"][:3] == [0.0, 0.0, 0.0]
