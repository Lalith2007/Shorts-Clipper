import os
import sys
import uuid
import subprocess
import threading
import json
import shutil
import glob
import time
import asyncio
import secrets
import re
import urllib.parse
from dotenv import load_dotenv
from backend.replay.youtube_auth import (
    YouTubeDownloadError, validate_youtube_url, browser_cookie_source,
    browser_auth_enabled, local_browser_request,
)
from typing import Dict, Optional, List
from contextlib import asynccontextmanager
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Header, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from pathlib import Path
from functools import partial
from backend.publishing.publishing_pack import PublishingStore
from backend.publishing.publishing_analysis import enrich_publishing_batch
from backend.publishing.hashtag_research import HashtagResearch
from backend.publishing.publishing_routes import install_publishing_routes, require_local_pack_request, local_pack_request
from backend.integrations.s3_uploader import upload_job_artifacts, upload_actor_to_s3, list_actor_gallery, upload_video_to_gallery, list_video_gallery
from backend.integrations.distribution_bridge import (
    scan_openshorts_outputs,
    log_candidates_to_autoshorts_history,
    execute_autoshorts_publish,
    default_approval_store,
    DEFAULT_TIMEZONE,
    SUPPORTED_PLATFORMS,
    RetentionManager,
)

from backend.paths import REPO_ROOT

load_dotenv(REPO_ROOT / '.env')

# Constants
UPLOAD_DIR = "uploads"
OUTPUT_DIR = "output"
ARCHIVE_DIR = os.path.join(OUTPUT_DIR, "archive")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(ARCHIVE_DIR, exist_ok=True)

# Configuration
# Default to 1 if not set, but user can set higher for powerful servers
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "5"))
MAX_FILE_SIZE_MB = 2048  # 2GB limit
# Default retention >= 24 hours (86400 seconds)
JOB_RETENTION_SECONDS = int(os.environ.get("JOB_RETENTION_SECONDS", str(24 * 3600)))
DISABLE_YOUTUBE_URL = os.environ.get("DISABLE_YOUTUBE_URL", "false").lower() in ("1", "true", "yes")
# Separate from public distribution tokens; never persisted or forwarded to workers.
YOUTUBE_AUTH_TOKEN = secrets.token_urlsafe(32)


def youtube_local_request(request: Request) -> bool:
    headers = dict(request.headers)
    # Same-origin browser GETs commonly omit Origin but include Referer.
    if request.method == 'GET' and not headers.get('origin'):
        try:
            ref = urllib.parse.urlsplit(headers.get('referer', ''))
        except ValueError:
            return False
        headers['origin'] = f'{ref.scheme}://{ref.netloc}'
    return browser_auth_enabled() and local_browser_request(
        request.client.host if request.client else None, headers)


def validate_browser_consent(request: Request, mode: str, profile: Optional[str]):
    if mode == 'off':
        return
    if mode != 'brave':
        raise HTTPException(400, 'YouTube Authentication must be Off or Brave (Local).')
    token = request.headers.get('X-YouTube-Auth', '')
    if not youtube_local_request(request) or not secrets.compare_digest(token.encode('utf-8'), YOUTUBE_AUTH_TOKEN.encode('utf-8')):
        raise HTTPException(403, 'Brave authentication is local-only. Enable OPENSHORTS_LOCAL_YOUTUBE_AUTH=1, use localhost with a loopback-only backend/dashboard, then reload the page and explicitly select Brave (Local). Remote/proxied non-local clients are denied.')
    try:
        browser_cookie_source(mode, profile)  # Check directory only; no cookie values read here.
    except YouTubeDownloadError as error:
        raise HTTPException(400, str(error)) from None

# Retention Manager
retention_manager = RetentionManager(
    output_dir=OUTPUT_DIR,
    archive_dir=ARCHIVE_DIR,
    approval_store=default_approval_store,
    retention_seconds=JOB_RETENTION_SECONDS
)

# Application State
job_queue = asyncio.Queue()
jobs: Dict[str, Dict] = {}
generation_tasks = set()
publishing_store = PublishingStore(REPO_ROOT / 'generated',
                                  output_root=os.getenv('OPENSHORTS_OUTPUT_ROOT') or REPO_ROOT / 'generated')
hashtag_research = HashtagResearch(publishing_store.root / '.hashtag-research')


def pack_result(pack):
    metadata_path = Path(pack['folder']) / 'source_metadata.json'
    data = json.loads(metadata_path.read_text(encoding='utf-8')) if metadata_path.is_file() else {}
    originals = data.get('shorts', [])
    clips = []
    for saved in pack['clips']:
        index = saved['index']
        clip = dict(originals[index]) if index < len(originals) else {}
        clip.update(start=saved['start'], end=saved['end'], source_index=index,
                    video_url=f"/api/generated/{pack['job_id']}/clips/{saved['filename']}",
                    original_video_url=f"/api/generated/{pack['job_id']}/clips/{saved.get('base_filename', saved['original_filename'])}",
                    render_layers=saved.get('render_layers'), youtube_details=saved['details'], media=saved.get('media'),
                    branding=saved.get('branding'), source_quality=pack.get('source_quality'))
        clips.append(clip)
    return {'clips': clips, 'cost_analysis': data.get('cost_analysis'),
            'publishing_pack': {key: pack[key] for key in ('job_id', 'folder', 'revision', 'warnings')},
            **{key: data[key] for key in ('analysis_provider', 'analysis_model', 'analysis_notice', 'is_heuristic', 'requires_review') if key in data}}


def restore_generated_job(job_id, pack=None):
    pack = pack or publishing_store.load(job_id)
    previous = jobs.get(job_id, {})
    # Retain live worker/log state, but use durable media as the editing workspace.
    jobs[job_id] = {**previous, 'status': previous.get('status', 'completed'),
                    'logs': previous.get('logs', ['Restored persistent publishing pack.']),
                    'output_dir': pack['folder'], 'result': pack_result(pack)}
    return jobs[job_id]


def job_workdir(job_id):
    return jobs.get(job_id, {}).get('output_dir') or os.path.join(OUTPUT_DIR, job_id)


def persist_legacy_render(job_id, clip_index, output_path):
    try:
        publishing_store.load(job_id)
    except (OSError, ValueError):
        return f'/videos/{job_id}/{os.path.basename(output_path)}'
    current = next(c for c in publishing_store.load(job_id)['clips'] if c['index'] == clip_index)
    clean_output = None
    if (current.get('branding') or {}).get('enabled'):
        clean_output = output_path
        branded = str(Path(output_path).with_name(Path(output_path).stem + '_branded.mp4'))
        brand_export(output_path, branded, current['branding'])
        output_path = branded
    pack = publishing_store.save_render(job_id, clip_index, output_path, clean_source=clean_output)
    restore_generated_job(job_id, pack)
    clip = next(c for c in pack['clips'] if c['index'] == clip_index)
    return f"/api/generated/{job_id}/clips/{clip['filename']}"


def editing_input(job_id, path):
    """Legacy editors work from a clean twin, never re-burn a baked watermark."""
    if publishing_store.guard_live_write(job_id):
        raise HTTPException(409, 'Live-owned packs require the bounded browser export path. Legacy server effects, dubbing and subtitle encoders are disabled here because their scratch writes are not byte-bounded. Original retained.')
    try:
        pack = publishing_store.load(job_id)
    except (OSError, ValueError):
        return path
    name = Path(path).name
    for clip in pack['clips']:
        clean = (clip.get('clean_versions') or {}).get(name)
        if clean:
            return str(publishing_store.media_path(job_id, clean))
    return path


def archive_finished_job(job_id, job_data):
    output_dir = job_data['output_dir']
    metadata_files = glob.glob(os.path.join(output_dir, '*_metadata.json'))
    if not metadata_files:
        return None
    metadata_path = Path(metadata_files[0])
    data = json.loads(metadata_path.read_text(encoding='utf-8'))
    base_name = metadata_path.name.removesuffix('_metadata.json')
    source = dict(job_data.get('source') or {'title': base_name})
    reports = glob.glob(os.path.join(output_dir, '*_source_report.json'))
    if reports and source.get('url'):
        report = json.loads(Path(reports[0]).read_text(encoding='utf-8'))
        source['title'] = report.get('title') or source.get('title') or base_name
    if source.get('url'):
        source['video_id'] = urllib.parse.parse_qs(urllib.parse.urlsplit(source['url']).query).get('v', [''])[0]
    api_key = job_data.get('env', {}).get('GEMINI_API_KEY')
    enrich = partial(enrich_publishing_batch, work_dir=output_dir, base_name=base_name, api_key=api_key) if api_key else None
    options={'resume_owned':True} if job_data.get('segmented') else {}
    pack = publishing_store.create(job_id, output_dir, data, base_name, source, enrich=enrich,**options)
    restore_generated_job(job_id, pack)
    # Separate suggestions only; research cannot rewrite details or fail finished clips.
    try:
        hashtag_research.research(pack)
    except Exception:
        print('Hashtag research unavailable. Finished pack retained.')
    return pack


thumbnail_sessions: Dict[str, Dict] = {}
publish_jobs: Dict[str, Dict] = {}  # {publish_id: {status, result, error}}
# Semester to limit concurrency to MAX_CONCURRENT_JOBS
concurrency_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

def _relocate_root_job_artifacts(job_id: str, job_output_dir: str) -> bool:
    """
    Backward-compat rescue:
    If main.py accidentally wrote metadata/clips into OUTPUT_DIR root (e.g. output/<jobid>_...),
    move them into output/<job_id>/ so the API can find and serve them.
    """
    try:
        root = OUTPUT_DIR
        pattern = os.path.join(root, f"{job_id}_*_metadata.json")
        meta_candidates = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p), reverse=True)
        if not meta_candidates:
            return False

        os.makedirs(job_output_dir, exist_ok=True)

        # Move the newest metadata and its associated clips.
        metadata_path = meta_candidates[0]
        base_name = os.path.basename(metadata_path).replace("_metadata.json", "")

        # Move metadata
        dest_metadata = os.path.join(job_output_dir, os.path.basename(metadata_path))
        if os.path.abspath(metadata_path) != os.path.abspath(dest_metadata):
            shutil.move(metadata_path, dest_metadata)

        # Move any clips that match the same base_name into the job folder
        clip_pattern = os.path.join(root, f"{base_name}_clip_*.mp4")
        for clip_path in glob.glob(clip_pattern):
            dest_clip = os.path.join(job_output_dir, os.path.basename(clip_path))
            if os.path.abspath(clip_path) != os.path.abspath(dest_clip):
                shutil.move(clip_path, dest_clip)

        # Also move any temp_ clips that might remain
        temp_clip_pattern = os.path.join(root, f"temp_{base_name}_clip_*.*")
        for clip_path in glob.glob(temp_clip_pattern):
            dest_clip = os.path.join(job_output_dir, os.path.basename(clip_path))
            if os.path.abspath(clip_path) != os.path.abspath(dest_clip):
                shutil.move(clip_path, dest_clip)

        return True
    except Exception:
        return False

async def cleanup_jobs():
    """Background task to remove old jobs and files using lifecycle-aware retention rules."""
    import time
    print(f"Cleanup task started (Retention threshold: {JOB_RETENTION_SECONDS}s).")
    while True:
        try:
            await asyncio.sleep(300) # Check every 5 minutes
            now = time.time()

            # Lifecycle-aware cleanup of OUTPUT_DIR
            for job_id in os.listdir(OUTPUT_DIR):
                if job_id == "archive" or job_id.startswith("."):
                    continue
                job_path = os.path.join(OUTPUT_DIR, job_id)
                # Standing upload authorization never authorizes source/workspace retention cleanup.
                if _youtube_publisher and _youtube_publisher.manager.authorized_job(job_id):
                    continue
                res = retention_manager.clean_target(job_path, now=now)
                if res.get("status") in ("deleted", "archived_and_deleted"):
                    print(f"Lifecycle cleanup on {job_id}: {res.get('status')} ({res.get('reason')})")
                    if job_id in jobs:
                        del jobs[job_id]

            # Cleanup SaaSShorts jobs from memory
            try:
                saas_expired = [
                    jid for jid, jdata in list(saas_jobs.items())
                    if jdata.get("status") in ("completed", "failed")
                    and jdata.get("output_dir")
                    and os.path.isdir(jdata["output_dir"])
                    and now - os.path.getmtime(jdata["output_dir"]) > JOB_RETENTION_SECONDS
                ]
                for jid in saas_expired:
                    del saas_jobs[jid]
            except NameError:
                pass

            # User-uploaded originals require a separately approved source-retention policy.
            # Do not apply generated-media cleanup or an age-only deletion rule to UPLOAD_DIR.

        except Exception as e:
            print(f"[warning] Cleanup error: {e}")

async def process_queue():
    """Background worker to process jobs from the queue with concurrency limit."""
    print(f"Job Queue Worker started with {MAX_CONCURRENT_JOBS} concurrent slots.")
    while True:
        try:
            # Wait for a job
            job_id = await job_queue.get()
            
            # Acquire semaphore slot (waits if max jobs are running)
            await concurrency_semaphore.acquire()
            print(f"Acquired slot for job: {job_id}")

            # Process in background task to not block the loop (allowing other slots to fill)
            task = asyncio.create_task(run_job_wrapper(job_id))
            generation_tasks.add(task)
            task.add_done_callback(generation_tasks.discard)
            
        except Exception as e:
            print(f"[error] Queue dispatch error: {e}")
            await asyncio.sleep(1)

