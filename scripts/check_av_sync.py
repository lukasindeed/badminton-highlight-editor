#!/usr/bin/env python3
"""
Step 3 & Step 5 helper for badminton-highlight-editor:
- Extracts 48kHz audio and finds sharp shuttlecock impact onsets using transient
  impulsiveness scoring (rejecting sustained shouts/cheering better than raw peak).
- Generates native-FPS frame contact sheets around each audio onset with exact
  timestamp, ms offset from audio onset (red border = 0 ms), and near-court vs
  far-court visual motion classification (warning against calibrating off far-court
  smashes that carry +30~40 ms physical acoustic travel delay).
- In --verify mode, inspects adaptive H.264 Level (L4.2 for 1080p60, L5.1/5.2 for
  2K/4K60), B-frame reorder count, MP4 atoms (elst/ctts/stts), rotation metadata,
  exact frame count, and audio sample count.
"""
import argparse
import os
import struct
import subprocess
import wave
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw


def find_candidate_onsets(x, sr, t_start, t_end, top_k=1, min_sep_s=0.6):
    """
    Find up to `top_k` crisp shuttle-impact audio onsets in [t_start, t_end].
    Uses transient impulsiveness (peak * crest_factor) over 20ms bins so brief
    racket impacts outscore sustained vocal shouts or ambient rumble.
    Returns list of (t_onset_s, peak_amp) sorted by score descending.
    """
    i0 = max(0, int(t_start * sr))
    i1 = min(len(x), int(t_end * sr))
    if i1 <= i0 + 100:
        return []
    seg = x[i0:i1].astype(np.float32)
    hp = np.abs(np.diff(seg, prepend=0.0))

    bin_n = max(1, int(round(0.02 * sr)))  # 20ms bins
    n_bins = len(hp) // bin_n
    if n_bins < 1:
        pk = int(np.argmax(hp))
        val = float(hp[pk])
        w0 = max(0, pk - int(0.025 * sr))
        onset_rel = int(np.argmax(hp[w0:pk + 1] > 0.2 * val))
        return [((i0 + w0 + onset_rel) / float(sr), val)]

    framed = hp[:n_bins * bin_n].reshape(n_bins, bin_n)
    b_peak = np.max(framed, axis=1)
    b_rms = np.sqrt(np.mean(framed * framed, axis=1)) + 1e-6
    crest = np.clip(b_peak / b_rms, 1.0, 8.0)
    imp_score = b_peak * crest

    min_sep_bins = max(1, int(round(min_sep_s / 0.02)))
    order = np.argsort(imp_score)[::-1]
    chosen_bins = []
    for b in order:
        if b_peak[b] <= 0.0:
            break
        if all(abs(int(b) - prev) >= min_sep_bins for prev in chosen_bins):
            chosen_bins.append(int(b))
            if len(chosen_bins) >= max(1, int(top_k)):
                break

    results = []
    for b in chosen_bins:
        s0 = b * bin_n
        s1 = min(len(hp), (b + 1) * bin_n)
        pk = s0 + int(np.argmax(hp[s0:s1]))
        val = float(hp[pk])
        w0 = max(0, pk - int(0.025 * sr))
        onset_rel = int(np.argmax(hp[w0:pk + 1] > 0.2 * val))
        t_onset = (i0 + w0 + onset_rel) / float(sr)
        results.append((t_onset, val))
    return results


def find_loudest_onset(x, sr, t_start, t_end):
    cands = find_candidate_onsets(x, sr, t_start, t_end, top_k=1)
    if not cands:
        return None, 0.0
    return cands[0]


