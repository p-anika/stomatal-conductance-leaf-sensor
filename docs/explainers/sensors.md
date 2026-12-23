# sensors (acquisition/sensors.py) and camera_capture (acquisition/camera_capture.py)

## What it does
These are the pieces the logger (T7.2) uses to talk to the hardware. Each sensor has three versions
with the same `read()`:
- **the real one**, for the Pi
- **a Simulated one**, which gives believable made-up numbers on the laptop
- **a Null one**, which returns blanks when a sensor is switched off

So the whole program can be built and tested on the laptop before the hardware arrives.

## How it works
1. **Readings.** Each `read()` returns a small record with values and a status: `ok`, `overflow`,
   `read_error`, `checksum_error`, `reverse_or_below_zero` (FS3000 only) or `unavailable`.
2. **BME280:** air temperature (°C), humidity (%), pressure (hPa).
3. **TSL2591, light.** It starts at high gain. If the light is too bright, the chip reports an
   overflow; the code then lowers the gain (high → medium → low) and tries again. It remembers the
   gain that worked and never raises it again, which is a known limitation. It reports lux, the raw
   counts, and the gain and integration time used.
4. **MLX90640, thermal camera.** It reads a 24 × 32 frame in °C at 2 Hz. A bad frame (ValueError)
   is retried up to 5 times.
5. **FS3000, wind.** It reads 5 bytes from address 0x28 on its own I2C bus (bus 3) and checks
   them:
   - **All five bytes zero:** `read_error`. A stuck bus sends zeros, and zeros pass the checksum,
     so this check comes first.
   - **Checksum:** all 5 bytes must add up to a multiple of 256, otherwise `checksum_error`.
   - **Retries:** after a `read_error` or `checksum_error` it reads again, up to
     `sensors.fs3000.max_retries` (3) more times, and it records how many attempts it needed.
   - **Conversion:** it converts the 12-bit count to m/s with the datasheet table, drawing
     straight lines between the table points.
   - **Below the zero point:** a count clearly below the table's zero point is
     `reverse_or_below_zero` with no m/s value. Clearly below means more than
     `below_zero_margin_counts` = 171 counts below 409. This happens when air flows against the
     printed arrow.
   - **Raw count:** it is kept in every reading where bytes came back.
6. **Simulated sensors.** They follow the session's light source (lamp, window, sunlight) and fan
   setting (off, low, high), so later code sees realistic changes.
7. **Camera.** `capture()` saves a JPEG and a small JSON file with the camera settings. Focus is
   manual: lens position (dioptres) = 1000 / working distance (mm).

## Why it is done this way
- **Hardware libraries are imported only inside the real classes,** so every test runs on the
  laptop (spec Section 6).
- **One shared record per sensor** means the logger never needs to know whether a sensor is
  real, simulated or switched off.
- **FS3000 from the datasheet bytes, not only a library.** Every number can be traced to the
  datasheet. The library is used once on the Pi to cross-check.
- **FS3000 on its own bus.** The TSL2591 also answers at 0x28, so on a shared bus the two chips
  talked over each other and every FS3000 read failed its checksum.
- **Never 0.00 m/s for a failure.** A reversed airflow or a stuck bus used to be reported as
  "0.00 m/s ok". That looks exactly like still air and would quietly enter the r_b calculation.
  A clear status with no value is safer (spec: no silent defaults).
- **Rejected alternatives:**
  - Stepping the TSL gain back up (not in the spec; it could flip gains every reading).
  - Treating every count below 409 as reverse flow, for now. Still air on this unit sat at
    443–454 counts in the 2026-11-27 bench test (zero about 447, noise about ±4), so a much tighter cut-off would work for
    this unit. But the zero point differs from unit to unit, so it should be measured, not
    guessed. That is open item M4 (wind_check).
  - Retrying reverse or overflow readings. These are real answers from the sensor, not bus errors.
  - A 1015 table (the module is a 1005; no table was supplied).

