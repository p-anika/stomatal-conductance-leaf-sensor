# Raspberry Pi setup

**Status:** sections 2 and 3 were run on the Pi on 2026-12-22, except the bus-3 (FS3000) part,
which waits for a cable. The step-by-step order is in
[pi_first_run_checklist.md](pi_first_run_checklist.md). Paste the output of each command into a
note here once it has been tried.

## 1. Check the Python version (do this first)
```
python3 --version
```
Checked 2026-11-07: the Pi runs Python 3.13.5 on Debian 13 (trixie), aarch64. The laptop runs 3.13.12. The code targets Python 3.13 on both (see docs/decision_log.md). If `python3 --version` ever shows something other than 3.13, tell Claude before running the code.

## 2. Install the hardware libraries
From the repository folder on the Pi:
```
sudo apt install -y python3-picamera2 python3-numpy python3-scipy python3-pandas
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements-pi.txt
```
- picamera2, numpy, scipy and pandas come from apt, not pip (see the notes in
  requirements-pi.txt). The venv needs `--system-site-packages` to see them.
- 2026-12-22: the logger first stopped with `ModuleNotFoundError: pandas`, and
  `sudo apt install -y python3-pandas` fixed it (pandas 2.2.3, numpy 2.2.4).
- These versions are not pinned yet; pin them after the first clean install.

## 3. Turn on I2C and check the sensors are found
Two I2C buses are used.

- **Bus 1** (`sudo raspi-config` → Interface Options → I2C): BME280, TSL2591, MLX90640.
  `i2cdetect -y 1` should show **29, 33, 77**. It did on 2026-12-22.
- **Bus 3**: FS3000 only. Add `dtoverlay=i2c3` to `/boot/firmware/config.txt` and reboot. The
  pins are GPIO4 = SDA (pin 7) and GPIO5 = SCL (pin 29), the defaults shown by `dtoverlay -h i2c3`.
  `/dev/i2c-3` appeared on 2026-12-22. `i2cdetect -y 3` should show **28**; not checked yet,
  because the FS3000 is unplugged until its cable arrives.

**Why two buses (address collision):**
- The Adafruit TSL2591 answers at **0x29 and also 0x28** (Adafruit product page).
- The FS3000's address is fixed at 0x28.
- On one shared bus every FS3000 read failed its checksum (2026-11-27). Alone, the FS3000 read
  correctly (still-air zero about 447 counts, about 0.08 m/s).
- Rule: before adding any I2C part, check every address its chip can use.

**If `i2cdetect -y 1` shows nothing but the sensor lights are on:** power off and reseat the
STEMMA QT breakout. This happened once on 2026-12-22 after unplugging the FS3000.

## 3b. Power
- `vcgencmd get_throttled` must be `throttled=0x0`.
  - On 2026-12-22 it ended at 0x50000 (under-voltage and throttling had happened since boot).
    That was with a nearly empty power bank and a long thin USB-C cable.
- Indoors, use a 5 V / 3 A wall supply.
- Outside, use a fully charged power bank and a short, thick cable.
- The logger saves `throttled_flags` (start and end) in each session's `run_manifest.json`.
  Check it before trusting a session.

## 4. Clock
The Pi 4 has no battery-backed clock, so its time can be wrong when it has no internet. TODO: how to check the clock is synced before a session.

## 5. Copying data off the Pi
- TODO.
