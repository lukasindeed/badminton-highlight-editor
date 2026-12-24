---
name: badminton-highlight-editor
description: >-
  Use this skill whenever the user asks to edit, trim, or make a highlight reel
  from a badminton match video (local file or Google Drive link). Enforces the
  user's exact standards: preserve original resolution/FPS/quality, correct
  vertical/rotated orientation to normal upright horizontal view without
  mirroring, keep only exciting highlight rallies, keep original stereo audio
  and 1.0x speed (pure cut only, no BGM/effects/speed changes), calibrate and
  verify zero-drift audio-video impact sync, and group all finished reels by local
  editing date for batch publishing without changing sources.
---

# Badminton Highlight Editor

Standard workflow for editing raw badminton match videos into crisp, upright,
zero-drift A/V-synced highlight reels matching the user's fixed preferences.

## Fixed Editing Standards

Apply all of these automatically unless the user explicitly overrides one:

1. **Pure Cut Only (只剪辑，不加特效)**:
   - Keep **100% original speed (`1.0x`)** — no slow-motion, no speed-up.
   - Keep **original stereo audio** — no BGM, no sound effects, no voiceover.
     Only apply a tiny `15 ms` amplitude micro-declick fade at cut boundaries.
   - No color filters, subtitles, watermarks, or fancy transitions (hard cuts only).
2. **Preserve Original FPS & Quality (保留原有帧数和画质)**:
   - Keep native resolution (typically `1920×1080`), native frame rate (typically
     `60 fps` CFR matching source ~`59.98–60 fps`), and `yuv420p` / `bt709` color.
   - Encode visually lossless, universally hardware-decodable **H.264 High@L4.2**
     (`-bf 0`, `-g <fps>`, `-crf 16`, `-preset medium`, `ref=3`,
     `vbv-maxrate=28000`, `vbv-bufsize=56000`, `AAC 48 kHz stereo 256 kbps`,
     `+faststart`). Zero B-frames eliminates `ctts`/video `elst` reorder lag.
3. **Normal Upright Horizontal Orientation (按正常视角调整)**:
   - Never guess rotation from metadata alone. Visually inspect sample frames first.
   - Common phone-recording quirk (e.g. Android/vivo 1080p60): raw coded pixels
     are `1920×1080` upside down (180°) with a `-90°` Display Matrix. Use
     `--rotate flip180` (`-display_rotation 0` + `hflip,vflip`) to produce an
     upright, **un-mirrored** landscape MP4 with **0° rotation metadata**.
4. **Keep Only Exciting Rallies (保留精彩球即可)**:
   - Cut out camera setup, walking, picking up shuttles, long pauses, short 1–3
     shot unforced errors, service faults, and lens-obstructed endings.
   - Keep multi-shot rallies, jump smashes, diving/lunging saves, tight net
     duels, deceptive shots, and clean winning finishes.
   - Cut pacing: start ~`0.5–0.8s` before serve motion, end ~`0.8–1.2s` after
     point conclusion / player reaction.
5. **Calibrated Zero-Drift A/V Sync (音画精准同步)**:
   - **Always measure intrinsic camera audio lag before exporting.** Many
     Android 1080p60 recordings (e.g. `vivo X300s`) have a constant **`~90–95 ms`**
     audio lag (sound arrives ~90–97 ms after visual near-court impact).
   - Calibrate `--audio-advance-ms` so near-court racket hits align at **`0 to +10 ms`**
     (visual contact lands in the `0 ms` audio-onset frame; never early; far-court
     hits naturally sit at `+30 to +40 ms` from physical speed of sound).
   - Export with `-copyts` + frame-snapped `fps` + sample-exact `atrim`
     (`800 samples/frame` at `48 kHz / 60 fps`) so every clip has `0.000 ms`
     A/V duration mismatch and zero cumulative drift.
6. **File Safety & Naming**:
   - Never modify or overwrite the original video.
   - **按剪辑日期集中归档**. All MP4s edited on the same local day go directly
     in `<workspace>/精彩剪辑/YYYY-MM-DD/` for batch publishing. Reuse this folder
     across requests. Never split it by task, source, recording date or rally.
     Honor an explicit user destination.
   - Keep originals in place. Exclude the output tree and existing
     `*_精彩剪辑*.mp4` files from automatic source discovery.

---

## Workflow Steps

All helper scripts live in `./scripts/` alongside this `SKILL.md` (let
`<skill_dir>` be the directory containing this file) and use Python +
`imageio_ffmpeg` + `numpy` + `PIL` (no system `ffmpeg` on `PATH` required; safe
with Unicode/Chinese paths). Put all temporary files (downloads, previews,
contact sheets) in a temporary/scratch directory.

### Step 1: Locate Source Video

- If the user provides a Google Drive link, read the `gdrive` skill first.
  Check `gdrive readonly info <FILE_ID> --json` and compare filename/byte size
  against existing local workspace files to avoid redundant downloads. If not
  local, download via `gdrive readonly download <FILE_ID> --out <scratch>/<name>.mp4`.
- If the user names a local file, use it directly.

### Step 2: Inspect Metadata, Verify Orientation & Generate Previews

Run [inspect_and_preview.py](./scripts/inspect_and_preview.py):

```bash
python "<skill_dir>/scripts/inspect_and_preview.py" \
  --src "<source_video>" \
  --out-dir "<scratch_dir>" \
  --probe-only
```

