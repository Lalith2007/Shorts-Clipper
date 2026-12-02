import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from backend.replay.segmented_vod import blocks, native_playlist, parse_playlist, plan_window, new_highlights, SegmentedError, transfer


class SegmentedTests(unittest.TestCase):
    def playlist(self, count=140):
        return parse_playlist('#EXTM3U\n#EXT-X-INDEPENDENT-SEGMENTS\n' + ''.join(f'#EXTINF:10.0,\n{i}.ts\n' for i in range(count)) + '#EXT-X-ENDLIST\n', 'https://test.googlevideo.com/path/list.m3u8')

    def test_only_selected_native_fragments_and_adaptive_overlap(self):
        fragments=self.playlist(); w=plan_window(fragments, 600, 600, 60, 1_000_000, 260_000_000)
        self.assertGreater(w.end,600);self.assertLess(w.end-w.start,600);self.assertGreaterEqual(600-w.start,60)
        self.assertEqual(w.fragments[0].start,w.start)
        self.assertLess(len(w.fragments),len(fragments))
        with TemporaryDirectory() as d:
            paths=[]
            def blocks(url):
                paths.append(url)
                yield bytes([0x47])+bytes(187)
            self.assertEqual(transfer(Path(d)/'native.ts',w,blocks,lambda size: None),188*len(w.fragments))
            self.assertEqual(paths,[p.url for p in w.fragments]);self.assertEqual(list(Path(d).iterdir()),[Path(d)/'native.ts'])

    def test_growing_or_unbounded_playlist_fails_closed(self):
        for fragment in ('#EXT-X-KEY:METHOD=AES-128,URI="secret"\n', '#EXT-X-BYTERANGE:30@0\n', 'https://localhost/full.ts\n', '#EXT-X-MAP:URI="init.mp4"\n'):
            with self.subTest(fragment=fragment), self.assertRaises(SegmentedError):
                parse_playlist('#EXTM3U\n'+fragment+'#EXTINF:5,\na.ts\n#EXTINF:5,\nb.ts\n#EXT-X-ENDLIST\n','https://test.googlevideo.com/playlist.m3u8')
        with self.assertRaises(SegmentedError):parse_playlist('#EXTM3U\n#EXTINF:5,\na.ts\n','https://test.googlevideo.com/playlist.m3u8')
        with self.assertRaisesRegex(SegmentedError,'storage'):plan_window(self.playlist(),0,600,60,1_000_000,1_000)

    def test_unsupported_formats_are_never_fetched_and_best_hls_is_reported(self):
        manifest=b'#EXTM3U\n#EXTINF:15,\na.ts\n#EXTINF:15,\nb.ts\n#EXT-X-ENDLIST\n'
        url='https://fixture.googlevideo.com/muxed.m3u8'
        info={'duration':30,'formats':[
            {'format_id':'2160','protocol':'https','width':3840,'height':2160,'vcodec':'av01','acodec':'none','url':'https://fixture.googlevideo.com/full.mp4'},
            {'format_id':'720','protocol':'m3u8_native','width':1280,'height':720,'vcodec':'avc1','acodec':'mp4a',
             'language':'en-US','language_preference':10,'url':url}]}
        with patch('backend.replay.segmented_vod.blocks',return_value=iter([manifest])) as read:
            _,tier,fragments=native_playlist(info)
            self.assertTrue(tier['higher_not_bounded']);self.assertEqual(tier['height'],720);self.assertEqual(tier['audio_language'],'en-US')
            self.assertEqual(len(fragments),2);read.assert_called_once_with(url,manifest=True)
        with patch('backend.replay.segmented_vod.blocks') as read:
            info['formats'].pop()
            with self.assertRaisesRegex(SegmentedError,'no full download'):native_playlist(info)
            read.assert_not_called()

    def test_segmented_refuses_muxed_dub_even_when_original_audio_exists_separately(self):
        info={'duration':30,'formats':[
            {'format_id':'mux','protocol':'m3u8_native','width':1280,'height':720,'vcodec':'avc1','acodec':'aac',
             'language':'bn','language_preference':5,'url':'https://fixture.googlevideo.com/dub.m3u8'},
            {'format_id':'audio','vcodec':'none','acodec':'aac','language':'en-US','language_preference':10}]}
        with patch('backend.replay.segmented_vod.blocks') as read:
            with self.assertRaisesRegex(SegmentedError,'original audio'):native_playlist(info)
            read.assert_not_called()

    def test_indexed_replay_pairs_native_video_with_single_original_audio(self):
        import struct
        def sidx(size, last_ticks=10000):
            init=struct.pack('>I4s',8,b'ftyp')+struct.pack('>I4s',8,b'moov')
            header=struct.pack('>I4sIIIIIHH',68,b'sidx',0,1,1000,0,0,0,3)
            return init+header+b''.join(struct.pack('>III',size,ticks,0x90000000) for ticks in (10000,10000,last_ticks))
        video='https://fixture.googlevideo.com/video';audio='https://fixture.googlevideo.com/audio'
        indexes={video:sidx(100,10000),audio:sidx(50,10000)}
        info={'duration':30,'automatic_captions':{'en-orig':[{}]},'formats':[
            dict(format_id='400',ext='mp4',protocol='https',vcodec='av01',acodec='none',width=2560,height=1440,fps=60,filesize=384,url=video),
            dict(format_id='140',ext='m4a',protocol='https',vcodec='none',acodec='aac',language='en',language_preference=-1,filesize=234,url=audio)]}
        with patch('backend.replay.segmented_mp4.ranged',side_effect=lambda url,a,b,total:iter([indexes[url]+bytes(total-len(indexes[url]))])):
            _, tier,index=native_playlist(info)
        self.assertEqual((tier['format_id'],tier['audio_format_id'],tier['audio_language']),('400','140','en'))
        self.assertEqual([(s.start,s.end,s.offset,s.size) for s in index.video.spans],[(0,10,84,100),(10,20,184,100),(20,30,284,100)])
        self.assertEqual([(s.offset,s.size) for s in index.audio.spans],[(84,50),(134,50),(184,50)])
        from dataclasses import replace
        self.assertEqual(index.digest(),replace(index,audio=replace(index.audio,url=audio+'?renewed')).digest())
        self.assertNotEqual(index.digest(),replace(index,audio=replace(index.audio,length=235)).digest())
        # YouTube reports rounded watch-page duration; the byte indexes are authoritative.
        indexes.update({video:sidx(100,10500),audio:sidx(50,10547)})
        def fetch_index(url,a,b,total):return iter([indexes[url]+bytes(total-len(indexes[url]))])
        with patch('backend.replay.segmented_mp4.ranged',side_effect=fetch_index):
            _, _, rounded=native_playlist(info | {'duration':31})
            self.assertEqual((rounded.video.spans[-1].end,rounded.audio.spans[-1].end),(30.5,30.547))
            with self.assertRaisesRegex(SegmentedError,'does not match the reported source'):
                native_playlist(info | {'duration':32})
            indexes[audio]=sidx(50,10900)
            with self.assertRaisesRegex(SegmentedError,'different timelines'):
                native_playlist(info | {'duration':31})
        for unsafe in ({'language':'bn'},{'format_id':'140-1'},{'language_preference':5}):
            with self.subTest(unsafe=unsafe),patch('backend.replay.segmented_mp4.ranged') as fetch:
                with self.assertRaisesRegex(SegmentedError,'confirmed original audio'):
                    native_playlist(info | {'formats':[info['formats'][0], info['formats'][1] | unsafe]})
                fetch.assert_not_called()

    def test_paired_ranges_require_exact_partial_response_before_body(self):
        from backend.replay.segmented_mp4 import ranged
        from backend.replay.segmented_vod import TransferError
        from unittest.mock import MagicMock
        media='https://fixture.googlevideo.com/a'
        valid={'content-range':'bytes 10-11/20','content-length':'2'}
        with patch('backend.replay.segmented_mp4.httpx.stream') as stream:
            for status, headers, expected in (
                (200,valid,TransferError), (302,valid,SegmentedError), (416,{},TransferError),
                (206,valid|{'content-range':'bytes 0-1/20'},TransferError),
                (206,valid|{'content-length':'20'},TransferError),
                (206,valid|{'content-encoding':'gzip'},TransferError),
            ):
                response=MagicMock(status_code=status,headers=headers)
                stream.return_value.__enter__.return_value=response
                with self.assertRaises(SegmentedError) as caught:list(ranged(media,10,12,20))
                self.assertIs(type(caught.exception),expected)
                response.iter_raw.assert_not_called()
                self.assertFalse(stream.call_args.kwargs['follow_redirects'])
            response=MagicMock(status_code=206,headers=valid)
            stream.return_value.__enter__.return_value=response
            for payload in (b'1',b'123'):
                response.iter_raw.return_value=iter([payload])
                with self.assertRaises(SegmentedError):list(ranged(media,10,12,20))
            response.iter_raw.return_value=iter([b'12'])
            self.assertEqual(list(ranged(media,10,12,20)),[b'12'])

    def test_paired_capacity_and_audio_coverage_checked_before_transfer(self):
        from backend.replay.segmented_mp4 import PairedIndex, Span, Track, transfer_pair
        from backend.replay.segmented_vod import Window, WindowOverflow
        from pathlib import Path
        spans=(Span(6,12,84,10),)
        video=Track('https://fixture.googlevideo.com/v',94,b'init',spans)
        audio=Track('https://fixture.googlevideo.com/a',94,b'init',spans)
        with patch('backend.replay.segmented_mp4.ranged') as fetch:
            with self.assertRaises(WindowOverflow):
                transfer_pair(Path('never-created'),Window(6,12,12,spans,27),PairedIndex(video,audio),lambda n:None)
            with self.assertRaisesRegex(SegmentedError,'does not cover'):
                transfer_pair(Path('never-created'),Window(6,12,12,spans,100),PairedIndex(video,Track(audio.url,94,b'init',(Span(7,12,84,10),))),lambda n:None)
            fetch.assert_not_called()

    def test_paired_timing_rejects_a_delayed_track(self):
        from pathlib import Path
        import shutil
        import subprocess
        from tempfile import TemporaryDirectory
        from backend.replay.segmented_mp4 import verify_window
        if not shutil.which('ffmpeg'):self.skipTest('requires FFmpeg')
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'timing.mkv'
            for offset in (0,.4):
                subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=size=64x64:rate=30',
                                '-itsoffset',str(offset),'-f','lavfi','-i','sine=frequency=440:sample_rate=48000',
                                '-t','2','-c:v','mpeg4','-c:a','aac',str(path)],check=True,timeout=10)
                if offset:
                    with self.assertRaisesRegex(SegmentedError,'A/V timeline check'):verify_window(path,2.)
                else:verify_window(path,2.)

    def test_transport_refusals_do_not_follow_redirects_or_read_large_bodies(self):
        class Unreadable(httpx.SyncByteStream):
            def __iter__(self):raise AssertionError('Unbounded body was read')
        for status,headers in ((302,{'Location':'https://fixture.googlevideo.com/full.mp4'}),
                               (200,{'Content-Length':'9000000000'}), (206,{})):
            seen=[]
            def handler(req):
                seen.append(str(req.url));return httpx.Response(status,headers=headers,stream=Unreadable())
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                with patch('backend.replay.segmented_vod.httpx.stream',side_effect=lambda m,u,**kw:client.stream(m,u,follow_redirects=kw['follow_redirects'])):
                    with self.assertRaises(SegmentedError):list(blocks('https://fixture.googlevideo.com/0.ts'))
            self.assertEqual(seen,['https://fixture.googlevideo.com/0.ts'])

    def test_segmented_empty_selection_does_not_run_fillers_or_alternate_providers(self):
        import json
        from backend.editing.analysis_routing import AnalysisError, parse_selection, select_clips
        empty=json.dumps({'shorts':[]})
        self.assertEqual(parse_selection(empty,60,'fixture',allow_empty=True),{'shorts':[]})
        with self.assertRaises(AnalysisError):parse_selection(empty,60,'fixture')
        with (patch('backend.editing.analysis_routing._google_selection',return_value={'shorts':[]}) as select,
              patch('backend.editing.analysis_routing.heuristic_clips') as heuristic,patch('backend.editing.analysis_routing.omniroute_with_failover') as gateway):
            self.assertEqual(select_clips({'text':'Quiet interval'},60,prompt_template='{transcript_text}',segmented=True)['shorts'],[])
            self.assertEqual(select.call_args.kwargs,{'allow_empty':True,'gameplay_framing':False})
            heuristic.assert_not_called();gateway.assert_not_called()

    def test_absolute_interval_dedup_and_boundary_context(self):
        w=plan_window(self.playlist(),600,600,60,100_000,280_000_000)
        def c(a,b):return {'start':a-w.start,'end':b-w.start}
        candidates=new_highlights([c(580,610),c(600,630),c(635,662),c(w.end-30,w.end-1)],w.start,w.end,1400,[(578,612)])
        self.assertEqual([(i['source_start'],i['source_end']) for i in candidates],[(635,662)])
        self.assertEqual(new_highlights([],0,600,1400,[]),[])
