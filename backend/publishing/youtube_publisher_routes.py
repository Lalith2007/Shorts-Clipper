"""Loopback-only publisher API. No Google write can start without a frozen batch approval."""
import asyncio
import hashlib
import hmac
import json
from backend.paths import REPO_ROOT
import secrets
import sqlite3
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from backend.publishing.publishing_routes import require_local_pack_request
from backend.publishing.youtube_growth_routes import TRUSTED_ORIGINS
from backend.publishing.youtube_growth_auth import GrowthAuthError
from backend.publishing.youtube_publisher import PublisherError

COOKIE='openshorts_publisher_owner'

class Strict(BaseModel):model_config=ConfigDict(extra='forbid',strict=True)
class Empty(Strict):pass
class Connect(Strict):client_config:dict
class Confirm(Strict):channel_id:str=Field(min_length=24,max_length=24)
class PreparePack(Strict):
    job_id:str=Field(min_length=36,max_length=36)
class Prepare(PreparePack):
    clip_index:int=Field(ge=0,lt=200)
class Draft(Strict):
    id:str=Field(min_length=32,max_length=32)
    version:int=Field(ge=1)
class Edit(Draft):changes:dict
class ManualDisclosure(Draft):
    video_id:str=Field(pattern=r'^[A-Za-z0-9_-]{11}$')
    sha256:str=Field(pattern=r'^[a-f0-9]{64}$')
    value:bool
    evidence_reference:str=Field(min_length=1,max_length=500)
    evidence_sha256:str=Field(pattern=r'^[a-f0-9]{64}$')
    reviewer:str=Field(min_length=1,max_length=100)
    confirmation:str=Field(max_length=100)
class Research(Draft):refresh:bool=False
class Tags(Draft):tags:list[str]=Field(max_length=5)
class Preview(Strict):
    ids:list[str]=Field(min_length=1,max_length=50)
    mode:str
    visibility:str|None=None
    posts_per_day:int=Field(default=1,ge=1,le=2)
    lead_minutes:int=Field(default=120,ge=120,le=10080)
class BatchPlan(Preview):
    batch_versions:dict[str,int]=Field(min_length=1,max_length=50)
    unanswered:dict[str,bool]=Field(default_factory=dict,max_length=3)
    omit_draft_dates:bool=False
    replan_draft_dates:bool=False

class StandingPolicy(Strict):
    channel_id:str=Field(min_length=24,max_length=24)
    posts_per_day:int=Field(default=1,ge=1,le=2)
    horizon_days:int=Field(default=3,ge=2,le=3)
    lead_minutes:int=Field(default=120,ge=120,le=10080)
    experiment:bool=False
    analytics:bool=False
    cleanup:bool=False
    cleanup_delay_minutes:int=Field(default=15,ge=5,le=1440)
    consent:bool
    visibility:str
    confirmation:str=Field(max_length=100)
class Clearance(Strict):
    id:str=Field(min_length=32,max_length=32)
    fingerprint:str=Field(min_length=64,max_length=64)
    checks:dict

class Resume(Strict):
    version:int=Field(ge=1)
    confirmation:str=Field(max_length=100)
class ClearWebsiteHistory(Strict):
    confirm:bool
class KeepLocal(Strict):
    id:str=Field(min_length=32,max_length=32)
    keep:bool
class Lease(Strict):
    job_id:str=Field(min_length=36,max_length=36)

class PreviewRef(Strict):
    preview_id:str=Field(min_length=1,max_length=100)

class AuthorizeSelection(PreviewRef):
    channel_id:str=Field(min_length=24,max_length=24)
    ids:list[str]=Field(min_length=1,max_length=50)
    declare:bool

class Approval(PreviewRef):
    confirmation:str=Field(max_length=100)


