"""Comprehensive automated tests for the upgraded badminton editing & upload framework."""
from datetime import date
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

import imageio_ffmpeg
import numpy as np

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / 'scripts'
WORKSPACE_SKILLS = SKILL_DIR.parent
BILI_SCRIPTS = WORKSPACE_SKILLS / 'bilibili-uploader' / 'scripts'
DOUYIN_SCRIPTS = WORKSPACE_SKILLS / 'douyin-publish' / 'scripts'

sys.path.insert(0, str(SCRIPTS_DIR))

from check_av_sync import classify_impact_court_zone, find_candidate_onsets
from cleanup_scratch import find_cleanup_targets, run_cleanup
from export_highlights import select_h264_level_and_vbv
from export_round import export_round, load_round, update_day_index_html
from inspect_and_preview import detect_rally_candidates
from scoreboard import (
    resolve_match,
    resolve_round_matches,
)

FF = imageio_ffmpeg.get_ffmpeg_exe()
DAY = date(2026, 12, 26)


def _extract_avcc_and_boxes(mp4_path: Path):
    """Read MP4 track avcC extradata and check presence of ctts box."""
    data = mp4_path.read_bytes()
    has_ctts = b'ctts' in data
    avcc_pos = data.find(b'avcC')
    avcc = None
    if avcc_pos >= 4:
        sz = struct.unpack('>I', data[avcc_pos - 4:avcc_pos])[0]
        avcc = data[avcc_pos + 4:avcc_pos - 4 + sz]
    return avcc, has_ctts


