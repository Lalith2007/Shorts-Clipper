"""Selected live excerpts only: bounded source-copy extraction and local native draft preparation."""
from __future__ import annotations
import math
import json
import os
import subprocess
import sys
from pathlib import Path
from fractions import Fraction
import uuid

from backend.live.live_buffer import file_bytes, video_pts
from backend.live.live_capture import bounded_process
from backend.editing.native_quality import probe_media, native_vertical_dimensions, output_audio_args


def candidate_bounds(spike,pre=25,post=30,latency=0,earliest=0):
    if not all(math.isfinite(x) for x in (spike,pre,post,latency,earliest)):raise ValueError('Invalid highlight timing')
    reaction=spike-latency
    if reaction<earliest:raise ValueError('Reaction precedes recorded footage; increase history or correct latency')
    start=max(earliest,reaction-pre)
    return {'start':start,'end':reaction+post,'reaction_seconds':reaction,'missing_preroll':start>reaction-pre,
            'latency_seconds':latency,'timing_notice':'Approximate playback alignment; inspect the saved clip and adjust chat delay if necessary.'}


def extract_highlight(storage,lease,destination,start,end,*,stop=None,lock_fd=None):
    destination=Path(destination)
    if destination.exists() or destination.is_symlink():raise ValueError('Highlight destination exists; previous media must never be overwritten')
    if end<=start or end-start>75:raise ValueError('Invalid highlight duration')
    def feed(pipe):
        for fd in lease.fds:
            os.lseek(fd,0,os.SEEK_SET)
            while True:
                block=os.read(fd,188*128)
                if not block:break
                pipe.write(block)
    # Start on a genuine keyframe before the requested pre-roll, never an arbitrary TS boundary.
    with lease.paths[0].open('rb') as stream:
        head=stream.read(188*100)
    origin=next((pts for offset in range(0,len(head)-187,188) if (pts:=video_pts(head[offset:offset+188])) is not None),None)
    if origin is None:raise ValueError('Cannot establish a decodable source timeline; original history retained until expiry.')
    keyframes=[];format_start=None
    fds=lease.fds+(() if lock_fd is None else (lock_fd,))
    source_info=probe_media(lease.paths[0],pass_fds=fds)
    for path in lease.paths:
        collected=bytearray()
        def collect(block):
            if len(collected)+len(block)>1_000_000:raise ValueError('Keyframe index exceeds its safe memory bound')
            collected.extend(block)
        bounded_process(['ffprobe','-v','error','-show_packets','-show_format','-show_streams',
                         '-show_entries','packet=codec_type,pts_time,dts_time,flags:format=start_time:stream=codec_type,width,height,codec_name,avg_frame_rate,r_frame_rate,color_transfer,sample_rate,channels','-of','json',str(path)],
                        collect,pass_fds=fds,stop=stop,timeout=30)
        indexed=json.loads(collected)
        video=next((s for s in indexed.get('streams',[]) if s.get('codec_type')=='video'),{})
        audio=next((s for s in indexed.get('streams',[]) if s.get('codec_type')=='audio'),None)
        audio_signature=lambda stream:tuple((stream or {}).get(key) for key in ('codec_name','sample_rate','channels'))
        try:rate=Fraction(video.get('avg_frame_rate') or '0/1')
        except (ValueError,ZeroDivisionError):rate=Fraction(video.get('r_frame_rate') or '0/1')
        if rate<=0:rate=Fraction(video.get('r_frame_rate') or '0/1')
        if ((video.get('width'),video.get('height'),video.get('codec_name'),video.get('color_transfer')) !=
            (source_info['width'],source_info['height'],source_info['codec'],source_info['color_transfer']) or
            abs(float(rate)-source_info['fps'])>max(.08,source_info['fps']*.001) or audio_signature(audio)!=audio_signature(source_info['audio'])):
            raise ValueError('Selected feed format changed inside this highlight. No resized, lower-FPS or mixed-color substitute was saved.')
        if format_start is None:format_start=float(indexed['format']['start_time'])
        for packet in indexed.get('packets',[]):
            if packet.get('codec_type')=='video' and 'K' in packet.get('flags','') and packet.get('pts_time') not in (None,'N/A'):
                pts=float(packet['pts_time']);moment=lease.start+pts-origin
                if moment<=start+1e-5:keyframes.append((moment,pts,float(packet.get('dts_time') or pts)))
    if not keyframes:raise ValueError('No preceding keyframe is available. No shortened pre-roll or broken clip was saved.')
    actual_start,key_pts,key_dts=max(keyframes)
    audio_filter=['-bsf:a','aac_adtstoasc'] if (source_info.get('audio') or {}).get('codec_name')=='aac' else []
    args=['ffmpeg','-v','error','-nostdin','-fflags','+genpts','-f','mpegts','-i','pipe:0',
          '-ss',str(max(0,key_dts-format_start-1e-5)),'-t',str(end-actual_start+key_pts-key_dts),'-map','0:v:0','-map','0:a:0?',
          # ADTS-to-ASC discovers AAC decoder config from the first packet. Delay the init
          # segment until then; empty_moov alone writes an invalid mp4a.40.0 browser track.
          '-c','copy',*audio_filter,'-avoid_negative_ts','make_zero','-movflags','frag_keyframe+empty_moov+delay_moov','-f','mp4','pipe:1']
    try:
        with storage.writer(destination,'saved') as output:
            bounded_process(args,output.write,feed=feed,pass_fds=fds,stop=stop,timeout=120)
        info=probe_media(destination)
        if not end-start-.3 <= info['duration'] <= end-actual_start+2:
            raise ValueError('Selected source timing is incomplete; no shorter substitute was saved')
        timing=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','stream=codec_type,start_time',
                                                  '-of','json',str(destination)],timeout=30))
        starts={row['codec_type']:float(row.get('start_time') or 0) for row in timing['streams']}
        if 'audio' in starts and abs(starts['audio']-starts['video'])>max(.15,2/info['fps']):
            raise ValueError('Original video/audio boundaries do not align safely; no unsynchronized draft was saved')
        info.update(actual_start=actual_start,requested_start=start,actual_end=end)
        return info
    except Exception:
        if destination.is_file() and not destination.is_symlink():destination.unlink() # Only our incomplete, unpublished file.
        raise


