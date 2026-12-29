# combined_logger (acquisition/combined_logger.py, T7.2)

## What it does
This is the program you run on the Pi during a measurement. It asks for the session details, such
as the plant and the light. It makes sure the clock is right, then reads every sensor once every 5
seconds until you press Ctrl+C. Each reading becomes one row of `sensor_log.csv`. The full thermal
picture is saved too, so everything can be reprocessed later. A `run_manifest.json` file records
exactly which code, settings and package versions produced the data. With `--simulate` it runs on
a laptop using fake sensors. Simulated sessions are marked `synthetic` so they never mix with real
data.

## How it works
1. **Collect the answers** (`session_metadata.collect_answers`). Flags you gave are checked, and
   anything missing is asked for. Nothing is written yet.
2. **Clock check** (`resolve_clock`). It returns the clock status (`ntp_synced`, `manual_offset` or
   `unsynced`), the offset in seconds and the session flags.
   - It refuses to start if the system time is before `clock.min_valid_date` or before the last
     session in `session_metadata.csv`.
   - If the Pi has no internet time, it asks you for the true time from a phone. It stores
     `clock_offset_s = typed time − system time`, in seconds. The typed time must pass the same two
     checks.
   - If you type nothing, it refuses, unless you pass `--allow-unsynced-clock`.
   - `--simulate` skips the question.
3. **Build the sensors** (`acquisition.sensors.build_sensors`). A missing sensor stops here, before
   any folder is made.
4. **Start the session** (`session_metadata.start_session`). This writes `session.json` and one row
   of `session_metadata.csv`.
5. **Write the manifest and events file.**
   - `run_manifest.json` holds the start time, clock status and offset, the git commit, a copy of
     config.yaml, the SHA-256 hash of calibration.json, the package versions, the sensor settings
     and the ROIs, and the undervoltage flags (`vcgencmd get_throttled`).
   - `events.csv` is created with only its header.
6. **The loop** (`run_logger`), once every `acquisition.log_interval_sec` (5 s):
   - Read the BME280, TSL2591, MLX90640 and FS3000. A disabled sensor gives blanks.
   - Append the 24 × 32 frame to `thermal_frames.f32` (`ThermalWriter.append`) and note its number
     in `thermal_frame_idx`.
   - Compute the leaf, card and wet-reference statistics (`thermal_roi.roi_stats`: mean, median,
     standard deviation and pixel count after trimming outlier pixels).
   - Check each value against `qc.ranges` (`qc.qc_flag_table`) and add flags for sensor status
     problems.
   - Write the row (`make_row`) and flush it to the card.
   - Every 60 s, ask the camera for a photo. It is a NullCamera until the camera is enabled.
7. **Stop.** On Ctrl+C or after `--max-samples` rows it saves everything to the card (fsync) and
   rewrites the manifest with `end_iso`, `n_samples` and `stop_reason`.

**The thermal file format:** frame after frame, 768 numbers each, stored as float32
little-endian, row by row (24 rows × 32 columns), in °C. Each frame is 768 × 4 = 3,072 bytes. Frame
k starts at byte 3,072 × k. To read it back:
`numpy.fromfile(path, dtype="<f4").reshape(-1, 24, 32)`.

## Why it is done this way
- **One binary file for all thermal frames, not one file per frame.** Hundreds of tiny files are
  slow, and they are easy to corrupt when power is cut (B13). The data rate is tiny (3,072 bytes
  every 5 s ≈ 0.6 kB/s), so the SD card's speed is not the issue.
- **fsync every 12 frames.** Flushing only hands the data to the operating system. fsync forces it
  onto the card. Doing it every 12 frames (60 s) means a power cut loses at most a minute of data.
- **Why the clock matters.** The Pi has no battery clock. Porometer readings are paired with device
  windows that lie within `validation.pair_max_minutes` of each other. If the clock were wrong by
  20 minutes and nobody noticed, every pair would be matched with the wrong window. So the logger
  either knows the time (NTP), or records the offset you typed, or refuses to start.