1. Inspect the generated orientation test frames (`orient_autorotate.jpg`,
   `orient_raw.jpg`, `orient_flip180.jpg`, `orient_cw90.jpg`, `orient_ccw90.jpg`).
   Confirm which `--rotate` mode (`none`, `flip180`, `cw90`, `ccw90`) makes the
   court upright **and** court text/numbers read left-to-right (not mirrored).
2. Re-run without `--probe-only`, passing the confirmed `--rotate <mode>` to
   generate upright timestamped 60s preview chunks + audio hit-cluster summary:

```bash
python "<skill_dir>/scripts/inspect_and_preview.py" \
  --src "<source_video>" \
  --out-dir "<scratch_dir>" \
  --rotate flip180
```

### Step 3: Watch Previews, Select Highlights & Measure Source A/V Offset

1. Watch every upright preview chunk to catalog all rallies and select the
   highlight rallies (start/end timestamps in exact source seconds). For
   borderline endings or fast sequences, inspect closer clips/frame strips
   before finalizing cut points.
2. **Measure intrinsic A/V sync offset on the source video** using
   [check_av_sync.py](./scripts/check_av_sync.py) across 3–4 highlight windows
   containing loud **near-court** hits (smashes or serves):

```bash
python "<skill_dir>/scripts/check_av_sync.py" \
  --video "<source_video>" \
  --rotate flip180 \
  --out-dir "<scratch_dir>/sync_src" \
  --windows "42-55,91-101,161-171,193-200"
```

3. Open the generated `60fps` impact contact sheets. In each sheet, the
   red-bordered frame marks the exact audio hit onset (`0 ms`), and each frame
   shows `dt` relative to that onset (`16.67 ms` step).
   - Locate the exact frame where the **near player's racket contacts the shuttlecock**
     (or the shuttlecock leaves the serving hand).
   - Read its negative `dt` (e.g., `-93 ms` means audio arrives `93 ms` late).
   - Set `--audio-advance-ms` to `round(median_lag - 3)` (e.g., `90` for `-93 ms`,
     `95` for `-97 ms`, or `0` if already within `±15 ms`). Never over-advance
     into negative territory (sound must not precede contact).

### Step 4: Export Highlight Reel (Zero-Drift Calibrated Pipeline)

Use the active video workspace (or the local source's parent if none).
Capture the local editing date once at the start of the batch. Pass the
same workspace and date to every export, even if a job crosses midnight.
The exporter creates or reuses the day folder automatically. It appends
`_02`, `_03`, etc. on filename collisions. Use the exact printed `Saved:`
path for verification, indexing and delivery. Use `--out` instead of
`--workspace` only for an explicitly requested output path.

Keep previews, logs and contact sheets in scratch. If producing a
`精彩回合目录.html`, save it beside the MP4s with relative links. Preserve
earlier entries or use a distinct index filename if an index already exists.

For each source, run [export_highlights.py](./scripts/export_highlights.py) with the selected
clips (`start-end,...`), confirmed `--rotate`, source native `--fps`, and
calibrated `--audio-advance-ms`:

```bash
python "<skill_dir>/scripts/export_highlights.py" \
  --src "<source_video>" \
  --workspace "<workspace>" \
  --edit-date "<YYYY-MM-DD>" \
  --rotate flip180 \
  --fps 60 \
  --crf 16 \
  --audio-advance-ms 90 \
  --clips "42.00-55.30,60.20-66.80,90.90-101.00,160.70-170.90,174.60-188.80,192.90-200.40"
```

### Step 5: Mandatory Post-Export Verification

Before replying to the user, verify the final exported file directly (with
`--rotate none`, exactly as a media player opens it!) using
[check_av_sync.py](./scripts/check_av_sync.py) in `--verify` mode:

```bash
python "<skill_dir>/scripts/check_av_sync.py" \
  --video "<saved_mp4_path>" \
  --rotate none \
  --out-dir "<scratch_dir>/sync_verify" \
  --verify \
  --expected-fps 60 \
  --expected-duration 61.90
```

Confirm ALL checks pass:
- **Orientation & Metadata**: `1920×1080` (or native landscape), **no** Display
  Matrix rotation, `60 fps` CFR, `yuv420p (bt709)`, `48 kHz` stereo AAC.
- **Container & Decoder Health**: H.264 `level_idc <= 42`, `max_num_reorder_frames = 0`
  (no `ctts` box), video frame count matches expected exact duration, audio
  sample count matches `frames * (48000 / fps)` to within 1 AAC frame, clean `stts`.
- **Visual Impact Sync**: Open the post-export impact sheets and confirm
  near-court racket contact lands inside or within 1 frame (`±17 ms`) of the red
  `0 ms` audio-onset box, and the image is crisp, upright, and un-mirrored.

### Step 6: Deliver Concise Summary

Check this batch against the source list in the shared day folder,
verify each actual file (including any renamed outputs), and test any index
links from that folder. Report any missing or failed exports explicitly.

Reply in the user's language (default Chinese) with:
- Clickable links to the day folder, each new MP4 and any relevant index.
- Compact table of output specs (resolution/orientation, FPS, bitrate/encoding,
  audio sync calibration applied, duration/size).
- Numbered list of included highlight rallies (original timestamps, duration,
  one-line highlight description) and brief note of any notable omitted clips.
