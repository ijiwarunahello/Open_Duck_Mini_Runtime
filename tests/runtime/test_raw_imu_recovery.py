"""raw_imu.Imu sets a reset BNO055 up again instead of going quiet (fake sensor, no I2C)."""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from mini_bdx_runtime.mini_bdx_runtime import imu_correction, imu_health

RAW_IMU = Path(__file__).resolve().parents[2] / "mini_bdx_runtime" / "mini_bdx_runtime" / "raw_imu.py"

CONFIG_MODE = 0x00
NDOF_MODE = 0x0C


class FakeBNO055:
    """Gives data only outside CONFIG mode, like adafruit_bno055; can fail or reset."""

    def __init__(self, i2c):
        self.mode = CONFIG_MODE  # power-on default
        self.axis_remap = None
        self.errors = 0  # reads that raise before the sensor answers again
        self.setups = 0
        self.refuse_setup = 0  # setups that raise (the chip is still booting)

    def _data(self, values):
        if self.errors:
            self.errors -= 1
            raise OSError(6, "No such device or address")
        return values if self.mode != CONFIG_MODE else (None, None, None)

    @property
    def gyro(self):
        return self._data((0.01, 0.0, 0.0))

    @property
    def acceleration(self):
        return self._data((0.0, 0.0, 9.8))

    def reset(self):
        self.mode = CONFIG_MODE
        self.axis_remap = None


def load_raw_imu(monkeypatch):
    bno = types.ModuleType("adafruit_bno055")
    bno.CONFIG_MODE, bno.NDOF_MODE = CONFIG_MODE, NDOF_MODE
    bno.AXIS_REMAP_X, bno.AXIS_REMAP_Y, bno.AXIS_REMAP_Z = 0, 1, 2
    bno.AXIS_REMAP_POSITIVE, bno.AXIS_REMAP_NEGATIVE = 0, 1

    class Sensor(FakeBNO055):
        def __setattr__(self, name, value):
            if name == "mode" and value != CONFIG_MODE and getattr(self, "refuse_setup", 0):
                object.__setattr__(self, "refuse_setup", self.refuse_setup - 1)
                raise OSError(5, "Input/output error")
            if name == "mode" and value == NDOF_MODE:
                object.__setattr__(self, "setups", getattr(self, "setups", 0) + 1)
            object.__setattr__(self, name, value)

    bno.BNO055_I2C = Sensor
    board = types.ModuleType("board")
    board.SCL = board.SDA = None
    busio = types.ModuleType("busio")
    busio.I2C = lambda scl, sda: object()
    for name, module in {"adafruit_bno055": bno, "board": board, "busio": busio,
                         "mini_bdx_runtime.imu_correction": imu_correction,
                         "mini_bdx_runtime.imu_health": imu_health}.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("raw_imu_under_test", RAW_IMU)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "Thread", lambda target, daemon: types.SimpleNamespace(start=lambda: None))
    return module


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.fixture
def imu(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no imu_calib_data.pkl
    raw_imu = load_raw_imu(monkeypatch)
    imu = raw_imu.Imu(50)
    clock = Clock()
    imu.recovery = imu_health.ImuRecovery(min_fail_s=0.1, retry_s=0.5, clock=clock)
    return imu, clock


def test_starts_in_ndof_and_reads(imu):
    imu, _ = imu
    assert imu.imu.mode == NDOF_MODE
    assert imu.imu.axis_remap is not None
    data = imu.read_once()
    assert data["accelero"][2] == pytest.approx(9.8)
    assert imu.get_data() is data


def test_reset_sensor_is_set_up_again_and_reading_resumes(imu, capsys):
    imu, clock = imu
    before = imu.last_read_t
    imu.imu.errors = 3  # knocked off the bus for a moment...
    imu.imu.reset()  # ...and back in CONFIG mode, giving Nones
    setups = imu.imu.setups

    for t in (0.0, 0.02, 0.04, 0.06, 0.08):
        clock.t = t
        assert imu.read_once() is None
    assert imu.imu.setups == setups  # not before failing for 0.1 s
    clock.t = 0.12
    assert imu.read_once() is None  # this failure triggers the setup
    assert imu.imu.setups == setups + 1
    assert imu.imu.axis_remap is not None

    clock.t = 0.14
    data = imu.read_once()
    assert data is not None
    assert imu.last_read_t > before
    out = capsys.readouterr().out
    assert "setting it up again" in out
    assert "back after 0.14 s" in out


def test_setup_refused_while_booting_is_retried(imu, capsys):
    imu, clock = imu
    imu.imu.reset()
    imu.imu.refuse_setup = 1
    setups = imu.imu.setups
    clock.t = 0.0
    imu.read_once()
    clock.t = 0.12
    assert imu.read_once() is None  # setup tried and refused
    assert imu.imu.setups == setups
    assert "setup failed, will retry" in capsys.readouterr().out
    clock.t = 0.3
    assert imu.read_once() is None  # too soon to try again
    clock.t = 0.63
    assert imu.read_once() is None  # second setup works
    assert imu.imu.setups == setups + 1
    clock.t = 0.65
    assert imu.read_once() is not None
