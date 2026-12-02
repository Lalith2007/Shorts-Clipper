"""Approval-only official YouTube publishing with a durable no-blind-reinsert ledger."""
from __future__ import annotations
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import threading
import uuid
import httpx

from backend.publishing.youtube_growth_auth import YouTubeConnection, NativeVault, private_root, GrowthAuthError
from backend.publishing.youtube_publisher_packs import read_clip, catalog, signature
from backend.publishing.youtube_publisher_schedule import instant, utc_text, display_times, propose, validate_schedule, policy, existing_recommendation
from backend.publishing.youtube_publisher_transport import PublisherAPI, PublisherHTTPError, check_session, CHUNK_SIZE
from backend.editing.media_timing import publishable_video, MediaTimingError


class PublisherError(ValueError): pass


def encoded(value): return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':'))
def digest(value): return hashlib.sha256(encoded(value).encode()).hexdigest()


class SessionVault:
    """Resumable URLs are bearer capabilities, not plaintext ledger fields."""
    def vault(self,key):
        vault=NativeVault();vault.service='OpenShorts.YouTubePublisher.Sessions';vault.account=key
        return vault
    def get(self,key,default=None): return self.vault(key).load() or default
    def __setitem__(self,key,value): self.vault(key).save(value)
    def pop(self,key,default=None): self.vault(key).delete()


@contextlib.contextmanager
def worker_lock(path):
    if path.is_symlink():raise PublisherError('Unsafe publisher worker lock.')
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    stream=os.fdopen(fd,'r+b')
    locked=False
    try:
        if os.name=='nt':
            import msvcrt
            if os.fstat(fd).st_size==0:stream.write(b'0');stream.flush()
            stream.seek(0)
            try:msvcrt.locking(fd,msvcrt.LK_NBLCK,1);locked=True
            except OSError:pass
        else:
            import fcntl
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);locked=True
            except BlockingIOError:pass
        yield locked
    finally:
        if locked:
            if os.name=='nt':
                stream.seek(0);msvcrt.locking(fd,msvcrt.LK_UNLCK,1)
            else:fcntl.flock(fd,fcntl.LOCK_UN)
        stream.close()


