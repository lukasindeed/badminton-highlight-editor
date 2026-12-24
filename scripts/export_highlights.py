#!/usr/bin/env python3
"""
Step 4 helper for badminton-highlight-editor:
Zero-drift, sample-exact, calibrated badminton highlight exporter.
- Preserves native resolution, exact CFR frame rate, BT.709 color, 48kHz stereo audio, 1.0x speed.
- Applies exact upright orientation with 0-degree rotation metadata.
- Applies calibrated --audio-advance-ms (advancing audio earlier relative to video).
- Uses per-clip -copyts seek + exact integer frame/sample slicing to prevent RAM spikes and A/V drift.
- Encodes H.264 High@L4.2 with -bf 0 (no B-frame reorder latency, no ctts) and 1s GOP.
- Writes atomically via a temporary file so interrupted runs never corrupt existing outputs.
"""
import argparse
from datetime import date
from itertools import count
import os
from pathlib import Path
import subprocess
import tempfile
import time
import imageio_ffmpeg


def parse_clips(clips_str):
    clips = []
    for tok in clips_str.split(','):
        tok = tok.strip()
        if not tok:
            continue
        a, b = tok.split('-')
        s, e = float(a), float(b)
        if e <= s:
            raise ValueError(f'Invalid clip range: {tok}')
        clips.append((s, e))
    if not clips:
        raise ValueError('No clips provided')
    return clips


def publish(tmp_out, out_path, auto_version):
    """Claim the final name atomically, even when two same-day exports finish together."""
    base = target = Path(out_path)
    for version in count(1):
        if version > 1:
            target = base.with_name(f'{base.stem}_{version:02d}{base.suffix}')
        try:
            if os.name == 'nt':
                os.rename(tmp_out, target)
            else:
                os.link(tmp_out, target)  # Caller unlinks the temporary name.
        except FileExistsError:
            if not auto_version:
                raise
            continue
        return str(target)


