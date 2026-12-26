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
import hashlib
from itertools import count
import json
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
    score_frame,
)


def select_h264_level_and_vbv(width, height, fps):
    """Select H.264 level and VBV limits matching target resolution & FPS (supports up to 4K60)."""
    mb_w = (int(width) + 15) // 16
    mb_h = (int(height) + 15) // 16
    frame_mbs = mb_w * mb_h
    mbps = frame_mbs * int(fps)
    if frame_mbs <= 8704 and mbps <= 522240:
        return '4.2', 28000, 56000
    if frame_mbs <= 36864 and mbps <= 983040:
        return '5.1', 50000, 100000
    return '5.2', 65000, 130000


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def format_mmss(seconds):
    total = max(0, int(round(seconds)))
    mm, ss = divmod(total, 60)
    if mm >= 60:
        hh, mm = divmod(mm, 60)
        return f'{hh:02d}:{mm:02d}:{ss:02d}'
    return f'{mm:02d}:{ss:02d}'


def build_sidecar_meta(
    reel_path,
    mode,
    fps,
    target_size,
    total_frames,
    sources_meta,
    highlights_meta,
    games_meta,
    scoreboard_meta=None,
):
    """Construct lightweight sidecar metadata (.meta.json) for index HTML and Bilibili/Douyin tools."""
    reel = Path(reel_path)
    chapters = []
    if games_meta:
        for gm in games_meta:
            t_str = format_mmss(gm['reel_start_s'])
            p0, p1 = gm['players'][0], gm['players'][1]
            sc = f'{gm["final_score"][0]}-{gm["final_score"][1]}'
            chapters.append(f'{t_str} {gm["header_text"]} {p0} vs {p1} ({sc})')
    elif sources_meta and len(sources_meta) > 1:
        for sm in sources_meta:
            chapters.append(f'{format_mmss(sm["reel_start_s"])} {Path(sm["src_name"]).stem}')

    return {
        'schema_version': 1,
        'reel_file': reel.name,
        'sha256': file_sha256(reel),
        'mode': mode,
        'fps': int(fps),
        'width': int(target_size[0]),
        'height': int(target_size[1]),
        'total_frames': int(total_frames),
        'duration_s': round(total_frames / float(fps), 4),
        'scoreboard': scoreboard_meta,
        'sources': sources_meta,
        'games': games_meta,
        'highlights': highlights_meta,
        'bilibili_chapters': chapters,
    }


