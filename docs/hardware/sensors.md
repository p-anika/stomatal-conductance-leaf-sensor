# Sensors (T7.1, M1, N1): hardware guide

Code: `acquisition/sensors.py` (BME280, TSL2591, MLX90640, FS3000) and
`acquisition/camera_capture.py` (Arducam).

## Bring-up results (2026-12-22)
- **Pass on the Pi:** the BME280, TSL2591, MLX90640 and Arducam hardware tests
  (`4 passed`). The Arducam went through the CSI-to-HDMI extension: 10 minutes of `rpicam-vid`
  with no errors, and a clear test photo. The direct ribbon also works.
- **FS3000 root cause:**
  - The Adafruit TSL2591 answers at **both 0x29 and 0x28** (Adafruit product page), and 0x28 is
    the FS3000's fixed address.
  - With all four sensors on one bus, the two chips answered at the same time, so every FS3000
    read failed its checksum (2026-11-27).
  - **Fix:** the FS3000 gets its own hardware I2C bus, **bus 3** (`dtoverlay=i2c3`,
    config `sensors.fs3000.i2c_bus: 3`).
  - It is unplugged until the Qwiic-to-female cable arrives, so the bus-3 setup is **untested**.
- **FS3000 alone on a bus** (still-air and backward-fan rows: 2026-11-27 bench test; fan-along-the-arrow and stuck-bus rows: 2026-12-22):

  | Condition | Count | Reading |
  | --- | --- | --- |
  | Still air (and under a cup) | 443–454 (zero about 447, noise about ±4) | about 0.07–0.09 m/s |
  | Fan along the printed AIRFLOW arrow | 2977 | 5.16 m/s |
  | Fan very close | 3891 | overflow |
  | Fan blowing backwards | 204, 223 and 285–291 | used to be 0.00 m/s `ok`. Now 204 and 223 are `reverse_or_below_zero`; 285–291 still pass as 0 m/s `ok` with the provisional cut-off (238), until M4 |
  | Stuck bus | `00 00 00 00 00` | passes the checksum; used to be 0.00 m/s `ok`; now `read_error` |

  - The raw decoder and the SparkFun library agreed.
- **Other findings:**
  - After unplugging the FS3000, bus 1 showed no devices (sensor lights on) until the STEMMA QT
    breakout was reseated.
  - The logger needed `sudo apt install -y python3-pandas`.
  - The final `get_throttled` was 0x50000: a nearly empty power bank and a long thin USB-C cable.

## Parts needed
- Raspberry Pi (Debian 13 trixie, Python 3.13.5), power supply, microSD card with the repository.
- BME280 (air temperature, humidity, pressure), TSL2591 (light), MLX90640 (thermal camera): these
  already work with `hardware_tests/test_*.py`.
- FS3000-1005 air-velocity sensor on a breakout board (SparkFun Qwiic, 3.3 V), and a
  Qwiic-to-female-jumper cable for bus 3.
- Arducam camera, ribbon cable, and the passive CSI-to-HDMI extension (two adapter boards plus a
  short HDMI cable that carries the camera signal; **it is not a video output**).
- Qwiic / STEMMA QT cables (or jumper wires).
- To check the FS3000: the fan used in the experiment.

## Setup and wiring (with pin names)
Power the Pi **off** before connecting anything.

**Bus 1: BME280, TSL2591, MLX90640**

| Pi header pin | Signal | Qwiic / STEMMA QT wire colour | Goes to |
| --- | --- | --- | --- |
| Pin 1 | 3.3 V | red | VIN / 3V3 of each of the three boards |
| Pin 3 | GPIO2 = SDA1 | blue | SDA |
| Pin 5 | GPIO3 = SCL1 | yellow | SCL |
| Pin 6 | GND | black | GND |

- The three boards can be chained with Qwiic / STEMMA QT cables (any order).

**Bus 3: FS3000 only.** First add `dtoverlay=i2c3` to `/boot/firmware/config.txt` and reboot.
GPIO4 and GPIO5 are the default pins (`dtoverlay -h i2c3`).

| Pi header pin | Signal | Qwiic wire colour | Goes to |
| --- | --- | --- | --- |
| Pin 1 (or pin 17, also 3.3 V, if pin 1 is covered) | 3.3 V | red | FS3000 3V3 |
| Pin 7 | GPIO4 = SDA3 | blue | FS3000 SDA |
| Pin 29 | GPIO5 = SCL3 | yellow | FS3000 SCL |
| Pin 9 (or 14 or 20) | GND | black | FS3000 GND |