async def run_job_wrapper(job_id):
    """Wrapper to run job and release semaphore"""
    job = jobs.get(job_id)
    try:
        if job and job.get('segmented'):
            try:
                async with segmented_generation_lock:
                    if not app.state.stopping:
                        job['status']='processing'
                        await asyncio.to_thread(segmented_jobs.run,job_id,os.getenv('GEMINI_API_KEY',''),lambda:app.state.stopping)
            finally:
                jobs.pop(job_id,None)
            if not app.state.stopping:
                row=segmented_jobs.load(job_id)
                if row['status'] in ('waiting_network','queued','processing'):
                    queue_segmented_retry(row)
        elif job and job.get('status') not in ('cancelling', 'cancelled'):
            await run_job(job_id, job)
    except Exception as e:
         print(f"[error] Job wrapper error {job_id}: {e}")
    finally:
        if job and job.get('auto_authorized') and job.get('status') in ('failed', 'cancelled'):
            try:
                await asyncio.to_thread(get_youtube_publisher().manager.finish_unsuccessful_job, job_id,
                                        job['status'], download_failed=job.get('download_failed', False))
            except Exception:
                append_job_log(job_id, 'Could not record the generation failure in Publisher. No upload was approved.')
        # Always release semaphore and mark queue task done
        concurrency_semaphore.release()
        job_queue.task_done()
        print(f"[ok] Released slot for job: {job_id}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.stopping = False
    import hashlib, marshal
    from backend.live.live_buffer import RollingBuffer
    app.state.runtime = {'pid':os.getpid(),'started_at':time.time(),
        'live_buffer_feed_sha256':hashlib.sha256(marshal.dumps(RollingBuffer.feed.__code__)).hexdigest(),
        'source_sha256':{name:hashlib.sha256((REPO_ROOT/'backend'/folder/name).read_bytes()).hexdigest()
                         for folder, name in (('api','app.py'),('api','server.py'),('live','live_buffer.py'))}}
    worker_task = asyncio.create_task(process_queue())
    if not DISABLE_YOUTUBE_URL:
        for job in segmented_jobs.states():
            if job['status']=='waiting_network':queue_segmented_retry(job)
            elif job['status'] in ('queued','processing'):queue_segmented(job['id'])
    cleanup_task = asyncio.create_task(cleanup_jobs())
    quiesce_lock = asyncio.Lock()
    quiesced = False
    async def quiesce():
        nonlocal quiesced
        async with quiesce_lock:
            if quiesced: return
            app.state.stopping = True
            if _youtube_publisher is not None:
                _youtube_publisher.stop.set(); _youtube_publisher.wake.set()
            if _youtube_growth is not None: _youtube_growth.stop.set()
            if _live_manager is not None: _live_manager.stop()
            worker_task.cancel(); cleanup_task.cancel()
            retries=list(segmented_retries.values())
            for task in retries:task.cancel()
            await asyncio.gather(worker_task,cleanup_task,*retries,return_exceptions=True)
            # Join owned services before a stalled media response can delay lifespan shutdown.
            if _youtube_publisher is not None: await asyncio.to_thread(_youtube_publisher.close)
            if _youtube_growth is not None: await asyncio.to_thread(_youtube_growth.close)
            if _live_manager is not None: await asyncio.to_thread(_live_manager.shutdown)
            quiesced = True
    app.state.quiesce = quiesce
    if (REPO_ROOT / '.youtube-growth' / 'auth' / 'connection.json').is_file():
        try:
            get_youtube_growth()
        except (ValueError, OSError):
            print('YouTube Growth setup needs attention; other app features remain available.')
    if (REPO_ROOT / '.youtube-publisher' / 'publisher.sqlite3').is_file():
        try:
            get_youtube_publisher()
        except (ValueError, OSError):
            print('YouTube publisher ledger needs attention; no new upload was approved.')
    try:
        yield
    finally:
        await quiesce()
        # In-flight generation owns subprocesses and artifacts: finish it before exiting.
        # Idle restart preflight rejects active work rather than cancelling/deleting it.
        if generation_tasks: await asyncio.gather(*generation_tasks, return_exceptions=True)
        # No dispatcher or cleanup task can survive this lifespan.

app = FastAPI(lifespan=lifespan)

@app.middleware('http')
async def reject_retiring_requests(request: Request, call_next):
    if getattr(app.state, 'stopping', False):
        return JSONResponse({'detail':'Backend is stopping; retry after restart.'},status_code=503)
    return await call_next(request)

# Enable CORS for frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files for serving videos
app.mount("/videos", StaticFiles(directory=OUTPUT_DIR), name="videos")

# Mount static files for serving thumbnails
THUMBNAILS_DIR = os.path.join(OUTPUT_DIR, "thumbnails")
os.makedirs(THUMBNAILS_DIR, exist_ok=True)
app.mount("/thumbnails", StaticFiles(directory=THUMBNAILS_DIR), name="thumbnails")

class ProcessRequest(BaseModel):
    url: str

def job_log_events(job):
    """Legacy lines have unknown event times; polling must never invent timestamps."""
    events = job.setdefault('log_events', [])
    for message in job['logs'][len(events):]:
        events.append({'message': message, 'timestamp': None})
    return events


def append_job_log(job_id, message):
    job = jobs[job_id]
    events = job_log_events(job)
    events.append({'message': message, 'timestamp': time.time()})
    job['logs'].append(message)


def enqueue_output(out, job_id):
    """Reads output from a subprocess and appends it to jobs logs."""
    try:
        for line in iter(out.readline, b''):
            decoded_line = line.decode('utf-8').strip()
            if decoded_line:
                print(f"[Job Output] {decoded_line}")
                if job_id in jobs:
                    append_job_log(job_id, decoded_line)
                    if decoded_line.startswith('YouTube download error: '):
                        jobs[job_id]['download_failed'] = True
                        jobs[job_id]['error'] = decoded_line.removeprefix('YouTube download error: ')
                    else:
                        # Accept the previous worker marker without emitting it in new logs.
                        for prefix in ('[error] ', '\u274c '):
                            if decoded_line.startswith(prefix + 'Gemini '):
                                jobs[job_id]['error'] = decoded_line.removeprefix(prefix)
                                break
    except Exception as e:
        print(f"Error reading output for job {job_id}: {e}")
    finally:
        out.close()

async def run_job(job_id, job_data):
    """Executes the subprocess for a specific job."""
    
    cmd = job_data['cmd']
    env = job_data['env']
    output_dir = job_data['output_dir']
    
    jobs[job_id]['status'] = 'processing'
    append_job_log(job_id, "Job started by worker.")
    print(f"[run_job] Executing command for {job_id}: {' '.join(cmd)}")
    artifact_upload_future = None
    publisher_workspace_owned = False
    if (job_data.get('source') or {}).get('url'):
        try:
            from backend.publishing.youtube_publisher_job import mark_workspace
            mark_workspace(output_dir, OUTPUT_DIR, job_id)
            publisher_workspace_owned = True
        except (OSError, ValueError):
            append_job_log(job_id, 'Duplicate cleanup unavailable for this nonempty/unmarked workspace; all work files will be retained.')
    
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, # Merge stderr to stdout
            env=env,
            cwd=os.getcwd()
        )
        jobs[job_id]['process'] = process
        
        # We need to capture logs in a thread because Popen isn't async
        t_log = threading.Thread(target=enqueue_output, args=(process.stdout, job_id))
        t_log.daemon = True
        t_log.start()
        
        # Async wait for process with incremental updates
        start_wait = time.time()
        while process.poll() is None:
            await asyncio.sleep(2)
            
            # Check for partial results every 2 seconds
            # Look for metadata file
            try:
                json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
                if json_files:
                    target_json = json_files[0]
                    # Read metadata (it might be being written to, so simple try/except or just read)
                    # Use a lock or just robust read? json.load might fail if file is partial.
                    # Usually main.py writes it once at start (based on my review).
                    if os.path.getsize(target_json) > 0:
                        with open(target_json, 'r') as f:
                            data = json.load(f)
                            
                        base_name = os.path.basename(target_json).replace('_metadata.json', '')
                        clips = data.get('shorts', [])
                        cost_analysis = data.get('cost_analysis')
                        
                        # Check which clips actually exist on disk
                        ready_clips = []
                        for i, clip in enumerate(clips):
                             clip_filename = f"{base_name}_clip_{i+1}.mp4"
                             clip_path = os.path.join(output_dir, clip_filename)
                             if clip.get('render_status', 'completed') == 'completed' and os.path.exists(clip_path) and os.path.getsize(clip_path) > 0:
                                 # Checking if file is growing? For now assume if it exists and main.py moves it there, it's done.
                                 # main.py writes to temp_... then moves to final name. So presence means ready!
                                 clip['video_url'] = f"/videos/{job_id}/{clip_filename}"
                                 clip['source_index'] = i
                                 ready_clips.append(clip)
                        
                        if ready_clips:
                             jobs[job_id]['result'] = {'clips': ready_clips, 'cost_analysis': cost_analysis,
                                 **{key: data[key] for key in ('analysis_provider', 'analysis_model', 'analysis_notice', 'is_heuristic', 'requires_review') if key in data}}
            except Exception as e:
                # Ignore read errors during processing
                pass

        t_log.join(timeout=2)
        if job_data.get('status') in ('cancelling', 'cancelled'):
            return
        returncode = process.returncode
        
        if returncode == 0:
            jobs[job_id]['status'] = 'completed'
            append_job_log(job_id, "Process finished successfully.")
            
            # Start S3 upload in background (silent, non-blocking)
            loop = asyncio.get_event_loop()
            artifact_upload_future = loop.run_in_executor(None, upload_job_artifacts, output_dir, job_id)
            
            # Find result JSON
            json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
            if not json_files:
                # Backward-compat rescue if outputs were written to OUTPUT_DIR root
                if _relocate_root_job_artifacts(job_id, output_dir):
                    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
            if json_files:
                target_json = json_files[0] 
                with open(target_json, 'r') as f:
                    data = json.load(f)
                
                # Enhance result with video URLs
                base_name = os.path.basename(target_json).replace('_metadata.json', '')
                clips = data.get('shorts', [])
                cost_analysis = data.get('cost_analysis')

                for i, clip in enumerate(clips):
                     clip_filename = f"{base_name}_clip_{i+1}.mp4"
                     clip['video_url'] = f"/videos/{job_id}/{clip_filename}"
                
                jobs[job_id]['result'] = {'clips': clips, 'cost_analysis': cost_analysis,
                    **{key: data[key] for key in ('analysis_provider', 'analysis_model', 'analysis_notice', 'is_heuristic', 'requires_review') if key in data}}
            else:
                 jobs[job_id]['status'] = 'failed'
                 append_job_log(job_id, "No metadata file generated.")
        else:
            jobs[job_id]['status'] = 'failed'
            append_job_log(job_id, f"Process failed with exit code {returncode}")

        if returncode != 0 and not glob.glob(os.path.join(output_dir, '*_metadata.json')):
            jobs[job_id].setdefault('error', 'Generation stopped before clip selection completed. Check the job log.')
            append_job_log(job_id, 'No clip selections available to archive or publish. Source work files were not removed by this failure.')
            return

        # Metadata enrichment failure must not discard successful video generation.
        try:
            jobs[job_id]['status'] = 'processing' if returncode == 0 else 'failed'
            append_job_log(job_id, 'Saving persistent clips and YouTube publishing drafts...')
            pack = await asyncio.to_thread(archive_finished_job, job_id, job_data)
            if returncode == 0:
                jobs[job_id]['status'] = 'completed' if pack and pack['clips'] else 'failed'
            if pack:
                append_job_log(job_id, 'Persistent publishing pack saved; review drafts before uploading.')
                if returncode == 0:
                    # Exact-folder CLI handoff is preparation-only, never an upload approval.
                    from backend.publishing.youtube_publisher_job import invoke_publisher_cli
                    all_archived = bool(pack['clips']) and not any('not archived' in warning for warning in pack.get('warnings', []))
                    cleanup_safe = publisher_workspace_owned and all_archived and (artifact_upload_future is None or artifact_upload_future.done())
                    try:
                        if job_data.get('auto_authorized'):
                            # Ingest validates pack-wide integrity and isolates known per-clip archive failures.
                            await asyncio.to_thread(get_youtube_publisher().manager.complete_job, job_id)
                            append_job_log(job_id, 'Authorized job recorded in the persistent channel backlog. QC and standing-policy checks must pass before any upload. Original work files retained.')
                        else:
                            handed_off = await asyncio.to_thread(invoke_publisher_cli, pack, output_dir, cleanup=cleanup_safe)
                            if handed_off:
                                append_job_log(job_id, 'Exact-folder publisher CLI prepared the batch; explicit upload approval is still required.')
                            else:
                                # A bad export must not hide its healthy siblings from the cross-job review.
                                staged = await asyncio.to_thread(get_youtube_publisher().prepare_pack, job_id)
                                append_job_log(job_id, f"Prepared {len(staged['ids'])} clips for review; {len(staged['blocked'])} exceptions. Nothing approved.")
                                for issue in staged['blocked']:
                                    append_job_log(job_id, f"Clip {issue['clip_index'] + 1}: {issue['reason']}")
                        if not cleanup_safe:
                            append_job_log(job_id, 'Duplicate cleanup deferred: workspace is unmarked, archival incomplete, or another artifact reader is active.')
                    except Exception:
                        append_job_log(job_id, 'Publisher handoff unavailable. Saved pack retained; run youtube_auto_publish.py --path <exact-pack-folder> --prepare-only. No upload was approved.')
        except Exception:
            if returncode == 0 and jobs[job_id].get('result', {}).get('clips'):
                jobs[job_id]['status'] = 'completed'
            jobs[job_id].setdefault('result', {})['publishing_pack_error'] = (
                'Publishing pack could not be saved. Finished clips remain in output; download them now. Check free disk space before restarting.')
            append_job_log(job_id, 'Publishing pack save failed; existing video files were retained.')
            
    except Exception as e:
        jobs[job_id]['status'] = 'failed'
        append_job_log(job_id, f"Execution error: {str(e)}")

# CSRF & Session Authentication Store
CSRF_SESSION_SECRET = os.environ.get("CSRF_SESSION_SECRET", secrets.token_hex(32))
active_csrf_tokens: Dict[str, float] = {}


def issue_csrf_token(ttl_seconds: int = 86400) -> str:
    token = secrets.token_urlsafe(32)
    active_csrf_tokens[token] = time.time() + ttl_seconds
    return token


def verify_csrf_token(token: Optional[str]) -> bool:
    if not token:
        return False
    expiry = active_csrf_tokens.get(token)
    if not expiry:
        return False
    if time.time() > expiry:
        active_csrf_tokens.pop(token, None)
        return False
    return True


def verify_authenticated_session(request: Request, csrf_token_from_body: Optional[str] = None):
    """
    Verifies that the request originates from an authorized local origin
    and carries a valid, non-expired CSRF session token.
    """
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        try:
            parsed = urllib.parse.urlparse(origin)
            host = parsed.hostname
            allowed_hosts = {"localhost", "127.0.0.1", "testclient"}
            allowed_env = os.environ.get("ALLOWED_HOSTS", "").split(",")
            for h in allowed_env:
                if h.strip():
                    allowed_hosts.add(h.strip().lower())
            if host and host.lower() not in allowed_hosts:
                raise HTTPException(
                    status_code=403,
                    detail=f"Forbidden: Origin '{origin}' is not authorized to perform distribution actions."
                )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=403, detail="Forbidden: Malformed Origin header.")

    token = (
        request.headers.get("X-CSRF-Token")
        or request.headers.get("X-Distribution-Session")
        or csrf_token_from_body
    )
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Missing required session / CSRF authentication token (X-CSRF-Token)."
        )
    if not verify_csrf_token(token):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Invalid or expired session / CSRF authentication token."
        )


def publishing_enricher(job_id, request, pack):
    key = (request.headers.get('X-Gemini-Key') or jobs.get(job_id, {}).get('env', {}).get('GEMINI_API_KEY')
           or os.getenv('GEMINI_API_KEY'))
    if not key:
        raise HTTPException(400, 'Gemini key unavailable. Configure your key before requesting a paid preview.')
    return partial(enrich_publishing_batch, work_dir=pack['folder'], base_name='source', api_key=key)


install_publishing_routes(app, lambda: publishing_store, restore_generated_job,
                          verify_authenticated_session, publishing_enricher, lambda: hashtag_research)
from backend.editing.branding import install_branding_routes, load_settings as load_branding_settings, brand_export
install_branding_routes(app, require_local_pack_request, verify_authenticated_session)

# Dedicated storage stays outside the legacy output-retention traversal. No network at import/startup.
from backend.live.live_clipper import LiveManager
from backend.live.live_routes import install_live_routes
_live_manager = None
_live_manager_lock = threading.Lock()

def get_live_manager():
    if getattr(app.state,'stopping',False):raise HTTPException(503,'Backend is stopping.')
    global _live_manager
    with _live_manager_lock:
        if _live_manager is None:
            _live_manager = LiveManager(REPO_ROOT / '.live-clipper', publishing_store.root,
                store=publishing_store, busy=lambda: any(j.get('status') in ('processing', 'running') for j in jobs.values()))
            publishing_store.live_storage = _live_manager.storage
        return _live_manager