def write_sidecar_meta(reel_path, meta_dict):
    reel = Path(reel_path)
    meta_path = reel.with_name(f'.{reel.stem}.meta.json')
    with tempfile.NamedTemporaryFile('w', dir=reel.parent, suffix='.meta.tmp', encoding='utf-8', delete=False) as tf:
        json.dump(meta_dict, tf, ensure_ascii=False, indent=2)
        tmp_name = tf.name
    os.replace(tmp_name, meta_path)
    return meta_path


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
    resolved_match_override=None,
    layout_override=None,
    placement_override=None,
    summary_out=None,
    write_meta=False,
):
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    audio_advance_s = audio_advance_ms / 1000.0
    declick_s = declick_ms / 1000.0

    resolved_match = resolved_match_override
    highlights = None
    if resolved_match is None and score_json:
        resolved_match = load_and_resolve_match(score_json)
    if resolved_match is not None:
        if resolved_match['errors']:
            raise ValueError('Score JSON validation errors:\n  ' + '\n  '.join(resolved_match['errors']))
        highlights = resolved_match['highlights']
        if not highlights:
            raise ValueError(f'No rallies with "highlight": true found in {score_json or "resolved_match"}')
        if clips is None:
            clips = [(h['clip_start'], h['clip_end']) for h in highlights]
        elif len(clips) != len(highlights):
            raise ValueError(
                f'Mismatch: --clips has {len(clips)} entries, but score data has {len(highlights)} highlights'
            )

    if not clips:
        raise ValueError('Provide --clips or --score-json with highlights')

    src_w, src_h, _ = _probe_video_info(ff, src, rotate_mode)
    target_w, target_h = canvas if canvas else (src_w, src_h)
    need_canvas_fit = bool(canvas and (src_w, src_h) != (target_w, target_h))

    cmd = [ff, '-y', '-copyts']
    filter_parts = []
    concat_inputs = []
    clips_plan = []
    clip_records = []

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
        start_frame = total_frames
        total_frames += nf
        total_samples += ns

        hl = highlights[i] if highlights is not None else None
        if hl is not None:
            clips_plan.append({'s': s, 'e': e, 'nf': nf, 'highlight': hl})
            score_f = score_frame(hl['score_at'], s, fps, nf)
        else:
            score_f = min(nf - 1, round(nf * 0.75))

        clip_records.append({
            'src_start_s': s,
            'src_end_s': e,
            'start_frame': start_frame,
            'end_frame': total_frames,
            'nf': nf,
            'score_at_frame': start_frame + score_f,
            'highlight': hl,
        })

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

    # Video pipeline order: Rotate -> Canvas Fit (if mixed resolutions) -> Scoreboard Overlay.
    # Overlaying AFTER canvas fitting guarantees pixel-identical scoreboard size & position across mixed sources.
    rot_out = '[vrot]' if (need_canvas_fit or resolved_match is not None) else '[vout]'
    if rotate_mode == 'flip180':
        filter_parts.append(f'[vc]hflip,vflip{rot_out}')
    elif rotate_mode == 'cw90':
        filter_parts.append(f'[vc]transpose=1{rot_out}')
    elif rotate_mode == 'ccw90':
        filter_parts.append(f'[vc]transpose=2{rot_out}')
    else:
        filter_parts.append(f'[vc]null{rot_out}')

    if need_canvas_fit:
        fit_out = '[vbase]' if resolved_match is not None else '[vout]'
        filter_parts.append(
            f'[vrot]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1{fit_out}'
        )
        sb_base_label = '[vbase]'
    else:
        sb_base_label = '[vrot]'

    sb_workdir = None
    placement_info = None
    if resolved_match is not None:
        sb_workdir = tempfile.mkdtemp(prefix='badminton_sb_')
        ffconcat_path, sb_x, sb_y, placement_info = build_overlay_ffconcat(
            resolved_match=resolved_match,
            clips_plan=clips_plan,
            fps=fps,
            frame_w=src_w,
            frame_h=src_h,
            work_dir=sb_workdir,
            src_video=src,
            rotate_mode=rotate_mode,
            pos_spec=score_pos,
            scale_mult=score_scale,
            flash_sec=score_flash_ms / 1000.0,
            preview_out=placement_preview,
            layout_override=layout_override,
            placement_override=placement_override,
            target_size=(target_w, target_h),
        )
        # Input #n: frame-exact RGBA scoreboard PNG stream rendered directly at target canvas resolution
        cmd += ['-f', 'concat', '-safe', '0', '-i', ffconcat_path]
        filter_parts.append(
            f'[{n}:v]fps={fps}:round=near,format=rgba,'
            f'trim=start_frame=0:end_frame={total_frames},setpts=PTS-STARTPTS[sb]'
        )
        filter_parts.append(
            f'{sb_base_label}[sb]overlay=x={sb_x}:y={sb_y}:eof_action=repeat:format=yuv420[vout]'
        )

    h264_level, vbv_max, vbv_buf = select_h264_level_and_vbv(target_w, target_h, fps)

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
            '-level:v', h264_level,
            '-bf', '0',
            '-g', str(fps),
            '-crf', str(crf),
            '-preset', preset,
            '-x264-params', f'stitchable=1:ref=3:vbv-maxrate={vbv_max}:vbv-bufsize={vbv_buf}',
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
        print(
            f'  Canvas: {target_w}x{target_h} | Rotate: {rotate_mode} | FPS: {fps} | '
            f'H.264 High@L{h264_level} (stitchable=1) | CRF: {crf} ({preset}) | Audio advance: {audio_advance_ms:+.1f} ms'
        )
        if placement_info is not None:
            print(
                f'  Scoreboard: {placement_info["corner"]} at ({placement_info["x"]}, {placement_info["y"]}) '
                f'| card={placement_info["card_w"]}x{placement_info["card_h"]} '
                f'| format={resolved_match["inferred_format"] or "auto"}-pt'
            )
            if resolved_match['warnings'] and resolved_match_override is None:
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

        if summary_out is not None:
            summary_out.update({
                'out_path': out_path,
                'src': src,
                'total_frames': total_frames,
                'fps': fps,
                'target_size': [target_w, target_h],
                'h264_level': h264_level,
                'audio_advance_ms': audio_advance_ms,
                'placement': placement_info,
                'clips': clip_records,
            })

        if write_meta and not round_part:
            src_name = Path(src).name
            hl_meta = []
            games_meta = []
            seen_games = set()
            for rec in clip_records:
                hl = rec['highlight']
                item = {
                    'src_name': src_name,
                    'src_start_s': rec['src_start_s'],
                    'src_end_s': rec['src_end_s'],
                    'reel_start_s': round(rec['start_frame'] / float(fps), 4),
                    'reel_end_s': round(rec['end_frame'] / float(fps), 4),
                    'reel_score_at_s': round(rec['score_at_frame'] / float(fps), 4),
                    'duration_s': round(rec['nf'] / float(fps), 4),
                }
                if hl is not None:
                    gkey = (hl['series_id'], hl['game_in_series'])
                    if gkey not in seen_games:
                        seen_games.add(gkey)
                        g_obj = next(
                            (g for g in resolved_match['games']
                             if g['series_id'] == hl['series_id'] and g['game_in_series'] == hl['game_in_series']),
                            None,
                        )
                        games_meta.append({
                            'series_id': hl['series_id'],
                            'game_in_series': hl['game_in_series'],
                            'header_text': hl['header_text'],
                            'players': [p['name'] for p in hl['players']],
                            'final_score': g_obj['final_score'] if g_obj else hl['score_after'],
                            'final_sets': g_obj['final_sets'] if g_obj else hl['sets_after'],
                            'reel_start_s': item['reel_start_s'],
                        })
                    item.update({
                        'header_text': hl['header_text'],
                        'players': [p['name'] for p in hl['players']],
                        'score_before': hl['score_before'],
                        'score_after': hl['score_after'],
                        'sets_after': hl['sets_after'],
                        'winner': hl['winner'],
                        'note': hl['note'],
                    })
                hl_meta.append(item)
            sb_meta = (
                {
                    'corner': placement_info['corner'],
                    'x': placement_info['x'],
                    'y': placement_info['y'],
                    'card_w': placement_info['card_w'],
                    'card_h': placement_info['card_h'],
                }
                if placement_info
                else None
            )
            meta = build_sidecar_meta(
                reel_path=out_path,
                mode=resolved_match['mode'] if resolved_match else 'unscored',
                fps=fps,
                target_size=(target_w, target_h),
                total_frames=total_frames,
                sources_meta=[{
                    'src_name': src_name,
                    'reel_start_frame': 0,
                    'reel_end_frame': total_frames,
                    'reel_start_s': 0.0,
                    'duration_s': round(total_frames / float(fps), 4),
                    'audio_advance_ms': audio_advance_ms,
                }],
                highlights_meta=hl_meta,
                games_meta=games_meta,
                scoreboard_meta=sb_meta,
            )
            write_sidecar_meta(out_path, meta)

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
        write_meta=True,
    )


if __name__ == '__main__':
    main()
