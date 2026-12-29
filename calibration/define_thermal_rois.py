"""Define the calibration-time thermal ROIs, check them, and recompute logged sessions (T7.4). [PI for --live]

Run from the repository root (see docs/hardware/define_thermal_rois.md for the full procedure):

  Define ROIs (writes calibration/calibration.json "roi" and "roi_definition"):
    python -m calibration.define_thermal_rois --live                      # Pi: average live frames
    python -m calibration.define_thermal_rois --session <session_id>      # laptop or Pi: a logged session
        [--frames 10:20] [--png-only] [--roi-leaf 8-14,10-20] [--roi-card ...] [--roi-wet ...]
        [--working-distance-mm 150]
  Check placement (warm-object test; nothing written to calibration.json):
    python -m calibration.define_thermal_rois --live --overlay
  Recompute leaf / card / wet temperatures of a logged session from its thermal_frames.f32:
    python -m calibration.define_thermal_rois --recompute <session_id> [--roi-leaf ...]

The PNG path is the main path (the Pi runs headless): a labeled picture of the averaged frame is
saved, you read row and column ranges off it (inclusive, rows then columns: 8-14,10-20) and type
them. Each ROI is shrunk by acquisition.roi_erode_px edge rings to its pure pixels; fewer than
acquisition.min_roi_pixels is refused, fewer than roi_small_warn_factor x that is warned.

Raw session files are only read. Outputs: calibration.json, PNGs in calibration/roi_images/, and
for --recompute data/processed/<session_id>/roi_temps_recomputed[_synthetic].csv and .json.

Hardware isolation: only --live touches the MLX90640, through acquisition.sensors.Mlx90640Sensor,
which imports the Adafruit library inside the class. Everything else runs on a laptop.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from processing.config import load_calibration, load_config
from processing.roi_definition import (ROI_LABELS, ROI_NAMES, RoiChoice, calibration_rois, check_roi,
                                       choice_message, describe_rect, frame_slice, mean_frame,
                                       merged_calibration, parse_roi_text, read_thermal_frames,
                                       recompute_roi_table, roi_columns, roi_definition_record,
                                       save_roi_png, session_rois)

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config.yaml"
DEFAULT_CALIBRATION = REPO_ROOT / "calibration" / "calibration.json"
DEFAULT_PNG_DIR = REPO_ROOT / "calibration" / "roi_images"
DEFAULT_RAW_DIR = REPO_ROOT / "data" / "raw"
DEFAULT_PROCESSED_DIR = REPO_ROOT / "data" / "processed"


class Refused(Exception):
    """Bad input from the operator (exit code 2)."""


# ---------------------------------------------------------------- frames

def read_live_frames(cfg: dict[str, Any], n: int) -> np.ndarray:
    """n good frames from the MLX90640 (Pi only) as (k, 24, 32) deg C. [PI]"""
    from acquisition.sensors import OK, Mlx90640Sensor   # imports the hardware library inside the class
    sensor = Mlx90640Sensor(cfg)
    good = []
    for _ in range(int(n)):
        r = sensor.read()
        if r.status == OK and r.frame_c is not None:
            good.append(np.asarray(r.frame_c, dtype=float))
    if not good:
        raise Refused("no good frame from the MLX90640; check the wiring (docs/hardware/sensors.md)")
    return np.stack(good)


def _session_paths(raw_dir: Path, session_id: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    folder = Path(raw_dir) / session_id
    meta_path, frames_path = folder / "session.json", folder / "thermal_frames.f32"
    if not frames_path.is_file():
        raise Refused(f"{frames_path} not found (copy the whole session folder from the Pi)")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    manifest_path = folder / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    return folder, meta, manifest


def _is_synthetic(manifest: dict[str, Any]) -> bool:
    s = manifest.get("sensor_settings")
    return isinstance(s, dict) and s.get("synthetic") is True


# ---------------------------------------------------------------- prompts

def _ask_roi(name: str, default: RoiChoice, cfg: dict[str, Any], input_fn: Callable[[str], str]) -> RoiChoice:
    shown = describe_rect(default.typed or default.pure) if default.pure is not None else "none"
    while True:
        text = input_fn(f"{ROI_LABELS[name]} ROI [{shown}]  Enter = keep, or type rows,cols like "
                        "8-14,10-20, or none: ")
        if not text.strip():
            choice = default
        else:
            try:
                choice = check_roi(name, parse_roi_text(text), cfg, "typed")
            except ValueError as e:
                print(f"  {e}. Try again.")
                continue
        if choice.status == "too_small":
            print(f"  {choice_message(choice, cfg)}. Try again.")
            continue
        print(f"  {choice_message(choice, cfg)}")
        return choice


def _ask_distance(default: float | None, input_fn: Callable[[str], str]) -> float:
    shown = f"{default:g}" if default is not None else "none"
    while True:
        text = input_fn(f"Working distance, thermal camera lens to leaf, mm [{shown}]: ").strip()
        if not text and default is not None:
            return float(default)
        try:
            d = float(text)
        except ValueError:
            print("  type a number of millimetres, for example 150")
            continue
        if d > 0:
            return d
        print("  the distance must be above 0 mm")


def _flag_choice(name: str, text: str, cfg: dict[str, Any]) -> RoiChoice:
    try:
        c = check_roi(name, parse_roi_text(text), cfg, "flag")
    except ValueError as e:
        raise Refused(f"--roi-{name.replace('_ref', '')}: {e}") from e
    if c.status == "too_small":
        raise Refused(f"--roi-{name.replace('_ref', '')}: {choice_message(c, cfg)}")
    print(choice_message(c, cfg))
    return c


def _roi_temps_text(frame: np.ndarray, choices: dict[str, RoiChoice], cfg: dict[str, Any]) -> str:
    """Per-ROI mean of the frame (for the warm-object test), plus the frame median for comparison."""
    cols = roi_columns(frame, {n: c.pure for n, c in choices.items()}, cfg)
    lines = [f"frame median {float(np.nanmedian(frame)):.2f} C"]
    for n in ROI_NAMES:
        t = cols[f"{n}_temp_c"]
        lines.append(f"{n:8s} mean {t:.2f} C  ({choices[n].n_pure} pure px)" if t is not None
                     else f"{n:8s} no ROI or too small")
    return "\n".join(lines)


# ---------------------------------------------------------------- recompute

def recompute(args: argparse.Namespace, cfg: dict[str, Any], cal: dict[str, Any], now_iso: str) -> int:
    """Leaf, card and wet-reference columns of a logged session from its thermal_frames.f32.
    ROIs: --roi-* flags > session.json roi (what the logger used) > calibration.json roi."""
    folder, meta, manifest = _session_paths(Path(args.raw_dir), args.recompute)
    rects, sources = session_rois(meta, cal)
    for n, text in (("leaf", args.roi_leaf), ("card", args.roi_card), ("wet_ref", args.roi_wet)):
        if text is not None:
            c = _flag_choice(n, text, cfg)
            rects[n], sources[n] = c.pure, "flag"
    for n in ROI_NAMES:
        print(f"{n:8s} {describe_rect(rects[n])}  ({sources[n]})")
    frames = read_thermal_frames(folder / "thermal_frames.f32")
    table = recompute_roi_table(frames, rects, cfg)
    suffix = "_synthetic" if _is_synthetic(manifest) else ""
    out_dir = Path(args.processed_dir) / args.recompute
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"roi_temps_recomputed{suffix}.csv"
    table.to_csv(csv_path, index=False, float_format="%.10g")
    cal_path = Path(args.calibration)
    record = {
        "session_id": args.recompute, "created_iso": now_iso, "n_frames": int(len(frames)),
        "roi": {n: (list(r) if r else None) for n, r in rects.items()}, "roi_source": sources,
        "roi_erode_px": int(cfg["acquisition"]["roi_erode_px"]),
        "calibration_sha256": hashlib.sha256(cal_path.read_bytes()).hexdigest() if cal_path.is_file() else "",
        "note": "Raw files unchanged. Join to sensor_log.csv on thermal_frame_idx.",
    }
    (out_dir / f"roi_temps_recomputed{suffix}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    log_path = folder / "sensor_log.csv"
    if log_path.is_file():                         # how much the new ROIs change the logged leaf values
        logged = pd.read_csv(log_path, usecols=["thermal_frame_idx", "leaf_temp_c"])
        m = logged.dropna(subset=["thermal_frame_idx"]).merge(table, on="thermal_frame_idx",
                                                             suffixes=("_logged", "_new"))
        diff = (m["leaf_temp_c_new"] - m["leaf_temp_c_logged"]).abs().dropna()
        if len(diff):
            print(f"leaf_temp_c: largest change from the logged value {diff.max():.4f} C over {len(diff)} rows")
    print(f"wrote {csv_path} ({len(table)} frames)")
    return 0


# ---------------------------------------------------------------- define / overlay

def define(args: argparse.Namespace, cfg: dict[str, Any], cal: dict[str, Any], now: datetime,
           input_fn: Callable[[str], str], read_live: Callable[[dict[str, Any], int], np.ndarray]) -> int:
    n_default = int(args.n_frames or cfg["acquisition"]["roi_define_n_frames"])
    distance_default: float | None = None
    if args.live:
        frames = read_live(cfg, n_default)
        source: dict[str, Any] = {"kind": "live", "n_frames": int(len(frames))}
        what = f"live, mean of {len(frames)} frames"
    else:
        folder, meta, _ = _session_paths(Path(args.raw_dir), args.session)
        all_frames = read_thermal_frames(folder / "thermal_frames.f32")
        try:
            a, b = frame_slice(len(all_frames), args.frames, n_default)
        except ValueError as e:
            raise Refused(str(e)) from e
        frames = all_frames[a:b]
        source = {"kind": "session", "session_id": args.session, "frames": [a, b], "n_frames": b - a}
        what = f"{args.session}, mean of frames {a}-{b - 1}"
        wd = meta.get("working_distance_mm")
        distance_default = float(wd) if isinstance(wd, (int, float)) else None
    frame = mean_frame(frames)
    stamp = now.strftime("%Y-%m-%dT%H-%M-%S")
    png_dir = Path(args.png_dir)
    annotate = False if args.no_temps else None

    cal_pure, cal_typed = calibration_rois(cal)
    current = {n: check_roi(n, cal_typed[n], cfg, "calibration", pure=cal_pure[n]) for n in ROI_NAMES}

    if args.overlay:                                # warm-object check of the stored ROIs
        p = save_roi_png(frame, png_dir / f"roi_overlay_{stamp}.png", cfg, choices=current,
                         title=f"Check: calibration ROIs on {what}", annotate=annotate)
        print(_roi_temps_text(frame, current, cfg))
        print(f"overlay: {p.resolve()}")
        return 0

    grid = save_roi_png(frame, png_dir / f"roi_frame_{stamp}.png", cfg, choices=None,
                        title=f"{what}  (read rows and columns; ranges are inclusive)", annotate=annotate)
    print(f"labeled frame: {grid.resolve()}\n  from the Pi: scp <user>@<pi>:\"{grid.resolve()}\" .")
    if args.png_only:
        return 0

    choices: dict[str, RoiChoice] = {}
    for n, text in (("leaf", args.roi_leaf), ("card", args.roi_card), ("wet_ref", args.roi_wet)):
        choices[n] = _flag_choice(n, text, cfg) if text is not None else _ask_roi(n, current[n], cfg, input_fn)
    if args.working_distance_mm is not None:
        if not args.working_distance_mm > 0:
            raise Refused("--working-distance-mm must be above 0")
        distance = float(args.working_distance_mm)
    else:
        distance = _ask_distance(distance_default, input_fn)

    overlay = save_roi_png(frame, png_dir / f"roi_overlay_{stamp}.png", cfg, choices=choices,
                           title=f"ROIs defined on {what}", annotate=annotate)
    definition = roi_definition_record(choices, cfg, source, distance, now.isoformat(timespec="seconds"),
                                       frame_png=str(grid.resolve()), overlay_png=str(overlay.resolve()))
    new = merged_calibration(cal, choices, definition)
    path = Path(args.calibration)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:     # write-then-replace: never half a file
        json.dump(new, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fp = definition["pixel_footprint_mm"]
    print(_roi_temps_text(frame, choices, cfg))
    print(f"pixel footprint at {distance:g} mm: {fp['horizontal']:.2f} x {fp['vertical']:.2f} mm")
    print(f"overlay: {overlay.resolve()}\nwrote {path.resolve()} (roi and roi_definition)")
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m calibration.define_thermal_rois",
                                description="Define thermal ROIs on a labeled PNG, check them, or recompute "
                                            "a logged session's ROI temperatures.")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--live", action="store_true", help="average live MLX90640 frames (Pi only)")
    src.add_argument("--session", help="average frames from data/raw/<session>/thermal_frames.f32")
    src.add_argument("--recompute", metavar="SESSION_ID",
                     help="recompute leaf/card/wet columns of a logged session into data/processed")
    p.add_argument("--frames", help="frames a:b of the session to average (default: the last N)")
    p.add_argument("--n-frames", type=int, default=None, help="N frames to average (default from config)")
    p.add_argument("--png-only", action="store_true", help="only save the labeled PNG, then stop")
    p.add_argument("--no-temps", action="store_true",
                   help="do not write each pixel's temperature on the PNG (faster)")
    p.add_argument("--overlay", action="store_true",
                   help="draw the calibration.json ROIs on the frame and print their temperatures")
    for n in ("leaf", "card", "wet"):
        p.add_argument(f"--roi-{n}", default=None, metavar="ROWS,COLS",
                       help=f"{n} ROI, inclusive rows,cols like 8-14,10-20, or none (skips the prompt)")
    p.add_argument("--working-distance-mm", type=float, default=None,
                   help="thermal camera lens to leaf distance, mm (asked if not given)")
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--calibration", default=str(DEFAULT_CALIBRATION))
    p.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR))
    p.add_argument("--png-dir", default=str(DEFAULT_PNG_DIR))
    p.add_argument("--processed-dir", default=str(DEFAULT_PROCESSED_DIR))
    return p


def main(argv: list[str] | None = None, input_fn: Callable[[str], str] = input,
         now: Callable[[], datetime] | None = None,
         read_live: Callable[[dict[str, Any], int], np.ndarray] = read_live_frames) -> int:
    """Exit code 0 = done, 1 = hardware missing, 2 = refused (bad input)."""
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    cal = load_calibration(args.calibration)
    t = (now or (lambda: datetime.now().astimezone()))()
    try:
        calibration_rois(cal)
        if args.recompute:
            return recompute(args, cfg, cal, t.isoformat(timespec="seconds"))
        return define(args, cfg, cal, t, input_fn, read_live)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except ImportError as e:
        print(f"cannot run: {e}. On the Pi: sudo apt install python3-matplotlib", file=sys.stderr)
        return 1
    except Exception as e:                    # SensorUnavailable from --live on a laptop
        if type(e).__name__ == "SensorUnavailable":
            print(f"cannot run: {e}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
