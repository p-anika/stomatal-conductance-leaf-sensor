"""Defining, checking, storing and re-using thermal ROIs (T7.4). Laptop-safe: no hardware imports.

Used by calibration/define_thermal_rois.py (calibration-time ROIs, recomputation) and by
acquisition/combined_logger.py (per-session ROIs at session start).

Typed ranges are INCLUSIVE, as read off the labeled PNG: "8-14,10-20" means rows 8 to 14 and
columns 10 to 20. Internally a rectangle is half-open [r0, r1, c0, c1): rows r0..r1-1, columns
c0..c1-1 (the logger's convention), so "8-14,10-20" -> (8, 15, 10, 21).

Pure pixels: the operator types a rectangle that looks inside the object. Its outer ring(s) are
then removed (acquisition.roi_erode_px rings, processing.thermal_roi.erode_mask), because an edge
pixel may still see part of the background through the lens blur. The eroded ("pure") rectangle
is what the logger and the analysis average:
    n_pure = (r1 - r0 - 2 n) x (c1 - c0 - 2 n)   for n erosion rings away from the frame border.
Fewer than acquisition.min_roi_pixels pure pixels -> refused; fewer than
acquisition.roi_small_warn_factor x min_roi_pixels -> accepted with a warning.

Which ROI applies (owner decision 2026-12-28): session ROIs (session.json "roi") override
calibration.json "roi"; a session logged before T7.4 has no "roi" and uses calibration.json.
"""
from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from processing.thermal_roi import (MLX_COLS, MLX_ROWS, MLX_SHAPE, erode_mask, pixel_footprint_mm,
                                    rect_mask, roi_stats)

logger = logging.getLogger(__name__)

ROI_NAMES = ("leaf", "card", "wet_ref")
ROI_LABELS = {"leaf": "Leaf", "card": "Card", "wet_ref": "Wet reference"}
# sensor_log.csv ROI columns (Appendix B), in order. card and wet_ref have fewer statistics.
ROI_COLUMNS = ("leaf_temp_c", "leaf_temp_median_c", "leaf_temp_std_c", "leaf_n_px",
               "card_temp_c", "card_temp_std_c", "card_n_px", "wet_ref_temp_c", "wet_ref_n_px")
_COLUMN_STATS = {"leaf": (("leaf_temp_c", "mean_c"), ("leaf_temp_median_c", "median_c"),
                          ("leaf_temp_std_c", "std_c"), ("leaf_n_px", "n_px")),
                 "card": (("card_temp_c", "mean_c"), ("card_temp_std_c", "std_c"), ("card_n_px", "n_px")),
                 "wet_ref": (("wet_ref_temp_c", "mean_c"), ("wet_ref_n_px", "n_px"))}
FRAME_DTYPE = "<f4"                       # thermal_frames.f32: float32 little-endian (B13)
FRAME_BYTES = MLX_ROWS * MLX_COLS * 4
# ROI outline colours: first three categorical slots of the dataviz reference palette
# (validated colour-blind safe as a set of three). Names are also written next to each box.
ROI_COLOURS = {"leaf": "#257de0", "card": "#f47230", "wet_ref": "#00b894"}

Rect = tuple[int, int, int, int]


# ---------------------------------------------------------------- typed text <-> rectangles

_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


def _parse_range(text: str, n: int, what: str) -> tuple[int, int]:
    m = _RANGE.match(text)
    if not m:
        raise ValueError(f"{what} {text.strip()!r} is not a range like 8-14 (whole numbers)")
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) is not None else lo
    if lo > hi:
        raise ValueError(f"{what} {lo}-{hi}: the first number must not be larger than the second")
    if hi >= n:
        raise ValueError(f"{what} {lo}-{hi}: the frame has {what} 0 to {n - 1} only")
    return lo, hi + 1


def parse_roi_text(text: str) -> Rect | None:
    """'8-14,10-20' (rows, then columns, inclusive, comma or space between) -> (8, 15, 10, 21).
    'none' -> None (no ROI). Raises ValueError with a plain message for anything else."""
    t = text.strip()
    if t.lower() == "none":
        return None
    parts = t.split(",") if "," in t else t.split()
    if len(parts) != 2:
        raise ValueError(f"{text!r}: type rows then columns, like 8-14,10-20 (or none)")
    r0, r1 = _parse_range(parts[0], MLX_ROWS, "rows")
    c0, c1 = _parse_range(parts[1], MLX_COLS, "columns")
    return r0, r1, c0, c1


