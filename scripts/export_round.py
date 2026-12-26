#!/usr/bin/env python3
"""Publish just this round's highlights, one reel per playing mode.

Features:
- Unified round-level scoreboard layout & joint blank-zone placement so the
  scoreboard stays at the exact same (x, y) pixel position and card dimensions
  across all games/sources in the merged reel (zero corner or width jumps).
- Cross-file match score/set continuity (inherits series set scores, mid-game
  file splits, and joint 15/21-pt format inference across consecutive sources).
- Post-canvas scoreboard overlay + x264 stitchable=1 + adaptive H.264 Level
  (L4.2 for 1080p60, L5.1/L5.2 for 2K/4K60) for seamless stream-copy merging.
- Emits hidden .<stem>.meta.json sidecar metadata and incrementally updates
  精彩回合目录.html in the shared editing-date folder.
"""
import argparse
from datetime import date
from html import escape
import json
import os
from pathlib import Path
import subprocess
import tempfile

import imageio_ffmpeg

from export_highlights import (
    build_sidecar_meta,
    check_frame_count,
    export_highlights,
    format_mmss,
    file_sha256,
    parse_clips,
    publish,
    write_sidecar_meta,
)
from scoreboard import (
    _probe_video_info,
    build_group_scoreboard_plan,
    resolve_round_matches,
    read_manifest,
)


LABELS = {'singles': '单打', 'doubles': '双打'}


def load_round(manifest):
    """Keep manifest order within each mode. Never scan the shared day folder."""
    rows, _ = read_manifest(manifest)
    groups = {}
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not row.get('src'):
            raise ValueError(f'Entry {i}: missing src')
        src = (manifest.parent / row['src']).resolve(strict=True)
        if bool(row.get('score_json')) == bool(row.get('clips')):
            raise ValueError(f'Entry {i}: specify exactly one of score_json or clips')
        mode = row.get('mode')
        score = clips = score_doc = None
        if row.get('score_json'):
            score = (manifest.parent / row['score_json']).resolve(strict=True)
            score_doc = json.loads(score.read_text(encoding='utf-8-sig'))
            score_mode = score_doc.get('mode')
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
            src=str(src),
            clips=clips,
            score_json=score,
            score_doc=score_doc,
            rotate_mode=rotate,
            fps=fps,
            audio_advance_ms=float(row.get('audio_advance_ms', 0)),
            score_pos=row.get('score_pos', 'auto'),
            placement_preview=str((manifest.parent / preview).resolve()) if preview else None,
        ))
    return groups


def _check_audio_advance_consistency(jobs, sizes):
    """Warn when clips with identical video specs have widely diverging audio_advance_ms."""
    by_spec = {}
    for job, sz in zip(jobs, sizes):
        key = (sz, job['fps'], job['rotate_mode'])
        by_spec.setdefault(key, []).append((Path(job['src']).name, job['audio_advance_ms']))
    warnings = []
    for key, items in by_spec.items():
        if len(items) < 2:
            continue
        vals = [v for _, v in items]
        spread = max(vals) - min(vals)
        if spread > 25.0:
            desc = ', '.join(f'{nm}:{v:+.0f}ms' for nm, v in items)
            warnings.append(
                f'Audio advance spread {spread:.0f}ms across same-spec sources ({desc}). '
                f'Verify near-court vs far-court calibration so audio does not lead visual impact!'
            )
    return warnings


