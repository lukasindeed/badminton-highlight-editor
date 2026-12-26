---
name: badminton-highlight-editor
description: >-
  Use this skill whenever the user asks to edit, trim, or make a highlight reel
  from a badminton match video (local file or Google Drive link). Enforces the
  user's exact standards: preserve original resolution/FPS/quality, correct
  vertical/rotated orientation to normal upright horizontal view without
  mirroring, keep only exciting highlight rallies, keep original stereo audio
  and 1.0x speed (no BGM/filters/speed changes), track continuous multi-game
  15/21-point match scores (with deuce/cap, side-swap, and opponent-change
  detection) and overlay a BWF-style live scoreboard in an auto-detected blank
  corner, calibrate and verify zero-drift audio-video impact sync, and merge
  each editing round into one reel (separate singles and doubles if both
  occur) in the shared local editing-date folder without changing sources.
---

# Badminton Highlight Editor

Standard workflow for editing raw badminton match videos into crisp, upright,
zero-drift A/V-synced highlight reels with an automatic blank-zone live match
scoreboard matching the user's fixed preferences.

## Fixed Editing Standards

Apply all of these automatically unless the user explicitly overrides one:

1. **Clean Cut + Minimal Scoreboard Only (只剪辑 + 简洁比分牌，不加花哨特效)**:
   - Keep **100% original speed (`1.0x`)** — no slow-motion, no speed-up.
   - Keep **original stereo audio** — no BGM, no sound effects, no voiceover.
     Only apply a tiny `15 ms` amplitude micro-declick fade at cut boundaries.
   - No color filters, subtitles, watermarks, or fancy transitions (hard cuts only).
   - **Live Match Scoreboard**: On match footage, overlay only the clean
     BWF-style lightweight match scoreboard in an auto-detected blank corner
     (omit `--score-json` only for non-scored drills/warmups or if the user
     explicitly asks for no scoreboard).
2. **Preserve Original FPS & Quality (保留原有帧数和画质)**:
   - Keep native resolution (typically `1920×1080`, also supports `2K`/`4K60`), native
     frame rate (typically `60 fps` CFR matching source ~`59.98–60 fps`), and
     `yuv420p` / `bt709` color.
   - Encode visually lossless, universally hardware-decodable **H.264 High**
     (`-bf 0`, `-g <fps>`, `-crf 16`, `-preset medium`, `stitchable=1:ref=3`,
     adaptive level & VBV: `L4.2 / 28M` for `<= 1080p60`, `L5.1 / 50M` for `2K/4K30`,
     `L5.2 / 65M` for `4K60`, `AAC 48 kHz stereo 256 kbps`, `+faststart`).
     `stitchable=1` locks identical SPS/PPS across parts for seamless `-c:v copy`
     merging; zero B-frames eliminates `ctts`/video `elst` reorder lag.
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
     point conclusion / player reaction (leaving enough tail after `score_at`
     for the live `+1` scoreboard flash to settle cleanly).
