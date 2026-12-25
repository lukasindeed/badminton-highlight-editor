#!/usr/bin/env python3
"""
Step 3 & Step 5 helper for badminton-highlight-editor:
- Extracts 48kHz audio and finds sharp shuttlecock impact onsets.
- Generates 60fps (or native FPS) frame contact sheets around each audio onset
  with exact timestamp and ms offset from audio onset (red border = 0 ms).
- In --verify mode, also inspects H.264 Level, B-frame reorder count, MP4 atoms
  (elst/ctts/stts), rotation metadata, exact frame count, and audio sample count.
"""
import argparse
import os
import struct
import subprocess
import wave
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw


def find_loudest_onset(x, sr, t_start, t_end):
    i0 = max(0, int(t_start * sr))
    i1 = min(len(x), int(t_end * sr))
    if i1 <= i0 + 100:
        return None, 0.0
    seg = x[i0:i1]
    hp = np.abs(np.diff(seg, prepend=0))
    pk = int(np.argmax(hp))
    val = float(hp[pk])
    w0 = max(0, pk - int(0.025 * sr))
    onset_rel = int(np.argmax(hp[w0:pk + 1] > 0.2 * val))
    t_onset = (i0 + w0 + onset_rel) / float(sr)
    return t_onset, val


def make_impact_sheet(ff, video_path, rotate_mode, t_onset, out_img, label, pre_s=0.220, post_s=0.115):
    t_a = max(0.0, t_onset - pre_s)
    t_b = t_onset + post_s
    tmp = os.path.join(os.path.dirname(out_img), f'_tmp_{label}')
    os.makedirs(tmp, exist_ok=True)
    for fn in os.listdir(tmp):
        os.remove(os.path.join(tmp, fn))

    rot_map = {
        'none': '',
        'raw': '',
        'flip180': 'hflip,vflip,',
        'cw90': 'transpose=1,',
        'ccw90': 'transpose=2,',
    }
    in_flags = ['-display_rotation', '0'] if rotate_mode != 'none' else []
    seek = max(0.0, t_a - 2.0)
    vf = f'trim=start={t_a:.4f}:end={t_b:.4f},{rot_map[rotate_mode]}scale=384:216,showinfo'
    cmd = [ff, '-v', 'info'] + in_flags + [
        '-ss', f'{seek:.3f}', '-copyts', '-i', video_path,
        '-vf', vf, '-fps_mode', 'passthrough', '-q:v', '3',
        os.path.join(tmp, 'f_%03d.jpg'),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    pts = [float(l.split('pts_time:')[1].split()[0]) for l in p.stderr.splitlines() if 'pts_time:' in l]
    files = sorted(os.listdir(tmp))[:20]
    if not files:
        print(f'  WARNING: no frames extracted for {label}')
        return

    cols = 5
    rows = (len(files) + cols - 1) // cols
    w_im, h_im = 384, 216
    canvas = Image.new('RGB', (cols * w_im, rows * h_im), (0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    for idx, fn in enumerate(files):
        im = Image.open(os.path.join(tmp, fn))
        r, c = divmod(idx, cols)
        canvas.paste(im, (c * w_im, r * h_im))
        t_f = pts[idx] if idx < len(pts) else 0.0
        dt_ms = (t_f - t_onset) * 1000.0
        is_hit = abs(dt_ms) < 10.0
        color = (255, 60, 60) if is_hit else (255, 255, 0)
        draw.rectangle([c * w_im, r * h_im, c * w_im + 275, r * h_im + 24], fill=(0, 0, 0))
        draw.text((c * w_im + 6, r * h_im + 5), f'{label} {t_f:.3f}s ({dt_ms:+.0f}ms)', fill=color)
        if is_hit:
            draw.rectangle(
                [c * w_im + 2, r * h_im + 2, (c + 1) * w_im - 3, (r + 1) * h_im - 3],
                outline=(255, 0, 0), width=4,
            )
    canvas.save(out_img, quality=85)
    print(f'  Saved impact sheet: {out_img} ({len(files)} frames, onset={t_onset:.4f}s)')


def verify_container(ff, video_path, expected_fps=None, expected_duration=None):
    print('=== CONTAINER & STREAM VERIFICATION ===')
    p = subprocess.run([ff, '-i', video_path], capture_output=True, text=True)
    has_rot = False
    for line in p.stderr.splitlines():
        if any(k in line for k in ['Duration', 'Stream', 'Display Matrix', 'rotation']):
            print(' ', line.strip())
            if 'Display Matrix' in line or 'rotation' in line:
                has_rot = True

    # Trace H.264 SPS headers
    pt = subprocess.run(
        [ff, '-v', 'info', '-i', video_path, '-map', '0:v:0', '-c:v', 'copy',
         '-bsf:v', 'trace_headers', '-frames:v', '2', '-f', 'null', '-'],
        capture_output=True, text=True,
    )
    for line in pt.stderr.splitlines():
        if any(k in line for k in ['profile_idc', 'level_idc', 'max_num_ref_frames', 'max_num_reorder_frames']):
            print(' ', line.strip())

    # Exact frame & sample counts
    pv = subprocess.run([ff, '-v', 'info', '-i', video_path, '-map', '0:v:0', '-vf', 'showinfo', '-f', 'null', '-'],
                        capture_output=True, text=True)
    vpts = [float(l.split('pts_time:')[1].split()[0]) for l in pv.stderr.splitlines() if 'pts_time:' in l]
    pa = subprocess.run([ff, '-v', 'info', '-i', video_path, '-map', '0:a:0', '-af', 'ashowinfo', '-f', 'null', '-'],
                        capture_output=True, text=True)
    asamp = sum(int(l.split('nb_samples:')[1].split()[0]) for l in pa.stderr.splitlines() if 'nb_samples:' in l)

    v_dur = (vpts[-1] - vpts[0] + (1.0 / (expected_fps or 60))) if vpts else 0.0
    a_dur = asamp / 48000.0
    print(f'  Video frames: {len(vpts)}, first_pts={vpts[0]:.6f}s, last_pts={vpts[-1]:.6f}s, est_dur={v_dur:.4f}s')
    print(f'  Audio samples: {asamp} ({a_dur:.6f}s), V-A diff={(v_dur - a_dur)*1000:+.2f} ms')
    print(f'  Rotation metadata present: {has_rot}')
    if expected_duration is not None:
        print(f'  Duration vs expected ({expected_duration:.2f}s): {(a_dur - expected_duration)*1000:+.2f} ms')

    # Inspect MP4 boxes: elst, ctts, stts
    with open(video_path, 'rb') as f:
        sz_all = os.path.getsize(video_path)
        trak_n = [0]

        def walk(a, b):
            pos = a
            while pos + 8 <= b:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                sz, typ = struct.unpack('>I4s', hdr)
                if sz == 1:
                    sz = struct.unpack('>Q', f.read(8))[0]
                    hsz = 16
                elif sz == 0:
                    sz = b - pos
                    hsz = 8
                else:
                    hsz = 8
                t = typ.decode('latin1', errors='replace')
                if t == 'trak':
                    trak_n[0] += 1
                    print(f'  Track {trak_n[0]}:')
                    walk(pos + hsz, pos + sz)
                elif t in ('moov', 'edts', 'mdia', 'minf', 'stbl'):
                    walk(pos + hsz, pos + sz)
                elif t in ('elst', 'ctts', 'stts'):
                    f.seek(pos + hsz)
                    d = f.read(min(sz - hsz, 96))
                    cnt = struct.unpack('>I', d[4:8])[0]
                    extra = ''
                    if t == 'stts':
                        entries = [struct.unpack('>II', d[8 + i * 8:16 + i * 8]) for i in range(min(cnt, 5))]
                        extra = f' entries={entries}'
                    elif t == 'elst':
                        ver = d[0]
                        off = 8
                        entries = []
                        for _ in range(min(cnt, 4)):
                            if ver == 1:
                                entries.append(struct.unpack('>QqI', d[off:off + 20]))
                                off += 20
                            else:
                                entries.append(struct.unpack('>IiI', d[off:off + 12]))
                                off += 12
                        extra = f' entries={entries}'
                    print(f'    {t}: count={cnt}{extra}')
                pos += sz

        walk(0, sz_all)


def main():
    ap = argparse.ArgumentParser(description='Measure or verify badminton A/V impact sync.')
    ap.add_argument('--video', required=True, help='Video path to inspect')
    ap.add_argument('--out-dir', required=True, help='Output directory for contact sheets')
    ap.add_argument('--rotate', choices=['none', 'raw', 'flip180', 'cw90', 'ccw90'], default='none')
    ap.add_argument('--windows', default='', help='Comma-separated start-end windows (s), e.g. "42-55,91-101"')
    ap.add_argument('--verify', action='store_true', help='Also run full container/stream/sync verification')
    ap.add_argument('--expected-fps', type=int, default=60)
    ap.add_argument('--expected-duration', type=float, default=None)
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    ff = imageio_ffmpeg.get_ffmpeg_exe()

    if args.verify:
        verify_container(ff, args.video, args.expected_fps, args.expected_duration)

    wav_path = os.path.join(args.out_dir, 'audio_48k.wav')
    subprocess.run(
        [ff, '-y', '-i', args.video, '-vn', '-ac', '1', '-ar', '48000', wav_path],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    with wave.open(wav_path, 'rb') as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    total_dur = len(x) / float(sr)

    if args.windows:
        windows = []
        for idx, tok in enumerate(args.windows.split(','), 1):
            a, b = tok.strip().split('-')
            windows.append((f'w{idx}', float(a), float(b)))
    else:
        # Auto-pick 3 evenly spaced windows across the video (early, middle, late)
        span = total_dur / 3.0
        windows = [
            ('early', 0.5, max(1.5, span)),
            ('mid', span, 2.0 * span),
            ('late', 2.0 * span, max(2.0 * span + 1.0, total_dur - 0.5)),
        ]

    print('\n=== IMPACT SYNC CONTACT SHEETS ===')
    pre_s = 0.125 if args.verify else 0.220
    post_s = 0.130 if args.verify else 0.115
    for label, a, b in windows:
        t_onset, amp = find_loudest_onset(x, sr, a, b)
        if t_onset is None:
            continue
        print(f'[{label}] window=[{a:.1f}s, {b:.1f}s] -> loudest onset={t_onset:.4f}s (amp={amp:.3f})')
        out_img = os.path.join(args.out_dir, f'impact_{label}.jpg')
        make_impact_sheet(ff, args.video, args.rotate, t_onset, out_img, label, pre_s=pre_s, post_s=post_s)


if __name__ == '__main__':
    main()
