import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import patch


def speech(probability=.97):
    return {'segments': [{'avg_logprob': -.1, 'words': [
        {'word': 'First', 'start': 3.25, 'end': 3.55, 'probability': probability},
        {'word': 'second', 'start': 4.8, 'end': 5.25, 'probability': probability},
    ]}]}


class IntelligentEditingTests(unittest.TestCase):
    def test_default_for_generated_shorts_and_owner_opt_out(self):
        from backend.editing.intelligent_editing import enabled, retention_threshold
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(enabled())
            self.assertEqual(retention_threshold(), .6)
            self.assertIsNone(retention_threshold(skip=True))
            self.assertIsNone(retention_threshold(segmented=True))
            self.assertIsNone(retention_threshold(heuristic=True))
        with patch.dict(os.environ, {'OPENSHORTS_INTELLIGENT_EDITING': '0'}):
            self.assertFalse(enabled())
            self.assertIsNone(retention_threshold())
            self.assertEqual(retention_threshold(.8), .8)

    def test_uncertain_words_and_failed_caption_render_leave_existing_edit_intact(self):
        from backend.editing.intelligent_editing import caption_short
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'finished.mp4'
            path.write_bytes(b'already-rendered')
            clip = {'start': 3, 'end': 6, 'render_layers': {'hook': {'text': 'Existing hook'}}}
            with patch('backend.editing.subtitles.burn_subtitles', side_effect=RuntimeError('fixture encoder unavailable')) as burn:
                self.assertEqual(caption_short(path, speech(.2), clip, {}), 'no_timed_speech')
                burn.assert_not_called()
                self.assertEqual(caption_short(path, speech(), clip, {}), 'unavailable')
                burn.assert_called_once()
            self.assertEqual(path.read_bytes(), b'already-rendered')
            self.assertEqual(clip['render_layers'], {'hook': {'text': 'Existing hook'}})
            self.assertEqual([child.name for child in Path(temp).iterdir()], [path.name])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg unavailable')
    def test_captions_are_burned_with_an_editable_layer_and_untouched_clean_twin(self):
        from backend.editing.intelligent_editing import caption_short
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'finished.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=180x320:r=24:d=2.5',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2.5', '-c:v', 'libx264', '-threads', '1',
                '-c:a', 'aac', str(path)], check=True, timeout=15)
            base = path.read_bytes()
            clip = {'start': 3, 'end': 6, 'retention_keeps': [[0,1],[1.5,3]],
                    'render_layers': {'hook': {'text': 'Keep this hook'}}}
            self.assertEqual(caption_short(path, speech(), clip, {}), 'burned')
            self.assertEqual((Path(temp) / clip['clean_filename']).read_bytes(), base)
            self.assertNotEqual(path.read_bytes(), base)
            self.assertEqual(clip['render_layers']['hook']['text'], 'Keep this hook')
            subs = clip['render_layers']['subtitles']
            self.assertEqual(subs['safeArea']['words'], 4)
            self.assertEqual([w['startMs'] for w in subs['captions']], [250, 1300])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg unavailable')
    def test_local_generation_applies_profile_without_flags_or_network(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, dest = root / 'source.mp4', root / 'shorts'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=320x180:r=15:d=18',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=18', '-c:v', 'libx264', '-threads', '1',
                '-c:a', 'aac', str(source)], check=True, timeout=20)
            original = source.read_bytes()
            words = [Row(**w) for w in speech()['segments'][0]['words']]
            segments = [Row(start=3.25, end=5.25, text='First second', words=words, avg_logprob=-.1, no_speech_prob=.05)]
            selection = {'shorts': [{'start': 0.5, 'end': 16.5}], 'analysis_provider': 'google', 'gameplay_framing': True}
            with (patch.dict(os.environ, {'PYTHON_DOTENV_DISABLED': '1', 'OPENSHORTS_BRANDING': '{"enabled":false}'}),
                    patch.object(sys, 'argv', ['main.py', '-i', str(source), '-o', str(dest)]),
                    patch('faster_whisper.WhisperModel') as model,
                    patch('backend.editing.analysis_routing.select_clips', return_value=selection) as analysis):
                os.environ.pop('OPENSHORTS_INTELLIGENT_EDITING', None)
                os.environ.pop('OPENSHORTS_NATIVE_CAPTION_SAFE_AREA', None)
                model.return_value.transcribe.return_value = (segments, Row(language='en', language_probability=.99))
                runpy.run_path(str(Path(__file__).resolve().parents[1] / 'backend' / 'editing' / 'main.py'), run_name='__main__')
                analysis.assert_called_once()
                self.assertTrue(analysis.call_args.kwargs['intelligent_editing'])
            clip = json.loads((dest / 'source_metadata.json').read_text())['shorts'][0]
            self.assertEqual((clip['render_status'], clip['caption_status'], clip['retention_status']),
                             ('completed', 'burned', 'unchanged'))
            self.assertEqual(clip['render_layers']['subtitles']['safeArea']['bottom'], 15)
            self.assertTrue((dest / clip['clean_filename']).is_file())
            self.assertEqual(source.read_bytes(), original)
