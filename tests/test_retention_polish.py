import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from backend.editing.media_timing import inspect_timing
from backend.editing.retention_polish import caption_timeline, keeps, polish, still_interval
from tests.test_opening_rank import word


class RetentionTests(unittest.TestCase):
    def test_disable_leaves_exact_legacy_timeline(self):
        source={}
        self.assertEqual(caption_timeline(source,{'start':20,'end':50}),(source,20,50))
        self.assertEqual(keeps(22,[],[],.6),[])

    def test_isolated_fillers_and_silence_after_opening_only(self):
        intervals=keeps(25,[(6,6.2,'yes'),(6.4,6.6,'Um,'),(6.8,7.2,'start')],[(2,4)],.6)
        self.assertEqual([[round(a,2),round(b,2)] for a,b in intervals],[[0,6.38],[6.62,25]])
        self.assertEqual(keeps(25,[(6,6.39,'yes'),(6.4,6.6,'um'),(6.8,7.2,'start')],[],.6),[])

    def test_uncertain_speech_and_gameplay_leave_exports_untouched(self):
        source = {'segments':[{'avg_logprob': -2, 'words':[word(6,7,'maybe')]}]}
        self.assertEqual(polish('unused.mp4', source, {'start':0,'end':20}, branded=False, threshold=.6), [])
        self.assertEqual(polish('unused.mp4', {}, {'start':0,'end':20,'framing_plan':[]}, branded=False, threshold=.6), [])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_motion_rejects_the_cut_even_without_speech(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'motion.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc=s=144x256:r=30:d=2',
                            '-c:v','libx264','-threads','1',str(path)], check=True)
            self.assertFalse(still_interval(path,.3,1.6))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_media_join_and_captions(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'short.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=blue:s=144x256:r=30:d=20',
                            '-f','lavfi','-i',"aevalsrc=0.12*sin(2*PI*400*t)*not(between(t\\,8\\,9)):s=48000:d=20",
                            '-c:v','libx264','-c:a','aac',str(path)],check=True)
            transcript={'segments':[{'words':[word(6,6.2,'Before'),word(10,10.3,'After')]}]}
            clip={'start':0,'end':20}
            intervals=polish(path,transcript,clip,branded=False,threshold=.6)
            self.assertEqual(len(intervals),2)
            shifted,_,duration=caption_timeline(transcript,clip|{'retention_keeps':intervals})
            self.assertAlmostEqual(duration,19.24,places=2)
            self.assertAlmostEqual(shifted['segments'][1]['words'][0]['start'],9.24,places=2)
            timing=inspect_timing(path)
            self.assertTrue(timing['ok'])
            self.assertAlmostEqual(timing['streams']['video']['duration'],duration,delta=.08)
