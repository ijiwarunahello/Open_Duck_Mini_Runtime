import json
from typing import Optional
import os

HOME_DIR = os.path.expanduser("~")


class DuckConfig:

    def __init__(
        self,
        config_json_path: Optional[str] = f"{HOME_DIR}/duck_config.json",
        ignore_default: bool = False,
    ):
        """
        Looks for duck_config.json in the home directory by default.
        If not found, uses default values.
        """
        self.default = False
        try:
            self.json_config = (
                json.load(open(config_json_path, "r")) if config_json_path else {}
            )
        except FileNotFoundError:
            print(
                f"Warning : didn't find the config json file at {config_json_path}, using default values"
            )
            self.json_config = {}
            self.default = True

        if config_json_path is None:
            print("Warning : didn't provide a config json path, using default values")
            self.default = True

        if self.default and not ignore_default:
            print("")
            print("")
            print("")
            print("")
            print("======")
            print(
                "WARNING : Running with default values probably won't work well. Please make a duck_config.json file and set the parameters."
            )
            res = input("Do you still want to run ? (y/N)")
            if res.lower() != "y":
                print("Exiting...")
                exit(1)

        self.start_paused = self.json_config.get("start_paused", False)
        self.imu_upside_down = self.json_config.get("imu_upside_down", False)
        # see imu_correction.py
        self.imu_flip_xy = self.json_config.get("imu_flip_xy", False)
        self.imu_accel_bias = self.json_config.get("imu_accel_bias", [0.0, 0.0, 0.0])
        if len(self.imu_accel_bias) != 3:
            raise ValueError("imu_accel_bias must be a list of 3 numbers [x, y, z]")
        # see command_ramp.py. Seconds for a full-scale walk command to reach
        # zero when the stick is released. 0 disables the ramp.
        self.command_decel_time = self.json_config.get("command_decel_time", 0.4)
        if self.command_decel_time < 0:
            raise ValueError("command_decel_time must be >= 0")
        # see imu_health.py. Pause the policy when the IMU has given no new data for
        # this many seconds. 0 disables the check.
        self.imu_max_age_s = self.json_config.get("imu_max_age_s", 0.25)
        if self.imu_max_age_s < 0:
            raise ValueError("imu_max_age_s must be >= 0")
        # Seconds for a walk command to go from zero to full scale when the stick
        # is pushed. 0 (default) lets speeding up through unchanged.
        self.command_accel_time = self.json_config.get("command_accel_time", 0.0)
        if self.command_accel_time < 0:
            raise ValueError("command_accel_time must be >= 0")
        self.phase_frequency_factor_offset = self.json_config.get(
            "phase_frequency_factor_offset", 0.0
        )

        # see network_commands.py. Visitor commands over UDP, off by default.
        network_commands = self.json_config.get("network_commands", {})
        self.network_commands = bool(network_commands.get("enabled", False))
        self.network_commands_port = int(network_commands.get("port", 8093))
        self.network_commands_max_head_rate = float(
            network_commands.get("max_head_rate", 1.0)
        )
        if self.network_commands_max_head_rate <= 0:
            raise ValueError("network_commands.max_head_rate must be > 0")

        expression_features =self.json_config.get("expression_features", {})

        self.eyes = expression_features.get("eyes", False)
        self.projector = expression_features.get("projector", False)
        self.antennas = expression_features.get("antennas", False)
        self.speaker = expression_features.get("speaker", False)
        self.microphone = expression_features.get("microphone", False)
        self.camera = expression_features.get("camera", False)

        # default joints offsets are 0.0
        self.joints_offset = self.json_config.get(
            "joints_offsets",
            {
                "left_hip_yaw": 0.0,
                "left_hip_roll": 0.0,
                "left_hip_pitch": 0.0,
                "left_knee": 0.0,
                "left_ankle": 0.0,
                "neck_pitch": 0.0,
                "head_pitch": 0.0,
                "head_yaw": 0.0,
                "head_roll": 0.00,
                "right_hip_yaw": 0.0,
                "right_hip_roll": 0.0,
                "right_hip_pitch": 0.0,
                "right_knee": 0.0,
                "right_ankle": 0.0,
            },
        )
