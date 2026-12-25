#!/usr/bin/env python3
"""
Step 4 helper for badminton-highlight-editor:
Zero-drift, sample-exact, calibrated badminton highlight exporter with optional
BWF-style live match scoreboard placed automatically in the cleanest blank corner.

- Preserves native resolution, exact CFR frame rate, BT.709 color, 48kHz stereo audio, 1.0x speed.
- Applies exact upright orientation with 0-degree rotation metadata.
- Applies calibrated --audio-advance-ms (advancing audio earlier relative to video).
- Uses per-clip -copyts seek + exact integer frame/sample slicing to prevent RAM spikes and A/V drift.
- Optional --score-json overlays a crisp 2x-supersampled RGBA BWF scoreboard card via a single
  frame-exact ffconcat overlay stream after rotation, with zero impact on A/V sync.
- Encodes H.264 High@L4.2 with -bf 0 (no B-frame reorder latency, no ctts) and 1s GOP.
- Writes atomically via a temporary file so interrupted runs never corrupt existing outputs.
"""
import argparse
from datetime import date
from itertools import count
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import imageio_ffmpeg

from scoreboard import (
    _probe_video_info,
    build_overlay_ffconcat,
    load_and_resolve_match,
)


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


def export_highlights(
    src,
    out_path,
    clips,
    rotate_mode='flip180',
    fps=60,
    crf=16,
    preset='medium',
    audio_advance_ms=0.0,
    declick_ms=15.0,
    auto_version=False,
    score_json=None,
    score_pos='auto',
    score_scale=1.12,
    score_flash_ms=450.0,
    placement_preview=None,
    round_part=False,
    canvas=None,
):
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    audio_advance_s = audio_advance_ms / 1000.0
    declick_s = declick_ms / 1000.0

    resolved_match = None
    highlights = None
    if score_json:
        resolved_match = load_and_resolve_match(score_json)
        if resolved_match['errors']:
            raise ValueError('Score JSON validation errors:\n  ' + '\n  '.join(resolved_match['errors']))
        highlights = resolved_match['highlights']
        if not highlights:
            raise ValueError(f'No rallies with "highlight": true found in {score_json}')
        if clips is None:
            clips = [(h['clip_start'], h['clip_end']) for h in highlights]
        elif len(clips) != len(highlights):
            raise ValueError(
                f'Mismatch: --clips has {len(clips)} entries, but {score_json} has {len(highlights)} highlights'
            )

    if not clips:
        raise ValueError('Provide --clips or --score-json with highlights')

    cmd = [ff, '-y', '-copyts']
    filter_parts = []
    concat_inputs = []
    clips_plan = []

    total_frames = 0
    total_samples = 0
    for i, (s_raw, e_raw) in enumerate(clips):
        s = round(s_raw * fps) / float(fps)
        e = round(e_raw * fps) / float(fps)
        nf = int(round((e - s) * fps))
        if nf < 1:
            raise ValueError(f'Clip is shorter than one frame: {s_raw}-{e_raw}')
        ns = int(round(nf * 48000.0 / float(fps)))
        dur = nf / float(fps)
        total_frames += nf
        total_samples += ns

        if highlights is not None:
            clips_plan.append({'s': s, 'e': e, 'nf': nf, 'highlight': highlights[i]})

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
            f'atrim=start_sample=0:end_sample={ns},apad=whole_len={ns},asetpts=PTS-STARTPTS'
        )
        if fade_d > 0.0:
            a_chain += f',afade=t=in:st=0:d={fade_d:.4f},afade=t=out:st={fade_out_st:.6f}:d={fade_d:.4f}'
        filter_parts.append(f'{a_chain}[a{i}]')
        concat_inputs.append(f'[v{i}][a{i}]')

    n = len(clips)
    filter_parts.append(''.join(concat_inputs) + f'concat=n={n}:v=1:a=1[vc][aout]')

    rot_out = '[vrot]' if resolved_match is not None else '[vout]'
    if rotate_mode == 'flip180':
        filter_parts.append(f'[vc]hflip,vflip{rot_out}')
    elif rotate_mode == 'cw90':
        filter_parts.append(f'[vc]transpose=1{rot_out}')
    elif rotate_mode == 'ccw90':
        filter_parts.append(f'[vc]transpose=2{rot_out}')
    else:
        filter_parts.append(f'[vc]null{rot_out}')

    sb_workdir = None
    placement_info = None
    if resolved_match is not None:
        frame_w, frame_h, _ = _probe_video_info(ff, src, rotate_mode)
        sb_workdir = tempfile.mkdtemp(prefix='badminton_sb_')
        ffconcat_path, sb_x, sb_y, placement_info = build_overlay_ffconcat(
            resolved_match=resolved_match,
            clips_plan=clips_plan,
            fps=fps,
            frame_w=frame_w,
            frame_h=frame_h,
            work_dir=sb_workdir,
            src_video=src,
            rotate_mode=rotate_mode,
            pos_spec=score_pos,
            scale_mult=score_scale,
            flash_sec=score_flash_ms / 1000.0,
            preview_out=placement_preview,
        )
        # Input #n: frame-exact RGBA scoreboard PNG stream
        cmd += ['-f', 'concat', '-safe', '0', '-i', ffconcat_path]
        filter_parts.append(
            f'[{n}:v]fps={fps}:round=near,format=rgba,'
            f'trim=start_frame=0:end_frame={total_frames},setpts=PTS-STARTPTS[sb]'
        )
        filter_parts.append(
            f'[vrot][sb]overlay=x={sb_x}:y={sb_y}:eof_action=repeat:format=yuv420[vout]'
        )

    if canvas:
        # Fit mixed-size footage only after rendering its native scoreboard.
        w, h = canvas
        filter_parts.append(
            f'[vout]scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[fitted]'
        )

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
            '-map', '[fitted]' if canvas else '[vout]',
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
            '-ar', '48000',
            '-ac', '2',
            '-movie_timescale', '48000',
            '-progress', 'pipe:1',
        ]
        if round_part:
            # PCM avoids AAC priming/padding at internal joins. Every video
            # frame spans exactly 1000 ticks in the temporary MOV files.
            cmd += ['-c:a', 'pcm_s16le', '-video_track_timescale', str(fps * 1000), '-f', 'mov']
        else:
            cmd += ['-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart', '-f', 'mp4']
        cmd.append(tmp_out)

        print(f'Exporting {n} clips -> {out_path}')
        print(f'  Planned: {total_frames} frames ({total_frames / fps:.2f}s), {total_samples} audio samples')
        print(f'  Rotate: {rotate_mode} | FPS: {fps} | CRF: {crf} ({preset}) | Audio advance: {audio_advance_ms:+.1f} ms')
        if placement_info is not None:
            print(
                f'  Scoreboard: {placement_info["corner"]} at ({placement_info["x"]}, {placement_info["y"]}) '
                f'| card={placement_info["card_w"]}x{placement_info["card_h"]} '
                f'| format={resolved_match["inferred_format"] or "auto"}-pt'
            )
            if resolved_match['warnings']:
                print(f'  Scoreboard warnings ({len(resolved_match["warnings"])}):')
                for w in resolved_match['warnings']:
                    print(f'    ! {w}')
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, encoding='utf-8', errors='replace')
        dt = time.time() - t0
        if r.returncode != 0:
            print('EXPORT FAILED:\n', r.stderr[-1500:])
            raise SystemExit(r.returncode)

        check_frame_count(r.stdout, total_frames)
        out_path = publish(tmp_out, out_path, auto_version)
        if not round_part:
            print(f'Saved: {out_path}')
        sz_mb = os.path.getsize(out_path) / (1024 * 1024)
        print(f'SUCCESS in {dt:.1f}s | Output size: {sz_mb:.2f} MB')
        return total_frames
    finally:
        if os.path.exists(filter_script):
            os.remove(filter_script)
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        if sb_workdir and os.path.isdir(sb_workdir):
            shutil.rmtree(sb_workdir, ignore_errors=True)