def render_group(
    ff,
    mode,
    jobs,
    folder,
    *,
    score_pos='auto',
    allow_pos_fallback=False,
    score_scale=1.12,
    placement_preview_dir=None,
):
    """Bound decoder use to one source at a time, lock unified scoreboard, and encode each stream once."""
    folder.mkdir(parents=True, exist_ok=True)
    sizes = [_probe_video_info(ff, job['src'], job['rotate_mode'])[:2] for job in jobs]
    target_w, target_h = max(sizes, key=lambda size: size[0] * size[1])
    canvas = (target_w, target_h) if len(set(sizes)) > 1 else None
    fps = max(job['fps'] for job in jobs)
    if canvas or any(job['fps'] != fps for job in jobs):
        print(f'Mixed sources ({mode}): fitting to {target_w}x{target_h} at {fps} fps, original speed')

    for aw in _check_audio_advance_consistency(jobs, sizes):
        print(f'  ! {aw}')

    # 1. Cross-file match timeline resolution for all scored entries in this mode group
    scored_slots = []
    score_docs = []
    for idx, job in enumerate(jobs):
        if job['score_doc'] is not None:
            scored_slots.append(idx)
            score_docs.append((Path(job['score_json']).name, job['score_doc']))

    resolved_matches = [None] * len(jobs)
    if score_docs:
        resolved_list = resolve_round_matches(score_docs)
        for slot_i, rm in zip(scored_slots, resolved_list):
            if rm['errors']:
                raise ValueError('Score JSON validation errors:\n  ' + '\n  '.join(rm['errors']))
            if rm['warnings']:
                print(f'  Scoreboard warnings ({Path(jobs[slot_i]["score_json"]).name}):')
                for w in rm['warnings']:
                    print(f'    ! {w}')
            resolved_matches[slot_i] = rm

    # 2. Unified round-level scoreboard layout & joint blank-zone placement
    joint_preview = None
    if placement_preview_dir:
        joint_preview = str(Path(placement_preview_dir) / f'scoreboard_placement_{mode}.jpg')
    else:
        for job in jobs:
            if job.get('placement_preview'):
                joint_preview = job['placement_preview']
                break

    sb_plan = build_group_scoreboard_plan(
        jobs=jobs,
        resolved_matches=resolved_matches,
        target_w=target_w,
        target_h=target_h,
        score_scale=score_scale,
        global_pos_spec=score_pos,
        allow_pos_fallback=allow_pos_fallback,
        preview_out=joint_preview,
    )
    if sb_plan['joint_placement'] is not None:
        jp = sb_plan['joint_placement']
        print(
            f'Unified scoreboard ({mode}): {jp["corner"]} at ({jp["x"]}, {jp["y"]}) '
            f'| card={jp["card_w"]}x{jp["card_h"]} | show_sets={sb_plan["any_show_sets"]}'
        )
        for pw in sb_plan['warnings']:
            print(f'  ! {pw}')
        if joint_preview:
            print(f'  Saved joint placement preview: {joint_preview}')

    # 3. Export each source part with the shared layout & locked placement
    parts = []
    frames = 0
    sources_meta = []
    highlights_meta = []
    games_meta = []
    seen_games = set()

    for i, job in enumerate(jobs):
        part = folder / f'{i}.mov'
        part_summary = {}
        export_kwargs = {
            'src': job['src'],
            'clips': job['clips'],
            'score_json': job['score_json'],
            'rotate_mode': job['rotate_mode'],
            'fps': fps,
            'audio_advance_ms': job['audio_advance_ms'],
            'score_pos': job['score_pos'],
            'score_scale': score_scale,
            'placement_preview': None,  # Joint preview already saved above
            'round_part': True,
            'canvas': (target_w, target_h) if canvas else None,
            'resolved_match_override': resolved_matches[i],
            'layout_override': sb_plan['layout'] if resolved_matches[i] is not None else None,
            'placement_override': sb_plan['per_job_placement'][i],
            'summary_out': part_summary,
        }
        part_frames = export_highlights(out_path=part, **export_kwargs)
        src_name = Path(job['src']).name
        sources_meta.append({
            'src_name': src_name,
            'reel_start_frame': frames,
            'reel_end_frame': frames + part_frames,
            'reel_start_s': round(frames / float(fps), 4),
            'duration_s': round(part_frames / float(fps), 4),
            'audio_advance_ms': job['audio_advance_ms'],
            'scoreboard': (
                {
                    'corner': sb_plan['per_job_placement'][i]['corner'],
                    'x': sb_plan['per_job_placement'][i]['x'],
                    'y': sb_plan['per_job_placement'][i]['y'],
                }
                if sb_plan['per_job_placement'][i]
                else None
            ),
        })

        rm = resolved_matches[i]
        for rec in part_summary.get('clips', []):
            abs_start_f = frames + rec['start_frame']
            abs_end_f = frames + rec['end_frame']
            abs_score_f = frames + rec['score_at_frame']
            item = {
                'src_name': src_name,
                'src_start_s': rec['src_start_s'],
                'src_end_s': rec['src_end_s'],
                'reel_start_s': round(abs_start_f / float(fps), 4),
                'reel_end_s': round(abs_end_f / float(fps), 4),
                'reel_score_at_s': round(abs_score_f / float(fps), 4),
                'duration_s': round(rec['nf'] / float(fps), 4),
            }
            hl = rec['highlight']
            if hl is not None:
                gkey = (hl['series_id'], hl['game_in_series'])
                if gkey not in seen_games:
                    seen_games.add(gkey)
                    # Find final score of this game across all resolved matches in this group (supports file_split)
                    final_sc = hl['score_after']
                    final_st = hl['sets_after']
                    for other_rm in resolved_matches:
                        if other_rm is None:
                            continue
                        for g_obj in other_rm['games']:
                            if g_obj['series_id'] == hl['series_id'] and g_obj['game_in_series'] == hl['game_in_series']:
                                final_sc = g_obj['final_score']
                                final_st = g_obj['final_sets']
                    games_meta.append({
                        'series_id': hl['series_id'],
                        'game_in_series': hl['game_in_series'],
                        'header_text': hl['header_text'],
                        'players': [p['name'] for p in hl['players']],
                        'final_score': final_sc,
                        'final_sets': final_st,
                        'reel_start_s': item['reel_start_s'],
                    })
                item.update({
                    'series_id': hl['series_id'],
                    'game_in_series': hl['game_in_series'],
                    'header_text': hl['header_text'],
                    'players': [p['name'] for p in hl['players']],
                    'score_before': hl['score_before'],
                    'score_after': hl['score_after'],
                    'sets_after': hl['sets_after'],
                    'winner': hl['winner'],
                    'note': hl['note'],
                })
            highlights_meta.append(item)

        frames += part_frames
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

    placements = [p for p in sb_plan['per_job_placement'] if p is not None]
    sb_summary = None
    if placements:
        first = placements[0]
        sb_summary = {key: first[key] for key in ('corner', 'x', 'y', 'card_w', 'card_h')}
        sb_summary['show_sets'] = sb_plan['any_show_sets']
        sb_summary['unified'] = len({(p['x'], p['y'], p['card_w'], p['card_h'])
                                     for p in placements}) == 1
    group_info = {
        'mode': mode,
        'fps': fps,
        'target_size': (target_w, target_h),
        'total_frames': frames,
        'sources_meta': sources_meta,
        'highlights_meta': highlights_meta,
        'games_meta': games_meta,
        'scoreboard_meta': sb_summary,
    }
    return output, group_info


