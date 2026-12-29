# define_thermal_rois (T7.4): choosing the leaf, card and wet-reference pixels

Code: `calibration/define_thermal_rois.py` (command line), `processing/roi_definition.py` (shared
functions), and the session-start step in `acquisition/combined_logger.py`.

## What it does
The thermal camera gives a 24 × 32 grid of temperatures. To get "the leaf temperature" we must say
which of those 768 pixels are the leaf, which are the dry reference card, and which are the wet
reference. Each of these is a rectangle called a region of interest (ROI).

- **Labeled picture.** The tool saves an enlarged picture of the frame with every row and column
  numbered. You read the ranges off it and type them, for example `8-15,10-19`.
- **Pure pixels only.** The tool removes the outer ring of each rectangle, so only pixels that see
  nothing but the object are averaged. It also checks that enough pixels are left.
- **Two kinds of ROI.**
  - Calibration ROIs live in `calibration/calibration.json`. They are the defaults, and they are the
    only source for the wet reference, which does not move.
  - Session ROIs are chosen by the logger at the start of every session, because the leaf (and in
    the card campaign, the card) is different each time.
- **Recomputing old sessions.** The tool can work out the ROI temperatures again for a session that
  is already logged, straight from its saved frames. The raw files are never changed.

## How it works
1. **Average frames.** `mean_frame(frames)` takes N frames (`acquisition.roi_define_n_frames` = 10)
   and averages them pixel by pixel. The frames come from:
   - the camera (`--live`, Pi only);
   - a saved session (`--session <id>`, frames `--frames a:b`, or by default the last N), read with
     `read_thermal_frames(path)`;
   - the logger itself at session start.

   Averaging N frames lowers random pixel noise by about √N, so edges are easier to see.
2. **Draw the picture.** `save_roi_png(frame, path, cfg, choices)` makes the PNG:
   - grey scale (dark = cold, light = warm), 36 screen pixels per thermal pixel;
   - row numbers on both sides and column numbers top and bottom, with thin grid lines;
   - optionally each pixel's temperature in °C. This takes a few seconds; `--no-temps` skips it, and
     the logger always skips it.
   
   With ROIs given, each one is drawn twice: a **dashed** outline for what was typed and a **solid**
   outline for the pure pixels that are averaged. Each has its name and pixel count.
3. **Type the ranges.** `parse_roi_text("8-15,10-19")` reads rows, then columns. Both ends are
   *included*, exactly as you see them on the picture. Inside the code this becomes the half-open
   rectangle `[8, 16, 10, 20)`, the same format the logger always used. `none` means no ROI.
4. **Remove the edge.** `pure_rect(typed, n)` removes `n` = `acquisition.roi_erode_px` (1) rings of
   pixels, using `thermal_roi.erode_mask`. A rectangle stays a rectangle:
   n_pure = (rows − 2n) × (columns − 2n).
5. **Check the size.** `check_roi(name, typed, cfg)` grades the pure-pixel count:
   - fewer than `min_roi_pixels` (6): **refused**, and you are asked again;
   - fewer than `roi_small_warn_factor` × 6 = 12: **accepted with a WARNING**;
   - otherwise ok.

   The count is always printed (`choice_message`).
6. **Store the calibration ROIs.** `merged_calibration(cal, choices, definition)` writes two keys to
   calibration.json:
   - `roi`: the *pure* rectangles, which is what the logger reads;
   - `roi_definition`: a record of how they were made. It holds the typed rectangles, the pixel
     counts, the source (live, or session ID plus frames), the date, the working distance, the pixel
     footprint at that distance, the field of view, the erosion setting, the PNG paths, and the
     previous `roi` block.

   Every other key in calibration.json is kept.
7. **Choose the session ROIs (logger).** Before a session folder is created, the logger does this:
   1. It averages N live frames and saves `data/processed/roi_preview/roi_frame_latest.png`, with the
      default ROIs drawn on it.
   2. It asks: `Leaf ROI [rows 8-15, cols 10-19 from previous_session] Enter = keep ...`. Enter keeps
      the shown ROI; typing replaces it.
   3. The card is asked for only if `card_id` differs from the previous session. Otherwise the
      previous card ROI is kept.
   4. The wet reference is always taken from calibration.json. It is set to none if
      `wet_reference_present` is false.
   5. `--roi-leaf` and `--roi-card` skip the questions, so the start can be scripted.

   The ROIs used are stored in `session.json` (keys `roi`, `roi_typed`, `roi_source`,
   `roi_n_pure_px`, `roi_erode_px`) and in `run_manifest.json` (`sensor_settings`). The averaged
   frame and an overlay go into the session folder as `roi_preview_frame.f32` and `roi_overlay.png`.
8. **Use them.** Each logged row runs `roi_columns(frame, rois, cfg)` on the pure rectangles, giving
   mean, median, SD and pixel count after the MAD trim. The analysis reads these columns from
   `sensor_log.csv`, so it automatically uses the ROIs of that session.
9. **Recompute a session.** `--recompute <id>` resolves the ROIs with `session_rois(session.json,
   calibration.json)`:
   - session ROIs win;
   - a session logged before T7.4 has none, so the calibration ROIs are used;
   - `--roi-*` flags override both.

   The tool then runs the *same* `roi_columns` on every frame of `thermal_frames.f32` and writes
   `data/processed/<id>/roi_temps_recomputed.csv` (plus a `.json` record of the ROIs used). Join it
   to `sensor_log.csv` on `thermal_frame_idx`.