class YouTubePublisher:
    def __init__(self,root,store,*,connection=None,api=None,research=None,clock=None,probe=publishable_video,sessions=None):
        self.root=private_root(root);os.chmod(self.root,0o700);self.path=self.root/'publisher.sqlite3'
        self.store=store;self.clock=clock or (lambda:datetime.now(timezone.utc));self.probe=probe
        self.connection=connection or YouTubeConnection(self.root/'auth',purpose='publisher')
        self.sessions=sessions if sessions is not None else SessionVault()
        self.lock=threading.RLock();self.stop=threading.Event();self.wake=threading.Event();self.thread=None;self.worker_notice=''
        if research is None:
            from backend.publishing.hashtag_research import HashtagResearch
            research=HashtagResearch(store.root/'.hashtag-research')
        self.research=research
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS drafts(id TEXT PRIMARY KEY, channel TEXT NOT NULL, identity TEXT NOT NULL,
                    version INTEGER NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL,
                    UNIQUE(channel,identity));
                CREATE TABLE IF NOT EXISTS reservations(draft TEXT PRIMARY KEY, channel TEXT NOT NULL, identity TEXT NOT NULL,
                    sha256 TEXT NOT NULL, publish_at TEXT, UNIQUE(channel,identity), UNIQUE(channel,sha256));
                CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY, channel TEXT NOT NULL, expires REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS budgets(day TEXT PRIMARY KEY, requests INTEGER NOT NULL, inserts INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS upload_history(id TEXT PRIMARY KEY, created REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS upload_receipts(id INTEGER PRIMARY KEY, draft TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS website_hidden_records(kind TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(kind,id));
                INSERT OR IGNORE INTO upload_history SELECT id,created,data FROM drafts;
                CREATE INDEX IF NOT EXISTS upload_history_created ON upload_history(created DESC);
                CREATE INDEX IF NOT EXISTS upload_receipts_draft ON upload_receipts(draft,id);
            ''')
        self.connection.on_request=lambda:self.reserve(False)
        self.api=api or PublisherAPI(self.connection,self.reserve)
        from backend.publishing.channel_manager import ChannelManager
        self.manager=ChannelManager(self)
        self.connection.on_revoke=self.manager.revoke_publisher_data

    @contextlib.contextmanager
    def db(self,write=False):
        for suffix in ('','-journal','-wal','-shm'):
            p=Path(str(self.path)+suffix)
            if p.is_symlink():raise PublisherError('Publisher ledger must not use symlinks.')
        # History is permanent; its size must not permanently disable reads or future publishing.
        if write and shutil.disk_usage(self.root).free<2_000_000_000:
            raise PublisherError('Less than 2 GB disk reserve remains. Publishing writes stopped; ledger reads and history remain available. No media was deleted.')
        fd=os.open(self.path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600);os.close(fd)
        db=sqlite3.connect(self.path,timeout=30,isolation_level=None);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL');db.execute('PRAGMA foreign_keys=ON')
            if write:db.execute('BEGIN IMMEDIATE')
            yield db
            if write:db.commit()
        except Exception:
            if write:db.rollback()
            raise
        finally:db.close()

    def now(self):return instant(self.clock())
    def channel(self):
        auth=self.connection.status()
        if auth['state']!='connected' or not auth.get('channel'):raise PublisherError('Connect and confirm the separate publisher channel first.')
        return auth['channel']['id']

    def reserve(self,insert=False):
        from zoneinfo import ZoneInfo
        day=str(self.now().astimezone(ZoneInfo('America/Los_Angeles')).date())
        with self.db(True) as db:
            last=db.execute('SELECT day FROM budgets ORDER BY day DESC LIMIT 1').fetchone()
            if last and last['day']>day:raise PublisherError('Clock moved backwards. Correct the clock; do not reset the publisher ledger.')
            db.execute('INSERT OR IGNORE INTO budgets VALUES(?,0,0)',(day,))
            row=db.execute('SELECT * FROM budgets WHERE day=?',(day,)).fetchone()
            if row['requests']>=2000 or (insert and row['inserts']>=10):raise PublisherError('Publisher local Pacific-day safeguard reached (2000 requests / 10 insert attempts). Wait for the next day; do not clear the ledger.')
            db.execute('UPDATE budgets SET requests=requests+1,inserts=inserts+? WHERE day=?',(int(insert),day))

    @staticmethod
    def unpack(row):return json.loads(row['data'])
    def get(self,db,key):
        row=db.execute('SELECT * FROM drafts WHERE id=?',(key,)).fetchone()
        if row is None:raise PublisherError('Publisher draft not found.')
        return self.unpack(row)
    def save(self,db,row):
        text=encoded(row)
        if len(text.encode())>32768:raise PublisherError('Draft exceeds the 32 KB metadata/evidence bound.')
        db.execute('UPDATE drafts SET version=?,state=?,data=? WHERE id=?',(row['version'],row['state'],text,row['id']))
        self.remember(db,row)

    def remember(self,db,row):
        old=db.execute('SELECT data FROM upload_history WHERE id=?',(row['id'],)).fetchone()
        previous=json.loads(old['data']) if old else {}
        db.execute('INSERT INTO upload_history VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                   (row['id'],self.now().timestamp(),encoded(row)))
        keys=('state','video_id','verified_at','publish_at','processing','notice','approval','manual_disclosure_verification')
        receipt={k:row.get(k) for k in keys}
        if not old or any(previous.get(k)!=row.get(k) for k in keys):
            db.execute('INSERT INTO upload_receipts(draft,created,data) VALUES(?,?,?)',(row['id'],self.now().timestamp(),encoded(receipt)))

    @staticmethod
    def public(row):
        return {k:v for k,v in row.items() if k not in ('approval','research_pack')}

    def status(self):
        with self.db() as db:
            rows=[self.public(self.unpack(r)) for r in db.execute("SELECT d.* FROM drafts d WHERE NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='upload' AND w.id=d.id) ORDER BY d.created DESC LIMIT 500")]
            from backend.publishing.youtube_data_policy import fresh
            for row in rows:
                if (row.get('video_id') or row.get('upload_receipt') or row.get('processing')) and not fresh(row.get('verified_at') or row.get('intent_at'),self.now().timestamp()):
                    proof=self.manager.setting('auto_video_access:'+str(row.get('video_id')),{},db) or self.manager.setting('auto_access:'+str(row.get('video_id')),{},db)
                    row.update(upload_receipt=None,processing=None,api_data_notice='Expired API response hidden; local upload attempt and duplicate protection remain.')
                    if not fresh(proof.get('checked_at'),self.now().timestamp()):row['video_id']=None
            budgets=[dict(r) for r in db.execute('SELECT * FROM budgets ORDER BY day DESC LIMIT 1')]
            auth=self.connection.status();channel=(auth.get('channel') or {}).get('id')
            issues=[dict(r) for r in db.execute("SELECT j.job,j.blocker FROM auto_jobs j WHERE j.channel=? AND j.blocker!='' AND NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='job' AND w.id=j.job) ORDER BY j.rowid DESC LIMIT 500",(channel,))]
            issues.extend(json.loads(r['value']) for r in db.execute("SELECT s.value FROM settings s WHERE s.key LIKE ? AND NOT EXISTS (SELECT 1 FROM website_hidden_records w WHERE w.kind='exception' AND w.id=s.key) LIMIT 500",('pack_exception:'+str(channel)+':%',)))
        return {**auth,'preparation_exceptions':issues,'drafts':rows,'budgets':budgets,'worker_running':bool(self.thread and self.thread.is_alive()),'worker_notice':self.worker_notice,
                'policy':'Experimental IST slots: 05:30; optional 01:30 + 05:30. Four-hour gap, 120-minute minimum lead. No audience guarantee.',
                'country_notice':'Channel country is not modified. Upload and schedule handoff require this Mac to remain running.'}

    def discover(self):return {'clips':catalog(self.store)}

    def source(self,job,index):
        try:return read_clip(self.store,job,index,probe=self.probe)
        except MediaTimingError as error:raise PublisherError(str(error)) from None
        except (KeyError,TypeError,ValueError,OSError):
            raise PublisherError('Pack/export missing, changed, mismatched or ambiguous. Inspect the original pack; nothing was regenerated or overwritten.') from None

    def prepare(self,job,index):
        channel=self.channel();source=self.source(job,index);identity=f'{job}:{index}'
        with self.db(True) as db:
            prior=db.execute("SELECT id FROM upload_history WHERE json_extract(data,'$.channel_id')=? AND json_extract(data,'$.identity')=? AND (json_extract(data,'$.intent_at') IS NOT NULL OR json_extract(data,'$.video_id') IS NOT NULL)",(channel,identity)).fetchone()
            if prior and not db.execute('SELECT 1 FROM drafts WHERE id=?',(prior['id'],)).fetchone():
                raise PublisherError('Permanent upload history records an attempted upload. Investigate the original attempt; no replacement insert is allowed.')
            old=db.execute('SELECT * FROM drafts WHERE channel=? AND identity=?',(channel,identity)).fetchone()
            if old:
                row=self.unpack(old)
                if row.get('intent_at') or row['state']=='approved':raise PublisherError('This export is already approved or has an upload attempt. Inspect its existing receipt; never create a replacement blindly.')
                if row['source_fingerprint']==source['source_fingerprint']:
                    # Explicit preparation can bring an unchanged, never-attempted clip back to review.
                    if db.execute("DELETE FROM website_hidden_records WHERE kind='upload' AND id=?",(row['id'],)).rowcount:
                        row['version']+=1  # Do not revive a pre-clear review plan.
                        self.save(db,row)
                    return self.public(row)
                raise PublisherError('Source changed. Remove the never-attempted draft and prepare it again; manual publisher edits are retained until explicitly removed.')
            if db.execute("SELECT count(*) FROM drafts WHERE state NOT IN ('scheduled','private_test_uploaded','uploaded')").fetchone()[0]>=500:raise PublisherError('500 active/review drafts require attention. Completed upload history is preserved and does not consume active capacity.')
            suggested, schedule_notice = existing_recommendation(source['manifest'].get('publishing_recommendation',''),self.now())
            row={'id':uuid.uuid4().hex,'channel_id':channel,'job_id':job,'clip_index':index,'identity':identity,
                 'filename':source['filename'],'revision':source['revision'],'sha256':source['sha256'],'size':source['size'],
                 'source_fingerprint':source['source_fingerprint'],'source_title':source['pack'].get('source',{}).get('title'),
                 'source_url':source['pack'].get('source',{}).get('url'),'manifest':source['manifest'],'text':source['text'],
                 'conflict':source['conflict'],'metadata_choice':None if source['conflict'] else 'manifest',
                 **source['manifest'],'category_id':'22','made_for_kids':None,'synthetic_media':None,'paid_promotion':None,
                 'rights_confirmed':False,'preview_reviewed':False,'historical_upload_reviewed':False,'publish_at':suggested,'schedule_notice':schedule_notice,
                 'generated_date':any(c['index']==index and c.get('details',{}).get('status')=='draft' for c in source['pack']['clips']),
                 'schedule_requires_resolution':bool(re.search(r'\d{4}-\d\d-\d\d',source['manifest'].get('publishing_recommendation',''))) and suggested is None,
                 'state':'draft','version':1,'video_id':None,'offset':0,'attempts':0,'next_attempt':0,'notice':'Review footage and metadata. No upload is approved.',
                 'research':None,'intent_at':None,'approval':None}
            if os.getenv('OPENSHORTS_EDITORIAL_METRICS') == '1':
                from backend.publishing.editorial_metrics import export_features
                features = export_features(source)
                if features:
                    row['editorial_features'] = features
            db.execute('INSERT INTO drafts VALUES(?,?,?,?,?,?,?)',(row['id'],channel,identity,1,'draft',encoded(row),self.now().timestamp()))
            self.remember(db,row)
        return self.hashtags(row['id'],row['version'],False)

    def prepare_pack(self,job):
        channel=self.channel()
        try:clips=self.store.load(job)['clips']
        except (ValueError,KeyError,TypeError,OSError):raise PublisherError('No readable saved pack for this job. No upload authorized.') from None
        indices=[clip['index'] for clip in clips]
        if not 1<=len(indices)<=50 or len(set(indices))!=len(indices) or any(type(i) is not int or not 0<=i<200 for i in indices):
            raise PublisherError('Pack preparation needs 1–50 distinct saved clips. Use the individual picker for larger packs.')
        ids=[];blocked=[]
        for index in indices:
            if self.channel()!=channel:raise PublisherError('Publisher channel changed. Review saved drafts before continuing.')
            try:row=self.prepare(job,index)
            except PublisherError as error:blocked.append({'clip_index':index,'reason':str(error)});continue
            if row['channel_id']!=channel:raise PublisherError('Publisher channel changed. Review saved drafts before continuing.')
            ids.append(row['id'])
        with self.db(True) as db:
            issue_key=f'pack_exception:{channel}:{job}'
            db.execute("DELETE FROM website_hidden_records WHERE kind='exception' AND id=?",(issue_key,))
            if blocked:self.manager.put(db,issue_key,{'job':job,'blocker':'; '.join(f"Clip {i['clip_index']+1}: {i['reason']}" for i in blocked)})
            else:db.execute('DELETE FROM settings WHERE key=?',(issue_key,))
        return {'channel_id':channel,'ids':ids,'blocked':blocked}

    def edit(self,key,version,changes):
        allowed={'title','description','hashtags','tags','category_id','made_for_kids','synthetic_media','paid_promotion',
                 'rights_confirmed','preview_reviewed','historical_upload_reviewed','publish_at','metadata_choice'}
        if not isinstance(changes,dict) or not changes or set(changes)-allowed:raise PublisherError('Unsupported publisher draft fields.')
        with self.db(True) as db:
            row=self.get(db,key)
            if row['channel_id']!=self.channel() or row['version']!=version:raise PublisherError('Channel or draft changed. Reload before editing.')
            if row['intent_at']:raise PublisherError('An upload was attempted. Use YouTube Studio for metadata/schedule changes; no new insert is allowed.')
            if 'metadata_choice' in changes:
                choice=changes['metadata_choice']
                if choice not in ('manifest','text'):raise PublisherError('Explicitly choose manifest or human-readable text.')
                row.update(row[choice]);row['metadata_choice']=choice
                row['publish_at'],row['schedule_notice']=existing_recommendation(row.get('publishing_recommendation',''),self.now())
                row['schedule_requires_resolution']=bool(re.search(r'\d{4}-\d\d-\d\d',row.get('publishing_recommendation',''))) and row['publish_at'] is None
            if any(k in changes and changes[k]!=row.get(k) for k in ('title','description','tags','hashtags','metadata_choice')) and 'preview_reviewed' not in changes:
                row['preview_reviewed']=False
            for field,value in changes.items():
                if field=='metadata_choice':continue
                if field in ('made_for_kids','synthetic_media','paid_promotion','rights_confirmed','preview_reviewed','historical_upload_reviewed'):
                    if type(value) is not bool:raise PublisherError('Audience, disclosures and confirmations need explicit yes/no values.')
                elif field=='publish_at':
                    row['generated_date']=False
                    if value is not None:value=utc_text(value)
                    row['schedule_requires_resolution']=False
                    row['schedule_notice']='Explicit publisher date chosen.' if value else 'Explicitly requested a new automatic time proposal; original recommendation is preserved in the pack.'
                elif not isinstance(value,str) or len(value)>5000 or '\x00' in value:raise PublisherError('Invalid bounded metadata field.')
                row[field]=value
            row.update(state='draft',approval=None,version=row['version']+1,notice='Edited. Batch approval is required.')
            db.execute('DELETE FROM reservations WHERE draft=?',(key,));self.save(db,row)
        return self.public(row)

    def remove(self,key,version):
        with self.db(True) as db:
            row=self.get(db,key)
            if row['version']!=version or row['channel_id']!=self.channel():raise PublisherError('Draft changed. Reload.')
            if row['intent_at']:raise PublisherError('Upload history cannot be deleted. Preserve the receipt and inspect in Studio.')
            self.remember(db,{**row,'removed_at':self.now().timestamp(),'state':'blocked','notice':'Removed from manual review. Permanent history retained; no upload authorized.'})
            db.execute('DELETE FROM reservations WHERE draft=?',(key,));db.execute('DELETE FROM drafts WHERE id=?',(key,))
            db.execute('DELETE FROM auto_queue WHERE id=?',(key,))
        return self.status()

    def hashtags(self,key,version,refresh=False):
        with self.db() as db:row=self.get(db,key)
        if row['version']!=version or row['intent_at'] or row['state']=='approved' or row['channel_id']!=self.channel():raise PublisherError('Reload an unapproved draft before research.')
        source=self.source(row['job_id'],row['clip_index'])
        pack=source['pack']
        if not pack['clips']:
            pack={**pack,'clips':[{'index':row['clip_index'],'details':{k:row[k] for k in ('title','description','hashtags','tags')}}]}
        try:report=self.research.research(pack,refresh=refresh)
        except Exception:report={'status':'unavailable','clips':[],'caveat':'Research unavailable; existing choices retained. No current popularity claim.'}
        clip=next((c for c in report.get('clips',[]) if c['index']==row['clip_index']),{})
        result={k:report.get(k) for k in ('status','researched_at','expires_at','caveat','message')}
        result['recommendations']=clip.get('recommendations',[])[:5]
        with self.db(True) as db:
            current=self.get(db,key)
            if current['version']!=version:raise PublisherError('Draft changed during research. Preview again.')
            current['research']=result;current['research_checked_at']=self.now().timestamp();current['version']+=1;self.save(db,current)
        return self.public(current)

    def accept_hashtags(self,key,version,tags):
        with self.db() as db:row=self.get(db,key)
        available={t['hashtag'].casefold():t['hashtag'] for t in (row.get('research') or {}).get('recommendations',[])}
        if not isinstance(tags,list) or len(tags)>5 or any(not isinstance(t,str) or t.casefold() not in available for t in tags):
            raise PublisherError('Choose at most five suggestions from this dated research preview.')
        existing=row['hashtags'].split();seen={t.casefold() for t in existing}
        for tag in tags:
            if tag.casefold() not in seen:existing.append(available[tag.casefold()]);seen.add(tag.casefold())
        return self.edit(key,version,{'hashtags':' '.join(existing)})

    @staticmethod
    def initial_visibility(mode,visibility):
        if mode in ('schedule','private_test') and visibility in (None,'private'):
            return 'private'
        if mode=='upload' and visibility in ('public','private','unlisted'):
            return visibility
        raise PublisherError('Choose Public, Private or Unlisted. Scheduling requires Private as the initial visibility.')

    def scheduled_review(self,key):
        with self.db() as db:row=self.get(db,key)
        if row['channel_id']!=self.channel() or row['approval'] or row['intent_at'] or row['state'] not in ('draft','ready'):
            raise PublisherError('Only an unapproved draft on the connected channel can be reviewed here.')
        self.check_source(row)
        body=self.review_body(row,row['publish_at'],'schedule')
        return {**{k:row[k] for k in ('channel_id','job_id','filename','sha256','size','revision')},
                'request':body,'request_sha256':digest(body),'times':display_times(row['publish_at'])}

    def request_body(self,row,publish_at,mode,visibility=None):
        if not (row['rights_confirmed'] is True and row['historical_upload_reviewed'] is True and row['preview_reviewed'] is True):
            raise PublisherError('Confirm rights, preview accuracy and review of historical uploads before batch approval.')
        return self.review_body(row,publish_at,mode,visibility)

    def review_body(self,row,publish_at,mode,visibility=None):
        privacy=self.initial_visibility(mode,visibility)
        if mode=='schedule' and (not publish_at or instant(publish_at)<=self.now()):
            raise PublisherError('Scheduling requires a future publication time.')
        if mode!='schedule' and (publish_at is not None or (mode=='upload' and (row.get('publish_at') or row.get('schedule_requires_resolution')))):
            raise PublisherError('Clear and save the publication date on each selected clip before uploading without a schedule.')
        if row['conflict'] and row['metadata_choice'] not in ('manifest','text'):raise PublisherError('Resolve the manifest/text metadata conflict explicitly.')
        for key in ('made_for_kids','synthetic_media','paid_promotion'):
            if type(row[key]) is not bool:raise PublisherError('Choose audience and each disclosure explicitly before approval.')
        title=row['title'].strip();description=row['description'].strip();hashtags=row['hashtags'].split()
        if not title or len(title)>100 or any(c in title for c in '<>\r\n') or not description or any(c in description for c in '<>\x00'):
            raise PublisherError('Provide a valid title (1–100 characters) and description, without angle brackets.')
        if len(hashtags)>30 or any(not re.fullmatch(r'#[\w]+',h) for h in hashtags):raise PublisherError('Use at most 30 valid, space-separated hashtags.')
        seen={h.casefold() for h in re.findall(r'#[\w]+',description)};extra=[]
        for tag in hashtags:
            if tag.casefold() not in seen:extra.append(tag);seen.add(tag.casefold())
        if extra:description+='\n\n'+' '.join(extra)
        if len(description.encode('utf-8'))>5000:raise PublisherError('Final UTF-8 description exceeds 5000 bytes.')
        tags=list(dict.fromkeys(t.strip() for t in row['tags'].split(',') if t.strip()))
        if any(t.startswith('#') or len(t)>100 for t in tags) or sum(len(t)+(2 if ' ' in t else 0) for t in tags)+max(0,len(tags)-1)>500:
            raise PublisherError('Studio tags must be separate, without # prefixes, and fit the 500-character API budget.')
        if row['category_id'] not in {'1','2','10','15','17','19','20','22','23','24','25','26','27','28','29'}:raise PublisherError('Choose a supported YouTube category.')
        body={'snippet':{'title':title,'description':description,'tags':tags,'categoryId':row['category_id']},
              'status':{'privacyStatus':privacy,'selfDeclaredMadeForKids':row['made_for_kids'],'containsSyntheticMedia':row['synthetic_media']},
              'paidProductPlacementDetails':{'hasPaidProductPlacement':row['paid_promotion']}}
        if mode=='schedule':body['status']['publishAt']=utc_text(publish_at)
        return body

    def inventory(self):
        result=self.api.inventory()
        if not result.get('complete'):raise PublisherError('Owned scheduled-video inventory is incomplete. Scheduling is blocked, not assumed conflict-free.')
        return result

    def reservations(self,db,channel,exclude=()):
        return [(r['draft'],r['publish_at']) for r in db.execute('SELECT * FROM reservations WHERE channel=?',(channel,))
                if r['publish_at'] and r['draft'] not in exclude]

    def external_slots(self,db,inventory,channel):
        known={}
        for record in db.execute('SELECT data FROM drafts WHERE channel=?',(channel,)):
            row=self.unpack(record)
            if row.get('video_id') and row.get('publish_at'):known[row['video_id']]=instant(row['publish_at'])
        return [v['publish_at'] for v in inventory['videos']
                if known.get(v.get('video_id'))!=instant(v['publish_at'])]

    def preview(self,keys,*,mode='schedule',visibility=None,posts_per_day=1,lead_minutes=120,batch_versions=None,unanswered=None,omit_draft_dates=False,replan_draft_dates=False):
        policy(posts_per_day,lead_minutes);channel=self.channel()
        grant_epoch=self.manager.setting('auto_publisher_revoked_at',0)
        visibility=self.initial_visibility(mode,visibility)
        if not isinstance(keys,list) or not 1<=len(keys)<=50 or len(set(keys))!=len(keys):raise PublisherError('Select 1–50 distinct drafts.')
        if mode=='private_test' and len(keys)!=1:raise PublisherError('Private-only acceptance tests require exactly one selected clip.')
        inventory=self.inventory() if mode=='schedule' else {'complete':True,'videos':[],'source':'No publication timestamp requested'}
        with self.db() as db:
            rows=[self.get(db,k) for k in keys];reserved=[t for k,t in self.reservations(db,channel)]+self.external_slots(db,inventory,channel)
        consolidated=batch_versions is not None
        if consolidated and (mode=='private_test' or set(batch_versions)!=set(keys)):raise PublisherError('Invalid consolidated review selection.')
        if omit_draft_dates and not (consolidated and mode=='upload'):
            raise PublisherError('Only an exact upload plan without a schedule can omit local draft dates.')
        if replan_draft_dates and not (consolidated and mode=='schedule'):
            raise PublisherError('Only an exact scheduled batch can propose fresh dates.')
        unanswered=unanswered or {}
        if set(unanswered)-{'made_for_kids','synthetic_media','paid_promotion'} or any(type(v) is not bool for v in unanswered.values()):
            raise PublisherError('Choose explicit Yes/No answers for missing disclosures.')
        items=[];exceptions=[];seen=set()
        def prepare_item(row):
            if consolidated and batch_versions[row['id']]!=row['version']:raise PublisherError('Draft changed; reload its current details.')
            if row['channel_id']!=channel or row['state'] not in ('draft','ready','blocked') or row['intent_at']:
                raise PublisherError('Only unchanged, never-attempted drafts on this channel can be approved.')
            source=self.check_source(row)
            if consolidated:
                if row['state']=='blocked':raise PublisherError(row.get('notice') or 'Draft is blocked.')
                with self.db() as db:
                    duplicate=db.execute('SELECT 1 FROM reservations WHERE channel=? AND (identity=? OR sha256=?)',(channel,row['identity'],row['sha256'])).fetchone()
                if duplicate or row['sha256'] in seen:raise PublisherError('Duplicate export already in this plan or reserved on this channel.')
                if (source['pack'].get('requires_review') or source['pack'].get('is_heuristic')) and not row.get('preview_reviewed'):
                    raise PublisherError('Flagged source needs exact footage review; not eligible for unattended selection.')
            report=row.get('research') or {}
            try:stale=instant(report['expires_at'])<=self.now() if report.get('expires_at') else self.now().timestamp()-row.get('research_checked_at',0)>21600
            except ValueError:stale=True
            if stale and not consolidated:
                refreshed=self.hashtags(row['id'],row['version'],False)
                # Research returns a public view. Approval must hash the persisted draft, not that view.
                with self.db() as db:row=self.get(db,refreshed['id'])
                if row['version']!=refreshed['version'] or row['state'] not in ('draft','ready','blocked') or row['intent_at']:
                    raise PublisherError('Draft changed during research. Preview again.')
            standing=None
            if not (consolidated and (mode=='upload' or replan_draft_dates)):
                with self.db() as db:standing=self.manager.batch_context(db,row,mode,posts_per_day,lead_minutes)
            moment=None
            if mode=='schedule':
                machine_date=replan_draft_dates or (consolidated and row.get('generated_date') and not standing)
                if row.get('schedule_requires_resolution') and not machine_date:raise PublisherError('Original date is expired, conflicting or ambiguous. Explicitly set a date, or save a blank publication date to request a new proposal.')
                exact_slot=standing['slot'] if standing else None if machine_date else row['publish_at']
                if exact_slot:moment=validate_schedule(exact_slot,self.now(),reserved,posts_per_day,lead_minutes)
                elif consolidated:
                    from backend.publishing.channel_manager_schedule import plan_slots
                    moment=plan_slots(1,self.now(),reserved,posts_per_day,lead_minutes)[0]
                else:moment=propose(1,self.now(),reserved,posts_per_day,lead_minutes)[0]
            answers={k:v for k,v in unanswered.items() if row.get(k) is None} if consolidated else {}
            body_row={**row,**answers}
            if omit_draft_dates:body_row.update(publish_at=None,schedule_requires_resolution=False)
            body=(self.review_body if consolidated else self.request_body)(body_row,moment,mode,visibility)
            if consolidated:
                from backend.publishing.channel_manager_qc import technical_qc
                qc=technical_qc(source)
                if not qc['ok']:raise PublisherError('; '.join(qc['blockers']))
            if moment:reserved.append(moment)
            seen.add(row['sha256'])
            items.append({'id':row['id'],'version':row['version'],'draft_hash':digest(row),'sha256':row['sha256'],
                          'filename':row['filename'],'source_fingerprint':row['source_fingerprint'],'request':body,'standing':standing,
                          'publish_at':utc_text(moment) if moment else None,'times':display_times(moment) if moment else None,
                          'research':row.get('research'),'manual_schedule':bool(moment and row['publish_at']) and not (mode=='schedule' and machine_date),
                          **({'batch_answers':answers,'job_id':row['job_id'],'source_title':row.get('source_title')} if consolidated else {})})
        for row in rows:
            try:prepare_item(row)
            except ValueError as error:
                if not consolidated:raise
                exceptions.append({'id':row['id'],'reason':str(error)})
        preview={'grant_epoch':grant_epoch,'consolidated':consolidated,'omit_draft_dates':omit_draft_dates,'replan_draft_dates':replan_draft_dates,
                 'exceptions':exceptions,'channel_id':channel,'mode':mode,'visibility':visibility,'posts_per_day':posts_per_day,
                 'lead_minutes':lead_minutes,'items':items}
        if consolidated and not items:return preview
        preview.update({'preview_id':secrets.token_urlsafe(24),'expires_at':(self.now()+timedelta(minutes=15)).timestamp(),
                 'inventory':inventory,'confirmation':'UPLOAD TO '+channel,
                 'notice':'This preview is not approval. Exact MP4 bytes and metadata will be sent only after explicit batch approval.'})
        with self.db(True) as db:
            db.execute('DELETE FROM previews WHERE expires<?',(self.now().timestamp(),))
            if db.execute('SELECT count(*) FROM previews').fetchone()[0]>=10:raise PublisherError('Too many active previews. Wait for expiry.')
            db.execute('INSERT INTO previews VALUES(?,?,?,?)',(preview['preview_id'],channel,preview['expires_at'],encoded(preview)))
        return preview

    def discard_preview(self,preview_id):
        channel=self.channel()
        with self.db(True) as db:
            db.execute('DELETE FROM previews WHERE id=? AND channel=?',(preview_id,channel))
        return {'discarded':True}

    def approve_selection(self,preview_id,channel_id,ids,declare):
        if declare is not True or channel_id!=self.channel() or not ids or len(ids)>50 or len(ids)!=len(set(ids)):
            raise PublisherError('Explicit authorization and rights/history declaration for the selected files and channel are required.')
        return self.approve(preview_id,None,selection=ids,declared_channel=channel_id)

    def approve(self,preview_id,confirmation,*,selection=None,declared_channel=None):
        channel=self.channel()
        if (selection is None and confirmation!='UPLOAD TO '+channel) or (selection is not None and channel!=declared_channel):raise PublisherError('Explicitly approve uploads to the displayed confirmed channel.')
        with self.db() as db:p=db.execute('SELECT * FROM previews WHERE id=?',(preview_id,)).fetchone()
        if p is None:raise PublisherError('Preview expired or already used. Preview again.')
        preview=json.loads(p['data'])
        if p['channel']!=channel or p['expires']<self.now().timestamp():raise PublisherError('Preview expired or channel changed. Preview again.')
        if bool(preview.get('consolidated'))!=(selection is not None):raise PublisherError('Use the authorization action for this exact plan.')
        if selection is not None and not set(selection)<={i['id'] for i in preview['items']}:raise PublisherError('Selection includes a clip outside the eligible plan.')
        inventory=self.inventory() if preview['mode']=='schedule' else {'videos':[]}
        try:
            with self.connection.lock,self.db(True) as db:
                if channel!=self.channel() or (selection is not None and preview['grant_epoch']!=self.manager.setting('auto_publisher_revoked_at',0,db)):
                    raise PublisherError('Publisher channel or authorization changed. Review again.')
                p=db.execute('SELECT * FROM previews WHERE id=?',(preview_id,)).fetchone()
                if p is None or p['channel']!=channel or p['expires']<self.now().timestamp():
                    raise PublisherError('Preview was discarded, expired or already used. Preview again.')
                reserved=[t for k,t in self.reservations(db,channel)]+self.external_slots(db,inventory,channel)
                for item in preview['items']:
                    if selection is not None and item['id'] not in selection:continue
                    row=self.get(db,item['id'])
                    if db.execute("SELECT 1 FROM website_hidden_records WHERE kind='upload' AND id=?",(row['id'],)).fetchone():
                        raise PublisherError('This draft was cleared from the website. Prepare it again and review a new plan.')
                    if digest(row)!=item['draft_hash'] or row['intent_at'] or row['state'] not in ('draft','ready','blocked'):
                        raise PublisherError('Draft changed or was already approved. Preview again.')
                    self.check_source(row)
                    standing=None
                    if not (selection is not None and (preview['mode']=='upload' or preview.get('replan_draft_dates'))):
                        standing=self.manager.batch_context(db,row,preview['mode'],preview['posts_per_day'],preview['lead_minutes'])
                    if standing!=item.get('standing'):raise PublisherError('Standing plan changed. Preview again before approval.')
                    if item['publish_at']:
                        validate_schedule(item['publish_at'],self.now(),reserved,preview['posts_per_day'],preview['lead_minutes']);reserved.append(item['publish_at'])
                    if selection is not None:row.update(item['batch_answers'])
                    build=self.request_body if selection is None else self.review_body
                    body_row={**row,'publish_at':None,'schedule_requires_resolution':False} if preview.get('omit_draft_dates') else row
                    if build(body_row,item['publish_at'],preview['mode'],preview.get('visibility'))!=item['request']:raise PublisherError('Request changed. Preview again.')
                    db.execute('INSERT INTO reservations VALUES(?,?,?,?,?)',(row['id'],channel,row['identity'],row['sha256'],item['publish_at']))
                    row.update(state='approved',notice='Explicit batch approval saved. Waiting for serial upload worker.',
                               approval={**item,**({'grant_epoch':preview['grant_epoch'],'batch_declaration':'Owner confirmed upload rights, previous uploads checked, and authorizes displayed metadata, disclosures, visibility and times for these selected files; no playback attestation.'} if selection is not None else {}),'batch_id':preview_id,'automation':{**standing,'request_hash':digest(item['request'])} if standing else None,'mode':preview['mode'],'posts_per_day':preview['posts_per_day'],'lead_minutes':preview['lead_minutes'],
                                         'approved_at':self.now().timestamp(),'channel_id':channel},publish_at=item['publish_at'])
                    self.save(db,row)
                    if standing:
                        db.execute("UPDATE auto_queue SET data=json_set(data,'$.state','approved','$.publish_at',?) WHERE id=?",(item['publish_at'],row['id']))
                        self.manager.event(db,'exact_batch_approval',{'batch_id':preview_id,'id':row['id'],'sha256':row['sha256'],'request_hash':digest(item['request'])})
                db.execute('DELETE FROM previews WHERE id=?',(preview_id,))
        except sqlite3.IntegrityError:raise PublisherError('Duplicate clip identity or SHA-256 already reserved on this channel. Inspect the existing upload receipt.') from None
        self.wake.set();return self.status()

    def check_source(self,row):
        source=self.source(row['job_id'],row['clip_index'])
        if source['source_fingerprint']!=row['source_fingerprint']:raise PublisherError('Saved export, text or manifest changed. Approval is invalid; nothing else will be sent.')
        return source

    def update_state(self,key,**changes):
        with self.db(True) as db:
            row=self.get(db,key);row.update(changes);self.save(db,row)
        return row

    def ensure_approved(self,row):
        approval=row.get('approval') or {}
        if 'grant_epoch' in approval and approval['grant_epoch']!=self.manager.setting('auto_publisher_revoked_at',0):
            raise PublisherError('Publisher grant changed. Review before a new send; never replace an attempted upload.')
        if not self.manager.permits(row):raise PublisherError('Standing automation paused or policy changed. No new automatic write is authorized; accepted schedules remain in YouTube Studio.')
        if self.channel()!=row['channel_id'] or not row.get('approval'):raise PublisherError('Approved publisher channel is no longer connected.')
        if row['publish_at'] and not row.get('video_id'):
            validate_schedule(row['publish_at'],self.now(),[],row['approval']['posts_per_day'],row['approval']['lead_minutes'])
        if self.stop.is_set():raise PublisherError('Publisher is stopping. Resume this same attempt after restart.')

    def record_manual_disclosure(self,key,version,video_id,sha256,value,evidence_reference,evidence_sha256,reviewer,confirmation):
        if (type(value) is not bool or type(version) is not int or confirmation!='MANUALLY VERIFIED DISCLOSURE '+str(video_id)
                or not all(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in (sha256,evidence_sha256))
                or any(not isinstance(v,str) or not v.strip() or len(v)>limit or any(ord(c)<32 for c in v)
                       for v,limit in ((evidence_reference,500),(reviewer,100)))):
            raise PublisherError('Explicit manual disclosure confirmation and bounded evidence identity are required.')
        with self.connection.lock:
            with self.db() as db:row=self.get(db,key)
            if (row['version']!=version or row['channel_id']!=self.channel() or row['state']!='needs_investigation'
                    or not row.get('video_id') or row['video_id']!=video_id or row['sha256']!=sha256
                    or not row.get('intent_at') or row.get('publish_at') or (row.get('approval') or {}).get('mode')!='private_test'
                    or row['approval']['request']['status'].get('containsSyntheticMedia') is not value):
                raise PublisherError('Manual evidence must match this unchanged, attempted private test and approved disclosure.')
            self.check_source(row)
            result=self.api.video(video_id);status=result.get('status',{})
            if (result.get('id')!=video_id or result.get('snippet',{}).get('channelId')!=row['channel_id']
                    or status.get('privacyStatus')!='private' or status.get('publishAt')):
                raise PublisherError('Existing video/channel/private status differs; manual disclosure cannot resolve it.')
            available='containsSyntheticMedia' in status
            if available and status['containsSyntheticMedia'] is not value:
                raise PublisherError('API disclosure conflicts with the operator attestation; preserve both and investigate.')
            proof={'status':'operator_attested','field':'containsSyntheticMedia','value':value,'video_id':video_id,
                   'channel_id':row['channel_id'],'sha256':sha256,'source_fingerprint':row['source_fingerprint'],
                   'approved_request_sha256':hashlib.sha256(encoded(row['approval']['request']).encode()).hexdigest(),
                   'reviewer':reviewer,'evidence_reference':evidence_reference,'evidence_sha256':evidence_sha256,
                   'evidence_kind':'operator_provided_attestation','recorded_at':self.now().timestamp(),
                   'api_observation':{'checked_at':self.now().timestamp(),'available':available,
                                      'value':status.get('containsSyntheticMedia'),'verified':available}}
            with self.db(True) as db:
                current=self.get(db,key)
                if any(current.get(k)!=row.get(k) for k in ('version','state','video_id','sha256','source_fingerprint','approval')):
                    raise PublisherError('Original record changed during read-only verification. Reload before attesting.')
                current.update(manual_disclosure_verification=proof,version=version+1,
                               notice='Studio disclosure reconciled by explicit operator attestation. API verification remains incomplete; no automatic completion, cleanup eligibility or replacement insert.')
                self.save(db,current)
        return self.public(current)

    def verify(self,row):
        result=self.api.video(row['video_id']);status=result.get('status',{});approval=row['approval']
        expected=approval['request']['status']
        if result.get('id')!=row['video_id'] or result.get('snippet',{}).get('channelId')!=row['channel_id'] or status.get('privacyStatus')!=expected['privacyStatus']:
            raise PublisherError('Uploaded channel/privacy verification failed. Inspect this video in Studio; no replacement insert.')
        def metadata_matches(key,expected):
            observed=result.get('snippet',{}).get(key)
            # YouTube can reorder tags; missing, extra or changed tags must still fail.
            if key=='tags' and isinstance(observed,list) and all(isinstance(tag,str) for tag in observed):
                return sorted(observed)==sorted(expected)
            return observed==expected
        if not all(metadata_matches(k,v) for k,v in approval['request']['snippet'].items()):
            raise PublisherError('Uploaded metadata differs from the approved request or could not be verified. Check Studio; no replacement insert.')
        actual=status.get('publishAt')
        if (row['publish_at'] and (not actual or instant(actual)!=instant(row['publish_at']))) or (not row['publish_at'] and actual):
            raise PublisherError('YouTube did not return the exact approved schedule. Inspect this video in Studio; do not re-upload.')
        for field in ('selfDeclaredMadeForKids','containsSyntheticMedia'):
            if status.get(field) is not expected[field]:raise PublisherError('Audience/disclosure verification unavailable or mismatched. Check Studio; do not re-upload.')
        if result.get('paidProductPlacementDetails',{}).get('hasPaidProductPlacement') is not row['paid_promotion']:
            raise PublisherError('Paid-promotion disclosure could not be verified. Check Studio; do not re-upload.')
        processing=result.get('processingDetails',{}).get('processingStatus')
        if processing in ('failed','terminated') or status.get('uploadStatus') in ('failed','rejected','deleted'):
            self.update_state(row['id'],state='failed',notice='YouTube processing/rejection prevents completion. Inspect the existing video in Studio.',processing=processing);return
        if processing!='succeeded':
            self.update_state(row['id'],state='verifying',next_attempt=(self.now()+timedelta(minutes=2)).timestamp(),notice='Upload accepted; YouTube processing is not complete yet. No replacement will be uploaded.');return
        state='scheduled' if row['publish_at'] else 'private_test_uploaded' if approval['mode']=='private_test' else 'uploaded'
        self.update_state(row['id'],state=state,next_attempt=0,
                          verified_at=self.now().timestamp(),processing=processing,api_data_removed=False,
                          upload_receipt={'video_id':result['id'],'channel_id':row['channel_id'],'snippet':approval['request']['snippet'],
                                          'status':{k:status.get(k) for k in ('privacyStatus','publishAt','selfDeclaredMadeForKids','containsSyntheticMedia','uploadStatus')},
                                          'processing':processing,'verified_at':self.now().timestamp()},notice='YouTube private status and exact schedule/disclosures verified. Publication/claims remain controlled by YouTube.' if row['publish_at'] else f"Approved {expected['privacyStatus']} visibility and disclosures verified. No publication time requested.")
        try:self.sessions.pop(row['id'],None)
        except Exception:pass  # Capability cleanup can be retried; receipt/duplicate protection is never removed.

    def run_once(self,keys=None):
        with self.lock,worker_lock(self.root/'worker.lock') as acquired:
            if not acquired:return False
            with self.db() as db:
                record=db.execute("SELECT * FROM drafts WHERE state IN ('approved','initiating','uploading','paused','verifying') ORDER BY created").fetchall()
                row=next((self.unpack(r) for r in record if (keys is None or r['id'] in keys) and self.unpack(r).get('next_attempt',0)<=self.now().timestamp() and self.manager.permits(self.unpack(r),db)),None)
            if not row:return False
            key=row['id']
            try:
                self.ensure_approved(row)
                if row.get('video_id'):
                    with self.connection.lock:self.verify(row)
                    return True
                source=self.check_source(row)
                session=self.sessions.get(key)
                if row['intent_at'] and not session:
                    self.update_state(key,state='needs_investigation',notice='An upload initiation was recorded but no session is available. Never issue another insert; investigate the original attempt.');return True
                with self.connection.lock:
                    self.ensure_approved(row)
                    if not row['intent_at']:
                        if row['publish_at']:
                            inventory=self.inventory()
                            with self.db() as db:reserved=[t for k,t in self.reservations(db,row['channel_id'],[key])]+self.external_slots(db,inventory,row['channel_id'])
                            validate_schedule(row['publish_at'],self.now(),reserved,row['approval']['posts_per_day'],row['approval']['lead_minutes'])
                        self.ensure_approved(row)
                        # Write intent BEFORE videos.insert: a lost Location never permits another insert.
                        with self.db(True) as db:
                            current=self.get(db,key)
                            if current['state']!='approved' or current['approval']!=row['approval'] or current['intent_at'] or not self.manager.permits(current,db):
                                raise PublisherError('Approval changed before initiation. No insert was attempted; preview again.')
                            current.update(state='initiating',intent_at=self.now().timestamp(),notice='Upload initiation intent is durable.')
                            self.save(db,current);row=current
                        try:
                            session=check_session(self.api.initiate(row['approval']['request'],row['size']))
                            self.sessions[key]=session
                        except Exception:
                            self.update_state(key,state='needs_investigation',notice='Upload initiation outcome or secure session storage is uncertain. Investigate; a replacement insert is forbidden.');return True
                        row=self.update_state(key,state='uploading')
                        progress={'status':308,'offset':0,'video_id':None}
                    else:
                        progress=self.api.probe(check_session(session),row['size'])
                offset=progress['offset']
                if progress.get('video_id'):
                    row=self.update_state(key,state='verifying',video_id=progress['video_id'],offset=row['size'])
                    with self.connection.lock:self.verify(row)
                    return True
                if offset<row['offset'] or not 0<=offset<row['size']:raise PublisherError('Resumable offset moved backwards or outside the file. Investigate the original session.')
                self.update_state(key,state='uploading',offset=offset)
                with os.fdopen(os.open(source['path'],os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
                    before=signature(os.fstat(stream.fileno()));stream.seek(offset)
                    while offset<row['size']:
                        with self.connection.lock:
                            self.ensure_approved(row)
                            with self.db() as db:current=self.get(db,key)
                            if current['approval']!=row['approval']:raise PublisherError('Upload approval changed. Transfer halted.')
                            block=stream.read(min(CHUNK_SIZE,row['size']-offset))
                            if not block or signature(os.fstat(stream.fileno()))!=before:raise PublisherError('Export changed during upload.')
                            if offset+len(block)==row['size']:self.check_source(row)
                            progress=self.api.transfer(session,block,offset,row['size'])
                            next_offset=progress['offset']
                            if not offset<next_offset<=offset+len(block):raise PublisherError('Google acknowledged an impossible byte range. Investigate this session.')
                            offset=next_offset;stream.seek(offset)
                            row=self.update_state(key,offset=offset,state='verifying' if progress.get('video_id') else 'uploading',video_id=progress.get('video_id'))
                            if progress.get('video_id'):
                                self.verify(row);return True
                raise PublisherError('All bytes were acknowledged without a video ID. Query the original session; do not reinsert.')
            except (PublisherHTTPError,httpx.TransportError,TimeoutError,ConnectionError,OSError) as error:
                attempts=row.get('attempts',0)+1
                fatal=isinstance(error,PublisherHTTPError) and error.status in (400,404,410)
                if isinstance(error,PublisherHTTPError) and error.status==401:self.connection.invalidate_token()
                wait=max(min(60*2**min(attempts,8),21600),getattr(error,'retry_after',0))
                self.update_state(key,state='needs_investigation' if fatal or attempts>=12 else 'paused',attempts=attempts,
                                  next_attempt=(self.now()+timedelta(seconds=wait)).timestamp(),
                                  notice='Original session expired/rejected or bounded recovery exhausted. Investigate; no replacement insert.' if fatal or attempts>=12 else 'Network/API/keyring unavailable. Bounded backoff saved; recovery will query the SAME session/video, never a new insert.')
            except Exception as error:
                self.update_state(key,state='paused' if isinstance(error,GrowthAuthError) else 'needs_investigation' if row['intent_at'] else 'blocked',
                                  next_attempt=(self.now()+timedelta(minutes=15)).timestamp(),
                                  notice=str(error) if isinstance(error,PublisherError) else 'Publisher validation/access failed. Inspect the original attempt; sensitive provider details were not logged.')
            return True

    def start(self):
        if self.thread and self.thread.is_alive():return
        self.stop.clear()
        def worker():
            while not self.stop.is_set():
                try:
                    self.manager.tick()
                except Exception:
                    self.worker_notice='Channel manager checks need attention. No new automatic approval until checks succeed.'
                try:
                    self.run_once()
                    self.worker_notice=''
                except Exception:self.worker_notice='Publisher queue, policy, inventory or storage needs attention. No new automatic approval until checks succeed.'
                self.wake.wait(2);self.wake.clear()
        self.thread=threading.Thread(target=worker,name='openshorts-youtube-publisher',daemon=True);self.thread.start()

    def close(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(timeout=35)
        self.connection.close()