def update_day_index_html(day_folder):
    """Build or incrementally update 精彩回合目录.html for all reels in the shared day folder."""
    day = Path(day_folder)
    mp4s = sorted(
        p for p in day.glob('*.mp4')
        if p.is_file() and not p.name.startswith('.')
    )
    if not mp4s:
        return None

    # Preserve custom or legacy pages byte-for-byte. Only update pages we own.
    marker = '<!-- badminton-highlight-editor:day-index:v1 -->'
    legacy_links = []
    for number in range(1, 1000):
        suffix = '' if number == 1 else f'_{number:02d}'
        index_path = day / f'精彩回合目录{suffix}.html'
        if not index_path.exists() and not index_path.is_symlink():
            break
        if index_path.is_file() and not index_path.is_symlink():
            with index_path.open('rb') as f:
                if marker.encode() in f.read(160):
                    break
            legacy_links.append(f'<a href="{index_path.name}">查看原目录 · {index_path.stem}</a>')
    else:
        raise FileExistsError('No free index name')

    reels_data = []
    total_rallies = 0
    for mp4 in mp4s:
        meta_path = mp4.with_name(f'.{mp4.stem}.meta.json')
        meta = None
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding='utf-8'))
                if not isinstance(meta, dict) or meta.get('sha256') != file_sha256(mp4):
                    print(f'  Ignoring unverified metadata for {mp4.name}')
                    meta = None
            except (OSError, ValueError):
                meta = None
        if meta:
            dur_s = float(meta.get('duration_s', 0.0))
            clips = []
            for h in meta.get('highlights', []):
                sb = h.get('score_before')
                sa = h.get('score_after')
                score_txt = f'{sb[0]}-{sb[1]} → {sa[0]}-{sa[1]}' if (sb and sa) else ''
                players = h.get('players')
                teams_txt = f'{players[0]} vs {players[1]}' if players and len(players) == 2 else ''
                clips.append({
                    't': round(float(h.get('reel_start_s', 0.0)), 2),
                    'stamp': format_mmss(float(h.get('reel_start_s', 0.0))),
                    'dur': round(float(h.get('duration_s', 0.0)), 1),
                    'group': f'{h.get("header_text", "")}  {teams_txt}'.strip(),
                    'score': score_txt,
                    'note': h.get('note') or f'{h.get("src_name", "")} 精彩回合',
                    'source': f'{h.get("src_name", "")} ({format_mmss(float(h.get("src_start_s", 0)))}–{format_mmss(float(h.get("src_end_s", 0)))})',
                })
            total_rallies += len(clips)
            sb = meta.get('scoreboard')
            sb_desc = '纯剪辑'
            if sb:
                sb_desc = (f'计分牌 {sb["corner"]} ({sb["x"]},{sb["y"]})'
                           if sb.get('unified', True) else '计分牌位置按分段设置')
            reels_data.append({
                'name': mp4.name,
                'title': mp4.stem,
                'dur': format_mmss(dur_s),
                'info': f'{meta.get("width", "")}×{meta.get("height", "")} · {meta.get("fps", "")}fps · {sb_desc}',
                'chapters': meta.get('bilibili_chapters', []),
                'clips': clips,
            })
        else:
            reels_data.append({
                'name': mp4.name,
                'title': mp4.stem,
                'dur': '--:--',
                'info': '当日已有成片（无侧车回合记录）',
                'chapters': [],
                'clips': [],
            })

    day_label = escape(day.name)
    data_json = json.dumps(reels_data, ensure_ascii=False).replace('</', '<\\/')
    html = f"""<!doctype html>{marker}<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{day_label} · 羽毛球精彩回合目录</title>
<style>
*{{box-sizing:border-box}}body{{background:#0f1720;color:#f1f5f9;font:15px/1.55 "Microsoft YaHei",system-ui,sans-serif;margin:0 auto;padding:24px 3vw;max-width:1560px;font-variant-numeric:tabular-nums}}
header{{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:12px;margin-bottom:16px}}
h1{{margin:0;font-size:24px}}small,p{{color:#94a3b8;font-size:13px}}
nav{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}}
button{{background:#1e293b;color:inherit;border:1px solid #334155;border-radius:8px;cursor:pointer;padding:10px 14px;text-align:left;font:inherit}}
button:hover{{border-color:#a3e635}}nav .on{{background:#a3e635;color:#0f172a;border-color:#a3e635;font-weight:600}}nav .on small{{color:#1e293b}}
main{{display:grid;grid-template-columns:1.85fr 1fr;gap:20px;align-items:start}}
section{{position:sticky;top:12px}}video{{background:#000;width:100%;aspect-ratio:16/9;border-radius:10px;display:block}}
a{{color:#a3e635;text-decoration:none}}a:hover{{text-decoration:underline}}
.meta{{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:8px 0}}
aside{{max-height:74vh;overflow:auto;padding-right:4px}}
aside button{{width:100%;margin-bottom:6px;border-left:3px solid transparent}}
aside .on{{border-left-color:#a3e635;background:#243548}}
h3{{font-size:13px;margin:12px 0 6px;color:#cbd5e1;letter-spacing:.3px}}
.sc{{float:right;color:#fde047;font-weight:600}}
details{{margin-top:10px;background:#162030;border-radius:8px;padding:8px 12px}}
pre{{margin:6px 0 0;white-space:pre-wrap;font-size:12px;color:#cbd5e1}}
@media(max-width:900px){{main{{grid-template-columns:1fr}}section{{position:static}}aside{{max-height:none}}}}
</style>
<header><h1>羽毛球精彩回合目录 · {day_label}</h1><small>{len(reels_data)} 条成片 / {total_rallies} 个已索引回合</small></header>
{' · '.join(legacy_links)}
<nav></nav><main><section><video controls playsinline preload="metadata"></video>
<div class="meta"><span id="info"></span><a id="open">单独打开成片 ↗</a></div>
<details id="chapBox" style="display:none"><summary>B 站空降章节时间轴参考（点击展开复制）</summary><pre id="chaps"></pre></details>
</section><aside></aside></main>
<script>
const films={data_json},q=s=>document.querySelector(s),v=q('video'),list=q('aside'),nav=q('nav');let cur=null;
films.forEach((f,i)=>{{const b=document.createElement('button'),desc=document.createElement('small');
desc.textContent=f.dur+(f.clips.length?' · '+f.clips.length+' 回合':'');
b.append(f.title,document.createElement('br'),desc);b.onclick=()=>pick(i);nav.append(b)}});
function pick(i){{cur=films[i];[...nav.children].forEach((b,j)=>b.classList.toggle('on',j===i));v.src=encodeURIComponent(cur.name);q('#open').href=v.src;q('#info').textContent=cur.info;
const cb=q('#chapBox');if(cur.chapters&&cur.chapters.length){{cb.style.display='';q('#chaps').textContent=cur.chapters.join('\\n')}}else{{cb.style.display='none'}}
list.replaceChildren();let prev='';cur.clips.forEach((r,j)=>{{if(r.group&&r.group!==prev){{prev=r.group;const h=document.createElement('h3');h.textContent=r.group;list.append(h)}}
const b=document.createElement('button');
const score=document.createElement('span'),stamp=document.createElement('b'),src=document.createElement('small');
score.className='sc';score.textContent=r.score;stamp.textContent=String(j+1).padStart(2,'0')+' · '+r.stamp;
src.textContent='原片 '+r.source;
b.append(score,stamp,' ('+r.dur+'s)',document.createElement('br'),r.note,document.createElement('br'),src);
b.onclick=()=>{{v.currentTime=r.t;v.play().catch(()=>{{}})}};list.append(b)}});if(!cur.clips.length)list.innerHTML='<p>该成片暂无回合索引。</p>';list.scrollTop=0}}
v.ontimeupdate=()=>{{if(!cur||!cur.clips.length)return;let idx=-1;for(let i=0;i<cur.clips.length;i++)if(cur.clips[i].t<=v.currentTime+0.02)idx=i;list.querySelectorAll('button').forEach((b,k)=>b.classList.toggle('on',k===idx))}};
if(films.length)pick(0);
</script></html>
"""
    with tempfile.NamedTemporaryFile('w', dir=day, suffix='.html.tmp', encoding='utf-8', delete=False) as tf:
        tf.write(html)
        tmp_name = tf.name
    os.replace(tmp_name, index_path)
    return index_path