def install_youtube_publisher_routes(app,get_service,verify_session):
    router=APIRouter(prefix='/api/youtube-publisher')
    @app.middleware('http')
    async def private_headers(request,call_next):
        response=await call_next(request)
        if request.url.path.startswith('/api/youtube-publisher'):
            response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff'})
        return response
    def service():
        try:return get_service()
        except (OSError,ValueError,sqlite3.Error):raise HTTPException(503,'Publisher private ledger/storage needs attention. Preserve the ledger; no upload was started by this request.') from None
    def guard(request,write=False):
        require_local_pack_request(request)
        origin=request.headers.get('origin')
        if not origin:
            try:
                p=urlsplit(request.headers.get('referer',''));origin=f'{p.scheme}://{p.netloc}'
            except ValueError:origin=None
        if origin not in TRUSTED_ORIGINS:raise HTTPException(403,'Use the local OpenShorts website, not a tunnel or third-party website.')
        if write:verify_session(request)
    async def body(request,model):
        guard(request,True)
        length=request.headers.get('content-length','')
        if not length.isdecimal():raise HTTPException(411,'A bounded Content-Length is required.')
        if int(length)>32768:raise HTTPException(413,'Publisher request exceeds 32 KB.')
        if request.headers.get('content-type','').split(';')[0]!='application/json':raise HTTPException(415,'Use application/json.')
        raw=bytearray()
        async for block in request.stream():
            raw.extend(block)
            if len(raw)>32768:raise HTTPException(413,'Publisher request exceeds 32 KB.')
        if len(raw)!=int(length):raise HTTPException(400,'Request length mismatch.')
        try:return model.model_validate(json.loads(raw))
        except (ValueError,TypeError,ValidationError):raise HTTPException(400,'Invalid publisher input. Check required fields; no secrets are returned.') from None
    async def call(operation,*args,**kwargs):
        try:return JSONResponse(await asyncio.to_thread(operation,*args,**kwargs),headers={'Cache-Control':'no-store','Vary':'Origin'})
        except (PublisherError,GrowthAuthError,ValueError) as error:raise HTTPException(400,str(error)) from None
        except (KeyError,TypeError):raise HTTPException(400,'Invalid publisher data. Reload the draft and inspect the original pack.') from None
        except (OSError,sqlite3.Error):raise HTTPException(507,'Publisher ledger/keyring/storage unavailable. Preserve history; do not retry a new upload.') from None
        except Exception:raise HTTPException(503,'Publisher request unavailable. No credential or session details were logged. Inspect the saved queue before retrying.') from None
    def owns(request,connection):
        with connection.lock:
            if not getattr(connection,'pending',None):return True
            cookie=request.cookies.get(COOKIE,'');expected=connection.pending.get('browser_owner_digest','')
            return bool(cookie and expected and hmac.compare_digest(expected,hashlib.sha256(cookie.encode()).hexdigest()))

    @router.get('/status')
    async def status(request:Request):
        guard(request);s=service()
        def get():
            result=s.status()
            if not owns(request,s.connection):result.update(state='authorizing_other_session',channels=[],notice='Complete sign-in in the browser that started it.')
            return result
        return await call(get)
    @router.get('/scheduled-review/{key}')
    async def scheduled_review(request:Request,key:str):
        guard(request);return await call(service().scheduled_review,key)
    @router.get('/manager')
    async def manager_status(request:Request):
        guard(request);return await call(service().manager.status)
    @router.post('/manager/policy')
    async def manager_policy(request:Request):
        p=await body(request,StandingPolicy);return await call(service().manager.configure,p.model_dump())
    @router.post('/manager/pause')
    async def manager_pause(request:Request):
        await body(request,Empty);return await call(service().manager.pause)
    @router.get('/manager/ledger')
    async def ledger(request:Request,limit:int=20,offset:int=0,q:str='',status:str='All',order:str='history'):
        guard(request);return await call(service().manager.ledger,limit=limit,offset=offset,query=q,status=status,order=order)
    @router.post('/manager/ledger/clear')
    async def clear_website_history(request:Request):
        p=await body(request,ClearWebsiteHistory);return await call(service().manager.clear_website_history,p.confirm)
    @router.get('/manager/ledger.csv')
    async def ledger_csv(request:Request):
        guard(request)
        text=await asyncio.to_thread(service().manager.export_csv)
        return Response(text,media_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="OpenShorts-upload-ledger.csv"','Cache-Control':'no-store'})
    @router.get('/manager/thumbnail/{key}')
    async def thumbnail(key:str,request:Request):
        guard(request)
        if len(key)!=32 or any(c not in '0123456789abcdef' for c in key):raise HTTPException(404,'Thumbnail unavailable.')
        try:
            image=await asyncio.to_thread(service().manager.thumbnail,key)
            return Response(image,media_type='image/jpeg')
        except Exception:
            return Response('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="214"><rect width="120" height="214" fill="#18181b"/><text x="60" y="105" text-anchor="middle" fill="#a1a1aa" font-size="11">No preview</text></svg>',media_type='image/svg+xml')
    @router.post('/manager/resume')
    async def manager_resume(request:Request):
        p=await body(request,Resume);return await call(service().manager.resume,p.version,p.confirmation)
    @router.post('/manager/keep-local')
    async def keep_local(request:Request):
        p=await body(request,KeepLocal);return await call(service().manager.keep_local,p.id,p.keep)
    @router.post('/manager/lease')
    async def media_lease(request:Request):
        p=await body(request,Lease);return await call(service().manager.lease,p.job_id)
    @router.post('/manager/clearance')
    async def manager_clearance(request:Request):
        p=await body(request,Clearance);return await call(service().manager.clear_clip,p.id,p.fingerprint,p.checks)

    @router.get('/catalog')
    async def catalog(request:Request):guard(request);return await call(service().discover)
    @router.get('/setup')
    async def setup(request:Request):
        guard(request)
        return PlainTextResponse((REPO_ROOT/'docs'/'youtube-publisher.md').read_text(encoding='utf-8'),
                                 headers={'Cache-Control':'no-store'})
    @router.post('/connect')
    async def connect(request:Request):
        p=await body(request,Connect);s=service();cookie=secrets.token_urlsafe(32)
        def begin():
            with s.connection.lock:
                result=s.connection.begin(p.client_config);s.connection.pending['browser_owner_digest']=hashlib.sha256(cookie.encode()).hexdigest();return result
        response=await call(begin)
        response.set_cookie(COOKIE,cookie,max_age=300,httponly=True,samesite='strict',path='/api/youtube-publisher')
        return response
    @router.post('/confirm')
    async def confirm(request:Request):
        p=await body(request,Confirm);s=service()
        if not owns(request,s.connection):raise HTTPException(403,'Confirm in the browser that started publisher consent.')
        def run():s.connection.confirm(p.channel_id);return s.status()
        return await call(run)
    @router.post('/cancel')
    async def cancel(request:Request):
        await body(request,Empty);s=service()
        if not owns(request,s.connection):raise HTTPException(403,'Cancel in the browser that started publisher consent.')
        def run():s.connection.cancel();return s.status()
        return await call(run)
    @router.post('/disconnect')
    async def disconnect(request:Request):
        await body(request,Empty);s=service()
        if not owns(request,s.connection):raise HTTPException(403,'Finish or cancel publisher consent in its original browser.')
        def run():
            with s.connection.lock:
                s.manager.pause()
                s.connection.disconnect()
                with s.db(True) as db:
                    for record in db.execute("SELECT * FROM drafts WHERE state='approved'").fetchall():
                        row=s.unpack(record)
                        if not row['intent_at']:
                            row.update(state='draft',approval=None,version=row['version']+1,notice='Publisher disconnected. A new batch approval is required.')
                            db.execute('DELETE FROM reservations WHERE draft=?',(row['id'],));s.save(db,row)
            return s.status()
        return await call(run)
    @router.post('/prepare')
    async def prepare(request:Request):
        p=await body(request,Prepare);return await call(service().prepare,p.job_id,p.clip_index)
    @router.post('/prepare-pack')
    async def prepare_pack(request:Request):
        p=await body(request,PreparePack);return await call(service().prepare_pack,p.job_id)
    @router.post('/edit')
    async def edit(request:Request):
        p=await body(request,Edit);return await call(service().edit,p.id,p.version,p.changes)
    @router.post('/manual-disclosure')
    async def manual_disclosure(request:Request):
        p=await body(request,ManualDisclosure)
        return await call(service().record_manual_disclosure,key=p.id,**p.model_dump(exclude={'id'}))
    @router.post('/remove')
    async def remove(request:Request):
        p=await body(request,Draft);return await call(service().remove,p.id,p.version)
    @router.post('/research')
    async def research(request:Request):
        p=await body(request,Research);return await call(service().hashtags,p.id,p.version,p.refresh)
    @router.post('/hashtags/accept')
    async def accept_tags(request:Request):
        p=await body(request,Tags);return await call(service().accept_hashtags,p.id,p.version,p.tags)
    @router.post('/preview')
    async def preview(request:Request):
        p=await body(request,Preview);return await call(service().preview,p.ids,mode=p.mode,visibility=p.visibility,posts_per_day=p.posts_per_day,lead_minutes=p.lead_minutes)
    @router.post('/batch/plan')
    async def batch_plan(request:Request):
        p=await body(request,BatchPlan);return await call(service().preview,p.ids,mode=p.mode,visibility=p.visibility,posts_per_day=p.posts_per_day,lead_minutes=p.lead_minutes,batch_versions=p.batch_versions,unanswered=p.unanswered,omit_draft_dates=p.omit_draft_dates,replan_draft_dates=p.replan_draft_dates)
    @router.post('/batch/authorize')
    async def authorize_selection(request:Request):
        p=await body(request,AuthorizeSelection);return await call(service().approve_selection,p.preview_id,p.channel_id,p.ids,p.declare)
    @router.post('/preview/discard')
    async def discard_preview(request:Request):
        p=await body(request,PreviewRef);return await call(service().discard_preview,p.preview_id)
    @router.post('/approve')
    async def approve(request:Request):
        p=await body(request,Approval);return await call(service().approve,p.preview_id,p.confirmation)
    app.include_router(router)
