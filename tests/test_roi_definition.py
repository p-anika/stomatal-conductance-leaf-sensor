"""Tests for processing/roi_definition.py (T7.4): typed ranges, erosion to pure pixels, size
checks, frame averaging, ROI resolution (session over calibration), recomputation and PNGs."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from processing import roi_definition as rd
from processing.config import load_config
from processing.thermal_roi import MLX_SHAPE

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cfg():
    return load_config(REPO_ROOT / "config.yaml")


# ---------------------------------------------------------------- typed ranges

def test_parse_inclusive_ranges_to_half_open():
    assert rd.parse_roi_text("8-14,10-20") == (8, 15, 10, 21)
    assert rd.parse_roi_text(" 8 - 14 , 10 - 20 ") == (8, 15, 10, 21)
    assert rd.parse_roi_text("8-14 10-20") == (8, 15, 10, 21)
    assert rd.parse_roi_text("5,7") == (5, 6, 7, 8)                  # single row, single column


def test_parse_none_and_errors():
    assert rd.parse_roi_text("none") is None
    for bad in ("", "8-14", "14-8,1-2", "8-14,10-40", "a-b,1-2", "-1-3,1-2", "0-24,0-3"):
        with pytest.raises(ValueError):
            rd.parse_roi_text(bad)


def test_rect_text_round_trip():
    rect = (8, 15, 10, 21)
    assert rd.rect_to_text(rect) == "8-14,10-20"
    assert rd.parse_roi_text(rd.rect_to_text(rect)) == rect
    assert rd.describe_rect(rect) == "rows 8-14, cols 10-20"


# ---------------------------------------------------------------- erosion and size checks

def test_pure_rect_removes_one_ring(cfg):
    assert rd.pure_rect((8, 15, 10, 21), 1) == (9, 14, 11, 20)
    assert rd.pure_rect((8, 15, 10, 21), 0) == (8, 15, 10, 21)
    assert rd.pure_rect((8, 10, 10, 21), 1) is None                 # 2 rows: nothing left


def test_pure_rect_at_frame_edge_loses_the_edge_too():
    # Pixels beyond the frame count as outside (thermal_roi.erode_mask), so row 0 goes as well.
    assert rd.pure_rect((0, 5, 0, 5), 1) == (1, 4, 1, 4)


def test_check_roi_status(cfg):
    min_px = cfg["acquisition"]["min_roi_pixels"]                     # 6
    ok = rd.check_roi("leaf", (8, 15, 10, 21), cfg)                   # pure 5 x 9 = 45
    assert (ok.status, ok.n_pure) == ("ok", 45) and ok.pure == (9, 14, 11, 20)
    small = rd.check_roi("leaf", (8, 12, 10, 15), cfg)                # pure 2 x 3 = 6 < 12
    assert small.status == "small" and small.n_pure == 6 == min_px
    tiny = rd.check_roi("leaf", (8, 11, 10, 15), cfg)                 # pure 1 x 3 = 3 < 6
    assert tiny.status == "too_small"
    none = rd.check_roi("wet_ref", None, cfg)
    assert none.status == "none" and none.pure is None


def test_check_roi_already_pure_is_not_eroded_again(cfg):
    c = rd.check_roi("leaf", None, cfg, pure=(9, 14, 11, 20), source="calibration")
    assert c.pure == (9, 14, 11, 20) and c.n_pure == 45 and c.typed is None


def test_choice_message_states_pixel_count_and_warning(cfg):
    msg = rd.choice_message(rd.check_roi("leaf", (8, 12, 10, 15), cfg), cfg)
    assert "6 pure pixels" in msg and "WARNING" in msg
    msg = rd.choice_message(rd.check_roi("leaf", (8, 15, 10, 21), cfg), cfg)
    assert "45 pure pixels" in msg and "WARNING" not in msg


# ---------------------------------------------------------------- frames

def _frames(n: int, base: float = 20.0) -> np.ndarray:
    f = np.full((n, *MLX_SHAPE), base)
    f += np.arange(n)[:, None, None]                                   # frame k is base + k
    return f


def test_read_thermal_frames_and_slice(tmp_path):
    path = tmp_path / "thermal_frames.f32"
    _frames(5).astype("<f4").tofile(path)
    before = path.read_bytes()
    frames = rd.read_thermal_frames(path)
    assert frames.shape == (5, 24, 32) and frames[3, 0, 0] == pytest.approx(23.0)
    assert path.read_bytes() == before                                # read-only
    assert rd.frame_slice(5, None, 3) == (2, 5)                       # default: the last n
    assert rd.frame_slice(5, "1:3", 3) == (1, 3)
    assert rd.frame_slice(2, None, 10) == (0, 2)
    with pytest.raises(ValueError):
        rd.frame_slice(5, "4:9", 3)


def test_read_thermal_frames_ignores_a_partial_last_frame(tmp_path, caplog):
    path = tmp_path / "thermal_frames.f32"
    data = _frames(2).astype("<f4").tobytes() + b"\x00" * 100
    path.write_bytes(data)
    assert rd.read_thermal_frames(path).shape == (2, 24, 32)
    assert "partial" in caplog.text


def test_mean_frame_ignores_nan():
    f = _frames(3)
    f[1, 0, 0] = np.nan
    m = rd.mean_frame(f)
    assert m[0, 0] == pytest.approx(21.0) and m[5, 5] == pytest.approx(21.0)


# ---------------------------------------------------------------- calibration and session ROIs

def test_calibration_rois_reads_pure_and_typed():
    cal = {"roi": {"leaf": [9, 14, 11, 20], "wet_ref": None},
           "roi_definition": {"typed": {"leaf": [8, 15, 10, 21]}}}
    pure, typed = rd.calibration_rois(cal)
    assert pure == {"leaf": (9, 14, 11, 20), "card": None, "wet_ref": None}
    assert typed["leaf"] == (8, 15, 10, 21) and typed["card"] is None


def test_calibration_rois_rejects_bad_entries():
    with pytest.raises(ValueError, match="roi.card"):
        rd.calibration_rois({"roi": {"card": [5, 2, 0, 4]}})
    with pytest.raises(ValueError, match="unknown"):
        rd.calibration_rois({"roi": {"stem": [1, 3, 1, 3]}})


def test_session_rois_override_calibration():
    cal = {"roi": {"leaf": [1, 3, 1, 3], "card": [4, 6, 4, 6], "wet_ref": [10, 14, 10, 14]}}
    meta = {"roi": {"leaf": [9, 14, 11, 20], "card": None}}
    rects, sources = rd.session_rois(meta, cal)
    assert rects["leaf"] == (9, 14, 11, 20) and sources["leaf"] == "session"
    assert rects["card"] is None and sources["card"] == "session"     # session said: no card ROI
    assert rects["wet_ref"] == (10, 14, 10, 14) and sources["wet_ref"] == "calibration"
    rects, sources = rd.session_rois({}, cal)                          # session logged before T7.4
    assert rects["leaf"] == (1, 3, 1, 3) and set(sources.values()) == {"calibration"}


def test_merged_calibration_keeps_other_keys_and_old_roi(cfg):
    old = {"light_sources": {"led_lamp": {"k_wm2_per_lux": 0.004}}, "roi": {"leaf": [1, 4, 1, 4]}}
    choices = {"leaf": rd.check_roi("leaf", (8, 15, 10, 21), cfg),
               "card": rd.check_roi("card", (2, 7, 24, 30), cfg),
               "wet_ref": rd.check_roi("wet_ref", None, cfg)}
    definition = rd.roi_definition_record(choices, cfg, source={"kind": "live", "n_frames": 10},
                                          working_distance_mm=150.0, date_iso="2026-12-28T10:00:00-06:00")
    new = rd.merged_calibration(old, choices, definition)
    assert new["light_sources"] == old["light_sources"]
    assert new["roi"] == {"leaf": [9, 14, 11, 20], "card": [3, 6, 25, 29], "wet_ref": None}
    d = new["roi_definition"]
    assert d["previous_roi"] == {"leaf": [1, 4, 1, 4]}
    assert d["typed"]["leaf"] == [8, 15, 10, 21] and d["n_pure_px"]["card"] == 12
    assert d["working_distance_mm"] == 150.0 and d["erode_px"] == 1
    assert d["pixel_footprint_mm"]["horizontal"] == pytest.approx(4.88, abs=0.01)
    assert old["roi"] == {"leaf": [1, 4, 1, 4]}                         # input not changed
    json.dumps(new)                                                     # serialisable


def test_distance_mismatch(cfg):
    cal = {"roi_definition": {"working_distance_mm": 150.0}}
    assert rd.distance_mismatch(cal, 152.0, cfg) is None
    assert "150" in rd.distance_mismatch(cal, 200.0, cfg)
    assert rd.distance_mismatch({}, 200.0, cfg) is None


# ---------------------------------------------------------------- recomputation

def test_roi_columns_and_recompute_table(cfg):
    frames = _frames(4)
    frames[:, 9:14, 11:20] -= 2.0                                       # cooler leaf
    rects = {"leaf": (9, 14, 11, 20), "card": None, "wet_ref": (0, 2, 0, 2)}
    cols = rd.roi_columns(frames[0], rects, cfg)
    assert cols["leaf_temp_c"] == pytest.approx(18.0) and cols["leaf_n_px"] == 45
    assert cols["card_temp_c"] is None and cols["card_n_px"] is None
    assert cols["wet_ref_n_px"] == 4
    table = rd.recompute_roi_table(frames, rects, cfg)
    assert list(table.columns) == ["thermal_frame_idx", *rd.ROI_COLUMNS]
    assert table["thermal_frame_idx"].tolist() == [0, 1, 2, 3]
    assert np.allclose(table["leaf_temp_c"], [18.0, 19.0, 20.0, 21.0])


def test_too_small_roi_gives_blank_temperature(cfg):
    cols = rd.roi_columns(_frames(1)[0], {"leaf": (0, 1, 0, 2), "card": None, "wet_ref": None}, cfg)
    assert cols["leaf_temp_c"] is None and cols["leaf_n_px"] == 2


# ---------------------------------------------------------------- PNG

def test_grid_and_overlay_png(tmp_path, cfg):
    frame = _frames(1)[0]
    p = rd.save_roi_png(frame, tmp_path / "grid.png", cfg, title="test")
    assert p.is_file() and p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    choices = {"leaf": rd.check_roi("leaf", (8, 15, 10, 21), cfg),
               "card": rd.check_roi("card", None, cfg, pure=(3, 6, 25, 29)),
               "wet_ref": rd.check_roi("wet_ref", None, cfg)}
    p2 = rd.save_roi_png(frame, tmp_path / "overlay.png", cfg, choices=choices, title="overlay")
    assert p2.stat().st_size > 0
