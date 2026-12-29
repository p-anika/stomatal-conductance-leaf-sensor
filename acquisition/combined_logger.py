"""Combined sensor logger (T7.2; spec B3, B7, B8, B9, B13, B14). Runs on the Pi, or on a laptop with --simulate.

Run from the repository root:
    python -m acquisition.combined_logger [--simulate] [--allow-unsynced-clock] [--max-samples N]
                                          [metadata flags such as --plant-id HK-03]
Any metadata field not given as a flag is asked for. Ctrl+C stops the session cleanly.

Order of steps (decision_log 2026-11-11, T7.2):
 1. collect the session metadata answers (acquisition.session_metadata), nothing written yet;
 2. clock check (resolve_clock): refuse a clearly wrong time; if NTP is not synchronized, ask for the
    true time from a phone and store clock_offset_s = typed time - system time [s];
 3. build the sensors (real, simulated or null; acquisition.sensors), so a missing sensor stops
    the run before any session folder exists;
 3b. per-session ROIs (T7.4, owner decision 2026-12-28): average acquisition.roi_define_n_frames
    frames, save a labeled PNG (data/processed/roi_preview/roi_frame_latest.png) with the default
    ROIs drawn, then confirm (Enter) or retype the leaf ROI, and the card ROI when card_id differs
    from the previous session (--roi-leaf / --roi-card skip the prompts). The wet reference comes
    from calibration.json. With --simulate nothing is asked;
 4. start_session: data/raw/<session_id>/session.json (with the ROIs used: roi, roi_typed,
    roi_source, roi_n_pure_px, roi_erode_px) and one row in session_metadata.csv; the averaged frame
    and an overlay go to roi_preview_frame.f32 and roi_overlay.png in the session folder;
 5. write run_manifest.json and an empty events.csv (header only);
 6. every acquisition.log_interval_sec: read all sensors, append the thermal frame to
    thermal_frames.f32, compute leaf / card / wet-reference ROI statistics, range-check, write one
    sensor_log.csv row (Appendix B column order) and flush; call camera.capture() every
    acquisition.photo_interval_sec;
 7. on Ctrl+C or --max-samples: fsync, then rewrite run_manifest.json with end_iso and n_samples.

thermal_frames.f32 (B13): frame after frame, each 768 float32 values, little-endian, row-major
24 rows x 32 columns, deg C (3,072 bytes per frame). Frame k starts at byte 3072 k; its number is
the row's thermal_frame_idx. Read back with numpy.fromfile(path, dtype="<f4").reshape(-1, 24, 32).
A failed frame is NOT written (thermal_frame_idx blank, flag mlx90640_read_error), so frame numbers
stay consecutive. Flushed and fsynced every acquisition.fsync_every_frames frames (12 = 60 s).

Corrected time: timestamp_corrected_iso = timestamp_iso + clock_offset_s, filled only when the
offset is known (0 when NTP-synchronized; typed time minus system time when typed).

Hardware isolation: this module imports no hardware library; acquisition.sensors imports them
inside the real sensor classes only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import math
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

from acquisition import session_metadata as sm
from acquisition.sensors import (OK, UNAVAILABLE, NullFs3000Sensor, SensorSet, SensorUnavailable,
                                 build_sensors as _build_sensors)
from processing.config import load_calibration, load_config
from processing.data_io import EVENTS_COLUMNS, SENSOR_LOG_COLUMNS
from processing.qc import SEP, qc_flag_table
from processing.roi_definition import (ROI_NAMES, RoiChoice, as_rect, calibration_rois, check_roi,
                                       choice_message, describe_rect, distance_mismatch, mean_frame,
                                       parse_roi_text, roi_columns, save_roi_png)
from processing.thermal_roi import MLX_COLS, MLX_ROWS, MLX_SHAPE

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CALIBRATION = REPO_ROOT / "calibration" / "calibration.json"
ROI_PREVIEW_RELPATH = Path("data") / "processed" / "roi_preview" / "roi_frame_latest.png"
FRAME_DTYPE = "<f4"                                   # float32 little-endian (B13)
PACKAGES = ("numpy", "scipy", "pandas", "pyyaml", "adafruit-circuitpython-bme280",
            "adafruit-circuitpython-tsl2591", "adafruit-circuitpython-mlx90640", "adafruit-blinka",
            "smbus2", "picamera2")
TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


class ClockRefused(RuntimeError):
    """The system clock is clearly wrong, or unsynchronized with no typed time (B14)."""


# ---------------------------------------------------------------- injectable outside world

def _run_cmd(cmd: list[str]) -> str | None:
    """stdout of a short system command, or None if it is missing or fails."""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


def ntp_synchronized(run_cmd: Callable[[list[str]], str | None] = _run_cmd) -> bool | None:
    """timedatectl show -p NTPSynchronized --value -> True / False; None when timedatectl is missing
    (a laptop on Windows) or answers something else."""
    out = run_cmd(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    return {"yes": True, "no": False}.get((out or "").strip().lower())


@dataclass
class Deps:
    """Everything the logger takes from the outside world; tests replace these with fakes."""
    now: Callable[[], datetime] = field(default=lambda: datetime.now().astimezone())
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    ntp: Callable[[], bool | None] = ntp_synchronized
    run_cmd: Callable[[list[str]], str | None] = _run_cmd
    build_sensors: Callable[..., SensorSet] = _build_sensors


# ---------------------------------------------------------------- clock (B14 minimum + owner rule)

@dataclass(frozen=True)
class ClockResult:
    """status: ntp_synced, manual_offset or unsynced. offset_s = true time - system time [s]
    (None when unknown). flags: session flags for run_manifest.json."""
    status: str
    offset_s: float | None
    flags: tuple[str, ...]


def last_session_start(csv_path: Path) -> datetime | None:
    """Latest timestamp_start in session_metadata.csv (None if the file or column is absent)."""
    if not Path(csv_path).is_file():
        return None
    df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    if "timestamp_start" not in df.columns:
        return None
    text = df["timestamp_start"].str.strip()
    times = pd.to_datetime(text[text != ""], utc=True, errors="coerce").dropna()
    return None if times.empty else times.max().to_pydatetime()


def clock_problems(t: datetime, cfg: dict[str, Any], last_start: datetime | None) -> list[str]:
    """Reasons time t is clearly wrong: before clock.min_valid_date, or before the last session."""
    problems = []
    min_date = cfg["clock"]["min_valid_date"]
    min_date = min_date if isinstance(min_date, date) else date.fromisoformat(str(min_date))
    if t.date() < min_date:
        problems.append(f"{t.isoformat(timespec='seconds')} is before clock.min_valid_date {min_date}")
    if last_start is not None and t < last_start:
        problems.append(f"{t.isoformat(timespec='seconds')} is before the last session start "
                        f"{last_start.isoformat(timespec='seconds')}")
    return problems


def parse_typed_time(text: str, tz: Any) -> datetime | None:
    """Operator-typed time -> aware datetime. 'YYYY-MM-DD HH:MM[:SS]' is read in the system time
    zone tz; an ISO 8601 time with its own UTC offset is also accepted. Blank -> None."""
    text = text.strip()
    if not text:
        return None
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz)
        except ValueError:
            pass
    try:
        t = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f"not a date and time: {text!r}; type it like 2026-11-11 14:05:30") from e
    return t if t.tzinfo is not None else t.replace(tzinfo=tz)


def resolve_clock(cfg: dict[str, Any], metadata_csv: Path, simulate: bool, allow_unsynced: bool,
                  deps: Deps, input_fn: Callable[[str], str]) -> ClockResult:
    """Clock check before anything is written (B14; owner rule decision_log 2026-11-11).
    1. System time before clock.min_valid_date or before the last session -> refuse
       (unless allow_unsynced; then flag clock_check_overridden).
    2. NTP synchronized -> ntp_synced, offset 0.
    3. Not synchronized and simulate -> unsynced, no prompt.
    4. Not synchronized -> ask for the true time; offset_s = typed - system [s]; the typed time
       must also pass check 1. Blank answer -> refuse unless allow_unsynced (then unsynced).
    Every non-synchronized result carries the session flag clock_unsynced."""
    last = last_session_start(metadata_csv)
    now = deps.now()
    flags: list[str] = []
    problems = clock_problems(now, cfg, last)
    if problems:
        if not allow_unsynced:
            raise ClockRefused("system clock looks wrong: " + "; ".join(problems) +
                               ". Fix the clock (connect to the internet, or set it with "
                               "sudo date -s), or rerun with --allow-unsynced-clock")
        logger.warning("clock check overridden: %s", "; ".join(problems))
        flags.append("clock_check_overridden")
    synced = deps.ntp()
    if synced:
        return ClockResult("ntp_synced", 0.0, tuple(flags))
    flags.append("clock_unsynced")
    if simulate:
        return ClockResult("unsynced", None, tuple(flags))
    while True:
        text = input_fn("The clock is NOT synchronized (no internet time). Type the current date and "
                        "time from your phone, as YYYY-MM-DD HH:MM:SS (Enter to skip): ")
        try:
            typed = parse_typed_time(text, now.tzinfo)
        except ValueError as e:
            print(f"  {e}. Try again.", file=sys.stderr)       # interactive feedback
            continue
        break
    if typed is None:
        if not allow_unsynced:
            raise ClockRefused("clock not synchronized and no time typed; type the time from a phone, "
                               "or rerun with --allow-unsynced-clock (timestamps may then be wrong)")
        return ClockResult("unsynced", None, tuple(flags))
    offset = (typed - deps.now()).total_seconds()
    bad = clock_problems(typed, cfg, last)
    if bad and not allow_unsynced:
        raise ClockRefused("the typed time looks wrong: " + "; ".join(bad))
    logger.info("clock offset %.1f s (typed time minus system time)", offset)
    return ClockResult("manual_offset", offset, tuple(flags))


# ---------------------------------------------------------------- ROIs (T7.4; per session, owner decision 2026-12-28)

def roi_rects(cal: Mapping[str, Any], cfg: dict[str, Any], simulate: bool
              ) -> tuple[dict[str, tuple[int, int, int, int] | None], str]:
    """Calibration-time ROI rectangles [r0, r1, c0, c1) (pure pixels, rows and columns of the 24 x 32
    frame) for leaf, card, wet_ref from calibration.json "roi" (written by
    calibration/define_thermal_rois.py). Source: "calibration" if any ROI is there; else with
    simulate the sensors.simulated leaf and card blocks ("simulated_blocks"); else "none".
    These are only the defaults: the ROIs a session uses come from choose_session_rois."""
    pure, _ = calibration_rois(cal)
    if any(v is not None for v in pure.values()):
        return pure, "calibration"
    out: dict[str, tuple[int, int, int, int] | None] = {n: None for n in ROI_NAMES}
    if simulate:
        sim = cfg["sensors"]["simulated"]
        out["leaf"], out["card"] = tuple(sim["leaf_block"]), tuple(sim["card_block"])
        return out, "simulated_blocks"
    return out, "none"


def previous_session(raw_dir: Path) -> dict[str, Any] | None:
    """session.json of the latest session (largest timestamp_start) under raw_dir, or None.
    Unreadable files are skipped with a warning."""
    best: tuple[datetime, dict[str, Any]] | None = None
    for path in Path(raw_dir).glob("*/session.json"):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            t = datetime.fromisoformat(str(meta["timestamp_start"]))
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("skipping %s when looking for the previous session: %s", path, e)
            continue
        if t.tzinfo is None:
            continue
        if best is None or t > best[0]:
            best = (t, meta)
    return None if best is None else best[1]


def default_rois(cfg: dict[str, Any], cal: Mapping[str, Any], previous: Mapping[str, Any] | None,
                 wet_present: bool, simulate: bool) -> dict[str, RoiChoice]:
    """ROI shown before any prompt. leaf, card: previous session's ROI (not in simulate), else
    calibration.json, else (simulate) the simulated blocks, else none. wet_ref: calibration.json
    (fixed wet reference), or none when wet_reference_present is false."""
    cal_pure, cal_typed = calibration_rois(cal)
    prev = previous.get("roi") if previous else None
    prev = prev if isinstance(prev, Mapping) and not simulate else {}
    prev_typed = (previous or {}).get("roi_typed") or {}
    sim = cfg["sensors"]["simulated"]
    out: dict[str, RoiChoice] = {}
    for n in ("leaf", "card"):
        p = as_rect(prev.get(n), f"previous session.json roi.{n}") if n in prev else None
        if p is not None:
            out[n] = check_roi(n, as_rect(prev_typed.get(n), f"previous session roi_typed.{n}"), cfg,
                               "previous_session", pure=p)
        elif cal_pure[n] is not None:
            out[n] = check_roi(n, cal_typed[n], cfg, "calibration", pure=cal_pure[n])
        elif simulate:
            out[n] = check_roi(n, None, cfg, "simulated_blocks", pure=tuple(sim[f"{n}_block"]))
        else:
            out[n] = check_roi(n, None, cfg, "none")
    if not wet_present:
        out["wet_ref"] = check_roi("wet_ref", None, cfg, "no_wet_reference")
    elif cal_pure["wet_ref"] is not None:
        out["wet_ref"] = check_roi("wet_ref", cal_typed["wet_ref"], cfg, "calibration", pure=cal_pure["wet_ref"])
    else:
        out["wet_ref"] = check_roi("wet_ref", None, cfg, "none")
    return out


def _ask_roi(name: str, default: RoiChoice, cfg: dict[str, Any], input_fn: Callable[[str], str]) -> RoiChoice:
    """Quick prompt: Enter keeps the shown ROI; a typed range replaces it; too small -> asked again."""
    label = {"leaf": "Leaf", "card": "Card", "wet_ref": "Wet reference"}[name]
    shown = (f"{describe_rect(default.typed or default.pure)} from {default.source}"
             if default.pure is not None else "none")
    while True:
        text = input_fn(f"{label} ROI [{shown}]  Enter = keep, or type rows,cols like 8-14,10-20, or none: ")
        if not text.strip():
            choice = default
        else:
            try:
                choice = check_roi(name, parse_roi_text(text), cfg, "typed")
            except ValueError as e:
                print(f"  {e}. Try again.")                    # interactive feedback
                continue
        if choice.status == "too_small":
            print(f"  {choice_message(choice, cfg)}. Try again.")
            continue
        print(f"  {choice_message(choice, cfg)}")
        return choice


def choose_session_rois(cfg: dict[str, Any], defaults: Mapping[str, RoiChoice],
                        flags: Mapping[str, str | None], previous: Mapping[str, Any] | None,
                        card_id: str | None, simulate: bool, input_fn: Callable[[str], str]
                        ) -> dict[str, RoiChoice]:
    """The ROIs this session uses (owner decision 2026-12-28: leaf and card change between sessions).
    leaf: --roi-leaf, else (not simulate) ask with the default shown, else the default.
    card: --roi-card; else in simulate the default; else if the previous session used the same card_id
    its card ROI is kept without asking; else ask. wet_ref: the default (calibration.json), never asked.
    A flag ROI that is too small raises ValueError. Every ROI is printed with its pure-pixel count."""
    out: dict[str, RoiChoice] = {}
    for n in ("leaf", "card"):
        if flags.get(n) is not None:
            c = check_roi(n, parse_roi_text(flags[n]), cfg, "flag")
            if c.status == "too_small":
                raise ValueError(f"--roi-{n}: {choice_message(c, cfg)}")
            print(choice_message(c, cfg))
        elif simulate:
            c = defaults[n]
        elif (n == "card" and previous is not None and defaults[n].source == "previous_session"
              and (previous.get("card_id") or None) == (card_id or None)):
            c = RoiChoice(**{**defaults[n].__dict__, "source": "previous_session_same_card"})
            print(choice_message(c, cfg) + "  (same card_id as the previous session: kept)")
        else:
            c = _ask_roi(n, defaults[n], cfg, input_fn)
        out[n] = c
    out["wet_ref"] = defaults["wet_ref"]
    if not simulate:
        print(choice_message(out["wet_ref"], cfg))
    return out


def capture_preview(sensor: Any, n_frames: int) -> np.ndarray | None:
    """Mean of up to n_frames good MLX90640 frames [deg C] for the ROI picture; None if none was good.
    These frames are not part of thermal_frames.f32 (logging has not started)."""
    good = []
    for _ in range(int(n_frames)):
        r = sensor.read()
        if r.status == OK and r.frame_c is not None:
            good.append(np.asarray(r.frame_c, dtype=float))
    return mean_frame(np.stack(good)) if good else None


def _save_png(frame: np.ndarray, path: Path, cfg: dict[str, Any], choices: Mapping[str, RoiChoice],
              title: str) -> Path | None:
    try:
        # No per-pixel temperatures: they take seconds to draw, and this runs at every session start.
        return save_roi_png(frame, path, cfg, choices=choices, title=title, annotate=False)
    except ImportError as e:
        logger.warning("ROI picture not saved (%s); on the Pi: sudo apt install python3-matplotlib", e)
        return None


# ---------------------------------------------------------------- thermal frame file (B13)

class ThermalWriter:
    """Appends 24 x 32 frames to one file as little-endian float32 (3,072 bytes per frame).
    fsync every fsync_every frames and on close, so a power cut loses at most that many frames."""

    def __init__(self, path: Path, fsync_every: int, fsync_fn: Callable[[int], None] = os.fsync):
        if fsync_every < 1:
            raise ValueError(f"acquisition.fsync_every_frames must be 1 or more, got {fsync_every}")
        self.path = Path(path)
        self.f = open(self.path, "ab")
        self.n = self.path.stat().st_size // (MLX_ROWS * MLX_COLS * 4)
        self.every = fsync_every
        self.fsync_fn = fsync_fn
        self._since_sync = 0

    def append(self, frame_c: np.ndarray) -> int:
        """Write one frame [deg C]; return its index (0 for the first frame of the session)."""
        arr = np.asarray(frame_c, dtype=float)
        if arr.shape != MLX_SHAPE:
            raise ValueError(f"a thermal frame must be 24 x 32, got {arr.shape}")
        self.f.write(arr.astype(FRAME_DTYPE).tobytes(order="C"))
        idx = self.n
        self.n += 1
        self._since_sync += 1
        if self._since_sync >= self.every:
            self.sync()
        return idx

    def sync(self) -> None:
        self.f.flush()
        self.fsync_fn(self.f.fileno())
        self._since_sync = 0

    def close(self) -> None:
        if not self.f.closed:
            self.sync()
            self.f.close()


# ---------------------------------------------------------------- manifest (B9)

def calibration_sha256(path: Path) -> str:
    """SHA-256 of calibration.json, or "" if there is no file."""
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def package_versions() -> dict[str, str | None]:
    """Installed versions (None = not installed), plus Python and the platform."""
    out: dict[str, str | None] = {"python": platform.python_version(), "platform": platform.platform()}
    for name in PACKAGES:
        try:
            out[name] = importlib_metadata.version(name)
        except importlib_metadata.PackageNotFoundError:
            out[name] = None
    return out


def build_manifest(session_id: str, start: datetime, clock: ClockResult, cfg: dict[str, Any],
                   calibration_path: Path, sensor_settings: dict[str, Any],
                   run_cmd: Callable[[list[str]], str | None]) -> dict[str, Any]:
    """run_manifest.json at session start (Appendix B fields, then extras session_flags and
    stop_reason). end_iso and n_samples are filled when the session stops."""
    return {
        "session_id": session_id,
        "start_iso": start.isoformat(timespec="milliseconds"),
        "end_iso": None,
        "clock_status": clock.status,
        "clock_offset_s": clock.offset_s,
        "n_samples": 0,
        "git_commit": run_cmd(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]) or "unknown",
        "config_snapshot": cfg,
        "calibration_sha256": calibration_sha256(calibration_path),
        "package_versions": package_versions(),
        "sensor_settings": sensor_settings,
        "throttled_flags": {"start": run_cmd(["vcgencmd", "get_throttled"]), "end": None},
        "session_flags": list(clock.flags),
        "stop_reason": None,
    }


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write to a temporary file, fsync, then replace, so a power cut never leaves half a file."""
    tmp = Path(path).with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- one row

