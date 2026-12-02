"""Bounded local media checks. Does not pretend to adjudicate copyright or semantic truth."""
import json
import math
import re
import subprocess
from backend.publishing.publishing_pack import UNSAFE_COPY
from backend.editing.media_timing import inspect_timing


def technical_qc(source):
    blockers=[];duration=None
    try:
        result=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration:stream=codec_type,width,height,sample_rate','-of','json',source['path']],capture_output=True,timeout=30,check=True)
        if len(result.stdout)>65536:raise ValueError('Probe output too large')
        data=json.loads(result.stdout);duration=float(data['format']['duration']);streams=data['streams']
        videos=[s for s in streams if s.get('codec_type')=='video'];audio=[s for s in streams if s.get('codec_type')=='audio']
        if not math.isfinite(duration) or not 5<=duration<=180:blockers.append('Duration outside configured 5–180 second Shorts bounds.')
        if len(videos)!=1 or videos[0].get('width',0)>videos[0].get('height',0) or min(videos[0].get('width',0),videos[0].get('height',0))<240:blockers.append('Need a readable portrait/square finished video.')
        if not audio:blockers.append('Final audio stream is missing; review intentional silent content manually.')
        # No stdout/log accumulation; decoding is bounded to 180s of media and 240s wall time.
        subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-threads','1','-i',source['path'],'-t','181','-map','0:v:0','-map','0:a:0?','-f','null','-'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=240,check=True)
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):blockers.append('Full bounded audio/video decode failed or was unavailable.')
    timing=inspect_timing(source['path']);blockers.extend(timing['blockers'])
    return {'ok':not blockers,'technical_ok':not blockers,'duration':duration,'blockers':blockers,'av_quality':timing}


def content_qc(source):
    """Only narrow extractive quoted captions pass automatically; other claims require review."""
    result=technical_qc(source);clip=next(c for c in source['pack']['clips'] if c['index']==source['clip_index'])
    evidence=clip.get('publishing_evidence') or {};details=clip.get('details') or {};layers=clip.get('render_layers') or {}
    blockers=result['blockers'];text=str(evidence.get('text','')).strip().casefold()
    # Mere word overlap or an AI viral score cannot prove a title describes this clip.
    quoted=all(isinstance(details.get(k),str) and details[k].startswith('“') and details[k].endswith('”') and len(details[k])>5 and details[k][1:-1].casefold() in text for k in ('title','description'))
    if not evidence.get('reliable') or not quoted:blockers.append('Scene/title factual accuracy is not independently verified. Review exact footage and metadata.')
    if not layers.get('subtitles') or clip.get('caption_export',{}).get('status') not in (None,'completed'):
        blockers.append('Finished readable-caption evidence is missing. Transcript text alone is not a caption render.')
    if UNSAFE_COPY.search(' '.join(str(details.get(k,'')) for k in ('title','description','hashtags'))):blockers.append('Unsupported promotional/trend promise in publishing metadata.')
    if re.search(r'\b(official|confirmed|guaranteed)\b',details.get('title',''),re.I):blockers.append('Unverified authenticity claim.')
    result.update(ok=not blockers,caption_evidence='render layer only; quoted-text validation' if layers.get('subtitles') else None)
    return result
