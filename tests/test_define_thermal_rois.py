"""Tests for calibration/define_thermal_rois.py (T7.4), laptop only.

A simulated logger session in tmp_path stands in for a BENCHTEST session copied from the Pi.
The live (--live) path needs the MLX90640 and is tested only through an injected frame reader.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from acquisition import combined_logger as cl
from calibration import define_thermal_rois as dtr
from processing.thermal_roi import MLX_SHAPE
from test_combined_logger import FakeClock, argv as logger_argv, deps as logger_deps, only_session

REPO_ROOT = Path(__file__).resolve().parent.parent
TZ = timezone(timedelta(hours=-6))
NOW = datetime(2026, 12, 28, 10, 0, 0, tzinfo=TZ)


def make_session(tmp_path: Path, n: int = 6) -> Path:
    code = cl.main(logger_argv(tmp_path, "--simulate", "--max-samples", str(n)),
                   input_fn=lambda p: pytest.fail(f"unexpected prompt {p}"), deps=logger_deps(FakeClock()))
    assert code == 0
    return only_session(tmp_path)


def raw_hashes(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}


def base_args(tmp_path: Path) -> list[str]:
    return ["--no-temps", "--raw-dir", str(tmp_path / "data" / "raw"), "--calibration", str(tmp_path / "cal.json"),
            "--png-dir", str(tmp_path / "png"), "--processed-dir", str(tmp_path / "processed")]


def no_input(prompt: str) -> str:
    raise AssertionError(f"unexpected prompt: {prompt}")


# ---------------------------------------------------------------- define from a session (laptop path)

def test_define_from_session_with_flags_writes_calibration(tmp_path):
    session = make_session(tmp_path)
    before = raw_hashes(session)
    (tmp_path / "cal.json").write_text(json.dumps({"card": {"emissivity": 0.95}}), encoding="utf-8")
    code = dtr.main(["--session", session.name, "--frames", "1:5", "--roi-leaf", "8-15,10-19",
                     "--roi-card", "2-5,24-29", "--roi-wet", "none", *base_args(tmp_path)],
                    input_fn=lambda p: "", now=lambda: NOW)                   # Enter: keep distance 200
    assert code == 0
    cal = json.loads((tmp_path / "cal.json").read_text(encoding="utf-8"))
    assert cal["card"] == {"emissivity": 0.95}                                 # other keys kept
    assert cal["roi"] == {"leaf": [9, 15, 11, 19], "card": [3, 5, 25, 29], "wet_ref": None}
    d = cal["roi_definition"]
    assert d["source"] == {"kind": "session", "session_id": session.name, "frames": [1, 5], "n_frames": 4}
    assert d["working_distance_mm"] == 200.0 and d["date_iso"].startswith("2026-12-28")
    assert d["typed"]["leaf"] == [8, 16, 10, 20]
    assert Path(d["frame_png"]).is_file() and Path(d["overlay_png"]).is_file()
    assert raw_hashes(session) == before                                       # raw files untouched


def test_define_prompts_and_reasks_a_too_small_roi(tmp_path, capsys):
    session = make_session(tmp_path)
    answers = iter(["9-10,11-12",            # leaf: 2 x 2 typed -> 0 pure pixels: refused, asked again
                    "8-15,10-19",            # leaf
                    "2-5,24-28",             # card: pure 2 x 3 = 6 -> accepted with a warning
                    "none",                  # wet reference
                    "150"])                  # working distance
    code = dtr.main(["--session", session.name, *base_args(tmp_path)],
                    input_fn=lambda p: next(answers), now=lambda: NOW)
    assert code == 0
    out = capsys.readouterr().out
    assert "too small" in out and "WARNING" in out
    cal = json.loads((tmp_path / "cal.json").read_text(encoding="utf-8"))
    assert cal["roi"]["card"] == [3, 5, 25, 28] and cal["roi_definition"]["working_distance_mm"] == 150.0


def test_png_only_writes_grid_and_no_calibration(tmp_path):
    session = make_session(tmp_path)
    code = dtr.main(["--session", session.name, "--png-only", *base_args(tmp_path)[1:]],   # with temperatures
                    input_fn=no_input, now=lambda: NOW)
    assert code == 0
    assert len(list((tmp_path / "png").glob("roi_frame_*.png"))) == 1
    assert not (tmp_path / "cal.json").exists()


def test_flag_too_small_is_refused(tmp_path):
    session = make_session(tmp_path)
    code = dtr.main(["--session", session.name, "--roi-leaf", "8-9,10-11", "--roi-card", "none",
                     "--roi-wet", "none", "--working-distance-mm", "150", *base_args(tmp_path)],
                    input_fn=no_input, now=lambda: NOW)
    assert code == 2 and not (tmp_path / "cal.json").exists()


def test_live_path_uses_injected_reader(tmp_path):
    frames = np.full((10, *MLX_SHAPE), 22.0)
    code = dtr.main(["--live", "--roi-leaf", "8-15,10-19", "--roi-card", "none", "--roi-wet", "none",
                     "--working-distance-mm", "130", *base_args(tmp_path)],
                    input_fn=no_input, now=lambda: NOW, read_live=lambda cfg, n: frames[:n])
    assert code == 0
    d = json.loads((tmp_path / "cal.json").read_text(encoding="utf-8"))["roi_definition"]
    assert d["source"] == {"kind": "live", "n_frames": 10}


def test_overlay_mode_prints_roi_temperatures(tmp_path, capsys):
    session = make_session(tmp_path)
    (tmp_path / "cal.json").write_text(json.dumps({"roi": {"leaf": [9, 15, 11, 19]}}), encoding="utf-8")
    code = dtr.main(["--session", session.name, "--overlay", *base_args(tmp_path)],
                    input_fn=no_input, now=lambda: NOW)
    assert code == 0
    out = capsys.readouterr().out
    m = re.search(r"leaf\s.*?mean\s+(-?\d+\.\d+)\s*C", out)
    assert m and float(m.group(1)) == pytest.approx(23.0, abs=0.1)     # simulated leaf block: air 24 - 1
    assert len(list((tmp_path / "png").glob("roi_overlay_*.png"))) == 1
    assert json.loads((tmp_path / "cal.json").read_text(encoding="utf-8")) == {"roi": {"leaf": [9, 15, 11, 19]}}


# ---------------------------------------------------------------- recompute logged sessions

def test_recompute_with_session_rois_matches_the_logger(tmp_path):
    session = make_session(tmp_path)
    before = raw_hashes(session)
    code = dtr.main(["--recompute", session.name, *base_args(tmp_path)], input_fn=no_input, now=lambda: NOW)
    assert code == 0
    out_dir = tmp_path / "processed" / session.name
    table = pd.read_csv(out_dir / "roi_temps_recomputed_synthetic.csv")
    logged = pd.read_csv(session / "sensor_log.csv")
    merged = logged.merge(table, on="thermal_frame_idx", suffixes=("_logged", "_new"))
    assert len(merged) == 6
    # float32 frame file vs float64 in memory at log time: differences ~1e-6 deg C
    assert np.allclose(merged["leaf_temp_c_logged"], merged["leaf_temp_c_new"], atol=1e-4)
    assert (merged["leaf_n_px_logged"] == merged["leaf_n_px_new"]).all()
    meta = json.loads((out_dir / "roi_temps_recomputed_synthetic.json").read_text(encoding="utf-8"))
    assert meta["roi_source"]["leaf"] == "session"
    assert raw_hashes(session) == before


def test_recompute_with_new_rois_from_flags(tmp_path):
    session = make_session(tmp_path)
    code = dtr.main(["--recompute", session.name, "--roi-leaf", "9-13,12-17", *base_args(tmp_path)],
                    input_fn=no_input, now=lambda: NOW)
    assert code == 0
    table = pd.read_csv(tmp_path / "processed" / session.name / "roi_temps_recomputed_synthetic.csv")
    assert (table["leaf_n_px"] == 3 * 4).all()                 # typed 5 x 6 -> pure 3 x 4
    assert np.allclose(table["leaf_temp_c"], 23.0, atol=0.2)


def test_recompute_old_session_uses_calibration(tmp_path):
    """A session logged before T7.4 has no roi in session.json: calibration.json ROIs are used."""
    session = make_session(tmp_path)
    meta_path = session / "session.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    old = tmp_path / "data" / "raw" / "OLD_session"
    old.mkdir()
    for name in ("thermal_frames.f32", "sensor_log.csv", "events.csv", "run_manifest.json"):
        (old / name).write_bytes((session / name).read_bytes())
    for k in ("roi", "roi_typed", "roi_source", "roi_n_pure_px", "roi_erode_px"):
        meta.pop(k, None)
    meta["session_id"] = "OLD_session"
    (old / "session.json").write_text(json.dumps(meta), encoding="utf-8")
    (tmp_path / "cal.json").write_text(json.dumps({"roi": {"leaf": [9, 15, 11, 19]}}), encoding="utf-8")
    code = dtr.main(["--recompute", "OLD_session", *base_args(tmp_path)], input_fn=no_input, now=lambda: NOW)
    assert code == 0
    meta_out = json.loads((tmp_path / "processed" / "OLD_session" / "roi_temps_recomputed_synthetic.json")
                          .read_text(encoding="utf-8"))
    assert meta_out["roi_source"]["leaf"] == "calibration" and meta_out["roi"]["leaf"] == [9, 15, 11, 19]


def test_module_imports_no_hardware_library():
    code = ("import sys; import calibration.define_thermal_rois; "
            "bad = [m for m in sys.modules if m.split('.')[0] in "
            "('board', 'busio', 'smbus2', 'picamera2', 'adafruit_mlx90640', 'RPi')]; "
            "assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, check=True)


def test_help_exits_cleanly():
    with pytest.raises(SystemExit) as e:
        dtr.main(["--help"])
    assert e.value.code == 0