def check_frame_count(progress, expected):
    frames = [int(line.split('=')[1]) for line in progress.splitlines() if line.startswith('frame=')]
    if not frames or frames[-1] != expected:
        raise ValueError(f'Expected {expected} frames, encoded {frames[-1] if frames else "unknown"}')


def main():
    ap = argparse.ArgumentParser(description='Export zero-drift calibrated badminton highlights.')
    ap.add_argument('--src', required=True, help='Source video path')
    dest = ap.add_mutually_exclusive_group()
    dest.add_argument('--workspace', type=Path, default=Path.cwd(),
                      help='Video workspace for daily exports (default: current directory)')
    dest.add_argument('--out', type=Path, help='Explicit destination highlight MP4 path')
    ap.add_argument('--edit-date', type=date.fromisoformat, default=date.today(),
                    help='Local batch date YYYY-MM-DD (default: today)')
    ap.add_argument('--clips', default=None,
                    help='Comma-separated start-end pairs in seconds, e.g. "42.0-55.3,60.2-66.8" '
                         '(optional when --score-json provides highlights)')
    ap.add_argument('--rotate', choices=['none', 'raw', 'flip180', 'cw90', 'ccw90'], default='flip180')
    ap.add_argument('--fps', type=int, default=60)
    ap.add_argument('--crf', type=int, default=16)
    ap.add_argument('--preset', default='medium')
    ap.add_argument('--audio-advance-ms', type=float, default=0.0,
                    help='Advance audio earlier by N ms to compensate camera audio lag (e.g. 90 for vivo X300s)')
    ap.add_argument('--declick-ms', type=float, default=15.0,
                    help='Micro fade-in/out duration at cut boundaries in ms (default: 15)')
    # Scoreboard options
    ap.add_argument('--score-json', default=None,
                    help='Path to match_score.json for BWF live scoreboard overlay')
    ap.add_argument('--score-pos', default='auto',
                    help='Scoreboard position: auto | top-left | top-right | bottom-left | bottom-right | X,Y')
    ap.add_argument('--score-scale', type=float, default=1.12,
                    help='Scoreboard scale multiplier relative to 1080p baseline (default: 1.12)')
    ap.add_argument('--score-flash-ms', type=float, default=450.0,
                    help='Duration of live +1 gold flash on point scored in ms (default: 450)')
    ap.add_argument('--placement-preview', default=None,
                    help='Optional path to save 2x2 blank-zone placement verification JPEG')
    args = ap.parse_args()

    clips = parse_clips(args.clips) if args.clips else None
    if clips is None and not args.score_json:
        ap.error('Either --clips or --score-json must be provided.')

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
        score_json=args.score_json,
        score_pos=args.score_pos,
        score_scale=args.score_scale,
        score_flash_ms=args.score_flash_ms,
        placement_preview=args.placement_preview,
    )


if __name__ == '__main__':
    main()
