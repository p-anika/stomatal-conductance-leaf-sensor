# Combined logger (T7.2): hardware guide for the first real run

Code: `acquisition/combined_logger.py`. It works with `--simulate` on the laptop (tested). **Every
step below is untested on the Pi** until you paste the output back.

Do `docs/pi_first_run_checklist.md` first. The logger needs the BME280, TSL2591 and MLX90640 to
pass their hardware tests.

## Parts needed
- Raspberry Pi with the repository pulled (`git pull`) and `.venv` installed from `requirements-pi.txt`.
- BME280, TSL2591 and MLX90640 on I2C bus 1, wired as in `docs/hardware/sensors.md`.
- FS3000 and Arducam are **not** needed. They stay `enabled: false` in `config.yaml`, so their
  columns are blank.
- A phone showing the time to the second, in case the Pi has no internet time.
- Something warm (your hand) and something cool (a glass of cold water) to wave in front of the
  thermal camera.

## Setup and wiring (with pin names)
The wiring is the same as for the sensors: pin 1 3.3 V, pin 3 SDA (GPIO2), pin 5 SCL (GPIO3) and pin 6 GND.

**Regions of interest (ROIs).** Updated 2026-12-28 (T7.4): see `docs/hardware/define_thermal_rois.md`.
The wet-reference ROI and the default leaf and card ROIs are in `calibration/calibration.json`, written
by `python -m calibration.define_thermal_rois`. At every session start the logger saves a labeled
picture (`data/processed/roi_preview/roi_frame_latest.png`) and asks you to confirm (Enter) or retype
the leaf ROI, and the card ROI when `card_id` changed. `--roi-leaf 8-15,10-19` / `--roi-card ...`
skip the questions. The ROIs used are saved in the session's `session.json` and `run_manifest.json`.
Stored rectangles are `[first row, last row + 1, first column, last column + 1]` of the *pure* pixels;
what you type is inclusive (`8-15` = rows 8 to 15).

**Rule: choose ROIs from where the leaf and card physically are (image geometry), never from
which pixels look hot or cold.** Choosing by temperature would bias the result towards what you
expect to see. If there is no `roi` in calibration.json, the run still works, but the leaf, card and
wet-reference columns are blank. That is fine for this first run.

## Commands to run on the Pi
1. Check the clock and power first:
   ```
   cd ~/stomatal-conductance-leaf-sensor
   timedatectl show -p NTPSynchronized
   vcgencmd get_throttled
   date
   ```
2. A 2-minute test session (24 rows). Answer the questions it asks, or pass them as flags.
   Use the plant ID `TEST`, so this session is easy to recognise and leave out of the analysis.
   ```
   .venv/bin/python -m acquisition.combined_logger --max-samples 24 --plant-id TEST --notes "logger first run"
   ```
   While it runs, hold your hand in front of the thermal camera for about 10 s, then take it away.
3. Check the files (replace `<session>` with the folder name it printed):
   ```
   ls -la data/raw/<session>/
   head -3 data/raw/<session>/sensor_log.csv
   cat data/raw/<session>/run_manifest.json | head -30
   .venv/bin/python -c "import numpy as np; f=np.fromfile('data/raw/<session>/thermal_frames.f32','<f4').reshape(-1,24,32); print(f.shape, f.min(), f.max())"
   .venv/bin/python -c "from processing.data_io import load_session; s=load_session('<session>'); print(len(s.sensor), s.manifest['clock_status'], s.manifest['n_samples'])"
   ```
4. The done-when test, a 10-minute session that you stop with **Ctrl+C**:
   ```
   .venv/bin/python -m acquisition.combined_logger --plant-id TEST --notes "logger 10 min"
   ```
   Wait at least 10 minutes (about 120 rows), then press Ctrl+C once. Run step 3 again on the new
   folder.

## What a good result looks like
- At the start, if the Pi has no internet time, it asks: `The clock is NOT synchronized ... Type the
  current date and time from your phone`. Type it like `2026-11-14 15:04:30` and press Enter.