def rect_to_text(rect: Rect) -> str:
    """(8, 15, 10, 21) -> '8-14,10-20' (what you would type)."""
    r0, r1, c0, c1 = rect
    return f"{r0}-{r1 - 1},{c0}-{c1 - 1}"


def describe_rect(rect: Rect | None) -> str:
    """(8, 15, 10, 21) -> 'rows 8-14, cols 10-20'; None -> 'none'."""
    if rect is None:
        return "none"
    r0, r1, c0, c1 = rect
    return f"rows {r0}-{r1 - 1}, cols {c0}-{c1 - 1}"


def as_rect(value: Any, where: str) -> Rect | None:
    """A stored [r0, r1, c0, c1] list (JSON) -> checked tuple; None stays None."""
    if value is None:
        return None
    if not (isinstance(value, (list, tuple)) and len(value) == 4
            and all(isinstance(v, int) and not isinstance(v, bool) for v in value)):
        raise ValueError(f"{where} must be four whole numbers [r0, r1, c0, c1], got {value!r}")
    try:
        rect_mask(*value)
    except ValueError as e:
        raise ValueError(f"{where}: {e}") from e
    return tuple(int(v) for v in value)          # type: ignore[return-value]


# ---------------------------------------------------------------- pure pixels and size checks

def pure_rect(typed: Rect, erode_px: int) -> Rect | None:
    """Bounding box of erode_mask(rect_mask(typed), erode_px); None if nothing is left.
    Eroding a rectangle leaves a rectangle, so the bounding box is exactly the pure pixels."""
    mask = erode_mask(rect_mask(*typed), erode_px)
    if not mask.any():
        return None
    rows, cols = np.where(mask.any(axis=1))[0], np.where(mask.any(axis=0))[0]
    return int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1


def rect_area(rect: Rect | None) -> int:
    return 0 if rect is None else (rect[1] - rect[0]) * (rect[3] - rect[2])


@dataclass(frozen=True)
class RoiChoice:
    """One ROI as chosen. typed: the rectangle typed (None if unknown or no ROI); pure: the eroded
    rectangle that is averaged; n_pure: its pixel count. status: ok, small (warning), too_small
    (refused) or none. source: where it came from (typed, flag, calibration, session, ...)."""
    name: str
    typed: Rect | None
    pure: Rect | None
    n_pure: int
    status: str
    source: str


def check_roi(name: str, typed: Rect | None, cfg: dict[str, Any], source: str = "typed",
              pure: Rect | None = None) -> RoiChoice:
    """Erode typed by acquisition.roi_erode_px rings and grade the pure-pixel count:
    n < min_roi_pixels -> too_small; n < roi_small_warn_factor x min_roi_pixels -> small; else ok.
    Give pure (and typed None or the original) for a rectangle that is already eroded."""
    acq = cfg["acquisition"]
    if pure is None and typed is not None:
        pure = pure_rect(typed, int(acq["roi_erode_px"]))
        if pure is None:
            return RoiChoice(name, typed, None, 0, "too_small", source)
    if pure is None:
        return RoiChoice(name, None, None, 0, "none", source)
    n = rect_area(pure)
    min_px = int(acq["min_roi_pixels"])
    status = ("too_small" if n < min_px else
              "small" if n < float(acq["roi_small_warn_factor"]) * min_px else "ok")
    return RoiChoice(name, typed, pure, n, status, source)


def choice_message(c: RoiChoice, cfg: dict[str, Any]) -> str:
    """One line for the console, always with the pure-pixel count."""
    label = ROI_LABELS[c.name]
    if c.status == "none":
        return f"{label}: no ROI ({c.source})"
    min_px = int(cfg["acquisition"]["min_roi_pixels"])
    typed = f"typed {describe_rect(c.typed)} -> " if c.typed is not None else ""
    text = f"{label}: {typed}pure {describe_rect(c.pure)} = {c.n_pure} pure pixels ({c.source})"
    if c.status == "too_small":
        return (f"{label}: {typed}only {c.n_pure} pure pixels after removing "
                f"{cfg['acquisition']['roi_erode_px']} edge ring(s); too small (need at least {min_px})")
    if c.status == "small":
        warn = float(cfg["acquisition"]["roi_small_warn_factor"]) * min_px
        text += (f"\n  WARNING: under {warn:g} pure pixels; the mean is noisy and edge pixels weigh more. "
                 "A shorter working distance makes the object more pixels wide.")
    return text


