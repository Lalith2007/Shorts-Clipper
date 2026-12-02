"""One local livestream session, bounded history and selected-clip preparation. Never auto-resumes."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import fcntl
import os
from pathlib import Path
import threading
import time
import uuid

from pydantic import BaseModel, Field, StrictBool, field_validator
from backend.live.live_buffer import LiveLimits, LiveStorage, RollingBuffer, StorageFull, private_json
from backend.live.live_capture import capture, available_qualities, accept_capacity
from backend.live.live_chat import stream_identity, SpikeDetector, QuotaLedger, YouTubeChat, TwitchChat
from backend.live.live_processing import candidate_bounds, extract_highlight, prepare_short
from backend.publishing.publishing_pack import PublishingStore


class StartLive(BaseModel):
    model_config={'extra':'forbid'}
    url: str=Field(max_length=300)
    permission_confirmed: StrictBool
    limits: LiveLimits=Field(default_factory=LiveLimits)
    quality: str=Field(default='best',pattern=r'^(best|[A-Za-z0-9_.+-]{1,50})$')
    @field_validator('url')
    @classmethod
    def valid_url(cls,value):stream_identity(value);return value
    @field_validator('permission_confirmed')
    @classmethod
    def confirmed(cls,value):
        if value is not True:raise ValueError('Confirm that you own or have permission to record and repurpose this stream.')
        return value


class LiveManager:
    def __init__(self,root,generated,store=None,busy=None):
        self.store=store or PublishingStore(generated)
        with self.store.lock:
            existing=getattr(self.store,'live_storage',None)
            if existing is not None and existing.root!=Path(root).absolute():raise ValueError('Live storage ownership does not match this manager')
            self.storage=existing or LiveStorage(root,generated,LiveLimits(),output_root=self.store.output_root)
            self.storage.lock=self.store.lock
            self.store.live_storage=self.storage
        self.busy=busy or (lambda:False);self.lock=threading.RLock();self.stop_event=threading.Event()
        self.thread=None;self.chat_thread=None;self.fd=None;self.buffer=None;self.executor=None;self.futures=[]
        self.store.live_manager=self
        self.state={'status':'idle','chat_status':'not_connected','notice':'No stream is being monitored. Real monitoring requires Start and permission confirmation.',
                    'highlights':[],'qualities':[],'graph':[],'monitoring_seconds':0,'saved_count':0}
        path=self.storage.root/'session.json'
        previous=self.storage.read_json(path,None)
        if previous:
            self.storage.limits=LiveLimits.model_validate(previous.get('limits', {}))
            # Stored state never authorizes new network access or resumes prior capture.
            self.state=previous
            if self.state.get('status') not in ('idle','stopped','ended','failed'):
                self.state.update(status='interrupted',chat_status='disconnected',notice='Previous session interrupted. No recording resumed. Start explicitly after checking disk capacity.')
        self.detector=SpikeDetector();self.last_save=0.;self.started=0.;self.calibrated=False
        # The shared storage instance also preserves upload reservations established before this manager.
        # Only an exclusive, uncontended process lease permits cleanup after restart.
        try:self._acquire()
        except ValueError:pass
        else:
            try:self.storage.recover_temporary()
            finally:self._release()

    def _acquire(self):
        path=self.storage.root/'active.lock'
        if path.is_symlink():raise ValueError('Unsafe live process lock')
        fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd);raise ValueError('A livestream is already owned by another backend or surviving capture process. Stop it before starting another.') from None
        self.fd=fd
    def _release(self):
        if self.fd is not None:os.close(self.fd);self.fd=None

    def _save(self):
        with self.lock:private_json(self.storage.root/'session.json',self.state)
    def snapshot(self):
        with self.lock:
            result={**self.state,'storage':self.storage.snapshot(),'youtube_quota':QuotaLedger(self.storage.root).status()}
            if self.started and not self.stop_event.is_set():result['monitoring_seconds']=round(time.monotonic()-self.started,1)
            result['graph']=list(self.detector.graph) if self.thread and self.thread.is_alive() else self.state.get('graph',[])
            result['buffered_seconds']=round(min(self.storage.limits.history_seconds,self.buffer.latest-self.buffer.epoch_base),1) if self.buffer and result['storage']['buffer_bytes'] else 0
            result['credentials']={'youtube_configured':bool(os.getenv('YOUTUBE_DATA_API_KEY')),
                                   'twitch_configured':bool(os.getenv('TWITCH_CLIENT_ID') and os.getenv('TWITCH_USER_ACCESS_TOKEN'))}
            return result

    def start(self,request:StartLive):
        with self.lock:
            if self.thread and self.thread.is_alive():raise ValueError('One livestream is already active.')
            platform,identity=stream_identity(request.url)
            if platform=='twitch' and not (os.getenv('TWITCH_CLIENT_ID') and os.getenv('TWITCH_USER_ACCESS_TOKEN')):
                raise ValueError('Twitch chat requires backend TWITCH_CLIENT_ID and TWITCH_USER_ACCESS_TOKEN with user:read:chat authorization.')
            if platform=='youtube' and not os.getenv('YOUTUBE_DATA_API_KEY'):raise ValueError('YouTube chat requires backend YOUTUBE_DATA_API_KEY.')
            self._acquire()
            try:
                self.storage.limits=request.limits
                for area in ('buffer','scratch','saved'):self.storage.check(area)
                self.storage.recover_temporary()
                retained=[dict(row) for row in self.state.get('highlights',[]) if row.get('source_file') or row.get('job_id')]
                if len(retained)>=200:raise ValueError('The 200-highlight history limit is reached. Existing media retained; monitoring did not start.')
                for row in retained:
                    row.setdefault('session_id',self.state.get('id'))
                    if row.get('status') in ('extracting','preparing'):
                        row.update(status='needs_review',notice='Processing was interrupted. Selected original retained; no automatic retry.')
                self.stop_event=threading.Event();self.detector=SpikeDetector();self.started=time.monotonic()
                self.calibrated=False;self.last_save=0.;self.futures=[]
                session=str(uuid.uuid4());self.buffer=RollingBuffer(self.storage,session)
                self.state={'id':session,'status':'connecting','chat_status':'connecting','source_url':request.url,'platform':platform,
                    'quality':request.quality,'qualities':[],'limits':request.limits.model_dump(),'created_at':datetime.now(timezone.utc).isoformat(),
                    'notice':'Only recent temporary history is retained. No footage before monitoring began is available.',
                    'highlights':retained,'graph':[],'monitoring_seconds':0,'saved_count':len(retained),'latency_notice':'Chat delay is approximate; adjust the explicit latency offset after reviewing clips.'}
                self.request=request;self._save()
                self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='live-highlight')
                self.thread=threading.Thread(target=self._run,args=(platform,identity),daemon=True,name='live-capture')
                self.thread.start()
            except Exception:self._release();raise
            return self.snapshot()

    def _fail(self,message):
        with self.lock:self.state.update(status='failed',notice=message)
        self.stop_event.set()

    def _run(self,platform,identity):
        chat=None;limit_timer=None
        try:
            # Stop even when a provider stalls and no packet arrives to run _tick().
            limit_timer=threading.Timer(max(0,self.request.limits.duration_seconds-(time.monotonic()-self.started)),self.stop_event.set)
            limit_timer.daemon=True;limit_timer.start()
            deadline=time.monotonic()+self.request.limits.wait_offline_seconds
            while True:
                variants=available_qualities(self.request.url,self.stop_event)
                with self.lock:self.state['qualities']=variants.get('qualities',[])
                if variants.get('available'):break
                if time.monotonic()>=deadline:raise ValueError('Livestream offline or inaccessible. Optional offline waiting expired; no recording retained.')
                with self.lock:self.state['status']='waiting';self.state['notice']='Stream offline; checking every 30 seconds within the configured waiting limit.'
                if self.stop_event.wait(min(30,max(0,deadline-time.monotonic()))):raise InterruptedError()
            if self.request.quality!='best' and self.request.quality not in variants.get('qualities',[]):raise ValueError('Chosen monitoring quality unavailable. No automatic fallback was used.')
            chat=YouTubeChat(identity,QuotaLedger(self.storage.root)) if platform=='youtube' else TwitchChat(identity)
            chat.connect()
            with self.lock:self.state.update(chat_status='connected',status='calibrating',notice='Measuring original feed bitrate within the hard buffer ceiling. No quality reduction.')
            self.chat_thread=threading.Thread(target=self._chat,args=(chat,),daemon=True,name='live-chat');self.chat_thread.start()
            # Reconnection is bounded and creates a fresh continuity epoch. No cross-gap concatenation.
            for attempt in range(3):
                try:
                    capture(self.request.url,self.request.quality,self.buffer,self.stop_event,self.fd,self._tick)
                    with self.lock:
                        if not self.stop_event.is_set():self.state.update(status='ended',notice='Feed ended. Selected available highlights retained; incomplete candidates marked partial.')
                    break
                except (InterruptedError,StorageFull):raise
                except ValueError:
                    if attempt==2:raise ValueError('Feed interrupted repeatedly. Monitoring stopped; selected highlights retained.') from None
                    with self.lock:self.state.update(status='reconnecting',notice='Feed interrupted. Reconnecting without joining footage across gaps.')
                    if self.stop_event.wait(3*(attempt+1)):raise InterruptedError()
                    self.buffer.new_epoch();self.calibrated=False
        except InterruptedError:pass
        except (ValueError,OSError) as error:
            # Only controlled validation messages, never raw provider exceptions or signed URLs.
            self._fail(str(error) if isinstance(error,ValueError) else 'Local media operation failed. Check available disk space and installed FFmpeg/Streamlink.')
        except Exception:self._fail('Live monitoring failed safely. Check provider authorization and local capture prerequisites; saved highlights retained.')
        finally:
            if limit_timer:limit_timer.cancel()
            self.stop_event.set()
            try:
                try:
                    if chat and hasattr(chat,'close'):chat.close()
                    if self.chat_thread:self.chat_thread.join(timeout=17)
                    if self.buffer:self.buffer.finish()
                    self._finish_candidates()
                finally:
                    if self.executor:self.executor.shutdown(wait=True,cancel_futures=False)
                with self.lock:
                    for row in self.state.get('highlights',[]):
                        if row['status']=='waiting':row.update(status='partial',notice='Candidate not completed before monitoring stopped. No unrelated footage substituted.')
                    if self.state['status'] not in ('failed','ended'):self.state.update(status='stopped',notice='Monitoring stopped. Temporary history removed; selected highlights retained.')
                    self.state['monitoring_seconds']=round(time.monotonic()-self.started,1)
                    self.state['graph']=list(self.detector.graph);self.state['chat_status']='disconnected'
                    self._save()
            except Exception:
                self._fail('Monitoring stopped, but final cleanup or state persistence failed. Saved media retained; check disk space before restarting.')
            finally:
                try:
                    # Leases protect surviving readers even if shutdown encountered a disk error.
                    self.storage.recover_temporary()
                except (OSError,ValueError):
                    self._fail('Monitoring stopped, but temporary cleanup failed. Saved media retained; check local storage before restarting.')
                finally:self._release()

    def _chat(self,chat):
        try:
            while not self.stop_event.is_set():
                events,delay=chat.poll()
                with self.lock:
                    if isinstance(chat,YouTubeChat):
                        remaining=chat.quota.status()['remaining_chat_calls']
                        self.state['youtube_poll_seconds']=delay
                        self.state['youtube_estimated_minutes_remaining']=round(remaining*delay/60,1)
                    for event in events:
                        elapsed=event['utc']-(time.time()-time.monotonic()+self.started)
                        if elapsed<0:continue # Ignore initial historical pages.
                        if elapsed>time.monotonic()-self.started+5:continue
                        self._spikes(self.detector.advance(elapsed))
                        self.detector.add(event['id'],event['sender'],event['text'],elapsed)
                    self._spikes(self.detector.advance(time.monotonic()-self.started))
                if self.stop_event.wait(delay):break
        except Exception as error:
            self._fail(str(error) if isinstance(error,ValueError) else 'Supported chat connection failed; monitoring stopped rather than recording without chat.')

    def _spikes(self,spikes):
        for spike in spikes:
            if not self.calibrated:continue
            age=(time.monotonic()-self.started)-(spike['seconds']+5)
            media_spike=self.buffer.latest-max(0,age)
            limits=self.storage.limits
            try:bounds=candidate_bounds(media_spike,limits.pre_seconds,limits.post_seconds,limits.latency_seconds,
                                        self.buffer.chunks[0].start if self.buffer.chunks else 0)
            except ValueError:continue
            rows=self.state['highlights']
            if any(r.get('session_id')==self.state['id'] and bounds['start']<r['end'] and bounds['end']>r['start'] for r in rows):continue
            if len(rows)>=200:
                self._fail('Session candidate limit reached. Restart explicitly; previous selected highlights retained.');return
            rows.append({**bounds,'id':uuid.uuid4().hex,'session_id':self.state['id'],'score':spike['score'],'confidence':spike['confidence'],
                         'status':'waiting','notice':spike['notice']})

    def _tick(self):
        if self.stop_event.is_set():raise InterruptedError()
        elapsed=time.monotonic()-self.started
        if elapsed>self.storage.limits.duration_seconds:
            self.stop_event.set();raise InterruptedError()
        if elapsed-self.last_save<1:return
        self.last_save=elapsed
        with self.lock:
            for area in ('buffer','scratch','saved'):self.storage.check(area)
            duration=self.buffer.latest-self.buffer.epoch_base
            if duration>=10 and not self.calibrated:
                recent=[c for c in self.buffer.chunks if c.epoch==self.buffer.epoch]
                if recent:
                    bitrate=sum(c.path.stat().st_size for c in recent)*8/max(1,recent[-1].end-recent[0].start)
                    required=accept_capacity(bitrate,self.storage.limits)
                    from backend.editing.native_quality import probe_media
                    measured=probe_media(recent[0].path,pass_fds=(self.fd,))
                    self.state.update(bitrate=round(bitrate),required_buffer_bytes=required,media=measured,status='monitoring',notice='Rolling compressed history active; only selected highlights become permanent.')
                    self.calibrated=True
            if self.calibrated and len(self.buffer.chunks)>4:
                recent=self.buffer.chunks[-4:]
                accept_capacity(sum(c.path.stat().st_size for c in recent)*8/max(1,recent[-1].end-recent[0].start),self.storage.limits)
            self._dispatch();self.state['graph']=list(self.detector.graph);self._save()

    def _dispatch(self):
        self.futures=[f for f in self.futures if not f.done()]
        if self.futures or self.busy() or getattr(self.store,'caption_export_until',0)>time.monotonic():return
        for row in self.state['highlights']:
            if row['status']!='waiting' or not self.buffer.chunks or self.buffer.chunks[-1].end<row['end']:continue
            try:
                lease=self.buffer.lease(max(0,row['start']-5),row['end']);handle=lease.__enter__()
            except ValueError as error:row.update(status='skipped',notice=str(error));continue
            row['status']='extracting'
            self.futures.append(self.executor.submit(self._selected,row,lease,handle));break

    def _selected(self,row,lease,handle):
        source=self.storage.root/'highlights'/f'{row["id"]}.mp4'
        try:
            try:info=extract_highlight(self.storage,handle,source,row['start'],row['end'],lock_fd=self.fd)
            finally:lease.__exit__(None,None,None)
            with self.lock:
                row.update(status='preparing',source_file=source.name,actual_duration=info['duration'],actual_start=info['actual_start'],actual_end=info['actual_end'])
                self.state['saved_count']+=1
            _,identity=stream_identity(self.request.url)
            pack,notice=prepare_short(self.storage,source,self.store,f'{identity} live · {row["start"]:.0f}s',
                                     self.request.url,row,lock_fd=self.fd)
            with self.lock:
                row.update(status='ready',job_id=pack['job_id'],notice=notice)
                self._save()
        except Exception as error:
            with self.lock:
                row.update(status='source_saved' if source.exists() else 'failed',notice=str(error) if isinstance(error,ValueError) else 'Selected source retained where available; native draft preparation failed safely.')
                if isinstance(error,StorageFull):self._fail(str(error))
                self._save()

    def _finish_candidates(self):
        # Never pretend a partial post-roll is complete. Complete closed candidates can still be selected.
        with self.lock:
            if self.executor and self.buffer:self._dispatch()

    def stop(self):
        self.stop_event.set()
        return self.snapshot()

    def shutdown(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=300)
