# Thermal ROIs (T7.4): hardware guide

Code: `calibration/define_thermal_rois.py` and the session-start step of
`acquisition/combined_logger.py`. Tested on the laptop with saved and simulated frames. **Every Pi
step below is untested** until you paste the output back.

Background, in plain language: `docs/explainers/define_thermal_rois.md`.

## Parts needed
- The Pi with the MLX90640 working (it passed `hardware_tests/test_mlx90640.py`), the repository
  pulled, and matplotlib installed: `sudo apt install -y python3-matplotlib`.
- The leaf holder, dry reference card and wet reference in their measuring positions.
- **Wet reference at least about 40 × 40 mm.** At 150 mm that is about 8 × 10 pixels, which leaves
  about 35 pure pixels after the edge ring is removed. A 30 mm patch at 200 mm leaves fewer than the
  6-pixel minimum.
- For the warm-object test: a mug of warm tap water (about 40–50 °C, not boiling), or better a small
  flat zip bag of warm water that you can lay where the leaf goes.
- A ruler, to measure the working distance (thermal camera lens to leaf) in mm.
- Optional, for the field-of-view check: a flat warm object of known width, such as the zip bag laid
  flat with its width measured.
- The laptop, to look at the PNGs (copy them with `scp`).

## Setup and wiring (with pin names)
Wiring is unchanged from `docs/hardware/sensors.md`: pin 1 (or 17) 3.3 V, pin 3 SDA (GPIO2), pin 5
SCL (GPIO3), pin 6 GND.

**Working distance.** Pick it before defining ROIs, because the ROIs are only right for that
distance.

| Distance | Pixel size (horizontal × vertical) | Whole view | 3–5 cm seedling leaflet |
|---|---|---|---|
| 200 mm | 6.5 × 5.3 mm | 208 × 126 mm | only about 5–8 px wide: too few pure pixels |
| 150 mm | 4.9 × 3.9 mm | 156 × 95 mm | 6–10 px wide |
| 130 mm | 4.2 × 3.4 mm | 135 × 82 mm | 7–12 px wide |
| 120 mm | 3.9 × 3.2 mm | 125 × 76 mm | 8–13 px wide |

**Recommended: about 120–150 mm.** The camera's minimum focus is about 100 mm, so do not go closer.
Check that the leaf, the card and the 40 × 40 mm wet reference all fit in the view, with a gap of at
least 2 pixels (about 10 mm) between them and the frame edge. These sizes assume the 55° × 35° field
of view from the product listing, which is not yet confirmed (step 5 below).

**Choose ROIs by where things are, never by which pixels look hot or cold.** The temperatures on the
picture help you find edges. They must not decide which leaf pixels count.

## Commands to run on the Pi
Run everything from `~/stomatal-conductance-leaf-sensor`.

1. **Labeled picture of the live frame** (mean of 10 frames):
   ```
   .venv/bin/python -m calibration.define_thermal_rois --live --png-only
   ```
   It prints the PNG path. On the laptop, copy the picture over (put your user and Pi names in):
   ```
   scp <user>@<pi>:~/stomatal-conductance-leaf-sensor/calibration/roi_images/roi_frame_*.png .
   ```
2. **Define the calibration ROIs.** Read the ranges off the picture. They are inclusive, rows first:
   `8-15,10-19` means rows 8 to 15 and columns 10 to 19. Type a rectangle that lies **inside** each
   object; the tool then removes one more edge ring.
   ```
   .venv/bin/python -m calibration.define_thermal_rois --live --roi-leaf 8-15,10-19 --roi-card 2-5,24-29 --roi-wet 17-23,2-8 --working-distance-mm 150
   ```
   You can leave out any `--roi-…` flag and type the value at the prompt instead. It prints:
   - each ROI with its pure-pixel count;
   - each ROI's mean temperature;
   - the pixel footprint at your distance;
   - the overlay PNG path.

   Copy the overlay over with `scp` and check it by eye: the solid boxes must sit fully inside the
   leaf, the card and the wet patch.

   **Laptop alternative.** Copy a BENCHTEST session folder to the laptop's `data/raw/`, then run:
   ```
   .venv\Scripts\python -m calibration.define_thermal_rois --session <session_id> --frames 0:10
   ```
