import time
import pickle
import sys

import numpy as np
from mini_bdx_runtime.rustypot_position_hwi import HWI
from mini_bdx_runtime.onnx_infer import OnnxInfer

from mini_bdx_runtime.raw_imu import Imu
from mini_bdx_runtime.imu_health import RESTART_EXIT_CODE, ImuWatchdog, RestartRequested
from mini_bdx_runtime.poly_reference_motion import PolyReferenceMotion
from mini_bdx_runtime.xbox_controller import XBoxController
from mini_bdx_runtime.feet_contacts import FeetContacts
from mini_bdx_runtime.eyes import Eyes
from mini_bdx_runtime.sounds import Sounds
from mini_bdx_runtime.antennas import Antennas
from mini_bdx_runtime.projector import Projector
from mini_bdx_runtime.rl_utils import make_action_dict, LowPassActionFilter
from mini_bdx_runtime.duck_config import DuckConfig
from mini_bdx_runtime.command_ramp import DecelRamp

import os

HOME_DIR = os.path.expanduser("~")


class RLWalk:
    def __init__(
        self,
        onnx_model_path: str,
        duck_config_path: str = f"{HOME_DIR}/duck_config.json",
        serial_port: str = "/dev/ttyACM0",
        control_freq: float = 50,
        pid=[30, 0, 0],
        action_scale=0.25,
        commands=False,
        pitch_bias=0,
        save_obs=False,
        replay_obs=None,
        cutoff_frequency=None,
        telemetry=None,
        lean_log=None,
    ):

        self.duck_config = DuckConfig(config_json_path=duck_config_path)

        # Optional state broadcast for the booth display (tools/duck_vision), off by default.
        self.telemetry = None
        if telemetry:
            try:
                from mini_bdx_runtime.telemetry import Telemetry, parse_address

                self.telemetry = Telemetry(parse_address(telemetry))
                print(f"Telemetry: {telemetry}")
            except Exception as e:  # the display is optional; walking is not
                print(f"Telemetry disabled: {e}")

        # Optional tilt record for tools/lean_report (W65), off by default.
        self.lean_log = None
        if lean_log:
            try:
                from mini_bdx_runtime.lean_log import LeanLog

                self.lean_log = LeanLog(lean_log, self.duck_config.imu_accel_bias)
                print(f"Lean log: {self.lean_log.path}")
            except Exception as e:  # the record is optional; walking is not
                print(f"Lean log disabled: {e}")

        self.commands = commands
        self.pitch_bias = pitch_bias

        self.onnx_model_path = onnx_model_path
        self.policy = OnnxInfer(self.onnx_model_path, awd=True)

        self.num_dofs = 14
        self.max_motor_velocity = 5.24  # rad/s

        # Control
        self.control_freq = control_freq
        self.pid = pid

        self.save_obs = save_obs
        if self.save_obs:
            self.saved_obs = []

        self.replay_obs = replay_obs
        if self.replay_obs is not None:
            self.replay_obs = pickle.load(open(self.replay_obs, "rb"))

        self.action_filter = None
        if cutoff_frequency is not None:
            self.action_filter = LowPassActionFilter(
                self.control_freq, cutoff_frequency
            )

        # Open the IMU first: if it is missing, exit before the controller wait and
        # before torque, instead of turning the servos on and dropping them again.
        try:
            self.imu = Imu(
                sampling_freq=int(self.control_freq),
                user_pitch_bias=self.pitch_bias,
                upside_down=self.duck_config.imu_upside_down,
                flip_xy=self.duck_config.imu_flip_xy,
                accel_bias=self.duck_config.imu_accel_bias,
            )
        except Exception as e:
            print(f"IMU (BNO055) not found on I2C bus 1 (0x28): check wiring ({e})")
            raise
        # see imu_health.py: pause instead of walking on a frozen IMU sample
        self.imu_watchdog = ImuWatchdog(getattr(self.duck_config, "imu_max_age_s", 0.25))
        self.restart_requested = False

        # Wait for the controller before touching the servos, so that the duck
        # stays limp after power-on until someone can drive it (systemd start).
        self.command_freq = 20  # hz
        if self.commands:
            self.xbox_controller = XBoxController(self.command_freq)

        # Visitor commands over UDP (network_commands.py), off unless duck_config enables
        # it. Opened before torque so that a busy port stops the script with the servos off.
        self.network = None
        if getattr(self.duck_config, "network_commands", False):
            from mini_bdx_runtime.network_commands import (
                CommandArbiter,
                NetworkCommandSource,
            )

            self.network = CommandArbiter(
                NetworkCommandSource(port=self.duck_config.network_commands_port),
                max_head_rate=self.duck_config.network_commands_max_head_rate,
            )
            if self.commands:
                # Y already switches the sticks between walking and the head. With
                # visitors, the same switch grants them walking, and both start on the head.
                self.xbox_controller.head_control_mode = True
            print(
                f"Network commands: UDP {self.duck_config.network_commands_port}"
                " (head only; Y on the controller allows walking)"
            )
        self.network_status = {}

        self.hwi = HWI(self.duck_config, serial_port)

        self.start()

        self.feet_contacts = FeetContacts()

        # Scales
        self.action_scale = action_scale

        self.last_action = np.zeros(self.num_dofs)
        self.last_last_action = np.zeros(self.num_dofs)
        self.last_last_last_action = np.zeros(self.num_dofs)

        self.init_pos = list(self.hwi.init_pos.values())

        self.motor_targets = np.array(self.init_pos.copy())
        self.prev_motor_targets = np.array(self.init_pos.copy())

        self.last_commands = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        self.command_ramp = DecelRamp(
            self.duck_config.command_decel_time,
            1 / self.control_freq,
            accel_time=getattr(self.duck_config, "command_accel_time", 0.0),
        )

        self.paused = self.duck_config.start_paused

        # Reference motion, but we only really need the length of one phase
        # TODO
        self.PRM = PolyReferenceMotion("./polynomial_coefficients.pkl")
        self.imitation_i = 0
        self.imitation_phase = np.array([0, 0])
        self.phase_frequency_factor = 1.0
        self.phase_frequency_factor_offset = (
            self.duck_config.phase_frequency_factor_offset
        )

        # Optional expression features
        if self.duck_config.eyes:
            self.eyes = Eyes()
        if self.duck_config.projector:
            self.projector = Projector()
        if self.duck_config.speaker:
            self.sounds = Sounds(
                volume=1.0, sound_directory="../mini_bdx_runtime/assets/"
            )
        if self.duck_config.antennas:
            self.antennas = Antennas()

    def get_obs(self):

        imu_data = self.imu.get_data()

        dof_pos = self.hwi.get_present_positions(
            ignore=[
                "left_antenna",
                "right_antenna",
            ]
        )  # rad

        dof_vel = self.hwi.get_present_velocities(
            ignore=[
                "left_antenna",
                "right_antenna",
            ]
        )  # rad/s

        if dof_pos is None or dof_vel is None:
            return None

        if len(dof_pos) != self.num_dofs:
            print(f"ERROR len(dof_pos) != {self.num_dofs}")
            return None

        if len(dof_vel) != self.num_dofs:
            print(f"ERROR len(dof_vel) != {self.num_dofs}")
            return None

        cmds = self.last_commands

        feet_contacts = self.feet_contacts.get()

        obs = np.concatenate(
            [
                imu_data["gyro"],
                imu_data["accelero"],
                cmds,
                dof_pos - self.init_pos,
                dof_vel * 0.05,
                self.last_action,
                self.last_last_action,
                self.last_last_last_action,
                self.motor_targets,
                feet_contacts,
                self.imitation_phase,
            ]
        )

        return obs

    def start(self):
        kps = [self.pid[0]] * 14
        kds = [self.pid[2]] * 14

        # lower head kps
        kps[5:9] = [8, 8, 8, 8]

        self.hwi.set_kps(kps)
        self.hwi.set_kds(kds)
        self.hwi.turn_on()

        time.sleep(2)

    def get_phase_frequency_factor(self, x_velocity):

        max_phase_frequency = 1.2
        min_phase_frequency = 1.0

        # Perform linear interpolation
        freq = min_phase_frequency + (abs(x_velocity) / 0.15) * (
            max_phase_frequency - min_phase_frequency
        )

        return freq

    def apply_network_commands(self, left_trigger, right_trigger):
        """Mix in the visitor's commands (network_commands.py). Called once per cycle."""
        buttons = self.buttons if self.commands else None
        # Without a controller (--no-commands) nobody can pause the duck: the network is
        # ignored entirely, head included
        operator_present = False
        if self.commands:
            operator_present = bool(self.xbox_controller.operator_present())
            if not operator_present and not self.xbox_controller.head_control_mode:
                # Controller lost (battery, radio) or its watchdog fired: back to head
                # mode, so walking stays withdrawn until the operator presses Y again
                self.xbox_controller.head_control_mode = True
                print("Controller lost: visitor walking off, network commands ignored")
            # Walking follows the controller's stick mode (Y), never the network
            walk = operator_present and not self.xbox_controller.head_control_mode
            if walk != self.network.walk_allowed:
                self.network.walk_allowed = walk
                print(f"Visitor walking {'allowed' if walk else 'off (head only)'}")
        gamepad_cmd = [float(c) for c in self.last_commands] if self.commands else [0.0] * 7
        if self.network.walk_allowed:
            # In walk mode the controller keeps its last head values; a stick held while
            # pressing Y would otherwise count as the operator driving, forever.
            gamepad_cmd[3:] = [0.0] * 4
        out = self.network.step(
            gamepad_cmd,
            left_trigger,
            right_trigger,
            buttons,
            operator_present=operator_present,
        )
        self.last_commands = out["cmd"]
        if out["pff"] is not None:
            if not (buttons is not None and buttons.LB.is_pressed):
                self.phase_frequency_factor = out["pff"]
        elif not self.commands:
            self.phase_frequency_factor = 1.0
        if out["ears"] is not None and self.duck_config.antennas:
            self.antennas.set_position_left(out["ears"][0])
            self.antennas.set_position_right(out["ears"][1])
        for event in out["events"]:
            self.run_network_event(event)
        self.network_status = {
            "source": out["source"],
            "walk_allowed": self.network.walk_allowed,
            "events": list(self.network.recent_events),
        }

    def run_network_event(self, event):
        kind = event.get("type")
        try:
            if kind == "eyes" and self.duck_config.eyes:
                self.eyes.set_mode(
                    event.get("mode", "blink"),
                    event.get("min_interval"),
                    event.get("max_interval"),
                )
            elif kind == "projector" and self.duck_config.projector:
                self.projector.switch()
            elif kind == "sound" and self.duck_config.speaker:
                self.sounds.play_random_sound()
            # "gesture" moves the head through the command itself; it is only reported.
        except Exception as e:  # a bad event must not stop the walk loop
            print(f"Network event {event} failed: {e}")

    def imu_stale(self):
        last_read_t = getattr(self.imu, "last_read_t", None)
        return last_read_t is not None and self.imu_watchdog.stale(last_read_t)

    def run(self):
        i = 0
        try:
            print("Starting")
            start_t = time.time()
            while True:
                left_trigger = 0
                right_trigger = 0
                t = time.time()

                if self.commands:
                    self.last_commands, self.buttons, left_trigger, right_trigger = (
                        self.xbox_controller.get_last_command()
                    )
                    if self.buttons.dpad_up.triggered:
                        self.phase_frequency_factor_offset += 0.05
                        print(
                            f"Phase frequency factor offset {round(self.phase_frequency_factor_offset, 3)}"
                        )

                    if self.buttons.dpad_down.triggered:
                        self.phase_frequency_factor_offset -= 0.05
                        print(
                            f"Phase frequency factor offset {round(self.phase_frequency_factor_offset, 3)}"
                        )

                    if self.buttons.LB.is_pressed:
                        self.phase_frequency_factor = 1.3
                    else:
                        self.phase_frequency_factor = 1.0

                    if self.buttons.X.triggered:
                        if self.duck_config.projector:
                            self.projector.switch()

                    if self.buttons.B.triggered:
                        if self.duck_config.speaker:
                            self.sounds.play_random_sound()

                    if self.buttons.RB.triggered:
                        if self.duck_config.eyes:
                            print(f"Eyes: {self.eyes.cycle_mode()}")

                    if self.duck_config.antennas:
                        self.antennas.set_position_left(left_trigger)
                        self.antennas.set_position_right(right_trigger)

                    if self.buttons.A.triggered and self.paused and self.imu_stale():
                        # The IMU did not come back (a fall can knock it off the I2C
                        # bus until it is opened again): start the walk over.
                        print(
                            f"IMU still gives no new data: restarting the walk (exit {RESTART_EXIT_CODE}; "
                            "systemd starts duck-walk again)"
                        )
                        self.restart_requested = True
                        raise RestartRequested()

                    if self.buttons.A.triggered:
                        self.paused = not self.paused
                        if self.paused:
                            print("PAUSE")
                        else:
                            print("UNPAUSE")

                if self.network is not None:
                    try:
                        self.apply_network_commands(left_trigger, right_trigger)
                    except Exception as e:
                        # Never let the visitor input stop the policy with torque on:
                        # stop walking, keep the head where it is
                        print(f"Network commands failed, neutral: {e!r}")
                        self.last_commands = [0.0, 0.0, 0.0, *list(self.last_commands)[3:7]]

                if self.telemetry is not None and self.telemetry.due():
                    # While paused the policy does not read the IMU, so taking a sample is
                    # safe; while walking, reuse the policy's last sample (get_data()
                    # consumes the queue and would steal it from the policy).
                    imu_data = self.imu.get_data() if self.paused else self.imu.last_imu_data
                    self.telemetry.send(
                        self.paused, self.last_commands, imu_data, self.network_status
                    )

                if self.paused:
                    if self.lean_log is not None:
                        # Same as telemetry: the policy does not read the IMU while paused
                        imu_data = self.imu.get_data()
                        self.lean_log.write(True, self.last_commands, self.last_commands, imu_data)
                    time.sleep(0.1)
                    continue

                if self.imu_stale():
                    # The policy would act on a frozen sample (imu_health.py). Hold the
                    # last targets; A then resumes, or restarts the walk if the IMU is
                    # still not back.
                    self.paused = True
                    print(
                        f"IMU gave no new data for {self.imu_watchdog.age(self.imu.last_read_t):.2f} s: PAUSE "
                        "(press A: resumes if the IMU is back, otherwise restarts duck-walk)"
                    )
                    continue

                commands_in = self.last_commands
                self.last_commands = self.command_ramp.apply(self.last_commands)

                obs = self.get_obs()
                if obs is None:
                    continue

                if self.lean_log is not None:
                    # get_obs() just took the policy's sample; reuse it
                    self.lean_log.write(
                        False, commands_in, self.last_commands, self.imu.last_imu_data
                    )

                self.imitation_i += 1 * (
                    self.phase_frequency_factor + self.phase_frequency_factor_offset
                )
                self.imitation_i = self.imitation_i % self.PRM.nb_steps_in_period
                self.imitation_phase = np.array(
                    [
                        np.cos(
                            self.imitation_i / self.PRM.nb_steps_in_period * 2 * np.pi
                        ),
                        np.sin(
                            self.imitation_i / self.PRM.nb_steps_in_period * 2 * np.pi
                        ),
                    ]
                )

                if self.save_obs:
                    self.saved_obs.append(obs)

                if self.replay_obs is not None:
                    if i < len(self.replay_obs):
                        obs = self.replay_obs[i]
                    else:
                        print("BREAKING ")
                        break

                action = self.policy.infer(obs)

                self.last_last_last_action = self.last_last_action.copy()
                self.last_last_action = self.last_action.copy()
                self.last_action = action.copy()

                # action = np.zeros(10)

                self.motor_targets = self.init_pos + action * self.action_scale

                # self.motor_targets = np.clip(
                #     self.motor_targets,
                #     self.prev_motor_targets
                #     - self.max_motor_velocity * (1 / self.control_freq),  # control dt
                #     self.prev_motor_targets
                #     + self.max_motor_velocity * (1 / self.control_freq),  # control dt
                # )

                if self.action_filter is not None:
                    self.action_filter.push(self.motor_targets)
                    filtered_motor_targets = self.action_filter.get_filtered_action()
                    if (
                        time.time() - start_t > 1
                    ):  # give time to the filter to stabilize
                        self.motor_targets = filtered_motor_targets

                self.prev_motor_targets = self.motor_targets.copy()

                head_motor_targets = self.last_commands[3:] + self.motor_targets[5:9]
                self.motor_targets[5:9] = head_motor_targets

                action_dict = make_action_dict(
                    self.motor_targets, list(self.hwi.joints.keys())
                )

                self.hwi.set_position_all(action_dict)

                i += 1

                took = time.time() - t
                # print("Full loop took", took, "fps : ", np.around(1 / took, 2))
                if (1 / self.control_freq - took) < 0:
                    print(
                        "Policy control budget exceeded by",
                        np.around(took - 1 / self.control_freq, 3),
                    )
                time.sleep(max(0, 1 / self.control_freq - took))

        except (KeyboardInterrupt, RestartRequested):
            if self.duck_config.antennas:
                self.antennas.stop()
            if self.duck_config.eyes:
                self.eyes.stop()
            if self.duck_config.projector:
                self.projector.stop()
            self.feet_contacts.stop()

        if self.save_obs:
            pickle.dump(self.saved_obs, open("robot_saved_obs.pkl", "wb"))
        print("TURNING OFF")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--onnx_model_path", type=str, required=True)
    parser.add_argument(
        "--duck_config_path",
        type=str,
        required=False,
        default=f"{HOME_DIR}/duck_config.json",
    )
    parser.add_argument("-a", "--action_scale", type=float, default=0.25)
    parser.add_argument("-p", type=int, default=30)
    parser.add_argument("-i", type=int, default=0)
    parser.add_argument("-d", type=int, default=0)
    parser.add_argument("-c", "--control_freq", type=int, default=50)
    parser.add_argument("--pitch_bias", type=float, default=0, help="deg")
    parser.add_argument(
        "--commands",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="read commands from the Xbox controller (default). --no-commands runs without a controller and keeps the commands at zero, so the robot stands in place",
    )
    parser.add_argument(
        "--save_obs",
        type=str,
        required=False,
        default=False,
        help="save the run's observations",
    )
    parser.add_argument(
        "--replay_obs",
        type=str,
        required=False,
        default=None,
        help="replay the observations from a previous run (can be from the robot or from mujoco)",
    )
    parser.add_argument("--cutoff_frequency", type=float, default=None)
    parser.add_argument(
        "--telemetry",
        type=str,
        default=os.environ.get("DUCK_TELEMETRY"),
        help="HOST:PORT to send state datagrams to (booth display). Default: $DUCK_TELEMETRY, off when unset",
    )
    parser.add_argument(
        "--lean_log",
        type=str,
        default=os.environ.get("DUCK_LEAN_LOG"),
        help="directory (one dated JSONL file per start) or .jsonl file for the tilt record read by tools/lean_report. Default: $DUCK_LEAN_LOG, off when unset",
    )

    args = parser.parse_args()
    pid = [args.p, args.i, args.d]

    print("Done parsing args")
    rl_walk = RLWalk(
        args.onnx_model_path,
        duck_config_path=args.duck_config_path,
        action_scale=args.action_scale,
        pid=pid,
        control_freq=args.control_freq,
        commands=args.commands,
        pitch_bias=args.pitch_bias,
        save_obs=args.save_obs,
        replay_obs=args.replay_obs,
        cutoff_frequency=args.cutoff_frequency,
        telemetry=args.telemetry,
        lean_log=args.lean_log,
    )
    print("Done instantiating RLWalk")
    rl_walk.run()
    if rl_walk.restart_requested:
        sys.exit(RESTART_EXIT_CODE)
