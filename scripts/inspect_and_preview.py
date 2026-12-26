#!/usr/bin/env python3
"""
Step 1-2 helper for badminton-highlight-editor:
- Inspects source video streams, resolution, FPS, rotation metadata, and device info.
- Extracts orientation test frames (autorotate, raw, flip180, cw90, ccw90) so the
  agent can visually confirm the exact upright, un-mirrored rotation mode.
- Detects audio shuttle-impact clusters and exports rally_candidates.json as a
  timestamped draft skeleton for Step 3 score tracking (reducing missed rallies).
- Generates crisp upright timestamped 60s preview chunks (default 960x540 @ 15fps).
"""
import argparse
import json
import os
import subprocess
import wave
import imageio_ffmpeg
import numpy as np


def run_probe(ff, src, out_dir, sample_time):
    os.makedirs(out_dir, exist_ok=True)
    p = subprocess.run([ff, '-i', src], capture_output=True, text=True)
    print('=== SOURCE METADATA ===')
    for line in p.stderr.splitlines():
        if any(k in line for k in ['Input #', 'Duration', 'Stream', 'Display Matrix', 'rotation', 'android']):
            print(' ', line.strip())

    # Check vivo/device metadata tail if present
    try:
        with open(src, 'rb') as f:
            f.seek(max(0, os.path.getsize(src) - 2048))
            tail = f.read()
            idx = tail.find(b'vivo{')
            if idx >= 0:
                print('  DeviceInfo:', tail[idx:idx + 300].decode('utf-8', errors='replace'))
    except OSError:
        pass

    # Extract 5 orientation candidate frames at sample_time
    candidates = [
        ('orient_autorotate.jpg', [], None),
        ('orient_raw.jpg', ['-display_rotation', '0'], None),
        ('orient_flip180.jpg', ['-display_rotation', '0'], 'hflip,vflip'),
        ('orient_cw90.jpg', ['-display_rotation', '0'], 'transpose=1'),
        ('orient_ccw90.jpg', ['-display_rotation', '0'], 'transpose=2'),
    ]
    print('\n=== ORIENTATION TEST FRAMES ===')
    for fname, in_flags, vf in candidates:
        out_jpg = os.path.join(out_dir, fname)
        cmd = [ff, '-y'] + in_flags + ['-ss', f'{sample_time:.2f}', '-i', src]
        if vf:
            cmd += ['-vf', vf]
        cmd += ['-frames:v', '1', '-q:v', '3', out_jpg]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(out_jpg):
            print('  Saved:', out_jpg)
        else:
            print('  FAILED:', fname, r.stderr[-200:])


def parse_duration_s(ff, src):
    p = subprocess.run([ff, '-i', src], capture_output=True, text=True)
    for line in p.stderr.splitlines():
        if 'Duration:' in line:
            part = line.split('Duration:')[1].split(',')[0].strip()
            h, m, s = part.split(':')
            return int(h) * 3600 + int(m) * 60 + float(s)
    return 0.0


def _drawtext_font_opt():
    """Return an FFmpeg drawtext fontfile option if a common system font exists."""
    candidates = [
        ('C:/Windows/Fonts/arial.ttf', "fontfile='C\\:/Windows/Fonts/arial.ttf':"),
        ('/System/Library/Fonts/Helvetica.ttc', "fontfile='/System/Library/Fonts/Helvetica.ttc':"),
        ('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
         "fontfile='/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf':"),
    ]
    for path, opt in candidates:
        if os.path.exists(path):
            return opt
    return ''


