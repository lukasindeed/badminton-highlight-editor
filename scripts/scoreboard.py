#!/usr/bin/env python3
"""
Scoreboard engine, blank-zone auto-detector, and BWF-style broadcast card renderer
for badminton-highlight-editor.

Features:
- Tracks continuous match rallies across multiple games (15-pt / 21-pt with win-by-2
  deuce and cap: 15->21, 21->30, or custom/uncapped).
- Supports multi-signal new-game detection (score reached, side swap, opponent change,
  match break) while binding scores to player identity (following players across side swaps)
  and resetting match set counters automatically when opponents change.
- Built-in match-log validation: chronological checks, server continuity, singles
  service-box even/odd parity verification, and optional audio score-callout anchors.
- Automatic blank-zone placement: samples upright frames across the match, builds a
  motion/activity heatmap + background edge clutter + ceiling-lamp glare map, evaluates
  the 4 broadcast corners with local sliding refinement, and emits a 2x2 visual
  verification sheet before export.
- Crisp 2x-supersampled RGBA BWF lightweight broadcast card rendering with Pillow
  (jersey color bar, player names, serving dot, optional set column, points box,
  situational badges [局点/加赛/胜局], and live +1 gold flash animation).
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFont


# ---------------------------------------------------------------------------
# Color & Font Helpers
# ---------------------------------------------------------------------------

COLOR_PRESETS = {
    'blue': '#3B82F6',
    'lightblue': '#58B8F0',
    'sky': '#38BDF8',
    'navy': '#60A5FA',
    'white': '#E5E7EB',
    'gray': '#9CA3AF',
    'grey': '#9CA3AF',
    'black': '#64748B',
    'red': '#F43F5E',
    'crimson': '#EF4444',
    'pink': '#F472B6',
    'orange': '#FB923C',
    'yellow': '#FACC15',
    'gold': '#F59E0B',
    'green': '#34D399',
    'teal': '#2DD4BF',
    'purple': '#A78BFA',
    '蓝': '#3B82F6',
    '蓝衣': '#3B82F6',
    '浅蓝': '#58B8F0',
    '浅蓝衣': '#58B8F0',
    '天蓝': '#38BDF8',
    '深蓝': '#60A5FA',
    '白': '#E5E7EB',
    '白衣': '#E5E7EB',
    '灰': '#9CA3AF',
    '灰衣': '#9CA3AF',
    '黑': '#64748B',
    '黑衣': '#64748B',
    '红': '#F43F5E',
    '红衣': '#F43F5E',
    '粉': '#F472B6',
    '橙': '#FB923C',
    '黄': '#FACC15',
    '绿': '#34D399',
    '紫': '#A78BFA',
}

DEFAULT_PLAYER_COLORS = ['#58B8F0', '#F472B6']


def parse_color(val, fallback='#58B8F0'):
    """Parse hex color (#RRGGBB) or preset color name into (R, G, B)."""
    if not val:
        val = fallback
    s = str(val).strip()
    if s.lower() in COLOR_PRESETS:
        s = COLOR_PRESETS[s.lower()]
    elif s in COLOR_PRESETS:
        s = COLOR_PRESETS[s]
    if s.startswith('#') and len(s) == 7:
        try:
            return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
        except ValueError:
            pass
    return parse_color(fallback, '#58B8F0') if val != fallback else (88, 184, 240)


def _find_font_path(kind='cjk_bold'):
    """Locate a crisp cross-platform font for CJK labels or tabular broadcast digits."""
    if kind == 'digits':
        candidates = [
            'C:/Windows/Fonts/bahnschrift.ttf',
            'C:/Windows/Fonts/segoeuib.ttf',
            'C:/Windows/Fonts/arialbd.ttf',
            '/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf',
            '/System/Library/Fonts/HelveticaNeue.ttc',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        ]
    elif kind == 'cjk_regular':
        candidates = [
            'C:/Windows/Fonts/msyh.ttc',
            'C:/Windows/Fonts/simhei.ttf',
            '/System/Library/Fonts/PingFang.ttc',
            '/System/Library/Fonts/STHeiti Medium.ttc',
            '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
            '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        ]
    else:  # cjk_bold
        candidates = [
            'C:/Windows/Fonts/msyhbd.ttc',
            'C:/Windows/Fonts/Dengb.ttf',
            'C:/Windows/Fonts/simhei.ttf',
            'C:/Windows/Fonts/msyh.ttc',
            '/System/Library/Fonts/PingFang.ttc',
            '/System/Library/Fonts/STHeiti Medium.ttc',
            '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
            '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


_FONT_CACHE = {}


def load_font(kind, size):
    size = max(8, int(round(size)))
    key = (kind, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    path = _find_font_path(kind)
    if path:
        try:
            font = ImageFont.truetype(path, size)
            _FONT_CACHE[key] = font
            return font
        except OSError:
            pass
    font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


# ---------------------------------------------------------------------------
# Scoring Rules & Match Timeline Resolution
# ---------------------------------------------------------------------------

def default_cap_for(points_to_win):
    if points_to_win == 21:
        return 30
    if points_to_win == 15:
        return 21
    return None


def is_game_won(s0, s1, points_to_win, cap):
    if points_to_win is None:
        return False
    mx, mn = max(s0, s1), min(s0, s1)
    if cap is not None and mx >= cap:
        return True
    return mx >= points_to_win and (mx - mn) >= 2


def game_winner(s0, s1, points_to_win, cap):
    if not is_game_won(s0, s1, points_to_win, cap):
        return None
    return 0 if s0 > s1 else 1


def is_game_point(s0, s1, points_to_win, cap):
    if points_to_win is None or is_game_won(s0, s1, points_to_win, cap):
        return False
    return is_game_won(s0 + 1, s1, points_to_win, cap) or is_game_won(s0, s1 + 1, points_to_win, cap)


def is_deuce(s0, s1, points_to_win, cap):
    if points_to_win is None or is_game_won(s0, s1, points_to_win, cap):
        return False
    return s0 == s1 and s0 >= (points_to_win - 1)


def _infer_format_from_games(games_raw):
    """Auto-detect 15-pt vs 21-pt format from game score progressions."""
    saw_passed_15_win = False
    saw_15_win = False
    saw_21_win = False
    max_score_seen = 0

    for g in games_raw:
        s0, s1 = list(g.get('start_score', [0, 0]))
        rallies = g.get('rallies', [])
        for idx, r in enumerate(rallies):
            w = r.get('winner')
            if w in (0, 1):
                if w == 0:
                    s0 += 1
                else:
                    s1 += 1
            max_score_seen = max(max_score_seen, s0, s1)
            # If game continued playing after reaching a 15-pt win state, it cannot be 15-pt
            if idx < len(rallies) - 1 and is_game_won(s0, s1, 15, 21):
                saw_passed_15_win = True
        if is_game_won(s0, s1, 21, 30):
            saw_21_win = True
        if is_game_won(s0, s1, 15, 21):
            saw_15_win = True

    if saw_passed_15_win or saw_21_win or max_score_seen >= 22:
        return 21
    if saw_15_win:
        return 15
    return None


def _parse_int_or_auto(val):
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ('', 'auto'):
            return 'auto'
        if s in ('none', 'null', 'uncapped'):
            return None
        return int(s)
    return int(val)


def resolve_match(data):
    """
    Resolve a match JSON dict into a validated, frame-ready timeline of games,
    rallies, and highlight clips with pre/post scores, set counts, serving states,
    situational badges, and validation diagnostics.
    """
    mode = str(data.get('mode', 'singles')).strip().lower()
    top_fmt = _parse_int_or_auto(data.get('format', 'auto'))
    top_cap = _parse_int_or_auto(data.get('cap', 'auto'))
    show_format_badge = bool(data.get('show_format_badge', True))
    force_show_sets = data.get('show_sets', None)
    games_raw = data.get('games', [])

    if not games_raw:
        raise ValueError('match_score JSON must contain at least one entry in "games"')

    inferred_fmt = _infer_format_from_games(games_raw) if top_fmt == 'auto' else top_fmt

    warnings = []
    errors = []

    # First pass: group games into matchup series (so opponent_change resets sets)
    series_keys = []
    series_game_counts = {}
    prev_series_key = None
    series_counter = 0
    for gi, g in enumerate(games_raw):
        players = g.get('players', [])
        if len(players) != 2:
            raise ValueError(f'Game {gi + 1} must define exactly 2 players')
        pnames = (str(players[0].get('name', 'A')).strip(), str(players[1].get('name', 'B')).strip())
        reason = str(g.get('new_game_reason', '')).lower()
        explicit_sid = g.get('series_id')
        if explicit_sid:
            skey = str(explicit_sid)
        else:
            if gi == 0 or 'opponent_change' in reason or pnames != prev_series_key:
                series_counter += 1
            skey = f'series_{series_counter}_{pnames[0]}_{pnames[1]}'
        prev_series_key = pnames
        series_keys.append(skey)
        series_game_counts[skey] = series_game_counts.get(skey, 0) + 1

    # Second pass: walk every game and every rally chronologically
    resolved_games = []
    all_highlights = []
    series_sets_state = {}
    series_game_idx = {}
    last_global_end = -1.0

    for gi, g in enumerate(games_raw):
        skey = series_keys[gi]
        series_game_idx[skey] = series_game_idx.get(skey, 0) + 1
        g_num_in_series = series_game_idx[skey]
        g_num = int(g.get('game', gi + 1))

        g_fmt = _parse_int_or_auto(g.get('points_to_win', 'auto'))
        if g_fmt == 'auto':
            g_fmt = inferred_fmt

        g_cap = _parse_int_or_auto(g.get('cap', top_cap))
        if g_cap == 'auto':
            g_cap = default_cap_for(g_fmt)

        players = []
        for pi, p in enumerate(g['players']):
            name = str(p.get('name', f'P{pi + 1}')).strip() or f'P{pi + 1}'
            color = p.get('color') or DEFAULT_PLAYER_COLORS[pi]
            players.append({
                'name': name,
                'color': color,
                'rgb': parse_color(color, DEFAULT_PLAYER_COLORS[pi]),
                'side': str(p.get('side', 'near' if pi == 0 else 'far')),
            })

        if g.get('start_sets') is not None:
            sets_cur = [int(g['start_sets'][0]), int(g['start_sets'][1])]
        else:
            sets_cur = list(series_sets_state.get(skey, [0, 0]))

        show_sets = (
            bool(force_show_sets)
            if force_show_sets is not None
            else (series_game_counts[skey] >= 2 or sets_cur != [0, 0])
        )

        s0, s1 = [int(x) for x in g.get('start_score', [0, 0])]
        current_server = g.get('initial_server')
        if current_server is not None:
            current_server = int(current_server)

        rallies_raw = g.get('rallies', [])
        resolved_rallies = []
        game_already_won = False

        for ri, r in enumerate(rallies_raw):
            r_start = float(r['start'])
            r_end = float(r['end'])
            if r_end <= r_start:
                errors.append(f'G{g_num} R{ri + 1}: end ({r_end}) <= start ({r_start})')
            if r_start < last_global_end - 0.5:
                warnings.append(
                    f'G{g_num} R{ri + 1}: start ({r_start:.2f}s) overlaps previous rally end ({last_global_end:.2f}s)'
                )
            last_global_end = max(last_global_end, r_end)

            if game_already_won:
                warnings.append(
                    f'G{g_num} R{ri + 1} (t={r_start:.1f}s): rally occurs AFTER game already reached '
                    f'winning score {s0}-{s1} (target={g_fmt}, cap={g_cap}). Check format or missing game break!'
                )

            explicit_server = r.get('server')
            if explicit_server is not None:
                explicit_server = int(explicit_server)
                if current_server is not None and explicit_server != current_server:
                    warnings.append(
                        f'G{g_num} R{ri + 1} (t={r_start:.1f}s): server mismatch — expected '
                        f'{players[current_server]["name"]} (prev winner) but logged {players[explicit_server]["name"]}. '
                        f'Possible missed rally between points!'
                    )
                server_for_rally = explicit_server
            else:
                server_for_rally = current_server

            # Singles service-court even/odd parity check
            serve_box = r.get('serve_box')
            if mode == 'singles' and serve_box and server_for_rally in (0, 1):
                sb_norm = str(serve_box).strip().lower()
                if sb_norm in ('right', 'left', 'r', 'l'):
                    sb_norm = 'right' if sb_norm.startswith('r') else 'left'
                    srv_score = s0 if server_for_rally == 0 else s1
                    expected_box = 'right' if (srv_score % 2 == 0) else 'left'
                    if sb_norm != expected_box:
                        warnings.append(
                            f'G{g_num} R{ri + 1} (t={r_start:.1f}s): singles serve-box parity mismatch! '
                            f'Server {players[server_for_rally]["name"]} has score {srv_score} '
                            f'(expected "{expected_box}" box), but logged "{sb_norm}". Check prior point(s)!'
                        )

            # Optional audio score-callout anchor check (checked against pre-rally score)
            announced = r.get('announced_score')
            if announced is not None and len(announced) == 2:
                ann = [int(announced[0]), int(announced[1])]
                if ann != [s0, s1]:
                    warnings.append(
                        f'G{g_num} R{ri + 1} (t={r_start:.1f}s): announced_score {ann} != tracked pre-rally score {[s0, s1]}!'
                    )

            score_before = [s0, s1]
            sets_before = list(sets_cur)
            winner = r.get('winner')
            if winner is not None:
                winner = int(winner)
                if winner not in (0, 1):
                    errors.append(f'G{g_num} R{ri + 1}: invalid winner={winner} (must be 0, 1, or null)')
                    winner = None

            if winner == 0:
                s0 += 1
            elif winner == 1:
                s1 += 1

            score_after = [s0, s1]
            gw = game_winner(s0, s1, g_fmt, g_cap)
            sets_after = list(sets_cur)
            won_game_on_this_point = False
            if gw is not None and not game_already_won:
                sets_after[gw] += 1
                sets_cur = list(sets_after)
                game_already_won = True
                won_game_on_this_point = True

            # Determine next server (rally scoring: winner serves next; let keeps server)
            next_server = winner if winner in (0, 1) else server_for_rally
            current_server = next_server

            # Situational badges
            badge_before = ''
            if is_game_point(score_before[0], score_before[1], g_fmt, g_cap):
                badge_before = '局点'
            elif is_deuce(score_before[0], score_before[1], g_fmt, g_cap):
                badge_before = '加赛'

            badge_after = ''
            if won_game_on_this_point:
                badge_after = '胜局'
            elif is_game_point(score_after[0], score_after[1], g_fmt, g_cap):
                badge_after = '局点'
            elif is_deuce(score_after[0], score_after[1], g_fmt, g_cap):
                badge_after = '加赛'

            game_label = g.get('label') or f'第{g_num_in_series}局'
            header_text = game_label
            if show_format_badge and g_fmt in (15, 21):
                header_text = f'{game_label} · {g_fmt}分制'

            clip_start = float(r.get('clip_start', r_start))
            clip_end = float(r.get('clip_end', r_end))
            raw_score_at = r.get('score_at')
            if raw_score_at is None:
                score_at = max(clip_start + 0.4, clip_end - 0.85)
            else:
                score_at = float(raw_score_at)

            entry = {
                'game': g_num,
                'game_in_series': g_num_in_series,
                'series_id': skey,
                'rally_index': ri + 1,
                'header_text': header_text,
                'players': players,
                'show_sets': show_sets,
                'points_to_win': g_fmt,
                'cap': g_cap,
                'start': r_start,
                'end': r_end,
                'clip_start': clip_start,
                'clip_end': clip_end,
                'score_at': score_at,
                'winner': winner,
                'server_before': server_for_rally,
                'server_after': next_server,
                'score_before': score_before,
                'score_after': score_after,
                'sets_before': sets_before,
                'sets_after': sets_after,
                'badge_before': badge_before,
                'badge_after': badge_after,
                'won_game': won_game_on_this_point,
                'highlight': bool(r.get('highlight', False)),
                'note': str(r.get('note', '')),
            }
            resolved_rallies.append(entry)
            if entry['highlight']:
                all_highlights.append(entry)

        # If a non-final game ended without hitting target score, still credit set if reason says score_reached or side_swap
        if not game_already_won and gi < len(games_raw) - 1 and g_fmt in (15, 21):
            warnings.append(
                f'G{g_num} ended at {s0}-{s1} (below {g_fmt}-pt win condition) before G{gi + 2} '
                f'(reason="{g.get("new_game_reason", "")}"). Verify whether points were missed or game ended early.'
            )

        series_sets_state[skey] = list(sets_cur)
        resolved_games.append({
            'game': g_num,
            'game_in_series': g_num_in_series,
            'series_id': skey,
            'new_game_reason': g.get('new_game_reason', 'match_start' if gi == 0 else ''),
            'players': players,
            'points_to_win': g_fmt,
            'cap': g_cap,
            'show_sets': show_sets,
            'final_score': [s0, s1],
            'final_sets': list(sets_cur),
            'rallies': resolved_rallies,
        })

    return {
        'mode': mode,
        'inferred_format': inferred_fmt,
        'games': resolved_games,
        'highlights': all_highlights,
        'warnings': warnings,
        'errors': errors,
    }


def load_and_resolve_match(score_json_path):
    with open(score_json_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return resolve_match(data)


# ---------------------------------------------------------------------------
# BWF Lightweight Broadcast Card Renderer (Pillow, 2x Supersampled RGBA)
# ---------------------------------------------------------------------------

def _text_bbox_size(draw, text, font):
    bb = draw.textbbox((0, 0), text, font=font)
    return (bb[2] - bb[0], bb[3] - bb[1], bb[0], bb[1])


def _draw_centered_text(draw, box, text, font, fill, dy_px=0):
    x0, y0, x1, y1 = box
    tw, th, ox, oy = _text_bbox_size(draw, text, font)
    tx = x0 + (x1 - x0 - tw) / 2.0 - ox
    ty = y0 + (y1 - y0 - th) / 2.0 - oy + dy_px
    draw.text((tx, ty), text, font=font, fill=fill)


def _draw_left_vcenter_text(draw, x, y0, y1, text, font, fill, dy_px=0):
    tw, th, ox, oy = _text_bbox_size(draw, text, font)
    tx = x - ox
    ty = y0 + (y1 - y0 - th) / 2.0 - oy + dy_px
    draw.text((tx, ty), text, font=font, fill=fill)


def measure_card_layout(names, show_sets=False, frame_h=1080, scale_mult=1.0):
    """Compute consistent card geometry across all states in a video."""
    s = (frame_h / 1080.0) * scale_mult
    ss = 2  # 2x supersampling for razor-sharp anti-aliasing

    font_name = load_font('cjk_bold', 18 * s * ss)
    tmp = Image.new('RGBA', (16, 16), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(tmp)
    max_name_w = 0
    for nm in names:
        tw, _, _, _ = _text_bbox_size(tdraw, nm, font_name)
        max_name_w = max(max_name_w, tw / ss)

    pad_outer = max(6, int(round(8 * s)))  # transparent margin for drop shadow
    header_h = int(round(25 * s))
    row_h = int(round(37 * s))
    card_h = header_h + row_h * 2 + 1  # +1 for hairline divider

    bar_x = int(round(10 * s))
    bar_w = max(3, int(round(4 * s)))
    name_x = bar_x + bar_w + int(round(9 * s))
    name_col_w = int(round(max(115 * s, min(215 * s, max_name_w + 18 * s))))
    serve_col_w = int(round(22 * s))
    set_col_w = int(round(34 * s)) if show_sets else 0
    set_gap = int(round(6 * s)) if show_sets else 0
    pts_col_w = int(round(50 * s))
    right_pad = int(round(9 * s))

    card_w = name_x + name_col_w + serve_col_w + set_col_w + set_gap + pts_col_w + right_pad
    total_w = card_w + pad_outer * 2
    total_h = card_h + pad_outer * 2

    return {
        'scale': s,
        'ss': ss,
        'pad_outer': pad_outer,
        'card_w': card_w,
        'card_h': card_h,
        'total_w': total_w,
        'total_h': total_h,
        'header_h': header_h,
        'row_h': row_h,
        'bar_x': bar_x,
        'bar_w': bar_w,
        'name_x': name_x,
        'name_col_w': name_col_w,
        'serve_col_w': serve_col_w,
        'set_col_w': set_col_w,
        'set_gap': set_gap,
        'pts_col_w': pts_col_w,
        'right_pad': right_pad,
        'show_sets': show_sets,
    }


def render_scoreboard_card(
    players,
    scores,
    sets=None,
    server=None,
    header_text='第1局',
    badge_text='',
    show_sets=False,
    flash_row=None,
    highlight_row=None,
    layout=None,
    frame_h=1080,
    scale_mult=1.0,
):
    """Render a crisp BWF-style semi-transparent RGBA scoreboard card."""
    if layout is None:
        layout = measure_card_layout(
            [p['name'] for p in players],
            show_sets=show_sets,
            frame_h=frame_h,
            scale_mult=scale_mult,
        )

    s = layout['scale']
    ss = layout['ss']
    W = layout['total_w'] * ss
    H = layout['total_h'] * ss
    po = layout['pad_outer'] * ss
    cw = layout['card_w'] * ss
    ch = layout['card_h'] * ss
    hh = layout['header_h'] * ss
    rh = layout['row_h'] * ss
    rad = int(round(10 * s * ss))

    img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Soft layered drop shadow (no GaussianBlur needed; clean & crisp)
    for step, alpha in [(5, 18), (3, 30), (1, 46)]:
        off = int(round(step * s * ss * 0.7))
        draw.rounded_rectangle(
            [po - off // 2, po + off, po + cw + off // 2, po + ch + off + off // 2],
            radius=rad + off // 2,
            fill=(0, 0, 0, alpha),
        )

    # Main card clipped mask for clean rounded corners on header + rows
    card_layer = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(card_layer)

    # Card body background (deep translucent slate navy)
    cdraw.rectangle([po, po, po + cw, po + ch], fill=(15, 22, 36, 214))

    # Header strip (slightly darker glass)
    cdraw.rectangle([po, po, po + cw, po + hh], fill=(9, 14, 24, 232))
    cdraw.line([(po, po + hh), (po + cw, po + hh)], fill=(255, 255, 255, 28), width=max(1, ss))

    # Header left text
    font_hdr = load_font('cjk_bold', 12.5 * s * ss)
    _draw_left_vcenter_text(
        cdraw,
        po + layout['bar_x'] * ss,
        po,
        po + hh,
        header_text,
        font_hdr,
        fill=(196, 210, 228, 255),
    )

    # Optional situational badge on header right (局点 / 加赛 / 胜局)
    if badge_text:
        font_badge = load_font('cjk_bold', 11.0 * s * ss)
        bw, bh, _, _ = _text_bbox_size(cdraw, badge_text, font_badge)
        pill_pad_x = int(round(7 * s * ss))
        pill_w = bw + pill_pad_x * 2
        pill_h = int(round(17 * s * ss))
        px1 = po + cw - layout['right_pad'] * ss
        px0 = px1 - pill_w
        py0 = po + (hh - pill_h) // 2
        py1 = py0 + pill_h
        if badge_text == '胜局':
            pill_bg = (16, 185, 129, 245)  # emerald
            pill_fg = (7, 17, 24, 255)
        elif badge_text == '加赛':
            pill_bg = (56, 189, 248, 240)  # sky cyan
            pill_fg = (9, 17, 30, 255)
        else:  # 局点 / 赛点
            pill_bg = (245, 158, 11, 248)  # BWF warm gold
            pill_fg = (15, 23, 42, 255)
        cdraw.rounded_rectangle([px0, py0, px1, py1], radius=pill_h // 2, fill=pill_bg)
        _draw_centered_text(cdraw, (px0, py0, px1, py1), badge_text, font_badge, fill=pill_fg)

    # Player rows
    font_name = load_font('cjk_bold', 17.5 * s * ss)
    font_set = load_font('digits', 18.0 * s * ss)
    font_pts = load_font('digits', 23.0 * s * ss)
    font_pts_flash = load_font('digits', 24.5 * s * ss)

    pts_x1 = po + cw - layout['right_pad'] * ss
    pts_x0 = pts_x1 - layout['pts_col_w'] * ss
    if layout['show_sets']:
        set_x1 = pts_x0 - layout['set_gap'] * ss
        set_x0 = set_x1 - layout['set_col_w'] * ss
        serve_cx = set_x0 - (layout['serve_col_w'] * ss) // 2
    else:
        set_x0 = set_x1 = pts_x0
        serve_cx = pts_x0 - (layout['serve_col_w'] * ss) // 2

    for idx in (0, 1):
        ry0 = po + hh + idx * (rh + 1)
        ry1 = ry0 + rh

        # Subtle row highlight during live +1 flash
        if flash_row == idx:
            cdraw.rectangle([po, ry0, po + cw, ry1], fill=(245, 158, 11, 40))

        # Divider between row 0 and row 1
        if idx == 1:
            cdraw.line([(po + layout['bar_x'] * ss, ry0 - 1), (po + cw - layout['right_pad'] * ss, ry0 - 1)],
                       fill=(255, 255, 255, 24), width=max(1, ss // 2))

        # Jersey color vertical pill bar
        p_rgb = players[idx].get('rgb') or parse_color(players[idx].get('color'), DEFAULT_PLAYER_COLORS[idx])
        bx0 = po + layout['bar_x'] * ss
        bx1 = bx0 + layout['bar_w'] * ss
        bar_pad_y = int(round(7 * s * ss))
        cdraw.rounded_rectangle(
            [bx0, ry0 + bar_pad_y, bx1, ry1 - bar_pad_y],
            radius=max(2, (bx1 - bx0) // 2),
            fill=(*p_rgb, 255),
        )

        # Player name
        name_fill = (255, 255, 255, 255) if (server == idx or flash_row == idx or highlight_row == idx) else (222, 232, 244, 245)
        _draw_left_vcenter_text(
            cdraw,
            po + layout['name_x'] * ss,
            ry0,
            ry1,
            players[idx]['name'],
            font_name,
            fill=name_fill,
        )

        # Serving indicator dot (crisp glowing BWF shuttle yellow)
        if server == idx:
            scy = (ry0 + ry1) // 2
            r_outer = int(round(7.0 * s * ss))
            r_inner = int(round(4.0 * s * ss))
            cdraw.ellipse([serve_cx - r_outer, scy - r_outer, serve_cx + r_outer, scy + r_outer],
                          fill=(250, 204, 21, 64))
            cdraw.ellipse([serve_cx - r_inner, scy - r_inner, serve_cx + r_inner, scy + r_inner],
                          fill=(250, 204, 21, 255))

        # Set count box (when multi-game series)
        if layout['show_sets'] and sets is not None:
            sbox_pad = int(round(5 * s * ss))
            sy0, sy1 = ry0 + sbox_pad, ry1 - sbox_pad
            set_won_hl = (badge_text == '胜局' and (flash_row == idx or highlight_row == idx))
            s_bg = (16, 185, 129, 220) if set_won_hl else (255, 255, 255, 18)
            s_fg = (9, 17, 26, 255) if set_won_hl else (186, 200, 218, 245)
            cdraw.rounded_rectangle([set_x0, sy0, set_x1, sy1], radius=int(round(5 * s * ss)), fill=s_bg)
            _draw_centered_text(cdraw, (set_x0, sy0, set_x1, sy1), str(sets[idx]), font_set, fill=s_fg)

        # Points box (rightmost, high-contrast)
        pbox_pad = int(round(4 * s * ss))
        py0, py1 = ry0 + pbox_pad, ry1 - pbox_pad
        prad = int(round(6 * s * ss))
        if flash_row == idx:
            # Live +1 flash in crisp BWF gold!
            cdraw.rounded_rectangle([pts_x0, py0, pts_x1, py1], radius=prad, fill=(245, 158, 11, 252))
            _draw_centered_text(cdraw, (pts_x0, py0, pts_x1, py1), str(scores[idx]), font_pts_flash,
                                fill=(15, 23, 42, 255))
        elif highlight_row == idx:
            # Settled scorer highlight (subtle gold rim + brighter fill)
            cdraw.rounded_rectangle(
                [pts_x0, py0, pts_x1, py1],
                radius=prad,
                fill=(255, 255, 255, 34),
                outline=(245, 158, 11, 225),
                width=max(1, int(round(1.5 * s * ss))),
            )
            _draw_centered_text(cdraw, (pts_x0, py0, pts_x1, py1), str(scores[idx]), font_pts,
                                fill=(254, 240, 138, 255))
        else:
            cdraw.rounded_rectangle([pts_x0, py0, pts_x1, py1], radius=prad, fill=(255, 255, 255, 22))
            _draw_centered_text(cdraw, (pts_x0, py0, pts_x1, py1), str(scores[idx]), font_pts,
                                fill=(248, 250, 252, 255))

    # Apply rounded corner mask to card layer
    mask = Image.new('L', (W, H), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([po, po, po + cw, po + ch], radius=rad, fill=255)
    clipped = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    clipped.paste(card_layer, (0, 0), mask)
    img = Image.alpha_composite(img, clipped)

    # Subtle outer glass rim highlight
    rim_draw = ImageDraw.Draw(img)
    rim_draw.rounded_rectangle(
        [po, po, po + cw, po + ch],
        radius=rad,
        outline=(255, 255, 255, 52),
        width=max(1, int(round(1.1 * s * ss))),
    )

    return img.resize((layout['total_w'], layout['total_h']), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# Automatic Blank-Zone Detection (Motion Heatmap + Edge + Glare)
# ---------------------------------------------------------------------------

def _probe_video_info(ff, src, rotate_mode):
    p = subprocess.run([ff, '-i', src], capture_output=True, encoding='utf-8', errors='replace')
    dur = 0.0
    w, h = 1920, 1080
    for line in p.stderr.splitlines():
        if 'Duration:' in line:
            part = line.split('Duration:')[1].split(',')[0].strip()
            hh, mm, ss_t = part.split(':')
            dur = int(hh) * 3600 + int(mm) * 60 + float(ss_t)
        if 'Video:' in line:
            for tok in line.split(','):
                tok = tok.strip().split(' ')[0]
                if 'x' in tok:
                    parts = tok.split('x')
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        w, h = int(parts[0]), int(parts[1])
                        break
        if rotate_mode == 'none' and 'rotation of' in line:
            if round(float(line.split('rotation of')[1].split()[0])) % 180 == 90:
                w, h = h, w
    if rotate_mode in ('cw90', 'ccw90'):
        w, h = h, w
    return w, h, dur


def _rot_vf_and_flags(rotate_mode):
    rot_map = {
        'none': '',
        'raw': '',
        'flip180': 'hflip,vflip,',
        'cw90': 'transpose=1,',
        'ccw90': 'transpose=2,',
    }
    in_flags = ['-display_rotation', '0'] if rotate_mode != 'none' else []
    return in_flags, rot_map[rotate_mode]


def _extract_single_frame_rgb(ff, src, rotate_mode, t_sec, out_w, out_h):
    in_flags, rot_vf = _rot_vf_and_flags(rotate_mode)
    vf = f'{rot_vf}scale={out_w}:{out_h}'
    cmd = [ff, '-v', 'error'] + in_flags + [
        '-ss', f'{t_sec:.3f}', '-i', src,
        '-vf', vf, '-frames:v', '1',
        '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1',
    ]
    r = subprocess.run(cmd, capture_output=True)
    expected = out_w * out_h * 3
    if r.returncode != 0 or len(r.stdout) < expected:
        return None
    return np.frombuffer(r.stdout[:expected], dtype=np.uint8).reshape((out_h, out_w, 3))


def _max_filter_2d(arr, k=9):
    """Separable 2D max-filter (dilation) in pure numpy."""
    pad = k // 2
    h, w = arr.shape
    padded_x = np.pad(arr, ((0, 0), (pad, pad)), mode='edge')
    tmp = np.full_like(arr, -np.inf)
    for d in range(k):
        tmp = np.maximum(tmp, padded_x[:, d:d + w])
    padded_y = np.pad(tmp, ((pad, pad), (0, 0)), mode='edge')
    out = np.full_like(arr, -np.inf)
    for d in range(k):
        out = np.maximum(out, padded_y[d:d + h, :])
    return out


def _choose_sample_timestamps(dur, clips=None, n_samples=40):
    if clips:
        ts = []
        total_clip_dur = sum(max(0.1, e - s) for s, e in clips)
        for s, e in clips:
            cdur = max(0.1, e - s)
            k = max(2, int(round(n_samples * cdur / total_clip_dur)))
            for j in range(k):
                frac = (j + 0.5) / k
                ts.append(s + frac * cdur)
        # Keep evenly spaced up to n_samples
        if len(ts) > n_samples:
            idxs = np.linspace(0, len(ts) - 1, n_samples).astype(int)
            ts = [ts[i] for i in idxs]
        return sorted(ts)
    t0 = dur * 0.04
    t1 = max(t0 + 1.0, dur * 0.96)
    return list(np.linspace(t0, t1, n_samples))


def detect_blank_zone(
    src,
    rotate_mode,
    card_w,
    card_h,
    pos_spec='auto',
    clips=None,
    n_samples=40,
    preview_out=None,
    sample_card_img=None,
):
    """
    Detect the cleanest blank corner for placing a (card_w x card_h) scoreboard
    without occluding players, shuttle trajectories, net, or glaring ceiling lamps.

    pos_spec: 'auto' | 'top-left' | 'top-right' | 'bottom-left' | 'bottom-right' | 'X,Y'
    Returns dict with chosen (x, y, corner, scores, frame_w, frame_h).
    """
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    frame_w, frame_h, dur = _probe_video_info(ff, src, rotate_mode)

    # Handle explicit X,Y coordinates
    if ',' in str(pos_spec):
        xs, ys = str(pos_spec).split(',', 1)
        x_man = max(0, min(frame_w - card_w, int(round(float(xs)))))
        y_man = max(0, min(frame_h - card_h, int(round(float(ys)))))
        res = {
            'corner': 'custom',
            'x': x_man,
            'y': y_man,
            'frame_w': frame_w,
            'frame_h': frame_h,
            'card_w': card_w,
            'card_h': card_h,
            'candidates': [],
        }
        if preview_out and sample_card_img is not None:
            mid_t = (clips[len(clips) // 2][0] + clips[len(clips) // 2][1]) / 2.0 if clips else dur * 0.5
            raw_full = _extract_single_frame_rgb(ff, src, rotate_mode, mid_t, frame_w, frame_h)
            if raw_full is not None:
                im = Image.fromarray(raw_full).convert('RGBA')
                im.alpha_composite(sample_card_img, (x_man, y_man))
                im.convert('RGB').save(preview_out, quality=90)
        return res

    # Sample upright frames at analysis resolution (480px wide)
    aw = 480
    ah = max(160, int(round(aw * frame_h / float(frame_w))))
    sx = aw / float(frame_w)
    sy = ah / float(frame_h)

    ts = _choose_sample_timestamps(dur, clips=clips, n_samples=n_samples)
    with ThreadPoolExecutor(max_workers=4) as ex:
        frames_list = list(ex.map(lambda t: _extract_single_frame_rgb(ff, src, rotate_mode, t, aw, ah), ts))
    frames = [f for f in frames_list if f is not None]
    if len(frames) < 4:
        raise RuntimeError(f'Could not sample enough frames from {src} (got {len(frames)})')
    arr = np.stack(frames, axis=0).astype(np.float32)  # (N, ah, aw, 3)

    # 1. Static median background + per-frame global brightness normalization
    #    (removes auto-exposure drift & 50/60Hz ceiling lamp flicker false positives)
    median_bg = np.median(arr, axis=0)  # (ah, aw, 3)
    bg_luma = float(np.mean(median_bg)) + 1e-3
    frame_lumas = np.mean(arr, axis=(1, 2, 3), keepdims=True) + 1e-3
    arr_norm = np.clip(arr * (bg_luma / frame_lumas), 0.0, 255.0)
    median_bg_norm = np.median(arr_norm, axis=0)

    # 2. Motion / foreground activity heatmap (catches players, rackets, high shuttles, adjacent court)
    diff = np.max(np.abs(arr_norm - median_bg_norm[None, ...]), axis=3)  # (N, ah, aw)
    p90_diff = np.percentile(diff, 90, axis=0)
    p97_diff = np.percentile(diff, 97, axis=0)
    motion_raw = 0.55 * np.clip((p90_diff - 8.0) / 34.0, 0.0, 1.0) + 0.45 * np.clip((p97_diff - 12.0) / 48.0, 0.0, 1.0)
    motion_map = _max_filter_2d(motion_raw, k=9)  # safety halo around movement

    # 3. Background visual clutter / edge density (banners, logos, net tape, lines)
    gray_bg = 0.299 * median_bg[..., 0] + 0.587 * median_bg[..., 1] + 0.114 * median_bg[..., 2]
    gx = np.abs(np.diff(gray_bg, axis=1, prepend=gray_bg[:, :1]))
    gy = np.abs(np.diff(gray_bg, axis=0, prepend=gray_bg[:1, :]))
    edge_map = np.clip((gx + gy) / 48.0, 0.0, 1.0)

    # 4. Glare / overhead lamp penalty (blazing white lamps)
    glare_map = np.clip((gray_bg - 205.0) / 45.0, 0.0, 1.0)

    # 5. Candidate corner boxes with local sliding refinement
    bw = max(20, int(round(card_w * sx)))
    bh = max(14, int(round(card_h * sy)))
    mx = max(4, int(round(frame_w * 0.014 * sx)))
    my = max(4, int(round(frame_h * 0.018 * sy)))

    corner_biases = {
        'top-left': 0.00,
        'top-right': 0.02,
        'bottom-left': 0.05,
        'bottom-right': 0.07,
    }
    requested = str(pos_spec).strip().lower()
    eval_corners = [requested] if requested in corner_biases else list(corner_biases.keys())

    # Local inward nudge grid (in native 1080p-scaled pixels)
    dx_opts = [int(round(d * sx * (frame_w / 1920.0))) for d in (0, 22, 44)]
    dy_opts = [int(round(d * sy * (frame_h / 1080.0))) for d in (0, 18, 36, 56)]

    candidates = []
    for cname in eval_corners:
        best_for_corner = None
        for dx in dx_opts:
            for dy in dy_opts:
                if cname == 'top-left':
                    x0, y0 = mx + dx, my + dy
                elif cname == 'top-right':
                    x0, y0 = aw - mx - bw - dx, my + dy
                elif cname == 'bottom-left':
                    x0, y0 = mx + dx, ah - my - bh - dy
                else:  # bottom-right
                    x0, y0 = aw - mx - bw - dx, ah - my - bh - dy

                x0 = max(0, min(aw - bw, x0))
                y0 = max(0, min(ah - bh, y0))
                x1, y1 = x0 + bw, y0 + bh

                m_patch = motion_map[y0:y1, x0:x1]
                e_patch = edge_map[y0:y1, x0:x1]
                g_patch = glare_map[y0:y1, x0:x1]

                m_mean = float(np.mean(m_patch))
                m_p90 = float(np.percentile(m_patch, 90))
                e_mean = float(np.mean(e_patch))
                g_mean = float(np.mean(g_patch))
                nudge_pen = 0.004 * (dx + dy)

                cost = (
                    4.6 * m_mean
                    + 2.4 * m_p90
                    + 1.1 * e_mean
                    + 1.35 * g_mean
                    + corner_biases[cname]
                    + nudge_pen
                )
                item = {
                    'corner': cname,
                    'x': int(round(x0 / sx)),
                    'y': int(round(y0 / sy)),
                    'ax0': x0, 'ay0': y0, 'ax1': x1, 'ay1': y1,
                    'cost': round(cost, 4),
                    'motion_mean': round(m_mean, 4),
                    'motion_p90': round(m_p90, 4),
                    'edge_mean': round(e_mean, 4),
                    'glare_mean': round(g_mean, 4),
                }
                if best_for_corner is None or item['cost'] < best_for_corner['cost']:
                    best_for_corner = item
        candidates.append(best_for_corner)

    candidates.sort(key=lambda c: c['cost'])
    winner = candidates[0]
    # Clamp native coordinates cleanly
    winner['x'] = max(0, min(frame_w - card_w, winner['x']))
    winner['y'] = max(0, min(frame_h - card_h, winner['y']))

    # Optional 2x2 visual placement diagnostic sheet
    if preview_out:
        _save_placement_diagnostic(
            ff=ff,
            src=src,
            rotate_mode=rotate_mode,
            frame_w=frame_w,
            frame_h=frame_h,
            ts=ts,
            median_bg=median_bg,
            motion_map=motion_map,
            candidates=candidates,
            winner=winner,
            card_w=card_w,
            card_h=card_h,
            sample_card_img=sample_card_img,
            out_path=preview_out,
        )

    return {
        'corner': winner['corner'],
        'x': winner['x'],
        'y': winner['y'],
        'frame_w': frame_w,
        'frame_h': frame_h,
        'card_w': card_w,
        'card_h': card_h,
        'candidates': candidates,
    }


def _save_placement_diagnostic(
    ff, src, rotate_mode, frame_w, frame_h, ts, median_bg, motion_map,
    candidates, winner, card_w, card_h, sample_card_img, out_path,
):
    """Save a crisp 2x2 verification sheet showing blank-zone selection & real overlay."""
    pw, ph = 960, 540
    title_h = 36
    ah, aw = motion_map.shape

    def wrap_panel(img, title):
        box = Image.new('RGB', (pw, ph + title_h), (14, 20, 30))
        d = ImageDraw.Draw(box)
        d.text((12, 7), title, font=load_font('cjk_bold', 18), fill=(241, 245, 249))
        box.paste(img, (0, title_h))
        return box

    # Panel 1 (Top-Left): Median BG + all 4 corner candidates + cost labels
    bg_img = Image.fromarray(np.clip(median_bg, 0, 255).astype(np.uint8)).resize((pw, ph), Image.Resampling.BILINEAR)
    d1 = ImageDraw.Draw(bg_img)
    f_lbl = load_font('digits', 15)
    for idx, c in enumerate(candidates):
        rx0 = int(round(c['ax0'] * pw / aw))
        ry0 = int(round(c['ay0'] * ph / ah))
        rx1 = int(round(c['ax1'] * pw / aw))
        ry1 = int(round(c['ay1'] * ph / ah))
        is_win = (idx == 0)
        col = (34, 197, 94) if is_win else (250, 204, 21)
        d1.rectangle([rx0, ry0, rx1, ry1], outline=col, width=4 if is_win else 2)
        tag = f'#{idx + 1} {c["corner"]} cost={c["cost"]:.2f} (M={c["motion_mean"]:.2f} G={c["glare_mean"]:.2f})'
        ty = ry1 + 4 if ry1 + 26 < ph else max(4, ry0 - 24)
        tx = min(rx0, pw - 360)
        d1.rectangle([tx, ty, tx + 355, ty + 22], fill=(0, 0, 0))
        d1.text((tx + 5, ty + 3), tag, font=f_lbl, fill=col)

    # Panel 2 (Top-Right): Motion/activity heatmap overlaid on median BG
    bg_f = median_bg.astype(np.float32)
    heat = np.zeros_like(bg_f)
    heat[..., 0] = np.clip(motion_map * 2.0, 0, 1) * 255.0
    heat[..., 1] = np.clip((1.0 - np.abs(motion_map - 0.5) * 2.0), 0, 1) * 200.0 * (motion_map > 0.08)
    heat[..., 2] = np.clip((0.35 - motion_map) / 0.35, 0, 1) * 90.0
    alpha_h = np.clip(motion_map[..., None] * 0.78 + 0.12, 0.12, 0.85)
    blend = np.clip(bg_f * (1.0 - alpha_h) + heat * alpha_h, 0, 255).astype(np.uint8)
    hm_img = Image.fromarray(blend).resize((pw, ph), Image.Resampling.BILINEAR)
    d2 = ImageDraw.Draw(hm_img)
    rx0 = int(round(winner['ax0'] * pw / aw))
    ry0 = int(round(winner['ay0'] * ph / ah))
    rx1 = int(round(winner['ax1'] * pw / aw))
    ry1 = int(round(winner['ay1'] * ph / ah))
    d2.rectangle([rx0, ry0, rx1, ry1], outline=(34, 197, 94), width=4)

    # Panel 3 & 4: Full-res real rally frame with actual rendered scoreboard + 1:1 zoomed crop
    sample_t = ts[len(ts) // 2]
    full_rgb = _extract_single_frame_rgb(ff, src, rotate_mode, sample_t, frame_w, frame_h)
    if full_rgb is None:
        full_im = Image.fromarray(np.clip(median_bg, 0, 255).astype(np.uint8)).resize((frame_w, frame_h)).convert('RGBA')
    else:
        full_im = Image.fromarray(full_rgb).convert('RGBA')

    if sample_card_img is not None:
        full_im.alpha_composite(sample_card_img, (winner['x'], winner['y']))

    p3 = full_im.convert('RGB').resize((pw, ph), Image.Resampling.LANCZOS)

    # Panel 4: 1:1 zoomed view around the placed scoreboard
    cx0 = max(0, winner['x'] - 80)
    cy0 = max(0, winner['y'] - 60)
    cx1 = min(frame_w, cx0 + pw)
    cy1 = min(frame_h, cy0 + ph)
    cx0 = max(0, cx1 - pw)
    cy0 = max(0, cy1 - ph)
    p4 = full_im.convert('RGB').crop((cx0, cy0, cx1, cy1)).resize((pw, ph), Image.Resampling.LANCZOS)

    cell_h = ph + title_h
    canvas = Image.new('RGB', (pw * 2, cell_h * 2), (12, 16, 24))
    canvas.paste(wrap_panel(bg_img, '1. 静态背景与四角空白评分 (绿框=最优)'), (0, 0))
    canvas.paste(wrap_panel(hm_img, '2. 全片运动热力图 (红黄=球员/球路活跃区)'), (pw, 0))
    canvas.paste(wrap_panel(p3, f'3. 实拍帧叠图效果 ({winner["corner"]}, x={winner["x"]}, y={winner["y"]})'), (0, cell_h))
    canvas.paste(wrap_panel(p4, '4. 比分牌区域 1:1 像素细节放大'), (pw, cell_h))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    canvas.save(out_path, quality=90)


# ---------------------------------------------------------------------------
# Frame-Exact Overlay Asset Builder for export_highlights.py
# ---------------------------------------------------------------------------

def build_overlay_ffconcat(
    resolved_match,
    clips_plan,
    fps,
    frame_w,
    frame_h,
    work_dir,
    src_video=None,
    rotate_mode='none',
    pos_spec='auto',
    scale_mult=1.0,
    flash_sec=0.45,
    preview_out=None,
):
    """
    Build frame-exact RGBA scoreboard PNGs + an ffconcat manifest matching clips_plan
    with zero cumulative frame drift (exact microsecond delta tracking).

    clips_plan: list of dicts with keys:
      's': frame-snapped clip start (s)
      'e': frame-snapped clip end (s)
      'nf': exact integer frame count of this clip
      'highlight': corresponding resolved highlight entry (from resolved_match['highlights'])
    Returns: (ffconcat_path, x, y, placement_info)
    """
    os.makedirs(work_dir, exist_ok=True)

    # Measure consistent card dimensions across all players & games in the highlight reel
    all_names = []
    any_show_sets = False
    for cp in clips_plan:
        hl = cp['highlight']
        all_names.extend([p['name'] for p in hl['players']])
        if hl['show_sets']:
            any_show_sets = True

    layout = measure_card_layout(
        names=all_names or ['浅蓝衣', '白衣'],
        show_sets=any_show_sets,
        frame_h=frame_h,
        scale_mult=scale_mult,
    )

    # Render a representative card for placement preview
    sample_hl = clips_plan[min(len(clips_plan) // 2, len(clips_plan) - 1)]['highlight']
    sample_card = render_scoreboard_card(
        players=sample_hl['players'],
        scores=sample_hl['score_after'],
        sets=sample_hl['sets_after'],
        server=sample_hl['server_after'],
        header_text=sample_hl['header_text'],
        badge_text=sample_hl['badge_after'],
        show_sets=any_show_sets,
        flash_row=sample_hl['winner'],
        layout=layout,
    )

    clip_ranges = [(cp['s'], cp['e']) for cp in clips_plan]
    if src_video:
        placement = detect_blank_zone(
            src=src_video,
            rotate_mode=rotate_mode,
            card_w=layout['total_w'],
            card_h=layout['total_h'],
            pos_spec=pos_spec,
            clips=clip_ranges,
            preview_out=preview_out,
            sample_card_img=sample_card,
        )
    else:
        placement = {
            'corner': 'top-left',
            'x': int(round(frame_w * 0.014)),
            'y': int(round(frame_h * 0.018)),
            'frame_w': frame_w,
            'frame_h': frame_h,
            'card_w': layout['total_w'],
            'card_h': layout['total_h'],
            'candidates': [],
        }

    # Build exact integer-frame segments across all clips
    segments = []  # list of (png_path, n_frames)
    flash_frames_target = max(1, int(round(flash_sec * fps)))

    for idx, cp in enumerate(clips_plan):
        nf = int(cp['nf'])
        s_clip = float(cp['s'])
        hl = cp['highlight']
        score_at = float(hl['score_at'])
        winner = hl['winner']

        pre_png = os.path.join(work_dir, f'sb_{idx:03d}_pre.png')
        render_scoreboard_card(
            players=hl['players'],
            scores=hl['score_before'],
            sets=hl['sets_before'],
            server=hl['server_before'],
            header_text=hl['header_text'],
            badge_text=hl['badge_before'],
            show_sets=any_show_sets,
            flash_row=None,
            highlight_row=None,
            layout=layout,
        ).save(pre_png)

        if winner not in (0, 1):
            segments.append((pre_png, nf))
            continue

        score_f = int(round((score_at - s_clip) * fps))
        if score_f >= nf - 2:
            # Point happens at/after clip end -> stay in pre state
            segments.append((pre_png, nf))
            continue

        f_pre = max(1, score_f)
        rem = nf - f_pre
        f_flash = min(flash_frames_target, rem)
        f_post = rem - f_flash

        segments.append((pre_png, f_pre))

        if f_flash > 0:
            flash_png = os.path.join(work_dir, f'sb_{idx:03d}_flash.png')
            render_scoreboard_card(
                players=hl['players'],
                scores=hl['score_after'],
                sets=hl['sets_after'],
                server=hl['server_after'],
                header_text=hl['header_text'],
                badge_text=hl['badge_after'],
                show_sets=any_show_sets,
                flash_row=winner,
                highlight_row=None,
                layout=layout,
            ).save(flash_png)
            segments.append((flash_png, f_flash))

        if f_post > 0:
            post_png = os.path.join(work_dir, f'sb_{idx:03d}_post.png')
            render_scoreboard_card(
                players=hl['players'],
                scores=hl['score_after'],
                sets=hl['sets_after'],
                server=hl['server_after'],
                header_text=hl['header_text'],
                badge_text=hl['badge_after'],
                show_sets=any_show_sets,
                flash_row=None,
                highlight_row=winner,
                layout=layout,
            ).save(post_png)
            segments.append((post_png, f_post))

    # Write ffconcat using cumulative integer-microsecond deltas (zero float drift!)
    ffconcat_path = os.path.join(work_dir, 'scoreboard.ffconcat')
    lines = ['ffconcat version 1.0']
    cum_frames = 0
    prev_us = 0
    for png_path, seg_frames in segments:
        cum_frames += seg_frames
        curr_us = int(round(cum_frames * 1_000_000.0 / float(fps)))
        dur_s = (curr_us - prev_us) / 1_000_000.0
        prev_us = curr_us
        escaped = png_path.replace('\\', '/').replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f'duration {dur_s:.6f}')

    # FFmpeg concat demuxer requires repeating the last file for proper final frame duration
    if segments:
        last_esc = segments[-1][0].replace('\\', '/').replace("'", "'\\''")
        lines.append(f"file '{last_esc}'")

    with open(ffconcat_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')

    return ffconcat_path, placement['x'], placement['y'], placement


# ---------------------------------------------------------------------------
# CLI Commands (validate / detect-zone / render-demo)
# ---------------------------------------------------------------------------

def cmd_validate(args):
    res = load_and_resolve_match(args.score_json)
    print(f'=== MATCH SCORE VALIDATION ({args.score_json}) ===')
    print(f'  Mode: {res["mode"]} | Inferred format: {res["inferred_format"] or "unconfirmed"}-pt')
    print(f'  Games: {len(res["games"])} | Highlights: {len(res["highlights"])}')
    for g in res['games']:
        p0, p1 = g['players'][0]['name'], g['players'][1]['name']
        fs = g['final_score']
        fsets = g['final_sets']
        hl_cnt = sum(1 for r in g['rallies'] if r['highlight'])
        print(
            f'\n  [Game {g["game"]} | series={g["series_id"]} | {g["points_to_win"] or "?"}pt cap={g["cap"]}] '
            f'{p0} vs {p1} -> Score {fs[0]}-{fs[1]} (Sets {fsets[0]}-{fsets[1]}) '
            f'| {len(g["rallies"])} rallies ({hl_cnt} highlights) | reason={g["new_game_reason"]}'
        )
        for r in g['rallies']:
            mark = '★' if r['highlight'] else ' '
            sb = f'{r["score_before"][0]:2d}-{r["score_before"][1]:<2d}'
            sa = f'{r["score_after"][0]:2d}-{r["score_after"][1]:<2d}'
            bdg = f' [{r["badge_before"]}->{r["badge_after"]}]' if (r['badge_before'] or r['badge_after']) else ''
            print(
                f'   {mark} R{r["rally_index"]:02d} [{r["start"]:6.2f}s-{r["end"]:6.2f}s] '
                f'{sb} -> {sa}{bdg} | {r["note"]}'
            )

    if res['warnings']:
        print(f'\n  WARNINGS ({len(res["warnings"])}):')
        for w in res['warnings']:
            print(f'    ! {w}')
    if res['errors']:
        print(f'\n  ERRORS ({len(res["errors"])}):')
        for e in res['errors']:
            print(f'    X {e}')
        raise SystemExit(1)
    print('\n  Validation OK.')


def cmd_detect_zone(args):
    os.makedirs(args.out_dir, exist_ok=True)
    clips = None
    sample_players = [
        {'name': '浅蓝衣', 'color': '#58B8F0', 'rgb': parse_color('#58B8F0')},
        {'name': '白衣', 'color': '#E5E7EB', 'rgb': parse_color('#E5E7EB')},
    ]
    sample_scores = [14, 13]
    sample_sets = [1, 0]
    show_sets = args.show_sets
    header_text = '第2局 · 15分制'
    badge_text = '局点'

    if args.score_json:
        res = load_and_resolve_match(args.score_json)
        if res['highlights']:
            clips = [(h['clip_start'], h['clip_end']) for h in res['highlights']]
            h0 = res['highlights'][len(res['highlights']) // 2]
            sample_players = h0['players']
            sample_scores = h0['score_after']
            sample_sets = h0['sets_after']
            show_sets = any(h['show_sets'] for h in res['highlights'])
            header_text = h0['header_text']
            badge_text = h0['badge_after'] or h0['badge_before']
    elif args.clips:
        clips = []
        for tok in args.clips.split(','):
            tok = tok.strip()
            if tok:
                a, b = tok.split('-')
                clips.append((float(a), float(b)))

    ff = imageio_ffmpeg.get_ffmpeg_exe()
    _, frame_h, _ = _probe_video_info(ff, args.src, args.rotate)
    layout = measure_card_layout(
        [p['name'] for p in sample_players],
        show_sets=show_sets,
        frame_h=frame_h,
        scale_mult=args.scale,
    )
    sample_card = render_scoreboard_card(
        players=sample_players,
        scores=sample_scores,
        sets=sample_sets,
        server=0,
        header_text=header_text,
        badge_text=badge_text,
        show_sets=show_sets,
        flash_row=0,
        layout=layout,
    )
    preview_jpg = os.path.join(args.out_dir, 'scoreboard_placement.jpg')
    placement = detect_blank_zone(
        src=args.src,
        rotate_mode=args.rotate,
        card_w=layout['total_w'],
        card_h=layout['total_h'],
        pos_spec=args.pos,
        clips=clips,
        n_samples=args.samples,
        preview_out=preview_jpg,
        sample_card_img=sample_card,
    )
    json_out = os.path.join(args.out_dir, 'placement.json')
    with open(json_out, 'w', encoding='utf-8') as f:
        json.dump(placement, f, ensure_ascii=False, indent=2)

    print('=== BLANK-ZONE DETECTION ===')
    print(f'  Video: {args.src} ({placement["frame_w"]}x{placement["frame_h"]}, rotate={args.rotate})')
    print(f'  Card size: {placement["card_w"]}x{placement["card_h"]}')
    print(f'  Selected: {placement["corner"]} -> x={placement["x"]}, y={placement["y"]}')
    for c in placement['candidates']:
        print(
            f'    - {c["corner"]:12s} | x={c["x"]:4d} y={c["y"]:4d} | '
            f'cost={c["cost"]:.3f} (motion={c["motion_mean"]:.3f}/{c["motion_p90"]:.3f}, '
            f'edge={c["edge_mean"]:.3f}, glare={c["glare_mean"]:.3f})'
        )
    print(f'  Saved diagnostic preview: {preview_jpg}')
    print(f'  Saved placement JSON: {json_out}')


def cmd_render_demo(args):
    """Render a showcase sheet of scoreboard states for visual design verification."""
    players = [
        {'name': '浅蓝衣', 'color': '#58B8F0', 'rgb': parse_color('#58B8F0')},
        {'name': '白衣', 'color': '#E5E7EB', 'rgb': parse_color('#E5E7EB')},
    ]
    demos = [
        ('正常对攻 (单局无局分列)', dict(scores=[8, 6], sets=[0, 0], server=0, header_text='第1局 · 15分制', badge_text='', show_sets=False, flash_row=None, highlight_row=None)),
        ('得分瞬间 +1 金色闪烁', dict(scores=[9, 6], sets=[0, 0], server=0, header_text='第1局 · 15分制', badge_text='', show_sets=False, flash_row=0, highlight_row=None)),
        ('加赛平分 (14-14 含局分)', dict(scores=[14, 14], sets=[1, 0], server=1, header_text='第2局 · 15分制', badge_text='加赛', show_sets=True, flash_row=None, highlight_row=None)),
        ('局点时刻 (20-19 含局分)', dict(scores=[20, 19], sets=[1, 1], server=0, header_text='第3局 · 21分制', badge_text='局点', show_sets=True, flash_row=None, highlight_row=None)),
        ('胜局瞬间 (21-19 +1 闪烁)', dict(scores=[21, 19], sets=[2, 1], server=0, header_text='第3局 · 21分制', badge_text='胜局', show_sets=True, flash_row=0, highlight_row=None)),
        ('胜局定格 (换边/结算状态)', dict(scores=[21, 19], sets=[2, 1], server=0, header_text='第3局 · 21分制', badge_text='胜局', show_sets=True, flash_row=None, highlight_row=0)),
    ]
    cards = [render_scoreboard_card(players=players, **kw) for _, kw in demos]
    cw = max(c.width for c in cards)
    ch = max(c.height for c in cards)
    cols = 2
    rows = math.ceil(len(cards) / cols)
    pad = 28
    lbl_h = 26
    canvas = Image.new('RGB', (cols * (cw + pad) + pad, rows * (ch + lbl_h + pad) + pad), (32, 74, 62))
    draw = ImageDraw.Draw(canvas)
    font = load_font('cjk_bold', 15)
    for i, ((title, _), card) in enumerate(zip(demos, cards)):
        r, c = divmod(i, cols)
        x = pad + c * (cw + pad)
        y = pad + r * (ch + lbl_h + pad)
        draw.text((x + 6, y), title, font=font, fill=(240, 248, 245))
        canvas.paste(card, (x, y + lbl_h), card)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    canvas.save(args.out)
    print(f'Saved card demo sheet: {args.out}')


def main():
    ap = argparse.ArgumentParser(description='Badminton scoreboard engine, blank-zone detector, and renderer.')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_val = sub.add_parser('validate', help='Validate match_score JSON and print full score progression.')
    p_val.add_argument('--score-json', required=True)
    p_val.set_defaults(func=cmd_validate)

    p_det = sub.add_parser('detect-zone', help='Auto-detect cleanest blank corner and save 2x2 diagnostic image.')
    p_det.add_argument('--src', required=True)
    p_det.add_argument('--rotate', choices=['none', 'raw', 'flip180', 'cw90', 'ccw90'], default='flip180')
    p_det.add_argument('--out-dir', required=True)
    p_det.add_argument('--score-json', default=None)
    p_det.add_argument('--clips', default=None)
    p_det.add_argument('--pos', default='auto')
    p_det.add_argument('--samples', type=int, default=40)
    p_det.add_argument('--scale', type=float, default=1.12)
    p_det.add_argument('--show-sets', action='store_true')
    p_det.set_defaults(func=cmd_detect_zone)

    p_demo = sub.add_parser('render-demo', help='Render sample BWF scoreboard cards across states.')
    p_demo.add_argument('--out', required=True)
    p_demo.set_defaults(func=cmd_render_demo)

    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