class ScoreboardLogicTests(unittest.TestCase):
    @staticmethod
    def _doc(winners, **fields):
        rallies = [dict(start=2*i, end=2*i+1, winner=w) for i, w in enumerate(winners)]
        return dict(mode='doubles', games=[dict(players=[dict(name='A'), dict(name='B')],
                                                 rallies=rallies, **fields)])

    def test_split_at_apparent_win_never_awards_phantom_set(self):
        first = self._doc([0, 1]*10 + [0]*5)
        last = self._doc([1]*11, new_game_reason='file_split')
        a, b = resolve_round_matches([('a', first), ('b', last)])
        self.assertEqual(a['inferred_format'], 21)
        self.assertEqual(a['games'][0]['final_sets'], [0, 0])
        self.assertEqual(b['games'][0]['final_score'], [15, 21])
        self.assertEqual(b['games'][0]['final_sets'], [0, 1])
        self.assertEqual(a['warnings'] + b['warnings'], [])
        self.assertNotIn('points_to_win', first['games'][0])

    def test_mixed_formats_and_conflicting_split(self):
        a = self._doc([0]*15)
        b = self._doc([0]*15, new_game_reason='new_match')
        c = self._doc([0]*6, continue_game=True)
        results = resolve_round_matches([('a', a), ('b', b), ('c', c)])
        self.assertEqual([r['inferred_format'] for r in results], [15, 21, 21])
        b['format'], c['format'] = 15, 21
        with self.assertRaisesRegex(ValueError, 'Conflicting formats'):
            resolve_round_matches([('b', b), ('c', c)])

    def test_doubles_serve_box_parity_and_member_rotation(self):
        # Valid doubles rally progression:
        # R1: Team 0 (0-0 even -> right) M="白衣", wins -> 1-0
        # R2: Team 0 (1-0 odd  -> left)  M="白衣" (same run!), loses -> 1-1
        # R3: Team 1 (1-1 odd  -> left)  M="黑衣", loses -> 2-1
        # R4: Team 0 (2-1 even -> right) M="深蓝" (regained serve -> partner alternates!), wins -> 3-1
        doc_ok = {
            'mode': 'doubles',
            'format': 21,
            'games': [{
                'game': 1,
                'initial_server': 0,
                'players': [{'name': '白蓝队'}, {'name': '黑黄队'}],
                'rallies': [
                    {'start': 1, 'end': 5, 'server': 0, 'serve_box': 'right', 'server_member': '白衣', 'winner': 0},
                    {'start': 10, 'end': 14, 'server': 0, 'serve_box': 'left', 'server_member': '白衣', 'winner': 1},
                    {'start': 20, 'end': 24, 'server': 1, 'serve_box': 'left', 'server_member': '黑衣', 'winner': 0},
                    {'start': 30, 'end': 34, 'server': 0, 'serve_box': 'right', 'server_member': '深蓝', 'winner': 0, 'highlight': True},
                ],
            }],
        }
        res_ok = resolve_match(doc_ok)
        self.assertEqual(res_ok['errors'], [])
        self.assertEqual(res_ok['warnings'], [])

        # Inject 3 doubles errors:
        # 1) R2 wrong serve_box ('right' at odd score 1)
        # 2) R2 wrong mid-run member ('深蓝' instead of '白衣')
        # 3) R4 failed alternation on service regain ('白衣' again instead of partner)
        doc_bad = json.loads(json.dumps(doc_ok))
        doc_bad['games'][0]['rallies'][1]['serve_box'] = 'right'
        doc_bad['games'][0]['rallies'][1]['server_member'] = '深蓝'
        doc_bad['games'][0]['rallies'][3]['server_member'] = '深蓝'
        res_bad = resolve_match(doc_bad)
        joined = '\n'.join(res_bad['warnings'])
        self.assertIn('doubles serve-box parity mismatch', joined)
        self.assertIn('doubles server_member changed mid-run', joined)
        self.assertIn('failed to alternate', joined)

    def test_cross_file_series_and_midgame_file_split_and_early_end(self):
        # File 1: Game 1 won 15-13 (sets -> 1-0), then Game 2 split mid-game at 8-7!
        f1_rallies_g1 = []
        t = 1.0
        for i in range(13):
            f1_rallies_g1.append({'start': t, 'end': t + 2, 'winner': 0})
            t += 4
            f1_rallies_g1.append({'start': t, 'end': t + 2, 'winner': 1})
            t += 4
        f1_rallies_g1.append({'start': t, 'end': t + 2, 'winner': 0})
        t += 4
        f1_rallies_g1.append({'start': t, 'end': t + 2, 'winner': 0, 'highlight': True})  # 15-13 win!

        f1_rallies_g2 = []
        t = 200.0
        for i in range(7):
            f1_rallies_g2.append({'start': t, 'end': t + 2, 'winner': 0})
            t += 4
            f1_rallies_g2.append({'start': t, 'end': t + 2, 'winner': 1})
            t += 4
        f1_rallies_g2.append({'start': t, 'end': t + 2, 'winner': 0, 'highlight': True})  # 8-7 split tail

        doc1 = {
            'mode': 'doubles',
            'format': 'auto',
            'games': [
                {'game': 1, 'players': [{'name': '双蓝队'}, {'name': '白黑队'}], 'rallies': f1_rallies_g1},
                {'game': 2, 'new_game_reason': 'score_reached+side_swap',
                 'players': [{'name': '双蓝队'}, {'name': '白黑队'}], 'rallies': f1_rallies_g2},
            ],
        }

        # File 2: Continues Game 2 from 8-7 -> 15-7 (sets -> 2-0), then Game 3 ends early (early_end) with NO warning!
        f2_rallies_g2_cont = []
        t = 5.0
        for i in range(7):
            f2_rallies_g2_cont.append({'start': t, 'end': t + 2, 'winner': 0, 'highlight': (i == 6)})
            t += 4
        doc2 = {
            'mode': 'doubles',
            'format': 'auto',
            'games': [
                {'game': 1, 'continue_game': True, 'new_game_reason': 'file_split',
                 'players': [{'name': '双蓝队'}, {'name': '白黑队'}], 'rallies': f2_rallies_g2_cont},
                {'game': 2, 'new_game_reason': 'score_reached+side_swap', 'end_reason': 'early_end',
                 'players': [{'name': '双蓝队'}, {'name': '白黑队'}],
                 'rallies': [{'start': 100, 'end': 105, 'winner': 1, 'highlight': True}]},
                {'game': 3, 'new_game_reason': 'opponent_change',
                 'players': [{'name': '双蓝队'}, {'name': '红衣队'}],
                 'rallies': [{'start': 150, 'end': 155, 'winner': 0, 'highlight': True}]},
            ],
        }

        r1, r2 = resolve_round_matches([('part1.json', doc1), ('part2.json', doc2)])
        self.assertEqual(r1['warnings'], [])
        self.assertEqual(r2['warnings'], [])
        self.assertEqual(r1['inferred_format'], 15)
        self.assertEqual(r2['inferred_format'], 15)
        # File 2 Game 1 continued Game 2 seamlessly from 8-7 -> 15-7, sets 1-0 -> 2-0!
        g2_cont = r2['games'][0]
        self.assertEqual(g2_cont['game_in_series'], 2)
        self.assertEqual(g2_cont['rallies'][0]['score_before'], [8, 7])
        self.assertEqual(g2_cont['final_score'], [15, 7])
        self.assertEqual(g2_cont['final_sets'], [2, 0])
        self.assertTrue(g2_cont['show_sets'])
        # File 2 Game 3 opponent_change reset sets to 0-0!
        g3_new = r2['games'][2]
        self.assertEqual(g3_new['game_in_series'], 1)
        self.assertEqual(g3_new['final_sets'], [0, 0])

    def test_cross_file_completed_game_carries_sets_automatically(self):
        # File 1 completes Game 1 (15-0) with A vs B; File 2 starts Game 2 with same A vs B.
        rallies_15 = [{'start': i * 3 + 1, 'end': i * 3 + 2.5, 'winner': 0, 'highlight': (i == 14)} for i in range(15)]
        doc1 = {'mode': 'singles', 'format': 'auto',
                'games': [{'game': 1, 'players': [{'name': '浅蓝衣'}, {'name': '白衣'}], 'rallies': rallies_15}]}
        doc2 = {'mode': 'singles', 'format': 'auto',
                'games': [{'game': 1, 'players': [{'name': '浅蓝衣'}, {'name': '白衣'}],
                           'rallies': [{'start': 5, 'end': 9, 'winner': 1, 'highlight': True}]}]}
        r1, r2 = resolve_round_matches([('a.json', doc1), ('b.json', doc2)])
        self.assertEqual(r1['inferred_format'], 15)
        self.assertEqual(r2['inferred_format'], 15)
        # Both files know this matchup has >= 2 games -> show_sets True on BOTH!
        self.assertTrue(r1['games'][0]['show_sets'])
        self.assertTrue(r2['games'][0]['show_sets'])
        self.assertEqual(r2['games'][0]['game_in_series'], 2)
        self.assertEqual(r2['games'][0]['rallies'][0]['sets_before'], [1, 0])