install_live_routes(app, get_live_manager, verify_authenticated_session, lambda: publishing_store)

# Private read-only analytics is separate from media cleanup and public API-key adapters.
from backend.publishing.youtube_growth_routes import install_youtube_growth_routes
_youtube_growth = None
_youtube_growth_lock = threading.Lock()

def get_youtube_growth():
    if getattr(app.state,'stopping',False):raise HTTPException(503,'Backend is stopping.')
    global _youtube_growth
    with _youtube_growth_lock:
        if _youtube_growth is None:
            from backend.publishing.youtube_growth import YouTubeGrowth
            _youtube_growth = YouTubeGrowth(REPO_ROOT / '.youtube-growth', publishing_store)
            _youtube_growth.start()
        return _youtube_growth

install_youtube_growth_routes(app, get_youtube_growth, verify_authenticated_session)

from backend.publishing.youtube_publisher_routes import install_youtube_publisher_routes
_youtube_publisher = None
_youtube_publisher_lock = threading.Lock()

def get_youtube_publisher():
    if getattr(app.state,'stopping',False):raise HTTPException(503,'Backend is stopping.')
    global _youtube_publisher
    with _youtube_publisher_lock:
        if _youtube_publisher is None:
            from backend.publishing.youtube_publisher import YouTubePublisher
            _youtube_publisher = YouTubePublisher(REPO_ROOT / '.youtube-publisher', publishing_store, research=hashtag_research)
            _youtube_publisher.manager.growth = get_youtube_growth
            get_youtube_growth().on_data_delete = _youtube_publisher.manager.erase_analytics
            _youtube_publisher.manager.active_job = lambda job: (jobs.get(job,{}).get('status') in ('queued','processing','running','cancelling')
                or any(r.get('job_id')==job and r.get('status') in ('queued','rendering','processing') for r in render_exports.values()))
            publishing_store.media_lease = _youtube_publisher.manager.lease
            _youtube_publisher.start()
        return _youtube_publisher

install_youtube_publisher_routes(app, get_youtube_publisher, verify_authenticated_session)


@app.get('/api/runtime')
async def get_runtime(request: Request):
    require_local_pack_request(request)
    active={'queued','processing','running','cancelling','rendering'}
    return JSONResponse({**getattr(app.state,'runtime',{}), 'activity': {
        'generation':sum(j.get('status') in active for j in jobs.values()),
        'renders':sum(r.get('status') in active for r in render_exports.values())},
        'free_disk_bytes':shutil.disk_usage(REPO_ROOT).free},
        headers={'Cache-Control':'no-store'})

@app.get("/api/config")
async def get_config(request: Request):
    from backend.editing.intelligent_editing import enabled
    csrf_token = issue_csrf_token()
    return JSONResponse({
        "youtubeUrlEnabled": not DISABLE_YOUTUBE_URL,
        "youtubeBraveLocalEnabled": youtube_local_request(request) and not DISABLE_YOUTUBE_URL,
        "youtubeAuthToken": YOUTUBE_AUTH_TOKEN if youtube_local_request(request) and not DISABLE_YOUTUBE_URL else None,
        "hasGeminiKey": bool(os.getenv("GEMINI_API_KEY")),
        "clipAnalysisAvailable": bool(os.getenv('GEMINI_API_KEY')) or os.getenv('OPENSHORTS_ANALYSIS_FALLBACKS') == '1',
        "distributionReady": True,
        "intelligentEditing": enabled(),
        "defaultTimezone": DEFAULT_TIMEZONE,
        "publishingLocalEnabled": local_pack_request(request),
        "segmentedVodEnabled": local_pack_request(request) and not DISABLE_YOUTUBE_URL,
        "csrf_token": csrf_token,
    }, headers={'Cache-Control': 'no-store', 'Vary': 'Origin'})


@app.get("/api/distribution/session")
async def get_distribution_session():
    csrf_token = issue_csrf_token()
    return {
        "session_id": csrf_token[:16],
        "csrf_token": csrf_token,
        "expires_in": 86400,
        "timezone": DEFAULT_TIMEZONE,
    }

from backend.replay.segmented_jobs import SegmentedJobs
from backend.replay.segmented_vod import source_details
from backend.replay.youtube_auth import probe_youtube_metadata

segmented_jobs=SegmentedJobs(REPO_ROOT/'.segmented-vod',publishing_store.load,
                             archive_finished_job,lambda child:get_youtube_publisher().prepare_pack(child),
                             publishing_store.output_root or publishing_store.root.parent)
segmented_probe_lock=asyncio.Lock()
segmented_generation_lock=asyncio.Lock()
segmented_retries={}


def queue_segmented(key):
    if key not in jobs and not segmented_jobs.pause_requested(key):
        retry=segmented_retries.pop(key,None)
        if retry:retry.cancel()
        jobs[key]={'segmented':True,'status':'queued','logs':[]}
        job_queue.put_nowait(key)


def queue_segmented_retry(row):
    key=row['id']
    if key in segmented_retries or segmented_jobs.pause_requested(key):return
    async def retry():
        try:await asyncio.sleep(max(15,row.get('retry_at',0)-time.time()))
        finally:
            if segmented_retries.get(key) is asyncio.current_task():segmented_retries.pop(key,None)
        if not app.state.stopping:queue_segmented(key)
    segmented_retries[key]=asyncio.create_task(retry())


class SegmentedProbe(BaseModel):
    model_config={'extra':'forbid'}
    url:str=Field(max_length=2048)


class SegmentedStart(SegmentedProbe):
    download_and_reuse_authorized:bool=Field(strict=True)
    segment_seconds:int=Field(default=600,ge=120,le=1200,strict=True)
    overlap_seconds:int=Field(default=60,ge=30,le=120,strict=True)


def segmented_guard(request,write=False):
    require_local_pack_request(request)
    if DISABLE_YOUTUBE_URL:raise HTTPException(403,'YouTube URL processing is disabled.')
    if write:verify_authenticated_session(request)


@app.post('/api/segmented/probe')
async def segmented_probe(request:Request,body:SegmentedProbe):
    segmented_guard(request,True)
    try:url=validate_youtube_url(body.url)
    except ValueError as error:raise HTTPException(400,str(error)) from None
    if segmented_probe_lock.locked():raise HTTPException(429,'A source check is already running. Try again shortly.')
    try:
        async with segmented_probe_lock:
            return source_details(await asyncio.to_thread(probe_youtube_metadata,url))
    except ValueError as error:raise HTTPException(400,str(error)) from None


@app.get('/api/segmented')
async def segmented_status(request:Request):
    segmented_guard(request)
    return {'jobs':[segmented_jobs.public(j,worker_status=jobs.get(j['id'],{}).get('status')) for j in segmented_jobs.states()]}


@app.post('/api/segmented')
async def segmented_start(request:Request,body:SegmentedStart):
    segmented_guard(request,True)
    if not body.download_and_reuse_authorized:raise HTTPException(400,'Confirm permission both to download and to reuse this source.')
    if not os.getenv('GEMINI_API_KEY'):raise HTTPException(400,'Segmented recovery needs GEMINI_API_KEY in the local backend .env, not a browser-only key.')
    if body.overlap_seconds+45>body.segment_seconds:raise HTTPException(400,'The window needs at least 45 seconds beyond its overlap.')
    try:
        url=validate_youtube_url(body.url)
        data=segmented_jobs.create(url,url.rsplit('=',1)[-1],body.segment_seconds,body.overlap_seconds,load_branding_settings())
        if data['status'] in ('queued','processing','waiting_network'):queue_segmented(data['id'])
        return segmented_jobs.public(data)
    except ValueError as error:raise HTTPException(400,str(error)) from None
    except OSError:raise HTTPException(507,'Could not save a private checkpoint. Check local disk space.') from None


@app.post('/api/segmented/{key}/resume')
async def segmented_resume(request:Request,key:str):
    segmented_guard(request,True)
    if not os.getenv('GEMINI_API_KEY'):raise HTTPException(400,'Configure GEMINI_API_KEY in the local backend .env before resuming.')
    try:data=segmented_jobs.load(key)
    except (ValueError,OSError):raise HTTPException(404,'Segmented job not found.') from None
    if data['status']!='completed':
        segmented_jobs.set_pause(key,False)
        queue_segmented(key)
    return {'id':key}


@app.post('/api/segmented/{key}/pause')
async def segmented_pause(request:Request,key:str):
    segmented_guard(request,True)
    try:segmented_jobs.set_pause(key,True)
    except (ValueError,OSError):raise HTTPException(409,'Could not pause this job. Check its checkpoint and disk space.') from None
    retry=segmented_retries.pop(key,None)
    if retry:retry.cancel()
    return {'id':key}


@app.post("/api/process")
async def process_endpoint(
    request: Request,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
    acknowledged: Optional[str] = Form(None),
    quality_mode: Optional[str] = Form("none"),
    youtube_auth: str = Form('off'),
    brave_profile: Optional[str] = Form(None),
    retention_silence: Optional[float] = Form(None),
    skip_retention: bool = Form(False),
):
    api_key = request.headers.get("X-Gemini-Key") or os.getenv("GEMINI_API_KEY")
    if not api_key and os.getenv('OPENSHORTS_ANALYSIS_FALLBACKS') != '1':
        raise HTTPException(status_code=400, detail="Missing Gemini API key (provide via X-Gemini-Key header or GEMINI_API_KEY in environment)")

    ack_flag = str(acknowledged).lower() in ("1", "true", "yes")
    auto_authorization = None

    # Handle JSON body manually for URL payload
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        url = body.get("url")
        ack_flag = body.get("acknowledged") is True
        quality_mode = body.get("quality_mode", quality_mode or "none")
        youtube_auth = body.get('youtube_auth', 'off')
        brave_profile = body.get('brave_profile')
        retention_silence = body.get('retention_silence')
        skip_retention = body.get('skip_retention', False)
        auto_authorization = body.get('auto_authorization')
        if auto_authorization is not None:
            require_local_pack_request(request)
            verify_authenticated_session(request)
            if len(json.dumps(auto_authorization).encode()) > 8000:
                raise HTTPException(413, 'Source authorization exceeds its 8 KB bound.')

    if quality_mode != 'none':
        raise HTTPException(400, 'Generation keeps original quality. Request optional enhancement only after finishing edits and subtitles.')

    if not url and not file:
        raise HTTPException(status_code=400, detail="Must provide URL or File")

    if not ack_flag:
        raise HTTPException(status_code=400, detail="You must confirm you own the content or have rights to process it.")

    if url and DISABLE_YOUTUBE_URL:
        raise HTTPException(status_code=403, detail="YouTube URL ingest is disabled on this deployment. Please upload a file you own.")

    if url:
        try:
            url = validate_youtube_url(url)
        except YouTubeDownloadError as error:
            raise HTTPException(400, str(error)) from None
        validate_browser_consent(request, youtube_auth, brave_profile)
    elif youtube_auth != 'off':
        raise HTTPException(400, 'Browser authentication applies only to YouTube URLs.')

    if retention_silence is not None and (type(retention_silence) not in (int,float) or not .4 <= retention_silence <= 5):
        raise HTTPException(400, 'Retention silence threshold must be between 0.4 and 5 seconds.')
    if type(skip_retention) is not bool or (skip_retention and retention_silence is not None):
        raise HTTPException(400, 'Choose a trim threshold or skip retention trimming, not both.')

    # Capture attestation context for legal record (IP + timestamp + UA)
    client_ip = request.client.host if request.client else "unknown"
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        client_ip = fwd.split(",")[0].strip()
    user_agent = request.headers.get("user-agent", "")
    attestation = {
        "acknowledged": True,
        "ip": client_ip,
        "user_agent": user_agent,
        "timestamp": time.time(),
        "source": "url" if url else "file",
    }

    job_id = str(uuid.uuid4())
    if auto_authorization is not None:
        if not url:raise HTTPException(400, 'Standing automation requires an explicit authorized YouTube source URL.')
        try:
            await asyncio.to_thread(get_youtube_publisher().manager.register_job, job_id, url, auto_authorization)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
    job_output_dir = os.path.join(OUTPUT_DIR, job_id)
    os.makedirs(job_output_dir, exist_ok=True)

    # Prepare Command (using sys.executable for cross-platform and venv fidelity)
    cmd = [sys.executable, '-u', '-m', 'backend.editing.main']
    env = os.environ.copy()
    env.pop('YOUTUBE_COOKIES', None)  # Never export legacy cookie values to workers/files.
    env.pop('YOUTUBE_DATA_API_KEY', None)  # Research is backend-only, not a worker credential.
    env["GEMINI_API_KEY"] = api_key or '' # Override with key from request
    try:
        env['OPENSHORTS_BRANDING'] = json.dumps(load_branding_settings())
    except (ValueError, OSError):
        raise HTTPException(400, 'Branding asset/settings unavailable. Place a logo at branding-assets/logo.png or disable branding.') from None

    if url:
        cmd.extend(["-u", url])
        if youtube_auth == 'brave':
            cmd.extend(['--youtube-auth', 'brave', '--brave-profile', brave_profile])
    else:
        # Save uploaded file with size limit check
        upload_name = os.path.basename(file.filename or 'video.mp4')
        input_path = os.path.join(UPLOAD_DIR, f"{job_id}_{upload_name}")

        # Read file in chunks to check size
        size = 0
        limit_bytes = MAX_FILE_SIZE_MB * 1024 * 1024

        with open(input_path, "wb") as buffer:
            while content := await file.read(1024 * 1024): # Read 1MB chunks
                size += len(content)
                if size > limit_bytes:
                    os.remove(input_path)
                    shutil.rmtree(job_output_dir)
                    raise HTTPException(status_code=413, detail=f"File too large. Max size {MAX_FILE_SIZE_MB}MB")
                buffer.write(content)

        cmd.extend(["-i", input_path])

    cmd.extend(["-o", job_output_dir])
    if skip_retention:
        cmd.append('--no-retention-silence')
    elif retention_silence is not None:
        cmd.extend(['--retention-silence', str(retention_silence)])
    if quality_mode:
        cmd.extend(["--quality-mode", quality_mode])

    print(f"[attestation] job={job_id} ip={attestation['ip']} source={attestation['source']} ack=true")

    # Enqueue Job
    jobs[job_id] = {
        'status': 'queued',
        'logs': [f"Job {job_id} queued."],
        'log_events': [{'message': f'Job {job_id} queued.', 'timestamp': time.time()}],
        'cmd': cmd,
        'env': env,
        'output_dir': job_output_dir,
        'source': {'url': url} if url else {'title': upload_name},
        'attestation': attestation,
        'auto_authorized': auto_authorization is not None
    }

    await job_queue.put(job_id)

    return {"job_id": job_id, "status": "queued"}

@app.get("/api/status/{job_id}")
async def get_status(job_id: str, request: Request):
    if job_id not in jobs:
        try:
            pack = publishing_store.load(job_id)
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="Job not found") from None
        require_local_pack_request(request)
        restore_generated_job(job_id, pack)
    
    job = jobs[job_id]
    if (job.get('result') or {}).get('publishing_pack'):
        require_local_pack_request(request)
    quality_report = None
    if 'output_dir' in job and os.path.exists(job['output_dir']):
        q_reports = glob.glob(os.path.join(job['output_dir'], "*_quality_report.json"))
        if q_reports:
            try:
                with open(q_reports[0], 'r') as qf:
                    quality_report = json.load(qf)
            except Exception:
                pass

    return {
        "status": job['status'],
        "logs": job['logs'],
        "log_events": job_log_events(job),
        "result": job.get('result'),
        "quality_report": quality_report,
        "error": job.get('error'),
    }


