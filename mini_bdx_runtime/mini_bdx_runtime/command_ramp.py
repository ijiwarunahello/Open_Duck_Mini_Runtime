"""
Ramps for the walk commands (lin_vel_x, lin_vel_y, ang_vel_yaw).

Releasing the stick drops the command from full speed to zero within one or two
control cycles. The policy rarely saw such a stop in training (the command
changes once per episode and is all-zero only 10% of the time), and the duck
rocks when it stops. The ramp brings the command toward zero at a limited rate.

- Slowing down, stopping, or reversing moves at most full_scale * dt / decel_time
  per cycle, so a full-scale command reaches zero in decel_time seconds.
  decel_time <= 0 disables it.
- Speeding up (same sign, larger magnitude, or starting from zero) moves at most
  full_scale * dt / accel_time per cycle (W65: on the real duck, pushing the stick
  to full speed made it lean backward and fall). accel_time <= 0 (the default)
  passes speeding up through unchanged, as before.
- A reversal stops first, then speeds up the other way from zero.

Head commands (indices 3 and up) pass through unchanged.
"""

import numpy as np

# Same as the controller ranges (xbox_controller.py) and the training ranges
WALK_FULL_SCALE = (0.15, 0.2, 1.0)


def _move(current, target, max_step):
    # Tolerance so that float rounding does not leave a tiny residue for one
    # more cycle
    if max_step is None or abs(target - current) <= max_step * (1 + 1e-9):
        return target
    return current + max_step * np.sign(target - current)


def step_toward(current, target, max_step, max_up=None):
    """max_step limits slowing down (None: no limit), max_up limits speeding up."""
    if current * target >= 0 and abs(target) >= abs(current):
        return _move(current, target, max_up)
    if current * target < 0:
        # Reversing: stop first, then speed up the other way next cycle
        target = 0.0
    return _move(current, target, max_step)


def _steps(seconds, dt, full_scale):
    if seconds > 0:
        return [s * dt / seconds for s in full_scale]
    return None


class DecelRamp:
    def __init__(self, decel_time, dt, full_scale=WALK_FULL_SCALE, accel_time=0.0):
        self.max_step = _steps(decel_time, dt, full_scale)
        self.max_up = _steps(accel_time, dt, full_scale)
        self.current = [0.0] * len(full_scale)

    def apply(self, commands):
        # Returns a new list: the controller reuses the list it hands out.
        commands = [float(c) for c in commands]
        if self.max_step is None and self.max_up is None:
            return commands
        for i in range(len(self.current)):
            down = self.max_step[i] if self.max_step is not None else None
            up = self.max_up[i] if self.max_up is not None else None
            self.current[i] = float(step_toward(self.current[i], commands[i], down, up))
            commands[i] = self.current[i]
        return commands
