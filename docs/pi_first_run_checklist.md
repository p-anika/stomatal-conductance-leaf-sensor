# Pi first-run checklist (sensors, FS3000, camera)

Do these in order. After each step, compare with "Expected". If it doesn't match, do "If it
fails", then stop and paste the output to Claude Code.

**Status (2026-12-22 bring-up):** steps 1–6 and 8–11 were run. BME280, TSL2591, MLX90640 and the
Arducam pass. The FS3000 works alone, but it must move to its own I2C bus (step 2b). It stays
unplugged until the Qwiic-to-female cable arrives. The new bus-3 steps have **not** been run yet.

**Before you leave the laptop:** commit and push, so the Pi can `git pull`.

**Before you add any I2C part (general rule):** look up **every** address its chip can answer
at, not just the main one, and check that none of them is already used on that bus. The Adafruit
TSL2591 answers at **0x29 and 0x28** (Adafruit product page). 0x28 is also the FS3000's fixed
address, so on one bus every FS3000 read failed its checksum (2026-11-27).

---

### 1. Power off and wire bus 1
- Pi **off** and unplugged.
- Connect the BME280, TSL2591 and MLX90640 to I2C bus 1 as in `docs/hardware/sensors.md`:
  pin 1 3.3 V, pin 3 SDA, pin 5 SCL, pin 6 GND (through the STEMMA QT breakout).
- **The FS3000 does NOT go on bus 1.** See step 2b.
- **Camera (through the CSI-to-HDMI extension; decision 2026-12-22):**
  1. Insert the ribbon with the contacts facing the connector contacts, and close the latch.
  2. Connect the CSI-to-HDMI adapter boards with the **shortest** HDMI cable.
  3. Check the ribbon orientation at **both** ends.
- **Expected:** nothing yet.
- **If it fails:** –

### 2. Power on, check bus 1
```
ls /dev/i2c-1
sudo apt install -y i2c-tools
i2cdetect -y 1
```
- **Expected:** `/dev/i2c-1` exists, and the grid shows **29** (TSL2591), **33** (MLX90640) and
  **77** (BME280). Nothing at 28. Seen exactly like this on 2026-12-22.
- **If it fails:**
  - **No `/dev/i2c-1`:** run `sudo raspi-config`, then Interface Options → I2C → Enable, and
    reboot.
  - **The grid is empty but the sensor lights are on:** power off, **reseat the STEMMA QT
    breakout** on the Pi header first, then check again. This happened on 2026-12-22 after
    unplugging the FS3000.
  - **One address missing:** power off and check that board's wires.
  - **All missing after reseating:** check SDA and SCL are not swapped.

### 2b. FS3000 on its own bus (bus 3) — not run yet
The FS3000 gets the Pi 4's hardware I2C bus 3, on GPIO4 and GPIO5 (the default pins; confirmed
on the Pi with `dtoverlay -h i2c3`).

1. Turn the bus on (once):
   ```
   sudo nano /boot/firmware/config.txt
   ```
   Add the line `dtoverlay=i2c3` at the end, save, and `sudo poweroff`.
2. Wire the FS3000 with a Qwiic-to-female-jumper cable, Pi **off**:

   | Qwiic wire | Signal | Pi header pin |
   | --- | --- | --- |
   | red | 3.3 V | pin 1 |
   | black | GND | pin 9 (or 14 or 20) |
   | blue | SDA (GPIO4) | pin 7 |
   | yellow | SCL (GPIO5) | pin 29 |

   - The SparkFun board's own 2.2 kΩ pull-up resistors serve bus 3, so no extra resistors are
     needed.
   - If the STEMMA QT breakout covers pin 1, use **pin 17** for 3.3 V.
   - Ground can go on **pin 9, 14 or 20**.
3. Power on and check:
   ```
   ls /dev/i2c-3
   i2cdetect -y 3
   i2cdetect -y 1
   ```
- **Expected:** `/dev/i2c-3` exists (it did on 2026-12-22), `i2cdetect -y 3` shows **28** only,
  and bus 1 still shows 29, 33, 77.
- **If it fails:**
  - **No `/dev/i2c-3`:** the `dtoverlay=i2c3` line is missing or misspelt; reboot after fixing it.
  - **Bus 3 empty:** check blue on pin 7 and yellow on pin 29 (not swapped), and red and black.

