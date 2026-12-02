"""All publisher API calls are fake. No credentials, downloads or Google writes."""
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from backend.publishing.youtube_publisher import YouTubePublisher, PublisherError
from backend.publishing.youtube_publisher_schedule import propose, validate_schedule, display_times
from backend.publishing.youtube_publisher_transport import check_session, PublisherHTTPError
from tests.test_youtube_publisher_packs import pack_fixture, JOB

CHANNEL = 'UC' + 'p'*22
VIDEO = 'synthetic01'
NOW = datetime(2026,11,18,0,0,tzinfo=timezone.utc)

class FakeConnection:
    def __init__(self): self.channel={'id':CHANNEL,'title':'Synthetic publisher'}; self.generation=0; self.lock=__import__('threading').RLock()
    def status(self): return {'state':'connected' if self.channel else 'disconnected','channel':self.channel,'channels':[],'notice':''}
    def access_token(self): return 'synthetic-access'
    def close(self): pass

class FakeAPI:
    def __init__(self): self.inserts=[]; self.puts=[]; self.probes=0; self.fail=None; self.next_offset=0; self.complete=True; self.inventory_rows=[]
    def inventory(self): return {'complete':True,'videos':self.inventory_rows,'fetched_at':NOW.timestamp()}
    def initiate(self, body, size):
        self.inserts.append(body)
        if self.fail=='initiate': raise TimeoutError('private details must never leak')
        self.body=body;return 'https://www.googleapis.com/upload/youtube/v3/videos?upload_id=synthetic-session'
    def transfer(self, url, data, start, total):
        self.puts.append((start,len(data)))
        if self.fail=='chunk': raise TimeoutError('uncertain final response')
        return {'status':200,'offset':total,'video_id':VIDEO}
    def probe(self, url, total):
        self.probes+=1
        if self.fail=='expired': raise PublisherHTTPError(404)
        if self.complete:return {'status':200,'offset':total,'video_id':VIDEO}
        return {'status':308,'offset':self.next_offset,'video_id':None}
    def video(self, video_id):
        return {'id':video_id,'snippet':{'channelId':CHANNEL,**self.body['snippet']},'status':self.body['status'],
                'paidProductPlacementDetails':self.body['paidProductPlacementDetails'], 'processingDetails':{'processingStatus':'succeeded'}}

class FakeResearch:
    def research(self, pack, refresh=False): return {'status':'not_configured','caveat':'Topical only; not verified trending.','clips':[],'researched_at':None}

