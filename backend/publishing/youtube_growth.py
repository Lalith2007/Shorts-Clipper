"""Bounded, read-only YouTube reports and private local evidence. Never publishes or renders."""
from __future__ import annotations
import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
from backend.publishing.publishing_pack import atomic_json, RevisionConflict, format_schedule
from backend.publishing.youtube_growth_auth import YouTubeConnection, GrowthAuthError, private_root, read_private
from backend.publishing.youtube_growth_review import VIDEO_ID, number, review_clip, parse_supplement_csv, compare_slots, next_slot, slots_and_zone
from backend.publishing.youtube_data_policy import fresh, validate_growth, CHECK_INTERVAL, DERIVED_NOTICE

PACIFIC = ZoneInfo('America/Los_Angeles')
METRICS = {'views':'Reported views; Shorts view-count definition differs from engaged views.',
 'engagedViews':'Views continuing past the initial seconds; not a stayed-to-watch percentage.',
 'estimatedMinutesWatched':'Estimated watch time in minutes.', 'averageViewDuration':'Provider-calculated average view duration in seconds.',
 'averageViewPercentage':'Provider-calculated average percentage viewed; loops can exceed 100%.',
 'subscribersGained':'Subscribers gained attributed by this report.', 'subscribersLost':'Subscribers lost attributed by this report.'}
BASIC = tuple(METRICS)
MISSING = 'Unavailable: omitted, delayed, privacy-suppressed or unsupported; Google did not supply a precise reason.'

class GrowthProviderError(ValueError):
    def __init__(self, status, retry_after=0):
        super().__init__('Google read-only report unavailable (HTTP %s). Check enabled APIs, authorization and project quota.' % status)
        self.status = status; self.retry_after = retry_after


def parse_report(data, metrics, dimensions=()):
    headers = data.get('columnHeaders', [])
    if not isinstance(headers, list) or len(headers) > 30: raise ValueError('Invalid Analytics columns.')
    names = [h.get('name') for h in headers if isinstance(h,dict)]
    if len(names) != len(headers) or len(set(names)) != len(names): raise ValueError('Invalid Analytics columns.')
    raw = data.get('rows') or []
    if not isinstance(raw,list) or len(raw) > 1000: raise ValueError('Analytics row limit exceeded.')
    rows = []
    for row in raw:
        if not isinstance(row,list) or len(row) != len(names): raise ValueError('Invalid Analytics row.')
        fields = dict(zip(names,row)); result = {}
        for name in dimensions:
            value = fields.get(name)
            if value is None: raise ValueError('Analytics dimension missing.')
            if name == 'elapsedVideoTimeRatio': value = number(value,1)
            elif not isinstance(value,str) or len(value) > 100: raise ValueError('Invalid Analytics dimension.')
            result[name] = value
        for name in metrics:
            value = fields.get(name)
            result[name] = number(value) if value is not None else None
        rows.append(result)
    return rows