class SignalAndCodecTests(unittest.TestCase):
    def test_h264_level_adaptation(self):
        self.assertEqual(select_h264_level_and_vbv(1920, 1080, 60), ('4.2', 28000, 56000))
        self.assertEqual(select_h264_level_and_vbv(2560, 1440, 60), ('5.1', 50000, 100000))
        self.assertEqual(select_h264_level_and_vbv(3840, 2160, 30), ('5.1', 50000, 100000))
        self.assertEqual(select_h264_level_and_vbv(3840, 2160, 60), ('5.2', 65000, 130000))

    def test_rally_candidates_clustering(self):
        sr = 16000
        dur = 25.0
        rng = np.random.default_rng(42)
        x = rng.normal(0.0, 0.004, int(sr * dur)).astype(np.float32)

        def add_hit(t_s, amp=0.7):
            idx = int(t_s * sr)
            n = int(0.006 * sr)
            t_arr = np.arange(n, dtype=np.float32)
            x[idx:idx + n] += amp * np.exp(-t_arr / 18.0) * np.sin(2 * np.pi * 1800 * t_arr / sr)

        # Rally 1: 7 shots from 2.0s to 8.0s (likely highlight!)
        for ts in [2.0, 2.9, 3.8, 4.9, 5.8, 6.9, 8.0]:
            add_hit(ts, 0.75)
        # Dead time 8.0s -> 15.0s (7s gap)
        # Rally 2: 2 short shots at 15.0s, 15.8s (not highlight)
        for ts in [15.0, 15.8]:
            add_hit(ts, 0.65)

        cands = detect_rally_candidates(x, sr, dur_total=dur)
        self.assertEqual(len(cands), 2)
        self.assertEqual(cands[0]['est_shots'], 7)
        self.assertTrue(cands[0]['likely_highlight'])
        self.assertAlmostEqual(cands[0]['approx_start'], 2.0, delta=0.15)
        self.assertEqual(cands[1]['est_shots'], 2)
        self.assertFalse(cands[1]['likely_highlight'])

    def test_av_sync_multipeak_and_court_zone_classification(self):
        sr = 48000
        x = np.zeros(sr * 4, dtype=np.float32)
        # Sustained shout around 1.0s (low crest factor, broad envelope)
        t_sh = np.arange(int(0.35 * sr), dtype=np.float32)
        x[int(1.0 * sr):int(1.35 * sr)] += 0.25 * np.sin(2 * np.pi * 650 * t_sh / sr)
        # Two crisp shuttle hits at 2.1s and 3.2s (high crest factor!)
        for ht, amp in [(2.1, 0.8), (3.2, 0.6)]:
            idx = int(ht * sr)
            n = int(0.004 * sr)
            t_h = np.arange(n, dtype=np.float32)
            x[idx:idx + n] += amp * np.exp(-t_h / 25.0) * np.sin(2 * np.pi * 2400 * t_h / sr)

        cands = find_candidate_onsets(x, sr, 0.5, 3.8, top_k=2)
        self.assertEqual(len(cands), 2)
        self.assertAlmostEqual(cands[0][0], 2.1, delta=0.04)
        self.assertAlmostEqual(cands[1][0], 3.2, delta=0.04)

        # Near-court motion (lower half moving) vs Far-court motion (upper half moving)
        pts = [0.90 + i * (1.0 / 60.0) for i in range(12)]
        near_frames = [np.full((216, 384, 3), 40, dtype=np.uint8) for _ in range(12)]
        near_frames[5][130:200, 100:280, :] = 220  # strong lower-half burst at dt ~ -17ms
        res_near = classify_impact_court_zone(near_frames, pts, t_onset=1.0)
        self.assertEqual(res_near['zone'], 'near-court')

        far_frames = [np.full((216, 384, 3), 40, dtype=np.uint8) for _ in range(12)]
        far_frames[5][40:90, 120:260, :] = 220  # strong upper-half burst
        res_far = classify_impact_court_zone(far_frames, pts, t_onset=1.0)
        self.assertEqual(res_far['zone'], 'far-court')


class RoundPipelineIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "本轮 '测试'"
        self.root.mkdir()
        self.manifest = self.root / 'round.json'

    def _make_video(self, name, bg_color, freq, size='640x360', fps=60, motion_box=None, dur=1.2):
        """Synthesize a clean H.264/AAC video, optionally with a moving bright rectangle in one corner."""
        out = self.root / name
        vf = []
        if motion_box:
            # Pulsing bright square simulates moving player/glare in that corner
            x, y, w, h = motion_box
            vf.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=white@0.95:t=fill:enable='lt(mod(n,4),2)'")
        cmd = [
            FF, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', f'color={bg_color}:s={size}:r={fps}',
            '-f', 'lavfi', '-i', f'sine=f={freq}:r=48000',
            '-t', str(dur),
        ]
        if vf:
            cmd += ['-vf', ','.join(vf)]
        cmd += ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(out)]
        subprocess.run(cmd, check=True)
        return out

    def _run_round(self, rows, **kw):
        self.manifest.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        return [Path(p) for p in export_round(self.manifest, self.root, DAY, **kw)]

    def test_unified_scoreboard_zero_jump_mixed_res_and_sidecar_index(self):
        # Source 1 (640x360, 30fps): top-left has heavy motion -> top-left must be AVOIDED!
        # Short team names ("A", "B"), 1 game.
        self._make_video('src1.mp4', '0x1e4d3a', 400, size='640x360', fps=30,
                         motion_box=(0, 0, 260, 120), dur=1.2)
        # Source 2 (1280x720, 60fps): bottom-left has heavy motion, longer team names + 2 games (show_sets=True)!
        self._make_video('src2.mp4', '0x1e4d3a', 600, size='1280x720', fps=60,
                         motion_box=(0, 500, 480, 220), dur=1.2)

        s1 = {
            'mode': 'doubles', 'format': 15,
            'games': [{
                'game': 1,
                'players': [{'name': '蓝白', 'color': '#58B8F0'}, {'name': '黑黄', 'color': '#FACC15'}],
                'rallies': [{'start': 0.1, 'end': 0.55, 'winner': 0, 'score_at': 0.35, 'highlight': True, 'note': '重杀得分'}],
            }],
        }
        s2 = {
            'mode': 'doubles', 'format': 15,
            'games': [
                {
                    'game': 1, 'end_reason': 'early_end',
                    'players': [{'name': '超长双打组合甲', 'color': '#58B8F0'}, {'name': '超长双打组合乙', 'color': '#F43F5E'}],
                    'rallies': [{'start': 0.1, 'end': 0.35, 'winner': 0, 'score_at': 0.25, 'highlight': True, 'note': '网前扑杀'}],
                },
                {
                    'game': 2, 'new_game_reason': 'side_swap',
                    'players': [{'name': '超长双打组合甲', 'color': '#58B8F0'}, {'name': '超长双打组合乙', 'color': '#F43F5E'}],
                    'rallies': [{'start': 0.55, 'end': 0.90, 'winner': 1, 'score_at': 0.75, 'highlight': True, 'note': '反手救球'}],
                },
            ],
        }
        (self.root / 's1.json').write_text(json.dumps(s1, ensure_ascii=False), encoding='utf-8')
        (self.root / 's2.json').write_text(json.dumps(s2, ensure_ascii=False), encoding='utf-8')

        preview_dir = self.root / 'placement_check'
        reel, = self._run_round([
            {'src': 'src1.mp4', 'score_json': 's1.json', 'rotate': 'raw', 'fps': 30, 'audio_advance_ms': 0},
            {'src': 'src2.mp4', 'score_json': 's2.json', 'rotate': 'raw', 'fps': 60, 'audio_advance_ms': 0},
        ], prefix='测试轮', placement_preview_dir=preview_dir)

        self.assertEqual(reel.name, '测试轮_双打_精彩合集.mp4')
        self.assertTrue((preview_dir / 'scoreboard_placement_doubles.jpg').is_file())

        # Verify sidecar .meta.json & unified scoreboard coordinates + dimensions
        meta_path = reel.with_name(f'.{reel.stem}.meta.json')
        self.assertTrue(meta_path.is_file())
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        self.assertEqual(meta['width'], 1280)
        self.assertEqual(meta['height'], 720)
        self.assertEqual(meta['fps'], 60)
        self.assertTrue(meta['scoreboard']['unified'])
        self.assertTrue(meta['scoreboard']['show_sets'])
        # Joint heatmap must avoid top-left (moving in src1) and bottom-left (moving in src2)!
        self.assertIn(meta['scoreboard']['corner'], ('top-right', 'bottom-right'))
        # Both sources must share EXACT same (corner, x, y)!
        sb0 = meta['sources'][0]['scoreboard']
        sb1 = meta['sources'][1]['scoreboard']
        self.assertEqual(sb0, sb1)
        self.assertEqual(len(meta['highlights']), 3)
        self.assertTrue(len(meta['bilibili_chapters']) >= 2)

        # Verify pixel-level scoreboard presence at exact same bounding box in BOTH Part 1 (from 640x360) and Part 2 (from 1280x720)!
        raw_frames = subprocess.check_output([
            FF, '-v', 'error', '-xerror', '-i', str(reel),
            '-fps_mode', 'passthrough', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-',
        ])
        arr = np.frombuffer(raw_frames, np.uint8).reshape(-1, 720, 1280, 3)
        self.assertEqual(len(arr), meta['total_frames'])

        sb = meta['scoreboard']
        x0, y0, cw, ch = sb['x'], sb['y'], sb['card_w'], sb['card_h']
        # Frame 5 is in Part 1 (originally 640x360), Frame 35 is in Part 2 (originally 1280x720).
        # Background color is green (0x1e, 0x4d, 0x3a); scoreboard body is dark slate navy (~15, 22, 36) with white digits!
        bg_ref = np.array([0x1e, 0x4d, 0x3a], dtype=np.float32)
        for f_idx in (5, 35):
            patch = arr[f_idx, y0 + 10:y0 + ch - 10, x0 + 10:x0 + cw - 10].astype(np.float32)
            diff_from_bg = np.mean(np.abs(patch - bg_ref))
            self.assertGreater(diff_from_bg, 20.0, f'Scoreboard missing at locked box on frame {f_idx}')

        # Verify MP4 container health: clean avcC, zero ctts (no B-frames)
        avcc, has_ctts = _extract_avcc_and_boxes(reel)
        self.assertIsNotNone(avcc)
        self.assertFalse(has_ctts)

        # Verify HTML index generated & contains reel + highlight notes
        idx_html = reel.parent / '精彩回合目录.html'
        self.assertTrue(idx_html.is_file())
        html_txt = idx_html.read_text(encoding='utf-8')
        self.assertIn(reel.name, html_txt)
        self.assertIn('重杀得分', html_txt)
        self.assertIn('反手救球', html_txt)

    def test_interleaved_modes_versioning_and_downstream_scanners(self):
        self._make_video('red.mp4', 'red', 400, size='640x360', fps=60)
        self._make_video('green.mp4', 'green', 600, size='640x360', fps=60)
        self._make_video('blue.mp4', 'blue', 800, size='320x180', fps=30)

        score = {'mode': 'doubles', 'games': [{
            'players': [{'name': 'A'}, {'name': 'B'}],
            'rallies': [{'start': 0.1, 'end': 0.55, 'winner': 0, 'score_at': 0.35, 'highlight': True}],
        }]}
        (self.root / 'score.json').write_text(json.dumps(score), encoding='utf-8')

        single, double = self._run_round([
            {'src': 'red.mp4', 'clips': '0.1-0.55', 'mode': 'singles', 'rotate': 'raw', 'fps': 60},
            {'src': 'green.mp4', 'score_json': 'score.json', 'rotate': 'raw', 'fps': 60, 'score_pos': 'top-left'},
            {'src': 'blue.mp4', 'clips': '0.1-0.55', 'mode': 'singles', 'rotate': 'raw', 'fps': 30},
        ])
        self.assertEqual(single.name, '单打_精彩剪辑.mp4')
        self.assertEqual(double.name, '双打_精彩剪辑.mp4')
        old_bytes = double.read_bytes()

        second, = self._run_round([
            {'src': 'green.mp4', 'clips': '0.1-0.55', 'mode': 'doubles', 'rotate': 'raw', 'fps': 60},
            {'src': 'red.mp4', 'clips': '0.1-0.55', 'mode': 'doubles', 'rotate': 'raw', 'fps': 60},
        ])
        self.assertEqual(second.name, '双打_精彩剪辑_02.mp4')
        self.assertEqual(double.read_bytes(), old_bytes)
        self.assertEqual({p for p in second.parent.glob('*.mp4')}, {single, double, second})

        # Upload skills are optional siblings, not dependencies of the editor.
        if not (DOUYIN_SCRIPTS / 'queue_video.py').is_file() or not (BILI_SCRIPTS / 'footage.py').is_file():
            return
        # Verify Douyin queue_video.py classifies versioned _02 & sidecar multi-source reels accurately!
        dq = DOUYIN_SCRIPTS / 'queue_video.py'
        proc = subprocess.run(
            [sys.executable, '-X', 'utf8', str(dq), '--workspace', str(self.root),
             '--db', str(self.root / 'dy.sqlite3'), 'plan', '--date', DAY.isoformat()],
            capture_output=True, text=True, check=True, encoding='utf-8',
        )
        dy_rows = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        by_name = {Path(r['path']).name: r for r in dy_rows}
        self.assertEqual(by_name['单打_精彩剪辑.mp4']['kind'], '合集')   # 2 sources in sidecar
        self.assertEqual(by_name['双打_精彩剪辑.mp4']['kind'], '单条')   # 1 source
        self.assertEqual(by_name['双打_精彩剪辑_02.mp4']['kind'], '合集')  # 2 sources, NOT 待核对!

        # Verify Bilibili footage.py recognizes all exports and builds smart cover using sidecar!
        sys.path.insert(0, str(BILI_SCRIPTS))
        import account as bili_acc
        import footage as bili_foot
        orig_root = bili_acc.ROOT
        try:
            bili_acc.ROOT = self.root
            bili_foot.ROOT = self.root
            files, groups, details = bili_foot.inventory(DAY.isoformat())
            self.assertEqual({p.name for p in files}, {'单打_精彩剪辑.mp4', '双打_精彩剪辑.mp4', '双打_精彩剪辑_02.mp4'})
            cov = self.root / 'test_cover.jpg'
            sec = bili_foot.cover(double, cov)
            self.assertTrue(cov.is_file() and cov.stat().st_size > 1000)
            self.assertGreaterEqual(sec, 0.0)

            # A replacement can have the same frame count and filename.
            stale = second.with_name(f'.{second.stem}.meta.json')
            old_meta = json.loads(stale.read_text(encoding='utf-8'))
            old_meta['sha256'] = '0' * 64
            stale.write_text(json.dumps(old_meta), encoding='utf-8')
            self.assertIsNone(bili_foot.load_sidecar(second, details[second][0]))
            new_plan = subprocess.check_output(proc.args, encoding='utf-8')
            repl = next(r for r in map(json.loads, new_plan.splitlines()) if Path(r['path']) == second)
            self.assertNotIn('meta', repl)
            self.assertEqual(repl['kind'], '单条')
        finally:
            bili_acc.ROOT = orig_root
            bili_foot.ROOT = orig_root

    def test_preserve_legacy_index_and_ignore_stale_metadata(self):
        old = self.root / '精彩回合目录.html'
        old.write_bytes(b'legacy chapters + images')
        video = self.root / 'a.mp4'
        video.write_bytes(b'new content')
        (self.root / '.a.meta.json').write_text(json.dumps({
            'sha256': '0'*64, 'highlights': [{'note': 'wrong game'}]}), encoding='utf-8')
        page = update_day_index_html(self.root)
        self.assertNotEqual(page, old)
        self.assertEqual(page, update_day_index_html(self.root))
        self.assertEqual(old.read_bytes(), b'legacy chapters + images')
        html = page.read_text(encoding='utf-8')
        self.assertIn(old.name, html)
        self.assertNotIn('wrong game', html)

    def test_dict_manifest_and_mixed_manual_positions(self):
        self._make_video('v.mp4', 'green', 600)
        doc = ScoreboardLogicTests._doc([0])
        doc['games'][0]['rallies'][0].update(highlight=True, score_at=0.4)
        (self.root / 's.json').write_text(json.dumps(doc), encoding='utf-8')
        row = dict(src='v.mp4', score_json='s.json', rotate='raw')
        data = dict(score_pos='20,20', entries=[row, dict(row, score_pos='100,100')])
        reel, = self._run_round(data)
        meta = json.loads(reel.with_name(f'.{reel.stem}.meta.json').read_text(encoding='utf-8'))
        self.assertFalse(meta['scoreboard']['unified'])
        self.assertEqual([src['scoreboard']['x'] for src in meta['sources']], [20, 100])
        for command in ('validate', 'detect-zone'):
            args = [sys.executable, '-B', '-X', 'utf8', SCRIPTS_DIR / 'scoreboard.py',
                    command, '--manifest', self.manifest]
            if command == 'detect-zone':
                args.extend(['--out-dir', self.root])
            subprocess.run(args, check=True, stdout=subprocess.PIPE)
        placement = json.loads((self.root / 'placement_doubles.json').read_text(encoding='utf-8'))
        self.assertEqual(placement['x'], 20)

    def test_score_change_matches_metadata_frame(self):
        self._make_video('v.mp4', 'green', 600, dur=4.2)
        doc = ScoreboardLogicTests._doc([0]*4)
        expected = [30, 88, 149, 212]
        for i, r in enumerate(doc['games'][0]['rallies']):
            r.update(start=i, end=i+1, highlight=True, score_at=expected[i]/60)
        (self.root / 's.json').write_text(json.dumps(doc), encoding='utf-8')
        reel, = self._run_round([dict(src='v.mp4', score_json='s.json', rotate='raw', score_pos='20,20')])
        meta = json.loads(reel.with_name(f'.{reel.stem}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual([round(h['reel_score_at_s']*60) for h in meta['highlights']], expected)
        buf = subprocess.check_output([FF, '-v', 'error', '-i', reel, '-vf', 'crop=130:56:20:20',
                                       '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
        frames = np.frombuffer(buf, np.uint8).reshape(4, 60, 56, 130, 3).astype(float)
        for i, clip in enumerate(frames):
            diff = np.abs(clip - clip[8]).mean(axis=(1, 2, 3))
            self.assertEqual(i*60 + np.flatnonzero(diff > 5)[0], expected[i])

    def test_invalid_manifest_and_atomic_failure(self):
        (self.root / 'a.mp4').touch()
        (self.root / 's.json').write_text('{"mode":"doubles"}', encoding='utf-8')
        for rows in ([], [{'src': 'a.mp4', 'clips': '1-2'}],
                     [{'src': 'a.mp4', 'mode': 'singles', 'score_json': 's.json'}]):
            self.manifest.write_text(json.dumps(rows), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_round(self.manifest)

        self._make_video('red.mp4', 'red', 400, size='640x360', fps=60)
        with self.assertRaises(ValueError):
            self._run_round([
                {'src': 'red.mp4', 'clips': '0.1-0.55', 'mode': 'singles', 'rotate': 'raw', 'fps': 60},
                {'src': 'red.mp4', 'clips': '0.1-0.101', 'mode': 'doubles', 'rotate': 'raw', 'fps': 60},
            ])
        self.assertEqual(list((self.root / '精彩剪辑').rglob('*.mp4')), [])


class CleanupSafetyTests(unittest.TestCase):
    def test_cleanup_preserves_protected_trees(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            # Protected items
            (ws / '.agents' / 'skills' / 'douyin-publish').mkdir(parents=True)
            (ws / '.agents' / 'skills' / 'douyin-publish' / 'SKILL.md').write_text('ok', encoding='utf-8')
            (ws / '精彩剪辑' / '2026-12-25').mkdir(parents=True)
            (ws / '精彩剪辑' / '2026-12-25' / '双打_精彩剪辑.mp4').write_bytes(b'mp4')
            (ws / '.edit' / 'bilibili').mkdir(parents=True)
            (ws / '.edit' / 'bilibili' / 'submissions.sqlite3').write_bytes(b'db')
            (ws / 'raw_match.mp4').write_bytes(b'raw')
            # Old work trees can contain reusable logs and are never disposable.
            (ws / '.yc1225').mkdir()
            (ws / '.yc1225' / 'temp.pcm').write_bytes(b'0' * 100)
            (ws / '.edit' / 'resume25').mkdir()
            (ws / '.edit' / 'resume25' / 'x.npy').write_bytes(b'1' * 200)
            (ws / '.edit' / 'douyin-publish').mkdir()
            (ws / '.edit' / 'douyin-publish' / 'SKILL.md').write_text('old', encoding='utf-8')

            cache = ws / '.edit' / 'render-cache'
            cache.mkdir()
            for name in ['a.npy', 'b.pcm', 'sb_010_flash.png', 'round.json', 'source.mp4']:
                (cache / name).write_bytes(b'1')
            (cache / 'sub').mkdir()
            (cache / 'sub' / 'tmp.npy').touch()
            (ws / '.edit' / 'resume25' / '141220.json').touch()
            disposable = {cache / name for name in ('a.npy', 'b.pcm', 'sb_010_flash.png')}
            before = set(ws.rglob('*'))
            self.assertEqual(set(find_cleanup_targets(ws)), disposable)
            run_cleanup(ws)
            self.assertEqual(set(ws.rglob('*')), before)
            run_cleanup(ws, apply=True)
            self.assertEqual(set(ws.rglob('*')), before - disposable)
            self.assertTrue((ws / '.edit' / 'bilibili' / 'submissions.sqlite3').is_file())
            self.assertTrue((ws / '精彩剪辑' / '2026-12-25' / '双打_精彩剪辑.mp4').is_file())
            self.assertTrue((ws / '.agents' / 'skills' / 'douyin-publish' / 'SKILL.md').is_file())
            self.assertTrue((ws / 'raw_match.mp4').is_file())
            self.assertTrue((ws / '.yc1225').exists())
            self.assertTrue((ws / '.edit' / 'resume25').exists())
            self.assertTrue((ws / '.edit' / 'douyin-publish').exists())


if __name__ == '__main__':
    unittest.main()