- **Rows are scheduled on the monotonic clock** (start + k × 5 s). This clock cannot jump when the
  system time is changed, and a slow read does not make later rows drift.
- **The clock check runs before anything is written**, so a refused start leaves no half-made
  session behind.
- **ROIs come from where things physically are, never from hot or cold pixels.** Picking "the
  coolest pixels" as the leaf would bias leaf temperature downwards, and that bias would make
  g_s look larger.
- **Flags that are not in the rows.** `clock_unsynced` and missing ROIs are recorded in the
  manifest, not in `qc_flags`. `processing/measurement_windows.py` leaves out every row that has any
  qc flag, so a session-wide flag in the rows would remove every row.

## Worked example
A clock with a typed time:
- The system says 15:00:00 and you type `2026-11-14 15:00:30` from the phone.
- So clock_offset_s = 15:00:30 − 15:00:00 = **+30 s**.
- A row logged at system time `2026-11-14T15:05:00.000-06:00` gets
  `timestamp_corrected_iso = 2026-11-14T15:05:30.000-06:00`. The analysis uses the corrected time
  whenever it is filled in.

File size: a 10-minute session at 5 s has 600 / 5 = 120 rows, so `thermal_frames.f32` =
120 × 768 × 4 B = **368,640 B** (360 kB).

ROI (simulation): the leaf block is rows 8–15 and columns 10–19, so 8 × 10 = 80 pixels. At an air
temperature of 24 °C with a leaf offset of −1 °C, the leaf mean is about 23.0 °C. The laptop test
checks this to within 0.1 °C.

## Methods paragraph (draft)
Sensor data were recorded with a custom Python logger (acquisition/combined_logger.py; Python 3.13)
on a Raspberry Pi 4. Every 5 s it read air temperature, relative humidity and pressure (BME280),
illuminance and raw light channels (TSL2591, with automatic gain step-down), and a 24 × 32 thermal
frame (MLX90640, 2 Hz refresh). Every raw thermal frame was stored as 32-bit floating point in one
binary file per session and written to storage at least once per minute. Leaf, reference-card and
wet-reference temperatures were computed from fixed pixel regions. The regions were chosen from
the physical position of each object, not from pixel temperature, and outlier pixels more than
three scaled median absolute deviations from the region median were trimmed. Values outside
plausible ranges and sensor errors were flagged, never deleted. Each session stored a manifest
with the software commit, a copy of all settings, a hash of the calibration file, package
versions, and the clock synchronization status. When network time was unavailable, the operator
entered the true time and the offset was applied to all timestamps.
[Software versions: from docs/versions/pi_<date>.md.]

## Limitations
- **Untested on real hardware.** Read timing, I2C errors and the clock prompt are untested on the
  Pi.
- **The typed time** is only as good as the phone and your typing speed, about ±2–5 s. That is
  small next to a 60 s window and `pair_max_minutes`.
- **The offset is fixed for the whole session.** If the Pi syncs to NTP partway through a session,
  the system time jumps, and the corrected time is then wrong by the offset. The monotonic_s column
  still shows the true spacing.
- **No RTC module yet**, and the typed time is not re-checked at the end of the session (deferred
  B14 parts).
- **ROIs (updated 2026-12-28, T7.4).** The provisional calibration.json format is now final: `roi`
  holds pure-pixel rectangles, and `roi_definition` records how they were made. The ROIs each session
  uses are chosen at session start and stored in session.json; see `docs/explainers/define_thermal_rois.md`.
  Without any ROI, the leaf, card and wet-reference columns are blank.
- **The simulated thermal frame has no wet-reference block**, so the wet-reference columns are
  blank in simulation.
- **Only range checks run while logging.** Spike checks need the neighbouring rows and run later in
  `processing/qc.py`.
- **The manifest has two extra fields not in Appendix B**: `session_flags` and `stop_reason`.
  `throttled_flags` is `{start, end}`. No analysis code reads `session_flags` yet.
