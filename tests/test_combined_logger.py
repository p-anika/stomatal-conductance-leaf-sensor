"""Tests for acquisition/combined_logger.py (T7.2). Laptop only: --simulate, fake clock, tmp_path.

A fake clock replaces time.sleep / time.monotonic / datetime.now, so a simulated 10-minute
session (120 rows at 5 s) runs in about a second. data/raw of the repository is never touched.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from acquisition import combined_logger as cl
from acquisition.camera_capture import NullCamera
from acquisition.sensors import build_sensors
from processing.config import load_config
from processing.data_io import MANIFEST_FIELDS, SENSOR_LOG_COLUMNS, load_session

REPO_ROOT = Path(__file__).resolve().parent.parent
TZ = timezone(timedelta(hours=-6))
START = datetime(2026, 11, 11, 10, 0, 0, tzinfo=TZ)


@pytest.fixture
def cfg():
    return load_config(REPO_ROOT / "config.yaml")


class FakeClock:
    """monotonic() starts at 1000 s; sleep(s) advances it; now() follows it from START."""

    def __init__(self, start: datetime = START, interrupt_after: int | None = None):
        self.t = 1000.0
        self.start = start
        self.sleeps = 0
        self.interrupt_after = interrupt_after

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps += 1
        if self.interrupt_after is not None and self.sleeps > self.interrupt_after:
            raise KeyboardInterrupt
        self.t += max(s, 0.0)

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.t - 1000.0)


def deps(clock: FakeClock, ntp=None, run_cmd=None, build=build_sensors) -> cl.Deps:
    return cl.Deps(now=clock.now, monotonic=clock.monotonic, sleep=clock.sleep,
                   ntp=lambda: ntp, run_cmd=run_cmd or (lambda cmd: None), build_sensors=build)


def always_simulated(cfg, simulate=False, **kw):
    """Stand-in for real sensors so a non --simulate run (which prompts for the time) works on a laptop."""
    return build_sensors(cfg, simulate=True, **kw)


def answers(**kw) -> dict[str, str]:
    base = dict(plant_id="HK-03", genotype="Houjaku_Kuwazu", water_treatment="well_watered",
                reproductive_stage="R2", block="1", position="Bench A-3",
                leaf_position="Top Trifoliate", light_source="led_lamp",
                lamp_distance_mm="300", window_blocked="yes", acclimation_minutes="35",
                fan_state="low", working_distance_mm="200", incidence_angle_deg="10",
                card_angle_deg="10", lamp_angle_deg="0", lamp_to_card_mm="310",
                background="neutral_matte", card_id="card01", dry_reference_type="card",
                wet_reference_present="true", operator="AP", porometer_gs_mol="",
                notes="logger test")
    base.update(kw)
    return base


def argv(tmp_path: Path, *extra: str, **kw) -> list[str]:
    out: list[str] = []
    for k, v in answers(**kw).items():
        out += ["--" + k.replace("_", "-"), v]
    return out + ["--root", str(tmp_path), "--calibration", str(tmp_path / "no_calibration.json"),
                  *extra]


def no_input(prompt: str) -> str:
    raise AssertionError(f"unexpected prompt: {prompt}")


def only_session(tmp_path: Path) -> Path:
    dirs = [p for p in (tmp_path / "data" / "raw").iterdir() if p.is_dir()]
    assert len(dirs) == 1
    return dirs[0]


# ---------------------------------------------------------------- end to end (done-when, laptop half)

def test_simulated_10_minute_session_produces_every_file(tmp_path, cfg):
    clock = FakeClock()
    code = cl.main(argv(tmp_path, "--simulate", "--max-samples", "120"), input_fn=no_input,
                   deps=deps(clock))
    assert code == 0
    folder = only_session(tmp_path)
    for name in ("session.json", "sensor_log.csv", "events.csv", "run_manifest.json",
                 "thermal_frames.f32", "logger.log"):
        assert (folder / name).is_file(), name
    assert (tmp_path / "data" / "raw" / "session_metadata.csv").is_file()

    s = load_session(folder.name, raw_dir=tmp_path / "data" / "raw")
    assert s.synthetic is True
    assert len(s.sensor) == 120
    assert list(pd.read_csv(folder / "sensor_log.csv", nrows=0).columns) == list(SENSOR_LOG_COLUMNS)
    assert list(s.sensor["thermal_frame_idx"]) == list(range(120))
    gaps = s.sensor["timestamp_iso"].diff().dropna().dt.total_seconds()
    assert np.allclose(gaps, cfg["acquisition"]["log_interval_sec"])

    frames = np.fromfile(folder / "thermal_frames.f32", dtype="<f4").reshape(-1, 24, 32)
    assert frames.shape[0] == 120
    assert (folder / "thermal_frames.f32").stat().st_size == 120 * 768 * 4
    sim = cfg["sensors"]["simulated"]
    assert s.sensor["leaf_temp_c"].mean() == pytest.approx(sim["air_temp_c"] + sim["leaf_offset_c"], abs=0.1)
    assert s.sensor["card_temp_c"].mean() == pytest.approx(sim["air_temp_c"] + sim["card_offset_c"], abs=0.1)
    assert s.sensor["wet_ref_temp_c"].isna().all()                 # no wet-reference block in simulation
    assert s.sensor["wind_ms"].isna().all() and (s.sensor["wind_source"] == "").all()   # FS3000 disabled
    assert (s.sensor["image_file"] == "").all()                    # NullCamera
    assert (s.sensor["qc_flags"] == "").all()

    m = s.manifest
    assert all(k in m for k in MANIFEST_FIELDS)
    assert m["n_samples"] == 120 and m["end_iso"]
    assert m["clock_status"] == "unsynced" and m["clock_offset_s"] is None
    assert "clock_unsynced" in m["session_flags"]
    assert m["stop_reason"] == "max_samples"
    assert m["config_snapshot"] == json.loads(json.dumps(cfg, default=str))   # dates become text
    assert m["calibration_sha256"] == ""
    assert m["sensor_settings"]["simulate"] is True
    assert m["sensor_settings"]["roi_source"] == {"leaf": "simulated_blocks", "card": "simulated_blocks",
                                                  "wet_ref": "none"}
    meta = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"]["leaf"] == cfg["sensors"]["simulated"]["leaf_block"]      # ROIs used, per session
    assert m["sensor_settings"]["roi"] == meta["roi"]
    assert s.sensor["timestamp_corrected_iso"].isna().all()


def test_frame_file_matches_row_statistics(tmp_path):
    cl.main(argv(tmp_path, "--simulate", "--max-samples", "5"), input_fn=no_input, deps=deps(FakeClock()))
    folder = only_session(tmp_path)
    frames = np.fromfile(folder / "thermal_frames.f32", dtype="<f4").reshape(-1, 24, 32)
    log = pd.read_csv(folder / "sensor_log.csv")
    for _, row in log.iterrows():
        f = frames[int(row["thermal_frame_idx"])]
        assert row["thermal_mean_c"] == pytest.approx(float(f.mean()), abs=1e-3)
        assert row["thermal_max_c"] == pytest.approx(float(f.max()), abs=1e-3)


def test_ctrl_c_flushes_and_finalizes_manifest(tmp_path):
    clock = FakeClock(interrupt_after=7)
    code = cl.main(argv(tmp_path, "--simulate"), input_fn=no_input, deps=deps(clock))
    assert code == 0
    folder = only_session(tmp_path)
    m = json.loads((folder / "run_manifest.json").read_text(encoding="utf-8"))
    log = pd.read_csv(folder / "sensor_log.csv")
    assert m["stop_reason"] == "ctrl_c"
    assert m["n_samples"] == len(log) == 8
    assert (folder / "thermal_frames.f32").stat().st_size == 8 * 3072
    assert m["end_iso"]


def test_help_exits_cleanly():
    with pytest.raises(SystemExit) as e:
        cl.main(["--help"])
    assert e.value.code == 0


def test_module_imports_no_hardware_library():
    code = ("import sys, acquisition.combined_logger; "
            "print(any(m == 'board' or m.startswith(('adafruit', 'picamera2', 'smbus2', 'RPi')) "
            "for m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


# ---------------------------------------------------------------- clock (B14 minimum + owner rule 2026-11-11)

def clock_cfg(cfg, tmp_path, last_start: str | None = None):
    csv_path = tmp_path / "session_metadata.csv"
    if last_start is not None:
        pd.DataFrame({"session_id": ["x"], "timestamp_start": [last_start]}).to_csv(csv_path, index=False)
    return csv_path


def test_clock_synced(cfg, tmp_path):
    c = cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=False, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=True), input_fn=no_input)
    assert (c.status, c.offset_s, c.flags) == ("ntp_synced", 0.0, ())


def test_clock_refuses_before_min_valid_date(cfg, tmp_path):
    early = FakeClock(start=datetime(2026, 1, 1, 9, 0, tzinfo=TZ))
    with pytest.raises(cl.ClockRefused, match="min_valid_date"):
        cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=True, allow_unsynced=False,
                         deps=deps(early, ntp=True), input_fn=no_input)


def test_clock_refuses_before_last_session(cfg, tmp_path):
    path = clock_cfg(cfg, tmp_path, last_start="2026-11-12T08:00:00-06:00")
    with pytest.raises(cl.ClockRefused, match="last session"):
        cl.resolve_clock(cfg, path, simulate=True, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=True), input_fn=no_input)


def test_allow_flag_overrides_clearly_wrong_time(cfg, tmp_path):
    path = clock_cfg(cfg, tmp_path, last_start="2026-11-12T08:00:00-06:00")
    c = cl.resolve_clock(cfg, path, simulate=True, allow_unsynced=True,
                         deps=deps(FakeClock(), ntp=True), input_fn=no_input)
    assert c.status == "ntp_synced" and "clock_check_overridden" in c.flags


def test_unsynced_typed_time_gives_offset(cfg, tmp_path):
    typed = iter(["not a time", "2026-11-11 10:00:30"])
    c = cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=False, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=False), input_fn=lambda p: next(typed))
    assert c.status == "manual_offset"
    assert c.offset_s == pytest.approx(30.0)
    assert c.flags == ("clock_unsynced",)


def test_unsynced_blank_refuses_without_flag(cfg, tmp_path):
    with pytest.raises(cl.ClockRefused, match="allow-unsynced-clock"):
        cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=False, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=False), input_fn=lambda p: "")


def test_unsynced_blank_allowed_with_flag(cfg, tmp_path):
    c = cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=False, allow_unsynced=True,
                         deps=deps(FakeClock(), ntp=None), input_fn=lambda p: "")
    assert (c.status, c.offset_s, c.flags) == ("unsynced", None, ("clock_unsynced",))


def test_typed_time_before_min_date_is_refused(cfg, tmp_path):
    with pytest.raises(cl.ClockRefused, match="typed"):
        cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=False, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=False), input_fn=lambda p: "2025-11-11 10:00:00")


def test_simulate_skips_the_prompt(cfg, tmp_path):
    c = cl.resolve_clock(cfg, clock_cfg(cfg, tmp_path), simulate=True, allow_unsynced=False,
                         deps=deps(FakeClock(), ntp=None), input_fn=no_input)
    assert (c.status, c.offset_s) == ("unsynced", None)


def test_typed_offset_fills_corrected_timestamps(tmp_path):
    typed = iter(["2026-11-11 10:00:30"])
    answers_iter = lambda p: next(typed)                          # noqa: E731
    code = cl.main(argv(tmp_path, "--max-samples", "3", "--roi-leaf", "8-15,10-19", "--roi-card", "2-5,24-29"),
                   input_fn=answers_iter, deps=deps(FakeClock(), ntp=False, build=always_simulated))
    assert code == 0
    s = load_session(only_session(tmp_path).name, raw_dir=tmp_path / "data" / "raw")
    lag = (s.sensor["timestamp_corrected_iso"] - s.sensor["timestamp_iso"]).dt.total_seconds()
    assert np.allclose(lag, 30.0)
    assert s.manifest["clock_status"] == "manual_offset"
    assert s.manifest["clock_offset_s"] == pytest.approx(30.0)


def test_refused_clock_writes_nothing(tmp_path):
    early = FakeClock(start=datetime(2026, 1, 1, 9, 0, tzinfo=TZ))
    code = cl.main(argv(tmp_path, "--simulate", "--max-samples", "3"), input_fn=no_input,
                   deps=deps(early, ntp=True))
    assert code == 2
    assert not (tmp_path / "data").exists()


# ---------------------------------------------------------------- ROIs

def test_roi_from_calibration(cfg):
    rois, source = cl.roi_rects({"roi": {"leaf": [8, 16, 10, 20]}}, cfg, simulate=False)
    assert source == "calibration"
    assert rois["leaf"] == (8, 16, 10, 20) and rois["card"] is None and rois["wet_ref"] is None


def test_bad_roi_is_a_clear_error(cfg):
    with pytest.raises(ValueError, match="roi.card"):
        cl.roi_rects({"roi": {"card": [5, 2, 0, 4]}}, cfg, simulate=False)


def test_no_roi_and_no_simulation(cfg):
    rois, source = cl.roi_rects({}, cfg, simulate=False)
    assert source == "none" and all(v is None for v in rois.values())


def test_simulation_uses_config_blocks(cfg):
    rois, source = cl.roi_rects({}, cfg, simulate=True)
    assert source == "simulated_blocks"
    assert rois["leaf"] == tuple(cfg["sensors"]["simulated"]["leaf_block"])


# ---------------------------------------------------------------- thermal file

def test_thermal_writer_format_and_fsync(tmp_path):
    calls = []
    w = cl.ThermalWriter(tmp_path / "thermal_frames.f32", fsync_every=12, fsync_fn=lambda fd: calls.append(fd))
    frames = [np.full((24, 32), float(i) + 0.5) for i in range(25)]
    idx = [w.append(f) for f in frames]
    assert idx == list(range(25))
    assert len(calls) == 2                       # after frames 12 and 24
    w.close()
    assert len(calls) == 3
    back = np.fromfile(tmp_path / "thermal_frames.f32", dtype="<f4").reshape(-1, 24, 32)
    assert np.array_equal(back, np.stack(frames).astype("<f4"))


def test_thermal_writer_rejects_wrong_shape(tmp_path):
    w = cl.ThermalWriter(tmp_path / "t.f32", fsync_every=12)
    with pytest.raises(ValueError, match="24 x 32"):
        w.append(np.zeros((32, 24)))
    w.close()


# ---------------------------------------------------------------- rows and flags

def test_row_flags_for_status_and_range(cfg):
    from acquisition.sensors import Bme280Reading, ThermalFrame, Tsl2591Reading, WindReading
    sensors = build_sensors(cfg, simulate=True)
    row = cl.make_row(cfg, "S1", START, None, 1000.0,
                      Bme280Reading(60.0, 50.0, 995.0, "ok"),
                      Tsl2591Reading(status="overflow"),
                      ThermalFrame(status="read_error"), None, WindReading(),
                      sensors, {"leaf": None, "card": None, "wet_ref": None}, "")
    flags = row["qc_flags"].split(";")
    assert "range_air_temp_c" in flags
    assert "sensor_overflow" in flags
    assert "mlx90640_read_error" in flags
    assert row["thermal_frame_idx"] == "" and row["leaf_temp_c"] == ""
    assert list(row) == list(SENSOR_LOG_COLUMNS)


def test_camera_called_every_photo_interval(tmp_path, cfg):
    class RecordingCamera(NullCamera):
        def __init__(self):
            self.times = []

        def capture(self, session_dir, timestamp, label="leaf"):
            self.times.append(timestamp)
            return f"images/{len(self.times)}.jpg"

    sensors = build_sensors(cfg, simulate=True)
    sensors.camera = RecordingCamera()
    clock = FakeClock()
    rois, _ = cl.roi_rects({}, cfg, simulate=True)
    res = cl.run_logger(tmp_path, "S1", sensors, cfg, rois, cl.ClockResult("ntp_synced", 0.0, ()),
                        deps(clock), max_samples=25)
    assert res.n_samples == 25 and res.stop_reason == "max_samples"
    assert len(sensors.camera.times) == 3        # t = 0, 60, 120 s at 5 s per row
    log = pd.read_csv(tmp_path / "sensor_log.csv", keep_default_na=False)
    assert list(log.index[log["image_file"] != ""]) == [0, 12, 24]


def test_fs3000_retries_are_logged(tmp_path, cfg, caplog):
    from acquisition.sensors import WindReading

    class RetryingWind:
        def read(self):
            return WindReading(1.0, 1000.0, "ok", attempts=3)

    sensors = build_sensors(cfg, simulate=True)
    sensors.fs3000 = RetryingWind()
    rois, _ = cl.roi_rects({}, cfg, simulate=True)
    with caplog.at_level("WARNING", logger=cl.logger.name):
        cl.run_logger(tmp_path, "S1", sensors, cfg, rois, cl.ClockResult("ntp_synced", 0.0, ()),
                      deps(FakeClock()), max_samples=2)
    msgs = [r.getMessage() for r in caplog.records if "FS3000" in r.getMessage()]
    assert len(msgs) == 2 and "3 attempts" in msgs[0]
    log = pd.read_csv(tmp_path / "sensor_log.csv", keep_default_na=False)
    assert list(log["wind_attempts"]) == [3, 3] and list(log["thermal_attempts"]) == [1, 1]
    assert all("fs3000_retried" in f.split(";") for f in log["qc_flags"])


def test_attempt_columns_in_row(cfg):
    from acquisition.sensors import Bme280Reading, ThermalFrame, Tsl2591Reading, WindReading
    sensors = build_sensors(cfg, simulate=True)
    frame = np.full((24, 32), 22.0)
    row = cl.make_row(cfg, "S1", START, None, 1000.0, Bme280Reading(22.0, 50.0, 995.0, "ok"),
                      Tsl2591Reading(status="ok"), ThermalFrame(frame, "ok", 2, attempts=3), 0,
                      WindReading(), sensors, {"leaf": None, "card": None, "wet_ref": None}, "")
    assert row["thermal_attempts"] == "3" and row["wind_attempts"] == ""   # wind sensor off
    assert "mlx90640_retried" in row["qc_flags"].split(";")


def test_reverse_flow_row_is_flagged(cfg):
    from acquisition.sensors import Bme280Reading, ThermalFrame, Tsl2591Reading, WindReading
    sensors = build_sensors(cfg, simulate=True)
    sensors.fs3000 = object()                          # anything but a Null sensor counts as wind on
    row = cl.make_row(cfg, "S1", START, None, 1000.0, Bme280Reading(22.0, 50.0, 995.0, "ok"),
                      Tsl2591Reading(status="ok"), ThermalFrame(status="read_error"), None,
                      WindReading(float("nan"), 204.0, "reverse_or_below_zero", attempts=1),
                      sensors, {"leaf": None, "card": None, "wet_ref": None}, "")
    assert row["wind_status"] == "reverse_or_below_zero" and row["wind_raw"] == "204"
    assert row["wind_ms"] == ""
    assert "fs3000_reverse_or_below_zero" in row["qc_flags"].split(";")


def test_manifest_fields_and_git(tmp_path, cfg):
    def run_cmd(cmd):
        return {"git": "abc123", "vcgencmd": "throttled=0x0"}.get(cmd[0])
    m = cl.build_manifest("S1", START, cl.ClockResult("ntp_synced", 0.0, ()), cfg,
                          tmp_path / "missing.json", {"simulate": False}, run_cmd)
    assert all(k in m for k in MANIFEST_FIELDS)
    assert m["git_commit"] == "abc123"
    assert m["throttled_flags"] == {"start": "throttled=0x0", "end": None}
    assert m["end_iso"] is None and m["n_samples"] == 0
    assert "numpy" in m["package_versions"]


# ---------------------------------------------------------------- per-session ROIs (T7.4, owner change 2026-12-28)

def write_cal(tmp_path: Path) -> Path:
    path = tmp_path / "cal.json"
    path.write_text(json.dumps({
        "roi": {"leaf": [9, 15, 11, 19], "card": [3, 5, 25, 29], "wet_ref": [19, 22, 3, 6]},
        "roi_definition": {"typed": {"leaf": [8, 16, 10, 20], "card": [2, 6, 24, 30], "wet_ref": [18, 23, 2, 7]},
                           "working_distance_mm": 200.0}}), encoding="utf-8")
    return path


class Responder:
    """Answers prompts by their first words; records every prompt seen."""

    def __init__(self, **replies: list[str]):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.seen: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.seen.append(prompt)
        for key, answers in self.replies.items():
            if prompt.lower().startswith(key) and answers:
                return answers.pop(0)
        raise AssertionError(f"unexpected prompt: {prompt}")


def run_real(tmp_path: Path, responder, *extra: str, **kw) -> int:
    """A non --simulate run on a laptop: simulated sensors stand in for the real ones."""
    return cl.main(argv(tmp_path, "--max-samples", "3", "--calibration", str(write_cal(tmp_path)), *extra, **kw),
                   input_fn=responder, deps=deps(FakeClock(), ntp=True, build=always_simulated))


def sessions(tmp_path: Path) -> list[Path]:
    return sorted(p for p in (tmp_path / "data" / "raw").iterdir() if p.is_dir())


def test_enter_keeps_calibration_rois_and_files_are_saved(tmp_path, cfg):
    r = Responder(leaf=[""], card=[""])
    assert run_real(tmp_path, r) == 0
    folder = only_session(tmp_path)
    meta = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"] == {"leaf": [9, 15, 11, 19], "card": [3, 5, 25, 29], "wet_ref": [19, 22, 3, 6]}
    assert meta["roi_typed"]["leaf"] == [8, 16, 10, 20]
    assert meta["roi_source"] == {"leaf": "calibration", "card": "calibration", "wet_ref": "calibration"}
    assert meta["roi_n_pure_px"] == {"leaf": 48, "card": 8, "wet_ref": 9}
    manifest = json.loads((folder / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["sensor_settings"]["roi"] == meta["roi"]
    log = pd.read_csv(folder / "sensor_log.csv")
    assert log["leaf_n_px"].between(40, 48).all()         # 48 pure pixels minus any MAD-trimmed outliers
    assert (folder / "roi_overlay.png").is_file()
    assert (folder / "roi_preview_frame.f32").stat().st_size == 768 * 4
    assert (tmp_path / "data" / "processed" / "roi_preview" / "roi_frame_latest.png").is_file()


def test_typed_leaf_overrides_and_small_roi_warns(tmp_path, capsys):
    r = Responder(leaf=["9-10,11-12", "8-11,10-14"], card=[""])       # first: too small, asked again
    assert run_real(tmp_path, r) == 0
    out = capsys.readouterr().out
    assert "too small" in out and "WARNING" in out                     # pure 2 x 3 = 6 < 2 x 6
    meta = json.loads((only_session(tmp_path) / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"]["leaf"] == [9, 11, 11, 14] and meta["roi_source"]["leaf"] == "typed"
    assert "6 pure pixels" in out


def test_same_card_is_not_asked_again_and_leaf_defaults_to_previous(tmp_path):
    assert run_real(tmp_path, Responder(leaf=["8-15,12-19"], card=["2-5,23-29"])) == 0
    r = Responder(leaf=[""])                                          # no card prompt this time
    assert run_real(tmp_path, r, plant_id="HK-04") == 0
    assert not any(p.lower().startswith("card") for p in r.seen)
    assert "rows 8-15, cols 12-19" in r.seen[0]                        # previous session's leaf shown
    second = [p for p in sessions(tmp_path) if p.name.startswith("HK-04")][0]
    meta = json.loads((second / "session.json").read_text(encoding="utf-8"))
    assert meta["roi_source"]["card"] == "previous_session_same_card"
    assert meta["roi_source"]["leaf"] == "previous_session"
    assert meta["roi"]["card"] == [3, 5, 24, 29]


def test_new_card_id_asks_for_the_card(tmp_path):
    assert run_real(tmp_path, Responder(leaf=[""], card=[""])) == 0
    r = Responder(leaf=[""], card=[""])
    assert run_real(tmp_path, r, plant_id="HK-04", card_id="card02") == 0
    assert any(p.lower().startswith("card") for p in r.seen)


def test_flags_skip_prompts(tmp_path):
    assert run_real(tmp_path, Responder(), "--roi-leaf", "8-15,10-19", "--roi-card", "none") == 0
    meta = json.loads((only_session(tmp_path) / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"]["leaf"] == [9, 15, 11, 19] and meta["roi"]["card"] is None
    assert meta["roi_source"]["leaf"] == "flag"


def test_too_small_flag_refuses_and_writes_no_session(tmp_path):
    assert run_real(tmp_path, Responder(), "--roi-leaf", "8-9,10-11", "--roi-card", "none") == 2
    assert not (tmp_path / "data" / "raw").exists() or sessions(tmp_path) == []


def test_no_wet_reference_present_means_no_wet_roi(tmp_path):
    assert run_real(tmp_path, Responder(leaf=[""], card=[""]), wet_reference_present="false") == 0
    meta = json.loads((only_session(tmp_path) / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"]["wet_ref"] is None and meta["roi_source"]["wet_ref"] == "no_wet_reference"


def test_working_distance_change_is_warned(tmp_path, caplog):
    assert run_real(tmp_path, Responder(leaf=[""], card=[""]), working_distance_mm="150") == 0
    assert "working distance" in caplog.text and "200" in caplog.text


def test_simulate_takes_roi_flags_without_prompting(tmp_path):
    code = cl.main(argv(tmp_path, "--simulate", "--max-samples", "2", "--roi-leaf", "9-13,12-17"),
                   input_fn=no_input, deps=deps(FakeClock()))
    assert code == 0
    meta = json.loads((only_session(tmp_path) / "session.json").read_text(encoding="utf-8"))
    assert meta["roi"]["leaf"] == [10, 13, 13, 17] and meta["roi_source"]["card"] == "simulated_blocks"
