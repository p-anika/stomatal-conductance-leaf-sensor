"""FS3000 check on the Pi: read the same moment with our raw datasheet decoder and with SparkFun's
library, and print both. [PI]

Run from the repository folder (no PYTHONPATH needed):
    .venv/bin/python hardware_tests/test_fs3000.py

The FS3000 is on its own I2C bus, sensors.fs3000.i2c_bus (3, dtoverlay=i2c3), because the TSL2591
also answers at 0x28 (decision_log 2026-12-22). Each line is ONE read with no retry, so failures
show up here; the logger itself retries (sensors.fs3000.max_retries). An I2C error on one line is
printed and the script goes on. The SparkFun module name (qwiic_fs3000) worked on the Pi on
2026-12-22; how to point it at bus 3 (qwiic_i2c.getI2CDriver(iBus=...)) is UNVERIFIED, so the
script says which bus the library used. Not a pytest file (hardware_tests/ is not collected).
"""
import sys
import time
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))          # so "acquisition" imports when run as a script

import yaml  # noqa: E402

from acquisition.sensors import Fs3000Sensor, fs3000_checksum_ok, fs3000_count, fs3000_decode  # noqa: E402

N_LINES = 10

cfg = yaml.safe_load(open(REPO_ROOT / "config.yaml", encoding="utf-8"))
f3 = cfg["sensors"]["fs3000"]
f3["enabled"] = True
bus = int(f3["i2c_bus"])
print(f"FS3000 on I2C bus {bus}, address {int(cfg['sensors']['fs3000_i2c_address']):#04x}")
raw = Fs3000Sensor(cfg)
table, margin = raw.table, raw.margin_counts

lib = None
try:
    import qwiic_fs3000
    cls = next(getattr(qwiic_fs3000, n) for n in dir(qwiic_fs3000) if n.lower().startswith("qwiicfs3000"))
    try:
        import qwiic_i2c
        lib = cls(i2c_driver=qwiic_i2c.getI2CDriver(iBus=bus))           # UNVERIFIED keyword
        print(f"library on bus {bus}")
    except Exception as e:                                               # noqa: BLE001 - diagnostic script
        lib = cls()
        print(f"library could not be pointed at bus {bus} ({e}); it uses its default bus (probably 1)")
    if hasattr(lib, "begin"):
        lib.begin()
    for name in ("set_range", "setRange"):
        if hasattr(lib, name):
            rng = next((getattr(lib, a) for a in dir(lib) if "RANGE_7" in a), None)
            if rng is not None:
                getattr(lib, name)(rng)                                  # FS3000-1005: 0-7 m/s range
            break
    print("library found:", cls.__name__, "methods:", [m for m in dir(lib) if "read" in m.lower()])
except Exception as e:                                                   # noqa: BLE001 - diagnostic script
    lib = None
    print("SparkFun library not usable:", e)

statuses: Counter = Counter()
for i in range(N_LINES):
    try:
        b = bytes(raw.raw_reader())
    except OSError as e:
        statuses["i2c_error"] += 1
        print(f"I2C error: {e}  (check the bus-{bus} wiring; see docs/pi_first_run_checklist.md)")
        time.sleep(1.0)
        continue
    r = fs3000_decode(b, table, margin)
    statuses[r.status] += 1
    line = (f"raw decoder: {r.wind_ms:.2f} m/s (count {r.wind_raw:.0f}, {r.status}) | bytes {b.hex(' ')} "
            f"checksum_ok={fs3000_checksum_ok(b)} count={fs3000_count(b)}")
    if lib is not None:
        try:
            for name in ("read_meters_per_second", "readMetersPerSecond", "read_mps"):
                if hasattr(lib, name):
                    line += f" | library {name}: {getattr(lib, name)():.2f} m/s"
                    break
            for name in ("read_raw", "readRaw"):
                if hasattr(lib, name):
                    line += f" raw {getattr(lib, name)()}"
                    break
        except OSError as e:
            line += f" | library I2C error: {e}"
    print(line)
    time.sleep(1.0)

print("summary:", dict(statuses))
