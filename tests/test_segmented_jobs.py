"""Disposable segmented acceptance: real archive/decode, no provider or production writes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from backend.publishing.publishing_pack import PublishingStore, atomic_json
from backend.replay.segmented_jobs import SegmentedJobs, render_lease
from backend.replay.segmented_vod import Fragment, SCRATCH_LIMIT, SegmentedError, TransferError


class Interrupted(BaseException):
    pass


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
class SegmentedRecovery(unittest.TestCase):
    def setUp(self):
        tmp=self.enterContext(TemporaryDirectory())
        self.root=Path(tmp).resolve()
        self.store=PublishingStore(self.root/'generated',output_root=self.root/'saved')
        self.store.output_root.mkdir()
        self.prepare=Mock()
        self.jobs=SegmentedJobs(self.root/'segmented',self.store.load,self.archive,self.prepare,self.store.output_root)
        self.url='https://www.youtube.com/watch?v=ABCDEFGHIJK'
        self.key=self.jobs.create(self.url,'ABCDEFGHIJK',120,60,{'enabled':False})['id']
        self.fragments=tuple(Fragment(i,i+10,f'https://fixture.googlevideo.com/{i}.ts') for i in range(0,240,10))
        self.tier=dict(estimated_bps=500_000,format_id='fixture',height=180,width=320,fps=15,vcodec='avc1',acodec='mp4a',dynamic_range='SDR',audio_language='en-US')
        self.enterContext(patch('backend.replay.segmented_jobs.probe_youtube_metadata',return_value={'id':'ABCDEFGHIJK'}))
        self.enterContext(patch('backend.replay.segmented_jobs.native_playlist',return_value=({'title':'Fixture'},self.tier,self.fragments)))
        self.read=self.enterContext(patch('backend.replay.segmented_jobs.blocks',side_effect=lambda _:iter([b'\x47'+bytes(187)])))
        self.enterContext(patch.object(self.jobs,'capacity',return_value=SCRATCH_LIMIT))
        self.render=self.enterContext(patch.object(self.jobs,'render',side_effect=self.fixture_render))

    def fixture_render(self,scratch,context,_key,_lease):
        # First window has one validated twin; the others have no compelling material.
        if context['start']!=0:return {'shorts':[]}
        output=scratch/'native_clip_1.mp4'
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=size=90x160:rate=15',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','15',
                        '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac',str(output)],check=True,timeout=30)
        shutil.copyfile(output,scratch/'native_clip_1_clean.mp4')
        metadata={'analysis_provider':'google','shorts':[{'start':10,'end':25,'source_start':10,'source_end':25,
                   'render_status':'completed','caption_status':'burned','branding':{'enabled':False}}]}
        atomic_json(scratch/'native_metadata.json',metadata)
        return metadata

    def archive(self,key,job):
        scratch=Path(job['output_dir']); data=json.loads((scratch/'native_metadata.json').read_text())
        return self.store.create(key,scratch,data,'native',job['source'],resume_owned=True)

    def test_restart_reconciles_saved_pack_before_advancing_and_keeps_earlier_packs(self):
        real_validate=self.jobs.validate_pack
        with patch.object(self.jobs,'validate_pack',side_effect=Interrupted):
            with self.assertRaises(Interrupted):self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key);child=state['current']['pack_id']; directory=self.jobs.directory(self.key)
        pack=self.store.load(child); original=(Path(pack['folder'])/pack['clips'][0]['filename']).read_bytes()
        self.assertEqual(state['cursor'],0)
        self.assertTrue((directory/'scratch/native.ts').exists())
        self.assertEqual(self.render.call_count,1)
        self.prepare.assert_not_called()
        with patch.object(self.jobs,'render',side_effect=SegmentedError('later failure')) as later:
            self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key)
        self.assertEqual((state['status'],state['windows'],state['packs'],state['intervals']),('failed',1,[child],[[10,25]]))
        self.assertGreater(state['reclaimed_bytes'],0)
        self.assertEqual(later.call_args.args[1]['existing'],[[10,25]])
        self.prepare.assert_called_once_with(child)
        self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key)
        self.assertEqual((state['status'],state['cursor'],state['windows']),('completed',240,3))
        self.assertEqual(state['packs'],[child])
        self.assertEqual((Path(pack['folder'])/pack['clips'][0]['filename']).read_bytes(),original)
        self.assertEqual(real_validate(self.store.load(child),1)[0][0]['source_end'],25)
        self.assertFalse((directory/'scratch').exists())
        self.assertEqual(self.jobs.public(state)['percent'],100.0)
        self.prepare.assert_called_once_with(child)

    def test_resume_discards_only_legacy_lossless_cuts_for_unfinished_clips(self):
        scratch=self.jobs.directory(self.key)/'scratch'
        scratch.mkdir()
        metadata=scratch/'native_metadata.json'
        atomic_json(metadata,{'shorts':[{'render_status':'pending'},{'render_status':'completed'}]})
        for name in ('native.mkv','temp_native_clip_1.mkv','temp_native_clip_2.mkv','temp_other.mkv','native_clip_2.mp4'):
            (scratch/name).write_bytes(b'keep unless unfinished working cut')
        def spawn(*args,**kwargs):
            self.assertEqual(kwargs['env']['OPENSHORTS_SEGMENT_WORKER_OMNIROUTE'],'1')
            self.assertTrue(json.loads((scratch/'context.json').read_text())['gameplay_framing'])
            self.assertFalse((scratch/'temp_native_clip_1.mkv').exists())
            for name in ('native.mkv','temp_native_clip_2.mkv','temp_other.mkv','native_clip_2.mp4'):
                self.assertTrue((scratch/name).exists())
            self.assertEqual(json.loads(metadata.read_text())['shorts'][0]['render_status'],'pending')
            atomic_json(metadata,{'shorts':[{'render_status':'completed'},{'render_status':'completed'}]})
            worker=Mock(returncode=0);worker.poll.return_value=0
            return worker
        with patch('backend.replay.segmented_jobs.subprocess.Popen',side_effect=spawn):
            SegmentedJobs.render(self.jobs,scratch,{'tier':{'transport':'indexed_mp4'},'branding':{}},'fixture',9)

    def test_interrupted_archive_can_reuse_only_its_owned_folder(self):
        with patch('backend.publishing.publishing_pack._copy_new',side_effect=Interrupted):
            with self.assertRaises(Interrupted):self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['cursor'],0)
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'completed')
        self.assertEqual(len(self.store.list()),1)
        self.prepare.assert_called_once()

    def test_network_retry_and_low_disk_do_not_commit_or_fall_back(self):
        with patch('backend.replay.segmented_jobs.time.sleep'),patch('backend.replay.segmented_jobs.blocks',side_effect=TransferError('offline')) as transport:
            self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key)
        self.assertEqual((state['status'],state['cursor'],state['packs']),('waiting_network',0,[]))
        self.assertEqual(transport.call_count,3)
        self.assertTrue(all(c.args[0]==self.fragments[0].url for c in transport.call_args_list))
        with patch.object(self.jobs,'capacity',return_value=-1):
            self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'failed')
        self.read.assert_not_called();self.render.assert_not_called();self.prepare.assert_not_called()
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'completed')

    def test_public_metadata_deferral_uses_bounded_backoff_and_preserves_checkpoint(self):
        from backend.replay.youtube_auth import YouTubeDownloadError
        deferred = YouTubeDownloadError('PUBLIC_METADATA_DEFERRED','fixture token must not leak')
        initial = self.jobs.load(self.key)
        with patch('backend.replay.segmented_jobs.probe_youtube_metadata',side_effect=deferred) as probe:
            for attempt, delay in enumerate((120,240,480),1):
                with patch('backend.replay.segmented_jobs.time.time',return_value=10000):
                    self.jobs.run(self.key,'fixture')
                row = self.jobs.load(self.key)
                self.assertEqual((row['status'],row['metadata_deferrals'],row['retry_at']),('waiting_network',attempt,10000+delay))
                self.assertEqual([row[k] for k in ('cursor','windows','packs')],[initial[k] for k in ('cursor','windows','packs')])
                self.assertNotIn('fixture token',row['error'])
            self.jobs.run(self.key,'fixture')
            self.assertEqual(self.jobs.load(self.key)['status'],'failed')
            self.assertEqual(probe.call_count,4)
            self.assertTrue(probe.call_args.kwargs['public_metadata_retry'])
        with patch('backend.replay.segmented_jobs.probe_youtube_metadata',side_effect=YouTubeDownloadError('AUTH_REQUIRED','private')) as probe:
            self.jobs.run(self.key,'fixture')
            probe.assert_called_once()
            self.assertIn('sign-in or age verification',self.jobs.load(self.key)['error'])
        self.render.assert_not_called()
        self.prepare.assert_not_called()
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'completed')

    def test_pause_waits_for_commit_then_resume_continues(self):
        self.prepare.side_effect=lambda _:self.jobs.set_pause(self.key,True)
        self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key)
        self.assertEqual((self.jobs.public(state)['status'],state['windows']),('paused',1))
        self.assertFalse((self.jobs.directory(self.key)/'scratch').exists())
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.render.call_count,1)
        self.jobs.set_pause(self.key,False)
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'completed')

    def test_paired_resume_locks_both_tracks_but_allows_new_signed_urls(self):
        from dataclasses import replace
        from backend.replay.segmented_mp4 import PairedIndex, Span, Track

        spans=tuple(Span(i,i+10,100+i*10,100) for i in range(0,240,10))
        video=Track('https://fixture.googlevideo.com/video',2500,b'init',spans)
        audio=replace(video,url='https://fixture.googlevideo.com/audio')
        pair=PairedIndex(video,audio)
        tier=self.tier|{'transport':'indexed_mp4','audio_format_id':'140'}
        seen=[]
        def acquire(path,window,index,check,*,pass_fds):
            if not seen:
                seen.append((window.start,window.end,index.audio.url))
                raise TransferError('Rejected exact range; no body read.')
            self.assertEqual(len(pass_fds),1)
            self.assertEqual(path.name,'native.mkv')
            path.write_bytes(b'fixture')
            seen.append((window.start,window.end,index.audio.url))
            return 7
        def render(scratch,context,key,lease):
            self.assertTrue((scratch/'native.mkv').is_file())
            self.jobs.set_pause(self.key,True)
            return {'shorts':[]}
        with (patch('backend.replay.segmented_jobs.native_playlist') as playlist,
              patch('backend.replay.segmented_jobs.transfer_pair',side_effect=acquire),patch.object(self.jobs,'render',side_effect=render)):
            playlist.return_value=({'title':'Fixture'},tier,pair)
            self.jobs.run(self.key,'fixture')
            failed=self.jobs.load(self.key)
            self.assertEqual((failed['status'],failed['windows'],failed['cursor']),('waiting_network',0,0))
            self.assertNotIn('downloaded',failed['current'])
            self.jobs.run(self.key,'fixture')
            self.assertEqual(self.jobs.load(self.key)['windows'],1)
            self.jobs.set_pause(self.key,False)
            playlist.return_value=({'title':'Fixture'},tier,replace(pair,audio=replace(audio,init=b'changed')))
            self.jobs.run(self.key,'fixture')
            self.assertIn('rendition changed',self.jobs.load(self.key)['error'])
            self.assertEqual(len(seen),2)
            playlist.return_value=({'title':'Fixture'},tier,replace(pair,audio=replace(audio,url=audio.url+'?renewed')))
            self.jobs.run(self.key,'fixture')
        self.assertEqual(seen,[(0,120,audio.url),(0,120,audio.url),(60,180,audio.url+'?renewed')])
        self.assertNotIn('googlevideo.com',(self.jobs.directory(self.key)/'state.json').read_text())
        self.read.assert_not_called();self.prepare.assert_not_called()

    def test_validated_segment_stages_an_unapproved_draft_in_ledger(self):
        from tests.test_youtube_publisher import FakeAPI, FakeConnection, FakeResearch, NOW
        from backend.publishing.youtube_publisher import YouTubePublisher
        api=FakeAPI()
        publisher=YouTubePublisher(self.root/'publisher',self.store,connection=FakeConnection(),api=api,
                                   research=FakeResearch(),clock=lambda:NOW,sessions={})
        self.addCleanup(publisher.close)
        self.jobs.prepare=publisher.prepare_pack
        self.jobs.run(self.key,'fixture')
        state=self.jobs.load(self.key)
        self.assertEqual(state['status'],'completed')
        draft,=publisher.status()['drafts']
        self.assertEqual((draft['job_id'],draft['state']),(state['packs'][0],'draft'))
        self.assertFalse(draft['rights_confirmed']);self.assertIsNone(draft['synthetic_media'])
        self.assertEqual([item['id'] for item in publisher.manager.ledger()['items']],[draft['id']])
        self.assertFalse(publisher.run_once());self.assertEqual(api.inserts,[])

    def test_worker_lease_survives_parent_descriptor_close(self):
        with render_lease(self.jobs.root/'worker.lock') as fd:
            worker_fd=os.dup(fd)
        try:
            self.jobs.run(self.key,'fixture')
            self.read.assert_not_called()
        finally:os.close(worker_fd)
        self.jobs.run(self.key,'fixture')
        self.assertEqual(self.jobs.load(self.key)['status'],'completed')


class SegmentedAPI(unittest.TestCase):
    def test_local_consent_probe_and_resume_are_separate(self):
        from fastapi.testclient import TestClient
        import backend.api.app as module
        with TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();prepare=Mock()
            store=SegmentedJobs(root/'segments',Mock(),Mock(),prepare,root)
            with (patch.object(module,'segmented_jobs',store),patch.object(module,'queue_segmented') as queue,
                  patch.object(module,'DISABLE_YOUTUBE_URL',False),patch.dict(os.environ,{'GEMINI_API_KEY':'fixture'}),
                  patch.object(module,'probe_youtube_metadata',return_value={'title':'Final stream','duration':1900,'live_status':'was_live','formats':[{'url':'https://signed.invalid/token'}]}) as probe):
                local=TestClient(module.app,client=('127.0.0.1',50000),base_url='http://127.0.0.1:8000')
                origin={'Origin':'http://127.0.0.1:5173'}
                url={'url':'https://youtu.be/ABCDEFGHIJK'}
                self.assertEqual(local.post('/api/segmented/probe',headers=origin,json=url).status_code,401)
                headers=origin|{'X-CSRF-Token':local.get('/api/config',headers=origin).json()['csrf_token']}
                external=headers|{'Origin':'https://outside.invalid'}
                self.assertEqual(local.get('/api/segmented',headers=external).status_code,403)
                self.assertEqual(local.post('/api/segmented',headers=headers,json=url|{'download_and_reuse_authorized':False}).status_code,400)
                queue.assert_not_called();probe.assert_not_called()
                r=local.post('/api/segmented/probe',headers=headers,json=url)
                self.assertEqual(r.status_code,200,r.text)
                self.assertTrue(r.json()['recommend_segmented']);self.assertNotIn('signed.invalid',r.text)
                r=local.post('/api/segmented',headers=headers,json=url|{'download_and_reuse_authorized':True})
                self.assertEqual(r.status_code,200,r.text)
                key=r.json()['id'];queue.assert_called_once_with(key)
                self.assertEqual(local.get('/api/segmented',headers=origin).json()['jobs'][0]['shorts'],0)
                self.assertEqual(local.post(f'/api/segmented/{key}/resume',headers=external,json={}).status_code,403)
                state=store.load(key)
                state.update(status='failed',error='Old source error')
                atomic_json(store.directory(key)/'state.json',state)
                active={'other':{'status':'processing','segmented':True}}
                queue.side_effect=lambda key:active.setdefault(key,{'status':'queued','segmented':True})
                with patch.object(module,'jobs',active):
                    self.assertEqual(local.post(f'/api/segmented/{key}/resume',headers=headers,json={}).json(),{'id':key})
                    pending,=local.get('/api/segmented',headers=origin).json()['jobs']
                    self.assertEqual((pending['status'],pending['error']),('queued',None))
                    self.assertEqual(store.load(key)['error'],'Old source error')
                    self.assertEqual(local.post(f'/api/segmented/{key}/pause',headers=headers,json={}).status_code,200)
                    paused,=local.get('/api/segmented',headers=origin).json()['jobs']
                    self.assertEqual(paused['status'],'paused')
                prepare.assert_not_called()


if __name__=='__main__':unittest.main()