def export_highlights(src, out_path, clips, rotate_mode='flip180', fps=60, crf=16,
                      preset='medium', audio_advance_ms=0.0, declick_ms=15.0,
                      auto_version=False):
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    audio_advance_s = audio_advance_ms / 1000.0
    declick_s = declick_ms / 1000.0

    cmd = [ff, '-y', '-copyts']
    filter_parts = []
    concat_inputs = []

    total_frames = 0
    total_samples = 0
    for i, (s_raw, e_raw) in enumerate(clips):
        s = round(s_raw * fps) / float(fps)
        e = round(e_raw * fps) / float(fps)
        nf = int(round((e - s) * fps))
        ns = int(round(nf * 48000.0 / float(fps)))
        dur = nf / float(fps)
        total_frames += nf
        total_samples += ns

        seek = max(0.0, s - 2.5)
        rdur = dur + 4.5 + abs(audio_advance_s)
        a_start = max(0.0, s + audio_advance_s)

        in_flags = []
        if rotate_mode != 'none':
            in_flags += ['-display_rotation', '0']
        in_flags += ['-ss', f'{seek:.3f}', '-t', f'{rdur:.3f}', '-i', src]
        cmd += in_flags

        filter_parts.append(
            f'[{i}:v]fps={fps}:start_time={s:.6f}:round=near,'
            f'trim=start_frame=0:end_frame={nf},setpts=PTS-STARTPTS[v{i}]'
        )
        fade_d = min(declick_s, dur / 4.0)
        fade_out_st = max(0.0, dur - fade_d)
        a_chain = (
            f'[{i}:a]aresample=48000:async=1,'
            f'atrim=start={a_start:.6f},asetpts=PTS-STARTPTS,'
            f'atrim=start_sample=0:end_sample={ns},asetpts=PTS-STARTPTS'
        )
        if fade_d > 0.0:
            a_chain += f',afade=t=in:st=0:d={fade_d:.4f},afade=t=out:st={fade_out_st:.6f}:d={fade_d:.4f}'
        filter_parts.append(f'{a_chain}[a{i}]')
        concat_inputs.append(f'[v{i}][a{i}]')

    n = len(clips)
    filter_parts.append(''.join(concat_inputs) + f'concat=n={n}:v=1:a=1[vc][aout]')
    if rotate_mode == 'flip180':
        filter_parts.append('[vc]hflip,vflip[vout]')
    elif rotate_mode == 'cw90':
        filter_parts.append('[vc]transpose=1[vout]')
    elif rotate_mode == 'ccw90':
        filter_parts.append('[vc]transpose=2[vout]')
    else:
        filter_parts.append('[vc]null[vout]')

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    # Concurrent exports must never share an FFmpeg output, even for identical stems.
    with tempfile.NamedTemporaryFile(dir=Path(out_path).parent, suffix='.export.tmp',
                                     delete=False) as tmp:
        tmp_out = tmp.name

    with tempfile.NamedTemporaryFile('w', suffix='.filter.txt', encoding='utf-8', delete=False) as tf:
        tf.write(';\n'.join(filter_parts))
        filter_script = tf.name

    try:
        cmd += [
            '-/filter_complex', filter_script,
            '-map', '[vout]',
            '-map', '[aout]',
            '-c:v', 'libx264',
            '-profile:v', 'high',
            '-level:v', '4.2',
            '-bf', '0',
            '-g', str(fps),
            '-crf', str(crf),
            '-preset', preset,
            '-x264-params', 'ref=3:vbv-maxrate=28000:vbv-bufsize=56000',
            '-pix_fmt', 'yuv420p',
            '-color_range', 'tv',
            '-colorspace', 'bt709',
            '-color_primaries', 'bt709',
            '-color_trc', 'bt709',
            '-fps_mode', 'cfr',
            '-r', str(fps),
            '-c:a', 'aac',
            '-b:a', '256k',
            '-ar', '48000',
            '-ac', '2',
            '-movflags', '+faststart',
            '-f', 'mp4',
            tmp_out,
        ]

        print(f'Exporting {n} clips -> {out_path}')
        print(f'  Planned: {total_frames} frames ({total_frames / fps:.2f}s), {total_samples} audio samples')
        print(f'  Rotate: {rotate_mode} | FPS: {fps} | CRF: {crf} ({preset}) | Audio advance: {audio_advance_ms:+.1f} ms')
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True)
        dt = time.time() - t0
        if r.returncode != 0:
            print('EXPORT FAILED:\n', r.stderr[-1500:])
            raise SystemExit(r.returncode)

        out_path = publish(tmp_out, out_path, auto_version)
        print(f'Saved: {out_path}')
        sz_mb = os.path.getsize(out_path) / (1024 * 1024)
        print(f'SUCCESS in {dt:.1f}s | Output size: {sz_mb:.2f} MB')
    finally:
        if os.path.exists(filter_script):
            os.remove(filter_script)
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description='Export zero-drift calibrated badminton highlights.')
    ap.add_argument('--src', required=True, help='Source video path')
    dest = ap.add_mutually_exclusive_group()
    dest.add_argument('--workspace', type=Path, default=Path.cwd(),
                      help='Video workspace for daily exports (default: current directory)')
    dest.add_argument('--out', type=Path, help='Explicit destination highlight MP4 path')
    ap.add_argument('--edit-date', type=date.fromisoformat, default=date.today(),
                    help='Local batch date YYYY-MM-DD (default: today)')
    ap.add_argument('--clips', required=True, help='Comma-separated start-end pairs in seconds, e.g. "42.0-55.3,60.2-66.8"')
    ap.add_argument('--rotate', choices=['none', 'flip180', 'cw90', 'ccw90'], default='flip180')
    ap.add_argument('--fps', type=int, default=60)
    ap.add_argument('--crf', type=int, default=16)
    ap.add_argument('--preset', default='medium')
    ap.add_argument('--audio-advance-ms', type=float, default=0.0,
                    help='Advance audio earlier by N ms to compensate camera audio lag (e.g. 90 for vivo X300s)')
    ap.add_argument('--declick-ms', type=float, default=15.0,
                    help='Micro fade-in/out duration at cut boundaries in ms (default: 15)')
    args = ap.parse_args()

    clips = parse_clips(args.clips)
    if args.out is None:
        folder = args.workspace.resolve() / '精彩剪辑' / args.edit_date.isoformat()
        out = folder / f'{Path(args.src).stem}_精彩剪辑.mp4'
    else:
        out = args.out
        if out.exists():
            ap.error(f'Output already exists: {out}. Choose a unique --out path.')

    export_highlights(
        src=args.src,
        out_path=str(out),
        auto_version=args.out is None,
        clips=clips,
        rotate_mode=args.rotate,
        fps=args.fps,
        crf=args.crf,
        preset=args.preset,
        audio_advance_ms=args.audio_advance_ms,
        declick_ms=args.declick_ms,
    )


if __name__ == '__main__':
    main()
