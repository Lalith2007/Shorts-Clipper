import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

LEFT = {'box': (48, 32, 56, 65)}
RIGHT = {'box': (219, 35, 47, 57)}
PAIR = [LEFT, RIGHT]


class ConversationFramingTests(unittest.TestCase):
    def test_divider_requires_three_separated_pair_witnesses(self):
        from backend.editing.conversation_framing import scene_divider

        self.assertEqual(scene_divider([PAIR, PAIR[::-1], PAIR], 320, 180), 161)
        for samples in ([PAIR, PAIR], [PAIR, PAIR, [LEFT]], [PAIR, PAIR, PAIR + [LEFT]],
                        [PAIR, PAIR, [LEFT, {'box': (95, 30, 42, 54)}]],
                        [PAIR, PAIR, [LEFT, {'box': (282, 32, 56, 65)}]],
                        [PAIR, PAIR, [{'box': (210, 30, 25, 40)}, {'box': (260, 30, 25, 40)}]]):
            with self.subTest(samples=samples):
                self.assertIsNone(scene_divider(samples, 320, 180))

    def test_runtime_falls_back_on_missing_or_crossing_face(self):
        from backend.editing.conversation_framing import separated_faces

        for faces in ([LEFT], PAIR + [RIGHT], [LEFT, {'box': (157, 32, 60, 51)}]):
            with self.subTest(faces=faces):
                gap = separated_faces(faces, 320, 180)
                self.assertFalse(gap and gap[0] <= 161 <= gap[1])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg unavailable')
    def test_render_keeps_both_views_and_rechecks_without_editing_audio(self):
        import backend.editing.main as main
        from backend.editing.media_timing import inspect_timing
        from backend.editing.native_quality import probe_media
        from scenedetect import FrameTimecode

        with tempfile.TemporaryDirectory() as directory:
            source, off, on = (Path(directory) / f'{name}.mp4' for name in ('source', 'off', 'on'))
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=red:s=320x180:r=24:d=2,drawbox=x=160:y=0:w=160:h=180:color=blue:t=fill',
                            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=2',
                            '-c:v', 'libx264', '-threads', '1', '-c:a', 'aac', str(source)], check=True, timeout=20)
            digest = hashlib.sha256(source.read_bytes()).digest()
            scenes = ([(FrameTimecode(0, 24.0), FrameTimecode(48, 24.0))], 24.0)
            with (patch('backend.editing.main.detect_scenes', return_value=scenes),
                  patch.dict(os.environ, {'OPENSHORTS_CONVERSATION_FRAMING': '0', 'OPENSHORTS_BRANDING': '{"enabled":false}'}),
                  patch('backend.editing.main.detect_face_candidates', return_value=PAIR) as detect):
                self.assertTrue(main.process_video_to_vertical(str(source), str(off)))
                self.assertEqual(detect.call_count, 3)
            checks = [PAIR]*11 + [[LEFT], PAIR, PAIR, [LEFT], PAIR, PAIR, PAIR, PAIR]
            with (patch('backend.editing.main.detect_scenes', return_value=scenes),
                  patch.dict(os.environ, {'OPENSHORTS_CONVERSATION_FRAMING': '1', 'OPENSHORTS_BRANDING': '{"enabled":false}'}),
                  patch('backend.editing.main.detect_face_candidates', side_effect=checks) as detect):
                self.assertTrue(main.process_video_to_vertical(str(source), str(on)))
                self.assertEqual(detect.call_count, 19)  # Three witnesses plus eight checks per second.
            def frame(path, second):
                return subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', second, '-i', str(path),
                                                '-frames:v', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], timeout=10)
            def audio(path):
                return subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:a:0',
                                                '-c', 'copy', '-f', 'hash', '-'], timeout=10)
            media = probe_media(on)
            self.assertEqual((media['width'], media['height'], media['fps']), (100, 180, 24))
            self.assertTrue(inspect_timing(on)['ok'])
            self.assertEqual(audio(source), audio(off))
            self.assertEqual(audio(source), audio(on))
            self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), digest)
            report = json.loads(on.with_name('on_quality_report.json').read_text())
            self.assertEqual((report['two_person_frames'], report['two_person_fallback_frames']), (30, 18))
            self.assertNotIn('two_person_frames', json.loads(off.with_name('off_quality_report.json').read_text()))
            top = 3 * (45*100 + 50)
            bottom = 3 * (135*100 + 50)
            for second in ('0.4', '1.9'):
                split = frame(on, second)
                self.assertGreater(split[top], 180)
                self.assertGreater(split[bottom+2], 180)
            # Two briefly valid samples must not bounce back into the split layout.
            baseline, fallback = frame(off, '1.3'), frame(on, '1.3')
            mean_difference = sum(abs(a-b) for a,b in zip(baseline, fallback)) / len(baseline)
            self.assertLess(mean_difference, 3)