class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name).resolve();self.store,self.folder,self.pack=pack_fixture(self.root)
        self.auth=FakeConnection();self.api=FakeAPI();self.now=NOW;self.sessions={}
        self.service=self.make()
    def make(self):
        return YouTubePublisher(self.root/'publisher', self.store, connection=self.auth, api=self.api,
                               research=FakeResearch(), clock=lambda:self.now, probe=lambda p:True, sessions=self.sessions)
    def tearDown(self):self.service.close();self.temp.cleanup()
    def ready(self):
        row=self.service.prepare(JOB,0)
        return self.service.edit(row['id'],row['version'],{'made_for_kids':False,'synthetic_media':False,'paid_promotion':False,
                 'rights_confirmed':True,'preview_reviewed':True,'historical_upload_reviewed':True,'category_id':'20'})
    def approve(self, mode='schedule'):
        row=self.ready();preview=self.service.preview([row['id']],mode=mode)
        return self.service.approve(preview['preview_id'],'UPLOAD TO '+CHANNEL)
    def row(self):return self.service.status()['drafts'][0]
    def test_consolidated_cross_job_plan_isolates_exceptions_and_freezes_selection(self):
        import shutil, uuid
        from unittest.mock import patch
        def draft(index, declarations=True):
            job=str(uuid.uuid4());folder=self.folder.parent/('source--'+job);shutil.copytree(self.folder,folder)
            pack=json.loads((folder/'pack.json').read_text());pack['job_id']=job;(folder/'pack.json').write_text(json.dumps(pack))
            (folder/'clip-01.mp4').write_bytes(bytes([index])*80)
            r=self.service.prepare(job,0)
            return self.service.edit(r['id'],r['version'],dict(made_for_kids=False,synthetic_media=False,paid_promotion=False)) if declarations else r
        a,b,c=draft(1),draft(2),draft(3,False)
        with patch('backend.publishing.channel_manager_qc.technical_qc',return_value={'ok':True,'blockers':[]}):
            def plan():return self.service.preview([r['id'] for r in (a,b,c)],mode='schedule',batch_versions={r['id']:r['version'] for r in (a,b,c)})
            p=plan();self.assertEqual([i['id'] for i in p['items']],[a['id'],b['id']]);self.assertEqual([i['id'] for i in p['exceptions']],[c['id']]);self.assertNotEqual(p['items'][0]['publish_at'],p['items'][1]['publish_at'])
            with self.assertRaises(ValueError):self.service.approve(p['preview_id'],p['confirmation'])
            with self.assertRaises(ValueError):self.service.approve_selection(p['preview_id'],CHANNEL,[c['id']],True)
            with self.assertRaises(ValueError):self.service.approve_selection(p['preview_id'],CHANNEL,[a['id']],False)
            self.service.edit(a['id'],a['version'],{'title':'Changed'})
            with self.assertRaises(ValueError):self.service.approve_selection(p['preview_id'],CHANNEL,[b['id'],a['id']],True)
            self.assertFalse(self.service.run_once());self.assertEqual(self.api.inserts,[])
            self.service.approve_selection(p['preview_id'],CHANNEL,[b['id']],True)
            with self.service.db() as db:r=self.service.get(db,b['id']);self.assertFalse(r['preview_reviewed']);self.assertTrue(r['approval']['batch_declaration']);self.assertEqual(r['publish_at'],p['items'][1]['publish_at'])
            self.service.run_once();self.assertEqual(self.api.inserts,[p['items'][1]['request']]);self.assertFalse(self.service.run_once())

    def test_consolidated_schedule_waits_inside_horizon_and_revocation_blocks_send(self):
        from unittest.mock import patch
        row=self.ready();slot=self.now+timedelta(days=6)
        row=self.service.edit(row['id'],row['version'],{'publish_at':slot.isoformat()})
        with patch('backend.publishing.channel_manager_qc.technical_qc',return_value={'ok':True}):
            plan=self.service.preview([row['id']],batch_versions={row['id']:row['version']})
        self.service.approve_selection(plan['preview_id'],CHANNEL,[row['id']],True)
        self.assertFalse(self.service.run_once());self.assertEqual(self.api.inserts,[])
        self.service.close();self.now+=timedelta(days=4);self.service=self.make()
        with self.service.db(True) as db:self.service.manager.put(db,'auto_publisher_revoked_at',self.now.timestamp())
        self.assertTrue(self.service.run_once());self.assertEqual(self.api.inserts,[])
        self.assertEqual(self.row()['state'],'blocked');self.assertIn('grant changed',self.row()['notice'])
        self.assertEqual(self.row()['publish_at'],plan['items'][0]['publish_at'])

    def test_queue_default_never_uploads_and_approval_snapshot_is_private(self):
        row=self.ready();p=self.service.preview([row['id']]);self.assertEqual(self.api.inserts,[])
        body=p['items'][0]['request'];self.assertEqual(body['status']['privacyStatus'],'private')
        self.assertEqual(body['snippet']['title'],'My manual title');self.assertIn('#GTA #Gaming',body['snippet']['description'])
        self.assertNotIn('#GTA',body['snippet']['tags']);self.assertIn('publishAt',body['status'])
        with self.assertRaises(PublisherError):self.service.approve(p['preview_id'],'yes')
        self.service.approve(p['preview_id'],'UPLOAD TO '+CHANNEL)
        self.assertEqual(self.api.inserts,[]);self.service.run_once()
        self.assertEqual(len(self.api.inserts),1);self.assertEqual(self.row()['state'],'scheduled')
        self.assertEqual(self.row()['video_id'],VIDEO)
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)
    def test_immediate_visibility_is_verified_after_worker_restart(self):
        row=self.ready()
        row=self.service.edit(row['id'],row['version'],{'publish_at':None})
        preview=self.service.preview([row['id']],mode='upload',visibility='unlisted')
        self.assertEqual(preview['items'][0]['request']['status']['privacyStatus'],'unlisted')
        self.assertNotIn('publishAt',preview['items'][0]['request']['status'])
        self.service.approve(preview['preview_id'],'UPLOAD TO '+CHANNEL)
        self.service.close();self.service=self.make()
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)
        self.assertEqual(self.api.inserts[0],preview['items'][0]['request'])
        self.assertEqual(self.row()['state'],'uploaded')
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)

    def test_visibility_and_schedule_conflicts_fail_before_insert(self):
        row=self.ready()
        row=self.service.edit(row['id'],row['version'],{'publish_at':'2026-11-27T00:00:00Z'})
        for args in ({'mode':'upload'},{'mode':'upload','visibility':'bogus'},
                     {'mode':'upload','visibility':'public'},{'mode':'schedule','visibility':'unlisted'}):
            with self.subTest(args=args), self.assertRaises(PublisherError):
                self.service.preview([row['id']],**args)
        self.assertEqual(self.api.inserts,[])

    def test_expired_schedule_never_falls_back_to_immediate_public(self):
        self.approve()
        approved=self.row()['publish_at']
        self.now+=timedelta(days=7)
        self.service.close();self.service=self.make()
        self.service.run_once()
        self.assertEqual(self.api.inserts,[])
        self.assertEqual(self.row()['state'],'blocked')
        self.assertEqual(self.row()['publish_at'],approved)
        self.assertIsNone(self.row()['intent_at'])

    def test_first_preview_after_research_expiry_is_approvable(self):
        row=self.ready()
        self.now+=timedelta(hours=7)
        preview=self.service.preview([row['id']],mode='schedule')
        item=preview['items'][0]
        self.assertGreater(item['version'],row['version'])  # Preview refreshed stale research.
        self.service.approve(preview['preview_id'],'UPLOAD TO '+CHANNEL)
        self.assertEqual(self.api.inserts,[])
        self.service.run_once()
        self.assertEqual(self.api.inserts,[item['request']])
        self.assertEqual(self.row()['state'],'scheduled')

    def test_discarded_preview_cannot_approve_after_restart(self):
        preview=self.service.preview([self.ready()['id']])
        self.service.discard_preview(preview['preview_id'])
        self.service.close();self.service=self.make()
        with self.assertRaises(PublisherError):self.service.approve(preview['preview_id'],'UPLOAD TO '+CHANNEL)
        self.assertFalse(self.service.run_once());self.assertEqual(self.api.inserts,[])

    def test_changed_approval_immediately_before_insert_sends_nothing(self):
        self.approve();original=self.service.inventory
        def change_after_inventory():
            result=original();row=self.row()
            self.service.edit(row['id'],row['version'],{'title':'Changed before insert'})
            return result
        with patch.object(self.service,'inventory',side_effect=change_after_inventory):self.service.run_once()
        self.assertEqual(self.api.inserts,[])
        self.assertIsNone(self.row()['intent_at'],'Changed draft must not be recorded as an upload attempt.')

    def test_manual_source_date_errors_require_explicit_resolution(self):
        from backend.publishing.publishing_pack import details_text
        self.pack['clips'][0]['details']['publishing_recommendation']='2020-01-01T05:30:00+05:30'
        (self.folder/'pack.json').write_text(json.dumps(self.pack));(self.folder/'YOUTUBE_UPLOAD_DETAILS.txt').write_text(details_text(self.pack))
        row=self.ready()
        with self.assertRaises(PublisherError):self.service.preview([row['id']])
        row=self.service.edit(row['id'],row['version'],{'publish_at':None})
        self.assertEqual(len(self.service.preview([row['id']])['items']),1)

    def test_crossprocess_worker_lock_keeps_uploads_serial(self):
        from backend.publishing.youtube_publisher import worker_lock
        self.approve('private_test')
        with worker_lock(self.service.root/'worker.lock') as acquired:
            self.assertTrue(acquired);self.assertFalse(self.service.run_once())
        self.assertEqual(self.api.inserts,[])
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)

    def test_private_test_omits_publish_at_and_survives_restart(self):
        self.approve('private_test');self.service.run_once();self.assertNotIn('publishAt',self.api.inserts[0]['status'])
        self.assertEqual(self.row()['state'],'private_test_uploaded');self.service.close();self.service=self.make()
        self.assertEqual(self.row()['video_id'],VIDEO)
        with self.assertRaises(PublisherError):self.service.prepare(JOB,0)
    def test_youtube_tag_reordering_preserves_verified_metadata(self):
        row=self.ready();self.service.edit(row['id'],row['version'],{'tags':'alpha,beta'})
        self.approve('private_test');original=self.api.video
        def video(video_id):
            result=original(video_id)
            result['snippet']={**result['snippet'],'tags':['beta','alpha']}
            return result
        self.api.video=video;self.service.run_once()
        self.assertEqual(self.row()['state'],'private_test_uploaded')
        self.assertEqual(len(self.api.inserts),1)

    def test_repeated_tag_cannot_replace_an_approved_tag(self):
        row=self.ready();self.service.edit(row['id'],row['version'],{'tags':'alpha,beta'})
        self.approve('private_test');original=self.api.video
        def video(video_id):
            result=original(video_id)
            result['snippet']={**result['snippet'],'tags':['alpha','alpha']}
            return result
        self.api.video=video;self.service.run_once()
        self.assertEqual(self.row()['state'],'needs_investigation')
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)

    def test_absent_synthetic_disclosure_stays_blocked_without_reinsert(self):
        self.approve('private_test');original=self.api.video
        def video(video_id):
            result=original(video_id)
            result['status']={k:v for k,v in result['status'].items() if k!='containsSyntheticMedia'}
            return result
        self.api.video=video;self.service.run_once()
        self.assertEqual(self.row()['state'],'needs_investigation')
        self.assertIn('disclosure',self.row()['notice'])
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)

    def test_ambiguous_initiation_never_reinserted_after_restart(self):
        self.approve();self.api.fail='initiate';self.service.run_once();self.assertEqual(self.row()['state'],'needs_investigation')
        self.service.close();self.service=self.make();self.api.fail=None;self.service.run_once()
        self.assertEqual(len(self.api.inserts),1);self.assertNotIn('private details',json.dumps(self.service.status()))
    def test_lost_final_response_queries_same_session_not_new_insert(self):
        self.approve();self.api.fail='chunk';self.service.run_once();self.assertEqual(self.row()['state'],'paused')
        self.now+=timedelta(minutes=10);self.api.fail=None;self.service.run_once()
        self.assertGreater(self.api.probes,0);self.assertEqual(len(self.api.inserts),1);self.assertEqual(self.row()['state'],'scheduled')
    def test_expired_session_halts_without_new_insert(self):
        self.approve();self.api.fail='chunk';self.service.run_once();self.now+=timedelta(minutes=10);self.api.fail='expired';self.service.run_once()
        self.assertEqual(self.row()['state'],'needs_investigation');self.assertEqual(len(self.api.inserts),1)
    def test_metadata_source_or_channel_changes_invalidate_approval(self):
        for kind in ('draft','source','channel'):
            with self.subTest(kind=kind):
                self.approve();r=self.row()
                if kind=='draft': self.service.edit(r['id'],r['version'],{'title':'New title'})
                elif kind=='source': (self.folder/'clip-01.mp4').write_bytes(b'changed bytes')
                else: self.auth.channel={'id':'UC'+'q'*22,'title':'Other channel'}
                self.service.run_once();self.assertEqual(self.api.inserts,[])
                self.service.close();self.temp.cleanup();self.setUp()
    def test_conflict_needs_explicit_choice_and_review(self):
        p=self.folder/'YOUTUBE_UPLOAD_DETAILS.txt';p.write_text(p.read_text().replace('My manual title','Text title'))
        row=self.ready()
        with self.assertRaises(PublisherError):self.service.preview([row['id']])
        row=self.service.edit(row['id'],row['version'],{'metadata_choice':'text'})
        p=self.service.preview([row['id']]);self.assertEqual(p['items'][0]['request']['snippet']['title'],'Text title')
        self.assertIn('My manual title',(self.folder/'pack.json').read_text())
    def test_incomplete_inventory_or_schedule_conflict_blocks(self):
        row=self.ready()
        with patch.object(self.api,'inventory',return_value={'complete':False,'videos':[]}):
            with self.assertRaises(PublisherError):self.service.preview([row['id']])
        row=self.service.edit(row['id'],row['version'],{'publish_at':'2026-11-20T00:00:00Z'})
        self.api.inventory_rows=[{'video_id':'other','publish_at':'2026-11-20T01:00:00Z'}]
        with self.assertRaises(ValueError):self.service.preview([row['id']])
    def test_stale_preview_and_unset_disclosures_block(self):
        r=self.service.prepare(JOB,0)
        with self.assertRaises(PublisherError):self.service.preview([r['id']])
        r=self.ready();p=self.service.preview([r['id']]);self.service.edit(r['id'],r['version'],{'description':'Edited after preview'})
        with self.assertRaises(PublisherError):self.service.approve(p['preview_id'],'UPLOAD TO '+CHANNEL)
    def test_approval_is_transactional_across_instances(self):
        row=self.ready();a=self.service.preview([row['id']]);b=self.service.preview([row['id']]);other=self.make()
        try:
            self.service.approve(a['preview_id'],'UPLOAD TO '+CHANNEL)
            with self.assertRaises(PublisherError):other.approve(b['preview_id'],'UPLOAD TO '+CHANNEL)
        finally:other.close()
    def test_past_date_lead_time_and_duplicate_hash_block(self):
        r=self.ready();r=self.service.edit(r['id'],r['version'],{'publish_at':'2020-01-01T00:00:00Z'})
        with self.assertRaises(ValueError):self.service.preview([r['id']])
        with self.assertRaises(ValueError):self.service.preview([r['id']],lead_minutes=1)
    def test_no_session_uri_or_credentials_in_sqlite_or_public_status(self):
        self.approve();self.api.fail='chunk';self.service.run_once()
        disk=b''.join(p.read_bytes() for p in (self.root/'publisher').glob('*') if p.is_file())
        for value in (b'synthetic-session',b'synthetic-access'):
            self.assertNotIn(value,disk);self.assertNotIn(value.decode(),json.dumps(self.service.status()))

    def test_httpx_timeouts_are_recoverable_on_the_same_session(self):
        import httpx
        self.approve()
        with patch.object(self.api,'transfer',side_effect=httpx.ReadTimeout('secret session query')):
            self.service.run_once()
        self.assertEqual(self.row()['state'],'paused');self.now+=timedelta(minutes=10)
        self.service.run_once();self.assertEqual(len(self.api.inserts),1);self.assertEqual(self.row()['state'],'scheduled')

    def test_duplicate_sha_across_distinct_jobs_is_transactionally_refused(self):
        self.approve('private_test');self.service.run_once()
        job2='22345678-1234-4234-8234-123456789abc';folder2=self.store.root/('second--'+job2);folder2.mkdir()
        from backend.publishing.publishing_pack import details_text
        pack=json.loads(json.dumps(self.pack));pack['job_id']=job2
        (folder2/'pack.json').write_text(json.dumps(pack));(folder2/'YOUTUBE_UPLOAD_DETAILS.txt').write_text(details_text(pack))
        (folder2/'clip-01.mp4').write_bytes((self.folder/'clip-01.mp4').read_bytes())
        row=self.service.prepare(job2,0);row=self.service.edit(row['id'],row['version'],{'made_for_kids':False,'synthetic_media':False,'paid_promotion':False,'rights_confirmed':True,'preview_reviewed':True,'historical_upload_reviewed':True})
        p=self.service.preview([row['id']],mode='private_test')
        with self.assertRaises(PublisherError):self.service.approve(p['preview_id'],'UPLOAD TO '+CHANNEL)
        self.assertEqual(len(self.api.inserts),1)

    def test_processing_pending_is_not_claimed_complete_and_later_checks_are_read_only(self):
        self.approve('private_test');original=self.api.video
        with patch.object(self.api,'video',side_effect=lambda vid:{**original(vid),'processingDetails':{'processingStatus':'processing'}}):self.service.run_once()
        self.assertEqual(self.row()['state'],'verifying');self.now+=timedelta(minutes=3);self.service.run_once()
        self.assertEqual(self.row()['state'],'private_test_uploaded');self.assertEqual(len(self.api.inserts),1)

    def test_verification_mismatch_never_claims_scheduled(self):
        self.approve();original=self.api.video
        def wrong(vid):
            value=original(vid);value['status']={**value['status'],'publishAt':'2026-11-28T00:00:00Z'};return value
        with patch.object(self.api,'video',side_effect=wrong):self.service.run_once()
        self.assertEqual(self.row()['state'],'needs_investigation');self.assertEqual(self.row()['video_id'],VIDEO)
        self.service.run_once();self.assertEqual(len(self.api.inserts),1)

    def test_uploaded_metadata_mismatch_is_not_a_verified_success(self):
        self.approve('private_test');original=self.api.video
        def wrong(vid):
            value=original(vid);value['snippet']={**value['snippet'],'title':'Different title'};return value
        with patch.object(self.api,'video',side_effect=wrong):self.service.run_once()
        self.assertEqual(self.row()['state'],'needs_investigation')

    def test_budget_survives_restart_and_backwards_clock_fails_closed(self):
        self.service.reserve(True);self.service.close();self.service=self.make()
        self.assertEqual(self.service.status()['budgets'][0]['inserts'],1)
        self.now-=timedelta(days=2)
        with self.assertRaises(PublisherError):self.service.reserve(False)

    def test_scoped_cli_worker_cannot_upload_an_unselected_draft(self):
        self.approve('private_test');self.assertFalse(self.service.run_once(keys=['unrelated']))
        self.assertEqual(self.api.inserts,[])

