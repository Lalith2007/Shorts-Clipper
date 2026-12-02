"""Private loopback API. No OAuth callback/code/token is handled by the frontend."""
import asyncio
import hashlib
import hmac
import json
import secrets
from urllib.parse import urlsplit
from typing import Annotated
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, StrictInt, StrictStr, ValidationError
from backend.paths import REPO_ROOT
from backend.publishing.publishing_routes import require_local_pack_request
from backend.publishing.publishing_pack import RevisionConflict
from backend.live.live_buffer import StorageFull
from backend.publishing.youtube_growth_auth import GrowthAuthError

TRUSTED_ORIGINS={f'http://{host}:{port}' for host in ('127.0.0.1','localhost') for port in (5173,5175,8000)}
COOKIE='openshorts_growth_owner'
class Payload(BaseModel):model_config={'extra':'forbid'}
class Empty(Payload):pass
class Connect(Payload):client_config:dict
class Confirm(Payload):channel_id:Annotated[StrictStr,Field(pattern=r'^UC[A-Za-z0-9_-]{22}$')]
class LinkedClip(Payload):
    job_id:Annotated[StrictStr,Field(pattern=r'^[a-f0-9-]{36}$')]
    clip_index:Annotated[StrictInt,Field(ge=0,le=199)]
    revision:Annotated[StrictStr,Field(pattern=r'^[a-f0-9]{32}$')]
class ExistingShort(Payload):
    url:Annotated[StrictStr,Field(max_length=1000)]
    topic:Annotated[StrictStr,Field(min_length=1,max_length=80)]
class Link(LinkedClip,ExistingShort):pass
class Unlink(Payload):video_id:Annotated[StrictStr,Field(pattern=r'^[A-Za-z0-9_-]{11}$')]
class ImportCSV(Payload):
    text:StrictStr
    columns:dict[str,StrictStr]
    metric:Annotated[StrictStr,Field(max_length=40)]
    timezone:Annotated[StrictStr,Field(max_length=80)]
class Preview(Payload):preview_id:Annotated[StrictStr,Field(pattern=r'^[a-f0-9]{32}$')]
class Schedule(LinkedClip):
    timezone:Annotated[StrictStr,Field(max_length=80)]
    slot:Annotated[StrictStr,Field(pattern=r'^(?:[01]\d|2[0-3]):[0-5]\d$')]
class Apply(Preview):revision:Annotated[StrictStr,Field(pattern=r'^[a-f0-9]{32}$')]
class Experiment(Payload):
    timezone:Annotated[StrictStr,Field(max_length=80)]
    slots:Annotated[list[StrictStr],Field(min_length=2,max_length=2)]
class Observation(Payload):
    text:Annotated[StrictStr,Field(min_length=1,max_length=2000)]
    start:Annotated[StrictStr,Field(pattern=r'^\d{4}-\d{2}-\d{2}$')]
    end:Annotated[StrictStr,Field(pattern=r'^\d{4}-\d{2}-\d{2}$')]
    timezone:Annotated[StrictStr,Field(max_length=80)]