def classify_impact_court_zone(frames_rgb, pts_list, t_onset):
    """
    Analyze frame-to-frame motion in lower half (near-court) vs upper-mid half (far-court)
    near the acoustic onset to distinguish near-court hits from far-court hits (+30~40ms lag).
    """
    if len(frames_rgb) < 3:
        return {
            'zone': 'unknown',
            'near_energy': 0.0,
            'far_energy': 0.0,
            'near_ratio': 0.5,
            'peak_near_dt_ms': None,
        }
    arr = np.stack(frames_rgb, axis=0).astype(np.float32)  # (N, H, W, 3)
    _, h, w, _ = arr.shape
    ny0, ny1 = int(h * 0.45), int(h * 0.96)
    nx0, nx1 = int(w * 0.05), int(w * 0.95)
    fy0, fy1 = int(h * 0.14), int(h * 0.45)
    fx0, fx1 = int(w * 0.12), int(w * 0.88)

    near_scores = []
    far_scores = []
    dt_list = []
    for k in range(1, len(arr)):
        t_f = pts_list[k] if k < len(pts_list) else t_onset
        dt_ms = (t_f - t_onset) * 1000.0
        # Inspect motion from -140ms to +45ms relative to audio onset
        if -145.0 <= dt_ms <= 50.0:
            diff = np.mean(np.abs(arr[k] - arr[k - 1]), axis=2)
            # Top-5% localized pixel diff captures fast racket swing / player lunge
            ne = float(np.percentile(diff[ny0:ny1, nx0:nx1], 95))
            fe = float(np.percentile(diff[fy0:fy1, fx0:fx1], 95))
            near_scores.append(ne)
            far_scores.append(fe)
            dt_list.append(dt_ms)

    if not near_scores:
        return {
            'zone': 'unknown',
            'near_energy': 0.0,
            'far_energy': 0.0,
            'near_ratio': 0.5,
            'peak_near_dt_ms': None,
        }

    near_e = float(np.max(near_scores))
    far_e = float(np.max(far_scores))
    peak_near_dt = float(dt_list[int(np.argmax(near_scores))])
    ratio = near_e / (near_e + far_e + 1e-6)
    if ratio >= 0.56:
        zone = 'near-court'
    elif ratio <= 0.44:
        zone = 'far-court'
    else:
        zone = 'mixed'

    return {
        'zone': zone,
        'near_energy': round(near_e, 2),
        'far_energy': round(far_e, 2),
        'near_ratio': round(ratio, 3),
        'peak_near_dt_ms': round(peak_near_dt, 1),
    }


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
        return None

    images = [Image.open(os.path.join(tmp, fn)).convert('RGB') for fn in files]
    frames_np = [np.asarray(im) for im in images]
    zone_info = classify_impact_court_zone(frames_np, pts, t_onset)

    cols = 5
    rows = (len(files) + cols - 1) // cols
    w_im, h_im = 384, 216
    banner_h = 28
    canvas = Image.new('RGB', (cols * w_im, banner_h + rows * h_im), (14, 20, 30))
    draw = ImageDraw.Draw(canvas)

    zone = zone_info['zone']
    if zone == 'near-court':
        banner_col = (134, 239, 172)
        zone_txt = f'NEAR-COURT dominant (near={zone_info["near_energy"]:.1f}, far={zone_info["far_energy"]:.1f}) - good for calibration'
    elif zone == 'far-court':
        banner_col = (252, 165, 165)
        zone_txt = f'WARNING: FAR-COURT dominant (near={zone_info["near_energy"]:.1f}, far={zone_info["far_energy"]:.1f}) - +30~40ms acoustic lag likely!'
    else:
        banner_col = (253, 224, 71)
        zone_txt = f'MIXED motion (near={zone_info["near_energy"]:.1f}, far={zone_info["far_energy"]:.1f}) - visually confirm near vs far hitter'
    draw.text((8, 6), f'[{label}] onset={t_onset:.4f}s | {zone_txt}', fill=banner_col)

    for idx, im in enumerate(images):
        r, c = divmod(idx, cols)
        x0 = c * w_im
        y0 = banner_h + r * h_im
        canvas.paste(im, (x0, y0))
        t_f = pts[idx] if idx < len(pts) else 0.0
        dt_ms = (t_f - t_onset) * 1000.0
        is_hit = abs(dt_ms) < 10.0
        color = (255, 60, 60) if is_hit else (255, 255, 0)
        draw.rectangle([x0, y0, x0 + 275, y0 + 24], fill=(0, 0, 0))
        draw.text((x0 + 6, y0 + 5), f'{label} {t_f:.3f}s ({dt_ms:+.0f}ms)', fill=color)
        if is_hit:
            draw.rectangle(
                [x0 + 2, y0 + 2, x0 + w_im - 3, y0 + h_im - 3],
                outline=(255, 0, 0), width=4,
            )
    canvas.save(out_img, quality=85)
    print(f'  Saved impact sheet: {out_img} ({len(files)} frames, onset={t_onset:.4f}s, {zone_txt})')
    return zone_info


