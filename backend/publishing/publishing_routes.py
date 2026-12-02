"""Local-only publishing drafts; paid previews require explicit approval, never publication."""
import asyncio
import os
import json
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Dict, Literal, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StrictStr, StrictBool
from backend.publishing.publishing_pack import RevisionConflict, CaptionExportBusy, details_text
from backend.replay.youtube_auth import local_browser_request
from backend.live.live_buffer import StorageFull


def local_pack_request(request):
    headers = dict(request.headers)
    if not headers.get('origin') and headers.get('referer'):
        try:
            ref = urllib.parse.urlsplit(headers.get('referer', ''))
            headers['origin'] = f'{ref.scheme}://{ref.netloc}'
        except ValueError:
            return False
    return local_browser_request(request.client.host if request.client else None, headers)


def require_local_pack_request(request):
    if not local_pack_request(request):
        raise HTTPException(403, 'Publishing packs are private to this local application. Use the loopback website, without a public proxy or tunnel.')


class DetailsEdit(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')
    changes: Dict[str, StrictStr]


class MetadataPreview(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')
    mode: Literal['saved_evidence', 'paid'] = 'saved_evidence'
    confirmed_paid: StrictBool = False
    request_id: Optional[str] = Field(default=None, pattern=r'^[a-f0-9]{32}$')


class MetadataApply(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')


class HashtagRefresh(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')


class HashtagApply(HashtagRefresh):
    suggestion_id: str = Field(pattern=r'^[a-f0-9]{64}$')


class CaptionExport(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')
    status: Literal['rendering', 'failed']


class FinishedEnhancement(BaseModel):
    model_config = {'extra': 'forbid'}
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')
    mode: Literal['lanczos', 'realesrgan', 'realesrgan_crisp']
    confirmed: StrictBool


def install_publishing_routes(app, get_store, restore_job, verify_session, get_enricher=None,
                              get_hashtag_research=None):
    router = APIRouter(prefix='/api/generated')

    def guard(request, write=False):
        require_local_pack_request(request)
        if write:
            verify_session(request)

    def load(job_id):
        try:
            store=get_store()
            lease=getattr(store,'media_lease',None)
            if lease:lease(job_id)
            return store.load(job_id)
        except (FileNotFoundError, ValueError, OSError):
            raise HTTPException(404, 'Publishing pack not found') from None

    @router.get('')
    async def history(request: Request):
        guard(request)
        return {'jobs': get_store().list()}

    @router.get('/{job_id}')
    async def get_pack(job_id: str, request: Request):
        guard(request)
        pack = load(job_id)
        restore_job(job_id, pack)
        return pack

    @router.get('/{job_id}/details.txt')
    async def download_details(job_id: str, request: Request):
        from fastapi.responses import Response
        guard(request)
        pack = load(job_id)
        # Derive from the authoritative manifest, including after interrupted convenience-text writes.
        return Response(details_text(pack), media_type='text/plain; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="YOUTUBE_UPLOAD_DETAILS.txt"',
                                 'Cache-Control': 'no-store'})

    @router.get('/{job_id}/clips/{filename}/info')
    async def media_info(job_id: str, filename: str, request: Request):
        from backend.editing.native_quality import probe_media
        guard(request)
        try:
            path = get_store().media_path(job_id, filename)
            info = await asyncio.to_thread(probe_media, path)
            for clip in load(job_id)['clips']:
                versions = clip.get('clean_versions') or {}
                if filename in (clip['filename'], clip['original_filename'], clip.get('base_filename')) or filename in versions or filename in versions.values():
                    info['branding'] = clip.get('branding')
                    if filename in versions:
                        info['clean_video_url'] = f'/api/generated/{job_id}/clips/{versions[filename]}'
                    break
            return info
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, StopIteration):
            raise HTTPException(404, 'Clip metadata unavailable') from None

    @router.get('/{job_id}/clips/{filename}')
    async def get_media(job_id: str, filename: str, request: Request):
        guard(request)
        try:
            store=get_store()
            lease=getattr(store,'media_lease',None)
            if lease:lease(job_id)
            path = store.media_path(job_id, filename)
        except (OSError, ValueError):
            raise HTTPException(404, 'Clip not found') from None
        return FileResponse(path, media_type='video/mp4')

    @router.patch('/{job_id}/clips/{clip_index}/details')
    async def edit_details(job_id: str, clip_index: int, body: DetailsEdit, request: Request):
        guard(request, write=True)
        load(job_id)
        try:
            pack = await asyncio.to_thread(get_store().update, job_id, clip_index, body.changes, body.revision)
            restore_job(job_id, pack)
            return pack
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError:
            raise HTTPException(507, 'Unable to save details. Previous revisions and videos are retained.') from None

    def research_service():
        if get_hashtag_research is None:
            raise HTTPException(503, 'Hashtag research unavailable. Saved metadata is unchanged.')
        return get_hashtag_research()

    @router.get('/{job_id}/hashtags')
    async def hashtag_status(job_id: str, request: Request):
        guard(request)
        # Read-only: opening an existing pack never consumes API quota or edits it.
        result = await asyncio.to_thread(research_service().status, load(job_id))
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @router.post('/{job_id}/hashtags/refresh')
    async def refresh_hashtags(job_id: str, body: HashtagRefresh, request: Request):
        guard(request, write=True)
        pack = load(job_id)
        if pack['revision'] != body.revision:
            raise HTTPException(409, 'Details changed elsewhere. Reload before refreshing suggestions.')
        result = await asyncio.to_thread(research_service().research, pack, True)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @router.post('/{job_id}/clips/{clip_index}/hashtags/apply')
    async def apply_hashtags(job_id: str, clip_index: int, body: HashtagApply, request: Request):
        guard(request, write=True)
        current = load(job_id)
        if current['revision'] != body.revision:
            raise HTTPException(409, 'Details changed elsewhere. Reload before accepting suggestions.')
        # Recompute from the current cache, not browser-supplied text. Expiry or a
        # concurrent research refresh invalidates the proposal, as do metadata edits.
        proposal = await asyncio.to_thread(research_service().status, current)
        if proposal['suggestion_id'] != body.suggestion_id:
            raise HTTPException(409, 'Research changed or expired. Reload suggestions before applying.')
        try:
            pack = await asyncio.to_thread(get_store().accept_hashtags, job_id, clip_index, body.revision, proposal)
            restore_job(job_id, pack)
            return pack
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except ValueError:
            raise HTTPException(400, 'Unable to validate hashtag suggestions. No details changed.') from None
        except OSError:
            raise HTTPException(507, 'Unable to save suggestions. Previous revisions and videos are retained.') from None

    @router.post('/{job_id}/metadata/preview')
    async def preview_metadata(job_id: str, body: MetadataPreview, request: Request):
        guard(request, write=True)
        pack = load(job_id)
        if body.revision != pack['revision']:
            raise HTTPException(409, 'Details changed elsewhere. Reload before generating a preview.')
        enrich = None
        if body.mode == 'paid':
            if not body.confirmed_paid or not body.request_id:
                raise HTTPException(400, 'Explicit confirmation of one paid Gemini request is required.')
            if get_enricher is None:
                raise HTTPException(503, 'Paid analysis is unavailable.')
            enrich = get_enricher(job_id, request, pack)
        try:
            return await asyncio.to_thread(get_store().preview_metadata, job_id, body.revision,
                                           enrich, body.request_id, body.confirmed_paid)
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except ValueError:
            raise HTTPException(400, 'Unable to validate publishing evidence. No details were changed.') from None
        except OSError:
            raise HTTPException(507, 'Unable to save preview. Videos and saved details are retained; no automatic retry.') from None
        except Exception:
            raise HTTPException(502, 'Analysis failed. No automatic retry; the approved attempt may have incurred a charge. Saved details and videos are unchanged.') from None

    @router.post('/{job_id}/metadata/apply')
    async def apply_metadata(job_id: str, body: MetadataApply, request: Request):
        guard(request, write=True)
        load(job_id)
        try:
            pack = await asyncio.to_thread(get_store().apply_metadata_preview, job_id, body.preview_id, body.revision)
            restore_job(job_id, pack)
            return pack
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except (ValueError, FileNotFoundError):
            raise HTTPException(400, 'Preview unavailable. Generate a new preview first.') from None
        except OSError:
            raise HTTPException(507, 'Unable to apply preview. Previous revisions and videos are retained.') from None

    @router.post('/{job_id}/clips/{clip_index}/enhance')
    async def enhance_clip(job_id: str, clip_index: int, body: FinishedEnhancement, request: Request):
        from backend.editing.finished_enhancement import enhance_finished, ENHANCEMENT_LOCK
        guard(request, write=True)
        if not body.confirmed:
            raise HTTPException(400, 'Confirm you finished edits/subtitles and want a separate enhanced variant.')
        pack = load(job_id)
        if pack['revision'] != body.revision:
            raise HTTPException(409, 'Pack changed. Reload before enhancing.')
        clip = next((c for c in pack['clips'] if c['index'] == clip_index), None)
        if clip is None:
            raise HTTPException(404, 'Clip not found')
        if get_store().guard_live_write(job_id):
            raise HTTPException(409, 'Enhancement is unavailable for live-owned packs: this encoder does not enforce their strict byte ceiling. Original and previous variants retained. Other saved-pack enhancement is unchanged.')
        if not ENHANCEMENT_LOCK.acquire(blocking=False):
            raise HTTPException(409, 'Another local enhancement is running. Existing videos are unchanged.')
        try:
            source_name = (clip.get('clean_versions') or {}).get(clip['filename'], clip['filename'])
            source = get_store().media_path(job_id, source_name)
            with tempfile.TemporaryDirectory(prefix='.enhance-', dir=pack['folder']) as directory:
                destination = Path(directory) / 'enhanced.mp4'
                result = await asyncio.to_thread(enhance_finished, source, destination, body.mode, clip.get('branding'))
                updated = await asyncio.to_thread(get_store().save_render, job_id, clip_index, destination,
                                                 clean_source=result['clean'], revision=body.revision, variant=result['report'])
            restore_job(job_id, updated)
            return updated
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except (ValueError, OSError, subprocess.SubprocessError):
            raise HTTPException(400, 'Enhancement unavailable or export failed. Original and previous variants are retained; no automatic fallback or retry.') from None
        finally:
            ENHANCEMENT_LOCK.release()

    @router.post('/{job_id}/clips/{clip_index}/caption-export')
    async def caption_export(job_id: str, clip_index: int, body: CaptionExport, request: Request):
        guard(request, write=True)
        try:
            pack = await asyncio.to_thread(get_store().caption_export, job_id, clip_index, body.revision, body.status)
            return pack
        except CaptionExportBusy as error:
            raise HTTPException(423, str(error)) from None
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except StorageFull as error:
            raise HTTPException(413, str(error)) from None
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, 'Caption draft not found') from None
        except OSError:
            raise HTTPException(507, 'Unable to save caption export state. Previous media retained.') from None

    @router.post('/{job_id}/clips/{clip_index}/render')
    async def save_render(job_id: str, clip_index: int, request: Request,
                          file: UploadFile = File(...), layers: str = Form('{}'),
                          clean_file: Optional[UploadFile] = File(None), revision: Optional[str] = Form(None)):
        guard(request, write=True)
        pack = load(job_id)
        if revision is not None and revision != pack['revision']:
            raise HTTPException(409, 'Pack changed during export. Previous versions retained; reload before retrying.')
        if not any(c['index'] == clip_index for c in pack['clips']):
            raise HTTPException(404, 'Clip not found')
        try:
            if len(layers) > 1024 * 1024:
                raise ValueError('Render layer data too large')
            layer_data = json.loads(layers)
            json.dumps(layer_data, allow_nan=False)
            if not isinstance(layer_data, dict) or set(layer_data) - {'subtitles', 'hook', 'effects', 'branding'}:
                raise ValueError('Invalid render layers')
        except (ValueError, TypeError):
            raise HTTPException(400, 'Invalid render layer data') from None
        temporary = []
        async def receive(upload):
            fd, name = tempfile.mkstemp(prefix='.upload-', suffix='.mp4', dir=pack['folder'])
            temporary.append(name)
            size = 0
            with os.fdopen(fd, 'wb') as stream:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > 2 * 1024 ** 3:
                        raise HTTPException(413, 'Rendered MP4 exceeds the 2GB limit')
                    store=get_store()
                    with store.lock:
                        store.guard_live_write(job_id, len(chunk))
                        stream.write(chunk)
                        stream.flush() # Make buffered bytes visible to the shared saved-budget accounting.
            return name
        try:
            name = await receive(file)
            clean_name = await receive(clean_file) if clean_file else None
            from backend.editing.native_quality import remux_original_audio
            current = next(c for c in pack['clips'] if c['index'] == clip_index)
            original = get_store().media_path(job_id, current.get('base_filename', current['original_filename']))
            for incoming in (name, clean_name):
                if incoming is None:
                    continue
                fd, remuxed = tempfile.mkstemp(prefix='.audio-', suffix='.mp4', dir=pack['folder'])
                os.close(fd)
                temporary.append(remuxed)
                store=get_store()
                live=store.guard_live_write(job_id, Path(incoming).stat().st_size + original.stat().st_size + 1_000_000)
                def restore_audio():
                    if live:
                        from backend.live.live_capture import bounded_process
                        Path(remuxed).unlink() # Remove only our exclusive empty mkstemp placeholder.
                        with store.live_storage.writer(remuxed,'saved') as writer:
                            remux_original_audio(incoming,original,remuxed,
                                                 pipe_runner=lambda command:bounded_process(command,writer.write,timeout=180))
                    else:remux_original_audio(incoming,original,remuxed)
                await asyncio.to_thread(restore_audio)
                with store.lock:os.replace(remuxed, incoming)
            pack = await asyncio.to_thread(get_store().save_render, job_id, clip_index, name, layer_data, clean_name, pack['revision'])
            restore_job(job_id, pack)
            clip = next(c for c in pack['clips'] if c['index'] == clip_index)
            return {'video_url': f"/api/generated/{job_id}/clips/{clip['filename']}", 'pack': pack}
        except RevisionConflict as error:
            raise HTTPException(409, str(error)) from None
        except StorageFull as error:
            raise HTTPException(413, str(error)) from None
        except (ValueError, subprocess.SubprocessError):
            raise HTTPException(400, 'A finished MP4 with original dimensions, FPS and compatible audio timing is required. Previous versions retained.') from None
        except OSError:
            raise HTTPException(507, 'Unable to save rendered video. Previous videos are retained; download your browser render before leaving.') from None
        finally:
            for name in temporary:
                Path(name).unlink(missing_ok=True)
            await file.close()
            if clean_file:
                await clean_file.close()

    @router.post('/{job_id}/open-folder')
    async def open_folder(job_id: str, request: Request):
        guard(request, write=True)
        folder = load(job_id)['folder']
        if sys.platform == 'darwin':
            command = ['open', folder]
        elif sys.platform.startswith('linux') and (os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY')):
            command = ['xdg-open', folder]
        else:
            raise HTTPException(409, 'Opening folders is unavailable on this server. Use the displayed local path.')
        try:
            subprocess.Popen(command, shell=False, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise HTTPException(503, 'Unable to request the local file manager') from None
        return {'requested': True, 'folder': folder}

    app.include_router(router)