def install_youtube_growth_routes(app,get_growth,verify_session):
    factory=get_growth
    def get_growth():
        try:return factory()
        except (ValueError,OSError):
            raise HTTPException(503,'YouTube Growth private storage needs attention. Check disk space, permissions and the private request ledger; do not reset quota. Saved clips are unchanged.') from None
    router=APIRouter(prefix='/api/youtube-growth')
    @app.middleware('http')
    async def private_growth_headers(request,call_next):
        response=await call_next(request)
        if request.url.path.startswith('/api/youtube-growth'):
            response.headers['Cache-Control']='no-store'
            response.headers['Referrer-Policy']='no-referrer'
            response.headers['X-Content-Type-Options']='nosniff'
        return response
    def guard(request,write=False):
        require_local_pack_request(request)
        origin=request.headers.get('origin')
        if not origin:
            try:
                referer=urlsplit(request.headers.get('referer',''))
                origin=f'{referer.scheme}://{referer.netloc}'
            except ValueError:origin=None
        if origin not in TRUSTED_ORIGINS:raise HTTPException(403,'Use the local OpenShorts website on its configured port, not another website or tunnel.')
        if write:verify_session(request)
    async def body(request,model,limit=16384):
        guard(request,True)
        if request.headers.get('content-type','').split(';')[0]!='application/json':raise HTTPException(415,'Use application/json.')
        raw=bytearray()
        length=request.headers.get('content-length')
        if length is None or not length.isdecimal():raise HTTPException(411,'A bounded Content-Length is required.')
        if int(length)>limit:raise HTTPException(413,'Request exceeds the safe input size limit.')
        async for block in request.stream():
            raw.extend(block)
            if len(raw)>limit:raise HTTPException(413,'Request exceeds the safe input size limit.')
        if len(raw)!=int(length):raise HTTPException(400,'Request length mismatch.')
        try:return model.model_validate(json.loads(raw))
        except (ValueError,TypeError,ValidationError):raise HTTPException(400,'Invalid input fields. Check the values and documented input format; no credential details are returned.') from None
    async def call(operation,*args,**kwargs):
        try:
            data=await asyncio.to_thread(operation,*args,**kwargs)
            return JSONResponse(data,headers={'Cache-Control':'no-store','Vary':'Origin'})
        except RevisionConflict as error:raise HTTPException(409,str(error)) from None
        except FileNotFoundError:raise HTTPException(404,'Saved clip or private growth data not found.') from None
        except StorageFull as error:raise HTTPException(413,str(error)) from None
        except (GrowthAuthError,ValueError) as error:raise HTTPException(400,str(error)) from None
        except KeyError:raise HTTPException(400,'Invalid timezone, saved evidence or private cache. Check setup and reload.') from None
        except OSError:raise HTTPException(507,'Unable to read or save private growth data. Check disk space and OS keyring; saved media is unchanged.') from None
    def owns_flow(request,connection):
        with connection.lock:
            if not connection.pending:return True
            expected=connection.pending.get('browser_owner_digest','')
            cookie=request.cookies.get(COOKIE,'')
            return bool(expected and cookie and hmac.compare_digest(expected,hashlib.sha256(cookie.encode()).hexdigest()))

    @router.get('/status')
    async def status(request:Request):
        guard(request);service=get_growth()
        response=await call(service.status)
        if not owns_flow(request,service.connection):
            data=json.loads(response.body);data.update(state='authorizing_other_session',channels=[],notice='Another browser started sign-in. Finish or cancel it there.')
            return JSONResponse(data,headers={'Cache-Control':'no-store','Vary':'Origin'})
        return response

    @router.post('/connect')
    async def connect(request:Request):
        payload=await body(request,Connect);service=get_growth();cookie=secrets.token_urlsafe(32)
        def begin():
            with service.connection.lock:
                data=service.connection.begin(payload.client_config)
                service.connection.pending['browser_owner_digest']=hashlib.sha256(cookie.encode()).hexdigest()
                return data
        response=await call(begin)
        response.set_cookie(COOKIE,cookie,max_age=300,httponly=True,samesite='strict',secure=False,path='/api/youtube-growth')
        return response

    @router.post('/confirm')
    async def confirm(request:Request):
        payload=await body(request,Confirm);service=get_growth()
        if not owns_flow(request,service.connection):raise HTTPException(403,'Confirm this sign-in in the browser that started it.')
        def run():
            service.connection.confirm(payload.channel_id)
            return service.status()  # Connected UI needs reports/links too, not only OAuth status.
        return await call(run)

    @router.post('/cancel')
    async def cancel(request:Request):
        await body(request,Empty);service=get_growth()
        if not owns_flow(request,service.connection):raise HTTPException(403,'Cancel this sign-in in the browser that started it.')
        def run():service.connection.cancel();return service.status()
        return await call(run)

    @router.post('/disconnect')
    async def disconnect(request:Request):
        await body(request,Empty);service=get_growth()
        if not owns_flow(request,service.connection):raise HTTPException(403,'Finish or cancel sign-in in its original browser first.')
        def run():service.previews.clear();service.connection.disconnect();return service.status()
        return await call(run)

    @router.post('/refresh')
    async def refresh(request:Request):
        await body(request,Empty);return await call(get_growth().refresh)
    @router.post('/link')
    async def link(request:Request):
        p=await body(request,Link);return await call(get_growth().link,p.job_id,p.clip_index,p.revision,p.url,p.topic)
    @router.post('/link-existing')
    async def link_existing(request:Request):
        guard(request,True);payload=await body(request,ExistingShort)
        return await call(get_growth().link_existing,payload.url,payload.topic)
    @router.post('/unlink')
    async def unlink(request:Request):
        p=await body(request,Unlink);return await call(get_growth().unlink,p.video_id)
    @router.get('/review/{job_id}/{index}')
    async def review(job_id:str,index:int,request:Request):
        guard(request);return await call(get_growth().review,job_id,index)
    @router.post('/import/preview')
    async def import_preview(request:Request):
        p=await body(request,ImportCSV,2_100_000);return await call(get_growth().preview_import,p.text,p.columns,p.metric,p.timezone)
    @router.post('/import/accept')
    async def import_accept(request:Request):
        p=await body(request,Preview);return await call(get_growth().accept_preview,p.preview_id)
    @router.post('/observation')
    async def observation(request:Request):
        p=await body(request,Observation);return await call(get_growth().manual_observation,p.text,p.start,p.end,p.timezone)
    @router.post('/experiment')
    async def experiment(request:Request):
        p=await body(request,Experiment);return await call(get_growth().configure_experiment,p.timezone,p.slots)
    @router.post('/schedule/preview')
    async def schedule_preview(request:Request):
        p=await body(request,Schedule);return await call(get_growth().preview_schedule,p.job_id,p.clip_index,p.revision,p.timezone,p.slot)
    @router.post('/schedule/apply')
    async def schedule_apply(request:Request):
        p=await body(request,Apply);return await call(get_growth().apply_schedule,p.preview_id,p.revision)
    @router.post('/cache/clear')
    async def clear_cache(request:Request):
        await body(request,Empty);return await call(get_growth().clear_cache)
    @router.get('/setup')
    async def setup(request:Request):
        guard(request)
        return PlainTextResponse((REPO_ROOT/'docs'/'youtube-growth.md').read_text(encoding='utf-8'),headers={'Cache-Control':'no-store'})
    app.include_router(router)