class ScheduleTests(unittest.TestCase):
    def test_weekend_ist_default_and_four_hour_pair(self):
        dates=propose(3,NOW,[],posts_per_day=1,lead_minutes=120)
        self.assertEqual(display_times(dates[0])['ist'],'2026-11-20 05:30 IST')
        self.assertEqual([display_times(t)['ist'][-9:] for t in dates],['05:30 IST']*3)
        pair=propose(2,NOW,[],posts_per_day=2,lead_minutes=120)
        self.assertEqual((pair[1]-pair[0]).total_seconds(),14400)
    def test_dst_offset_not_fixed_us_clock(self):
        summer=display_times('2026-07-03T00:00:00Z');winter=display_times('2026-11-20T00:00:00Z')
        self.assertIn('20:00 EDT',summer['eastern']);self.assertIn('19:00 EST',winter['eastern'])
        self.assertIn('17:00 PDT',summer['pacific']);self.assertIn('16:00 PST',winter['pacific'])
    def test_collisions_across_midnight_and_naive_dates_rejected(self):
        with self.assertRaises(ValueError):validate_schedule('2026-11-20T00:00:00',NOW,[],1,120)
        with self.assertRaises(ValueError):validate_schedule('2026-11-20T00:00:00Z',NOW,['2026-11-19T22:00:00Z'],2,120)
    def test_session_allowlist(self):
        for url in ('https://evil.invalid/upload','http://www.googleapis.com/upload/youtube/v3/videos?upload_id=x',
                    'https://www.googleapis.com@evil.invalid/upload/youtube/v3/videos?upload_id=x',
                    'https://www.googleapis.com:444/upload/youtube/v3/videos?upload_id=x'):
            with self.assertRaises(ValueError):check_session(url)

if __name__ == '__main__':unittest.main()
