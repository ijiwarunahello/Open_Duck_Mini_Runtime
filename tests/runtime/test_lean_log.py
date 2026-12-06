"""Lean record (W65): tilt signs, file naming, never raising, and the walk loop wiring."""

import json
import types

import numpy as np
import pytest

from mini_bdx_runtime.mini_bdx_runtime.lean_log import LeanLog, resolve_path, tilt_deg
from tests.runtime.test_walk_network_commands import make_walk


def test_tilt_signs_follow_the_readme_axes():
    # Leaning backward: X positive. Leaning right: Y positive (left makes it negative)
    pitch, roll = tilt_deg([9.81 * np.sin(np.radians(5)), 0.0, 9.81 * np.cos(np.radians(5))])
    assert pitch == pytest.approx(5.0, abs=1e-6) and roll == pytest.approx(0.0)
    pitch, roll = tilt_deg([0.0, -1.0, 9.8])
    assert roll < 0 and pitch == pytest.approx(0.0)


def test_directory_gets_one_dated_file_per_start(tmp_path):
    assert resolve_path(str(tmp_path / "x.jsonl")) == str(tmp_path / "x.jsonl")
    path = resolve_path(str(tmp_path / "logs"), now=0)
    assert path.startswith(str(tmp_path / "logs" / "lean-")) and path.endswith(".jsonl")


def test_record_has_raw_and_ramped_commands_and_bias_removed_tilt(tmp_path):
    log = LeanLog(str(tmp_path / "logs"), accel_bias=[0.5, 0.0, 0.0], clock=lambda: 100.0)
    log.write(
        False,
        [0.15, 0, 0.3, 0.1, 0, 0, 0],
        [0.12, 0, 0.3, 0.1],
        {"accelero": np.array([0.5, 0.0, 9.8])},
    )
    log.close()
    (record,) = [json.loads(line) for line in open(log.path)]
    assert record["cmd_in"] == [0.15, 0, 0.3] and record["cmd"] == [0.12, 0, 0.3]
    assert record["pitch"] == pytest.approx(2.92, abs=0.01)  # what the policy sees
    assert record["pitch_body"] == pytest.approx(0.0)  # the body itself is upright
    assert record["paused"] is False and record["t"] == 100.0


def test_bad_values_and_closed_file_do_not_raise(tmp_path):
    log = LeanLog(str(tmp_path / "a.jsonl"))
    log.write(False, [0, 0, 0], [0, 0, 0], {"accelero": None})
    log.close()
    log.write(False, [0, 0, 0], [0, 0, 0], {"accelero": [0, 0, 9.8]})


class FakeImu:
    def __init__(self, acc):
        self.last_imu_data = {"accelero": np.array(acc), "gyro": np.zeros(3)}

    def get_data(self):
        return self.last_imu_data


def records(path):
    return [json.loads(line) for line in open(path)]


def test_walk_loop_off_by_default(monkeypatch):
    rl, _ = make_walk(monkeypatch, [], script=[[0.0] * 7])
    assert rl.lean_log is None


def test_walk_loop_writes_one_record_per_cycle_before_and_after_the_ramp(monkeypatch, tmp_path):
    script = [[0.15, 0, 0, 0, 0, 0, 0]] * 2 + [[0.0] * 7] * 3
    rl, _ = make_walk(monkeypatch, [], script=script)
    rl.lean_log = LeanLog(str(tmp_path / "w.jsonl"))
    rl.imu = FakeImu([0.0, 0.0, 9.8])
    rl.get_obs = lambda: np.zeros(10)
    rl.policy = types.SimpleNamespace(infer=lambda obs: np.zeros(14))
    rl.PRM = types.SimpleNamespace(nb_steps_in_period=10)
    rl.hwi.set_position_all = lambda d: None
    rl.run()
    recs = records(tmp_path / "w.jsonl")
    assert len(recs) == len(script)
    assert [r["cmd_in"][0] for r in recs] == [0.15, 0.15, 0.0, 0.0, 0.0]
    # The ramp (0.4 s at 50 Hz) brings 0.15 down by 0.0075 per cycle
    assert recs[2]["cmd"][0] == pytest.approx(0.1425)
    assert not any(r["paused"] for r in recs)


def test_walk_loop_records_while_paused(monkeypatch, tmp_path):
    rl, _ = make_walk(monkeypatch, [], config={"start_paused": True}, script=[[0.0] * 7] * 3)
    rl.lean_log = LeanLog(str(tmp_path / "p.jsonl"))
    rl.imu = FakeImu([1.0, 0.0, 9.8])
    rl.run()
    recs = records(tmp_path / "p.jsonl")
    assert len(recs) == 3 and all(r["paused"] for r in recs) and recs[0]["pitch_body"] > 5