3. **Warm-object test** (the done-when check). Do this with the leaf holder empty.
   1. Run this with nothing warm in view and note the printed means:
      ```
      .venv/bin/python -m calibration.define_thermal_rois --live --overlay
      ```
   2. Put the warm bag or mug **at the leaf position**, at the leaf's distance, and run the same
      command. Only the **leaf** mean should jump (by several °C); the card and wet means should stay
      within about 0.3 °C of step 1.
   3. Move it to the **card** position and run again: only **card** jumps. Then the **wet
      reference** position: only **wet_ref** jumps.
   4. Copy the three overlay PNGs over. On each, the warm patch should cover the solid box of that
      ROI.
   5. **Edge blur.** In the overlay with per-pixel temperatures, look across the edge of the warm
      object. Count the pixels that are part-way between background and full warm temperature. If
      there is **more than one** such pixel, tell me: `acquisition.roi_erode_px` should go from 1 to
      2, which is a logged config change.
4. **Start a real session.** The logger now saves `data/processed/roi_preview/roi_frame_latest.png`
   with the current ROIs drawn on it. It then asks:
   ```
   Leaf ROI [rows 8-15, cols 10-19 from previous_session]  Enter = keep, or type rows,cols like 8-14,10-20, or none:
   ```
   Copy the PNG over, check it, then press Enter or type new ranges. The card is asked for only when
   `card_id` differs from the previous session. To skip the questions:
   ```
   .venv/bin/python -m acquisition.combined_logger --roi-leaf 8-15,10-19 --roi-card 2-5,24-29 ...
   ```
5. **Optional field-of-view check** (the spec asks to confirm the 55° × 35° at T7.4). Lay the flat
   warm bag of measured width W mm at distance d mm and count its width n in pixels. Count a pixel if
   it is more than halfway between the background and the warm temperature.
   - Measured footprint: W / n mm per pixel.
   - Expected at 150 mm: 4.88 mm horizontal.
   - Field of view: hfov = 2 × atan(32 × (W / n) / (2 d)).

   For example, W = 80 mm and n = 16.4 px at d = 150 mm give 4.88 mm per pixel and hfov = 55°. Send
   me W, n and d; a change to `hfov_deg` is a logged config change.
6. **Recompute an older session** with the new ROIs (laptop or Pi; raw files are only read):
   ```
   .venv/bin/python -m calibration.define_thermal_rois --recompute <session_id>
   ```
   Output: `data/processed/<session_id>/roi_temps_recomputed.csv` and `.json`. It uses:
   - the session's own ROIs if it has them;
   - otherwise calibration.json (every session logged before this change);
   - `--roi-leaf` and the other flags override both.

   Only do this if the camera, leaf and card had not moved since the ROI was defined.

## What a good result looks like
- The printed count for each ROI is at least 12 pure pixels, with no WARNING lines.
- The overlay shows each solid box fully inside its object, with the dashed box around it.
- In the warm-object test only the ROI at the warm object's position jumps.
- `calibration/calibration.json` has `roi` and `roi_definition`, with your date, distance and source.
- After a real session start, `data/raw/<session>/session.json` has `roi`, `roi_typed` and
  `roi_source`, and the session folder has `roi_overlay.png` and `roi_preview_frame.f32`.

## What failure looks like, and the first thing to check
- **`cannot run: ... python3-matplotlib`**: run `sudo apt install -y python3-matplotlib`. Then make
  sure `.venv` was made with `--system-site-packages`.
- **`no good frame from the MLX90640`**: run `hardware_tests/test_mlx90640.py` first. Check the
  wiring and `i2cdetect -y 1` (address 0x33).
- **`too small (need at least 6)`**: the object is too few pixels wide. Move the camera closer
  (120–150 mm) or use a bigger card or wet patch.
- **The warm object makes two ROIs jump**: the ROIs overlap, or are too close to each other or to the
  object's edge. Shrink the typed rectangles.
- **The warm object makes no ROI jump**: rows and columns may be swapped (type rows first), or the
  picture is mirrored compared with what you expect. Check which way your hand moves on the PNG.
- **WARNING about the working distance**: the session's working distance differs from the distance
  the ROIs were defined at by more than 10 mm. Check the ROIs on the PNG before pressing Enter.

## What to paste back to Claude Code (last 20 lines of output)
- The output of step 2: the ROIs, pixel counts, means and footprint.
- The four outputs of step 3: baseline, leaf, card and wet positions.
- Your count of transition pixels at the warm object's edge (step 3.5).
- Optional: W, n and d from step 5.
- The first 20 lines a real logger start prints (step 4).