def _num(v: Any) -> str:
    """Number -> text for the CSV ("" for missing or not finite)."""
    if v is None:
        return ""
    v = float(v)
    return format(v, ".10g") if math.isfinite(v) else ""


def _status_flags(bme: Any, tsl: Any, thermal: Any, wind: Any) -> list[str]:
    """Sensor status -> row flags. TSL overflow uses the fixed reason code sensor_overflow;
    other failures become <sensor>_<status>. Null sensors (unavailable) are not flagged."""
    out = []
    for name, r in (("bme280", bme), ("tsl2591", tsl), ("mlx90640", thermal), ("fs3000", wind)):
        if r.status in (OK, UNAVAILABLE):
            continue
        out.append("sensor_overflow" if r.status == "overflow" else f"{name}_{r.status}")
    return out


def make_row(cfg: dict[str, Any], session_id: str, now: datetime, offset_s: float | None,
             monotonic_s: float, bme: Any, tsl: Any, thermal: Any, frame_idx: int | None, wind: Any,
             sensors: SensorSet, rois: Mapping[str, tuple[int, int, int, int] | None],
             image_file: str) -> dict[str, str]:
    """One sensor_log.csv row as text, in Appendix B column order. Temperatures deg C, humidity %,
    pressure hPa, light lux (raw), wind m/s. ROI statistics from processing.thermal_roi.roi_stats
    (one MAD-trim pass, via processing.roi_definition.roi_columns); an invalid or missing ROI leaves
    its temperature columns blank."""
    frame = thermal.frame_c if thermal.status == OK and thermal.frame_c is not None else None
    roi_cols = roi_columns(frame, rois, cfg)        # same function as the recompute tool (T7.4)

    wind_on = not isinstance(sensors.fs3000, NullFs3000Sensor)
    wind_source = ("simulated" if type(sensors.fs3000).__name__.startswith("Simulated") else "sensor") if wind_on else ""
    nums: dict[str, Any] = {
        "monotonic_s": monotonic_s, "air_temp_c": bme.air_temp_c, "humidity_pct": bme.humidity_pct,
        "pressure_hpa": bme.pressure_hpa, "lux": tsl.lux, "tsl_visible": tsl.visible,
        "tsl_infrared": tsl.infrared, "tsl_full_spectrum": tsl.full_spectrum,
        "tsl_integration_ms": tsl.integration_ms,
        "wind_ms": wind.wind_ms if wind_on else None, "wind_raw": wind.wind_raw if wind_on else None,
        "wind_attempts": getattr(wind, "attempts", None) if wind_on else None,
        "thermal_frame_idx": frame_idx,
        "thermal_attempts": getattr(thermal, "attempts", 0) or None,     # 0 = Null sensor -> blank
        "thermal_min_c": float(np.nanmin(frame)) if frame is not None else None,
        "thermal_max_c": float(np.nanmax(frame)) if frame is not None else None,
        "thermal_mean_c": float(np.nanmean(frame)) if frame is not None else None,
        **roi_cols,
    }
    flags = _status_flags(bme, tsl, thermal, wind)
    one = pd.DataFrame([{k: (np.nan if v is None else float(v)) for k, v in nums.items()}])
    flags += qc_flag_table(one, cfg)[0]         # range and overflow checks; spikes need neighbours (processing.qc)
    corrected = (now + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds") if offset_s is not None else ""
    row = {
        "session_id": session_id,
        "timestamp_iso": now.isoformat(timespec="milliseconds"),
        "timestamp_corrected_iso": corrected,
        "tsl_gain": tsl.gain or "",
        "wind_status": wind.status if wind_on else "",
        "wind_source": wind_source,
        "image_file": image_file or "",
        "qc_flags": SEP.join(dict.fromkeys(flags)),
    }
    row.update({k: (str(int(v)) if k in ("thermal_frame_idx", "leaf_n_px", "card_n_px", "wet_ref_n_px",
                                          "wind_attempts", "thermal_attempts")
                    and v is not None else _num(v)) for k, v in nums.items()})
    return {c: row[c] for c in SENSOR_LOG_COLUMNS}


# ---------------------------------------------------------------- loop

@dataclass(frozen=True)
class RunResult:
    n_samples: int
    stop_reason: str            # max_samples or ctrl_c
    end: datetime


def run_logger(session_dir: Path, session_id: str, sensors: SensorSet, cfg: dict[str, Any],
               rois: Mapping[str, tuple[int, int, int, int] | None], clock: ClockResult, deps: Deps,
               max_samples: int | None = None) -> RunResult:
    """Sample every acquisition.log_interval_sec [s] until Ctrl+C or max_samples rows.
    Rows are scheduled on the monotonic clock (start + k x interval), so a slow read does not
    make the interval drift. Files are flushed and fsynced in the finally block."""
    acq = cfg["acquisition"]
    interval = float(acq["log_interval_sec"])
    photo_every = float(acq["photo_interval_sec"])
    every = int(acq["fsync_every_frames"])
    session_dir = Path(session_dir)
    frames = ThermalWriter(session_dir / "thermal_frames.f32", every)
    log_path = session_dir / "sensor_log.csv"
    new_log = not log_path.exists() or log_path.stat().st_size == 0
    f = open(log_path, "a", newline="", encoding="utf-8")
    writer = csv.DictWriter(f, fieldnames=list(SENSOR_LOG_COLUMNS))
    if new_log:
        writer.writeheader()
        f.flush()
    n, stop_reason = 0, "ctrl_c"
    t0 = deps.monotonic()
    last_photo: float | None = None
    try:
        while max_samples is None or n < max_samples:
            mono = deps.monotonic()
            now = deps.now()
            bme, tsl, thermal, wind = (sensors.bme280.read(), sensors.tsl2591.read(),
                                       sensors.mlx90640.read(), sensors.fs3000.read())
            idx = frames.append(thermal.frame_c) if thermal.status == OK and thermal.frame_c is not None else None
            image = ""
            if last_photo is None or mono - last_photo >= photo_every:
                last_photo = mono
                try:
                    image = sensors.camera.capture(session_dir, now.isoformat(timespec="seconds")) or ""
                except (OSError, RuntimeError, ValueError) as e:      # a camera fault never stops logging
                    logger.error("camera capture failed: %s", e)
            row = make_row(cfg, session_id, now, clock.offset_s, mono, bme, tsl, thermal, idx, wind,
                           sensors, rois, image)
            writer.writerow(row)
            f.flush()
            n += 1
            if n % every == 0:
                os.fsync(f.fileno())
            if row["qc_flags"]:
                logger.warning("row %d flags: %s", n, row["qc_flags"])
            if getattr(wind, "attempts", 1) > 1:       # also in sensor_log.csv (wind_attempts, flag fs3000_retried)
                logger.warning("row %d FS3000 needed %d attempts (status %s)", n, wind.attempts, wind.status)
            short = {k: (f"{float(row[k]):.2f}" if row[k] else "-")
                     for k in ("air_temp_c", "lux", "leaf_temp_c", "card_temp_c")}
            logger.info("row %d  frame %s  air %s C  lux %s  leaf %s C  card %s C", n,
                        row["thermal_frame_idx"] or "-", short["air_temp_c"], short["lux"],
                        short["leaf_temp_c"], short["card_temp_c"])
            if max_samples is not None and n >= max_samples:
                stop_reason = "max_samples"
                break
            deps.sleep(max(0.0, t0 + n * interval - deps.monotonic()))
    except KeyboardInterrupt:
        stop_reason = "ctrl_c"
        logger.info("Ctrl+C: stopping")
    finally:
        f.flush()
        os.fsync(f.fileno())
        f.close()
        frames.close()
    return RunResult(n, stop_reason, deps.now())


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    p = sm.build_parser()
    p.prog = "python -m acquisition.combined_logger"
    p.description = ("Start a measurement session and log all sensors until Ctrl+C. Give any "
                     "metadata field as a flag; you will be asked for the rest.")
    p.add_argument("--simulate", action="store_true",
                   help="simulated sensors (laptop); no clock prompt; output marked synthetic")
    p.add_argument("--allow-unsynced-clock", action="store_true",
                   help="start even if the clock looks wrong or no true time is typed")
    p.add_argument("--max-samples", type=int, default=None,
                   help="stop after this many rows (default: run until Ctrl+C)")
    p.add_argument("--calibration", default=str(DEFAULT_CALIBRATION), help="path to calibration.json")
    p.add_argument("--seed", type=int, default=0, help="random seed for --simulate")
    p.add_argument("--roi-leaf", default=None, metavar="ROWS,COLS",
                   help="leaf ROI for this session, inclusive rows,cols like 8-14,10-20 (or none); skips the prompt")
    p.add_argument("--roi-card", default=None, metavar="ROWS,COLS",
                   help="card ROI for this session, like --roi-leaf; skips the prompt")
    return p


def _sensor_settings(cfg: dict[str, Any], sensors: SensorSet, simulate: bool,
                     choices: Mapping[str, RoiChoice]) -> dict[str, Any]:
    acq, s = cfg["acquisition"], cfg["sensors"]
    return {
        "simulate": simulate, "synthetic": simulate,
        "classes": {n: type(getattr(sensors, n)).__name__
                    for n in ("bme280", "tsl2591", "mlx90640", "fs3000", "camera")},
        "log_interval_sec": acq["log_interval_sec"], "thermal_refresh_hz": acq["thermal_refresh_hz"],
        "photo_interval_sec": acq["photo_interval_sec"], "fsync_every_frames": acq["fsync_every_frames"],
        "thermal_frame_format": "float32 little-endian, 768 values per frame, row-major 24 x 32, deg C",
        "tsl2591": s["tsl2591"], "mlx90640_max_retries": s["mlx90640_max_retries"],
        "fs3000": s["fs3000"], "arducam": s["arducam"],
        **_roi_record(cfg, choices),
        "min_roi_pixels": acq["min_roi_pixels"], "roi_mad_k": acq["roi_mad_k"],
    }


def _roi_record(cfg: dict[str, Any], choices: Mapping[str, RoiChoice]) -> dict[str, Any]:
    """The ROIs a session used, for session.json and run_manifest.json sensor_settings.
    roi = pure rectangles [r0, r1, c0, c1) that were averaged; roi_typed = the rectangles typed."""
    return {"roi": {n: (list(c.pure) if c.pure else None) for n, c in choices.items()},
            "roi_typed": {n: (list(c.typed) if c.typed else None) for n, c in choices.items()},
            "roi_source": {n: c.source for n, c in choices.items()},
            "roi_n_pure_px": {n: c.n_pure for n, c in choices.items()},
            "roi_erode_px": int(cfg["acquisition"]["roi_erode_px"])}


def main(argv: list[str] | None = None, input_fn: Callable[[str], str] = input,
         deps: Deps | None = None) -> int:
    """Command-line entry point. Exit code 0 = session logged, 1 = sensors missing,
    2 = refused (bad flag, clock or metadata)."""
    deps = deps or Deps()
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    root = Path(args.root)

    given = {n: getattr(args, n) for n in sm.OPERATOR_FIELDS if getattr(args, n) is not None}
    for name, value in given.items():
        try:
            sm.parse_field(name, value, cfg)
        except ValueError as e:
            parser.error(str(e))
    answers = sm.collect_answers(given, cfg, input_fn)                       # step 1: nothing written

    allow = bool(args.allow_unsynced_clock or cfg["clock"]["allow_unsynced"])
    try:                                                                     # step 2
        clock = resolve_clock(cfg, root / sm.METADATA_RELPATH, args.simulate, allow, deps, input_fn)
    except ClockRefused as e:
        logger.error("not started: %s", e)
        return 2

    for n in ("leaf", "card"):
        text = getattr(args, f"roi_{n}")
        if text is not None:
            try:
                parse_roi_text(text)
            except ValueError as e:
                parser.error(f"--roi-{n}: {e}")
    cal = load_calibration(args.calibration)
    try:
        calibration_rois(cal)                                                # malformed ROI: stop now
        sensors = deps.build_sensors(                                       # step 3
            cfg, simulate=args.simulate,
            light_source=sm.parse_field("light_source", answers["light_source"], cfg),
            fan_state=sm.parse_field("fan_state", answers["fan_state"], cfg), seed=args.seed)
    except ValueError as e:
        logger.error("not started: %s", e)
        return 2
    except SensorUnavailable as e:
        logger.error("not started: %s", e)
        return 1

    # step 3b (T7.4): per-session ROIs, chosen on a labeled picture of the current frame
    distance = sm.parse_field("working_distance_mm", answers["working_distance_mm"], cfg)
    mismatch = distance_mismatch(cal, distance, cfg)
    if mismatch:
        logger.warning(mismatch)
    previous = previous_session(root / sm.METADATA_RELPATH.parent)
    wet_present = bool(sm.parse_field("wet_reference_present", answers["wet_reference_present"], cfg))
    card_id = sm.parse_field("card_id", answers.get("card_id", ""), cfg) or None
    try:
        defaults = default_rois(cfg, cal, previous, wet_present, args.simulate)
        preview = None
        if not args.simulate:
            preview = capture_preview(sensors.mlx90640, cfg["acquisition"]["roi_define_n_frames"])
            if preview is None:
                logger.warning("no good thermal frame for the ROI picture; ROIs can still be typed")
            else:
                png = _save_png(preview, root / ROI_PREVIEW_RELPATH, cfg, defaults,
                                "Current frame with the default ROIs (dashed = typed, solid = pure pixels)")
                if png is not None:
                    print(f"ROI picture: {png.resolve()}\n  view it on the laptop: scp <user>@<pi>:\"{png.resolve()}\" .")
        choices = choose_session_rois(cfg, defaults, {"leaf": args.roi_leaf, "card": args.roi_card},
                                      previous, card_id, args.simulate, input_fn)
    except ValueError as e:
        logger.error("not started: %s", e)
        return 2
    rois = {n: c.pure for n, c in choices.items()}
    if rois["leaf"] is None:
        logger.warning("no leaf ROI: leaf columns will be blank (define one with --roi-leaf or "
                       "python -m calibration.define_thermal_rois)")

    start = deps.now()
    try:                                                                     # step 4
        session = sm.start_session(answers, cfg, root=root, now=start, extra=_roi_record(cfg, choices))
    except (ValueError, sm.MetadataFileError) as e:
        logger.error("not started: %s", e)
        return 2
    session_dir = root / sm.METADATA_RELPATH.parent / session.session_id
    handler = logging.FileHandler(session_dir / "logger.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root_logger = logging.getLogger()
    old_level = root_logger.level
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)                 # INFO rows reach logger.log even without basicConfig
    if preview is not None:                       # record of what the ROIs were chosen on (new raw files)
        preview.astype(FRAME_DTYPE).tofile(session_dir / "roi_preview_frame.f32")
        _save_png(preview, session_dir / "roi_overlay.png", cfg, choices, f"{session.session_id}: ROIs used")
    try:
        manifest_path = session_dir / "run_manifest.json"                   # step 5
        manifest = build_manifest(session.session_id, start, clock, cfg, Path(args.calibration),
                                  _sensor_settings(cfg, sensors, args.simulate, choices),
                                  deps.run_cmd)
        write_json_atomic(manifest_path, manifest)
        events = session_dir / "events.csv"
        if not events.exists():
            with open(events, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(EVENTS_COLUMNS)
        logger.info("session %s: logging every %s s; Ctrl+C to stop", session.session_id,
                    cfg["acquisition"]["log_interval_sec"])

        result = run_logger(session_dir, session.session_id, sensors, cfg, rois, clock, deps,
                            max_samples=args.max_samples)              # step 6

        manifest.update(end_iso=result.end.isoformat(timespec="milliseconds"), n_samples=result.n_samples,
                        stop_reason=result.stop_reason)                 # step 7
        manifest["throttled_flags"]["end"] = deps.run_cmd(["vcgencmd", "get_throttled"])
        write_json_atomic(manifest_path, manifest)
        logger.info("session %s stopped (%s): %d rows in %s", session.session_id, result.stop_reason,
                    result.n_samples, session_dir)
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(old_level)
        handler.close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