def cached_transcript(source):
    """Offline-only cache: never let Whisper resolve or download a missing model."""
    from faster_whisper import WhisperModel
    model=WhisperModel('base',device='cpu',compute_type='int8',cpu_threads=2,num_workers=1,local_files_only=True)
    segments,info=model.transcribe(str(source),word_timestamps=True,beam_size=1,vad_filter=True)
    rows=[]
    for segment in segments:
        words=[{'word':w.word.strip(),'start':float(w.start),'end':float(w.end),'probability':float(w.probability)} for w in (segment.words or [])]
        rows.append({'start':float(segment.start),'end':float(segment.end),'text':segment.text,'words':words,
                     'avg_logprob':float(segment.avg_logprob),'no_speech_prob':float(segment.no_speech_prob)})
        if len(rows)>500:raise ValueError('Live transcript exceeded safe segment limit')
    return {'language':info.language,'segments':rows}


def bounded_transcript(source,*,fds=(),stop=None):
    encoded=bytearray()
    def collect(block):
        if len(encoded)+len(block)>1_000_000:raise ValueError('Offline transcription exceeded its safe output limit')
        encoded.extend(block)
    bounded_process([sys.executable,'-B','-m','backend.live.live_processing','--transcribe',str(source)],collect,
                    pass_fds=fds,stop=stop,timeout=180)
    return json.loads(encoded)


def automatic_caption_config(transcript, duration):
    """Use only plausible cached word timings, in the existing Remotion design units."""
    captions = []
    for segment in transcript.get('segments', []):
        if segment.get('no_speech_prob', 0) > .6 or segment.get('avg_logprob', 0) < -1:
            continue
        for word in segment.get('words', []):
            start, end = word.get('start'), word.get('end')
            text = str(word.get('word', '')).strip()[:100]
            if (not text or not isinstance(start, (int, float)) or not isinstance(end, (int, float))
                    or not math.isfinite(start) or not math.isfinite(end)
                    or not 0 <= start < end <= duration + .1 or word.get('probability', 1) < .5):
                continue
            if captions and start * 1000 < captions[-1]['startMs']:
                continue
            captions.append({'text': text, 'startMs': round(start * 1000), 'endMs': round(min(end, duration) * 1000)})
            if len(captions) >= 1000:
                break
        if len(captions) >= 1000:
            break
    if not captions:
        return None
    return {'captions': captions, 'position': 'bottom', 'style': {
        'fontFamily': 'Verdana', 'fontSize': 52.8, 'fontColor': '#FFFFFF',
        'highlightColor': '#FFDD00', 'borderColor': '#000000', 'borderWidth': 3,
        # Existing non-scaling active-word animation prevents default-spacing overlap.
        # Manual Pop remains available and unchanged in the existing subtitle controls.
        'bgColor': '#000000', 'bgOpacity': 0, 'animation': 'word-highlight', 'wordSpacing': 0}}


