"""Loopback/CSRF guarded live controls; no credential inputs or arbitrary capture sources."""
import re
from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import FileResponse,JSONResponse
from starlette.formparsers import MultiPartException
from backend.live.live_buffer import StorageFull
from backend.live.live_clipper import StartLive
from backend.publishing.publishing_routes import require_local_pack_request


class _LiveUploadBudget:
    """ASGI receive gate, before multipart parsing; no body buffering or private Request hooks."""
    def __init__(self,app,get_store,verify):
        self.app=app;self.get_store=get_store;self.verify=verify

    async def __call__(self,scope,receive,send):
        match=re.fullmatch(r'/api/generated/([a-f0-9-]{36})/clips/\d+/render',scope.get('path',''))
        if scope['type']!='http' or scope.get('method')!='POST' or not match:
            return await self.app(scope,receive,send)
        started=False;owned=None
        async def tracked_send(message):
            nonlocal started
            if message['type']=='http.response.start':started=True
            await send(message)
        try:
            store=self.get_store()
            owned=store.guard_live_write(match[1])
            if not owned:return await self.app(scope,receive,send)
            request=Request(scope);require_local_pack_request(request);self.verify(request)
            length=request.headers.get('content-length','')
            if not length.isdigit():raise HTTPException(411,'Live render uploads require a bounded Content-Length.')
            expected=int(length);received=0;complete=False
            async def bounded_receive():
                nonlocal received,complete
                message=await receive()
                if message['type']=='http.disconnect' and not complete:
                    raise MultiPartException('Live render upload disconnected; previous media retained.')
                if message['type']=='http.request':
                    received+=len(message.get('body',b''));complete=not message.get('more_body',False)
                    if received>expected or (complete and received!=expected):
                        # MultipartParser closes every spool on this exception before HTTP 400.
                        raise MultiPartException('Live render upload length mismatch; previous media retained.')
                return message
            with store.live_storage.reservation('scratch',expected):
                store.live_storage.check('saved',expected)
                await self.app(scope,bounded_receive,tracked_send)
        except HTTPException as error:
            if started or owned is False:raise
            await JSONResponse({'detail':error.detail},status_code=error.status_code)(scope,receive,send)
        except StorageFull as error:
            if started or owned is False:raise
            await JSONResponse({'detail':str(error)},status_code=413)(scope,receive,send)
        except (ValueError,OSError):
            if started or owned is False:raise
            await JSONResponse({'detail':'Live storage unavailable; previous media retained.'},status_code=409)(scope,receive,send)


def install_live_routes(app,get_manager,verify_session,get_store=None):
    if get_store is not None:
        app.add_middleware(_LiveUploadBudget,get_store=get_store,verify=verify_session)
    router=APIRouter(prefix='/api/live')
    def guard(request,write=False):
        require_local_pack_request(request)
        if write:verify_session(request)
    @router.get('')
    def status(request:Request):
        guard(request)
        try:return get_manager().snapshot()
        except (ValueError,OSError):raise HTTPException(409,'Live storage is unavailable or unsafe. Existing files were not removed.') from None
    @router.post('/start')
    def start(body:StartLive,request:Request):
        guard(request,True)
        try:return get_manager().start(body)
        except (ValueError,OSError) as error:raise HTTPException(409,str(error) if isinstance(error,ValueError) else 'Live storage unavailable.') from None
    @router.post('/stop')
    def stop(request:Request):
        guard(request,True);return get_manager().stop()
    @router.get('/highlights/{filename}')
    def highlight(filename:str,request:Request):
        guard(request)
        if not re.fullmatch(r'[a-f0-9]{32}\.mp4',filename):raise HTTPException(404,'Selected highlight not found')
        manager=get_manager();folder=manager.storage.root/'highlights';path=folder/filename
        if folder.is_symlink() or path.is_symlink() or not path.is_file():raise HTTPException(404,'Selected highlight not found')
        return FileResponse(path,media_type='video/mp4',filename=filename)
    app.include_router(router)