# ---------------------------------------------------------------- frames

def read_thermal_frames(path: str | Path) -> np.ndarray:
    """thermal_frames.f32 -> float64 array (n, 24, 32), deg C. The file is only read.
    A partial last frame (power cut mid-write) is ignored with a warning."""
    path = Path(path)
    data = np.fromfile(path, dtype=FRAME_DTYPE)
    n = data.size // (MLX_ROWS * MLX_COLS)
    if data.size % (MLX_ROWS * MLX_COLS):
        logger.warning("%s ends with a partial frame (%d extra bytes); it is ignored",
                       path, path.stat().st_size - n * FRAME_BYTES)
    return data[: n * MLX_ROWS * MLX_COLS].reshape(n, MLX_ROWS, MLX_COLS).astype(float)


def frame_slice(n_frames: int, spec: str | None, n_default: int) -> tuple[int, int]:
    """Which frames to average: spec 'a:b' (half-open, frame numbers = thermal_frame_idx) or,
    with no spec, the last n_default frames (all of them if fewer)."""
    if n_frames < 1:
        raise ValueError("the session has no thermal frames")
    if spec is None:
        return max(0, n_frames - int(n_default)), n_frames
    m = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", spec)
    if not m:
        raise ValueError(f"--frames {spec!r}: give a range like 10:20 (frames 10 to 19)")
    a, b = int(m.group(1)), int(m.group(2))
    if not (0 <= a < b <= n_frames):
        raise ValueError(f"--frames {a}:{b}: the session has frames 0 to {n_frames - 1}")
    return a, b


def mean_frame(frames: np.ndarray) -> np.ndarray:
    """Pixel-by-pixel mean of a stack (n, 24, 32), ignoring NaN. Averaging n frames lowers
    pixel noise by about sqrt(n), so object edges are easier to see."""
    frames = np.asarray(frames, dtype=float)
    if frames.ndim != 3 or frames.shape[1:] != MLX_SHAPE or frames.shape[0] < 1:
        raise ValueError(f"need a stack of 24 x 32 frames, got shape {frames.shape}")
    with warnings.catch_warnings():               # an all-NaN pixel gives NaN, without a warning
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmean(frames, axis=0)


# ---------------------------------------------------------------- calibration.json and session.json

def calibration_rois(cal: Mapping[str, Any]) -> tuple[dict[str, Rect | None], dict[str, Rect | None]]:
    """calibration.json -> (pure rectangles from "roi", typed rectangles from roi_definition.typed).
    Missing names are None. Raises ValueError for a malformed or unknown entry."""
    raw = cal.get("roi") or {}
    if not isinstance(raw, Mapping):
        raise ValueError("calibration.json roi must be an object like {\"leaf\": [r0, r1, c0, c1]}")
    for name in raw:
        if name not in ROI_NAMES:
            raise ValueError(f"calibration.json roi.{name}: unknown region; use {list(ROI_NAMES)}")
    pure = {n: as_rect(raw.get(n), f"calibration.json roi.{n}") for n in ROI_NAMES}
    typed_raw = (cal.get("roi_definition") or {}).get("typed") or {}
    typed = {n: as_rect(typed_raw.get(n), f"calibration.json roi_definition.typed.{n}") for n in ROI_NAMES}
    return pure, typed


def session_rois(metadata: Mapping[str, Any], cal: Mapping[str, Any]
                 ) -> tuple[dict[str, Rect | None], dict[str, str]]:
    """ROIs that apply to a session: session.json "roi" entries (the ROIs the logger used) override
    calibration.json "roi"; a name missing from the session falls back to calibration.json.
    A session entry of null means the session used no ROI for that object (kept as None)."""
    cal_pure, _ = calibration_rois(cal)
    sess = metadata.get("roi")
    sess = sess if isinstance(sess, Mapping) else {}
    rects: dict[str, Rect | None] = {}
    sources: dict[str, str] = {}
    for n in ROI_NAMES:
        if n in sess:
            rects[n], sources[n] = as_rect(sess[n], f"session.json roi.{n}"), "session"
        else:
            rects[n], sources[n] = cal_pure[n], "calibration"
    return rects, sources