5. **Continuous Multi-Game Score Tracking & Auto Blank-Zone Scoreboard (逐分记分、多局识别与空白角比分牌)**:
   - **Track ALL rallies in the continuous source video**: Even though short
     unforced errors and obstructed rallies are excluded from the highlight
     reel, log **every single point** in `match_score.json` so each highlight
     clip displays the true match score (e.g. `2-1 → 3-1`, jumping accurately
     to `8-4 → 9-4`) and ticks `+1` with a `450 ms` gold flash right at the
     point-ending `score_at` timestamp.
   - **15-pt / 21-pt Scoring with Deuce & Cap**:
     - Default `"format": "auto"`, `"cap": "auto"`: auto-infers **15-point**
       (win by 2, capped at **21**) vs **21-point** (win by 2, capped at **30**)
       from game completions, unless the user specifies otherwise.
     - Situational header pills (`加赛` at deuce, `局点` at game point, `胜局`
       when won) are computed automatically once the format is resolved.
   - **Multi-Signal New-Game Detection**: Start a new entry in `games` when any
     of these signals occur:
     - `score_reached`: score reaches 15/21 win-by-2 or cap (21/30);
     - `side_swap`: players cross the net and swap near/far halves;
     - `opponent_change`: a player leaves and a new opponent enters;
     - `match_break`: extended rest/restart from `0-0`.
   - **Bind Scores to Player Identity (not Court Half)**:
     - Label players by clear jersey/visual traits (e.g. `浅蓝衣` vs `白衣`;
       if shirts look alike, use distinguishing traits such as `戴发带` vs
       `无发带` or user-supplied names) with distinct accent bar colors.
     - When players swap sides between games of the same matchup, keep each
       player on their **same row** so scores follow the player and set wins
       accumulate automatically (`show_sets` turns on automatically for
       multi-game series and hides cleanly on single-game clips).
     - When `opponent_change` occurs (or player names change), the set counter
       resets to `0-0` for the new matchup.
   - **Triple Accuracy Verification (Singles & Doubles)**:
     1. *Next-server rule*: In rally-point badminton, whoever serves rally `k+1`
        won rally `k` (except lets/replays where the same server re-serves from
        the same box — mark `"winner": null`).
     2. *Serve-box parity (Singles AND Doubles) + Doubles Rotation*: For both
        singles and doubles, even server score → server's **right** box (near
        player: right half of screen; far player: left half of screen); odd
        score → server's **left** box. For doubles, optionally log `"server_member"`
        (e.g. `"白衣"` / `"深蓝"`) so `scoreboard.py validate` verifies that the
        same teammate keeps serving during an unbroken run and partners strictly
        alternate upon regaining serve. Always run `scoreboard.py validate`
        (or `--manifest round.json` for cross-file continuity) and resolve warnings.
     3. *Audio callout anchors*: If players shout the score out loud, record
        `"announced_score": [a, b]` to verify alignment.
   - **Cross-File Match Continuity**:
     - When a phone splits a continuous session across multiple MP4 files,
       `export_round.py` resolves all scored sources in order with
       `resolve_round_matches`: completed games with matching player/team names
       automatically carry over set scores (`第1局 → 第2局`, `show_sets=True`);
       a mid-game file split can set `"continue_game": true` (or
       `"new_game_reason": "file_split"`) to seamlessly inherit score, sets, and
       server. Mark unfinished casual games with `"end_reason": "early_end"` to
       avoid false missed-point warnings.
   - **Round-Unified Blank-Zone Placement & Card Geometry**:
     - Never hardcode a fixed corner, and never let the scoreboard jump corners,
       nudge offsets, or card widths across games/segments within the same
       merged reel.
     - `export_round.py` (and `scoreboard.py detect-zone --manifest round.json`)
       computes **one unified card layout** (`card_w × card_h`, shared `show_sets`
       column) and runs **joint multi-source blank-zone detection** (weighted
       mean + worst-source peak motion/clutter/glare heatmap) across all `auto`
       sources in each mode group, locking one single fixed `(corner, x, y)` and
       overlaying **after** canvas fitting so mixed-resolution clips stay pixel-
       aligned. If a source exhibits severe camera-angle occlusion at the locked
       position, a prominent diagnostic warning is emitted (override per-entry
       `score_pos` or pass `--allow-pos-fallback` only when genuinely needed).
6. **Calibrated Zero-Drift A/V Sync (音画精准同步)**:
   - **Always measure intrinsic camera audio lag before exporting.** Many
     Android 1080p60 recordings (e.g. `vivo X300s`) have a constant **`~90–95 ms`**
     audio lag (sound arrives ~90–97 ms after visual near-court impact).
   - Calibrate `--audio-advance-ms` so near-court racket hits align at **`0 to +10 ms`**
     (visual contact lands in the `0 ms` audio-onset frame; never early; far-court
     hits naturally sit at `+30 to +40 ms` from physical speed of sound).
   - Export with `-copyts` + frame-snapped `fps` + sample-exact `atrim`
     (`800 samples/frame` at `48 kHz / 60 fps`) and a single cumulative-microsecond
     `ffconcat` RGBA scoreboard overlay after rotation so every clip maintains
     `0.000 ms` A/V duration mismatch and zero cumulative drift.
