"""Streamlink feed resolution and bounded, copy-only FFmpeg capture pipes."""
from __future__ import annotations
import json
import logging
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import threading
import time

from live_buffer import StorageFull


def capacity_required(bitrate,history=120,chunk=5):
    if not math.isfinite(bitrate) or bitrate<=0:raise ValueError('Stream bitrate unavailable; bounded calibration required.')
    return math.ceil(bitrate/8*(history+chunk*2)*1.12)


def accept_capacity(bitrate,limits):
    required=capacity_required(bitrate,limits.history_seconds,limits.chunk_seconds)
    if required>limits.buffer_bytes:
        raise StorageFull(f'Original stream quality needs approximately {required/1_000_000:.0f} MB of rolling storage. Choose a lower-quality monitoring feed explicitly or increase the buffer budget. Quality was not reduced.')
    return required


def remux_command():
    return ['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-fflags','+genpts',
            '-i','pipe:0','-map','0:v:0','-map','0:a:0?','-c','copy',
            '-mpegts_flags','+resend_headers','-muxdelay','0','-f','mpegts','pipe:1']


def stop_process(process,group=False):
    if not process:return
    if group:
        # Only the isolated session created for our Streamlink helper, including its optional muxer.
        try:os.killpg(process.pid,signal.SIGTERM)
        except ProcessLookupError:pass
    if process.poll() is None:
        if not group:process.terminate()
        try:process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill();process.wait(timeout=3)
    if group:
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass


def bounded_process(command,consume,*,stdin=None,pass_fds=(),stop=None,timeout=180,feed=None):
    """Drain stdout in bounded blocks, kill only our own child on any error/cancel/timeout."""
    process=subprocess.Popen(command,stdin=subprocess.PIPE if feed else (stdin if stdin is not None else subprocess.DEVNULL),stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL,pass_fds=tuple(pass_fds))
    errors=[];thread=None
    if feed:
        def writer():
            try:feed(process.stdin)
            except BrokenPipeError:pass
            except Exception as error:errors.append(error)
            finally:
                try:process.stdin.close()
                except OSError:pass
        thread=threading.Thread(target=writer,daemon=True);thread.start()
    selector=selectors.DefaultSelector();selector.register(process.stdout,selectors.EVENT_READ)
    began=time.monotonic()
    try:
        while True:
            if stop and stop.is_set():raise InterruptedError('Live operation stopped.')
            if time.monotonic()-began>timeout:raise ValueError('Live media operation timed out; sources retained.')
            if not selector.select(.25):continue
            block=os.read(process.stdout.fileno(),188*128)
            if not block:break
            consume(block)
        code=process.wait(timeout=5)
        if errors:raise errors[0]
        if code:raise ValueError('FFmpeg could not read or encode this source. Access controls, unsupported codecs or a stream interruption may be responsible.')
    finally:
        selector.close();stop_process(process);process.stdout.close()
        if thread:thread.join(timeout=3)


def feed_command(url,quality='best',lock_fd=None):
    args=[sys.executable,'-B',str(Path(__file__).resolve()),'--feed',url,quality]
    return subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True,
                            pass_fds=() if lock_fd is None else (lock_fd,))


def resolve_feed(url):
    # Feed URLs and credentials remain in this short-lived child, never in a manifest or log.
    from streamlink import Streamlink
    logging.disable(logging.CRITICAL)
    session=Streamlink()
    session.set_option('http-timeout',15)
    session.set_option('stream-timeout',20)
    session.set_option('hls-live-edge',3)
    session.set_option('ringbuffer-size',8*1024*1024)
    return session,session.streams(url)


def available_qualities(url,stop=None):
    blocks=[]
    def consume(block):
        if sum(map(len,blocks))+len(block)>16384:raise ValueError('Too many stream variants.')
        blocks.append(block)
    bounded_process([sys.executable,'-B',str(Path(__file__).resolve()),'--inspect',url],consume,stop=stop,timeout=35)
    return json.loads(b''.join(blocks))


def capture(url,quality,buffer,stop,lock_fd,on_update):
    provider=feed_command(url,quality,lock_fd)
    try:
        bounded_process(remux_command(),lambda block:(buffer.feed(block),on_update()),stdin=provider.stdout,
                        pass_fds=(lock_fd,),stop=stop,timeout=buffer.storage.limits.duration_seconds+10)
    finally:
        stop_process(provider,group=True)
        if provider.stdout:provider.stdout.close()
        buffer.finish()


def worker():
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(0)) # Unwind Streamlink source/muxer context on Stop.
    try:
        url=sys.argv[2]
        session,streams=resolve_feed(url)
        if sys.argv[1]=='--inspect':
            names=[name for name in streams if name not in ('best','worst','best-unfiltered','worst-unfiltered')][:100]
            print(json.dumps({'qualities':names,'available':bool(streams)}));return
        quality=sys.argv[3]
        if quality not in streams:sys.exit(2)
        # No Streamlink file output. Only a bounded OS pipe feeds the copy-only remuxer.
        with streams[quality].open() as source:
            while True:
                data=source.read(188*128)
                if not data:break
                sys.stdout.buffer.write(data);sys.stdout.buffer.flush()
    except BrokenPipeError:pass
    except Exception:sys.exit(2)

if __name__=='__main__':worker()
