#!/usr/bin/env python3
"""Publish just this round's highlights, one reel per playing mode."""
import argparse
from datetime import date
import json
from pathlib import Path
import subprocess
import tempfile

import imageio_ffmpeg

from export_highlights import check_frame_count, export_highlights, parse_clips, publish
from scoreboard import _probe_video_info


LABELS = {'singles': '单打', 'doubles': '双打'}


def load_round(manifest):
    """Keep manifest order within each mode. Never scan the shared day folder."""
    rows = json.loads(manifest.read_text(encoding='utf-8-sig'))
    if not isinstance(rows, list) or not rows:
        raise ValueError('Round must be a non-empty JSON array')
    groups = {}
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not row.get('src'):
            raise ValueError(f'Entry {i}: missing src')
        src = (manifest.parent / row['src']).resolve(strict=True)
        if bool(row.get('score_json')) == bool(row.get('clips')):
            raise ValueError(f'Entry {i}: specify exactly one of score_json or clips')
        mode = row.get('mode')
        score = clips = None
        if row.get('score_json'):
            score = manifest.parent / row['score_json']
            score_mode = json.loads(score.read_text(encoding='utf-8')).get('mode')
            if mode is not None and mode != score_mode:
                raise ValueError(f'Entry {i}: mode disagrees with {score}')
            mode = score_mode
        else:
            clips = parse_clips(row['clips'])
        if mode not in LABELS:
            raise ValueError(f'Entry {i}: specify singles or doubles in the score JSON or unscored entry')
        rotate = row.get('rotate', 'flip180')
        if rotate not in ('none', 'raw', 'flip180', 'cw90', 'ccw90'):
            raise ValueError(f'Entry {i}: invalid rotation {rotate}')
        fps = row.get('fps', 60)
        if not isinstance(fps, int) or fps <= 0:
            raise ValueError(f'Entry {i}: expected positive integer fps')
        preview = row.get('placement_preview')
        groups.setdefault(mode, []).append(dict(
            src=str(src), clips=clips, score_json=score, rotate_mode=rotate, fps=fps,
            audio_advance_ms=row.get('audio_advance_ms', 0),
            score_pos=row.get('score_pos', 'auto'),
            placement_preview=str(manifest.parent / preview) if preview else None,
        ))
    return groups


def render_group(ff, jobs, folder):
    """Bound decoder use to one source at a time and encode each stream once."""
    folder.mkdir()
    sizes = [_probe_video_info(ff, job['src'], job['rotate_mode'])[:2] for job in jobs]
    canvas = max(sizes, key=lambda size: size[0] * size[1]) if len(set(sizes)) > 1 else None
    fps = max(job['fps'] for job in jobs)
    if canvas or any(job['fps'] != fps for job in jobs):
        print(f'Mixed sources: fitting to {canvas or sizes[0]} at {fps} fps, original speed')

    parts = []
    frames = 0
    for i, job in enumerate(jobs):
        part = folder / f'{i}.mov'
        frames += export_highlights(out_path=part, round_part=True, canvas=canvas,
                                    **dict(job, fps=fps))
        parts.append(f'file {part.name}\n')

    # Generated relative names keep the concat list safe even on Unicode paths.
    playlist = folder / 'parts.ffconcat'
    playlist.write_text(''.join(parts), encoding='ascii')
    output = folder / 'reel.mp4'
    result = subprocess.run([
        ff, '-v', 'error', '-xerror', '-progress', 'pipe:1',
        '-f', 'concat', '-auto_convert', '0', '-i', playlist.name,
        '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy',
        '-bsf:v', 'setts=pts=N*1000:dts=N*1000:duration=1000',
        '-af', 'asetpts=N/SR/TB', '-c:a', 'aac', '-b:a', '256k',
        '-movie_timescale', '48000', '-movflags', '+faststart', output,
    ], cwd=folder, check=True, stdout=subprocess.PIPE, encoding='utf-8')
    check_frame_count(result.stdout, frames)
    print(f'{folder.name}: {frames} frames at {fps} fps ({frames / fps:.6f}s)')
    return output


def export_round(manifest, workspace, edit_date):
    groups = load_round(manifest.resolve())
    day = workspace.resolve() / '精彩剪辑' / edit_date.isoformat()
    day.mkdir(parents=True, exist_ok=True)
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    # Stage on the destination volume. Publish only after all groups render.
    with tempfile.TemporaryDirectory(dir=day, prefix='.round-') as tmp:
        reels = {mode: render_group(ff, jobs, Path(tmp) / mode)
                 for mode, jobs in groups.items()}
        saved = []
        for mode, reel in reels.items():
            dest = day / f'{LABELS[mode]}_精彩剪辑.mp4'
            saved.append(publish(reel, dest, auto_version=True))
            print(f'Saved: {saved[-1]}')
        return saved


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path, help='Ordered round JSON array')
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--edit-date', type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    export_round(args.manifest, args.workspace, args.edit_date)