- The SparkFun board's own 2.2 kΩ pull-ups serve bus 3.
- **Why a separate bus:** the TSL2591 also answers at 0x28. **Before adding any I2C part, check
  every address its chip can use**, not just the main one.
- **Use 3.3 V, not 5 V.** The FS3000's own supply is 3.3 V (datasheet 3.2), and its accuracy
  depends on a steady supply.
- **Keep SDA and SCL wires about the same length.** The datasheet (5.1) says the load on both
  lines should be equal. Long cables can cause lock-ups; see the checklist.
- **Expected I2C addresses (seen on the Pi 2026-12-22):**
  - **bus 1** = 29 (TSL2591), 33 (MLX90640), 77 (BME280);
  - **bus 3** = 28 (FS3000, datasheet 5.1.1; bus 3 not yet checked with the sensor on it).
- **FS3000 direction:** point the **AIRFLOW arrow printed on the board** along the fan's
  airflow, at the leaf position. Flow against the arrow reads below the zero point and is now
  reported as `reverse_or_below_zero`.
- **Camera (through the CSI-to-HDMI extension, so the Pi sits about 50 cm from the sensor head):**
  1. Pi off.
  2. Open the CSI connector latch and insert the ribbon with its metal contacts facing the contacts
     inside the connector. Close the latch.
  3. Do the same on the extension's adapter board.
  4. Connect the two adapter boards with the **shortest** HDMI cable you have.

  Check your Pi model's camera connector in the Raspberry Pi camera documentation before you plug
  anything in: Pi 4 and Pi 5 use different connector sizes.

## Commands to run on the Pi
Follow `docs/pi_first_run_checklist.md`, in order. The key commands are:
```
i2cdetect -y 1
i2cdetect -y 3
.venv/bin/python -m pytest -q tests/test_sensors.py tests/test_camera_capture.py
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware
.venv/bin/python hardware_tests/test_fs3000.py
rpicam-hello --list-cameras
```

## What a good result looks like
- `i2cdetect -y 1` shows 29, 33 and 77. `i2cdetect -y 3` shows 28.
- The hardware tests pass. Typical values:
  - BME280: room temperature about 18–28 °C, humidity 20–80 %, pressure about 950–1050 hPa.
  - MLX90640: a 24 × 32 frame with a median near room temperature.
- **FS3000:**
  - Fan off: about 0.08 m/s (counts about 443–454).
  - Fan along the arrow: a steady value. Accuracy is **5 % of full scale, about ±0.36 m/s**
    (datasheet 3.3).
  - Fan against the arrow: `reverse_or_below_zero`.
  - The raw decoder and the SparkFun library should agree within about 0.05 m/s.
- **Camera:** `rpicam-hello --list-cameras` lists one camera, and the camera hardware test saves a
  JPEG of more than 10 kB.

## What failure looks like, and the first thing to check
| Symptom | First thing to check |
| --- | --- |
| `i2cdetect -y 1` empty but the sensor lights are on | Reseat the STEMMA QT breakout on the header |
| An address missing in `i2cdetect` | That board's 3.3 V and GND wires; then SDA/SCL swapped |
| No `/dev/i2c-3` | `dtoverlay=i2c3` missing from `/boot/firmware/config.txt`, or no reboot |
| `Remote I/O error` or random read errors | Cable length: shorten it, or lower the I2C speed (see the checklist) |
| FS3000 `checksum_error` every time | Another chip at 0x28 on the same bus (the TSL2591 does this): `i2cdetect -y 3` must show only 28 |
| FS3000 `read_error`, bytes all `00` | Stuck bus: power off, reseat the cable |
| FS3000 `reverse_or_below_zero` with the fan on | The sensor faces the wrong way: turn its AIRFLOW arrow along the flow |
| `throttled_flags` end not `0x0` in `run_manifest.json` | Power: 5 V / 3 A wall supply indoors; a full power bank and a short thick cable outside |
| FS3000 always `overflow` | Wrong variant: read the label on the module (1005 or 1015); only 1005 has a table |
| TSL2591 `overflow` even at low gain | The sensor is pointed straight into the lamp: angle it or add a diffuser |
| `no cameras available` | Ribbon orientation and the latch at both ends; then the HDMI extension cable |
| Camera works for a while, then errors | The extension cable is too long or bent; try the shortest cable |

## What to paste back to Claude Code (last 20 lines of output)
Paste the output of every checklist step, especially `i2cdetect -y 1` and `-y 3`, the hardware test summary,
the 10 lines from `hardware_tests/test_fs3000.py`, and `rpicam-hello --list-cameras`.