## Why it is done this way
- **Geometry, not temperature.** ROIs are placed where the objects physically are, never by picking
  hot or cold pixels. Choosing by temperature would push the result towards what we expect. The
  temperatures on the picture are there to help find edges, not to choose which pixels count.
- **Why erode.** A pixel on the leaf edge sees part leaf and part background. The thermal lens also
  blurs a little more than one pixel. A pixel half on a 24 °C background and half on a 22 °C leaf
  reads about 23 °C, which biases the leaf mean. The alternative, a coverage fraction from a photo
  mask (`warp_mask_to_thermal`), needs the camera, which is BLOCKED-CAM.
- **Why per-session ROIs (owner decision 2026-12-28).** Each session has a different plant and leaf
  position, and the card shape changes during the card campaign. One calibration-time leaf ROI would
  often include background.
- **Why inclusive typing.** You read "rows 8 to 15" off the picture, so you type `8-15`. The
  conversion to the half-open format is done in code, in one place.
- **Why store pure rectangles in `roi`.** The logger's format did not have to change, and a stored
  ROI is never eroded twice.
- **Why recompute rather than edit.** Raw data is append-only. A new ROI choice produces a new file
  in `data/processed/`. The same `roi_columns` function is used by the logger and the recompute, so
  the numbers agree. The only difference comes from the float32 file: below 0.0001 °C, which is
  tested.

## Worked example
Working distance 150 mm. Field of view 55° × 35° (product listing, still to be confirmed).

**Pixel footprint** (`thermal_roi.pixel_footprint_mm`):

| Direction | Calculation | Result |
|---|---|---|
| horizontal | 2 × 150 mm × tan(27.5°) / 32 = 300 × 0.5206 / 32 | 4.88 mm per pixel |
| vertical | 2 × 150 mm × tan(17.5°) / 24 = 300 × 0.3153 / 24 | 3.94 mm per pixel |

Units: mm × (no unit) / pixels = mm per pixel. ✓

**Leaf.** You type `8-15,10-19`.
- Typed rectangle: rows 8–15 (8 rows) × columns 10–19 (10 columns) = 80 pixels, which is
  8 × 3.94 = 32 mm tall by 10 × 4.88 = 49 mm wide.
- After removing 1 ring: rows 9–14 × columns 11–18 = 6 × 8 = **48 pure pixels**. That is at least
  12, so it is ok.

**Wet reference.** A 40 × 40 mm patch at 150 mm:
- 40 / 4.88 = 8.2 columns and 40 / 3.94 = 10.2 rows.
- A safe typed rectangle inside it is about 7 × 9.
- After erosion: 5 × 7 = **35 pure pixels**.

The same patch at 200 mm:
- footprint 6.51 × 5.26 mm, so 6.1 columns × 7.6 rows;
- typed about 5 × 6, pure 3 × 4 = **12 pixels**, just at the warning line.

**Noise.** If one pixel has 0.15 °C noise, the mean of 48 pixels has about 0.15 / √48 = 0.02 °C
(before any MAD trim). Averaging 10 frames for the picture gives 0.15 / √10 = 0.05 °C per pixel on
the PNG.

## Methods paragraph (draft)
Leaf, dry-reference and wet-reference temperatures were taken as the means of rectangular regions of
interest (ROIs) on the 24 × 32 MLX90640 thermal frame. ROIs were placed by image geometry, never by
pixel temperature. The operator read row and column ranges off an enlarged, grid-labelled image of
the mean of 10 consecutive frames. One edge ring of each typed rectangle was then removed so that only
pure (unmixed) pixels were averaged. A region with fewer than 6 pure pixels was rejected, and one with
fewer than 12 was flagged. The wet-reference ROI was fixed at calibration. Leaf and card ROIs were
confirmed or redefined at the start of each session and stored with the session's metadata. ROI
placement was verified by moving a warm object between the leaf, card and wet-reference positions.
Per-pixel outliers within each ROI were trimmed (|T − median| > 3 × 1.4826 × MAD) before averaging.
Because every thermal frame was saved, ROI temperatures could be recomputed for any session without
altering raw data. [Software versions: from docs/versions/.]

## Limitations
- **Untested on the Pi.** The live path, the session-start prompt and the PNG speed on the Pi are
  untested until you paste output. On the laptop, a PNG with per-pixel temperatures takes about 3–5 s
  and one without takes well under 1 s. The Pi will be slower.
- **One ring of erosion may not be enough.** If the warm-object test shows the edge spreading over 2
  pixels, raise `acquisition.roi_erode_px` to 2 and log it.
- **Small leaves.** At 200 mm an early seedling leaflet (3–5 cm) is only about 5–8 pixels wide, so the
  pure ROI can fall below 12 pixels. Use a working distance of about 120–150 mm. But at 120 mm the
  whole view is only about 125 × 76 mm, and the leaf, card and a 40 × 40 mm wet reference must all fit
  inside it.
- **Rectangles only.** A rectangle inside an oval leaflet wastes some leaf pixels. A leaf-shaped mask
  needs the camera (BLOCKED-CAM).
- **Recomputing with a later ROI is only valid if nothing moved.** The camera, leaf and card must be
  in the same place as when the ROI was chosen. The code cannot prove this. It warns when the working
  distance differs from the ROI definition by more than `roi_distance_warn_mm` (10 mm), and the
  recompute `.json` records which ROIs were used.
- **Previous-session defaults.** "Previous" means the latest `session.json` by start time, including
  bench tests. If the card stayed but the rig was moved, press Enter only after checking the picture.
- **MAD trim edge case.** A pixel exactly at the trim limit could be kept in one calculation and
  dropped in the other, because of float32 rounding in the file. This is very rare and changes the
  mean by much less than the noise.
