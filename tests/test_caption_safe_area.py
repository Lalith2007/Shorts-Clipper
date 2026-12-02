import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.editing.subtitles import _parse_srt, burn_subtitles, generate_srt, native_safe_area


class SafeCaptionTests(unittest.TestCase):
    def test_opt_in_and_word_chunks(self):
        for value in ('', 'not a setting', '15,15,6,5'):
            with patch.dict(os.environ, {'OPENSHORTS_NATIVE_CAPTION_SAFE_AREA': value}):
                self.assertIsNone(native_safe_area())
        with patch.dict(os.environ, {'OPENSHORTS_NATIVE_CAPTION_SAFE_AREA': '1'}):
            self.assertEqual(native_safe_area(), {'top':15,'bottom':15,'sides':6,'words':4})
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp)/'tokens.srt')
            words = [{'word':word,'start':i*.3,'end':(i+1)*.3} for i,word in enumerate('a b c d e'.split())]
            source = {'segments':[{'words':words}]}
            generate_srt(source,0,1.5,path)
            self.assertEqual([text for *_times,text in _parse_srt(path)],['a b c d e'])
            generate_srt(source,0,1.5,path,max_words=2)
            self.assertEqual([text for *_times,text in _parse_srt(path)],['a b','c d','e'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_native_caption_pixels_remain_in_the_lower_safe_area(self):
        with tempfile.TemporaryDirectory() as temp:
            source,target,srt = [str(Path(temp)/name) for name in ('base.mp4','captioned.mp4','words.srt')]
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=black:s=180x320:r=24:d=1',
                            '-c:v','libx264','-threads','1',source],check=True)
            Path(srt).write_text('1\n00:00:00,000 --> 00:00:01,000\nView\n',encoding='utf-8')
            self.assertTrue(burn_subtitles(source,srt,target,fontsize=16,font_color='#FFFFFF',
                                          safe_area={'top':15,'bottom':25,'sides':6,'words':4}))
            for second in ('.15','.4','.7'):
                frame = subprocess.check_output(['ffmpeg','-v','error','-ss',str(float(second)),'-i',target,
                                                 '-frames:v','1','-pix_fmt','gray','-f','rawvideo','-'])
                ys = [i//180 for i,pixel in enumerate(frame) if pixel>150]
                self.assertTrue(ys)
                self.assertGreaterEqual(min(ys), 160)
                self.assertLessEqual(max(ys), 243)
