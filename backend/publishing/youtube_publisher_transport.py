"""Fixed official endpoints, bounded streaming and no automatic insert retries."""
from __future__ import annotations
import json
import re
from urllib.parse import urlsplit, parse_qs
import httpx
from backend.publishing.youtube_growth_auth import CHANNEL_ID
from backend.publishing.youtube_publisher_schedule import instant

BASE = 'https://www.googleapis.com/youtube/v3/'
INSERT = 'https://www.googleapis.com/upload/youtube/v3/videos'
CHUNK_SIZE = 8 * 1024 * 1024  # 256-KiB aligned; one bounded chunk in memory.


class PublisherHTTPError(RuntimeError):
    def __init__(self, status, retry_after=60):
        self.status = status; self.retry_after = max(30,min(int(retry_after),86400))
        super().__init__('YouTube request was refused (%s). Check API access, quota and permissions; no credentials were logged.' % status)


def check_session(url):
    if not isinstance(url,str) or len(url)>4096 or not re.fullmatch(r'[\x21-\x7e]+',url): raise ValueError('Invalid upload session URL.')
    try:
        p=urlsplit(url); query=parse_qs(p.query,strict_parsing=True,max_num_fields=12)
        if (p.scheme!='https' or p.hostname!='www.googleapis.com' or p.port not in (None,443) or
            p.username or p.password or p.fragment or p.path not in ('/upload/youtube/v3/videos','/resumable/upload/youtube/v3/videos') or
            len(query.get('upload_id',[]))!=1 or not 1<=len(query['upload_id'][0])<=2048): raise ValueError()
    except (ValueError,TypeError): raise ValueError('Google returned an unsafe upload session. Upload halted; do not retry a new insert.') from None
    return url


class PublisherAPI:
    def __init__(self, connection, reserve, transport=None):
        self.connection=connection;self.reserve=reserve;self.transport=transport

    def _request(self,method,url,*,params=None,body=None,data=None,headers=None):
        self.reserve(method=='POST')
        token=self.connection.access_token()
        with httpx.Client(timeout=httpx.Timeout(30,connect=10),follow_redirects=False,trust_env=False,transport=self.transport) as client:
            with client.stream(method,url,params=params,json=body,content=data,
                               headers={'Authorization':'Bearer '+token,**(headers or {})}) as response:
                raw=bytearray()
                for block in response.iter_bytes(16384):
                    raw.extend(block)
                    if len(raw)>2_000_000:raise ValueError('YouTube response exceeds 2 MB. Upload stopped safely.')
                if response.status_code not in (200,201,308):
                    retry=response.headers.get('Retry-After','60')
                    raise PublisherHTTPError(response.status_code,int(retry) if retry.isdecimal() else 60)
                return response.status_code,dict(response.headers),bytes(raw)

    def get(self,resource,params):
        if resource not in ('channels','playlistItems','videos'):raise ValueError('Unsupported publisher API resource.')
        try: code,headers,raw=self._request('GET',BASE+resource,params=params)
        except PublisherHTTPError as error:
            if error.status!=401:raise
            self.connection.invalidate_token()
            try:code,headers,raw=self._request('GET',BASE+resource,params=params)
            except PublisherHTTPError as repeated:
                if repeated.status==401:self.connection.require_reconnect()
                raise
        value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('Invalid YouTube report.')
        return value

    def inventory(self):
        channel=self.connection.status()['channel']
        if not channel or not CHANNEL_ID.fullmatch(channel['id']):raise ValueError('Confirm the publisher channel first.')
        response=self.get('channels',{'part':'contentDetails','mine':'true','maxResults':50})
        selected=[v for v in response.get('items',[]) if v.get('id')==channel['id']]
        if len(selected)!=1 or response.get('nextPageToken'):return {'complete':False,'videos':[]}
        playlist=selected[0].get('contentDetails',{}).get('relatedPlaylists',{}).get('uploads')
        if not playlist: return {'complete':False,'videos':[]}
        ids=[]; token=None; seen=set()
        for _ in range(20):
            params={'part':'contentDetails','playlistId':playlist,'maxResults':50}
            if token:params['pageToken']=token
            page=self.get('playlistItems',params)
            for item in page.get('items',[]):
                vid=item.get('contentDetails',{}).get('videoId')
                if not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(vid)):return {'complete':False,'videos':[]}
                if vid not in ids:ids.append(vid)
            token=page.get('nextPageToken')
            if not token:break
            if token in seen:return {'complete':False,'videos':[]}
            seen.add(token)
        else:return {'complete':False,'videos':[]}
        rows=[]
        for start in range(0,len(ids),50):
            batch=ids[start:start+50]; result=self.get('videos',{'part':'snippet,status','id':','.join(batch),'maxResults':50})
            items=result.get('items',[])
            if len(items)!=len(batch) or {v.get('id') for v in items}!=set(batch):return {'complete':False,'videos':[]}
            for item in items:
                status=item.get('status',{})
                if item.get('snippet',{}).get('channelId')!=channel['id'] or status.get('privacyStatus') not in ('public','private','unlisted'):
                    return {'complete':False,'videos':[]}
                if status.get('publishAt'):
                    instant(status['publishAt']);rows.append({'video_id':item['id'],'publish_at':status['publishAt']})
        import time
        return {'complete':True,'videos':rows,'fetched_at':time.time(),'source':'Owned uploads playlist + YouTube videos.status','scanned_videos':len(ids)}

    def initiate(self,body,size):
        code,headers,raw=self._request('POST',INSERT,params={'uploadType':'resumable','part':'snippet,status,paidProductPlacementDetails','notifySubscribers':'false'},body=body,
                        headers={'Content-Type':'application/json; charset=UTF-8','X-Upload-Content-Type':'video/mp4','X-Upload-Content-Length':str(size)})
        return check_session(headers.get('location'))

    @staticmethod
    def _progress(response,total):
        code,headers,raw=response
        if code==308:
            value=headers.get('range');offset=0
            if value:
                match=re.fullmatch(r'bytes=0-([0-9]+)',value)
                if not match:raise ValueError('Invalid Google resumable byte range.')
                offset=int(match[1])+1
            if not 0<=offset<total:raise ValueError('Impossible resumable byte range; investigate the existing session.')
            return {'status':308,'offset':offset,'video_id':None}
        result=json.loads(raw);vid=result.get('id')
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(vid)):raise ValueError('Completion did not return a valid video ID. Investigate; do not reinsert.')
        return {'status':code,'offset':total,'video_id':vid}

    def transfer(self,url,data,start,total):
        check_session(url)
        if not data or not 0<=start<total or start+len(data)>total or (start+len(data)<total and len(data)%262144):
            raise ValueError('Invalid bounded upload chunk.')
        return self._progress(self._request('PUT',url,data=data,headers={'Content-Type':'video/mp4','Content-Length':str(len(data)),
                              'Content-Range':f'bytes {start}-{start+len(data)-1}/{total}'}),total)

    def probe(self,url,total):
        check_session(url)
        return self._progress(self._request('PUT',url,data=b'',headers={'Content-Length':'0','Content-Range':f'bytes */{total}'}),total)

    def video(self,video_id):
        response=self.get('videos',{'part':'snippet,status,processingDetails,paidProductPlacementDetails','id':video_id})
        items=response.get('items',[])
        if len(items)!=1 or items[0].get('id')!=video_id:raise ValueError('Uploaded video is not available for verification. Do not upload a replacement.')
        return items[0]
