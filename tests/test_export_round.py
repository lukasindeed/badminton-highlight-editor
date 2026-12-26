from datetime import date
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import imageio_ffmpeg
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from export_round import export_round, load_round


FF = imageio_ffmpeg.get_ffmpeg_exe()
DAY = date(2026, 12, 25)


class RoundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "本轮 'A'"
        self.root.mkdir()
        self.manifest = self.root / 'round.json'

    def source(self, color, frequency, mode, size='640x360', fps=60):
        name = color + '.mp4'
        subprocess.run([
            FF, '-v', 'error', '-f', 'lavfi', '-i', f'color={color}:s={size}:r={fps}',
            '-f', 'lavfi', '-i', f'sine=f={frequency}:r=48000', '-t', '1',
            '-c:v', 'libx264', '-c:a', 'aac', self.root / name,
        ], check=True)
        return dict(src=name, clips='0.1-0.55', mode=mode, rotate='raw', fps=fps)

    def run_round(self, rows):
        self.manifest.write_text(json.dumps(rows), encoding='utf-8')
        return [Path(p) for p in export_round(self.manifest, self.root, DAY)]

    def check_reel(self, path, segments):
        def decode(*args):
            return subprocess.check_output([FF, '-v', 'error', '-xerror', '-i', path, *args, '-'])

        rgb = np.frombuffer(decode('-vf', 'crop=2:2:320:180', '-fps_mode', 'passthrough',
                                   '-pix_fmt', 'rgb24', '-f', 'rawvideo'), np.uint8).reshape(-1, 4, 3)
        audio = np.frombuffer(decode('-vn', '-ac', '1', '-f', 'f32le'), np.float32)
        # 0.45s at 60 fps is 27 frames, deliberately not aligned to AAC packets.
        self.assertEqual(len(rgb), 27 * len(segments))
        self.assertLess(abs(len(audio) - 21600 * len(segments)), 1024)
        for i, (channel, hz) in enumerate(segments):
            self.assertTrue(np.all(rgb[i*27:(i+1)*27, 0].argmax(axis=1) == channel))
            samples = audio[i*21600 + 1200:i*21600 + 20400]
            self.assertEqual(np.abs(np.fft.rfft(samples)).argmax() * 48000 / len(samples), hz)

    def test_interleaved_and_same_day(self):
        red = self.source('red', 400, 'singles')
        green = self.source('green', 600, 'doubles')
        blue = self.source('blue', 800, 'singles', '320x180', 30)
        score = dict(mode='doubles', games=[dict(
            players=[dict(name='A'), dict(name='B')],
            rallies=[dict(start=0.1, end=0.55, winner=0, score_at=0.35, highlight=True)],
        )])
        (self.root / 'score.json').write_text(json.dumps(score), encoding='utf-8')
        scored = dict(src=green['src'], score_json='score.json', score_pos='top-left')
        single, double = self.run_round([red, scored, blue])
        self.assertEqual(single.name, '单打_精彩剪辑.mp4')
        self.assertEqual(double.name, '双打_精彩剪辑.mp4')
        self.check_reel(single, [(0, 400), (2, 800)])
        self.check_reel(double, [(1, 600)])
        old = double.read_bytes()
        second, = self.run_round([green, dict(red, mode='doubles')])
        self.assertEqual(second.name, '双打_精彩剪辑_02.mp4')
        self.check_reel(second, [(1, 600), (0, 400)])
        self.assertEqual(double.read_bytes(), old)
        self.assertEqual(set(second.parent.glob('*.mp4')), {single, double, second})

    def test_invalid_or_ambiguous_mode(self):
        (self.root / 'a.mp4').touch()
        (self.root / 's.json').write_text('{"mode":"doubles"}', encoding='utf-8')
        for rows in ([], [dict(src='a.mp4', clips='1-2')],
                     [dict(src='a.mp4', mode='singles', score_json='s.json')]):
            self.manifest.write_text(json.dumps(rows), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_round(self.manifest)

    def test_failed_second_group_does_not_publish_first(self):
        red = self.source('red', 400, 'singles')
        with self.assertRaises(ValueError):
            self.run_round([red, dict(red, mode='doubles', clips='0.1-0.101')])
        self.assertEqual(list((self.root / '精彩剪辑').rglob('*.*')), [])


if __name__ == '__main__':
    unittest.main()