def roi_definition_record(choices: Mapping[str, RoiChoice], cfg: dict[str, Any], source: dict[str, Any],
                          working_distance_mm: float, date_iso: str,
                          frame_png: str | None = None, overlay_png: str | None = None) -> dict[str, Any]:
    """calibration.json roi_definition: how and from what the ROIs were defined, so a later change
    of setup can be detected. Footprint = 2 d tan(fov/2) / pixels (thermal_roi.pixel_footprint_mm)."""
    fp = pixel_footprint_mm(float(working_distance_mm), cfg)
    mlx = cfg["sensors"]["mlx90640"]
    return {
        "date_iso": date_iso,
        "source": dict(source),
        "working_distance_mm": float(working_distance_mm),
        "pixel_footprint_mm": {"horizontal": round(fp.horizontal_mm, 3), "vertical": round(fp.vertical_mm, 3)},
        "fov_deg": {"horizontal": mlx["hfov_deg"], "vertical": mlx["vfov_deg"]},
        "erode_px": int(cfg["acquisition"]["roi_erode_px"]),
        "min_roi_pixels": int(cfg["acquisition"]["min_roi_pixels"]),
        "typed": {n: (list(c.typed) if c.typed else None) for n, c in choices.items()},
        "n_pure_px": {n: c.n_pure for n, c in choices.items()},
        "frame_png": frame_png,
        "overlay_png": overlay_png,
    }


def merged_calibration(cal: Mapping[str, Any], choices: Mapping[str, RoiChoice],
                       definition: dict[str, Any]) -> dict[str, Any]:
    """New calibration.json content: every other key kept; "roi" replaced by the pure rectangles;
    the old "roi" kept in roi_definition.previous_roi as a record. The input is not changed."""
    new = {k: v for k, v in cal.items() if k not in ("roi", "roi_definition")}
    new["roi"] = {n: (list(choices[n].pure) if n in choices and choices[n].pure else None) for n in ROI_NAMES}
    d = dict(definition)
    d["previous_roi"] = cal.get("roi")
    new["roi_definition"] = d
    return new


def distance_mismatch(cal: Mapping[str, Any], working_distance_mm: float | None,
                      cfg: dict[str, Any]) -> str | None:
    """Message if working_distance_mm differs from the distance the calibration ROIs were defined
    at by more than acquisition.roi_distance_warn_mm; else None."""
    d0 = (cal.get("roi_definition") or {}).get("working_distance_mm")
    if d0 is None or working_distance_mm is None:
        return None
    tol = float(cfg["acquisition"]["roi_distance_warn_mm"])
    if abs(float(working_distance_mm) - float(d0)) <= tol:
        return None
    return (f"working distance {float(working_distance_mm):g} mm differs from the {float(d0):g} mm the "
            f"calibration ROIs were defined at (more than {tol:g} mm): objects sit on different pixels; "
            "check the ROIs on the PNG")


# ---------------------------------------------------------------- statistics, as the logger writes them

def roi_columns(frame: np.ndarray | None, rects: Mapping[str, Rect | None],
                cfg: dict[str, Any]) -> dict[str, float | int | None]:
    """The nine sensor_log ROI columns for one frame [deg C]: processing.thermal_roi.roi_stats on each
    pure rectangle (one MAD-trim pass). Missing ROI or frame -> None; an invalid (too small) ROI ->
    temperatures None but n_px kept. The logger and the recompute tool both use this function."""
    out: dict[str, float | int | None] = {c: None for c in ROI_COLUMNS}
    if frame is None:
        return out
    for name, cols in _COLUMN_STATS.items():
        rect = rects.get(name)
        if rect is None:
            continue
        s = roi_stats(frame, rect_mask(*rect), cfg)
        for col, attr in cols:
            out[col] = s.n_px if attr == "n_px" else (getattr(s, attr) if s.valid else None)
    return out


def recompute_roi_table(frames: np.ndarray, rects: Mapping[str, Rect | None], cfg: dict[str, Any],
                        first_idx: int = 0) -> pd.DataFrame:
    """One row per frame: thermal_frame_idx (first_idx + position) and the nine ROI columns."""
    rows = []
    for k, frame in enumerate(np.asarray(frames, dtype=float)):
        row: dict[str, Any] = {"thermal_frame_idx": first_idx + k}
        row.update(roi_columns(frame, rects, cfg))
        rows.append(row)
    df = pd.DataFrame(rows, columns=["thermal_frame_idx", *ROI_COLUMNS])
    for c in ("leaf_n_px", "card_n_px", "wet_ref_n_px"):
        df[c] = df[c].astype("Int64")
    return df


# ---------------------------------------------------------------- PNG (matplotlib imported only here)

