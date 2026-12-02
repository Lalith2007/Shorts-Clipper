"""Default-off channel-wide backlog. Source consent is not fabricated human clip review."""
from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
import uuid
from backend.publishing.youtube_publisher import PublisherError, digest, encoded, worker_lock
from backend.publishing.youtube_publisher_packs import safe_read
from backend.publishing.youtube_publisher_schedule import instant, utc_text, IST, validate_schedule
from backend.publishing.youtube_growth import video_id
from backend.publishing.channel_manager_schedule import plan_slots, rank_queue, evaluate_timing
from backend.publishing.channel_manager_qc import content_qc, technical_qc

DEFAULT={'enabled':False,'version':0,'channel_id':None,'posts_per_day':1,'horizon_days':3,
         'lead_minutes':120,'experiment':False,'offset':0,'visibility':'scheduled_public','analytics':False,'cleanup':False,'cleanup_delay_minutes':15}


class ChannelManager:
    def __init__(self,publisher,*,qc=content_qc,growth=None):
        self.p=publisher;self.qc=qc;self.growth=growth
        with self.p.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS auto_jobs(job TEXT PRIMARY KEY, channel TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL, state TEXT NOT NULL, blocker TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS auto_queue(id TEXT PRIMARY KEY, job TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS auto_events(id INTEGER PRIMARY KEY, created REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS auto_metrics(video TEXT NOT NULL, window TEXT NOT NULL, fetched REAL NOT NULL, data TEXT NOT NULL, PRIMARY KEY(video,window,fetched));
            CREATE INDEX IF NOT EXISTS auto_metrics_latest ON auto_metrics(video,fetched DESC);
            CREATE INDEX IF NOT EXISTS auto_jobs_state ON auto_jobs(state);
            ''')

    def setting(self,key,default=None,db=None):
        if db is None:
            with self.p.db() as conn:return self.setting(key,default,conn)
        row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        return json.loads(row['value']) if row else default

    def put(self,db,key,value):
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,encoded(value)))

    def policy(self,db=None):
        value=self.setting('auto_policy',dict(DEFAULT),db)
        value.update(offset=0,experiment=False)
        if not value.get('cleanup_explicit_v1'):value['cleanup']=False
        return value

    def maintain_api_data(self,revalidate=False):
        from backend.publishing.youtube_data_policy import maintain_manager
        maintain_manager(self,revalidate)

    def revoke_publisher_data(self):
        from backend.publishing.youtube_data_policy import maintain_manager
        with self.p.db() as db:
            value=self.policy(db);value['enabled']=False;self.put(db,'auto_policy',value)
            self.put(db,'auto_publisher_revoked_at',self.p.now().timestamp())
            db.execute("DELETE FROM settings WHERE key LIKE 'auto_video_access:%' AND json_extract(value,'$.purpose')='publisher'")
            db.execute('DELETE FROM previews')
        maintain_manager(self,revoke_publisher=True)

    def erase_analytics(self):
        from backend.publishing.youtube_data_policy import erase_manager_analytics
        erase_manager_analytics(self)

    def event(self,db,kind,data):
        db.execute('INSERT INTO auto_events(created,kind,data) VALUES(?,?,?)',(self.p.now().timestamp(),kind,encoded(data)))
        # Local audit/consent history is permanent; low-disk protection belongs to publisher writes.

    def configure(self,value):
        required={'channel_id','posts_per_day','horizon_days','lead_minutes','experiment','consent','visibility','confirmation'}
        if not required<=set(value) or set(value)-required-{'analytics','cleanup','cleanup_delay_minutes'}:raise PublisherError('Incomplete standing-policy setup.')
        if value['channel_id']!=self.p.channel() or value['consent'] is not True or value['confirmation']!='AUTO-PUBLISH FUTURE AUTHORIZED JOBS TO '+self.p.channel():raise PublisherError('Explicit standing authorization to the exact connected channel is required.')
        if value['experiment']:
            from backend.publishing.youtube_data_policy import DERIVED_NOTICE
            raise PublisherError(DERIVED_NOTICE)
        if value['visibility']!='scheduled_public':raise PublisherError('This standing policy supports private upload followed by scheduled public release only. Use manual mode for private tests.')
        from backend.publishing.youtube_publisher_schedule import policy
        policy(value['posts_per_day'],value['lead_minutes'])
        if type(value['horizon_days']) is not int or not 2<=value['horizon_days']<=3 or type(value['experiment']) is not bool or type(value.get('analytics',False)) is not bool:raise PublisherError('Choose a 2–3 day horizon and explicit experiment/analytics choices.')
        if type(value.get('cleanup',False)) is not bool or type(value.get('cleanup_delay_minutes',15)) is not int or not 5<=value.get('cleanup_delay_minutes',15)<=1440:raise PublisherError('Cleanup delay must be 5–1440 minutes, with explicit cleanup choice.')
        with self.p.connection.lock,self.p.db(True) as db:
            old=self.policy(db);new={**DEFAULT,**{k:value[k] for k in required-{'consent','confirmation'}},'analytics':value.get('analytics',False),'cleanup':value.get('cleanup',False),'cleanup_delay_minutes':value.get('cleanup_delay_minutes',15),'cleanup_explicit_v1':True,'enabled':True,'version':old['version']+1,'enabled_at':self.p.now().timestamp()}
            self.put(db,'auto_policy',new);self.event(db,'policy_enabled',new)
            # Replacing consent releases only local, never-attempted plans. Accepted uploads remain immutable.
            for record in db.execute('SELECT data FROM drafts').fetchall():
                row=json.loads(record['data']);origin=(row.get('approval') or {}).get('automation')
                if origin and not row.get('intent_at') and origin['policy_version']!=new['version']:
                    row.update(state='blocked',approval=None,version=row['version']+1,notice='Standing policy changed. Previous source consent is not renewed; manual review or a newly authorized source is required.')
                    db.execute('DELETE FROM reservations WHERE draft=?',(row['id'],));self.p.save(db,row)
                    queued=db.execute('SELECT data FROM auto_queue WHERE id=?',(row['id'],)).fetchone()
                    if queued:
                        item=json.loads(queued['data']);item.update(state='blocked',blocker=row['notice'])
                        db.execute('UPDATE auto_queue SET data=? WHERE id=?',(encoded(item),row['id']))
        self.p.wake.set();return self.status()

    def pause(self):
        # Do not wait behind a long network request; every subsequent write checks this durable flag.
        with self.p.db(True) as db:
            policy=self.policy(db);policy['enabled']=False;self.put(db,'auto_policy',policy)
            self.event(db,'paused',{'note':'In-flight requests may finish. Accepted YouTube schedules remain; use Studio to cancel them.'})
        return self.status()

    def resume(self,version,confirmation):
        with self.p.db(True) as db:
            policy=self.policy(db)
            if version!=policy['version'] or policy['channel_id']!=self.p.channel() or confirmation!='RESUME '+policy['channel_id']:raise PublisherError('Confirm the unchanged policy and connected channel before resuming.')
            policy['enabled']=True;self.put(db,'auto_policy',policy);self.put(db,'auto_next_tick',0)
            self.event(db,'resumed',{'version':version,'channel_id':policy['channel_id']})
        self.p.wake.set();return self.status()

    def authorized_job(self,job):
        with self.p.db() as db:return bool(db.execute('SELECT job FROM auto_jobs WHERE job=?',(job,)).fetchone())

    def lease(self,job):
        if str(uuid.UUID(job))!=job:raise PublisherError('Invalid job identity.')
        with self.p.db(True) as db:
            known=db.execute('SELECT job FROM auto_jobs WHERE job=?',(job,)).fetchone()
            if known:self.put(db,'auto_lease:'+job,(self.p.now()+timedelta(minutes=5)).timestamp())
        return {'leased':bool(known)}

    def history_row(self,db,key):
        record=db.execute('SELECT data FROM upload_history WHERE id=?',(key,)).fetchone()
        if record is None:raise PublisherError('Upload history not found.')
        return json.loads(record['data'])

    @staticmethod
    def record_status(row,queued,publication,now):
        receipt=row.get('upload_receipt') or {}
        verified=bool(row.get('verified_at') and ((row.get('video_id') and receipt.get('video_id')==row['video_id'] and receipt.get('channel_id')==row['channel_id']) or row.get('local_upload_verified')))
        state=row['state']
        if state=='needs_investigation':return 'uncertain',verified
        if state in ('failed','blocked','paused') or row.get('removed_at'):return state,verified
        if state=='scheduled':
            if not verified:return 'uncertain',False
            if publication.get('status')=='public' and publication.get('published_at'):return 'published',True
            if publication.get('status') in ('private','unlisted','unavailable'):return publication['status'],True
            if row.get('publish_at') and instant(row['publish_at'])<=now:return 'publication_pending',True
        if state in ('draft','ready') and queued.get('state') in ('queued','blocked'):state=queued['state']
        return state,verified

    def keep_local(self,key,keep):
        if type(keep) is not bool:raise PublisherError('Keep Local needs an explicit choice.')
        with self.p.db(True) as db:
            row=self.history_row(db,key)
            if row['channel_id']!=self.p.channel():raise PublisherError('Wrong channel.')
            self.put(db,'auto_keep:'+key,keep);self.event(db,'keep_local',{'id':key,'keep':keep})
        return self.ledger()

    def register_job(self,job,url,consent):
        if str(uuid.UUID(job))!=job:raise PublisherError('Invalid job identity.')
        source_id=video_id(url)
        try:self.p.store._folder(job)
        except FileNotFoundError:pass
        else:raise PublisherError('Existing saved jobs cannot enter standing automation retroactively.')
        required={'rights','repurpose','historical_uploads_checked','made_for_kids','synthetic_media','paid_promotion','content_basis','topic','source_context','no_unresolved_concerns','authorize_uploads','policy_version'}
        if not isinstance(consent,dict) or not required<=set(consent) or set(consent)-required-{'fresh_until','freshness_reason'}:raise PublisherError('Complete source-specific authorization and disclosures.')
        if any(consent[k] is not True for k in ('rights','repurpose','historical_uploads_checked','no_unresolved_concerns','authorize_uploads')):raise PublisherError('Source rights, repurposing, historical-upload and unresolved-concern checks are required.')
        if any(type(consent[k]) is not bool for k in ('made_for_kids','synthetic_media','paid_promotion')):raise PublisherError('Choose truthful audience and disclosures for this source.')
        if consent['content_basis'] not in ('original','licensed_transformative'):raise PublisherError('Only original or licensed transformative content is eligible; authorization alone does not guarantee monetization.')
        for k,limit in (('topic',80),('source_context',1000)):
            if not isinstance(consent[k],str) or not 3<=len(consent[k].strip())<=limit:raise PublisherError('Describe the actual source and topic.')
        if consent.get('fresh_until'):
            date=instant(consent['fresh_until'])
            if not self.p.now()<date<=self.p.now()+timedelta(days=14) or not isinstance(consent.get('freshness_reason'),str) or not 10<=len(consent['freshness_reason'])<=300:raise PublisherError('Time-sensitive priority needs an explicit near-term expiry and source-grounded reason.')
        with self.p.db(True) as db:
            policy=self.policy(db)
            if not policy['enabled'] or policy['channel_id']!=self.p.channel() or consent['policy_version']!=policy['version']:raise PublisherError('Standing policy is off, changed or belongs to another channel. Review it before submitting this source.')
            if db.execute("SELECT count(*) FROM auto_jobs WHERE state IN ('generating','awaiting_pack')").fetchone()[0]>=500:raise PublisherError('500 unfinished jobs are awaiting processing. Finish or review them; history is preserved.')
            data={'source_id':source_id,'url':url,'consent':consent,'created':self.p.now().timestamp(),'policy':policy}
            db.execute('INSERT INTO auto_jobs VALUES(?,?,?,?,?,?)',(job,policy['channel_id'],policy['version'],encoded(data),'generating',''))
            self.event(db,'source_authorized',{'job':job,**data})
        return {'job_id':job,'policy_version':policy['version']}

    def complete_job(self,job):
        from backend.publishing.publishing_pack import atomic_json
        with self.p.db() as db:record=db.execute('SELECT * FROM auto_jobs WHERE job=?',(job,)).fetchone()
        if not record:raise PublisherError('Job has no source-specific standing authorization.')
        folder=self.p.store._folder(job)
        atomic_json(folder/'.auto-managed.json',{'owner':'OpenShorts.ChannelManager.v1','job_id':job,'channel_id':record['channel']})
        with self.p.db(True) as db:
            db.execute("UPDATE auto_jobs SET state='awaiting_pack' WHERE job=? AND state='generating'",(job,))
        self.p.wake.set()

    def finish_unsuccessful_job(self, job, state, *, download_failed=False):
        if state not in ('failed', 'cancelled'):
            raise ValueError('Expected a terminal generation failure or cancellation.')
        if state == 'cancelled':
            reason = 'Generation cancelled. No clips prepared for publishing.'
        elif download_failed:
            reason = 'Download failed. Check the generation log for source access or transfer errors. No clips prepared for publishing.'
        else:
            reason = 'Generation did not finish. Any saved clips are retained for manual review; no automatic handoff ran.'
        with self.p.db(True) as db:
            updated = db.execute("UPDATE auto_jobs SET state=?,blocker=? WHERE job=? AND state='generating'", (state, reason, job))
            if updated.rowcount:
                self.event(db,'source_generation_'+state,{'job':job,'reason':reason})

    def permits(self,row,db=None):
        policy=self.policy(db);origin=(row.get('approval') or {}).get('automation')
        if not origin:
            # A consolidated scheduled batch may be approved once for weeks ahead; send only inside the horizon.
            approval=row.get('approval') or {}
            return not (approval.get('batch_declaration') and row.get('publish_at') and not row.get('intent_at')
                        and instant(row['publish_at'])>self.p.now()+timedelta(days=3))
        approval=row['approval'];slot=row.get('publish_at')
        return bool(policy['enabled'] and policy['version']==origin['policy_version'] and policy['channel_id']==row['channel_id']
                    and approval.get('batch_id') and origin.get('request_hash')==digest(approval['request'])
                    and approval.get('sha256')==row['sha256'] and approval.get('source_fingerprint')==row['source_fingerprint']
                    and slot and approval['request']['status'].get('publishAt')==slot and approval['request']['status']['privacyStatus']=='private'
                    and (row.get('intent_at') or instant(slot)<=self.p.now()+timedelta(days=policy['horizon_days'])))

    def clear_clip(self,key,fingerprint,checks):
        required={'footage_metadata_accurate','captions_readable','audio_correct','no_copyright_or_reuse_concerns'}
        if set(checks)!=required or any(v is not True for v in checks.values()):raise PublisherError('All exact-file review checks are required.')
        with self.p.db() as db:row=self.p.get(db,key)
        if row['intent_at'] or row['channel_id']!=self.p.channel():raise PublisherError('Cannot clear an attempted upload or another channel.')
        source=self.p.check_source(row)
        if fingerprint!=source['source_fingerprint']:raise PublisherError('File or metadata changed. Review the current version.')
        technical=technical_qc(source)
        if not technical['ok']:raise PublisherError('Technical QC still fails; no approval recorded.')
        with self.p.db(True) as db:
            self.put(db,'auto_clearance:'+key,{'fingerprint':fingerprint,'checks':checks,'created':self.p.now().timestamp()})
            self.event(db,'human_clearance',{'id':key,'fingerprint':fingerprint,'checks':checks})
            db.execute("UPDATE auto_jobs SET state='awaiting_pack',blocker='' WHERE job=?",(row['job_id'],))
        self.p.wake.set();return self.status()

    def ingest(self,record):
        job=record['job'];auth=json.loads(record['data']);policy=self.policy()
        if record['version']!=policy['version'] or record['channel']!=policy['channel_id']:return
        try:
            pack=self.p.store.load(job)
            if video_id(pack['source']['url'])!=auth['source_id']:raise PublisherError('Archived source differs from authorized URL.')
            warnings=pack.get('warnings',[])
            if not pack['clips'] or any(not re.fullmatch(r'Clip \d+: [^\n]*not archived\.',w) for w in warnings):raise PublisherError('Archive is empty or has unresolved pack-wide warnings; completed job integrity needs review.')
            issues=list(warnings)
            # Atomic list validation before any draft preparation. No directory-wide discovery.
            if len(pack['clips'])>200 or len({c['index'] for c in pack['clips']})!=len(pack['clips']):raise PublisherError('Invalid clip list.')
            def ingest_clip(c):
                with self.p.db() as db:
                    existing=db.execute('SELECT data FROM drafts WHERE channel=? AND identity=?',(record['channel'],f"{job}:{c['index']}")).fetchone()
                if existing:
                    prior=json.loads(existing['data'])
                    with self.p.db() as db:queued=db.execute('SELECT id FROM auto_queue WHERE id=?',(prior['id'],)).fetchone()
                    if queued:
                        with self.p.db() as db:old_item=json.loads(db.execute('SELECT data FROM auto_queue WHERE id=?',(prior['id'],)).fetchone()['data'])
                        if old_item['state']!='blocked' or not self.setting('auto_clearance:'+prior['id']):return
                    if prior['intent_at'] or prior['approval']:raise PublisherError('An existing manual/uncertain attempt needs review; it cannot be adopted.')
                source=self.p.source(job,c['index'])
                if source['conflict']:raise PublisherError('Structured metadata and upload text conflict. Preserve edits and resolve manually.')
                row=self.p.prepare(job,c['index'])
                # Machine-generated recommendation is not a human date override. Keep originals in the pack.
                changes={'publish_at':None} if not existing and c.get('details',{}).get('status')=='draft' else {}
                if not existing:
                    # Carry explicit declarations for this registered source, never a playback or upload approval.
                    changes.update({k:auth['consent'][k] for k in ('made_for_kids','synthetic_media','paid_promotion')})
                if changes:row=self.p.edit(row['id'],row['version'],changes)
                qc=self.qc(source)
                clearance=self.setting('auto_clearance:'+row['id'])
                if clearance and clearance['fingerprint']==source['source_fingerprint']:qc={'ok':True,'duration':c['end']-c['start'],'blockers':[],'human_clearance':clearance}
                if any(not source['manifest'].get(k) for k in ('title','description','tags','hashtags')):qc={'ok':False,'blockers':['Publishing metadata is incomplete.']}
                item={'id':row['id'],'job':job,'source_id':auth['source_id'],'source_url':auth['url'],'topic':auth['consent']['topic'],'created':auth['created'],
                      'start':c['start'],'end':c['end'],'duration':qc.get('duration'),'sha256':source['sha256'],'fingerprint':source['source_fingerprint'],
                      'title':row['title'],'source_title':pack['source'].get('title','Authorized source'),'fresh_until':auth['consent'].get('fresh_until'),'qc':qc,'policy_version':record['version'],
                      'state':'queued' if qc['ok'] else 'blocked','blocker':'; '.join(qc['blockers']), 'priority_reason':'Awaiting safe calendar capacity'}
                with self.p.db(True) as db:
                    others=[json.loads(r['data']) for r in db.execute('SELECT data FROM auto_queue')]
                    duplicate=any(o['id']!=item['id'] and (o['sha256']==item['sha256'] or (o['source_id']==item['source_id'] and max(0,min(o['end'],item['end'])-max(o['start'],item['start']))/max(1,min(o['end']-o['start'],item['end']-item['start']))>=0.5)) for o in others)
                    if duplicate:item.update(state='blocked',blocker='Byte-identical export or overlapping moment from the same source already queued.')
                    db.execute('INSERT OR REPLACE INTO auto_queue VALUES(?,?,?)',(row['id'],job,encoded(item)))
                    self.event(db,'qc',{'id':row['id'],'fingerprint':item['fingerprint'],'qc':qc,'blocker':item['blocker'],'metadata_decision':'Preserved originals; no demonstrably better verified alternative.'})
            for c in pack['clips']:
                try:ingest_clip(c)
                except (ValueError,KeyError,TypeError,OSError) as error:
                    reason=str(error) if isinstance(error,PublisherError) else 'Pack/source/media validation unavailable.'
                    issues.append(f"Clip {c['index']+1}: {reason}")
            with self.p.db(True) as db:db.execute('UPDATE auto_jobs SET state=?,blocker=? WHERE job=?',('ingested' if not issues else 'blocked','; '.join(issues),job))
        except (ValueError,KeyError,TypeError,OSError) as error:
            with self.p.db(True) as db:db.execute("UPDATE auto_jobs SET state='blocked',blocker=? WHERE job=?",(str(error) if isinstance(error,PublisherError) else 'Pack/source/media validation unavailable. No replacement generated.',job))

    def tick(self,force=False):
        with worker_lock(self.p.root/'channel-manager.lock') as acquired:
            if not acquired:return
            policy=self.policy();now=self.p.now()
            # Marker is written only by the successful full-archive handoff, never inferred from pack presence.
            with self.p.db() as db:pending=db.execute("SELECT * FROM auto_jobs WHERE state='generating' LIMIT 500").fetchall()
            for job in pending:
                try:
                    marker=json.loads(safe_read(self.p.store._folder(job['job'])/'.auto-managed.json',4096))
                    if marker=={'owner':'OpenShorts.ChannelManager.v1','job_id':job['job'],'channel_id':job['channel']}:
                        with self.p.db(True) as db:db.execute("UPDATE auto_jobs SET state='awaiting_pack' WHERE job=? AND state='generating'",(job['job'],))
                except (OSError,ValueError):pass
            self.monitor()
            if not policy['enabled'] or policy['channel_id']!=self.p.channel():return
            if not force and self.setting('auto_next_tick',0)>now.timestamp():return
            with self.p.db(True) as db:self.put(db,'auto_next_tick',(now+timedelta(minutes=5)).timestamp())
            with self.p.db() as db:jobs=db.execute("SELECT * FROM auto_jobs WHERE state='awaiting_pack' ORDER BY rowid LIMIT 5").fetchall()
            for job in jobs:self.ingest(job)
            self.schedule()
            from backend.publishing.channel_manager_storage import cleanup
            cleanup(self)

    def schedule(self):
        policy=self.policy();now=self.p.now()
        with self.p.db(True) as db:
            candidates=[];past=[]
            for record in db.execute("SELECT q.data,w.id AS hidden FROM auto_queue q LEFT JOIN website_hidden_records w ON w.kind='upload' AND w.id=q.id").fetchall():
                q=json.loads(record['data']);working=db.execute('SELECT data FROM drafts WHERE id=?',(q['id'],)).fetchone()
                if not working:continue  # Lost working state is history, never a fresh upload candidate.
                r=json.loads(working['data'])
                # Never roll an approved timestamp forward. An expired plan needs fresh owner consent.
                if not record['hidden'] and q['state']=='queued' and r['state'] in ('draft','ready') and not r['intent_at'] and not r['approval'] and q['policy_version']==policy['version']:candidates.append(q)
                elif r.get('publish_at'):past.append({**q,'publish_at':r['publish_at']})
        if not candidates:return
        inventory=self.p.inventory()
        with self.p.db() as db:reserved=[t for _,t in self.p.reservations(db,policy['channel_id'])]+self.p.external_slots(db,inventory,policy['channel_id'])
        slots=plan_slots(len(candidates),now,reserved,policy['posts_per_day'],policy['lead_minutes'],0,False)
        previous=max(past,key=lambda r:instant(r['publish_at']),default={});ranked=[]
        for slot in slots:
            ordered=rank_queue(candidates,now,previous.get('source_id'),previous.get('topic')); item=ordered[0];candidates=[r for r in candidates if r['id']!=item['id']];ranked.append((slot,item));previous=item
        for position,(slot,item) in enumerate(ranked,1):
            item.update(position=position,proposed_at=utc_text(slot),offset=30 if slot.astimezone(IST).hour==6 else 0)
            if item.get('fresh_until') and instant(item['fresh_until'])<=slot:
                item.update(state='blocked',blocker='Time-sensitive source would be stale at publication; renewed content review required.')
                with self.p.db(True) as db:db.execute('UPDATE auto_queue SET data=? WHERE id=?',(encoded(item),item['id']))
                continue
            with self.p.db(True) as db:db.execute('UPDATE auto_queue SET data=? WHERE id=?',(encoded(item),item['id']))

    def batch_context(self,db,row,mode,posts_per_day,lead_minutes):
        """Bind a managed proposal to its source consent and policy, not just its queue position."""
        job=db.execute('SELECT * FROM auto_jobs WHERE job=?',(row['job_id'],)).fetchone()
        if not job:return None
        q=db.execute('SELECT data FROM auto_queue WHERE id=?',(row['id'],)).fetchone()
        item=json.loads(q['data']) if q else {};p=self.policy(db)
        if (mode!='schedule' or not p['enabled'] or job['version']!=p['version'] or job['channel']!=row['channel_id']
                or p['channel_id']!=row['channel_id'] or posts_per_day!=p['posts_per_day'] or lead_minutes!=p['lead_minutes']
                or item.get('policy_version')!=p['version'] or item.get('state') not in ('queued','approved') or not item.get('qc',{}).get('ok')
                or item.get('fingerprint')!=row['source_fingerprint'] or item.get('sha256')!=row['sha256'] or not item.get('proposed_at')):
            raise PublisherError('Standing source, QC, calendar or policy unavailable or changed. Review the queue before authorizing this batch.')
        slot=utc_text(row['publish_at'] or item['proposed_at'])
        if item.get('fresh_until') and instant(slot)>=instant(item['fresh_until']):raise PublisherError('Source expires before publication.')
        return {'policy_version':p['version'],'job':row['job_id'],'fingerprint':item['fingerprint'],'qc_digest':digest(item['qc']),'slot':slot}

    def monitor(self):
        self.maintain_api_data(revalidate=True)
        policy=self.policy();now=self.p.now()
        self.check_publications()
        if not policy.get('analytics'):return
        if not self.growth:return
        growth=self.growth() if callable(self.growth) else self.growth
        if getattr(growth,'privacy',{}).get('paused'):return
        channel=growth._channel()
        if not channel or channel['id']!=policy['channel_id']:
            with self.p.db(True) as db:
                self.put(db,'auto_topic_performance',{})
                self.put(db,'auto_analytics_notice','Matching Growth authorization unavailable. Collection stopped; dated historical snapshots retained, not presented as current reports.')
            return
        if self.setting('auto_next_analytics',0)>now.timestamp():return
        with self.p.db(True) as db:
            self.put(db,'auto_next_analytics',(now+timedelta(hours=6)).timestamp())
            rows=[]
            for record in db.execute('SELECT h.data AS history,q.data AS queued FROM upload_history h LEFT JOIN auto_queue q ON q.id=h.id'):
                r=json.loads(record['history']);q=json.loads(record['queued']) if record['queued'] else {}
                if q and r.get('video_id') and r['channel_id']==policy['channel_id'] and self.record_status(r,q,{},now)[1] and r['state']=='scheduled' and r.get('publish_at') and instant(r['publish_at'])<now:
                    last=db.execute('SELECT max(fetched) FROM auto_metrics WHERE video=?',(r['video_id'],)).fetchone()[0] or 0
                    rows.append((last,{**q,'video_id':r['video_id']}))
        from backend.publishing.channel_manager_analytics import collect
        for _,row in sorted(rows,key=lambda x:x[0])[:2]:
            epoch=getattr(growth,'privacy',{}).get('deletion_epoch',0)
            try:snapshots=collect(growth,policy['channel_id'],row,now)
            except ValueError:
                with self.p.db(True) as db:self.put(db,'auto_analytics_notice','Analytics unavailable/delayed or quota limited. Historical snapshots retained with their original dates; no current estimates invented.')
                continue
            with self.p.db(True) as db:
                if (epoch!=getattr(growth,'privacy',{}).get('deletion_epoch',0) or not growth._channel()
                        or growth._channel()['id']!=policy['channel_id']):continue
                if any(s.get('status')=='reported' for s in snapshots):
                    proof={'checked_at':now.timestamp(),'channel_id':policy['channel_id'],'purpose':'growth',
                           'published_at':next((s.get('published_at') for s in snapshots if s.get('published_at')),None)}
                    self.put(db,'auto_access:'+row['video_id'],proof)
                    self.put(db,'auto_video_access:'+row['video_id'],proof)
                for snapshot in snapshots:
                    db.execute('INSERT OR REPLACE INTO auto_metrics VALUES(?,?,?,?)',(row['video_id'],snapshot.get('window_name','status'),now.timestamp(),encoded(snapshot)))
                self.put(db,'auto_analytics_notice','Read-only dated snapshots updated; missing metrics remain unavailable.')
        # No API-based optimization without acceptance of YouTube's III.L amendment.
        # Local calendar/source diversity remains independent of API performance data.

    def check_publications(self):
        now=self.p.now();connection=self.p.connection;auth=connection.status()
        channel=(auth.get('channel') or {}).get('id');generation=getattr(connection,'generation',None)
        if auth.get('state')!='connected' or not channel:return
        with self.p.db(True) as db:
            if self.setting('auto_next_publication_check',0,db)>now.timestamp():return
            rows=[]
            for r in db.execute("SELECT data FROM upload_history WHERE json_extract(data,'$.state') IN ('scheduled','needs_investigation') AND json_extract(data,'$.channel_id')=?",(channel,)):
                row=json.loads(r['data']);slot=row.get('publish_at')
                if not row.get('video_id') or not slot or instant(slot)>now:continue
                approval=row.get('approval') or {};status=approval.get('request',{}).get('status',{})
                verified=self.record_status(row,{}, {},now)[1]
                scheduled_attempt=(row['state']=='needs_investigation' and row.get('intent_at') and approval.get('batch_id')
                                   and approval.get('channel_id')==channel and approval.get('mode')=='schedule'
                                   and status.get('privacyStatus')=='private' and status.get('publishAt')==slot)
                if not (verified or scheduled_attempt):continue
                receipt=self.setting('auto_publication:'+row['id'],{},db)
                rows.append((receipt.get('checked_at',0),row,verified))
            if not rows:return
            self.put(db,'auto_next_publication_check',(now+timedelta(hours=6)).timestamp())
        for _,row,verified in sorted(rows,key=lambda pair:pair[0])[:10]:
            try:
                video=self.p.api.video(row['video_id']);snippet=video.get('snippet',{});status=video.get('status',{})
                previous=self.setting('auto_publication:'+row['id'],{})
                from backend.publishing.youtube_data_policy import fresh
                receipt={'checked_at':now.timestamp(),'status':'unavailable'}
                published_checked=previous.get('published_at_checked_at',previous.get('checked_at'))
                if previous.get('published_at') and fresh(published_checked,now.timestamp()):
                    receipt.update(published_at=previous['published_at'],published_at_checked_at=published_checked)
                if video.get('id')==row['video_id'] and snippet.get('channelId')==row['channel_id']:
                    receipt['status']=status.get('privacyStatus','unavailable')
                    if receipt['status']=='public' and snippet.get('publishedAt'):
                        receipt.update(published_at=utc_text(snippet['publishedAt']),published_at_checked_at=now.timestamp())
                # Public visibility is evidence about this same ID, not an upload receipt or a cleanup authorization.
                with connection.lock,self.p.db(True) as db:
                    current=connection.status()
                    if (current.get('state')!='connected' or (current.get('channel') or {}).get('id')!=channel
                            or getattr(connection,'generation',None)!=generation or self.history_row(db,row['id']).get('video_id')!=row['video_id']):continue
                    self.put(db,'auto_publication:'+row['id'],receipt)
                    if receipt['status']=='public' and receipt.get('published_at') and not previous.get('published_at'):
                        self.event(db,'publication_verified' if verified else 'public_visibility_observed',{'id':row['id'],'video_id':row['video_id'],**receipt})
            except (ValueError,OSError):continue

    def clear_website_history(self,confirm):
        if confirm is not True:raise PublisherError('Confirm that only the website view should be cleared.')
        with self.p.db(True) as db:
            if self.policy(db)['enabled']:raise PublisherError('Pause standing publishing before clearing the website view.')
            if (db.execute("SELECT 1 FROM drafts WHERE state IN ('approved','initiating','uploading','paused','verifying') LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM auto_jobs WHERE state IN ('generating','awaiting_pack') LIMIT 1").fetchone()):
                raise PublisherError('Wait for pending uploads or managed generation to finish. Active work cannot be hidden.')
            # Stable identities keep later readbacks for archived uploads out of the fresh view.
            uploads=db.execute("INSERT OR IGNORE INTO website_hidden_records SELECT 'upload',id FROM upload_history").rowcount
            jobs=db.execute("INSERT OR IGNORE INTO website_hidden_records SELECT 'job',job FROM auto_jobs").rowcount
            db.execute("INSERT OR IGNORE INTO website_hidden_records SELECT 'exception',key FROM settings WHERE key LIKE 'pack_exception:%'")
        return {'hidden_uploads':uploads,'hidden_jobs':jobs}

    def ledger(self,all_analytics=False,*,limit=None,offset=0,query='',status='All',order='history',include_archived=False):
        if (limit is not None and (type(limit) is not int or not 1<=limit<=100)) or type(offset) is not int or offset<0 or len(query)>200 or order not in ('history','queue'):
            raise PublisherError('Invalid ledger page. Use 1–100 records and a search up to 200 characters.')
        if status not in ('All','Queued','Scheduled','Published','Needs Attention'):raise PublisherError('Invalid ledger filter.')
        inflight={'approved','initiating','uploading','verifying'}
        attention={'failed','uncertain','blocked','paused','publication_pending','private','unlisted','unavailable'}
        summary={'queued':0,'in_flight':0,'scheduled':0,'published':0,'needs_attention':0,'awaiting_publication':0,'coverage_days':0,'remaining_by_job':{},'next_publication':None,'eligible_local':0}
        self.maintain_api_data()
        items=[];total=0;coverage=0;now=self.p.now()
        with self.p.db() as db:
            policy=self.policy(db)
            ordering="COALESCE(json_extract(h.data,'$.publish_at'),json_extract(q.data,'$.proposed_at'),'9999'),h.created DESC" if order=='queue' else 'h.created DESC,h.id'
            visible=" WHERE NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='upload' AND w.id=h.id)" if not include_archived else ''
            records=db.execute("SELECT h.data,q.data AS queued,p.value AS publication FROM upload_history h LEFT JOIN auto_queue q ON q.id=h.id LEFT JOIN settings p ON p.key='auto_publication:'||h.id"+visible+' ORDER BY '+ordering)
            for record in records:
                r=json.loads(record['data']);q=json.loads(record['queued']) if record['queued'] else {};publication=json.loads(record['publication']) if record['publication'] else {}
                approved=(r.get('approval') or {}).get('request',{});state,verified=self.record_status(r,q,publication,now)
                eligible=bool(state=='queued' and not r.get('approval') and not r.get('intent_at') and q.get('policy_version')==policy['version'] and not r.get('removed_at'))
                title=approved.get('snippet',{}).get('title',r['title']);source_title=r.get('source_title') or q.get('source_title')
                queued=state in ('queued','draft','ready');future=bool(state=='scheduled' and verified and r.get('publish_at') and instant(r['publish_at'])>now)
                summary['queued']+=int(queued);summary['in_flight']+=int(state in inflight);summary['scheduled']+=int(future)
                summary['published']+=int(state=='published');summary['needs_attention']+=int(state in attention)
                summary['eligible_local']+=int(eligible);coverage+=int(eligible or state in inflight or future)
                if queued or state in inflight or future:
                    summary['awaiting_publication']+=1
                    summary['remaining_by_job'][r['job_id']]=summary['remaining_by_job'].get(r['job_id'],0)+1
                if future and (not summary['next_publication'] or instant(r['publish_at'])<instant(summary['next_publication']['scheduled_at'])):
                    summary['next_publication']={'id':r['id'],'title':title,'scheduled_at':r['publish_at']}
                matches=(status=='All' or status=='Queued' and queued or status=='Scheduled' and future or status=='Published' and state=='published' or status=='Needs Attention' and state in attention)
                if not matches or query.casefold() not in f"{title} {source_title} {r['job_id']} {r.get('video_id') or ''}".casefold():continue
                total+=1
                if total<=offset or limit is not None and len(items)>=limit:continue
                # Expand receipt and analytics history only for the requested page, never every poll.
                items.append({'id':r['id'],'job_id':r['job_id'],'sha256':r['sha256'],'filename':r['filename'],'channel_id':r['channel_id'],
                    'source_title':source_title,'source_url':r.get('source_url') or q.get('source_url'),'title':title,
                    'description':approved.get('snippet',{}).get('description',r['description']),'hashtags':r['hashtags'],'tags':approved.get('snippet',{}).get('tags',r['tags']),
                    'approval':r.get('approval'),'upload_receipt':r.get('upload_receipt'),
                    'manual_disclosure_verification':r.get('manual_disclosure_verification'),
                    'receipts':[{'at':v['created'],**json.loads(v['data'])} for v in db.execute('SELECT created,data FROM upload_receipts WHERE draft=? ORDER BY id',(r['id'],))],
                    'analytics':[json.loads(v['data']) for v in db.execute('SELECT data FROM auto_metrics WHERE video=? ORDER BY fetched DESC'+('' if all_analytics else ' LIMIT 8'),(r.get('video_id'),))],
                    'analytics_total':db.execute('SELECT count(*) FROM auto_metrics WHERE video=?',(r.get('video_id'),)).fetchone()[0],
                    'status':state,'verified_upload':verified,'publication_check':publication,'fingerprint':r['source_fingerprint'],'clip_index':r['clip_index'],
                    'blocker':q.get('blocker'),'eligible':eligible,'video_id':r.get('video_id'),
                    'video_url':'https://www.youtube.com/watch?v='+r['video_id'] if r.get('video_id') else None,
                    'uploaded_at':utc_text(datetime.fromtimestamp(r['verified_at'],timezone.utc)) if r.get('verified_at') else None,'scheduled_at':r.get('publish_at'),'published_at':publication.get('published_at'),
                    'notice':r.get('notice'),'priority_reason':q.get('priority_reason'),'position':q.get('position'),'proposed_at':q.get('proposed_at'),
                    'keep_local':self.setting('auto_keep:'+r['id'],False,db),'cleanup':self.setting('auto_cleanup:'+r['id'],{'state':'retained','reclaimed_bytes':0},db)})
                if os.getenv('OPENSHORTS_EDITORIAL_METRICS') == '1':
                    from backend.publishing.editorial_metrics import linked_features
                    features = linked_features(r, state == 'published' and verified)
                    if features:
                        items[-1]['editorial_features'] = features
        summary['coverage_days']=math.ceil(coverage/policy['posts_per_day'])
        return {'items':items,'total':total,'offset':offset,'limit':limit,'summary':summary}

    def thumbnail(self,key):
        import base64,subprocess
        cached=self.setting('auto_thumbnail:'+key)
        if cached:return base64.b64decode(cached,validate=True)
        with self.p.db() as db:row=self.p.get(db,key)
        source=self.p.check_source(row)
        result=subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-ss','1','-i',str(source['path']),'-frames:v','1',
            '-vf','scale=120:214:force_original_aspect_ratio=decrease,pad=120:214:(ow-iw)/2:(oh-ih)/2','-f','image2pipe','-vcodec','mjpeg','-threads','1','pipe:1'],
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,check=True)
        if not result.stdout.startswith(b'\xff\xd8') or len(result.stdout)>65536:raise PublisherError('Thumbnail unavailable.')
        with self.p.db(True) as db:self.put(db,'auto_thumbnail:'+key,base64.b64encode(result.stdout).decode('ascii'))
        return result.stdout

    def export_csv(self):
        import csv,io
        fields=['id','job_id','sha256','source_title','source_url','title','description','hashtags','tags','status','video_id','video_url','uploaded_at','scheduled_at','published_at','keep_local','cleanup','notice','approval','upload_receipt','receipts','analytics']
        if os.getenv('OPENSHORTS_EDITORIAL_METRICS') == '1':fields.append('editorial_features')
        stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore');writer.writeheader()
        for row in self.ledger(all_analytics=True,include_archived=True)['items']:
            clean={}
            for k in fields:
                value=row.get(k);text=encoded(value) if isinstance(value,(dict,list)) else '' if value is None else str(value)
                if text.lstrip().startswith(('=','+','-','@')) or text.startswith(('\t','\r','\n')):text="'"+text
                clean[k]=text
            writer.writerow(clean)
        return '\ufeff'+stream.getvalue()

    def status(self):
        self.maintain_api_data()
        with self.p.db() as db:
            policy=self.policy(db);queue=[]
            for record in db.execute("SELECT q.data FROM auto_queue q WHERE NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='upload' AND w.id=q.id) LIMIT 500"):
                q=json.loads(record['data']);r=db.execute('SELECT state,data FROM drafts WHERE id=?',(q['id'],)).fetchone()
                draft=json.loads(r['data']) if r else self.history_row(db,q['id'])
                state,verified=self.record_status(draft,q,self.setting('auto_publication:'+q['id'],{},db),self.p.now())
                q.update(state=state,verified_upload=verified,video_id=draft.get('video_id'),notice=draft.get('notice'),publish_at=draft.get('publish_at'))
                queue.append(q)
            jobs=[{'job_id':r['job'],'state':r['state'],'blocker':r['blocker']} for r in db.execute("SELECT j.* FROM auto_jobs j WHERE NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='job' AND w.id=j.job) ORDER BY j.rowid DESC LIMIT 500")]
            events=[{'at':r['created'],'kind':r['kind'],'details':json.loads(r['data'])} for r in db.execute('SELECT * FROM auto_events ORDER BY id DESC LIMIT 30')]
            metrics=[json.loads(r['data']) for r in db.execute("SELECT m.data FROM auto_metrics m WHERE NOT EXISTS (SELECT 1 FROM website_hidden_records w JOIN upload_history h ON h.id=w.id WHERE w.kind='upload' AND json_extract(h.data,'$.video_id')=m.video) ORDER BY m.fetched DESC LIMIT 100")]
            has_video=db.execute("SELECT 1 FROM upload_history WHERE json_extract(data,'$.video_id') IS NOT NULL AND json_extract(data,'$.verified_at') IS NOT NULL LIMIT 1").fetchone() is not None
            analytics_notice=self.setting('auto_analytics_notice','',db)
        growth=self.growth() if callable(self.growth) else self.growth
        if not policy.get('analytics'):
            analytics_state='disabled';analytics_notice='Analytics collection is OFF; Growth scopes stay read-only.'
        elif not growth or (growth._channel() or {}).get('id')!=policy.get('channel_id'):
            analytics_state='waiting_for_connection';analytics_notice='Analytics enabled; connect the matching separate read-only YouTube Growth channel.'
        elif getattr(growth,'privacy',{}).get('paused'):
            analytics_state='paused_by_deletion';analytics_notice='Analytics enabled, but recollection is paused after data deletion. Resume with an explicit read-only Growth refresh.'
        elif not has_video:
            analytics_state='waiting_for_video';analytics_notice='Analytics enabled; waiting for a verified uploaded video in this ledger. Growth scopes stay read-only.'
        else:
            analytics_state='available' if metrics else 'waiting_for_reports'
            if not analytics_notice or analytics_notice.startswith('Analytics off'):
                analytics_notice='Analytics enabled; waiting for permitted YouTube reports. Missing metrics are not zero.'
        return {'policy':policy,'queue':sorted(queue,key=lambda r:(r.get('proposed_at') or '9999',r['created'])),'jobs':jobs,'events':events,'metrics':metrics,
                'backlog':sum(r['state']=='queued' for r in queue),'blockers':sum(r['state']=='blocked' for r in queue),
                'weekly_summary':self.setting('auto_weekly_summary',{}),'analytics_enabled':bool(policy.get('analytics')),'analytics_state':analytics_state,'analytics_notice':analytics_notice,
                'notice':'Pause stops new automatic writes, not videos already scheduled on YouTube. Mac must run for replenishment/analytics. Revenue and monetization eligibility are not inferred.'}
