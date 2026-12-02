"""Persistent, single-window jobs. Only scratch beneath this private job directory is reclaimed."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import uuid

from backend.paths import REPO_ROOT
from backend.publishing.publishing_pack import atomic_json
from backend.replay.segmented_mp4 import PairedIndex, transfer_pair
from backend.replay.segmented_vod import MIB, MIN_FREE, SCRATCH_LIMIT, SegmentedError, TransferError, WindowOverflow, blocks, native_playlist, plan_window, transfer
from backend.replay.youtube_auth import YouTubeDownloadError, probe_youtube_metadata


class PublicMetadataDeferred(TransferError):
    pass


@contextmanager
def render_lease(path):
    # No explicit unlock: after an unexpected parent exit the inherited descriptor
    # keeps the lease until the worker finishes. Resume must never race those writes.
    import fcntl
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:yield None
        else:yield fd
    finally:os.close(fd)


def usage(path):
    if not path.is_dir() or path.is_symlink():return 0
    total=0
    for p in path.rglob('*'):
        try:
            if not p.is_symlink() and p.is_file():total+=p.stat().st_size
        except FileNotFoundError:pass  # Render or reclamation may race a progress read.
    return total


def native_path(scratch, tier):
    return scratch/('native.mkv' if (tier or {}).get('transport')=='indexed_mp4' else 'native.ts')


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def save(path, data):
    atomic_json(path, data)
    # Flush the rename before deleting rebuildable media.
    sync_directory(path.parent)


class SegmentedJobs:
    def __init__(self, root, pack_load, archive, prepare, saved_root):
        self.root=Path(root);self.pack_load=pack_load;self.archive=archive;self.prepare=prepare;self.saved_root=Path(saved_root)

    def directory(self, key):
        if str(uuid.UUID(key)) != key:raise SegmentedError('Invalid segmented job ID.')
        path=self.root/key
        if self.root.is_symlink() or path.is_symlink():raise SegmentedError('Segmented workspace link is not allowed.')
        return path

    def load(self, key):
        path=self.directory(key)/'state.json'
        if path.is_symlink():raise SegmentedError('Segmented checkpoint link is not allowed.')
        return json.loads(path.read_text())

    def states(self):
        if self.root.is_symlink():return  # An unsafe segment root must not block ordinary startup.
        for path in sorted(self.root.glob('*/state.json')):
            if path.is_symlink():continue
            try:yield self.load(path.parent.name)
            except (ValueError, OSError):continue

    def create(self, url, video_id, duration, overlap, branding):
        if self.root.is_symlink():raise SegmentedError('Segmented workspace root must be private and local.')
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        key=str(uuid.uuid5(uuid.NAMESPACE_URL,'OpenShorts:segmented:'+video_id));directory=self.directory(key)
        try: directory.mkdir(mode=0o700)
        except FileExistsError: return self.load(key)
        data={'id':key,'video_id':video_id,'url':url,'target_seconds':duration,'overlap_seconds':overlap,
              'branding':branding,'status':'queued','cursor':0,'windows':0,'intervals':[],'packs':[],
              'reclaimed_bytes':0,'saved_bytes':0,'created':time.time(),'download_and_reuse_authorized':True}
        save(directory/'state.json',data)
        sync_directory(self.root);sync_directory(self.root.parent)
        return data

    def pause_requested(self,key):
        return (self.directory(key)/'pause.json').exists()

    def set_pause(self,key,paused):
        self.load(key)
        marker=self.directory(key)/'pause.json'
        if paused:save(marker,{'paused':True})
        else:marker.unlink(missing_ok=True)

    def public(self, data, *, worker_status=None):
        scratch=self.directory(data['id'])/'scratch'
        current=data.get('current')
        status=data['status']
        if status!='completed':
            if self.pause_requested(data['id']):
                status='pausing' if worker_status=='processing' else 'paused'
            elif worker_status=='queued':
                status='queued'
        temporary=usage(scratch)
        native=native_path(scratch,data.get('tier'))
        try:native_bytes=native.stat().st_size if not scratch.is_symlink() and not native.is_symlink() else 0
        except FileNotFoundError:native_bytes=0
        return {k:data.get(k) for k in ('id','url','source','tier','packs','windows','saved_bytes','reclaimed_bytes','created','prepare_notice')} | {
            'status':status,'error':None if status=='queued' else data.get('error'),
            'percent':round(100 * data['cursor']/data['timeline_end'],1) if data.get('timeline_end') else 0,
            'shorts':len(data['intervals']),'temporary_bytes':temporary,'native_bytes':native_bytes,
            'intermediate_bytes':max(0,temporary-native_bytes),
            'current':{k:current[k] for k in ('start','end')} if current and data['status']!='completed' else None}

    def capacity(self, directory):
        return min(SCRATCH_LIMIT, shutil.disk_usage(directory).free-MIN_FREE, shutil.disk_usage(self.saved_root).free-MIN_FREE)

    def check(self, scratch, extra=0):
        if usage(scratch)+extra>SCRATCH_LIMIT:
            raise SegmentedError('This window reached the 1 GB working-file limit. Saved Shorts and the current checkpoint were retained.')
        if self.capacity(scratch)<extra:
            raise SegmentedError('Storage guard stopped this window to keep 4 GiB free. Free disk space and resume. Saved Shorts were retained.')

    def render(self, scratch, context, api_key, lease):
        metadata=scratch/'native_metadata.json'
        if (scratch/'rendered.json').exists():return json.loads(metadata.read_text())
        if metadata.is_file() and not metadata.is_symlink():
            # Old workers left oversized FFV1 cuts. Their journaled source and selection are enough to resume.
            for i,clip in enumerate(json.loads(metadata.read_text())['shorts'],1):
                if clip.get('render_status') in ('pending','failed'):
                    (scratch/f'temp_native_clip_{i}.mkv').unlink(missing_ok=True)
        save(scratch/'context.json',{**context,'gameplay_framing':True})
        env=os.environ.copy()
        for key in ('YOUTUBE_COOKIES','YOUTUBE_DATA_API_KEY'):env.pop(key,None)
        env.update(GEMINI_API_KEY=api_key,OPENSHORTS_BRANDING=json.dumps(context['branding']),OMP_NUM_THREADS='2',
                   OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2',TMPDIR=str(scratch),OPENSHORTS_SEGMENT_WORKER_OMNIROUTE='1')
        log=scratch/'render.log'
        with log.open('wb') as stream:
            process=subprocess.Popen([sys.executable,'-u','-m','backend.editing.main','-i',str(native_path(scratch,context['tier'])),'-o',str(scratch),
                                      '--segment-context',str(scratch/'context.json')],cwd=REPO_ROOT,
                                     env=env,stdout=stream,stderr=subprocess.STDOUT,start_new_session=True,pass_fds=(lease,))
            try:
                deadline=time.monotonic()+3600
                while process.poll() is None:
                    self.check(scratch)
                    if time.monotonic()>deadline:raise SegmentedError('Segment render timed out; partial files retained.')
                    time.sleep(.35)
            except BaseException:
                try:os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError:pass
                try:process.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    try:os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    process.wait()
                raise
            if process.returncode!=0 or not metadata.is_file():
                raise SegmentedError('Analysis or render failed. Native format, timing, caption or model checks may need attention. Diagnostic log and scratch retained.')
        result=json.loads(metadata.read_text())
        if any(c.get('render_status')!='completed' for c in result['shorts']):
            raise SegmentedError('A clip did not pass quality checks. Current scratch and earlier packs were retained.')
        save(scratch/'rendered.json',{'complete':True})
        return result

    def validate_pack(self, pack, expected=None):
        from backend.editing.media_timing import inspect_timing
        if not pack or not pack['clips'] or (expected is not None and len(pack['clips'])!=expected):
            raise SegmentedError('Archive validation incomplete. Current scratch and earlier packs were retained.')
        folder=Path(pack['folder'])
        for clip in pack['clips']:
            for name in {clip['filename'],clip.get('base_filename',clip['filename'])}:
                path=folder/name
                if path.parent!=folder or path.is_symlink() or not inspect_timing(path).get('ok'):
                    raise SegmentedError('Saved export failed its media timing check. Temporary footage was retained.')
                result=subprocess.run(['ffmpeg','-v','error','-xerror','-nostdin','-threads','2','-i',str(path),
                                       '-map','0:v:0','-map','0:a:0?','-f','null','-'],
                                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=180)
                if result.returncode:
                    raise SegmentedError('Saved export failed to decode. Temporary footage was retained.')
        source_path=folder/'source_metadata.json'
        if source_path.is_symlink():raise SegmentedError('Saved pack source metadata must not be a link.')
        source_metadata=json.loads(source_path.read_text())
        shorts=[source_metadata['shorts'][c['index']] for c in pack['clips']]
        if any('source_start' not in c or 'source_end' not in c for c in shorts):
            raise SegmentedError('Saved pack is missing its original timeline evidence.')
        sync_directory(folder);sync_directory(folder.parent)
        return shorts,usage(folder)

    def reclaim(self, directory, data, path):
        # The journal records a durable commit before this deletion. On retry the fixed
        # credit is consumed once even if a previous attempt removed part of the tree.
        scratch=directory/'scratch'
        if scratch.is_symlink():raise SegmentedError('Refusing linked scratch directory.')
        if data.get('cleanup_bytes') is not None:
            if scratch.exists():shutil.rmtree(scratch)
            data['reclaimed_bytes']+=data.pop('cleanup_bytes');save(path,data)

    def finish_window(self, directory, data, path, api_key, lease):
        scratch=directory/'scratch';current=data['current'];child=current['pack_id'];pack=None
        if current.get('archive_started'):
            try:pack=self.pack_load(child)
            except (OSError, ValueError):pass
        if pack is not None:
            expected=current['expected_clips']
            shorts,size=self.validate_pack(pack,expected)
        else:
            context={'start':current['start'],'end':current['end'],'timeline_end':data['timeline_end'],
                     'existing':data['intervals'],'source':{'url':data['url'],'title':data['source']['title']},'branding':data['branding'],'tier':data['tier']}
            result=self.render(scratch,context,api_key,lease)
            current['edge_context']=bool(result.get('segment_edge_context'))
            if result['shorts']:
                current.update(archive_started=True,expected_clips=len(result['shorts']));save(path,data)
                # Archive writes are bounded by the rendered files and checked before copying twins.
                archive_bytes=usage(scratch)-native_path(scratch,data['tier']).stat().st_size+16*1024**2
                if min(shutil.disk_usage(scratch).free,shutil.disk_usage(self.saved_root).free)-MIN_FREE<archive_bytes:
                    raise SegmentedError('Insufficient space to archive the finished segment. Current scratch and earlier packs were retained.')
                self.check(scratch)
                pack=self.archive(child,{'output_dir':str(scratch),'source':context['source'],'env':{'GEMINI_API_KEY':api_key},'segmented':True})
                shorts,size=self.validate_pack(pack,len(result['shorts']))
            else:shorts,size=[],0
        for c in shorts:data['intervals'].append([c['source_start'],c['source_end']])
        if shorts:
            data['packs'].append(child);data['saved_bytes']+=size;data['prepare_pending']=child
        data['edge_context']=current.get('edge_context',False)
        data.pop('retry_at',None);data.pop('network_failures',None);data.pop('metadata_deferrals',None)
        data['windows']+=1;data['cursor']=current['next_at'];data.pop('current')
        data['cleanup_bytes']=usage(scratch);save(path,data)
        self.reclaim(directory,data,path)

    def prepare_committed(self,data,path):
        child=data.get('prepare_pending')
        if not child:return
        try:result=self.prepare(child)
        except Exception:
            data['prepare_notice']='Automatic draft preparation unavailable. Open the saved pack and prepare it for review when Publisher is connected.'
        else:
            if isinstance(result,dict) and result.get('blocked'):
                data['prepare_notice']='Some saved clips did not stage. Check Publisher preparation exceptions; no upload was approved.'
            else:data.pop('prepare_notice',None)
        data.pop('prepare_pending');save(path,data)

    def run(self, key, api_key, stopping=lambda:False):
        directory=self.directory(key);path=directory/'state.json';scratch=directory/'scratch'
        with render_lease(self.root/'worker.lock') as lease:
            if lease is None:return  # Previous backend's render still owns this workspace.
            data=self.load(key)
            if data['status']=='completed' or self.pause_requested(key):return
            data.update(status='processing',error=None);save(path,data)
            try:
                if scratch.is_symlink():raise SegmentedError('Refusing linked scratch directory.')
                if not api_key:raise SegmentedError('Configure GEMINI_API_KEY in the local backend and resume this segmented job.')
                self.reclaim(directory,data,path)
                fragments=None;refresh_at=0;resizes=0
                while not stopping():
                    self.prepare_committed(data,path)
                    current=data.get('current')
                    if current and current.get('downloaded'):
                        if not (data.get('tier') or {}).get('audio_language'):
                            raise SegmentedError('Saved segment predates original audio validation. Start a new job; earlier files were preserved.')
                        self.finish_window(directory,data,path,api_key,lease);continue
                    if data.get('timeline_end') and data['cursor']>=data['timeline_end']:
                        data['status']='completed';save(path,data);return
                    if self.pause_requested(key):break
                    if fragments is None or time.monotonic()>=refresh_at:
                        for retry in range(3):
                            try:
                                info=probe_youtube_metadata(data['url'],public_metadata_retry=True)
                                source,tier,fragments=native_playlist(info);break
                            except (TransferError,YouTubeDownloadError) as error:
                                if isinstance(error,YouTubeDownloadError) and error.code!='DOWNLOAD_FAILED':
                                    if error.code=='PUBLIC_METADATA_DEFERRED':
                                        raise PublicMetadataDeferred('YouTube deferred the public metadata request. Same checkpoint and native tracks retained.') from None
                                    if error.code=='FORMAT_UNAVAILABLE' and data.get('manifest'):
                                        raise PublicMetadataDeferred('The pinned native rendition is temporarily unavailable. No lower-quality or dubbed track was substituted.') from None
                                    if error.code=='AUTH_REQUIRED':
                                        raise SegmentedError('YouTube requires sign-in or age verification; Segmented cannot use browser cookies. Confirm authorized playback before resuming. No full download was started.') from None
                                    if error.code=='UNAVAILABLE':
                                        raise SegmentedError('YouTube reports the replay unavailable or restricted. Confirm authorized playback before resuming. No full download was started.') from None
                                    raise SegmentedError('YouTube metadata access unavailable for the bounded adapter. No full download was started.') from None
                                if retry==2:raise TransferError('Source metadata or its manifest is temporarily unavailable. Retry the same window.') from None
                                time.sleep(2**retry)
                        pair=fragments if isinstance(fragments,PairedIndex) else None
                        spans=pair.video.spans if pair else fragments
                        identity=pair.digest() if pair else hashlib.sha256(json.dumps([(f.start,f.end) for f in spans]).encode()).hexdigest()
                        format_keys=('format_id','width','height','fps','vcodec','acodec','dynamic_range','audio_language',
                                     'transport','audio_format_id')
                        same_format=not data.get('tier') or all(data['tier'].get(k)==tier.get(k) for k in format_keys)
                        if info.get('id')!=data['video_id'] or (data.get('manifest') and data['manifest']!=identity) or not same_format:
                            raise SegmentedError('Source timeline or native rendition changed since the checkpoint. No quality substitution or timeline drift allowed.')
                        data.update(source=source,tier=tier,manifest=identity,timeline_end=spans[-1].end);save(path,data)
                        refresh_at=time.monotonic()+1800
                    if scratch.is_symlink():raise SegmentedError('Refusing linked scratch directory.')
                    scratch.mkdir(mode=0o700,exist_ok=True);self.check(scratch)
                    native=native_path(scratch,tier)
                    partials=(native,native.with_suffix('.video.mp4'),native.with_suffix('.audio.m4a')) if pair else (native,)
                    for partial in partials:
                        if partial.is_symlink():raise SegmentedError('Refusing linked segment file.')
                        partial.unlink(missing_ok=True)  # Unjournaled transfer only, under the worker lease.
                    overlap=data['overlap_seconds']
                    if data.get('edge_context'):
                        # Recover a full 60s candidate that reached the previous artificial edge.
                        overlap=min(120,max(65,overlap+20))
                    limit=min(SCRATCH_LIMIT-usage(scratch),self.capacity(scratch))
                    w=plan_window(spans,data['cursor'],data['target_seconds'],overlap,data.get('measured_bps',tier['estimated_bps']),
                                  (limit-MIB)//2 if pair else limit)
                    child=str(uuid.uuid5(uuid.UUID(key),str(data['windows'])))
                    data['current']={'start':w.start,'end':w.end,'next_at':w.next_at,'pack_id':child};save(path,data)
                    try:
                        if pair:
                            size=transfer_pair(native,w,pair,lambda n:self.check(scratch,n),pass_fds=(lease,))
                        else:
                            for retry in range(3):
                                try:size=transfer(native,w,blocks,lambda n:self.check(scratch,n));break
                                except TransferError:
                                    if retry==2:raise
                                    native.unlink(missing_ok=True);time.sleep(2**retry)
                    except WindowOverflow as error:
                        resizes+=1
                        data['measured_bps']=max(error.bytes_per_second,1.2*data.get('measured_bps',tier['estimated_bps']))
                        save(path,data)
                        if resizes>=3:raise
                        continue
                    resizes=0
                    with native.open('rb') as asset:os.fsync(asset.fileno())
                    data['current']['downloaded']=True
                    data['measured_bps']=max(size/(w.end-w.start)*1.35,data.get('measured_bps',0)*.9)
                    save(path,data)
                data['status']='queued';save(path,data)
            except PublicMetadataDeferred as error:
                failures=data.get('metadata_deferrals',0)+1
                if failures>=4:
                    data.pop('metadata_deferrals',None);data.pop('retry_at',None)
                    data.update(status='failed',error=str(error)+' Automatic retry budget exhausted. Check playback and resume manually.')
                else:
                    data.update(status='waiting_network',error=str(error),metadata_deferrals=failures,
                                retry_at=time.time()+120*2**(failures-1))
                save(path,data)
            except TransferError as error:
                failures=min(data.get('network_failures',0)+1,6)
                data.update(status='waiting_network',error=str(error),network_failures=failures,
                            retry_at=time.time()+min(1800,60*2**(failures-1)));save(path,data)
            except (ValueError,OSError) as error:
                if isinstance(error,SegmentedError):message=str(error)
                else:message='Could not retrieve or save this segment. Check source availability and free disk space, then resume; earlier packs are intact.'
                data.update(status='failed',error=message);save(path,data)
            except Exception:
                data.update(status='failed',error='Segment processing stopped unexpectedly. Earlier packs are intact; review local diagnostics and resume.');save(path,data)