@app.post("/api/cancel/{job_id}")
@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    """
    Cancels an active job. Terminates the active worker / yt-dlp process
    and cleans up incomplete temporary files (.part, .ytdl, temp_*)
    while preserving already completed clips.
    """
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    if job.get('segmented'):raise HTTPException(409,'Segmented jobs checkpoint independently; use their progress panel.')
    current_status = job.get('status')
    if current_status in ('completed', 'failed', 'cancelled'):
        return {"status": current_status, "message": f"Job is already {current_status}."}

    job['status'] = 'cancelling'
    proc = job.get('process')
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        except Exception as e:
            print(f"[warning] Error terminating job process {job_id}: {e}")

    # Remove incomplete downloads/files without deleting completed output clips or metadata
    output_dir = job.get('output_dir')
    if output_dir and os.path.exists(output_dir):
        for pattern in ("*.part", "*.ytdl", "temp_*"):
            for p in glob.glob(os.path.join(output_dir, pattern)):
                try:
                    os.remove(p)
                    print(f"Cleaned incomplete file on cancel: {p}")
                except Exception:
                    pass

    job['status'] = 'cancelled'
    append_job_log(job_id, "Job cancelled by user. Active processes terminated and incomplete downloads cleaned up.")
    return {"status": "cancelled", "job_id": job_id}

from backend.editing.editor import VideoEditor
from backend.editing.subtitles import generate_srt, burn_subtitles, generate_srt_from_video
from backend.editing.hooks import add_hook_to_video
from backend.editing.translate import translate_video, get_supported_languages
from backend.editing.thumbnail import analyze_video_for_titles, refine_titles, generate_thumbnail, generate_youtube_description

class EditRequest(BaseModel):
    job_id: str
    clip_index: int
    api_key: Optional[str] = None
    input_filename: Optional[str] = None