## Worked example
**FS3000.** The bytes `CC 01 99 01 99` (the datasheet's own example):
1. Sum = 0xCC + 0x01 + 0x99 + 0x01 + 0x99 = 0x200, and 0x200 mod 256 = 0, so the reading is valid.
2. Count = (0x01 & 0x0F) × 256 + 0x99 = 409, so the wind is **0 m/s** (the bottom of the table).

**Halfway between two table points.** Count 1218.5 lies halfway between 915 (1.07 m/s) and 1522
(2.01 m/s), so wind = 1.07 + 0.5 × (2.01 − 1.07) = **1.54 m/s**. Units: counts → m/s by
interpolation; no physics involved.

**Where the 171-count margin comes from (derivation and units).**
1. Datasheet accuracy: 5 % × 7.23 m/s = **0.36 m/s**.
2. Near zero, the table's first segment gives 1.07 m/s over (915 − 409) = 506 counts, which is
   **0.00211 m/s per count**.
3. Margin = 0.36 m/s ÷ 0.00211 (m/s)/count = **171 counts**. Units: m/s ÷ (m/s per count) = counts.
4. Cut-off = 409 − 171 = **238 counts**. Below 238 the reading is `reverse_or_below_zero`; from 238
   to 409 it is 0 m/s. In words: a reading is called reverse only when it is further below zero
   than the sensor's own stated error.
5. Check with the Pi data:
   - Still air read 443–454 counts (→ 0.07–0.09 m/s, ok) in the 2026-11-27 bench test.
   - The fan blowing backwards gave 204 and 223 counts (→ `reverse_or_below_zero`), but also
     285–291 counts. Those are **above** the 238 cut-off, so they are still reported as 0 m/s ok.
   - So 171 is a **provisional** default. It catches strong reverse flow, not weak reverse flow.
   - The fix planned in M4 (wind_check.py) is a per-unit threshold: this unit's measured zero
     offset minus k × its noise SD, stored in calibration.json.
   - A correction: an earlier version of this page said "still air dipped to about 304". That came
     from unlabelled runs in the 2026-12-22 log (304–519 counts). I assumed they were still air.
     In fact they were taken while rotating the sensor to find the airflow direction.

**Fan along the arrow (2026-12-22).** Count 2977 lies between 2908 (4.96 m/s) and 3256 (5.98 m/s):
4.96 + (2977 − 2908) / (3256 − 2908) × (5.98 − 4.96) = 4.96 + 0.198 × 1.02 = **5.16 m/s**, matching
the Pi's reading.

**Lens.** A leaf 300 mm from the lens gives 1000 / 300 = **3.33 dioptres**.

## Methods paragraph (draft)
Air temperature, humidity and pressure were measured with a BME280 sensor, illuminance with a
TSL2591 (gain reduced automatically on saturation), leaf and card temperatures with an MLX90640
thermal array (24 × 32 pixels, 2 Hz), and air velocity with an FS3000-1005 sensor read over I2C
and converted with the manufacturer's count-to-velocity table by linear interpolation (stated
accuracy 5 % of full scale, ±0.36 m s⁻¹). Leaf photographs were taken with an Arducam camera at a
fixed manual focus. Software: Python 3.13 on Raspberry Pi OS (Debian 13).

## Limitations
- **Hardware status (2026-12-22):** the BME280, TSL2591, MLX90640 and camera pass on the Pi. The
  FS3000 was checked only alone on a bus; the bus-3 setup is untested until its cable arrives.
  See `docs/pi_first_run_checklist.md`.
- **The reverse-flow cut-off is provisional.** On this unit, backward-fan readings of 285–291
  counts (2026-11-27 bench test) still pass as 0 m/s ok. It waits for the per-unit threshold from M4. Reverse flow weaker than about
  0.36 m/s cannot be told apart from still air; it reads 0 m/s.
- **Retries:** they are recorded in `sensor_log.csv` (`wind_attempts`, `thermal_attempts`). Rows
  that needed retries get the flag `<sensor>_retried`. That flag is information only: it
  invalidates nothing.
- **A sensor fault blanks only that sensor** (owner rule 2026-12-22). A wind fault sets that row's
  wind to blank, but its thermal, air and light data stay in the measurement window. See
  `docs/explainers/measurement_windows.md`.
- **The TSL2591 gain never steps back up** within a session.
- **Linear interpolation** between the FS3000 table points is an assumption; the datasheet gives
  only the points.
- **The FS3000 byte layout** matched the SparkFun library on the Pi (2026-12-22). The SparkFun
  pip package name is still UNVERIFIED.
- **Simulated values are invented** and only for testing.