def prepare_short(storage,source,store,title,stream_url,timing,*,lock_fd=None,stop=None,transcribe=True):
    """Light native center crop, actual branding and a review pack. No Gemini, research or upload hooks."""
    from backend.editing.branding import load_settings, watermark_patch
    info=probe_media(source)
    if info.get('color_transfer') in ('smpte2084','arib-std-b67'):
        raise ValueError('Live HDR highlight retained. Native draft rendering requires an SDR source; no silent tone mapping or enhancement.')
    job=str(uuid.uuid4());work=storage.root/'scratch'/job;work.mkdir(mode=0o700)
    settings=load_settings();width,height=native_vertical_dimensions(info['width'],info['height'])
    clean=work/'live_clip_1_clean.mp4';final=work/'live_clip_1.mp4';fds=() if lock_fd is None else (lock_fd,)
    try:
        crop=f'crop={width}:{height}:(iw-ow)/2:(ih-oh)/2'
        args=['ffmpeg','-v','error','-nostdin','-threads','2','-i',str(source),'-map','0:v:0','-map','0:a:0?',
              '-vf',crop,'-c:v','libx264','-threads','2','-preset','fast','-crf','18','-pix_fmt','yuv420p','-fps_mode','passthrough',
              *output_audio_args(info),'-movflags','frag_keyframe+empty_moov','-f','mp4','pipe:1']
        with storage.writer(clean,'scratch') as writer:bounded_process(args,writer.write,pass_fds=fds,stop=stop,timeout=240)
        if settings['enabled']:
            patch=work/'branding.png'
            # Small deterministic logo art; reserve its worst-case RGBA footprint before creation.
            storage.check('scratch',max(1_000_000,width*height*4))
            x,y=watermark_patch(width,height,settings,patch)
            args=['ffmpeg','-v','error','-nostdin','-threads','2','-i',str(clean),'-i',str(patch),
                  '-filter_complex_threads','1','-filter_complex',f'[0:v]format=rgba[v];[v][1:v]overlay={x}:{y}:format=rgb',
                  '-map','0:a:0?','-c:v','libx264','-threads','2','-preset','fast','-crf','16','-pix_fmt','yuv420p','-fps_mode','passthrough',
                  *output_audio_args(info),'-movflags','frag_keyframe+empty_moov','-f','mp4','pipe:1']
            with storage.writer(final,'scratch') as writer:bounded_process(args,writer.write,pass_fds=fds,stop=stop,timeout=240)
        else:clean.rename(final)
        transcript={'segments':[]};notice='Captions require review. No cached transcription was requested.'
        if transcribe:
            try:
                transcript=bounded_transcript(source,fds=fds,stop=stop)
                notice='Offline transcription saved. Animated caption export is pending in the open website; keep it open. Review speech and Word Spacing before publishing.'
            except Exception:notice='Offline transcription unavailable. Selected source and draft retained; captions can be edited using existing controls. No model was downloaded.'
        caption_config=automatic_caption_config(transcript,info['duration'])
        if transcribe and not caption_config:
            notice='No reliable cached word timing was available. Source and draft retained without invented captions; review manually. No model was downloaded.'
        clip={'start':0,'end':info['duration'],'branding':settings,'media':probe_media(final),'render_status':'completed',
              'automatic_captions':{'status':'pending' if caption_config else 'unavailable','config':caption_config}}
        metadata={'shorts':[clip],'transcript':transcript,'live_highlight':timing,
                  'source_quality':{'download_reencoded':False,'policy':'Original compressed selected excerpt; center-cropped native H.264 draft. No enhancement.',
                                    'media':info},'caption_notice':notice}
        # Before the store copies any media, reserve the exact bytes plus bounded metadata headroom.
        with storage.lock:
            storage.check('saved',file_bytes(work)+2_000_000)
            pack=store.create(job,work,metadata,'live',{'title':title[:100],'url':stream_url},enrich=None)
            if not pack['clips']:raise ValueError('Selected highlight source retained, but native draft could not be archived')
            storage.register_pack(job,Path(pack['folder']))
        # Conservative clip-specific fields, never invented scene claims or trend research.
        details=pack['clips'][0]['details']
        from backend.publishing.publishing_context import transcript_evidence
        evidence=transcript_evidence(transcript,0,info['duration'])
        draft_title=f'{title[:60]} — selected live moment'
        if evidence.get('reliable'):
            quote=' '.join(evidence['text'].split()[:12])[:68].strip()
            draft_title=f'{title.split(" live")[0][:22]}: “{quote}”'
        with store.lock, storage.lock:
            details.update(title=draft_title,
                description=f'Chat-selected excerpt at monitoring time {timing["start"]:.1f}–{timing["end"]:.1f}s. Review the content, captions and timing before publishing.',
                hashtags='#LiveHighlight #StreamHighlights',tags=f'{title[:80]}, live highlight',status='needs_review',notice=notice+' Chat activity is not proof of entertainment. Hashtags are unverified; no trend research was requested.')
            store._commit(pack)
        return pack,notice
    finally:
        # Dedicated per-candidate scratch only; never delete a source or a saved pack.
        for path in work.iterdir():
            if path.is_file() and not path.is_symlink():path.unlink()
        work.rmdir()


if __name__=='__main__':
    if len(sys.argv)!=3 or sys.argv[1]!='--transcribe':sys.exit(2)
    # Dedicated offline child: even a library regression cannot make a network/model-download call.
    import socket
    os.environ['HF_HUB_OFFLINE']='1';os.environ['TRANSFORMERS_OFFLINE']='1'
    def no_network(*args,**kwargs):raise RuntimeError('Offline transcription cannot access the network')
    socket.socket.connect=no_network
    try:print(json.dumps(cached_transcript(sys.argv[2]),allow_nan=False))
    except Exception:sys.exit(2)