def detect_rally_candidates(x, sr, dur_total=None, max_gap_s=2.8, min_shot_sep_s=0.32):
    """
    Detect sharp shuttle-impact transients in normalized mono audio `x` and cluster
    them into candidate badminton rallies.

    Returns list of candidate dicts with approx_start, approx_end, est_shots,
    suggested_clip_start, suggested_clip_end, last_hit_at, peak_amp, likely_highlight.
    """
    if len(x) < max(160, int(sr * 0.2)):
        return []
    if dur_total is None:
        dur_total = len(x) / float(sr)

    hp = np.abs(np.diff(x.astype(np.float32), prepend=0.0))
    hop = max(1, int(round(sr * 0.01)))  # 10ms frames
    n_bins = len(hp) // hop
    if n_bins < 10:
        return []

    framed = hp[:n_bins * hop].reshape(n_bins, hop)
    peak_env = np.max(framed, axis=1)
    rms_env = np.sqrt(np.mean(framed * framed, axis=1)) + 1e-6
    crest = peak_env / rms_env

    # Adaptive impulse threshold
    noise_floor = float(np.percentile(peak_env, 75))
    p92 = float(np.percentile(peak_env, 92))
    hit_thresh = max(0.035, noise_floor * 2.5, p92 * 0.55)

    # Local median background (~0.5s window) to reject sustained shouts/cheering
    win = 25  # +/- 0.25s
    local_bg = np.empty_like(peak_env)
    for i in range(n_bins):
        a = max(0, i - win)
        b = min(n_bins, i + win + 1)
        local_bg[i] = float(np.median(peak_env[a:b]))

    cand_bins = np.where((peak_env >= hit_thresh) & (peak_env >= local_bg * 2.1) & (crest >= 1.8))[0]
    if len(cand_bins) == 0:
        return []

    # Greedy peak picking with refractory spacing (min_shot_sep_s)
    min_sep_bins = max(1, int(round(min_shot_sep_s / 0.01)))
    order = cand_bins[np.argsort(peak_env[cand_bins])[::-1]]
    taken = np.zeros(n_bins, dtype=bool)
    hit_bins = []
    for idx in order:
        lo = max(0, idx - min_sep_bins)
        hi = min(n_bins, idx + min_sep_bins + 1)
        if not np.any(taken[lo:hi]):
            taken[idx] = True
            hit_bins.append(int(idx))
    hit_bins.sort()

    # Cluster consecutive hits separated by <= max_gap_s into rallies
    clusters = []
    cur = [hit_bins[0]]
    for b in hit_bins[1:]:
        if (b - cur[-1]) * 0.01 <= max_gap_s:
            cur.append(b)
        else:
            clusters.append(cur)
            cur = [b]
    clusters.append(cur)

    candidates = []
    for cl in clusters:
        amps = [float(peak_env[b]) for b in cl]
        max_amp = max(amps)
        est_shots = len(cl)
        # Keep >= 2 shots, or 1 loud isolated hit (quick service fault / kill)
        if est_shots < 2 and max_amp < hit_thresh * 1.65:
            continue
        first_t = cl[0] * 0.01
        last_t = cl[-1] * 0.01
        approx_end = min(dur_total, last_t + 0.9)
        dur_s = max(0.5, approx_end - first_t)
        candidates.append({
            'index': len(candidates) + 1,
            'approx_start': round(first_t, 2),
            'approx_end': round(approx_end, 2),
            'suggested_clip_start': round(max(0.0, first_t - 0.7), 2),
            'suggested_clip_end': round(min(dur_total, last_t + 1.1), 2),
            'last_hit_at': round(last_t, 2),
            'duration_s': round(dur_s, 2),
            'est_shots': est_shots,
            'peak_amp': round(max_amp, 4),
            'likely_highlight': bool(est_shots >= 6 or (est_shots >= 4 and dur_s >= 5.0)),
        })
    return candidates


