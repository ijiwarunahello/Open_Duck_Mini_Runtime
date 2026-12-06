"""The walk loop with network commands: off by default, and wired correctly when enabled."""

import importlib.util
import json
import socket
import sys
import time
import types
from pathlib import Path

import pytest

from mini_bdx_runtime.mini_bdx_runtime import command_ramp, imu_health, network_commands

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
        present = []  # operator_present() per cycle (True when the list is short)
        held = ()  # buttons held down the whole time

        def __init__(self, command_freq):
            self.head_control_mode = False
            self.buttons = FakeButtons()
            for name in self.held:
                getattr(self.buttons, name).is_pressed = True
            self.calls = 0

        def operator_present(self):
            i = self.calls - 1
            return self.present[i] if 0 <= i < len(self.present) else True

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
    monkeypatch.setitem(sys.modules, "mini_bdx_runtime.imu_health", imu_health)
    return FakeController


def make_walk(monkeypatch, events, config=None, script=(), present=(), held=(), commands=True):
    controller = install_fakes(monkeypatch, events, config or {})
    controller.script = list(script)
    controller.present = list(present)
    controller.held = tuple(held)
    spec = importlib.util.spec_from_file_location("walk_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    rl = module.RLWalk("model.onnx", commands=commands)
    seen = []

    def get_obs():
        if not commands and len(seen) >= len(script):
            raise KeyboardInterrupt  # no controller to end the run: stop after len(script) cycles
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


def network_config(**extra):
    return {"network_commands": True, "network_commands_port": free_udp_port(),
            "network_commands_max_head_rate": 100.0, **extra}


def send_udp(port, *messages):
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for msg in messages:
        data = msg if isinstance(msg, bytes) else json.dumps(msg).encode()
        tx.sendto(data, ("127.0.0.1", port))
    tx.close()
    time.sleep(0.02)


WALK = [0.08, 0, 0.4, 0, 0, 0.1, 0]


def test_controller_lost_withdraws_walking_until_y_again(monkeypatch, events):
    config = network_config()
    present = [True, True, False, False, True, True]
    rl, seen = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 6, present=present)
    rl.xbox_controller.head_control_mode = False  # operator had allowed walking
    send_udp(config["network_commands_port"], {"seq": 1, "cmd": WALK})

    rl.run()

    assert seen[0][0] == 0.08 and seen[1][0] == 0.08  # walking while the operator is there
    # lost: walking stops and the network is ignored; the decel ramp brings vx down
    assert seen[2][0] < 0.08 and seen[3][0] < seen[2][0]
    assert rl.xbox_controller.head_control_mode is True  # reconnecting does not restore it
    assert rl.network.walk_allowed is False
    assert rl.network_status["walk_allowed"] is False
    rl.network.source.close()


def test_network_cannot_unpause(monkeypatch, events):
    config = network_config(start_paused=True)
    rl, _ = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 5)
    rl.xbox_controller.head_control_mode = False
    send_udp(config["network_commands_port"],
             {"seq": 1, "cmd": WALK, "paused": False, "unpause": True,
              "events": [{"id": 1, "type": "pause"}, {"id": 2, "type": "unpause"},
                         {"id": 3, "type": "A"}]})

    rl.run()

    assert rl.paused is True
    rl.network.source.close()


def test_lb_held_keeps_the_operators_phase_frequency(monkeypatch, events):
    config = network_config()
    rl, _ = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 3, held=("LB",))
    rl.xbox_controller.head_control_mode = False
    send_udp(config["network_commands_port"], {"seq": 1, "cmd": WALK, "pff": 1.15})

    rl.run()

    assert rl.phase_frequency_factor == 1.3
    rl.network.source.close()


def test_hostile_packets_do_not_stop_the_walk_loop(monkeypatch, events):
    config = network_config()
    rl, seen = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 4)
    send_udp(config["network_commands_port"],
             b'{"seq":Infinity,"cmd":[0,0,0,0,0,0,0]}',
             {"seq": 1, "cmd": [0] * 7, "events": [{"id": "x", "type": "eyes"}]},
             {"seq": 2, "cmd": [0] * 7, "events": [{"id": None}]},
             b'{"seq": 3, "cmd": [0,0,0,0,0,0,0], "ears": [NaN, NaN],'
             b' "events": [{"id": 9, "type": "eyes", "mode": "blink", "max_interval": Infinity}]}')

    rl.run()  # returns through the fake controller's KeyboardInterrupt, not an exception

    assert len(seen) == 4
    rl.network.source.close()


def test_an_error_in_the_network_step_keeps_the_loop_running(monkeypatch, events):
    config = network_config()
    rl, seen = make_walk(monkeypatch, events, config, script=[[0.0] * 7] * 3)

    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(rl.network, "step", broken)
    rl.run()

    assert len(seen) == 3 and all(cmd[:3] == [0.0, 0.0, 0.0] for cmd in seen)
    rl.network.source.close()


def test_without_a_controller_the_network_is_ignored_entirely(monkeypatch, events):
    """--no-commands: nobody can pause, so not even the head follows the visitor."""
    config = network_config(eyes=True)
    rl, seen = make_walk(monkeypatch, events, config, script=[None] * 4, commands=False)
    send_udp(config["network_commands_port"],
             {"seq": 1, "cmd": [0.08, 0, 0.4, 0, 0.05, 0.2, 0.1], "pff": 1.15, "ears": [1.0, 0.0],
              "events": [{"id": 1, "type": "eyes", "mode": "on"}]})

    rl.run()

    assert len(seen) == 4 and all(cmd == [0.0] * 7 for cmd in seen)
    assert rl.network.source.last_seq == 1  # received, then ignored
    assert rl.network_status["source"] == "no_operator"
    assert rl.network.walk_allowed is False
    assert rl.phase_frequency_factor == 1.0
    assert ("eyes", "on") not in events
    rl.network.source.close()