def _expected_max_level_idc(w, h, fps):
    mb_w = (w + 15) // 16
    mb_h = (h + 15) // 16
    frame_mbs = mb_w * mb_h
    mbps = frame_mbs * (fps or 60)
    if frame_mbs <= 8704 and mbps <= 522240:
        return 42
    if frame_mbs <= 36864 and mbps <= 983040:
        return 51
    return 52


def verify_container(ff, video_path, expected_fps=None, expected_duration=None):
    print('=== CONTAINER & STREAM VERIFICATION ===')
    p = subprocess.run([ff, '-i', video_path], capture_output=True, text=True)
    has_rot = False
    vid_w, vid_h = 1920, 1080
    for line in p.stderr.splitlines():
        if any(k in line for k in ['Duration', 'Stream', 'Display Matrix', 'rotation']):
            print(' ', line.strip())
            if 'Display Matrix' in line or 'rotation' in line:
                has_rot = True
        if 'Video:' in line:
            for tok in line.split(','):
                tok = tok.strip().split(' ')[0]
                if 'x' in tok:
                    parts = tok.split('x')
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        vid_w, vid_h = int(parts[0]), int(parts[1])
                        break

    # Trace H.264 SPS headers
    pt = subprocess.run(
        [ff, '-v', 'info', '-i', video_path, '-map', '0:v:0', '-c:v', 'copy',
         '-bsf:v', 'trace_headers', '-frames:v', '2', '-f', 'null', '-'],
        capture_output=True, text=True,
    )
    level_idc = None
    reorder_frames = None
    for line in pt.stderr.splitlines():
        if any(k in line for k in ['profile_idc', 'level_idc', 'max_num_ref_frames', 'max_num_reorder_frames']):
            print(' ', line.strip())
            if 'level_idc' in line and '=' in line and level_idc is None:
                try:
                    level_idc = int(line.split('=')[-1].strip())
                except ValueError:
                    pass
            if 'max_num_reorder_frames' in line and '=' in line and reorder_frames is None:
                try:
                    reorder_frames = int(line.split('=')[-1].strip())
                except ValueError:
                    pass

    max_allowed_lvl = _expected_max_level_idc(vid_w, vid_h, expected_fps)
    if level_idc is not None:
        lvl_status = 'OK' if level_idc <= max_allowed_lvl else f'WARN (expected <= {max_allowed_lvl})'
        print(f'  H.264 Level check ({vid_w}x{vid_h}@{expected_fps or 60}fps): level_idc={level_idc} [{lvl_status}]')
    if reorder_frames is not None:
        print(f'  B-frame reorder check: max_num_reorder_frames={reorder_frames} [{"OK" if reorder_frames == 0 else "WARN"}]')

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
    ap.add_argument('--top-k', type=int, default=1, help='Number of transient impact peaks to extract per window (default: 1)')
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
        cands = find_candidate_onsets(x, sr, a, b, top_k=args.top_k)
        for rank, (t_onset, amp) in enumerate(cands, 1):
            tag = label if args.top_k == 1 else f'{label}_p{rank}'
            print(f'[{tag}] window=[{a:.1f}s, {b:.1f}s] -> impact onset={t_onset:.4f}s (amp={amp:.3f})')
            out_img = os.path.join(args.out_dir, f'impact_{tag}.jpg')
            make_impact_sheet(ff, args.video, args.rotate, t_onset, out_img, tag, pre_s=pre_s, post_s=post_s)


if __name__ == '__main__':
    main()
