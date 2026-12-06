import adafruit_bno055
import board
import busio
import numpy as np
import os
import pickle

from queue import Queue
from threading import Thread
import time

from mini_bdx_runtime.imu_correction import correct_imu
from mini_bdx_runtime.imu_health import ImuRecovery, put_latest, usable


# TODO filter spikes
class Imu:
    def __init__(
        self,
        sampling_freq,
        user_pitch_bias=0,
        calibrate=False,
        upside_down=True,
        flip_xy=False,
        accel_bias=(0.0, 0.0, 0.0),
    ):
        self.sampling_freq = sampling_freq
        self.flip_xy = flip_xy
        self.accel_bias = accel_bias
        self.calibrate = calibrate

        i2c = busio.I2C(board.SCL, board.SDA)
        self.imu = adafruit_bno055.BNO055_I2C(i2c)

        # self.imu.mode = adafruit_bno055.IMUPLUS_MODE
        # self.imu.mode = adafruit_bno055.ACCGYRO_MODE
        # self.imu.mode = adafruit_bno055.GYRONLY_MODE
        self.imu.mode = adafruit_bno055.NDOF_MODE
        # self.imu.mode = adafruit_bno055.NDOF_FMC_OFF_MODE

        self.upside_down = upside_down
        self._remap()

        if self.calibrate:
            self.imu.mode = adafruit_bno055.NDOF_MODE
            calibrated = self.imu.calibrated
            while not calibrated:
                print("Calibration status: ", self.imu.calibration_status)
                print("Calibrated : ", self.imu.calibrated)
                calibrated = self.imu.calibrated
                time.sleep(0.1)
            print("CALIBRATION DONE")
            offsets_accelerometer = self.imu.offsets_accelerometer
            offsets_gyroscope = self.imu.offsets_gyroscope
            offsets_magnetometer = self.imu.offsets_magnetometer

            imu_calib_data = {
                "offsets_accelerometer": offsets_accelerometer,
                "offsets_gyroscope": offsets_gyroscope,
                "offsets_magnetometer": offsets_magnetometer,
            }
            for k, v in imu_calib_data.items():
                print(k, v)

            pickle.dump(imu_calib_data, open("imu_calib_data.pkl", "wb"))

            print("Saved", "imu_calib_data.pkl")
            exit()

        self._load_offsets(verbose=True)

        self.x_offset = 0

        # self.tare_x()

        self.last_imu_data = [0, 0, 0, 0]
        self.last_imu_data = {
            "gyro": [0, 0, 0],
            "accelero": [0, 0, 0],
        }
        self.imu_queue = Queue(maxsize=1)
        self.recovery = ImuRecovery()
        # time.monotonic() of the last successful read (imu_health.ImuWatchdog)
        self.last_read_t = time.monotonic()
        Thread(target=self.imu_worker, daemon=True).start()

    def tare_x(self):
        print("Taring x ...")
        x_values = []
        num_values = 100
        ok = False
        while not ok:
            x_values.append(np.array(self.imu.acceleration)[0])

            x_values = x_values[-num_values:]

            if len(x_values) == num_values:
                mean = np.mean(x_values)
                std = np.std(x_values)
                if std < 0.05:
                    ok = True
                    self.x_offset = mean
                    print("Tare x done")
                else:
                    print(std)

            time.sleep(0.01)

    def _configure(self):
        """Mode, axes and offsets, as at start-up. A BNO055 that reset (a hard knock on its
        power or I2C wires) comes back in CONFIG mode, where it gives no data."""
        self.imu.mode = adafruit_bno055.NDOF_MODE
        self._remap()
        self._load_offsets()

    def _remap(self):
        if self.upside_down:
            self.imu.axis_remap = (
                adafruit_bno055.AXIS_REMAP_Y,
                adafruit_bno055.AXIS_REMAP_X,
                adafruit_bno055.AXIS_REMAP_Z,
                adafruit_bno055.AXIS_REMAP_NEGATIVE,
                adafruit_bno055.AXIS_REMAP_NEGATIVE,
                adafruit_bno055.AXIS_REMAP_NEGATIVE,
            )
        else:
            self.imu.axis_remap = (
                adafruit_bno055.AXIS_REMAP_Y,
                adafruit_bno055.AXIS_REMAP_X,
                adafruit_bno055.AXIS_REMAP_Z,
                adafruit_bno055.AXIS_REMAP_NEGATIVE,
                adafruit_bno055.AXIS_REMAP_POSITIVE,
                adafruit_bno055.AXIS_REMAP_POSITIVE,
            )

    def _load_offsets(self, verbose=False):
        if os.path.exists("imu_calib_data.pkl"):
            imu_calib_data = pickle.load(open("imu_calib_data.pkl", "rb"))
            self.imu.mode = adafruit_bno055.CONFIG_MODE
            time.sleep(0.1)
            self.imu.offsets_accelerometer = imu_calib_data["offsets_accelerometer"]
            self.imu.offsets_gyroscope = imu_calib_data["offsets_gyroscope"]
            self.imu.offsets_magnetometer = imu_calib_data["offsets_magnetometer"]
            self.imu.mode = adafruit_bno055.NDOF_MODE
            time.sleep(0.1)
        elif verbose:
            print("imu_calib_data.pkl not found")
            print("Imu is running uncalibrated")

    def imu_worker(self):
        while True:
            s = time.time()
            if self.read_once() is None:
                time.sleep(1 / self.sampling_freq)  # do not spin on a dead bus
                continue
            took = time.time() - s
            time.sleep(max(0, 1 / self.sampling_freq - took))

    def read_once(self):
        """Read the sensor once and queue the sample; None (after recover()) on failure."""
        try:
            gyro = self.imu.gyro
            accelero = self.imu.acceleration
            problem = None if usable(gyro, accelero) else "no data (sensor reset?)"
        except Exception as e:
            problem = str(e)
        if problem is not None:
            self.recover(problem)
            return None
        back_after = self.recovery.ok()
        if back_after is not None:
            print(f"[IMU]: back after {back_after:.2f} s")
        gyro = np.array(gyro, dtype=float)
        accelero = np.array(accelero, dtype=float)

        accelero[0] -= self.x_offset

        gyro, accelero = correct_imu(
            gyro, accelero, flip_xy=self.flip_xy, accel_bias=self.accel_bias
        )

        data = {
            "gyro": gyro,
            "accelero": accelero,
        }

        self.last_read_t = time.monotonic()
        put_latest(self.imu_queue, data)
        return data

    def recover(self, problem):
        """Set the sensor up again, at most every ImuRecovery.retry_s."""
        if not self.recovery.failed():
            return
        print(f"[IMU]: {problem} ({self.recovery.failures} failed reads): setting it up again")
        try:
            self._configure()
        except Exception as e:
            print(f"[IMU]: setup failed, will retry: {e}")

    def get_data(self):
        try:
            self.last_imu_data = self.imu_queue.get(False)  # non blocking
        except Exception:
            pass

        return self.last_imu_data


if __name__ == "__main__":
    imu = Imu(50, upside_down=False)
    while True:
        data = imu.get_data()
        # print(data)
        print("gyro", np.around(data["gyro"], 3))
        print("accelero", np.around(data["accelero"], 3))
        print("---")
        time.sleep(1 / 25)