def build_previews_and_audio(
    ff,
    src,
    out_dir,
    rotate_mode,
    chunk_sec=60,
    overlap_sec=2,
    preview_width=960,
    preview_fps=15,
    preview_crf=26,
):
    os.makedirs(out_dir, exist_ok=True)
    dur_total = parse_duration_s(ff, src)
    print(f'\nSource duration: {dur_total:.2f}s | rotate={rotate_mode} | preview={preview_width}w@{preview_fps}fps')

    # 1. Extract 16kHz mono wav, summarize shuttle-hit clusters & export rally_candidates.json
    wav_path = os.path.join(out_dir, 'audio_16k.wav')
    subprocess.run(
        [ff, '-y', '-i', src, '-vn', '-ac', '1', '-ar', '16000', wav_path],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    with wave.open(wav_path, 'rb') as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    hp = np.abs(np.diff(x, prepend=0))
    hop = int(sr * 0.1)
    n_bins = len(hp) // hop
    if n_bins > 0:
        peaks = np.max(hp[:n_bins * hop].reshape(n_bins, hop), axis=1)
        thresh = float(np.percentile(peaks, 85))
        print(f'\n=== AUDIO HIT DENSITY (10s bins, p85={thresh:.4f}) ===')
        for s in range(0, int(dur_total) + 1, 10):
            sl = peaks[s * 10 : (s + 10) * 10]
            if len(sl) == 0:
                break
            cnt = int(np.sum(sl > thresh))
            mx = float(np.max(sl))
            bar = '#' * min(cnt, 40)
            print(f'  {s:3d}s-{s+10:3d}s | hits:{cnt:2d} max:{mx:.2f} | {bar}')

    candidates = detect_rally_candidates(x, sr, dur_total=dur_total)
    cand_path = os.path.join(out_dir, 'rally_candidates.json')
    with open(cand_path, 'w', encoding='utf-8') as f:
        json.dump({
            'source': os.path.abspath(src),
            'duration_s': round(dur_total, 2),
            'candidate_count': len(candidates),
            'likely_highlights': sum(1 for c in candidates if c['likely_highlight']),
            'candidates': candidates,
        }, f, ensure_ascii=False, indent=2)
    print(f'\n=== CANDIDATE RALLIES ({len(candidates)} detected -> {cand_path}) ===')
    for c in candidates:
        mark = '★' if c['likely_highlight'] else ' '
        print(
            f'  {mark} #{c["index"]:02d} [{c["approx_start"]:6.1f}s - {c["approx_end"]:6.1f}s] '
            f'dur={c["duration_s"]:4.1f}s | shots~{c["est_shots"]:2d} | peak={c["peak_amp"]:.2f}'
        )

    # 2. Generate crisp upright timestamped preview chunks with exact source timestamps
    rot_map = {
        'none': '',
        'raw': '',
        'flip180': 'hflip,vflip,',
        'cw90': 'transpose=1,',
        'ccw90': 'transpose=2,',
    }
    rot_vf = rot_map[rotate_mode]
    in_flags = ['-display_rotation', '0'] if rotate_mode != 'none' else []
    font_opt = _drawtext_font_opt()

    print('\n=== PREVIEW CHUNKS ===')
    start = 0
    idx = 0
    while start < dur_total - 0.5:
        dur = min(chunk_sec + overlap_sec, dur_total - start + 0.5)
        out_mp4 = os.path.join(out_dir, f'preview_{idx:02d}_{start:03d}s.mp4')
        draw = (
            f"drawtext={font_opt}"
            f"text='%{{pts\\:hms\\:{start}}} (t=%{{eif\\:t+{start}\\:d}}s)':"
            "x=12:y=12:fontsize=28:fontcolor=yellow:box=1:boxcolor=black@0.75"
        )
        vf = f'{rot_vf}scale={preview_width}:-2,{draw}'
        cmd = [ff, '-y'] + in_flags + [
            '-ss', str(start), '-t', f'{dur:.2f}', '-i', src,
            '-vf', vf, '-r', str(preview_fps),
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', str(preview_crf), '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-ac', '1', '-ar', '48000', '-b:a', '64k',
            out_mp4,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            print(f'  ERROR chunk {idx}:', r.stderr[-400:])
        else:
            sz = os.path.getsize(out_mp4) / (1024 * 1024)
            print(f'  {out_mp4} ({sz:.2f} MB)')
        start += chunk_sec
        idx += 1


def main():
    ap = argparse.ArgumentParser(description='Inspect badminton video and create upright previews.')
    ap.add_argument('--src', required=True, help='Source video path')
    ap.add_argument('--out-dir', required=True, help='Output directory for test frames & previews')
    ap.add_argument('--sample-time', type=float, default=15.0, help='Timestamp (s) for orientation test frames')
    ap.add_argument('--probe-only', action='store_true', help='Only probe metadata and orientation test frames')
    ap.add_argument('--rotate', choices=['none', 'raw', 'flip180', 'cw90', 'ccw90'], default='flip180')
    ap.add_argument('--chunk-sec', type=int, default=60, help='Preview chunk duration in seconds')
    ap.add_argument('--preview-width', type=int, default=960, help='Preview video width (default: 960 -> 960x540)')
    ap.add_argument('--preview-fps', type=int, default=15, help='Preview frame rate (default: 15)')
    ap.add_argument('--preview-crf', type=int, default=26, help='Preview CRF quality (default: 26)')
    args = ap.parse_args()

    ff = imageio_ffmpeg.get_ffmpeg_exe()
    run_probe(ff, args.src, args.out_dir, args.sample_time)
    if not args.probe_only:
        build_previews_and_audio(
            ff,
            args.src,
            args.out_dir,
            args.rotate,
            chunk_sec=args.chunk_sec,
            preview_width=args.preview_width,
            preview_fps=args.preview_fps,
            preview_crf=args.preview_crf,
        )


if __name__ == '__main__':
    main()