7. **File Safety & Naming**:
   - **每轮默认合成一条，单打和双打同时出现时各一条**. One round means
     the current editing request, including any resumed work on that request.
     Combine all selected highlights in order across sources, games and
     opponents. Only split by singles vs doubles (including mixed doubles).
     Never add earlier rounds from the same day or deliver per-source copies
     unless explicitly requested.
   - Never modify or overwrite the original video.
   - **按剪辑日期集中归档**. All MP4s edited on the same local day go directly
     in `<workspace>/精彩剪辑/YYYY-MM-DD/` for batch publishing. Reuse this folder
     across requests. Never split it by task, source, recording date or rally.
     Honor an explicit user destination.
   - Keep originals in place. Exclude the output tree and existing
     `*_精彩剪辑*.mp4` and `*_精彩合集*.mp4` files from automatic source discovery.

---

## Workflow Steps

All helper scripts live in `./scripts/` alongside this `SKILL.md` (let
`<skill_dir>` be the directory containing this file) and use Python +
`imageio_ffmpeg` + `numpy` + `PIL` (no system `ffmpeg` on `PATH` required; safe
with Unicode/Chinese paths). Keep score logs, manifests and calibration records in a persistent project
folder such as `.edit/projects/<round>/`. Use that folder for `<scratch_dir>` in
the examples below. Put disposable render caches in `.edit/render-cache/`.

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
   Confirm which `--rotate` mode (`none`, `raw`, `flip180`, `cw90`, `ccw90`)
   makes the court upright **and** court text/numbers read left-to-right (not
   mirrored).
2. Re-run without `--probe-only`, passing the confirmed `--rotate <mode>` to
   generate crisp upright timestamped 60s preview chunks (`960×540 @ 15fps`) +
   audio hit-cluster summary + automatic `<scratch_dir>/rally_candidates.json`
   draft rally timeline:

```bash
python "<skill_dir>/scripts/inspect_and_preview.py" \
  --src "<source_video>" \
  --out-dir "<scratch_dir>" \
  --rotate flip180
```

### Step 3: Watch Previews, Track Full Match Score & Measure Source A/V Offset

1. **Watch every upright preview chunk** (with audio enabled) from start to end:
   - Identify the active players on this court. Set top-level `mode` to
     `singles` (1 vs 1) or `doubles` (2 vs 2). For doubles, each score row
     represents one team. If play changes mode within a recording, create
     separate logs per mode using the original source timestamps.
   - Identify players (row 0 / row 1 labels & jersey accent colors) and every
     game boundary (`score_reached`, `side_swap`, `opponent_change`, `match_break`).
   - Log **every rally** chronologically in `<scratch_dir>/match_score.json`,
     marking exciting rallies with `"highlight": true`, exact `clip_start`,
     `clip_end`, and point-ending `score_at` (in source seconds). Use the
     next-server rule, singles/doubles `serve_box` (`"right"` / `"left"`), and any
     spoken `announced_score` to verify every point.

   Minimal `match_score.json` schema:

   ```json
   {
     "format": "auto",
     "cap": "auto",
     "mode": "singles",
     "games": [
       {
         "game": 1,
         "new_game_reason": "match_start",
         "initial_server": 0,
         "start_score": [0, 0],
         "players": [
           {"name": "浅蓝衣", "color": "#58B8F0", "side": "near"},
           {"name": "白衣", "color": "#E5E7EB", "side": "far"}
         ],
         "rallies": [
           {
             "start": 42.2, "end": 55.6,
             "clip_start": 42.2, "clip_end": 55.6, "score_at": 54.3,
             "winner": 0, "server": 1, "serve_box": "left",
             "highlight": true, "note": "多拍拉吊后场压制得分"
           }
         ]
       },
       {
         "game": 2,
         "new_game_reason": "score_reached+side_swap",
         "players": [
           {"name": "浅蓝衣", "color": "#58B8F0", "side": "far"},
           {"name": "白衣", "color": "#E5E7EB", "side": "near"}
         ],
         "rallies": []
       }
     ]
   }
   ```

2. **Validate the match score timeline & pre-check round blank-zone placement** using
   [scoreboard.py](./scripts/scoreboard.py):