- One `INFO row N  frame N  air ... lux ... leaf ... card ...` line every 5 s. Frame numbers count
  0, 1, 2, … with no gaps.
- In `data/raw/<session>/` you see these files:

  | File | What it is | Size after 120 rows |
  | --- | --- | --- |
  | `session.json` | the answers you typed | about 1 kB |
  | `sensor_log.csv` | one row every 5 s, 32 columns (Appendix B) | about 30 kB |
  | `thermal_frames.f32` | every thermal frame, 3,072 bytes each | exactly 120 × 3072 = 368,640 bytes |
  | `run_manifest.json` | start and end time, clock status, git commit, config, versions | a few tens of kB |
  | `events.csv` | header only (`timestamp_iso,label,note`); mark_event (T7.3) will add to it | 25 bytes |
  | `logger.log` | the same messages as the screen | small |

  `images/` does not appear, because the camera is still disabled.
- Also, `data/raw/session_metadata.csv` gains one row.
- `air_temp_c` reads about 18–28, `humidity_pct` 20–80, `pressure_hpa` 950–1050, and `lux` is above 0 with the
  lamp on. `thermal_max_c` rises by several °C while your hand is in front of the camera.
- The manifest shows `n_samples` equal to the row count, `end_iso` filled in, `stop_reason`
  `ctrl_c` (or `max_samples`), and `clock_status` `ntp_synced` or `manual_offset`. With
  `manual_offset`, `timestamp_corrected_iso` is filled in every row.
  `throttled_flags` should read `throttled=0x0` at start and at end.
- `load_session` prints the row count without an error.

## What failure looks like, and the first thing to check
| What you see | Meaning | First thing to check |
| --- | --- | --- |
| `not started: system clock looks wrong: ... before clock.min_valid_date` | The Pi's clock is far in the past | Connect to Wi-Fi and wait a minute, or set it: `sudo date -s "2026-11-14 15:04:30"`. Use `--allow-unsynced-clock` only if you must |
| `not started: ... before the last session start` | The clock went backwards since the last session | Same as above. Check that `date` shows the right day |
| `not started: clock not synchronized and no time typed` | You pressed Enter at the time question | Run again and type the time from your phone |
| `not started: BME280: hardware library or sensor not available` (or TSL2591 / MLX90640) | A sensor is missing or its library is not installed | `i2cdetect -y 1`, then step 2 of the Pi checklist |
| `not started: calibration.json roi.leaf ...` | An ROI you typed is malformed | Four whole numbers, rows 0–24, columns 0–32, first < last |
| Rows with `qc_flags` `mlx90640_read_error` and a blank `thermal_frame_idx` | Thermal frames failing even after 5 retries | Long cable or bus speed (`pi_setup.md`, lower `i2c_arm_baudrate`); check `vcgencmd get_throttled` |
| `qc_flags` `sensor_overflow` | Light too bright even at low gain | Move the lamp back; note it |
| `qc_flags` `bme280_read_error` / `tsl2591_read_error` | I2C read failed for that row | Loose wire; the row is kept and flagged |
| Rows arrive more slowly than every 5 s | Reads take longer than the interval | Paste `logger.log`. The MLX90640 at 2 Hz should take under 1 s |
| `throttled_flags` not `0x0` (for example `0x50005`) | Undervoltage: the power supply is too weak | Use the official power supply, not a power bank |
| The Pi froze, or `end_iso` is `null` in the manifest | Power cut or crash before the clean stop | The rows and frames up to the last fsync (every 12 rows) are safe. Paste `logger.log` |
| `load_session` raises `SchemaError` | A file does not match Appendix B | Paste the full message |

## What to paste back to Claude Code (last 20 lines of output)
1. The output of the step 1 commands (`timedatectl`, `vcgencmd`, `date`).
2. The last 20 lines the logger printed, from both runs.
3. Everything step 3 printed, for the 10-minute session.
4. If anything failed: the full error message and `tail -40 data/raw/<session>/logger.log`.
