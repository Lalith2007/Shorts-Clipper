"""Supported provider chat, bounded quotas and rolling activity signals. No scraping."""
from __future__ import annotations
from collections import Counter, OrderedDict, deque
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
from backend.live.live_buffer import private_json, LiveStorage


def stream_identity(url):
    try:
        u=urlsplit(url)
        if u.scheme!='https' or u.username or u.password or u.port or u.fragment or len(url)>300:raise ValueError()
        host=u.hostname
        if host in ('twitch.tv','www.twitch.tv') and re.fullmatch(r'/[A-Za-z0-9_]{3,25}/?',u.path) and not u.query:
            return 'twitch',u.path.strip('/').lower()
        if host in ('youtube.com','www.youtube.com','m.youtube.com'):
            if u.path=='/watch':
                query=parse_qs(u.query)
                if set(query)-{'v'} or len(query.get('v',[]))!=1:raise ValueError()
                identity=query['v'][0]
            elif not u.query and u.path.startswith('/live/'):identity=u.path[6:]
            else:raise ValueError()
            if re.fullmatch(r'[A-Za-z0-9_-]{11}',identity):return 'youtube',identity
    except (ValueError,TypeError):pass
    raise ValueError('Use a canonical HTTPS Twitch channel or YouTube live/watch URL, without credentials or extra parameters.')