def _outline(ax: Any, rect: Rect, colour: str, style: str, width: float) -> None:
    from matplotlib.patches import Rectangle
    r0, r1, c0, c1 = rect
    ax.add_patch(Rectangle((c0 - 0.5, r0 - 0.5), c1 - c0, r1 - r0, fill=False, edgecolor=colour,
                           linestyle=style, linewidth=width))


def save_roi_png(frame: np.ndarray, path: str | Path, cfg: dict[str, Any],
                 choices: Mapping[str, RoiChoice] | None = None, title: str = "",
                 annotate: bool | None = None) -> Path:
    """Upscaled picture of a 24 x 32 frame [deg C] with every row and column numbered, thin grid
    lines between pixels and each pixel's temperature (annotate; None = config
    acquisition.roi_png_annotate_temps; the 768 labels take a few seconds to draw).
    Grey scale: dark = cold, light = warm. With choices, each ROI is drawn as a dashed outline
    (typed rectangle) and a solid outline (pure pixels that are averaged), with its name.
    Raises ImportError if matplotlib is missing (on the Pi: sudo apt install python3-matplotlib)."""
    import matplotlib
    matplotlib.use("Agg")                         # no display (Pi over SSH)
    import matplotlib.pyplot as plt

    acq = cfg["acquisition"]
    frame = np.asarray(frame, dtype=float)
    if frame.shape != MLX_SHAPE:
        raise ValueError(f"a thermal frame must be 24 x 32, got {frame.shape}")
    px = float(acq["roi_png_px_per_pixel"])
    dpi = 100.0
    fig_w, fig_h = (MLX_COLS * px) / dpi + 2.2, (MLX_ROWS * px) / dpi + 1.6
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)
    finite = frame[np.isfinite(frame)]
    vmin, vmax = (float(finite.min()), float(finite.max())) if finite.size else (0.0, 1.0)
    if vmax - vmin < 1e-6:
        vmin, vmax = vmin - 0.5, vmax + 0.5
    im = ax.imshow(frame, cmap="gray", vmin=vmin, vmax=vmax, interpolation="nearest")
    ax.set_xticks(range(MLX_COLS))
    ax.set_yticks(range(MLX_ROWS))
    ax.tick_params(labelsize=7, length=0, labeltop=True, labelright=True)
    ax.set_xticks(np.arange(-0.5, MLX_COLS, 1), minor=True)
    ax.set_yticks(np.arange(-0.5, MLX_ROWS, 1), minor=True)
    ax.grid(which="minor", color="#9c9c9c", linewidth=0.3)
    ax.tick_params(which="minor", length=0)
    ax.set_xlabel("column")
    ax.set_ylabel("row")
    if acq["roi_png_annotate_temps"] if annotate is None else annotate:
        mid = (vmin + vmax) / 2.0
        for r in range(MLX_ROWS):
            for c in range(MLX_COLS):
                v = frame[r, c]
                if np.isfinite(v):
                    ax.text(c, r, f"{v:.1f}", ha="center", va="center", fontsize=6,
                            color="#191919" if v > mid else "#efefef")
    handles = []
    for name, ch in (choices or {}).items():
        colour = ROI_COLOURS[name]
        if ch.typed is not None:
            _outline(ax, ch.typed, colour, "--", 1.5)
        if ch.pure is not None:
            _outline(ax, ch.pure, colour, "-", 2.5)
            r0, _, c0, _ = ch.typed or ch.pure
            ax.text(c0 - 0.4, r0 - 0.6, f"{ROI_LABELS[name]} ({ch.n_pure} px)", fontsize=7,
                    color="#191919", ha="left", va="bottom",
                    bbox={"facecolor": "white", "edgecolor": colour, "linewidth": 1.5, "pad": 1.5})
            from matplotlib.lines import Line2D
            handles.append(Line2D([], [], color=colour, linewidth=2.5, label=ROI_LABELS[name]))
    if handles:
        from matplotlib.lines import Line2D
        handles += [Line2D([], [], color="#666666", linestyle="--", linewidth=1.5, label="typed rectangle"),
                    Line2D([], [], color="#666666", linewidth=2.5, label="pure pixels (averaged)")]
        ax.legend(handles=handles, loc="upper left", bbox_to_anchor=(1.12, 1.0), fontsize=7, frameon=False)
    fig.colorbar(im, ax=ax, fraction=0.03, pad=0.06, label="deg C")
    if title:
        ax.set_title(title, fontsize=9, pad=18)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return path