### 3. Check power and the clock
```
vcgencmd get_throttled
timedatectl show -p NTPSynchronized
```
- **Expected:** `throttled=0x0` and `NTPSynchronized=yes`.
- **If it fails:**
  - **Throttled is not 0x0:** see "Power" at the end. 0x50000 (seen 2026-12-22, with a nearly
    empty power bank and a long thin USB-C cable) means the voltage dropped too low and the CPU
    was slowed down at some point since boot.
  - **Not synchronized:** connect to the internet and wait a minute.

### 4. Get the code and the libraries
```
cd ~/stomatal-conductance-leaf-sensor
git pull
sudo apt install -y python3-picamera2 python3-numpy python3-scipy python3-pandas
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements-pi.txt
.venv/bin/pip install sparkfun-qwiic-fs3000
```
- `--system-site-packages` lets the venv see picamera2, numpy, scipy and pandas, which come from
  apt. If `.venv` already exists, skip the `venv` line.
- `sudo apt install -y python3-pandas` was the fix on 2026-12-22, when the logger stopped with
  `ModuleNotFoundError: pandas`.
- **Expected:** "Successfully installed …" or "Requirement already satisfied" for each package.
  The SparkFun pip name is UNVERIFIED. The module `qwiic_fs3000` did import on the Pi on
  2026-12-22.
- **If it fails:**
  - **SparkFun line:** search pypi.org for "qwiic fs3000" and tell Claude Code the right name.
    Step 7 still runs without it.
  - **Any other line:** paste the error.

### 5. Laptop tests, now on the Pi (no hardware used)
```
.venv/bin/python -m pytest -q tests/test_sensors.py tests/test_camera_capture.py
```
- **Expected:** `33 passed, 3 skipped`. These tests use fake drivers, so they pass as on the
  laptop. The 3 skipped tests check laptop-only error messages: they skip because the hardware
  libraries are installed on the Pi.
- **If it fails:** paste the output. This means a library version difference, not a wiring
  problem.

### 6. Real sensors, one at a time
```
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware -k bme280
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware -k tsl2591
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware -k mlx90640
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware -k fs3000
```
- **Expected:** `1 passed` for each line. The first three passed on 2026-12-22. Run the FS3000
  line only after step 2b.
- **If it fails:**
  - **`SensorUnavailable`:** that board does not answer. Go back to step 2 (or 2b for the FS3000).
  - **Anything else:** paste it.

### 7. FS3000: zero, airflow direction, and the library check (after step 2b)
Run the script from the repository folder (no `PYTHONPATH` needed now):
```
.venv/bin/python hardware_tests/test_fs3000.py
```
Each line is **one read, with no retry**, so failures show up here. An I2C error on one line is
printed and the script goes on. The last line gives a count of each status.

Run it four times:

| Run | Setup | Expected (sensor alone on a bus; still-air and backward-fan values from the 2026-11-27 bench test) |
| --- | --- | --- |
| a | Still air (cover the sensor with a cup) | count about 443–454 (this unit's zero is about 447, noise about ±4), about 0.07–0.09 m/s, `ok`. |
| b | Fan blowing **along** the AIRFLOW arrow printed on the board | A steady value, for example count 2977 = **5.16 m/s**, `ok` (2026-12-22). If the fan is very close: count about 3891, `overflow`. |
| c | Fan blowing **against** the arrow | count 204–223: status **`reverse_or_below_zero`**, m/s `nan` (before 2026-12-22 this was wrongly shown as 0.00 m/s `ok`). **Known gap:** weaker backward flow (285–291 counts in the 2026-11-27 bench test) still reads 0.00 m/s `ok` with the provisional cut-off of 238 counts, until wind_check.py sets a per-unit threshold. |
| d | Still air again | the same as run a |

- If the library loaded, its m/s should be within about 0.05 m/s of the raw decoder. They agreed
  on 2026-12-22. Above 3686 counts the library prints 7.23 m/s; our decoder says `overflow`.
- The datasheet accuracy is ±0.36 m/s (5 % of 7.23 m/s).
- **Mount the sensor with its AIRFLOW arrow pointing along the fan's airflow.** Record the
  orientation in `docs/measurement_protocol.md`.
- **If it fails:**
  - **`checksum_error` on most lines:** something else answers at 0x28 on that bus. Run
    `i2cdetect -y 3`: it should show 28 and nothing else.
  - **`read_error` with bytes `00 00 00 00 00`:** the bus is stuck. These all-zero bytes pass the
    checksum, so before 2026-12-22 they were reported as 0.00 m/s `ok`. Power off, reseat the
    cable, and power on.
  - **`I2C error: [Errno 5] Input/output error`:** the sensor is not answering. Check the bus-3
    wiring.
  - **Library and raw decoder disagree:** paste both columns. Do not use the wind values until
    this is resolved.
  - **Always `overflow`:** read the label on the module (1005 or 1015).
  - **Run c is `ok` instead of `reverse_or_below_zero`:** paste the counts. The cut-off
    (`sensors.fs3000.below_zero_margin_counts`) may need to change; that needs a decision_log
    entry.

### 8. Camera: detected?
```
rpicam-hello --list-cameras
```
- **Expected:** one camera listed: `imx708 [4608x2592 10-bit RGGB]` with three modes (seen
  2026-12-22).
- **If it fails:** `no cameras available` means you should power off, reseat the ribbon at both
  ends (check orientation and latches), and check the HDMI extension cable.

### 9. Camera: one manual-focus still
```
rpicam-still -n -o ~/focus_test.jpg --autofocus-mode manual --lens-position 3.33
```
3.33 dioptres = 1000 / 300 mm. Use 1000 divided by your real lens-to-leaf distance in mm, and
check the flag names with `rpicam-still --help`.
- **Expected:** `~/focus_test.jpg` exists, and a leaf 300 mm away looks sharp.
- **If it fails:** paste the error. For a blurry image, measure the working distance again.

### 10. Camera: dropped frames over the extension cable
```
rpicam-vid -n -t 600000 -o /dev/null
dmesg | grep -iE "unicam|cfe|csi|dropped|error" | tail -20
```
- **Expected:** `rpicam-vid` runs for 10 minutes and ends with "Halting: reached timeout", and
  `dmesg` shows no CSI or unicam errors. The only lines are the "Fixed dependency cycle(s)" boot
  messages, which are harmless. This passed through the extension on 2026-12-22, and the direct
  ribbon also works.
- **If it fails:** errors or dropped frames mean the extension cable is too long, bent or loose.
  Try the shortest HDMI cable, then the ribbon on its own without the extension.

### 11. Camera through our code
First set `sensors.arducam.working_distance_mm` in `config.yaml` to the measured lens-to-leaf
distance.
```
.venv/bin/python -m pytest -q tests/test_sensors_hardware.py --hardware -k arducam
```
- **Expected:** `1 passed` (passed 2026-12-22).
- **If it fails:**
  - **`CameraUnavailable ... picamera2`:** the venv was created without
    `--system-site-packages`, or `python3-picamera2` is missing
    (`sudo apt install -y python3-picamera2`).

### 12. If the I2C bus locks up or gives random errors (long sensor cable)
- **First, reseat the STEMMA QT breakout** (see step 2).
- If errors continue:
  ```
  sudo nano /boot/firmware/config.txt
  ```
  Add `dtparam=i2c_arm_baudrate=50000` (lower speed for bus 1), save, reboot, and repeat steps 2
  and 6.
- A lower speed also lowers the possible thermal frame rate. Check that the MLX90640 still reads
  at 2 Hz.

### 13. Power (before trusting any session)
- **Indoors, use a 5 V / 3 A wall supply** (the official Raspberry Pi supply), not the power bank.
- **For a session with the power bank:** charge it fully first, and use a short, thick USB-C
  cable.
- **After every session, open `run_manifest.json`** and look at `throttled_flags`: `start` and
  `end` should both be `throttled=0x0`.
  - If `end` is anything else (for example 0x50000), the Pi lost voltage or slowed down during
    or before the session.
  - Note that in the session notes, and do not trust its timing or sensor readings until you have
    checked them.

### 14. Paste back
Paste the output of steps 2, 2b, 3, 6, 7 (all four runs), 8, 10 and 11 to Claude Code.