def provider_request(kind, params, token):
    urls = {'videos':'https://www.googleapis.com/youtube/v3/videos', 'reports':'https://youtubeanalytics.googleapis.com/v2/reports'}
    try:
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
            began = time.monotonic()
            with client.stream('GET',urls[kind],params=params,headers={'Authorization':'Bearer '+token}) as response:
                if response.status_code != 200:
                    retry = response.headers.get('Retry-After','0')
                    try: seconds=float(retry)
                    except ValueError:
                        try: seconds=(parsedate_to_datetime(retry)-datetime.now(timezone.utc)).total_seconds()
                        except (ValueError,TypeError):seconds=0
                    if not isinstance(seconds,(int,float)) or not 0 <= seconds <= 86400: seconds=21600
                    raise GrowthProviderError(response.status_code,seconds)
                raw=bytearray()
                for chunk in response.iter_bytes(16384):
                    raw.extend(chunk)
                    if len(raw)>2_000_000 or time.monotonic()-began>20: raise ValueError('Google response exceeded its byte/time bound.')
                data=json.loads(raw,parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite Google value.')))
                if not isinstance(data,dict):raise ValueError('Invalid Google response.')
                return data
    except GrowthProviderError:raise
    except Exception:raise ValueError('Google read-only request failed or exceeded its bounds. No credentials were logged.') from None


def video_id(url):
    try:
        parsed=urlsplit(url.strip())
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port: raise ValueError()
        if parsed.hostname in ('youtu.be','www.youtu.be'):
            value=parsed.path.strip('/')
        elif parsed.hostname in ('youtube.com','www.youtube.com','m.youtube.com'):
            if parsed.path=='/watch':
                choices=parse_qs(parsed.query,max_num_fields=20).get('v',[])
                if len(choices)!=1:raise ValueError()
                value=choices[0]
            elif re.fullmatch(r'/(?:shorts|live)/[A-Za-z0-9_-]{11}/?',parsed.path):value=parsed.path.strip('/').split('/')[1]
            else:raise ValueError()
        else:raise ValueError()
        if not VIDEO_ID.fullmatch(value):raise ValueError()
        return value
    except (ValueError,TypeError):raise ValueError('Enter a canonical HTTPS YouTube watch, Shorts or youtu.be URL.') from None


def duration_seconds(raw):
    match=re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?',str(raw))
    if not match:raise ValueError('Video duration unavailable.')
    parts=[float(x or 0) for x in match.groups()]
    value=sum(a*b for a,b in zip(parts,(86400,3600,60,1)))
    if not 0 < value <= 86400:raise ValueError('Published video duration is outside this tracker’s bounds.')
    return value


class YouTubeGrowth:
    def __init__(self, root, store, *, connection=None, transport=None, clock=time.time):
        self.root=private_root(root);self.store=store;self.connection=connection or YouTubeConnection(self.root/'auth')
        self.transport=transport or provider_request;self.clock=clock;self.lock=threading.RLock()
        self.stop=threading.Event();self.worker=None;self.scheduler=None;self.cache=None;self.previews={}
        self.quota_path=self.root/'quota.json';self.quota=read_private(self.quota_path,{'day':'','attempts':0,'blocked_until':0})
        if (not isinstance(self.quota,dict) or type(self.quota.get('attempts')) is not int
                or not 0 <= self.quota['attempts'] <= 200
                or not isinstance(self.quota.get('day'),str)
                or not re.fullmatch(r'(?:\d{4}-\d{2}-\d{2})?',self.quota['day'])
                or not isinstance(self.quota.get('blocked_until'),(int,float))
                or not 0 <= self.quota['blocked_until'] < 1e12):
            raise ValueError('Invalid YouTube Growth quota ledger; requests are disabled rather than resetting the budget.')
        self.connection.on_request=self.reserve_request
        self.privacy_path=self.root/'data-policy.json'
        self.privacy=read_private(self.privacy_path, {'deletion_epoch':0,'paused':False})
        if (not isinstance(self.privacy,dict) or type(self.privacy.get('deletion_epoch')) is not int
                or self.privacy['deletion_epoch']<0 or type(self.privacy.get('paused')) is not bool):
            raise ValueError('Invalid YouTube data-policy ledger; collection stopped. Preserve the private ledger.')
        self.on_data_delete=None
        self.connection.on_revoke=self.revoke_data

    def _channel(self):
        state=self.connection.status()
        return state.get('channel') if state['state']=='connected' else None

    def _data(self):
        channel=self._channel()
        if not channel:return None
        if not self.cache or self.cache['channel_id'] != channel['id']:
            value=read_private(self.root/f"state-{channel['id']}.json", {'channel_id':channel['id'],'links':[], 'supplements':[],
                'slots':['18:00','21:00'],'timezone':'Asia/Kolkata','last_attempt':0,'last_success':0,'error':''})
            if not isinstance(value,dict) or value.get('channel_id')!=channel['id'] or len(value.get('links',[]))>50:
                raise ValueError('Invalid private channel cache. Use Clear cached growth data; saved media is unaffected.')
            self.cache=value
        return self.cache

    def _save(self, data):
        if self.stop.is_set() or not self._channel() or self._channel()['id'] != data['channel_id']:
            raise ValueError('YouTube was disconnected during the operation.')
        encoded=json.dumps(data,allow_nan=False)
        if len(encoded.encode())>5_000_000:raise ValueError('Private growth cache is full; clear cached analytics or remove supplements before adding more.')
        path=self.root/f"state-{data['channel_id']}.json"
        if path.is_symlink():raise ValueError('Unsafe private growth cache.')
        atomic_json(path,data);self.cache=data

    def reserve_request(self):
        with self.lock:
            if self.stop.is_set():raise ValueError('YouTube Growth is shutting down.')
            now=self.clock();day=datetime.fromtimestamp(now,timezone.utc).astimezone(PACIFIC).date().isoformat()
            if self.quota.get('blocked_until',0)>now:raise ValueError('Google backoff is active. Try later; the refresh queue is not being retried.')
            if self.quota['day']>day:raise ValueError('Clock moved backwards across Pacific days. The saved request budget is retained; correct the clock before retrying.')
            if self.quota['day']!=day:self.quota.update(day=day,attempts=0)
            if self.quota['attempts']>=200:raise ValueError('The 200-attempt Pacific-day analytics safeguard has been reached. It resets on the next Pacific day, not on app restart.')
            self.quota['attempts']+=1
            if self.quota_path.is_symlink():raise ValueError('Unsafe quota ledger.')
            atomic_json(self.quota_path,self.quota)

    def _request(self, kind, params, channel_id):
        for attempt in range(2):
            if self.stop.is_set() or not self._channel() or self._channel()['id']!=channel_id:raise ValueError('YouTube disconnected; refresh cancelled.')
            token=self.connection.access_token();self.reserve_request()
            try:return self.transport(kind,params,token)
            except GrowthProviderError as error:
                if error.status==401 and attempt==0:
                    self.connection.invalidate_token();continue
                if error.status in (401,403,429,500,502,503,504):
                    with self.lock:
                        self.quota['blocked_until']=self.clock()+max(900,min(error.retry_after or 21600,86400))
                        atomic_json(self.quota_path,self.quota)
                    if error.status==401:self.connection.require_reconnect()
                raise
        raise ValueError('Read-only authorization unavailable.')

    def status(self):
        self.maintain_api_data()
        with self.lock:
            data=self._data();auth=self.connection.status()
            result={**auth,'data_policy':{**self.privacy,'notice':DERIVED_NOTICE},'refreshing':bool(self.worker and self.worker.is_alive()),'links':[], 'supplements':[],
                'quota':dict(self.quota),'next_allowed_refresh':max(self.quota.get('blocked_until',0),max((data or {}).get('last_attempt',0),self.quota.get('last_refresh_attempt',0))+900),
                'metric_definitions':METRICS,'studio_only':{'stayed_to_watch':MISSING,'audience_activity_heatmap':'Not provided by the supported Analytics reports. Add dated Studio observations; geography is not a heatmap.'}}
            if data:
                safe=copy.deepcopy(data);safe.pop('channel_id',None);result.update(safe)
                for row in result['links']:
                    if row.get('provenance')=='published_video_only':
                        row['tracking_previous_export']=False
                        continue
                    try:
                        pack=self.store.load(row['job_id']);clip=next(c for c in pack['clips'] if c['index']==row['clip_index'])
                        row['tracking_previous_export']=clip['filename'] != row['filename']
                    except (OSError,ValueError,StopIteration):row['tracking_previous_export']=True
                result['experiments']=compare_slots(result['links'],data['timezone'],data['slots'])
            return result

    def link_existing(self, url, topic):
        return self.link(None,None,None,url,topic)

    def link(self, job_id, index, revision, url, topic):
        video=video_id(url)
        if not isinstance(topic,str) or not 1<=len(topic.strip())<=80:raise ValueError('Name a topic/format cohort, such as chess tips or gaming reactions.')
        with self.lock:
            data=self._data()
            if not data:raise ValueError('Connect and confirm a channel before linking a published Short.')
            if len(data['links'])>=50 or any(r['video_id']==video or (job_id is not None and r.get('job_id')==job_id and r.get('clip_index')==index) for r in data['links']):
                raise ValueError('Already linked, or the 50-video limit was reached. Unlink explicitly before replacing a link.')
            channel_id=data['channel_id'];generation=self.connection.generation
        response=self._request('videos',{'part':'snippet,contentDetails,status','id':video,'maxResults':1},channel_id)
        item=next((r for r in response.get('items',[])[:1] if r.get('id')==video),None)
        if not item or item.get('snippet',{}).get('channelId')!=channel_id:raise ValueError('That video is unavailable or belongs to another channel. Only the confirmed channel can be tracked.')
        privacy=item.get('status',{}).get('privacyStatus')
        if privacy not in ('public','unlisted'):raise ValueError('Only a publicly published or unlisted video can be linked. Private/scheduled uploads are not published-performance evidence.')
        snippet=item['snippet'];published=str(snippet.get('publishedAt',''))
        stamp=datetime.fromisoformat(published.replace('Z','+00:00'))
        if not stamp.tzinfo:raise ValueError('Publication time unavailable.')
        duration=duration_seconds(item.get('contentDetails',{}).get('duration'))
        link={'video_id':video,'job_id':None,'clip_index':None,'filename':None,'media_revision':None,'sha256':None,
            'provenance':'published_video_only','title':str(snippet.get('title','Published Short'))[:200], 'published_at':published,
            'duration':duration,'topic':topic.strip(),'classification':'User-designated Short; not duration-inferred','linked_at':self.clock(),
            'publication_status':privacy,'published_time_note':'Data API publication timestamp; unlisted upload timestamps are excluded from timing experiments.'}
        if job_id is not None:
            with self.store.lock:
                pack=self.store.load(job_id)
                if pack['revision']!=revision:raise RevisionConflict('The saved clip changed. Reload before linking this exported version.')
                clip=next((c for c in pack['clips'] if c['index']==index),None)
                if clip is None:raise ValueError('Saved clip not found.')
                path=self.store.media_path(job_id,clip['filename']);digest=hashlib.sha256()
                fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
                with os.fdopen(fd,'rb') as handle:
                    before=os.fstat(handle.fileno())
                    if before.st_size>1_000_000_000:raise ValueError('Export exceeds the bounded linking hash limit (1 GB).')
                    for block in iter(lambda:handle.read(1_000_000),b''):digest.update(block)
                    after=os.fstat(handle.fileno())
                    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('Export changed while hashing. Retry after the file is stable.')
                link.update(job_id=job_id,clip_index=index,filename=clip['filename'],media_revision=revision,
                            sha256=digest.hexdigest(),provenance='saved_export')
        with self.lock:
            data=copy.deepcopy(self._data())
            if not data or data['channel_id']!=channel_id or generation!=self.connection.generation:raise ValueError('Channel changed during linking.')
            if len(data['links'])>=50 or any(r['video_id']==video or (job_id is not None and r.get('job_id')==job_id and r.get('clip_index')==index) for r in data['links']):raise ValueError('This video or saved clip is already linked.')
            data['links'].append(link);self._save(data)
        return self.status()

    def unlink(self, video):
        with self.lock:
            data=copy.deepcopy(self._data())
            if not data:raise ValueError('No connected channel.')
            data['links']=[r for r in data['links'] if r['video_id']!=video];self._save(data)
        return self.status()

    def due(self):
        with self.lock:
            data=self._data()
            return bool(data and not self.privacy.get('paused') and not self.stop.is_set() and self.clock()>=max(max(data.get('last_attempt',0),self.quota.get('last_refresh_attempt',0))+21600,self.quota.get('blocked_until',0)))

    def refresh(self, *, manual=True, wait=False):
        with self.lock:
            data=self._data();now=self.clock()
            if not data:raise ValueError('Connect and confirm a channel first.')
            if self.worker and self.worker.is_alive():raise ValueError('A refresh is already running.')
            if self.stop.is_set() or now<max(max(data.get('last_attempt',0),self.quota.get('last_refresh_attempt',0))+(900 if manual else 21600),self.quota.get('blocked_until',0)):
                raise ValueError('Refresh cooldown/backoff is active. Cached data remains available.')
            if manual:
                self.privacy['paused']=False;atomic_json(self.privacy_path,self.privacy)
            elif self.privacy.get('paused'):raise ValueError('Stored API data was deleted. Resume with an explicit read-only refresh.')
            data=copy.deepcopy(data);data['last_attempt']=now;self._save(data)
            self.quota['last_refresh_attempt']=now;atomic_json(self.quota_path,self.quota)
            channel_id=data['channel_id'];generation=self.connection.generation
            self.worker=threading.Thread(target=self._refresh,args=(channel_id,generation),name='openshorts-youtube-reports',daemon=True)
            self.worker.start();worker=self.worker
        if wait:worker.join(timeout=20)
        return self.status()

    def _report(self, channel_id, metrics, start, end, *, dimensions=(), filters=None):
        params={'ids':'channel=='+channel_id,'startDate':start,'endDate':end,'metrics':','.join(metrics),'maxResults':1000 if 'day' in dimensions else 200}
        if dimensions:params['dimensions']=','.join(dimensions)
        if filters:params['filters']=filters
        raw=self._request('reports',params,channel_id)
        return {'rows':parse_report(raw,metrics,dimensions),'period':{'start':start,'end':end,'timezone':'America/Los_Angeles'},
                'requested_through':end,'available_through':None,'fetched_at':self.clock(),'source':'YouTube Analytics API',
                'note':'Provider data may be delayed, suppressed or revised. Missing values are not zero; requested end is not proof that all metrics are complete.'}

    def _refresh(self, channel_id, generation):
        epoch=self.privacy.get('deletion_epoch',0)
        try:
            self.maintain_api_data(revalidate=True)
            with self.lock:
                data=copy.deepcopy(self._data())
                links=copy.deepcopy([r for r in data['links'] if not r.get('api_unavailable') and fresh(r.get('metadata_checked_at',r.get('linked_at')),self.clock())])
            today=datetime.fromtimestamp(self.clock(),timezone.utc).astimezone(PACIFIC).date()
            end=(today-timedelta(days=3)).isoformat();start=(today-timedelta(days=89)).isoformat()
            # Basic no-dimension report supports video filter lists. The documented multi-filter
            # rule allows adding video as a grouping dimension when multiple IDs are filtered.
            if links:
                dimensions=('video',) if len(links)>1 else ()
                basic=self._report(channel_id,BASIC,start,end,dimensions=dimensions,filters='video=='+','.join(r['video_id'] for r in links))
                by_id={r.get('video',links[0]['video_id']):r for r in basic['rows']}
                for link in links:
                    values=by_id.get(link['video_id'])
                    link['analytics']={k:v for k,v in basic.items() if k!='rows'}
                    link['analytics'].update(metrics={m:(values or {}).get(m) for m in BASIC},status='reported' if values else 'unavailable',missing_reason=MISSING)
            geography=self._report(channel_id,('views','engagedViews','estimatedMinutesWatched'),start,end,dimensions=('country',))
            due=[r for r in links if self.clock()-(r.get('retention') or {}).get('fetched_at',0)>=86400]
            for link in sorted(due,key=lambda r:(r.get('retention') or {}).get('fetched_at',0))[:10]:
                try:
                    link['retention']=self._report(channel_id,('audienceWatchRatio',),start,end,dimensions=('elapsedVideoTimeRatio',),filters='video=='+link['video_id'])
                except GrowthProviderError as error:
                    if error.status!=400:raise
                    link['retention']={'rows':[],'fetched_at':self.clock(),'status':'unavailable','note':str(error)}
            # The first publication day is partial in Pacific time; exclude it. Daily rows
            # must actually cover all seven requested dates; absent days are not invented zeros.
            comparison_due=[]
            for link in links:
                if not link.get('published_at'):continue
                first=datetime.fromisoformat(link['published_at'].replace('Z','+00:00')).astimezone(PACIFIC).date()+timedelta(days=1)
                last=first+timedelta(days=6)
                comparison=link.get('comparison') or {}
                if first.isoformat()<start and comparison:
                    comparison.update(complete_days=False,note='First-week window is outside the current 90-day lookback; excluded from current comparisons.')
                if (link.get('publication_status')=='public' and first.isoformat()>=start and last.isoformat()<=end
                        and (not comparison.get('complete_days') or self.clock()-comparison.get('fetched_at',0)>=86400)):
                    comparison_due.append((link,first,last))
            comparison_due.sort(key=lambda item:(item[0].get('comparison') or {}).get('fetched_at',0))
            for link,first,last in comparison_due[:10]:
                report=self._report(channel_id,('engagedViews','views','averageViewPercentage'),first.isoformat(),last.isoformat(),
                                    dimensions=('day','creatorContentType'),filters='video=='+link['video_id'])
                rows=report['rows'];days={r['day'] for r in rows};expected={(first+timedelta(days=i)).isoformat() for i in range(7)}
                is_shorts=bool(rows) and all(r['creatorContentType']=='SHORTS' for r in rows)
                complete=days==expected and len(rows)==7 and is_shorts and all(r.get('engagedViews') is not None for r in rows)
                if rows:link['classification']='SHORTS' if is_shorts else 'Not consistently reported as SHORTS'
                total=self._report(channel_id,('engagedViews','views','averageViewPercentage'),first.isoformat(),last.isoformat(),filters='video=='+link['video_id'])
                link['comparison']={**report,'window_days':7,'complete_days':complete,
                    'metrics':total['rows'][0] if len(total['rows'])==1 else {},
                    'metrics_origin':'YouTube Analytics API (no dimensions)',
                    'available_through':max(days) if days else None,
                    'note':'Seven returned full Pacific reporting-day rows required. Data remains revisable; percentages are not averaged.'}
            with self.lock:
                if generation!=self.connection.generation or self.stop.is_set() or epoch!=self.privacy.get('deletion_epoch',0):return
                current=copy.deepcopy(self._data())
                if not current or current['channel_id']!=channel_id:return
                updated={r['video_id']:r for r in links}
                for row in current['links']:
                    if row['video_id'] in updated:
                        for key in ('analytics','retention','comparison','classification'):
                            if key in updated[row['video_id']]:row[key]=updated[row['video_id']][key]
                current.update(geography=geography,last_success=self.clock(),authorization_checked_at=self.clock(),error='')
                for row in current['links']:
                    if row['video_id'] in updated and fresh(row.get('metadata_checked_at',row.get('linked_at')),self.clock()):row['access_checked_at']=self.clock()
                self._save(current)
        except Exception as error:
            with self.lock:
                if generation!=self.connection.generation or self.stop.is_set() or epoch!=self.privacy.get('deletion_epoch',0):return
                current=copy.deepcopy(self._data())
                if current and current['channel_id']==channel_id:
                    current['error']=str(error) if isinstance(error,(ValueError,GrowthAuthError)) else 'Read-only refresh failed. Cached data retained.'
                    self._save(current)

    def configure_experiment(self, zone, slots):
        slots_and_zone(zone,slots)
        with self.lock:
            data=copy.deepcopy(self._data())
            if not data:raise ValueError('Connect and confirm a channel first.')
            data.update(timezone=zone,slots=slots);self._save(data)
        return self.status()

    def _preview(self, kind, value):
        with self.lock:
            now=self.clock();self.previews={k:v for k,v in self.previews.items() if v['expires_at']>now}
            if len(self.previews)>=10:raise ValueError('Too many pending previews. Wait for expiry or accept/cancel a preview.')
            channel=self._channel()
            if not channel:raise ValueError('Connect and confirm a channel first.')
            token=uuid.uuid4().hex;self.previews[token]={'kind':kind,'value':value,'channel_id':channel['id'],
                'generation':self.connection.generation,'expires_at':now+900}
            return {'preview_id':token,'expires_at':now+900,**value}

    def _take_preview(self, token, kind):
        p=self.previews.get(token);channel=self._channel()
        if not p or p['kind']!=kind or p['expires_at']<=self.clock() or not channel or p['channel_id']!=channel['id'] or p['generation']!=self.connection.generation:
            raise ValueError('Preview expired or channel changed. Preview again.')
        return p['value']

    def preview_import(self, text, columns, metric, zone):
        ZoneInfo(zone);rows=parse_supplement_csv(text,columns,metric)
        with self.lock:
            linked={r['video_id'] for r in (self._data() or {}).get('links',[])}
            if any(r['video_id'] not in linked for r in rows):raise ValueError('Every imported video must be explicitly linked to this confirmed channel first.')
            if any(r['date']>datetime.fromtimestamp(self.clock(),ZoneInfo(zone)).date().isoformat() for r in rows):raise ValueError('Studio observations cannot be dated in the future.')
        return self._preview('import',{'rows':rows,'metric':metric,'timezone':zone,'source':'User-supplied YouTube Studio CSV; not API verified','entered_at':self.clock()})

    def accept_preview(self, token):
        with self.lock:
            value=self._take_preview(token,'import');data=copy.deepcopy(self._data())
            if len(data['supplements'])>=50 or sum(len(s.get('rows',[])) for s in data['supplements'])+len(value['rows'])>2000:
                raise ValueError('Studio supplement limit reached (50 entries / 2,000 CSV rows). Clear cached growth data explicitly before replacing them.')
            data['supplements'].append(value);self._save(data);self.previews.pop(token)
        return self.status()

    def manual_observation(self, text, start, end, zone):
        ZoneInfo(zone)
        if not isinstance(text,str) or not 1<=len(text.strip())<=2000 or '\x00' in text:raise ValueError('Enter at most 2,000 characters of Studio audience observations.')
        a,b=datetime.fromisoformat(start).date(),datetime.fromisoformat(end).date()
        if a>b or (b-a).days>90 or b>datetime.fromtimestamp(self.clock(),ZoneInfo(zone)).date():raise ValueError('Use a real observation period of at most 90 days, not future dates.')
        with self.lock:
            data=copy.deepcopy(self._data())
            if not data:raise ValueError('Connect and confirm your channel first.')
            if len(data['supplements'])>=50:raise ValueError('Studio supplement entry limit reached.')
            data['supplements'].append({'text':text.strip(),'period':{'start':start,'end':end},'timezone':zone,
                'entered_at':self.clock(),'source':'User-entered YouTube Studio audience observation; not API verified'})
            self._save(data)
        return self.status()

    def review(self, job_id, index):
        with self.store.lock:
            pack=self.store.load(job_id);clip=next((c for c in pack['clips'] if c['index']==index),None)
            if clip is None:raise ValueError('Saved clip not found.')
            metadata=read_private(Path(pack['folder'])/'source_metadata.json',{})
            return {'revision':pack['revision'],'clip_index':index,**review_clip(clip,metadata)}

    def preview_schedule(self, job_id, index, revision, zone, slot):
        pack=self.store.load(job_id)
        if pack['revision']!=revision:raise RevisionConflict('Saved details changed. Reload before previewing a schedule.')
        if not any(c['index']==index for c in pack['clips']):raise ValueError('Saved clip not found.')
        target=next_slot(zone,slot,datetime.fromtimestamp(self.clock(),timezone.utc));schedule=format_schedule(target)
        basis='Experimental, user-chosen test slot. Not a proven best posting time; nothing is uploaded or scheduled.'
        schedule['basis']=basis
        text=f"{basis} Next local test: {target.isoformat()} ({zone}). Compare similar Shorts after seven complete Pacific reporting days. No view guarantee.\n"+'\n'.join(schedule[k] for k in ('eastern','pacific','ist'))
        return self._preview('schedule',{'job_id':job_id,'clip_index':index,'revision':revision,'schedule':schedule,'recommendation':text,'basis':basis})

    def apply_schedule(self, token, revision):
        with self.lock:
            value=self._take_preview(token,'schedule')
            if value['revision']!=revision:raise RevisionConflict('Schedule preview is stale; preview again.')
            pack=self.store.apply_growth_schedule(value['job_id'],value['clip_index'],revision,value['schedule'],value['recommendation'])
            self.previews.pop(token)
            return pack

    def revoke_data(self):
        # Persist the deletion epoch first. Concurrent requests cannot restore old snapshots.
        with self.lock:
            self.privacy={'deletion_epoch':self.privacy.get('deletion_epoch',0)+1,'paused':True}
            atomic_json(self.privacy_path,self.privacy)
            for path in self.root.glob('state-UC*.json'):
                if re.fullmatch(r'state-UC[A-Za-z0-9_-]{22}\.json',path.name):
                    if path.is_symlink():raise ValueError('Unsafe private growth cache; deletion needs attention.')
                    path.unlink()
            self.cache=None;self.previews.clear()
        if self.on_data_delete:self.on_data_delete()

    def clear_cache(self):
        self.revoke_data()
        return self.status()

    def maintain_api_data(self, revalidate=False):
        now=self.clock();channel=self._channel();epoch=self.privacy.get('deletion_epoch',0)
        with self.lock:
            paths=[p for p in self.root.glob('state-UC*.json') if re.fullmatch(r'state-UC[A-Za-z0-9_-]{22}\.json',p.name)]
        for path in paths:
            if path.is_symlink():raise ValueError('Unsafe private growth cache.')
            with self.lock:data=read_private(path,{})
            if not data:continue
            refreshed={}
            if revalidate and channel and data.get('channel_id')==channel['id'] and not self.privacy.get('paused'):
                due=sorted((r for r in data['links'] if not fresh(r.get('access_checked_at',0),now,CHECK_INTERVAL)),key=lambda r:r.get('access_checked_at',0))
                try:refreshed=validate_growth(self,channel['id'],[r['video_id'] for r in due],now)
                except (ValueError,OSError):pass
            with self.lock:
                if epoch!=self.privacy.get('deletion_epoch',0):return
                data=read_private(path,{})
                if not data:continue
                before=json.dumps(data,sort_keys=True)
                for row in data.get('links',[]):
                    item=refreshed.get(row['video_id'])
                    if item:
                        row['api_unavailable']=False
                        snippet=item.get('snippet',{});row.update(title=str(snippet.get('title','Published Short'))[:200],published_at=snippet.get('publishedAt'),publication_status=item.get('status',{}).get('privacyStatus'),metadata_checked_at=now,access_checked_at=now)
                        raw=item.get('contentDetails',{}).get('duration')
                        row['duration']=duration_seconds(raw) if raw else None
                    removed=row['video_id'] in refreshed and item is None
                    if removed:row['api_unavailable']=True
                    if removed or not fresh(row.get('access_checked_at',data.get('last_success',0)),now):
                        for key in ('analytics','retention','comparison'):row.pop(key,None)
                    if removed or not fresh(row.get('metadata_checked_at',row.get('linked_at')),now):
                        row.update(title='Published Short (API metadata unavailable)',published_at=None,duration=None,publication_status=None)
                        row.pop('classification',None)
                    if (row.get('comparison') or {}).get('metrics_origin')!='YouTube Analytics API (no dimensions)':row.pop('comparison',None)
                if refreshed:data['authorization_checked_at']=now
                if not fresh(data.get('authorization_checked_at',data.get('last_success',0)),now):data.pop('geography',None)
                if json.dumps(data,sort_keys=True)!=before:
                    atomic_json(path,data)
                    if self.cache and self.cache['channel_id']==data.get('channel_id'):self.cache=data

    def start(self):
        if self.scheduler:return
        def run():
            while not self.stop.wait(30):
                try:
                    self.maintain_api_data()
                    if self.due():self.refresh(manual=False)
                except (ValueError,GrowthAuthError,OSError):pass
        self.scheduler=threading.Thread(target=run,name='openshorts-youtube-refresh-clock',daemon=True);self.scheduler.start()

    def close(self):
        self.stop.set();self.connection.close()
        if self.scheduler:self.scheduler.join(timeout=1)
        if self.worker:self.worker.join(timeout=1)