def export_round(
    manifest,
    workspace,
    edit_date,
    *,
    score_pos='auto',
    allow_pos_fallback=False,
    score_scale=1.12,
    prefix='',
    write_meta=True,
    write_index=True,
    placement_preview_dir=None,
):
    _, options = read_manifest(manifest)
    if score_pos == 'auto' and options.get('score_pos'):
        score_pos = str(options['score_pos'])
    if not prefix and options.get('prefix'):
        prefix = str(options['prefix'])
    if any(c in prefix for c in '/\\:') or '\x00' in prefix:
        raise ValueError('Prefix must be a filename component')
    groups = load_round(manifest.resolve())
    day = workspace.resolve() / '精彩剪辑' / edit_date.isoformat()
    day.mkdir(parents=True, exist_ok=True)
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    clean_prefix = prefix.strip().strip('_')
    # Stage on the destination volume. Publish only after all groups render.
    with tempfile.TemporaryDirectory(dir=day, prefix='.round-') as tmp:
        rendered = {}
        for mode, jobs in groups.items():
            reel, info = render_group(
                ff,
                mode,
                jobs,
                Path(tmp) / mode,
                score_pos=score_pos,
                allow_pos_fallback=allow_pos_fallback,
                score_scale=score_scale,
                placement_preview_dir=placement_preview_dir,
            )
            rendered[mode] = (reel, info)

        saved = []
        for mode, (reel, info) in rendered.items():
            if clean_prefix:
                suffix = '精彩合集' if len(groups[mode]) > 1 else '精彩剪辑'
                fname = f'{clean_prefix}_{LABELS[mode]}_{suffix}.mp4'
            else:
                fname = f'{LABELS[mode]}_精彩剪辑.mp4'
            dest = day / fname
            published = publish(reel, dest, auto_version=True)
            saved.append(published)
            print(f'Saved: {published}')
            if write_meta:
                meta = build_sidecar_meta(
                    reel_path=published,
                    mode=mode,
                    fps=info['fps'],
                    target_size=info['target_size'],
                    total_frames=info['total_frames'],
                    sources_meta=info['sources_meta'],
                    highlights_meta=info['highlights_meta'],
                    games_meta=info['games_meta'],
                    scoreboard_meta=info['scoreboard_meta'],
                )
                meta_path = write_sidecar_meta(published, meta)
                print(f'Meta: {meta_path}')

        if write_index:
            idx_path = update_day_index_html(day)
            if idx_path:
                print(f'Index: {idx_path}')
        return saved


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path, help='Ordered round JSON array')
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--edit-date', type=date.fromisoformat, default=date.today())
    parser.add_argument('--score-pos', default='auto',
                        help='Lock round scoreboard corner/coords: auto | top-left | top-right | bottom-left | bottom-right | X,Y')
    parser.add_argument('--allow-pos-fallback', action='store_true',
                        help='Allow a source with severe camera-angle occlusion to fall back to its own best corner')
    parser.add_argument('--score-scale', type=float, default=1.12)
    parser.add_argument('--prefix', default='',
                        help='Optional filename prefix (e.g. "羽超" -> "羽超_双打_精彩合集.mp4")')
    parser.add_argument('--placement-dir', type=Path, default=None,
                        help='Optional scratch directory to save joint scoreboard placement diagnostic JPEGs')
    parser.add_argument('--no-meta', action='store_true', help='Skip writing hidden .meta.json sidecar files')
    parser.add_argument('--no-index', action='store_true', help='Skip generating/updating 精彩回合目录.html')
    args = parser.parse_args()
    export_round(
        args.manifest,
        args.workspace,
        args.edit_date,
        score_pos=args.score_pos,
        allow_pos_fallback=args.allow_pos_fallback,
        score_scale=args.score_scale,
        prefix=args.prefix,
        write_meta=not args.no_meta,
        write_index=not args.no_index,
        placement_preview_dir=args.placement_dir,
    )