class SpikeDetector:
    """10-second windows; warmup, sender caps and repeated-event/text filtering, all bounded."""
    def __init__(self):
        self.bucket=0;self.count=0;self.senders=Counter();self.texts=Counter()
        self.seen=OrderedDict();self.baseline=deque(maxlen=60);self.graph=deque(maxlen=180)
        self.dropped=0;self.bucket_dropped=0;self.saturated=False;self.last_spike=-100.;self.last_time=0.

    def advance(self,seconds):
        if not math.isfinite(seconds) or seconds<0:return []
        target=int(seconds//10);spikes=[]
        # Discontinuities never allocate an unbounded array of empty buckets.
        if target-self.bucket>180:
            self.baseline.clear();self.bucket=target;self.count=0;self.senders.clear();self.texts.clear();self.bucket_dropped=0;self.saturated=False
        while self.bucket<target:
            median=statistics.median(self.baseline) if self.baseline else 0.
            mad=statistics.median(abs(x-median) for x in self.baseline) if self.baseline else 0.
            score=(self.count-median)/max(2.,math.sqrt(median+1),1.4826*mad)
            spike=len(self.baseline)>=6 and self.count>=15 and len(self.senders)>=8 and self.count>=max(15,median*2.5) and score>=4
            spike=spike and not self.saturated and self.bucket*10-self.last_spike>=55
            row={'seconds':self.bucket*10,'count':self.count,'baseline':round(median,2),'score':round(max(0,score),2),'spike':spike,
                 'suppressed':self.bucket_dropped,'saturated':self.saturated}
            self.graph.append(row)
            if spike:
                self.last_spike=self.bucket*10
                spikes.append({**row,'confidence':round(min(.99,.5+score/40),2),
                               'notice':'Normalized chat signal, not a guarantee of entertainment.'})
            elif not self.saturated:self.baseline.append(self.count)
            self.bucket+=1;self.count=0;self.senders.clear();self.texts.clear();self.bucket_dropped=0;self.saturated=False
        self.last_time=max(self.last_time,seconds)
        while self.seen and (len(self.seen)>5000 or next(iter(self.seen.values()))<seconds-180):self.seen.popitem(last=False)
        return spikes

    def add(self,event_id,sender,text,seconds):
        if not all(isinstance(v,str) and v for v in (event_id,sender,text)) or not math.isfinite(seconds):return False
        if int(seconds//10)!=self.bucket or seconds<self.last_time-10:return False
        key=hashlib.sha256(event_id[:300].encode()).digest()
        if key in self.seen:
            self.dropped+=1;self.bucket_dropped+=1;return False
        self.seen[key]=seconds
        if len(self.seen)>5000:self.seen.popitem(last=False)
        sender=hashlib.sha256(sender[:300].encode()).digest()
        text=' '.join(text[:1000].casefold().split())
        digest=hashlib.sha256(text.encode()).digest()
        if self.senders[sender]>=3 or self.texts[digest]>=8 or self.count>=10000:
            if self.count>=10000:self.saturated=True
            self.dropped+=1;self.bucket_dropped+=1;return False
        self.senders[sender]+=1;self.texts[digest]+=1;self.count+=1
        return True


class QuotaLedger:
    def __init__(self,root,chat_limit=1000,video_limit=100):
        self.path=Path(root)/'chat-quota.json';self.lock=threading.Lock()
        self.limits={'chat':chat_limit,'video':video_limit}
    def reserve(self,kind):
        with self.lock:
            if self.path.is_symlink():raise ValueError('Unsafe live quota ledger')
            day=datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
            data=LiveStorage.read_json(self.path, {'day':day,'chat':0,'video':0})
            if not isinstance(data,dict) or any(not isinstance(data.get(k),int) or data[k]<0 for k in ('chat','video')):raise ValueError('Live quota ledger is invalid; refusing API calls')
            if data.get('day')!=day:data={'day':day,'chat':0,'video':0}
            if data.get('blocked') or data[kind]>=self.limits[kind]:raise ValueError('Live chat request quota exhausted for this Pacific day. No more calls; saved highlights retained.')
            data[kind]+=1;private_json(self.path,data)
    def status(self):
        day=datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
        with self.lock:
            data=LiveStorage.read_json(self.path, {'day':day,'chat':0,'video':0})
            if not isinstance(data,dict) or any(type(data.get(k)) is not int or data[k]<0 for k in ('chat','video')):
                raise ValueError('Live quota ledger is invalid; refusing API calls')
            if data.get('day')!=day:data={'day':day,'chat':0,'video':0}
            return {'pacific_day':day,'chat_calls':int(data.get('chat',0)),'chat_limit':self.limits['chat'],
                    'video_calls':int(data.get('video',0)),'video_limit':self.limits['video'],
                    'blocked':bool(data.get('blocked')),'remaining_chat_calls':max(0,self.limits['chat']-int(data.get('chat',0)))}

    def block(self):
        with self.lock:
            data=LiveStorage.read_json(self.path, {});data['blocked']=True;private_json(self.path,data)


def api_json(url,params=None,headers=None,method='GET',body=None):
    """Only fixed official endpoints supplied by adapters; never echo exceptions or token-bearing URLs."""
    try:
        with httpx.Client(timeout=15,follow_redirects=False) as client:
            with client.stream(method,url,params=params,headers=headers,json=body) as response:
                if response.status_code!=200 and response.status_code!=202:
                    raise ValueError(f'Platform API refused access (HTTP {response.status_code}). Check authorization, stream/chat availability and quota.')
                raw=bytearray()
                for block in response.iter_bytes(16384):
                    raw.extend(block)
                    if len(raw)>2_000_000:raise ValueError('Platform response exceeded the safe size limit.')
                result=json.loads(raw)
                if not isinstance(result,dict):raise ValueError('Platform returned invalid chat data.')
                return result
    except ValueError:raise
    except Exception:raise ValueError('Platform connection failed. Credentials and feed URLs were not logged.') from None


class YouTubeChat:
    def __init__(self,video,quota,request=None):
        self.video=video;self.quota=quota;self.page=None;self.chat=None
        self.request=request or self._request
    def _request(self,resource,params):
        key=os.getenv('YOUTUBE_DATA_API_KEY','')
        if not key:raise ValueError('YouTube live chat requires backend YOUTUBE_DATA_API_KEY. Configure it locally; never paste it into the website.')
        endpoint={'videos':'videos','liveChatMessages':'liveChat/messages'}[resource]
        try:return api_json('https://www.googleapis.com/youtube/v3/'+endpoint,params,{'X-Goog-Api-Key':key})
        except ValueError as error:
            if 'HTTP 403' in str(error) or 'HTTP 429' in str(error):self.quota.block()
            raise
    def connect(self):
        self.quota.reserve('video')
        result=self.request('videos',{'part':'liveStreamingDetails','id':self.video})
        self.chat=next((x.get('liveStreamingDetails',{}).get('activeLiveChatId') for x in result.get('items',[]) if x.get('liveStreamingDetails',{}).get('activeLiveChatId')),None)
        if not self.chat:raise ValueError('This YouTube video has no accessible active live chat. It may be offline, ended or have chat disabled.')
    def poll(self):
        self.quota.reserve('chat')
        params={'liveChatId':self.chat,'part':'snippet,authorDetails','maxResults':2000}
        if self.page:params['pageToken']=self.page
        result=self.request('liveChatMessages',params)
        if result.get('offlineAt'):raise ValueError('YouTube livestream ended. Selected highlights retained.')
        self.page=result.get('nextPageToken')
        delay=float(result.get('pollingIntervalMillis',5000))/1000
        if not math.isfinite(delay) or delay<0 or delay>86400:raise ValueError('YouTube returned an unsupported polling interval; no faster polling attempted.')
        delay=max(1.,delay)
        self.poll_seconds=delay
        events=[]
        for row in result.get('items',[])[:2000]:
            snippet=row.get('snippet',{})
            if snippet.get('type')!='textMessageEvent':continue
            try:when=datetime.fromisoformat(snippet['publishedAt'].replace('Z','+00:00')).timestamp()
            except (ValueError,KeyError):continue
            events.append({'id':row.get('id',''),'sender':row.get('authorDetails',{}).get('channelId',''),
                           'text':snippet.get('displayMessage',''),'utc':when})
        return events,delay


class TwitchChat:
    def __init__(self,channel):self.channel=channel;self.socket=None;self.token=None;self.client=None;self.user=None
    def notification(self,data,now):
        kind=data.get('metadata',{}).get('message_type')
        if kind=='revocation':raise ValueError('Twitch chat permission revoked. Monitoring stopped; saved highlights retained.')
        if kind!='notification':return None
        event=data.get('payload',{}).get('event',{})
        if event.get('message_type') not in ('text','action',None):return None
        stamp=data.get('metadata',{}).get('message_timestamp')
        try:utc=datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp() if stamp else now
        except ValueError:return None
        return {'id':event.get('message_id',''),'sender':event.get('chatter_user_id',''),
                'text':event.get('message',{}).get('text',''),'utc':utc}
    def connect(self):
        from websockets.sync.client import connect
        self.token=os.getenv('TWITCH_USER_ACCESS_TOKEN','');self.client=os.getenv('TWITCH_CLIENT_ID','')
        if not self.token or not self.client:raise ValueError('Twitch requires local TWITCH_CLIENT_ID and TWITCH_USER_ACCESS_TOKEN with user:read:chat authorization. Anonymous restricted chat is not supported.')
        identity=api_json('https://id.twitch.tv/oauth2/validate',headers={'Authorization':'OAuth '+self.token})
        if identity.get('client_id')!=self.client or 'user:read:chat' not in identity.get('scopes',[]):raise ValueError('Twitch token/client identity or user:read:chat permission is invalid.')
        self.user=identity.get('user_id')
        headers={'Authorization':'Bearer '+self.token,'Client-Id':self.client}
        users=api_json('https://api.twitch.tv/helix/users',{'login':self.channel},headers)
        if not users.get('data'):raise ValueError('Twitch channel not found.')
        self.socket=connect('wss://eventsub.wss.twitch.tv/ws?keepalive_timeout_seconds=30',open_timeout=15,max_size=1_000_000,max_queue=16)
        try:
            welcome=json.loads(self.socket.recv(timeout=15))
            session=welcome.get('payload',{}).get('session',{})
            if welcome.get('metadata',{}).get('message_type')!='session_welcome' or not session.get('id'):raise ValueError('Twitch did not establish an EventSub session.')
            api_json('https://api.twitch.tv/helix/eventsub/subscriptions',headers=headers,method='POST',body={
                'type':'channel.chat.message','version':'1','condition':{'broadcaster_user_id':users['data'][0]['id'],'user_id':self.user},
                'transport':{'method':'websocket','session_id':session['id']}})
        except Exception:self.close();raise
    def poll(self):
        try:data=json.loads(self.socket.recv(timeout=40))
        except Exception:raise ValueError('Twitch EventSub connection interrupted or keepalive expired. Restart monitoring to reconnect safely.') from None
        kind=data.get('metadata',{}).get('message_type')
        if kind=='session_reconnect':
            from websockets.sync.client import connect
            url=data.get('payload',{}).get('session',{}).get('reconnect_url','')
            parsed=urlsplit(url)
            if parsed.scheme!='wss' or parsed.hostname!='eventsub.wss.twitch.tv' or parsed.username or parsed.port:raise ValueError('Invalid Twitch reconnect endpoint.')
            new=connect(url,open_timeout=15,max_size=1_000_000,max_queue=16)
            try:
                welcome=json.loads(new.recv(timeout=15))
                if welcome.get('metadata',{}).get('message_type')!='session_welcome':raise ValueError('Twitch reconnect welcome unavailable.')
            except Exception:new.close();raise
            self.socket.close();self.socket=new
            return [],0
        event=self.notification(data,time.time())
        return ([event] if event else []),0
    def close(self):
        if self.socket:
            try:self.socket.close()
            except Exception:pass
            self.socket=None
