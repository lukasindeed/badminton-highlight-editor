#!/usr/bin/env python3
"""
Step 1-2 helper for badminton-highlight-editor:
- Inspects source video streams, resolution, FPS, rotation metadata, and device info.
- Extracts orientation test frames (autorotate, raw, flip180, cw90, ccw90) so the
  agent can visually confirm the exact upright, un-mirrored rotation mode.
- Generates lightweight upright timestamped 60s preview chunks + audio hit clusters.
"""
import argparse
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


def build_previews_and_audio(ff, src, out_dir, rotate_mode, chunk_sec=60, overlap_sec=2):
    os.makedirs(out_dir, exist_ok=True)
    dur_total = parse_duration_s(ff, src)
    print(f'\nSource duration: {dur_total:.2f}s | rotate={rotate_mode}')

    # 1. Extract 16kHz mono wav and summarize sharp shuttle-hit clusters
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

    # 2. Generate upright timestamped preview chunks with exact source timestamps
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
            "x=10:y=10:fontsize=24:fontcolor=yellow:box=1:boxcolor=black@0.75"
        )
        vf = f'{rot_vf}scale=640:360,{draw}'
        cmd = [ff, '-y'] + in_flags + [
            '-ss', str(start), '-t', f'{dur:.2f}', '-i', src,
            '-vf', vf, '-r', '10',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '28', '-pix_fmt', 'yuv420p',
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
    args = ap.parse_args()

    ff = imageio_ffmpeg.get_ffmpeg_exe()
    run_probe(ff, args.src, args.out_dir, args.sample_time)
    if not args.probe_only:
        build_previews_and_audio(ff, args.src, args.out_dir, args.rotate, chunk_sec=args.chunk_sec)


if __name__ == '__main__':
    main()
