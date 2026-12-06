# Open Duck Mini Runtime

## Raspberry Pi zero 2W setup

### Install Raspberry Pi OS

Download Raspberry Pi OS Lite (64-bit) from here : https://www.raspberrypi.com/software/operating-systems/

Follow the instructions here to install the OS on the SD card : https://www.raspberrypi.com/documentation/computers/getting-started.html

With the Raspberry Pi Imager, you can pre-configure session, wifi and ssh. Do it like below :

![imager_setup](https://github.com/user-attachments/assets/7a4987b2-de83-41dd-ab7f-585259685f16)

> Tip: I configure the rasp to connect to my phone's hotspot, this way I can connect to it from anywhere.

### Setup SSH (If not setup during the installation)

When first booting on the rasp, you will need to connect a screen and a keyboard. The first thing you should do is connect to a wifi network and enable SSH.

To do so, you can follow this guide : https://www.raspberrypi.com/documentation/computers/configuration.html#setting-up-wifi

Then, you can connect to your rasp using SSH without having to plug a screen and a keyboard.

### Update the system and install necessary stuff

```bash
sudo apt update
sudo apt upgrade
sudo apt install git
sudo apt install python3-pip
sudo apt install python3-virtualenvwrapper
(optional) sudo apt install python3-picamzero

```

Add this to the end of the `.bashrc`:

```bash
export WORKON_HOME=$HOME/.virtualenvs
export PROJECT_HOME=$HOME/Devel
source /usr/share/virtualenvwrapper/virtualenvwrapper.sh
```

### Enable I2C

`sudo raspi-config` -> `Interface Options` -> `I2C`

TODO set 400KHz ?

### Set the usbserial latency timer

```bash
cd  /etc/udev/rules.d/
sudo touch 99-usb-serial.rules
sudo nano 99-usb-serial.rules
# copy the following line in the file
SUBSYSTEM=="usb-serial", DRIVER=="ftdi_sio", ATTR{latency_timer}="1"
```

### Set the udev rules for the motor control board

TODO


### Setup xbox one controller over bluetooth

Turn your xbox one controller on and set it in pairing mode by long pressing the sync button on the top of the controller.

Run the following commands on the rasp :

```bash
bluetoothctl
scan on
```

Wait for the controller to appear in the list, then run :

```bash
pair <controller_mac_address>
trust <controller_mac_address>
connect <controller_mac_address>
```

The led on the controller should stop blinking and stay on.

You can test that it's working by running

```bash
python3 mini_bdx_runtime/mini_bdx_runtime/xbox_controller.py
```

## Speaker wiring and configuration
Follow this tutorial

> For now, don't activate `/dev/zero` when they ask

https://learn.adafruit.com/adafruit-max98357-i2s-class-d-mono-amp?view=all


## Install the runtime

### Make a virtual environment and activate it

```bash
mkvirtualenv -p python3 open-duck-mini-runtime
workon open-duck-mini-runtime
```

Clone this repository on your rasp, cd into the repo, then :

```bash
git clone https://github.com/apirrone/Open_Duck_Mini_Runtime
cd Open_Duck_Mini_Runtime
git checkout v2
pip install -e .
```

In Raspberry Pi 5, you need to perform the following operations

```bash
pip uninstall -y RPi.GPIO
pip install lgpio
```


## Test the IMU

```bash
python3 mini_bdx_runtime/mini_bdx_runtime/raw_imu.py
```

You can also run `python3 scripts/imu_server.py` on the robot and `python3 scripts/imu_client.py --ip <robot_ip>` on your computer to check that the frame is oriented correctly. 

> To find the ip address of the robot, run `ifconfig` on the robot

## Test motors

This will allow you to verify all your motors are connected and configured.

```bash
python3 scripts/check_motors.py
```

## Make your duck_config.json

Copy `example_config.json` in the home directory of your duck and rename it `duck_config.json`.

`cp example_config.json ~/duck_config.json`

In this file, you can configure some stuff, like registering if you installed the expression features, installed the imu upside down or and other stuff. You also write the joints offsets of your duck here

### Check the IMU axes (fork addition)

The policy expects the IMU frame X forward, Y left, Z up. Standing still, the accelerometer Z should read about +9.8. Tilt the robot forward (head down): the accelerometer X should become negative. Tilt it to its left: the accelerometer Y should become negative.

- If Z is about -9.8, set `imu_upside_down` to `true`.
- If Z is right but X and Y both have the wrong sign, set `imu_flip_xy` to `true`.
- `imu_accel_bias` (`[x, y, z]`, m/s²) is added to the accelerometer. If the duck keeps falling backward, a positive X (for example `0.5`, about 3°) makes it lean forward.
- `imu_max_age_s` (seconds, default `0.25`, `0` disables): if the IMU gives no new data for this long, the walk pauses instead of feeding the policy a frozen sample. A hard fall can knock the BNO055 off the I2C bus (`[IMU]: [Errno 6] No such device or address`); the duck then holds its head up and flails. Meanwhile the IMU reader sets the sensor up again by itself (a reset BNO055 comes back in CONFIG mode and gives no data until then; this takes about 1 s). Then press A: the walk resumes if the IMU is back; if it is not, the script exits with status 75 and the systemd service (`systemd/duck-walk.service`, `RestartForceExitStatus=75`) starts it again, which opens the IMU again (about 15 s; the servos go limp in between). If that keeps happening, check the IMU wiring. After pulling this change on the Pi, reinstall the unit: `sudo cp systemd/duck-walk.service /etc/systemd/system/ && sudo systemctl daemon-reload`.

### Walk command ramps (fork addition)

- `command_decel_time` (seconds, default `0.4`): when the stick is released or pulled back, a full-scale walk command takes this long to reach zero. `0` turns it off.
- `command_accel_time` (seconds, default `0`, off): when the stick is pushed, a walk command takes this long to go from zero to full scale (0.15 m/s forward). Try it if the duck leans backward and falls when it speeds up, for example `0.5`. A reversal still stops first (`command_decel_time`), then speeds up the other way on this ramp.

To run the walk without a controller, add `--no-commands`. The commands then stay at zero and the duck stands in place.

### Record the lean (fork addition)

`--lean_log PATH` (default: `$DUCK_LEAN_LOG`, off when unset) writes one JSON line per walk cycle (50 Hz; 10 Hz while paused): the walk commands before (`cmd_in`) and after (`cmd`) the deceleration ramp, and the tilt in degrees. `pitch` is positive when the duck leans backward and `roll` when it leans to its right; `pitch_body` / `roll_body` remove `imu_accel_bias` again, so runs with a different bias compare directly. A directory gets one dated file per start (`lean-YYYYmmdd-HHMMSS.jsonl`); a path ending in `.jsonl` is used as is. Under systemd, add a drop-in with `Environment=DUCK_LEAN_LOG=/home/duck/lean_logs`.

`python -m tools.lean_report LOG_OR_DIR... --out DIR [--note "floor: rug"]` turns the files into `lean_report.md` and a single `lean_report.html` (SVG lines), one row per file:

- standing: stretches of at least 2 s with all walk commands zero, from 2 s after the last move and upright only, walking and paused apart (mean, min, max of `pitch_body`);
- stops: each release of the forward/backward stick (from beyond 0.03 m/s to below 0.01), forward or backward, with the largest backward and forward tilt from -0.5 to +2 s around it;
- tilts are a moving median over ±0.1 s (foot impacts make single accelerometer samples read 40° or more while walking). A fall is a median tilt beyond 35° held for 0.3 s; it is an estimate from the IMU only;
- falls: each fall once (stretches less than 3 s apart are one), with the forward stick at the onset and 1 s before and how long after the last push it began, so a fall while walking is not mistaken for a fall after stopping.

## Find the joints offsets

This script will guide you through finding the joints offsets of your robot that you can then write in your `duck_config.json`

> This procedure won't be necessary in the future as we will be flashing the offsets directly in each motor's eeprom.

```bash
cd scripts/
python find_soft_offsets.py
```

## Run the walk !

Download the [latest policy checkpoint ](https://github.com/apirrone/Open_Duck_Mini/blob/v2/BEST_WALK_ONNX_2.onnx) and copy it to your duck.

`cd scripts/`

`python v2_rl_walk_mujoco.py --onnx_model_path <path_to>/BEST_WALK_ONNX_2.onnx`



```
- The commands are : 
- A to pause/unpause
- X to turn on/off the projector
- B to play a random sound
- Y to turn on/off head control (very experimental, I don't recommend trying that, it can break your duck's head)
- left and right triggers to control the left and right antennas (fork: LT moves the duck's left ear, RT the right one; upstream crosses them)
- LB (new!) press and hold to increase the walking frequency, kind of a sprint mode 🙂
- RB (fork addition) to cycle the eyes: blink -> on -> off
```

### Start the walk at power-on (fork addition)

`systemd/duck-walk.service` runs the walk with the Xbox controller from boot.
The script waits for the controller before touching the servos, so the duck
stays limp until you connect. When the script ends (`systemctl stop`, an
exception or a kill) the servos are turned off and the service is not
restarted.

```bash
sudo cp systemd/duck-walk.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now duck-walk
journalctl -u duck-walk -f
```

- Stop it before running other scripts that use the servos (bench, offsets): `sudo systemctl stop duck-walk`.
- Use another model or paths with `sudo systemctl edit duck-walk` (e.g. `Environment=DUCK_ONNX=/home/duck/other.onnx`).
- If you enable `speaker` in `duck_config.json`, make the speaker the ALSA default (`/etc/asound.conf`): there is no PipeWire session under systemd, and `Sounds` fails to start on a missing HDMI output.
