import random

import pytest

from mini_bdx_runtime.mini_bdx_runtime.network_commands import clip_visitor_command
from tools.mpd_receipt.experience import Experience
from tools.mpd_receipt.mood import LANES, PADS, MoodEngine, blink_interval


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


def pad(kind, key):
    return next(i for i, (k, n, _) in enumerate(PADS) if (k, n) == (kind, key))


def test_pad_layout_follows_w57():
    labels = [label for _, _, label in PADS]
    assert labels[:4] == ["うれしい", "ねむい", "きょうみ", "びっくり"]  # bottom row: moods
    assert labels[4:8] == ["うなずく", "みまわす", "かしげる", "おじぎ"]
    assert labels[8:12] == ["め", "みみ", "ひかり", "なく"]
    assert labels[12:] == ["てくてく", "くるくる", "じっと", "きまぐれ"]  # top row: walking


def test_last_mood_wins_and_returns_to_neutral_after_8_s(clock):
    m = MoodEngine(clock=clock, rng=random.Random(1))
    m.press(pad("mood", "happy"))
    clock.t += 2
    m.press(pad("mood", "sleepy"))
    assert m.tick()["mood"] == "sleepy"
    clock.t += 7.9
    assert m.tick()["mood"] == "sleepy"
    clock.t += 0.2
    assert m.tick()["mood"] is None


def test_same_pad_has_a_1_s_cooldown(clock):
    m = MoodEngine(clock=clock)
    assert m.press(pad("gesture", "nod"))["accepted"]
    clock.t += 0.5
    r = m.press(pad("gesture", "nod"))
    assert not r["accepted"] and r["why"] == "cooldown"
    assert m.press(pad("gesture", "bow"))["accepted"]  # another pad is fine
    clock.t += 0.6
    assert m.press(pad("gesture", "nod"))["accepted"]


def test_walking_pads_need_the_operators_permission(clock):
    m = MoodEngine(clock=clock)
    r = m.press(pad("walk", "teku"), walk_allowed=False)
    assert not r["accepted"] and r["why"] == "walk not allowed"
    assert m.press(pad("walk", "teku"), walk_allowed=True)["accepted"]
    assert m.tick("play", walk_allowed=True)["cmd"][0] > 0
    assert m.tick("play", walk_allowed=False)["cmd"][0] == 0  # permission withdrawn


def test_degraded_only_eyes_ears_and_sound(clock):
    m = MoodEngine(clock=clock)
    assert not m.press(pad("mood", "happy"), degraded=True)["accepted"]
    assert not m.press(pad("gesture", "nod"), degraded=True)["accepted"]
    assert m.press(pad("eyes", "eyes"), degraded=True)["accepted"]
    assert m.press(pad("sound", "voice"), degraded=True)["accepted"]
    out = m.tick("degraded")
    assert out["cmd"] == [0.0] * 7
    assert [e["type"] for e in out["events"]] == ["eyes", "sound"]


def test_events_for_expressions_moods_and_gestures(clock):
    m = MoodEngine(clock=clock)
    m.press(pad("mood", "surprised"))
    m.press(pad("gesture", "tilt"))
    m.press(pad("projector", "light"))
    m.press(pad("eyes", "eyes"))  # blink -> on
    events = m.tick()["events"]
    assert {"type": "gesture", "name": "tilt"} in events
    assert {"type": "projector"} in events
    assert [e["mode"] for e in events if e["type"] == "eyes"] == ["on", "on"]
    clock.t += 0.2
    out = m.tick()
    assert out["cmd"][6] != 0  # tilting the head


def test_knobs_set_tempo_and_blink(clock):
    m = MoodEngine(clock=clock)
    m.knob("tempo", 1.0)
    assert m.tick()["pff"] == 1.15
    m.knob("blink", 0.0)
    clock.t += 0.6
    events = m.tick()["events"]
    assert events == [{"type": "eyes", "mode": "blink", "min_interval": 0.75, "max_interval": 1.25}]
    assert blink_interval(1.0) == (3.0, 5.0)


def test_commands_stay_inside_the_runtime_limits(clock):
    """Whatever the visitor does, the Runtime's clipping changes nothing: the screen tells the truth."""
    rng = random.Random(3)
    m = MoodEngine(clock=clock, rng=rng)
    for _ in range(4000):
        clock.t += rng.uniform(0.01, 0.4)
        if rng.random() < 0.3:
            m.press(rng.randrange(16), walk_allowed=True)
        if rng.random() < 0.1:
            m.knob(rng.choice(list(m.knobs)), rng.random())
        for walk in (True, False):
            out = m.tick(rng.choice(["idle", "play", "print"]), walk_allowed=walk)
            assert out["cmd"][0] >= 0 and out["cmd"][1] == 0
            assert clip_visitor_command(out["cmd"], walk) == pytest.approx(out["cmd"])
            assert 1.0 <= out["pff"] <= 1.15
            assert all(0 <= e <= 1 for e in out["ears"])


def hit(lane=0, accepted=True, kind="mood", key="happy"):
    return {"lane": lane, "label": LANES[lane], "accepted": accepted, "kind": kind, "key": key}


DUCK_OK = {"status": "ok", "cmd": [0.05, 0, 0, 0, 0, 0, 0], "walk_allowed": True}


def test_play_starts_on_a_pad_and_ends_after_60_s(clock):
    e = Experience(clock=clock, wall=lambda: 0.0)
    e.input(None)  # a knob alone does not start
    assert e.state == "idle"
    e.input(hit())
    assert e.state == "play"
    notified = False
    finished = None
    for _ in range(60 * 4 + 4):
        clock.t += 0.25
        if int(clock.t * 4) % 20 == 0:
            e.input(hit(4, kind="gesture", key="nod"))
        r = e.update(DUCK_OK, "happy", 0.8)
        notified |= r["notify_last"]
        if r["finished"]:
            finished = r["finished"]
            break
    assert notified
    assert finished is not None and finished.ended_by == "time"
    assert finished.duration_s == 60.0
    assert finished.dist_m == pytest.approx(0.05 * 60, rel=0.02)  # integrated command
    assert finished.gestures["nod"] > 10
    assert e.state == "print"
    clock.t += 8.1
    e.update(DUCK_OK, None, 0.3)
    assert e.state == "idle"


def test_play_ends_after_10_s_without_input(clock):
    e = Experience(clock=clock, wall=lambda: 0.0)
    e.input(hit())
    clock.t += 5
    e.input(None)  # knobs keep the play going
    for _ in range(9):
        clock.t += 1
        assert e.update(DUCK_OK, None, 0.3)["finished"] is None
    clock.t += 1.1
    r = e.update(DUCK_OK, None, 0.3)
    assert r["finished"].ended_by == "idle"
    e.input(hit())  # pads during the hand-off do not start the next play
    assert e.state == "print"


def test_paused_duck_counts_as_degraded_not_distance(clock):
    e = Experience(clock=clock, wall=lambda: 0.0)
    e.input(hit())
    for _ in range(20):
        clock.t += 0.25
        e.input(hit())
        e.update({"status": "paused", "cmd": [0.08, 0, 0, 0, 0, 0, 0]}, None, 0.3)
    s = e.end_now()
    assert s.dist_m == 0 and s.degraded_s == pytest.approx(5.0)
    assert s.ended_by == "operator"