@app.post("/api/edit")
async def edit_clip(
    req: EditRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    # Determine API Key
    final_api_key = req.api_key or x_gemini_key or os.environ.get("GEMINI_API_KEY")
    
    if not final_api_key:
        raise HTTPException(status_code=400, detail="Missing Gemini API Key (Header or Body)")

    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = jobs[req.job_id]
    if 'result' not in job or 'clips' not in job['result']:
        raise HTTPException(status_code=400, detail="Job result not available")
        
    try:
        # Resolve Input Path: Prefer explict input_filename from frontend (chaining edits)
        if req.input_filename:
            # Security: Ensure just a filename, no paths
            safe_name = os.path.basename(req.input_filename)
            input_path = os.path.join(job_workdir(req.job_id), safe_name)
            filename = safe_name
        else:
            # Fallback to original clip
            clip = next(c for position, c in enumerate(job['result']['clips']) if c.get('source_index', position) == req.clip_index)
            filename = clip['video_url'].split('/')[-1]
            input_path = os.path.join(job_workdir(req.job_id), filename)
        
        if not os.path.exists(input_path):
             raise HTTPException(status_code=404, detail=f"Video file not found: {input_path}")

        # Define output path for edited video
        edited_filename = f"edited_{uuid.uuid4().hex}_{filename}"
        output_path = os.path.join(job_workdir(req.job_id), edited_filename)
        
        # Run editing in a thread to avoid blocking main loop
        # Since VideoEditor uses blocking calls (subprocess, API wait)
        def run_edit():
            editor = VideoEditor(api_key=final_api_key)
            
            # SAFE FILE RENAMING STRATEGY (Avoid UnicodeEncodeError in Docker)
            # Create a safe ASCII filename in the same directory
            safe_filename = f"temp_input_{req.job_id}.mp4"
            safe_input_path = os.path.join(job_workdir(req.job_id), safe_filename)
            
            # Copy original file to safe path
            # (Copy is safer than rename if something crashes, we keep original)
            shutil.copy(editing_input(req.job_id, input_path), safe_input_path)
            
            try:
                # 1. Upload (using safe path)
                vid_file = editor.upload_video(safe_input_path)
                
                # 2. Get duration
                import cv2
                cap = cv2.VideoCapture(safe_input_path)
                fps = cap.get(cv2.CAP_PROP_FPS)
                frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                duration = frame_count / fps if fps else 0
                cap.release()
                
                # Load transcript from metadata
                transcript = None
                try:
                    meta_files = glob.glob(os.path.join(job_workdir(req.job_id), "*_metadata.json"))
                    if meta_files:
                        with open(meta_files[0], 'r') as f:
                            data = json.load(f)
                            transcript = data.get('transcript')
                except Exception as e:
                    print(f"[warning] Could not load transcript for editing context: {e}")

                # 3. Get Plan (Filter String)
                filter_data = editor.get_ffmpeg_filter(vid_file, duration, fps=fps, width=width, height=height, transcript=transcript)
                
                # 4. Apply
                # Use safe output name first
                safe_output_path = os.path.join(job_workdir(req.job_id), f"temp_output_{req.job_id}.mp4")
                editor.apply_edits(safe_input_path, safe_output_path, filter_data)
                
                # Move result to final destination (rename works even if dest name has unicode if filesystem supports it, 
                # but python might still struggle if locale is broken? No, os.rename usually handles it better than subprocess args)
                # Actually, output_path is defined above: f"edited_{filename}"
                # If filename has unicode, output_path has unicode.
                # Let's hope shutil.move / os.rename works.
                if os.path.exists(safe_output_path):
                    shutil.move(safe_output_path, output_path)
                
                return filter_data
            finally:
                # Cleanup temp safe input
                if os.path.exists(safe_input_path):
                    os.remove(safe_input_path)

        # Run in thread pool
        loop = asyncio.get_event_loop()
        plan = await loop.run_in_executor(None, run_edit)
        
        # Update clip URL in the job result? 
        # Or return new URL and let frontend handle it?
        # Updating job result allows persistence if page refreshes.
        
        new_video_url = persist_legacy_render(req.job_id, req.clip_index, output_path)
        
        # Start a new "edited" clip entry or just update the current one?
        # Let's update the current one's video_url but keep backup?
        # Or return the new URL to the frontend to display.
        
        return {
            "success": True, 
            "new_video_url": new_video_url,
            "edit_plan": plan
        }

    except Exception as e:
        print(f"[error] Edit Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class SubtitleRequest(BaseModel):
    job_id: str
    clip_index: int
    position: str = "bottom" # top, middle, bottom
    font_size: int = 16
    font_name: str = "Verdana"
    font_color: str = "#FFFFFF"
    border_color: str = "#000000"
    border_width: int = 2
    bg_color: str = "#000000"
    bg_opacity: float = 0.0
    word_spacing: float = Field(default=0, ge=0, le=40)
    input_filename: Optional[str] = None


@app.get("/api/clip/{job_id}/{clip_index}/transcript")
async def get_clip_transcript(job_id: str, clip_index: int, request: Request):
    """Return word-level captions for a specific clip, formatted for Remotion."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    if (jobs[job_id].get('result') or {}).get('publishing_pack'):
        require_local_pack_request(request)
    output_dir = job_workdir(job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))

    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")

    with open(json_files[0], 'r') as f:
        data = json.load(f)

    transcript = data.get('transcript')
    if not transcript:
        raise HTTPException(status_code=400, detail="Transcript not found in metadata")

    clips = data.get('shorts', [])
    if clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")

    clip_data = clips[clip_index]
    clip_start = clip_data.get('start', 0)
    clip_end = clip_data.get('end', 0)
    if clip_data.get('retention_keeps'):
        from backend.editing.retention_polish import caption_timeline
        transcript, clip_start, clip_end = caption_timeline(transcript, clip_data)

    # Extract words within clip range and convert to CaptionWord format
    captions = []
    for segment in transcript.get('segments', []):
        for word_info in segment.get('words', []):
            if word_info['end'] > clip_start and word_info['start'] < clip_end:
                captions.append({
                    "text": word_info.get('word', '').strip(),
                    "startMs": int((max(0, word_info['start'] - clip_start)) * 1000),
                    "endMs": int((max(0, word_info['end'] - clip_start)) * 1000),
                })

    duration_sec = clip_end - clip_start

    return {
        "captions": captions,
        "durationSec": duration_sec,
        "language": transcript.get('language', 'en'),
    }


# --- Remotion Render Proxy ---
RENDER_SERVICE_URL = os.getenv("RENDER_SERVICE_URL", "http://127.0.0.1:3100")
render_exports = {}  # Local in-flight renders; finished artifacts live in PublishingStore.
render_export_lock = asyncio.Lock()

@app.post("/api/render")
async def proxy_render(request: Request):
    """Proxy render requests to the Node.js Remotion render service."""
    import httpx
    body = await request.json()
    from urllib.parse import unquote, urlparse
    props = body.get('props') if isinstance(body, dict) else None
    if not isinstance(props, dict):
        raise HTTPException(400, 'Render props required')
    context = None
    if '/api/generated/' in unquote(str(props.get('videoUrl', ''))):
        require_local_pack_request(request)
        verify_authenticated_session(request)
        try:
            pack = publishing_store.load(body['jobId'])
            clip = next(c for c in pack['clips'] if c['index'] == body['clipIndex'])
            if publishing_store.guard_live_write(pack['job_id']):
                raise HTTPException(409, 'Live-owned packs require browser export; this server renderer does not enforce their scratch ceiling. Previous files retained.')
            expected = f"/api/generated/{body['jobId']}/clips/"
            if not unquote(urlparse(props['videoUrl']).path).startswith(expected):
                raise ValueError('Render source must belong to this pack')
            layers = {key: props.get(key) for key in ('subtitles', 'hook', 'effects')}
            if props.get('branding') is not None:
                layers['branding'] = props['branding']
            context = {'job_id': pack['job_id'], 'index': clip['index'], 'revision': pack['revision'], 'layers': layers}
        except (ValueError, OSError, KeyError, StopIteration):
            raise HTTPException(400, 'Saved render source unavailable') from None
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{RENDER_SERVICE_URL}/render", json=body)
            result = resp.json()
            if context and resp.is_success and result.get('renderId'):
                render_exports[result['renderId']] = context
            return result
    except Exception:
        raise HTTPException(status_code=502, detail="Render service unavailable. Start the existing local render-service on port 3100, or configure RENDER_SERVICE_URL for Docker. Previous files retained.") from None

@app.get("/api/render/{render_id}")
async def proxy_render_status(render_id: str, request: Request):
    """Proxy render status polling to the Node.js Remotion render service."""
    import httpx
    require_local_pack_request(request)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{RENDER_SERVICE_URL}/render/{render_id}")
            result = resp.json()
    except Exception:
        raise HTTPException(502, 'Render service unavailable') from None
    async with render_export_lock:
        context = render_exports.get(render_id)
        if context and result.get('status') == 'done':
            if context.get('saved'):
                return context['saved']
            try:
                def artifact(value):
                    name = Path(value).name
                    if not re.fullmatch(rf"remotion_{context['index']}_\d+(?:-clean)?\.mp4", name):
                        raise ValueError('Unexpected render artifact')
                    folder = Path(OUTPUT_DIR) / context['job_id']
                    if folder.is_symlink() or (folder / name).is_symlink():
                        raise ValueError('Invalid render artifact')
                    return folder / name
                source = artifact(result['outputUrl'])
                clean = artifact(result['cleanOutputUrl']) if result.get('cleanOutputUrl') else None
                pack = await asyncio.to_thread(publishing_store.save_render, context['job_id'], context['index'], source,
                                               context['layers'], clean, context['revision'])
                restore_generated_job(context['job_id'], pack)
                clip = next(c for c in pack['clips'] if c['index'] == context['index'])
                result.update(video_url=f"/api/generated/{context['job_id']}/clips/{clip['filename']}", pack=pack)
                context['saved'] = result
            except (ValueError, OSError, KeyError):
                result.update(status='error', error='MP4 rendered, but archival failed or the pack changed. Original/previous files retained; retrieve the service output before retrying.')
        return result


class EffectsGenerateRequest(BaseModel):
    job_id: str
    clip_index: int
    input_filename: Optional[str] = None

@app.post("/api/effects/generate")
async def generate_effects_config(
    req: EffectsGenerateRequest,
    request: Request,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Generate structured EffectsConfig JSON for Remotion rendering via Gemini AI."""
    if not x_gemini_key:
        require_local_pack_request(request)
        verify_authenticated_session(request)
    if req.job_id not in jobs:
        try:
            restore_generated_job(req.job_id)
        except (OSError, ValueError):
            pass
    final_api_key = x_gemini_key or os.environ.get("GEMINI_API_KEY")

    if not final_api_key:
        raise HTTPException(status_code=400, detail="Gemini is not configured for effects generation")

    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[req.job_id]
    if 'result' not in job or 'clips' not in job['result']:
        raise HTTPException(status_code=400, detail="Job result not available")

    try:
        # Resolve input path
        if req.input_filename:
            safe_name = os.path.basename(req.input_filename)
            input_path = os.path.join(job_workdir(req.job_id), safe_name)
        else:
            clip = next(c for position, c in enumerate(job['result']['clips']) if c.get('source_index', position) == req.clip_index)
            filename = clip['video_url'].split('/')[-1]
            input_path = os.path.join(job_workdir(req.job_id), filename)

        if not os.path.exists(input_path):
            raise HTTPException(status_code=404, detail="Clip file is no longer available. Reopen the saved pack.")

        def run_effects_generation():
            editor = VideoEditor(api_key=final_api_key)

            # Create safe ASCII filename to avoid encoding issues
            safe_filename = f"temp_effects_{req.job_id}_{uuid.uuid4().hex}.mp4"
            safe_input_path = os.path.join(job_workdir(req.job_id), safe_filename)
            try:
                shutil.copy(editing_input(req.job_id, input_path), safe_input_path)
                # Upload video to Gemini
                vid_file = editor.upload_video(safe_input_path)

                # Get video metadata via ffprobe
                probe_cmd = [
                    'ffprobe', '-v', 'error',
                    '-select_streams', 'v:0',
                    '-show_entries', 'stream=width,height,r_frame_rate,duration',
                    '-show_entries', 'format=duration',
                    '-of', 'json',
                    safe_input_path
                ]
                probe_result = subprocess.check_output(probe_cmd, timeout=15).decode().strip()
                probe_data = json.loads(probe_result)

                stream = probe_data.get('streams', [{}])[0]
                width = int(stream.get('width', 1080))
                height = int(stream.get('height', 1920))

                # Parse fps from r_frame_rate (e.g. "30/1")
                r_frame_rate = stream.get('r_frame_rate', '30/1')
                num, den = r_frame_rate.split('/')
                fps = round(int(num) / int(den), 2)

                # Get duration from stream or format
                duration = float(stream.get('duration', 0))
                if duration == 0:
                    duration = float(probe_data.get('format', {}).get('duration', 0))

                # Load transcript from metadata
                transcript = None
                try:
                    meta_files = glob.glob(os.path.join(job_workdir(req.job_id), "*_metadata.json"))
                    if meta_files:
                        with open(meta_files[0], 'r') as f:
                            data = json.load(f)
                            transcript = data.get('transcript')
                except Exception as e:
                    print(f"[warning] Could not load transcript for effects config: {e}")

                # Generate effects config
                effects_config = editor.get_effects_config(
                    vid_file, duration, fps=fps, width=width, height=height, transcript=transcript
                )

                return effects_config
            finally:
                if os.path.exists(safe_input_path):
                    os.remove(safe_input_path)

        loop = asyncio.get_event_loop()
        effects_config = await loop.run_in_executor(None, run_effects_generation)

        if effects_config is None:
            raise HTTPException(status_code=500, detail="Failed to generate effects config from Gemini")

        return {"effects": effects_config}

    except HTTPException:
        raise
    except (TimeoutError, subprocess.TimeoutExpired):
        raise HTTPException(504, 'Effects request timed out. Original retained; no automatic retry.') from None
    except Exception as error:
        code = getattr(error, 'code', None)
        if code in (401, 403, 429):
            raise HTTPException(code, 'Gemini rejected the effects request. Check credentials and quota; no automatic retry.') from None
        print(f'Effects generation failed: {type(error).__name__}')
        raise HTTPException(502, 'Effects generation unavailable. Original retained; no automatic retry.') from None


@app.post("/api/subtitle")
async def add_subtitles(req: SubtitleRequest):
    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Reload job data from disk just in case metadata was updated
    job = jobs[req.job_id]
    
    # We need to access metadata.json to get the transcript
    output_dir = job_workdir(req.job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    
    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")
        
    with open(json_files[0], 'r') as f:
        data = json.load(f)
        
    transcript = data.get('transcript')
    if not transcript:
        raise HTTPException(status_code=400, detail="Transcript not found in metadata. Please process a new video.")
        
    clips = data.get('shorts', [])
    if req.clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")
        
    clip_data = clips[req.clip_index]
    
    # Video Path
    if req.input_filename:
        # Use chained file
        filename = os.path.basename(req.input_filename)
    else:
        # Fallback to standard naming
        filename = clip_data.get('video_url', '').split('/')[-1]
        if not filename:
             base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
             filename = f"{base_name}_clip_{req.clip_index+1}.mp4"
         
    input_path = os.path.join(output_dir, filename)
    if not os.path.exists(input_path):
        # Try looking for edited version if url implied it?
        # Just fail if not found.
        raise HTTPException(status_code=404, detail=f"Video file not found: {input_path}")
        
    # Define outputs
    srt_filename = f"subs_{req.clip_index}_{int(time.time())}.srt"
    srt_path = os.path.join(output_dir, srt_filename)
    
    # Output video
    # We create a new file "subtitled_..."
    output_filename = f"subtitled_{uuid.uuid4().hex}_{filename}"
    output_path = os.path.join(output_dir, output_filename)
    
    try:
        # 1. Generate SRT
        # Check if this is a dubbed video - if so, transcribe it fresh
        is_dubbed = filename.startswith("translated_")

        if is_dubbed:
            print(f"Dubbed video detected, transcribing audio for subtitles...")
            def run_transcribe_srt():
                return generate_srt_from_video(input_path, srt_path)

            loop = asyncio.get_event_loop()
            success = await loop.run_in_executor(None, run_transcribe_srt)
        else:
            from backend.editing.retention_polish import caption_timeline
            caption_source, start, end = caption_timeline(transcript, clip_data)
            success = generate_srt(caption_source, start, end, srt_path)

        if not success:
             raise HTTPException(status_code=400, detail="No words found for this clip range.")

        # 2. Burn Subtitles
        # Run in thread pool
        def run_burn():
             burn_subtitles(editing_input(req.job_id, input_path), srt_path, output_path,
                           alignment=req.position, fontsize=req.font_size,
                           font_name=req.font_name, font_color=req.font_color,
                           border_color=req.border_color, border_width=req.border_width,
                           bg_color=req.bg_color, bg_opacity=req.bg_opacity,
                           word_spacing=req.word_spacing)
        
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, run_burn)
        
    except Exception as e:
        print(f"[error] Subtitle Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
        
    # 3. Update Result and Metadata
    # Update InMemory Jobs
    if req.clip_index < len(job['result']['clips']):
         job['result']['clips'][req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"
    
    # Update Metadata on Disk (Persistence)
    try:
        if req.clip_index < len(clips):
            clips[req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"
            # Update the main data structure
            data['shorts'] = clips
            
            # Write back
            with open(json_files[0], 'w') as f:
                json.dump(data, f, indent=4)
                print(f"[ok] Metadata updated with subtitled video for clip {req.clip_index}")
    except Exception as e:
        print(f"[warning] Failed to update metadata.json: {e}")
        # Non-critical, but good for persistence

    return {
        "success": True,
        "new_video_url": persist_legacy_render(req.job_id, req.clip_index, output_path)
    }

class HookRequest(BaseModel):
    job_id: str
    clip_index: int
    text: str
    input_filename: Optional[str] = None
    position: Optional[str] = "top" # top, center, bottom
    size: Optional[str] = "M" # S, M, L

@app.post("/api/hook")
async def add_hook(req: HookRequest):
    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = jobs[req.job_id]
    output_dir = job_workdir(req.job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    
    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")
        
    with open(json_files[0], 'r') as f:
        data = json.load(f)
        
    clips = data.get('shorts', [])
    if req.clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")
        
    clip_data = clips[req.clip_index]
    
    # Video Path
    if req.input_filename:
        filename = os.path.basename(req.input_filename)
    else:
        filename = clip_data.get('video_url', '').split('/')[-1]
        if not filename:
             base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
             filename = f"{base_name}_clip_{req.clip_index+1}.mp4"
         
    input_path = os.path.join(output_dir, filename)
    if not os.path.exists(input_path):
        raise HTTPException(status_code=404, detail=f"Video file not found: {input_path}")
        
    # Output video
    output_filename = f"hook_{uuid.uuid4().hex}_{filename}"
    output_path = os.path.join(output_dir, output_filename)
    
    # Map Size to Scale
    size_map = {"S": 0.8, "M": 1.0, "L": 1.3}
    font_scale = size_map.get(req.size, 1.0)
    
    try:
        # Run in thread pool
        def run_hook():
             add_hook_to_video(editing_input(req.job_id, input_path), req.text, output_path, position=req.position, font_scale=font_scale)
        
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, run_hook)
        
    except Exception as e:
        print(f"[error] Hook Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
        
    # Update Persistence (Same logic as subtitles)
    # Update InMemory Jobs
    if req.clip_index < len(job['result']['clips']):
         job['result']['clips'][req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"
    
    # Update Metadata on Disk
    try:
        if req.clip_index < len(clips):
            clips[req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"
            clips[req.clip_index]['hook_text'] = req.text
            clips[req.clip_index]['hook_summary'] = req.text
            data['shorts'] = clips
            with open(json_files[0], 'w') as f:
                json.dump(data, f, indent=4)
                print(f"[ok] Metadata updated with hook video and text for clip {req.clip_index}")
        # Write sidecar hook text
        hook_sidecar = f"{output_path}.hook.txt"
        with open(hook_sidecar, 'w', encoding='utf-8') as hf:
            hf.write(req.text)
    except Exception as e:
        print(f"[warning] Failed to update metadata.json or write sidecar: {e}")

    return {
        "success": True,
        "new_video_url": persist_legacy_render(req.job_id, req.clip_index, output_path)
    }

class TranslateRequest(BaseModel):
    job_id: str
    clip_index: int
    target_language: str
    source_language: Optional[str] = None
    input_filename: Optional[str] = None

@app.get("/api/translate/languages")
async def get_languages():
    """Return supported languages for translation."""
    return {"languages": get_supported_languages()}

@app.post("/api/translate")
async def translate_clip(
    req: TranslateRequest,
    x_elevenlabs_key: Optional[str] = Header(None, alias="X-ElevenLabs-Key")
):
    """Translate a video clip to a different language using ElevenLabs dubbing."""
    if not x_elevenlabs_key:
        raise HTTPException(status_code=400, detail="Missing X-ElevenLabs-Key header")

    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[req.job_id]
    output_dir = job_workdir(req.job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))

    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")

    with open(json_files[0], 'r') as f:
        data = json.load(f)

    clips = data.get('shorts', [])
    if req.clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")

    clip_data = clips[req.clip_index]

    # Video Path
    if req.input_filename:
        filename = os.path.basename(req.input_filename)
    else:
        filename = clip_data.get('video_url', '').split('/')[-1]
        if not filename:
             base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
             filename = f"{base_name}_clip_{req.clip_index+1}.mp4"

    input_path = os.path.join(output_dir, filename)
    if not os.path.exists(input_path):
        raise HTTPException(status_code=404, detail=f"Video file not found: {input_path}")

    # Output video with language suffix
    base, ext = os.path.splitext(filename)
    output_filename = f"translated_{req.target_language}_{uuid.uuid4().hex}_{base}{ext}"
    output_path = os.path.join(output_dir, output_filename)

    try:
        # Run translation in thread pool (blocking API calls)
        def run_translate():
            return translate_video(
                video_path=editing_input(req.job_id, input_path),
                output_path=output_path,
                target_language=req.target_language,
                api_key=x_elevenlabs_key,
                source_language=req.source_language,
            )

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, run_translate)

    except Exception as e:
        print(f"[error] Translation Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Update InMemory Jobs
    if req.clip_index < len(job['result']['clips']):
         job['result']['clips'][req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"

    # Update Metadata on Disk
    try:
        if req.clip_index < len(clips):
            clips[req.clip_index]['video_url'] = f"/videos/{req.job_id}/{output_filename}"
            data['shorts'] = clips
            with open(json_files[0], 'w') as f:
                json.dump(data, f, indent=4)
                print(f"[ok] Metadata updated with translated video for clip {req.clip_index}")
    except Exception as e:
        print(f"[warning] Failed to update metadata.json: {e}")

    return {
        "success": True,
        "new_video_url": persist_legacy_render(req.job_id, req.clip_index, output_path)
    }

class SocialPostRequest(BaseModel):
    job_id: str
    clip_index: int
    api_key: str
    user_id: str
    platforms: List[str] # ["tiktok", "instagram", "youtube"]
    # Optional overrides if frontend wants to edit them
    title: Optional[str] = None
    description: Optional[str] = None
    scheduled_date: Optional[str] = None # ISO-8601 string
    timezone: Optional[str] = "UTC"

import httpx

@app.post("/api/social/post")
async def post_to_socials(req: SocialPostRequest):
    if req.job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = jobs[req.job_id]
    if 'result' not in job or 'clips' not in job['result']:
        raise HTTPException(status_code=400, detail="Job result not available")
        
    try:
        clip = job['result']['clips'][req.clip_index]
        # Video URL is relative /videos/..., we need absolute file path
        # clip['video_url'] is like "/videos/{job_id}/{filename}"
        # We constructed it as: f"/videos/{job_id}/{clip_filename}"
        # And file is at f"{OUTPUT_DIR}/{job_id}/{clip_filename}"
        
        filename = clip['video_url'].split('/')[-1]
        file_path = os.path.join(job_workdir(req.job_id), filename)
        
        if not os.path.exists(file_path):
             raise HTTPException(status_code=404, detail=f"Video file not found: {file_path}")

        # Construct parameters for Upload-Post API
        # Fallbacks
        final_title = req.title or clip.get('title', 'Viral Short')
        final_description = req.description or clip.get('video_description_for_instagram') or clip.get('video_description_for_tiktok') or "Check this out!"
        
        # Prepare form data
        url = "https://api.upload-post.com/api/upload"
        headers = {
            "Authorization": f"Apikey {req.api_key}"
        }
        
        # Prepare data as dict (httpx handles lists for multiple values)
        data_payload = {
            "user": req.user_id,
            "title": final_title,
            "platform[]": req.platforms, # Pass list directly
            "async_upload": "true"  # Enable async upload
        }

        # Add scheduling if present
        if req.scheduled_date:
            data_payload["scheduled_date"] = req.scheduled_date
            if req.timezone:
                data_payload["timezone"] = req.timezone
        
        # Add Platform specifics
        if "tiktok" in req.platforms:
             data_payload["tiktok_title"] = final_description
             
        if "instagram" in req.platforms:
             data_payload["instagram_title"] = final_description
             data_payload["media_type"] = "REELS"

        if "youtube" in req.platforms:
             yt_title = req.title or clip.get('video_title_for_youtube_short', final_title)
             data_payload["youtube_title"] = yt_title
             data_payload["youtube_description"] = final_description
             data_payload["privacyStatus"] = "public"

        # Send File
        # httpx AsyncClient requires async file reading or bytes. 
        # Since we have MAX_FILE_SIZE_MB, reading into memory is safe-ish.
        with open(file_path, "rb") as f:
            file_content = f.read()
            
        files = {
            "video": (filename, file_content, "video/mp4")
        }

        # Switch to synchronous Client to avoid "sync request with AsyncClient" error with multipart/files
        with httpx.Client(timeout=120.0) as client:
            print(f"Sending to Upload-Post for platforms: {req.platforms}")
            response = client.post(url, headers=headers, data=data_payload, files=files)
            
        if response.status_code not in [200, 201, 202]: # Added 201
             print(f"[error] Upload-Post Error: {response.text}")
             raise HTTPException(status_code=response.status_code, detail=f"Vendor API Error: {response.text}")

        return response.json()

    except Exception as e:
        print(f"[error] Social Post Exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/social/user")
async def get_social_user(api_key: str = Header(..., alias="X-Upload-Post-Key")):
    """Proxy to fetch user ID from Upload-Post"""
    if not api_key:
         raise HTTPException(status_code=400, detail="Missing X-Upload-Post-Key header")
         
    url = "https://api.upload-post.com/api/uploadposts/users"
    print(f"Fetching User ID from: {url}")
    headers = {"Authorization": f"Apikey {api_key}"}
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[error] Upload-Post User Fetch Error: {resp.text}")
                raise HTTPException(status_code=resp.status_code, detail=f"Failed to fetch user: {resp.text}")
            
            data = resp.json()
            print(f"Upload-Post User Response: {data}")
            
            user_id = None
            # The structure is {'success': True, 'profiles': [{'username': '...'}, ...]}
            profiles_list = []
            if isinstance(data, dict):
                 raw_profiles = data.get('profiles', [])
                 if isinstance(raw_profiles, list):
                     for p in raw_profiles:
                         username = p.get('username')
                         if username:
                             # Determine connected platforms
                             socials = p.get('social_accounts', {})
                             connected = []
                             # Check typical platforms
                             for platform in ['tiktok', 'instagram', 'youtube']:
                                 account_info = socials.get(platform)
                                 # If it's a dict and typically has data, or just not empty string
                                 if isinstance(account_info, dict):
                                     connected.append(platform)
                             
                             profiles_list.append({
                                 "username": username,
                                 "connected": connected
                             })
            
            if not profiles_list:
                # Fallback if no profiles found
                return {"profiles": [], "error": "No profiles found"}
                
            return {"profiles": profiles_list}
            
            
        except Exception as e:
             raise HTTPException(status_code=500, detail=str(e))

# --- Thumbnail Studio Endpoints ---

@app.post("/api/thumbnail/upload")
async def thumbnail_upload(
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
):
    """Upload video and start background Whisper transcription immediately."""
    if not url and not file:
        raise HTTPException(status_code=400, detail="Must provide URL or File")

    if url:
        try:
            url = validate_youtube_url(url)
        except YouTubeDownloadError as error:
            raise HTTPException(400, str(error)) from None
        if DISABLE_YOUTUBE_URL:
            raise HTTPException(403, 'YouTube URL ingest is disabled on this deployment.')

    session_id = str(uuid.uuid4())
    transcript_event = asyncio.Event()

    # Save file if uploaded directly
    video_path = None
    if file:
        video_path = os.path.join(UPLOAD_DIR, f"thumb_{session_id}_{file.filename}")
        with open(video_path, "wb") as buffer:
            content = await file.read()
            buffer.write(content)

    # Initialize session
    thumbnail_sessions[session_id] = {
        "video_path": video_path,
        "transcript_event": transcript_event,
        "transcript_ready": False,
        "transcript": None,
        "transcript_segments": [],
        "video_duration": 0,
        "language": "en",
        "context": "",
        "titles": [],
        "conversation": [],
        "_url": url,  # Store URL for deferred download
    }

    async def run_background_whisper():
        try:
            vpath = video_path
            # Download YouTube video if URL was provided
            if not vpath and url:
                from backend.editing.main import download_youtube_video
                loop = asyncio.get_event_loop()
                vpath, _ = await loop.run_in_executor(None, download_youtube_video, url, UPLOAD_DIR)
                thumbnail_sessions[session_id]["video_path"] = vpath

            from backend.editing.main import transcribe_video
            loop = asyncio.get_event_loop()
            transcript = await loop.run_in_executor(None, transcribe_video, vpath)
            segments = transcript.get("segments", [])
            duration = segments[-1]["end"] if segments else 0

            thumbnail_sessions[session_id].update({
                "transcript_ready": True,
                "transcript": transcript,
                "transcript_segments": segments,
                "video_duration": duration,
                "language": transcript.get("language", "en"),
            })
            print(f"[ok] [Thumbnail] Background Whisper complete for session {session_id}")
        except Exception as e:
            print(f"[error] [Thumbnail] Background Whisper failed: {e}")
            thumbnail_sessions[session_id]["transcript_error"] = str(e)
        finally:
            transcript_event.set()

    asyncio.create_task(run_background_whisper())

    return {"session_id": session_id}


@app.post("/api/thumbnail/analyze")
async def thumbnail_analyze(
    request: Request,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
    session_id: Optional[str] = Form(None),
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Analyze a video and suggest viral YouTube titles."""
    api_key = x_gemini_key
    if not api_key:
        raise HTTPException(status_code=400, detail="Missing X-Gemini-Key header")

    pre_transcript = None

    # Check for pre-existing session with background Whisper
    if session_id and session_id in thumbnail_sessions:
        session = thumbnail_sessions[session_id]

        # Wait for background Whisper to complete
        transcript_event = session.get("transcript_event")
        if transcript_event:
            print(f"[Thumbnail] Waiting for background Whisper to finish...")
            await transcript_event.wait()

        if session.get("transcript_error"):
            raise HTTPException(status_code=500, detail=f"Transcription failed: {session['transcript_error']}")

        video_path = session["video_path"]
        if not video_path or not os.path.exists(video_path):
            raise HTTPException(status_code=404, detail="Video file not found in session")

        if session.get("transcript_ready"):
            pre_transcript = session["transcript"]
    else:
        # No pre-existing session — need file or URL
        if not url and not file:
            raise HTTPException(status_code=400, detail="Must provide URL, File, or session_id")

        session_id = str(uuid.uuid4())

        if url:
            if DISABLE_YOUTUBE_URL:
                raise HTTPException(403, 'YouTube URL ingest is disabled on this deployment.')
            from backend.editing.main import download_youtube_video
            try:
                video_path, _ = download_youtube_video(validate_youtube_url(url), UPLOAD_DIR)
            except YouTubeDownloadError as error:
                raise HTTPException(400, str(error)) from None
        else:
            video_path = os.path.join(UPLOAD_DIR, f"thumb_{session_id}_{file.filename}")
            with open(video_path, "wb") as buffer:
                content = await file.read()
                buffer.write(content)

    try:
        # Run analysis in thread pool (skips Whisper if pre_transcript is available)
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, analyze_video_for_titles, api_key, video_path, pre_transcript)

        # Store/update session context
        if session_id not in thumbnail_sessions:
            thumbnail_sessions[session_id] = {}

        thumbnail_sessions[session_id].update({
            "context": result.get("transcript_summary", ""),
            "titles": result.get("titles", []),
            "language": result.get("language", "en"),
            "conversation": thumbnail_sessions[session_id].get("conversation", []),
            "video_path": video_path,
            "transcript_segments": result.get("segments", []),
            "video_duration": result.get("video_duration", 0)
        })

        return {
            "session_id": session_id,
            "titles": result.get("titles", []),
            "context": result.get("transcript_summary", ""),
            "language": result.get("language", "en"),
            "recommended": result.get("recommended", [])
        }

    except Exception as e:
        print(f"[error] Thumbnail Analyze Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class ThumbnailTitlesRequest(BaseModel):
    session_id: Optional[str] = None
    message: Optional[str] = None
    title: Optional[str] = None

@app.post("/api/thumbnail/titles")
async def thumbnail_titles(
    req: ThumbnailTitlesRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Refine title suggestions or accept a manual title."""
    api_key = x_gemini_key
    if not api_key:
        raise HTTPException(status_code=400, detail="Missing X-Gemini-Key header")

    # Manual title mode - just create a session with the user's title
    if req.title:
        session_id = req.session_id or str(uuid.uuid4())
        if session_id not in thumbnail_sessions:
            thumbnail_sessions[session_id] = {
                "context": "",
                "titles": [req.title],
                "language": "en",
                "conversation": []
            }
        return {"session_id": session_id, "titles": [req.title]}

    # Refinement mode
    if not req.session_id or req.session_id not in thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    if not req.message:
        raise HTTPException(status_code=400, detail="Must provide message or title")

    session = thumbnail_sessions[req.session_id]

    # Add user message to conversation history
    session["conversation"].append({"role": "user", "content": req.message})

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            refine_titles,
            api_key,
            session["context"],
            req.message,
            session["conversation"]
        )

        new_titles = result.get("titles", [])
        session["titles"] = new_titles
        session["conversation"].append({"role": "assistant", "content": json.dumps(new_titles)})

        return {"titles": new_titles}

    except Exception as e:
        print(f"[error] Thumbnail Titles Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/thumbnail/generate")
async def thumbnail_generate(
    request: Request,
    session_id: str = Form(...),
    title: str = Form(...),
    extra_prompt: str = Form(""),
    count: int = Form(3),
    face: Optional[UploadFile] = File(None),
    background: Optional[UploadFile] = File(None),
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Generate YouTube thumbnails with Gemini image generation."""
    api_key = x_gemini_key
    if not api_key:
        raise HTTPException(status_code=400, detail="Missing X-Gemini-Key header")

    # Clamp count
    count = min(max(1, count), 6)

    # Save optional uploaded images
    face_path = None
    bg_path = None
    thumb_upload_dir = os.path.join(UPLOAD_DIR, f"thumb_{session_id}")
    os.makedirs(thumb_upload_dir, exist_ok=True)

    try:
        if face and face.filename:
            face_path = os.path.join(thumb_upload_dir, f"face_{face.filename}")
            with open(face_path, "wb") as f:
                f.write(await face.read())

        if background and background.filename:
            bg_path = os.path.join(thumb_upload_dir, f"bg_{background.filename}")
            with open(bg_path, "wb") as f:
                f.write(await background.read())

        # Get video context from session (transcript summary from analysis step)
        video_context = ""
        if session_id in thumbnail_sessions:
            video_context = thumbnail_sessions[session_id].get("context", "")

        # Run generation in thread pool
        loop = asyncio.get_event_loop()
        thumbnails = await loop.run_in_executor(
            None,
            generate_thumbnail,
            api_key,
            title,
            session_id,
            face_path,
            bg_path,
            extra_prompt,
            count,
            video_context
        )

        if not thumbnails:
            raise HTTPException(status_code=500, detail="Thumbnail generation failed. Please check your Gemini API key has access to image generation (gemini-3.1-flash-image-preview model).")

        return {"thumbnails": thumbnails}

    except HTTPException:
        raise
    except Exception as e:
        print(f"[error] Thumbnail Generate Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class ThumbnailDescribeRequest(BaseModel):
    session_id: str
    title: str

@app.post("/api/thumbnail/describe")
async def thumbnail_describe(
    req: ThumbnailDescribeRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key")
):
    """Generate a YouTube description with chapters from the transcript."""
    api_key = x_gemini_key
    if not api_key:
        raise HTTPException(status_code=400, detail="Missing X-Gemini-Key header")

    if req.session_id not in thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    session = thumbnail_sessions[req.session_id]
    segments = session.get("transcript_segments", [])
    if not segments:
        raise HTTPException(status_code=400, detail="No transcript segments available. Please analyze a video first.")

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            generate_youtube_description,
            api_key,
            req.title,
            segments,
            session.get("language", "en"),
            session.get("video_duration", 0)
        )
        return {"description": result.get("description", "")}

    except Exception as e:
        print(f"[error] Thumbnail Describe Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/thumbnail/publish")
async def thumbnail_publish(
    background_tasks: BackgroundTasks,
    session_id: str = Form(...),
    title: str = Form(...),
    description: str = Form(...),
    thumbnail_url: str = Form(...),
    api_key: str = Form(...),
    user_id: str = Form(...),
):
    """Kick off a background upload to YouTube via Upload-Post and return immediately."""
    if session_id not in thumbnail_sessions:
        raise HTTPException(status_code=404, detail="Session not found")

    session = thumbnail_sessions[session_id]
    video_path = session.get("video_path")
    if not video_path or not os.path.exists(video_path):
        raise HTTPException(status_code=404, detail="Original video file not found")

    # Resolve thumbnail path from URL
    thumb_relative = thumbnail_url.lstrip("/")
    if thumb_relative.startswith("thumbnails/"):
        thumb_path = os.path.join(OUTPUT_DIR, thumb_relative)
    else:
        thumb_path = os.path.join(THUMBNAILS_DIR, thumb_relative)

    if not os.path.exists(thumb_path):
        raise HTTPException(status_code=404, detail=f"Thumbnail file not found: {thumb_path}")

    # Generate a unique ID for this publish job so the frontend can poll
    publish_id = str(uuid.uuid4())
    publish_jobs[publish_id] = {"status": "uploading", "result": None, "error": None}

    def do_upload():
        """Runs in a thread via BackgroundTasks — does the actual multipart upload."""
        try:
            upload_url = "https://api.upload-post.com/api/upload"
            headers = {"Authorization": f"Apikey {api_key}"}
            data_payload = {
                "user": user_id,
                "platform[]": ["youtube"],
                "title": title,          # required base field (fallback)
                "async_upload": "true",
                "youtube_title": title,
                "youtube_description": description,
                "privacyStatus": "public",
            }
            video_filename = os.path.basename(video_path)
            thumb_filename = os.path.basename(thumb_path)

            print(f"[Thumbnail] Publishing to YouTube via Upload-Post... (publish_id={publish_id})")
            with open(video_path, "rb") as vf, open(thumb_path, "rb") as tf:
                files = {
                    "video": (video_filename, vf.read(), "video/mp4"),
                    "thumbnail": (thumb_filename, tf.read(), "image/jpeg"),
                }

            # Use a long timeout — video uploads can take several minutes
            with httpx.Client(timeout=600.0) as client:
                response = client.post(upload_url, headers=headers, data=data_payload, files=files)

            if response.status_code not in [200, 201, 202]:
                err = f"Upload-Post API Error ({response.status_code}): {response.text}"
                print(f"[error] {err}")
                publish_jobs[publish_id]["status"] = "failed"
                publish_jobs[publish_id]["error"] = err
            else:
                print(f"[ok] [Thumbnail] Published successfully (publish_id={publish_id})")
                publish_jobs[publish_id]["status"] = "done"
                publish_jobs[publish_id]["result"] = response.json()

        except Exception as e:
            err = str(e)
            print(f"[error] Thumbnail Publish Background Error: {err}")
            publish_jobs[publish_id]["status"] = "failed"
            publish_jobs[publish_id]["error"] = err

    background_tasks.add_task(do_upload)
    return {"publish_id": publish_id, "status": "uploading"}


@app.get("/api/thumbnail/publish/status/{publish_id}")
async def thumbnail_publish_status(publish_id: str):
    """Poll the status of a background publish job."""
    if publish_id not in publish_jobs:
        raise HTTPException(status_code=404, detail="Publish job not found")
    return publish_jobs[publish_id]


# @app.get("/api/gallery/clips")
# async def get_gallery_clips(limit: int = 20, offset: int = 0, refresh: bool = False):
#     """
#     Fetch clips from S3 for the gallery with pagination.
#
#     Args:
#         limit: Number of clips to return (default 20, max 100)
#         offset: Starting position for pagination
#         refresh: Force refresh cache
#     """
#     try:
#         # Clamp limit to reasonable values
#         limit = min(max(1, limit), 100)
#
#         # Get clips (uses cache internally)
#         all_clips = list_all_clips(limit=limit + offset, force_refresh=refresh)
#
#         # Apply offset for pagination
#         clips = all_clips[offset:offset + limit]
#
#         return {
#             "clips": clips,
#             "total": len(all_clips),
#             "limit": limit,
#             "offset": offset,
#             "has_more": len(all_clips) > offset + limit
#         }
#     except Exception as e:
#         print(f"[error] Gallery Error: {e}")
#         raise HTTPException(status_code=500, detail=str(e))


# ═══════════════════════════════════════════════════════════════════════
# SaaSShorts: AI UGC Video Generator for SaaS Products
# ═══════════════════════════════════════════════════════════════════════

from backend.integrations.saasshorts import (
    scrape_website,
    research_saas_online,
    analyze_saas,
    generate_scripts,
    generate_full_video,
    generate_actor_images,
    get_elevenlabs_voices,
    DEFAULT_VOICES,
)

# State for SaaSShorts jobs (separate from video processing jobs)
saas_jobs: Dict[str, Dict] = {}


class SaaSAnalyzeRequest(BaseModel):
    url: Optional[str] = None
    description: Optional[str] = None  # Manual product/business description
    num_scripts: int = 3
    style: str = "ugc"
    language: str = "en"
    actor_gender: str = "female"


@app.post("/api/saasshorts/analyze")
async def saasshorts_analyze(
    req: SaaSAnalyzeRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
):
    """Analyze a URL or manual description and generate video scripts."""
    gemini_key = x_gemini_key or os.environ.get("GEMINI_API_KEY")
    if not gemini_key:
        raise HTTPException(status_code=400, detail="Missing Gemini API Key")

    if not req.url and not req.description:
        raise HTTPException(status_code=400, detail="Provide a URL or a product description")

    try:
        loop = asyncio.get_event_loop()

        def run_analysis():
            web_research = None

            if req.url and req.url.strip():
                # URL provided: full scrape + research pipeline
                scraped = scrape_website(req.url)
                web_research = research_saas_online(req.url, gemini_key)
                analysis = analyze_saas(scraped, gemini_key, web_research=web_research)
            else:
                # Manual description: build analysis from description
                analysis = {
                    "product_name": req.description.split(",")[0].strip()[:60] if req.description else "Product",
                    "description": req.description,
                    "value_proposition": req.description,
                    "target_audience": "general audience",
                    "key_features": [req.description],
                    "pain_points": [],
                    "tone": "casual and authentic",
                }

            scripts = generate_scripts(analysis, gemini_key, req.num_scripts, req.style, req.language, req.actor_gender)
            return {
                "analysis": analysis,
                "scripts": scripts,
                "web_research": web_research,
            }

        result = await loop.run_in_executor(None, run_analysis)
        return result

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SaaSActorRequest(BaseModel):
    actor_description: str
    num_options: int = 3
    product_description: Optional[str] = None


@app.post("/api/saasshorts/actor-upload")
async def saasshorts_actor_upload(file: UploadFile = File(...)):
    """Upload a custom actor image (stored locally only, not S3)."""
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")

    try:
        content = await file.read()

        # Validate minimum size
        if len(content) < 1000:
            raise HTTPException(status_code=400, detail="File too small to be a valid image")

        upload_id = uuid.uuid4().hex[:8]
        upload_dir = os.path.join(OUTPUT_DIR, "actor_uploads")
        os.makedirs(upload_dir, exist_ok=True)
        filename = f"custom_{upload_id}.png"
        file_path = os.path.join(upload_dir, filename)

        with open(file_path, "wb") as f:
            f.write(content)

        return {"url": f"/videos/actor_uploads/{filename}"}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/saasshorts/actor-options")
async def saasshorts_actor_options(
    req: SaaSActorRequest,
    x_fal_key: Optional[str] = Header(None, alias="X-Fal-Key"),
):
    """Generate multiple actor image options for the user to choose from."""
    fal_key = x_fal_key
    if not fal_key:
        raise HTTPException(status_code=400, detail="Missing fal.ai API Key")

    try:
        job_id = str(uuid.uuid4())
        out_dir = os.path.join(OUTPUT_DIR, f"saas_actors_{job_id}")
        os.makedirs(out_dir, exist_ok=True)

        loop = asyncio.get_running_loop()
        import functools
        paths = await loop.run_in_executor(
            None,
            functools.partial(
                generate_actor_images,
                req.actor_description, fal_key, out_dir, "actor", req.num_options,
                product_description=req.product_description,
            ),
        )

        # Upload each actor image to public S3 with description
        desc = req.actor_description
        if req.product_description:
            desc += f" (holding {req.product_description})"
        urls = []
        for p in paths:
            s3_url = upload_actor_to_s3(p, description=desc)
            if s3_url:
                urls.append(s3_url)
            else:
                # Fallback to local URL if S3 fails
                urls.append(f"/videos/saas_actors_{job_id}/{os.path.basename(p)}")

        return {"images": urls}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/saasshorts/gallery")
async def saasshorts_video_gallery(limit: int = 50):
    """List all UGC videos from the public gallery."""
    try:
        loop = asyncio.get_running_loop()
        videos = await loop.run_in_executor(None, list_video_gallery, limit)
        return {"videos": videos, "total": len(videos)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SaaSPostRequest(BaseModel):
    job_id: str
    api_key: str
    user_id: str
    platforms: List[str]
    title: Optional[str] = None
    description: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: Optional[str] = "UTC"


@app.post("/api/saasshorts/post")
async def saasshorts_post_to_socials(req: SaaSPostRequest):
    """Post an AI Shorts video to social media via Upload-Post."""
    if req.job_id not in saas_jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = saas_jobs[req.job_id]
    result = job.get("result")
    if not result or not result.get("video_url"):
        raise HTTPException(status_code=400, detail="No video available for this job")

    try:
        # Resolve video file path
        video_url = result["video_url"]  # e.g. /videos/saas_xxx/slug_final.mp4
        rel_path = video_url.replace("/videos/", "")
        file_path = os.path.join(OUTPUT_DIR, rel_path)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Video file not found")

        script = result.get("script", {})
        final_title = req.title or script.get("title", "AI Short")
        final_description = req.description or script.get("caption", "")
        if not final_description:
            final_description = script.get("full_narration", "Check this out!")

        url = "https://api.upload-post.com/api/upload"
        headers = {"Authorization": f"Apikey {req.api_key}"}

        data_payload = {
            "user": req.user_id,
            "title": final_title,
            "platform[]": req.platforms,
            "async_upload": "true",
        }

        if req.scheduled_date:
            data_payload["scheduled_date"] = req.scheduled_date
            if req.timezone:
                data_payload["timezone"] = req.timezone

        if "tiktok" in req.platforms:
            data_payload["tiktok_title"] = final_description
        if "instagram" in req.platforms:
            data_payload["instagram_title"] = final_description
            data_payload["media_type"] = "REELS"
        if "youtube" in req.platforms:
            data_payload["youtube_title"] = final_title
            data_payload["youtube_description"] = final_description
            data_payload["privacyStatus"] = "public"

        filename = os.path.basename(file_path)
        with open(file_path, "rb") as f:
            file_content = f.read()

        files = {"video": (filename, file_content, "video/mp4")}

        with httpx.Client(timeout=120.0) as client:
            print(f"[AI Shorts] Sending to Upload-Post: {req.platforms}")
            response = client.post(url, headers=headers, data=data_payload, files=files)

        if response.status_code not in [200, 201, 202]:
            raise HTTPException(status_code=response.status_code, detail=f"Upload-Post Error: {response.text}")

        return response.json()

    except HTTPException:
        raise
    except Exception as e:
        print(f"[error] [AI Shorts] Post Exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/gallery", response_class=HTMLResponse)
async def gallery_html_page():
    """SEO gallery page with all generated UGC videos."""
    import html as html_mod
    loop = asyncio.get_running_loop()
    videos = await loop.run_in_executor(None, list_video_gallery, 100)

    cards_html = ""
    ld_items = []
    for i, v in enumerate(videos):
        title = html_mod.escape(v.get("title", "Untitled"))
        video_url = v.get("video_url", "")
        actor_url = v.get("actor_url", "")
        video_id = v.get("video_id", "")
        duration = v.get("duration", 0)
        mode = v.get("video_mode", "")
        product = html_mod.escape(v.get("product_name", ""))
        caption = html_mod.escape(v.get("caption", "")[:120])

        mode_badge = '<span style="background:#22c55e;color:#000;padding:2px 8px;border-radius:9999px;font-size:10px;font-weight:700">LOW COST</span>' if mode == "lowcost" else '<span style="background:#8b5cf6;color:#fff;padding:2px 8px;border-radius:9999px;font-size:10px;font-weight:700">PREMIUM</span>'

        cards_html += f'''
        <a href="/video/{video_id}" style="text-decoration:none;color:inherit">
          <div style="background:#18181b;border-radius:16px;overflow:hidden;border:1px solid #27272a;transition:transform 0.2s" onmouseover="this.style.transform='scale(1.02)'" onmouseout="this.style.transform='scale(1)'">
            <div style="position:relative;aspect-ratio:9/16;background:#000">
              <video src="{video_url}" poster="{actor_url}" muted playsinline preload="metadata"
                     onmouseenter="this.play()" onmouseleave="this.pause();this.currentTime=0"
                     style="width:100%;height:100%;object-fit:cover"></video>
              <div style="position:absolute;top:8px;right:8px">{mode_badge}</div>
            </div>
            <div style="padding:12px">
              <h2 style="font-size:14px;font-weight:600;margin:0 0 4px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{title}</h2>
              <p style="font-size:11px;color:#71717a;margin:0">{duration:.0f}s · {product}</p>
            </div>
          </div>
        </a>'''

        ld_items.append(f'{{"@type":"ListItem","position":{i+1},"url":"https://openshorts.app/video/{video_id}","name":"{title}"}}')

    ld_json = f'{{"@context":"https://schema.org","@type":"CollectionPage","name":"AI UGC Video Gallery","mainEntity":{{"@type":"ItemList","numberOfItems":{len(videos)},"itemListElement":[{",".join(ld_items)}]}}}}'

    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI UGC Video Gallery | OpenShorts</title>
<meta name="description" content="Browse {len(videos)} AI-generated UGC marketing videos. Create viral TikTok and Instagram Reels for your SaaS product.">
<meta name="robots" content="index, follow">
<meta property="og:title" content="AI UGC Video Gallery | OpenShorts">
<meta property="og:type" content="website">
<meta property="og:description" content="Browse AI-generated UGC marketing videos for SaaS products.">
<script type="application/ld+json">{ld_json}</script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#0a0a0c;color:#e4e4e7;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:20px;padding:20px;max-width:1400px;margin:0 auto}}
nav{{padding:20px 40px;border-bottom:1px solid #27272a;display:flex;align-items:center;justify-content:space-between}}
h1{{font-size:28px;font-weight:700;padding:40px 20px 0;text-align:center}}
.subtitle{{text-align:center;color:#71717a;font-size:14px;padding:8px 20px 20px}}
.cta{{display:inline-block;background:#8b5cf6;color:#fff;padding:10px 24px;border-radius:12px;text-decoration:none;font-weight:600;font-size:14px}}
</style>
</head>
<body>
<nav><strong style="font-size:18px">OpenShorts</strong><a href="/" class="cta">Create Your Video</a></nav>
<h1>AI-Generated UGC Videos</h1>
<p class="subtitle">{len(videos)} videos generated · Low Cost & Premium modes</p>
<div class="grid">{cards_html}</div>
<div style="text-align:center;padding:40px"><a href="/" class="cta">Create Your Own UGC Video</a></div>
</body></html>'''


@app.get("/video/{video_id}", response_class=HTMLResponse)
async def video_html_page(video_id: str):
    """SEO individual video page with og:video meta tags."""
    import html as html_mod
    loop = asyncio.get_running_loop()
    videos = await loop.run_in_executor(None, list_video_gallery, 200)
    meta = next((v for v in videos if v.get("video_id") == video_id), None)
    if not meta:
        raise HTTPException(status_code=404, detail="Video not found")

    title = html_mod.escape(meta.get("title", "Untitled"))
    caption = html_mod.escape(meta.get("caption", ""))
    narration = html_mod.escape(meta.get("full_narration", ""))
    video_url = meta.get("video_url", "")
    actor_url = meta.get("actor_url", "")
    duration = meta.get("duration", 0)
    mode = meta.get("video_mode", "")
    product = html_mod.escape(meta.get("product_name", ""))
    product_url = html_mod.escape(meta.get("product_url", ""))
    language = meta.get("language", "en")
    hashtags = " ".join(meta.get("hashtags", []))
    cost = meta.get("cost_estimate", {}).get("total", 0)
    created = meta.get("created_at", "")
    actor_desc = html_mod.escape(meta.get("actor_description", ""))

    ld_json = f'{{"@context":"https://schema.org","@type":"VideoObject","name":"{title}","description":"{caption}","thumbnailUrl":"{actor_url}","contentUrl":"{video_url}","uploadDate":"{created}","duration":"PT{int(duration)}S","width":1080,"height":1920,"inLanguage":"{language}"}}'

    mode_label = "Low Cost" if mode == "lowcost" else "Premium"

    return f'''<!DOCTYPE html>
<html lang="{language}">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} - AI UGC Video | OpenShorts</title>
<meta name="description" content="{caption} {hashtags}">
<meta property="og:type" content="video.other">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{caption}">
<meta property="og:video" content="{video_url}">
<meta property="og:video:type" content="video/mp4">
<meta property="og:video:width" content="1080">
<meta property="og:video:height" content="1920">
<meta property="og:image" content="{actor_url}">
<meta name="twitter:card" content="player">
<meta name="twitter:title" content="{title}">
<meta name="twitter:image" content="{actor_url}">
<script type="application/ld+json">{ld_json}</script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#0a0a0c;color:#e4e4e7;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
nav{{padding:20px 40px;border-bottom:1px solid #27272a;display:flex;align-items:center;gap:16px}}
nav a{{color:#a1a1aa;text-decoration:none;font-size:14px}}
.container{{max-width:1000px;margin:0 auto;padding:40px 20px;display:grid;grid-template-columns:1fr 1fr;gap:40px}}
@media(max-width:768px){{.container{{grid-template-columns:1fr}}}}
video{{width:100%;border-radius:16px;background:#000}}
h1{{font-size:22px;font-weight:700;margin-bottom:8px}}
.meta{{color:#71717a;font-size:13px;margin-bottom:20px}}
.section{{margin-bottom:20px}}
.section h2{{font-size:13px;color:#71717a;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px}}
.section p{{font-size:14px;line-height:1.6}}
.badge{{display:inline-block;padding:3px 10px;border-radius:9999px;font-size:11px;font-weight:700}}
.cta{{display:inline-block;background:#8b5cf6;color:#fff;padding:10px 24px;border-radius:12px;text-decoration:none;font-weight:600;font-size:14px;margin-top:20px}}
</style>
</head>
<body>
<nav><strong>OpenShorts</strong><a href="/gallery">Gallery</a><span style="color:#3f3f46">›</span><span style="color:#e4e4e7;font-size:14px">{title}</span></nav>
<div class="container">
<div><video src="{video_url}" poster="{actor_url}" controls autoplay playsinline style="aspect-ratio:9/16;object-fit:cover"></video></div>
<div>
<h1>{title}</h1>
<p class="meta">{duration:.0f}s · {mode_label} · ${cost:.2f} · {product}</p>
<div class="section"><h2>Caption</h2><p>{caption}</p><p style="color:#8b5cf6;margin-top:4px">{hashtags}</p></div>
<div class="section"><h2>Script</h2><p>{narration}</p></div>
<div class="section"><h2>Actor</h2><p>{actor_desc}</p></div>
{f'<div class="section"><h2>Product</h2><p><a href="{product_url}" style="color:#8b5cf6" target="_blank">{product}</a></p></div>' if product_url else ''}
<a href="/gallery">← Back to Gallery</a>
<br><a href="/" class="cta">Create Your Own</a>
</div>
</div>
</body></html>'''


@app.get("/api/saasshorts/actor-gallery")
async def saasshorts_actor_gallery():
    """List all previously generated actor images from public S3."""
    try:
        loop = asyncio.get_running_loop()
        images = await loop.run_in_executor(None, list_actor_gallery)
        return {"images": images}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SaaSGenerateRequest(BaseModel):
    script: dict
    voice_id: Optional[str] = None
    actor_description: Optional[str] = None
    selected_actor_url: Optional[str] = None  # Pre-selected actor image URL
    retry_job_id: Optional[str] = None
    video_mode: str = "lowcost"  # "lowcost" or "premium"


@app.post("/api/saasshorts/generate")
async def saasshorts_generate(
    req: SaaSGenerateRequest,
    x_fal_key: Optional[str] = Header(None, alias="X-Fal-Key"),
    x_elevenlabs_key: Optional[str] = Header(None, alias="X-ElevenLabs-Key"),
):
    """Generate a SaaS UGC video from a script. Returns a job_id for polling."""
    fal_key = x_fal_key
    elevenlabs_key = x_elevenlabs_key

    if not fal_key:
        raise HTTPException(status_code=400, detail="Missing fal.ai API Key (X-Fal-Key header)")
    if not elevenlabs_key:
        raise HTTPException(status_code=400, detail="Missing ElevenLabs API Key (X-ElevenLabs-Key header)")

    # Support retry: reuse output_dir so cached assets (image, voice, head, broll) are kept
    reused = False
    if req.retry_job_id:
        # Check memory first, then disk
        old_dir = os.path.join(OUTPUT_DIR, f"saas_{req.retry_job_id}")
        if req.retry_job_id in saas_jobs:
            old_dir = saas_jobs[req.retry_job_id]["output_dir"]

        if os.path.isdir(old_dir):
            job_id = req.retry_job_id
            job_output_dir = old_dir
            reused = True
            # Clear the 0-byte final video so pipeline re-generates it
            for f in os.listdir(old_dir):
                fp = os.path.join(old_dir, f)
                if f.endswith("_final.mp4") and os.path.getsize(fp) == 0:
                    os.remove(fp)
            saas_jobs[job_id] = {
                "status": "processing",
                "logs": [f"Retrying job {job_id[:8]}... reusing cached assets from disk."],
                "result": None,
                "output_dir": job_output_dir,
            }

    if not reused:
        job_id = str(uuid.uuid4())
        job_output_dir = os.path.join(OUTPUT_DIR, f"saas_{job_id}")
        os.makedirs(job_output_dir, exist_ok=True)
        saas_jobs[job_id] = {
            "status": "processing",
            "logs": ["SaaSShorts job started."],
            "result": None,
            "output_dir": job_output_dir,
        }

    # If user selected a pre-generated actor, resolve it to a local path
    selected_actor_path = None
    if req.selected_actor_url:
        if req.selected_actor_url.startswith("http"):
            # Download from S3 public URL to job output dir
            import httpx
            try:
                actor_local = os.path.join(job_output_dir, "selected_actor.png")
                with httpx.Client(timeout=30.0) as client:
                    resp = client.get(req.selected_actor_url)
                    if resp.status_code == 200:
                        with open(actor_local, "wb") as f:
                            f.write(resp.content)
                        selected_actor_path = actor_local
            except Exception:
                pass
        else:
            src = os.path.join(OUTPUT_DIR, req.selected_actor_url.replace("/videos/", ""))
            if os.path.exists(src):
                selected_actor_path = src

    config = {
        "fal_key": fal_key,
        "elevenlabs_key": elevenlabs_key,
        "voice_id": req.voice_id or "21m00Tcm4TlvDq8ikWAM",
        "actor_description": req.actor_description,
        "selected_actor_path": selected_actor_path,
        "video_mode": req.video_mode,
    }

    async def run_generation():
        await concurrency_semaphore.acquire()
        try:
            loop = asyncio.get_running_loop()

            def log_msg(msg):
                print(f"[SaaSShorts Job {job_id[:8]}] {msg}")
                if job_id in saas_jobs:
                    saas_jobs[job_id]["logs"].append(msg)

            def run():
                return generate_full_video(req.script, config, job_output_dir, log_msg)

            result = await loop.run_in_executor(None, run)

            if job_id in saas_jobs:
                video_filename = result["video_filename"]
                saas_jobs[job_id]["status"] = "completed"
                saas_jobs[job_id]["result"] = {
                    "video_url": f"/videos/saas_{job_id}/{video_filename}",
                    "video_filename": video_filename,
                    "duration": result.get("duration", 0),
                    "cost_estimate": result.get("cost_estimate", {}),
                    "script": req.script,
                }
                saas_jobs[job_id]["logs"].append("Video generation completed!")

                # Upload to public gallery (non-blocking)
                try:
                    gallery_meta = {
                        "title": req.script.get("title", "Untitled"),
                        "hook_text": req.script.get("hook_text", ""),
                        "caption": req.script.get("caption", ""),
                        "hashtags": req.script.get("hashtags", []),
                        "full_narration": req.script.get("full_narration", ""),
                        "actor_description": req.script.get("actor_description", ""),
                        "style": req.script.get("style", "ugc"),
                        "language": req.script.get("language", "en"),
                        "duration": result.get("duration", 0),
                        "video_mode": req.video_mode,
                        "product_name": req.script.get("_product_name", ""),
                        "product_url": req.script.get("_product_url", ""),
                        "segments": req.script.get("segments", []),
                        "cost_estimate": result.get("cost_estimate", {}),
                    }
                    gallery_result = upload_video_to_gallery(
                        video_path=result["video_path"],
                        actor_image_path=result.get("actor_image", ""),
                        metadata=gallery_meta,
                        video_id=job_id[:8],
                    )
                    if gallery_result:
                        saas_jobs[job_id]["result"]["gallery_video_id"] = gallery_result["video_id"]
                        log_msg("Uploaded to public gallery.")
                except Exception as gallery_err:
                    log_msg(f"[warning] Gallery upload skipped: {gallery_err}")

        except Exception as e:
            print(f"[SaaSShorts] [error] Job {job_id} failed: {e}")
            if job_id in saas_jobs:
                saas_jobs[job_id]["status"] = "failed"
                saas_jobs[job_id]["logs"].append(f"Error: {str(e)}")
        finally:
            concurrency_semaphore.release()

    asyncio.create_task(run_generation())

    return {"job_id": job_id, "status": "processing"}


@app.get("/api/saasshorts/status/{job_id}")
async def saasshorts_status(job_id: str):
    """Poll SaaSShorts job status."""
    if job_id not in saas_jobs:
        raise HTTPException(status_code=404, detail="SaaSShorts job not found")

    job = saas_jobs[job_id]
    return {
        "status": job["status"],
        "logs": job["logs"],
        "result": job.get("result"),
    }


@app.get("/api/saasshorts/voices")
async def saasshorts_voices(
    x_elevenlabs_key: Optional[str] = Header(None, alias="X-ElevenLabs-Key"),
):
    """List available ElevenLabs voices."""
    if x_elevenlabs_key:
        try:
            loop = asyncio.get_event_loop()
            voices = await loop.run_in_executor(
                None, get_elevenlabs_voices, x_elevenlabs_key
            )
            if voices:
                return {"voices": voices, "source": "elevenlabs"}
        except Exception:
            pass

    # Fallback to default voices
    return {
        "voices": [
            {"voice_id": vid, "name": name, "category": "default"}
            for name, vid in DEFAULT_VOICES.items()
        ],
        "source": "defaults",
    }


# ============================================================================
# OpenShorts × AutoShorts Distribution Endpoints
# ============================================================================

class DistributionDryRunRequest(BaseModel):
    video_path: str
    platforms: Optional[List[str]] = ["youtube", "instagram", "tiktok"]
    youtube_title: Optional[str] = None
    instagram_title: Optional[str] = None
    tiktok_title: Optional[str] = None
    general_title: Optional[str] = None
    general_description: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: Optional[str] = DEFAULT_TIMEZONE
    tiktok_mode: Optional[str] = "draft"


class DistributionDryRunRequest(BaseModel):
    video_path: str
    candidate_id: Optional[str] = None
    platforms: Optional[List[str]] = ["youtube", "instagram", "tiktok"]
    youtube_title: Optional[str] = None
    instagram_title: Optional[str] = None
    tiktok_title: Optional[str] = None
    general_title: Optional[str] = None
    general_description: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: Optional[str] = DEFAULT_TIMEZONE
    tiktok_mode: Optional[str] = "draft"


class DistributionApproveRequest(BaseModel):
    video_path: str
    candidate_id: Optional[str] = None
    approver: Optional[str] = "web_user"
    ttl_seconds: Optional[int] = 86400
    csrf_token: Optional[str] = None


class DistributionRejectRequest(BaseModel):
    video_path: str
    candidate_id: Optional[str] = None
    reason: Optional[str] = None
    csrf_token: Optional[str] = None


class DistributionPublishRequest(BaseModel):
    video_path: str
    candidate_id: Optional[str] = None
    approval_token: Optional[str] = None
    approved: Optional[bool] = None  # Deprecated client assertion, ignored for security
    platforms: Optional[List[str]] = ["youtube", "instagram", "tiktok"]
    youtube_title: Optional[str] = None
    instagram_title: Optional[str] = None
    tiktok_title: Optional[str] = None
    general_title: Optional[str] = None
    general_description: Optional[str] = None
    scheduled_date: Optional[str] = None
    timezone: Optional[str] = DEFAULT_TIMEZONE
    tiktok_mode: Optional[str] = "draft"
    csrf_token: Optional[str] = None


@app.get("/api/distribution/candidates/{job_id}")
async def get_distribution_candidates(job_id: str):
    """
    Scans completed OpenShorts outputs for a given job_id, logs them to AutoShorts
    candidate-history.jsonl, and returns distribution candidates.
    """
    job_dir = os.path.join(OUTPUT_DIR, job_id)
    if not os.path.exists(job_dir):
        _relocate_root_job_artifacts(job_id, job_dir)

    target_path = job_dir if os.path.exists(job_dir) else None
    if not target_path:
        pattern = os.path.join(OUTPUT_DIR, f"{job_id}*")
        matches = glob.glob(pattern)
        if matches:
            target_path = OUTPUT_DIR
        else:
            raise HTTPException(status_code=404, detail=f"No output found for job {job_id}")

    try:
        candidates = scan_openshorts_outputs(target_path)
        if target_path == OUTPUT_DIR:
            candidates = [c for c in candidates if job_id in c.video_path]

        if not candidates:
            raise HTTPException(status_code=404, detail=f"No distribution candidates found for job {job_id}")

        log_candidates_to_autoshorts_history(candidates)

        return {
            "job_id": job_id,
            "candidates": [c.to_dict() for c in candidates]
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def resolve_video_file_path(path: str) -> str:
    """
    Robustly resolves a video path from an absolute path, relative path,
    web URL (/videos/...), or base filename inside OUTPUT_DIR.
    """
    if not path:
        raise HTTPException(status_code=400, detail="Missing video_path")

    # 1. Direct path exists
    if os.path.exists(path):
        return os.path.abspath(path)

    # 2. Relative to repository root
    rel = os.path.join(REPO_ROOT, path)
    if os.path.exists(rel):
        return os.path.abspath(rel)

    # 3. Clean leading slashes and handle /videos/ prefix
    clean = path.strip().lstrip("/")
    if clean.startswith("videos/"):
        clean = clean[len("videos/"):]
    cand_output = os.path.join(OUTPUT_DIR, clean)
    if os.path.exists(cand_output):
        return os.path.abspath(cand_output)

    # 4. Fallback: match by filename inside OUTPUT_DIR or its immediate subdirectories
    base = os.path.basename(path)
    cand_base = os.path.join(OUTPUT_DIR, base)
    if os.path.exists(cand_base):
        return os.path.abspath(cand_base)

    for root, _, files in os.walk(OUTPUT_DIR):
        if base in files:
            return os.path.abspath(os.path.join(root, base))

    raise HTTPException(status_code=404, detail=f"Video file not found: {path}")


@app.post("/api/distribution/approve")
async def distribution_approve(req: DistributionApproveRequest, request: Request):
    """
    Authenticates and records human approval on the server side,
    issuing a cryptographically secure approval token.
    Requires session authentication and CSRF validation.
    """
    verify_authenticated_session(request, req.csrf_token)
    video_file = resolve_video_file_path(req.video_path)

    target_cid = req.candidate_id
    if not target_cid:
        candidates = scan_openshorts_outputs(video_file)
        if not candidates:
            raise HTTPException(status_code=404, detail=f"No candidate found for video {req.video_path}")
        target_cid = candidates[0].candidate_id

    try:
        token = default_approval_store.approve(
            candidate_id=target_cid,
            video_path=video_file,
            approver=req.approver or "web_user",
            ttl_seconds=req.ttl_seconds or 86400
        )
        return {
            "success": True,
            "candidate_id": target_cid,
            "status": "approved",
            "approval_token": token
        }
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/distribution/reject")
async def distribution_reject(req: DistributionRejectRequest, request: Request):
    """
    Marks a candidate as explicitly rejected on the server side.
    Revokes any existing approval tokens and prevents subsequent publication.
    Requires session authentication and CSRF validation.
    """
    verify_authenticated_session(request, req.csrf_token)
    video_file = resolve_video_file_path(req.video_path)

    target_cid = req.candidate_id
    if not target_cid:
        candidates = scan_openshorts_outputs(video_file)
        if not candidates:
            raise HTTPException(status_code=404, detail=f"No candidate found for video {req.video_path}")
        target_cid = candidates[0].candidate_id

    default_approval_store.reject(
        candidate_id=target_cid,
        video_path=video_file,
        reason=req.reason or "Rejected by user"
    )
    return {
        "success": True,
        "candidate_id": target_cid,
        "status": "rejected"
    }


@app.post("/api/distribution/dry-run")
async def distribution_dry_run(req: DistributionDryRunRequest):
    """
    Runs a dry-run publish preview via AutoShorts CLI without publishing to social media.
    Returns the exact payload that will be submitted to Upload-Post.
    """
    video_file = resolve_video_file_path(req.video_path)

    try:
        candidates = scan_openshorts_outputs(video_file)
        if not candidates:
            raise HTTPException(status_code=404, detail=f"No valid video candidate found at {req.video_path}")

        candidate = candidates[0]
        if req.youtube_title:
            candidate.youtube_title = req.youtube_title
        if req.instagram_title:
            candidate.instagram_title = req.instagram_title
        if req.tiktok_title:
            candidate.tiktok_title = req.tiktok_title
        if req.general_title:
            candidate.general_title = req.general_title
        if req.general_description:
            candidate.general_description = req.general_description
        if req.timezone:
            candidate.timezone = req.timezone
        if req.scheduled_date:
            candidate.scheduled_date = req.scheduled_date
        if req.tiktok_mode:
            candidate.tiktok_mode = req.tiktok_mode

        payload = execute_autoshorts_publish(
            candidate=candidate,
            platforms=req.platforms or SUPPORTED_PLATFORMS,
            dry_run=True,
            scheduled_date=req.scheduled_date,
            tiktok_mode=req.tiktok_mode or "draft"
        )
        return {
            "success": True,
            "dry_run": True,
            "payload": payload,
            "candidate": candidate.to_dict()
        }
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/distribution/publish")
async def distribution_publish(req: DistributionPublishRequest, request: Request):
    """
    Publishes an approved OpenShorts clip through AutoShorts / Upload-Post.
    Human approval is MANDATORY and verified via an authenticated server-side approval token.
    Session authentication, CSRF validation, and full-file digest verification are enforced.
    Client assertion 'approved: true' alone is strictly rejected.
    """
    verify_authenticated_session(request, req.csrf_token)
    video_file = resolve_video_file_path(req.video_path)

    if not req.approval_token:
        raise HTTPException(
            status_code=403,
            detail="Publication rejected: Missing required 'approval_token'. Client assertion 'approved: true' is not recognized."
        )

    try:
        candidates = scan_openshorts_outputs(video_file)
        if not candidates:
            raise HTTPException(status_code=404, detail=f"No valid video candidate found at {req.video_path}")

        candidate = candidates[0]
        target_cid = req.candidate_id or candidate.candidate_id
        candidate.candidate_id = target_cid

        if req.youtube_title:
            candidate.youtube_title = req.youtube_title
        if req.instagram_title:
            candidate.instagram_title = req.instagram_title
        if req.tiktok_title:
            candidate.tiktok_title = req.tiktok_title
        if req.general_title:
            candidate.general_title = req.general_title
        if req.general_description:
            candidate.general_description = req.general_description
        if req.timezone:
            candidate.timezone = req.timezone
        if req.scheduled_date:
            candidate.scheduled_date = req.scheduled_date
        if req.tiktok_mode:
            candidate.tiktok_mode = req.tiktok_mode

        result = execute_autoshorts_publish(
            candidate=candidate,
            platforms=req.platforms or SUPPORTED_PLATFORMS,
            dry_run=False,
            scheduled_date=req.scheduled_date,
            tiktok_mode=req.tiktok_mode or "draft",
            approval_token=req.approval_token
        )
        return {
            "success": True,
            "published": True,
            "result": result,
            "candidate": candidate.to_dict()
        }
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