```bash
# Single source validation & placement check:
python "<skill_dir>/scripts/scoreboard.py" validate \
  --score-json "<scratch_dir>/match_score.json"

python "<skill_dir>/scripts/scoreboard.py" detect-zone \
  --src "<source_video>" \
  --rotate flip180 \
  --score-json "<scratch_dir>/match_score.json" \
  --out-dir "<scratch_dir>/placement"

# Multi-source round validation & unified joint blank-zone pre-check:
python "<skill_dir>/scripts/scoreboard.py" validate \
  --manifest "<scratch_dir>/round.json"

python "<skill_dir>/scripts/scoreboard.py" detect-zone \
  --manifest "<scratch_dir>/round.json" \
  --out-dir "<scratch_dir>/placement"
```

   - Resolve any server-continuity, singles/doubles serve-box parity, doubles
     `server_member` rotation, or game-boundary warnings by inspecting brief
     high-FPS clips around the flagged rally.
   - Open `<scratch_dir>/placement/scoreboard_placement_<mode>.jpg` (joint
     heatmap + per-source real rally overlay at the locked `(x, y)`) and confirm
     zero occlusion across all sources. Override with `--score-pos` if needed.

3. **Measure intrinsic A/V sync offset on the source video** using
   [check_av_sync.py](./scripts/check_av_sync.py) across 3–4 highlight windows
   containing loud **near-court** hits (smashes or serves; pass `--top-k 2` if
   a window's loudest hit turns out to be far-court):

```bash
python "<skill_dir>/scripts/check_av_sync.py" \
  --video "<source_video>" \
  --rotate flip180 \
  --out-dir "<scratch_dir>/sync_src" \
  --windows "42-55,91-101,161-171,193-200" \
  --top-k 2
```

4. Open the generated `60fps` impact contact sheets. Check the top court-zone
   banner (`NEAR-COURT dominant` vs `WARNING: FAR-COURT dominant`): **never**
   calibrate `--audio-advance-ms` from a far-court hit (`+30–40 ms` speed-of-sound
   flight delay causes near-court sound to lead video!). In each near-court sheet,
   the red-bordered frame marks the exact audio hit onset (`0 ms`), and each frame
   shows `dt` relative to that onset (`16.67 ms` step).
   - Locate the exact frame where the **near player's racket contacts the shuttlecock**
     (or the shuttlecock leaves the serving hand).
   - Read its negative `dt` (e.g., `-93 ms` means audio arrives `93 ms` late).
   - Set `--audio-advance-ms` to `round(median_lag - 3)` (e.g., `90` for `-93 ms`,
     `95` for `-97 ms`, or `0` if already within `±15 ms`). Never over-advance
     into negative territory (sound must not precede contact).

### Step 4: Export the Entire Round

Use the active video workspace (or the local source's parent if none).
Capture the local editing date once at the start of the batch. Pass the
same workspace and date to every export, even if a job crosses midnight.
The exporter creates or reuses the day folder automatically. It appends
`_02`, `_03`, etc. on filename collisions. Use the exact printed `Saved:`
path for verification, indexing and delivery.

Retain the project folder, including score JSON, manifest and calibration notes. If producing a `精彩回合目录.html`, save it beside the MP4s
with relative links. Preserve earlier entries or use a distinct index filename
if an index already exists.

Create **one** `round.json` in the project folder. Include only this round's selected
sources in the requested order (otherwise chronological), with confirmed
rotation, native integer FPS and measured advance for each. Paths are absolute
or relative to the manifest. Give each scored entry its own validated
`score_json` with explicit `mode` and original highlight times. For unscored
drills or an explicit no-scoreboard request, use `mode` and `clips` instead.
If the same source contains both modes, list it once per mode. For example:

```json
[
  {"src":"../a.mp4","score_json":"a.json","rotate":"flip180","fps":60,"audio_advance_ms":90,"placement_preview":"a.jpg"},
  {"src":"../b.mp4","score_json":"b.json","rotate":"raw","fps":60,"audio_advance_ms":0,"placement_preview":"b.jpg"}
]
```

Run [export_round.py](./scripts/export_round.py) **once**. All `auto`-positioned
sources in the same mode group share **one unified scoreboard layout and one
locked pixel position `(x, y)`** (overlaid after canvas fitting), cross-file
score/set continuity, `stitchable=1`, automatic hidden `.<stem>.meta.json`
sidecar metadata, and incremental `精彩回合目录.html` updates:

```bash
python "<skill_dir>/scripts/export_round.py" \
  --manifest "<scratch_dir>/round.json" \
  --workspace "<workspace>" \
  --edit-date "<YYYY-MM-DD>" \
  --placement-dir "<scratch_dir>/placement"
```

Optional flags: `--score-pos <corner|X,Y>` (lock a manual global position),
`--allow-pos-fallback` (allow single-source fallback only on severe camera-angle
occlusion), `--prefix <name>` (e.g. `羽超` → `羽超_双打_精彩合集.mp4`), `--no-index`.

Expect one `Saved:` path per represented mode. If formats differ within a
group, the exporter fits to the largest frame by area with proportional scaling
and padding (before overlaying the unified scoreboard), and the highest supplied
FPS at 1.0x speed. Report any such conversion. For an explicit single-source
file destination, [export_highlights.py](./scripts/export_highlights.py) still
supports `--out`.

Preserve custom indexes. The generated index uses a numbered filename and links to older pages when necessary. Use the printed `Index:` path. Ignore mismatched sidecar hashes.
Review the cleanup preview first. Only disposable .npy, .pcm and generated scoreboard PNGs directly inside `.edit/render-cache/` are eligible. Never delete project folders as a cleanup step.

```bash
python "<skill_dir>/scripts/cleanup_scratch.py" --workspace "<workspace>"
python "<skill_dir>/scripts/cleanup_scratch.py" --workspace "<workspace>" --apply
```

### Step 5: Mandatory Post-Export Verification

Before replying to the user, verify each final merged file directly (with
`--rotate none`, exactly as a media player opens it!) using
[check_av_sync.py](./scripts/check_av_sync.py) in `--verify` mode:

```bash
python "<skill_dir>/scripts/check_av_sync.py" \
  --video "<saved_mp4_path>" \
  --rotate none \
  --out-dir "<scratch_dir>/sync_verify" \
  --verify \
  --expected-fps 60 \
  --expected-duration 63.60
```

Confirm ALL checks pass:
- **Round coverage**: Verify the mode, source order, summed frame count and
  A/V sync on both sides of every join. Check that a mixed round has exactly
  two new reels, and a single-mode round has one. Base index links and seek
  offsets on each final reel's actual path and cumulative frame counts.
- **Orientation & Metadata**: `1920×1080` (or native landscape), **no** Display
  Matrix rotation, `60 fps` CFR, `yuv420p (bt709)`, `48 kHz` stereo AAC.
- **Container & Decoder Health**: H.264 `level_idc <= 42` for `<= 1080p60`
  (`<= 51` for `2K/4K30`, `<= 52` for `4K60`), `max_num_reorder_frames = 0`
  (no `ctts` box), video frame count matches expected exact duration, audio
  sample count matches `frames * (48000 / fps)` to within 1 AAC frame, clean `stts`.
- **Visual Impact Sync & Scoreboard Quality**: Open the post-export impact
  sheets (and sample pre/flash/post score transition frames) to confirm
  near-court racket contact lands inside or within 1 frame (`±17 ms`) of the red
  `0 ms` audio-onset box, the image is crisp, upright, and un-mirrored, and the
  scoreboard sits cleanly in the blank corner with sharp readable numbers and
  accurate live `+1` transitions.

### Step 6: Deliver Concise Summary

Check this batch against the source list in the shared day folder,
verify each actual file (including any renamed outputs), and test any index
links from that folder. Report any missing or failed exports explicitly.

Reply in the user's language (default Chinese) with:
- Clickable links to the day folder, each new MP4 and any relevant index.
- Compact table of output specs (resolution/orientation, FPS, bitrate/encoding,
  audio sync calibration applied, scoreboard placement/format, duration/size).
- Per-game score summary (e.g. `第1局 15-12` / `第2局（换边）15-11`) and numbered
  list of included highlight rallies (original timestamps, score transition
  `before → after`, duration, one-line highlight description), plus brief note
  of any notable omitted clips.
