"""The walk loop with network commands: off by default, and wired correctly when enabled."""

import importlib.util
import json
import socket
import sys
import time
import types
from pathlib import Path

import pytest

from mini_bdx_runtime.mini_bdx_runtime import command_ramp, network_commands

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "v2_rl_walk_mujoco.py"


class FakeButton:
    def __init__(self):
        self.is_pressed = False
        self.triggered = False


class FakeButtons:
    def __init__(self):
        for name in ("A", "B", "X", "Y", "LB", "RB", "dpad_up", "dpad_down"):
            setattr(self, name, FakeButton())


def install_fakes(monkeypatch, events, config):
    class FakeHWI:
        def __init__(self, duck_config, serial_port):
            events.append("hwi")
            self.joints = {f"j{i}": i for i in range(14)}
            self.init_pos = {name: 0.0 for name in self.joints}

        def set_kps(self, kps):
            pass

        def set_kds(self, kds):
            pass

        def turn_on(self):
            events.append("turn_on")

    class FakeController:
        script = []  # commands handed out, one per cycle

        def __init__(self, command_freq):
            self.head_control_mode = False
            self.buttons = FakeButtons()
            self.calls = 0

        def get_last_command(self):
            if self.calls >= len(self.script):
                raise KeyboardInterrupt
            cmd = self.script[self.calls]
            self.calls += 1
            return list(cmd), self.buttons, 0.0, 0.0

    class FakeDuckConfig:
        def __init__(self, config_json_path=None):
            self.imu_upside_down = False
            self.imu_flip_xy = False
            self.imu_accel_bias = [0.0, 0.0, 0.0]
            self.start_paused = False
            self.phase_frequency_factor_offset = 0.0
            self.command_decel_time = 0.4
            self.eyes = self.projector = self.speaker = self.antennas = False
            for key, value in config.items():
                setattr(self, key, value)

    class Noop:
        def __init__(self, *args, **kwargs):
            pass

        def stop(self):
            pass

    class FakeEyes(Noop):
        def set_mode(self, mode, min_interval=None, max_interval=None):
            events.append(("eyes", mode))

    fakes = {
        "rustypot_position_hwi": {"HWI": FakeHWI},
        "onnx_infer": {"OnnxInfer": Noop},
        "raw_imu": {"Imu": Noop},
        "poly_reference_motion": {"PolyReferenceMotion": Noop},
        "xbox_controller": {"XBoxController": FakeController},
        "feet_contacts": {"FeetContacts": Noop},
        "eyes": {"Eyes": FakeEyes},
        "sounds": {"Sounds": Noop},
        "antennas": {"Antennas": Noop},
        "projector": {"Projector": Noop},
        "rl_utils": {"make_action_dict": Noop, "LowPassActionFilter": Noop},
        "duck_config": {"DuckConfig": FakeDuckConfig},
        "command_ramp": {"DecelRamp": command_ramp.DecelRamp},
    }
    package = types.ModuleType("mini_bdx_runtime")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "mini_bdx_runtime", package)
    for name, attrs in fakes.items():
        module = types.ModuleType(f"mini_bdx_runtime.{name}")
        for attr, value in attrs.items():
            setattr(module, attr, value)
        monkeypatch.setitem(sys.modules, f"mini_bdx_runtime.{name}", module)
    monkeypatch.setitem(sys.modules, "mini_bdx_runtime.network_commands", network_commands)
    return FakeController


def make_walk(monkeypatch, events, config=None, script=()):
    controller = install_fakes(monkeypatch, events, config or {})
    controller.script = list(script)
    spec = importlib.util.spec_from_file_location("walk_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    rl = module.RLWalk("model.onnx", commands=True)
    seen = []

    def get_obs():
        seen.append(list(rl.last_commands))
        return None  # the loop skips the policy

    rl.get_obs = get_obs
    return rl, seen


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def events():
    return []


def test_off_by_default_the_controller_drives_as_before(monkeypatch, events):
    script = [[0.15, 0, 0.5, 0, 0.1, 0.2, 0]] * 3 + [[0.0] * 7] * 2
    rl, seen = make_walk(monkeypatch, events, script=script)
    assert rl.network is None
    assert rl.xbox_controller.head_control_mode is False

    rl.run()

    ramp = command_ramp.DecelRamp(0.4, 1 / 50)
    assert seen == [ramp.apply(cmd) for cmd in script]
    assert rl.network_status == {}


def test_enabled_opens_the_port_before_torque_and_starts_head_only(monkeypatch, events):
    port = free_udp_port()
    config = {"network_commands": True, "network_commands_port": port,
              "network_commands_max_head_rate": 1.0}
    rl, _ = make_walk(monkeypatch, events, config)
    assert rl.network is not None
    assert rl.network.source.sock.getsockname()[1] == port
    assert rl.xbox_controller.head_control_mode is True  # sticks on the head, visitor head only
    assert rl.network.walk_allowed is False
    rl.network.source.close()


def test_enabled_visitor_command_is_clipped_and_events_reach_the_eyes(monkeypatch, events):
    port = free_udp_port()
    config = {"network_commands": True, "network_commands_port": port,
              "network_commands_max_head_rate": 100.0, "eyes": True}
    rl, seen = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 4)
    rl.xbox_controller.head_control_mode = False  # operator pressed Y: walking allowed

    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    msg = {"seq": 1, "cmd": [0.5, 0.2, 2.0, 0, 0, 0.1, 0], "pff": 1.3,
           "events": [{"id": 1, "type": "eyes", "mode": "on"}]}
    tx.sendto(json.dumps(msg).encode(), ("127.0.0.1", port))
    tx.close()
    time.sleep(0.02)

    rl.run()

    assert rl.network.walk_allowed is True
    assert ("eyes", "on") in events
    assert rl.phase_frequency_factor == 1.15
    # visitor limits, then the decel ramp (speeding up passes through)
    assert seen[0][:3] == [0.08, 0.0, 0.5]
    assert rl.network_status["source"] == "network"
    assert rl.network_status["walk_allowed"] is True
    assert rl.network_status["events"][0]["type"] == "eyes"
    rl.network.source.close()
