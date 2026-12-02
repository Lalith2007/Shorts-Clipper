"""Opt-in edits to a rendered Short, with one timeline for audio, video and words."""
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

from backend.editing.media_timing import inspect_timing
from backend.editing.native_quality import probe_media
from backend.editing.opening_rank import speech_evidence


def keeps(duration, words, silences, threshold=.6):
    if not math.isfinite(duration) or not 15 <= duration <= 60 or not .4 <= threshold <= 5:
        return []
    cuts = []
    for a, b in silences:
        if b-a >= threshold and 5 <= a < b <= duration-1:
            cuts.append((a+.12, b-.12))
    for i, (a,b,text) in enumerate(words):
        if (0 < i < len(words)-1 and text.casefold().strip(',.!?…') in {'um','uh'}
                and 5.1 <= a < b <= duration-1 and .09 <= b-a <= .65
                and a-words[i-1][1] >= .09 and words[i+1][0]-b >= .09):
            cuts.append((a-.02,b+.02))
    if not cuts:
        return []
    result, cursor = [], 0
    for a,b in sorted(cuts):
        if b <= cursor:
            continue
        if a > cursor:
            result.append([cursor,a])
        cursor=b
    result.append([cursor,duration])
    if len(result) > 9 or any(b-a<.08 for a,b in result) or sum(b-a for a,b in result)<15:
        return []
    return result


def caption_timeline(transcript, clip):
    start,end=clip['start'],clip['end']
    intervals=clip.get('retention_keeps')
    if not intervals:
        return transcript,start,end
    segments=[]; offset=0
    for a,b in intervals:
        rows=[]
        for segment in transcript.get('segments', []):
            for w in segment.get('words', []):
                left,right=max(a,w['start']-start),min(b,w['end']-start)
                if left<right:
                    rows.append({**w,'start':offset+left-a,'end':offset+right-a})
        segments.append({'words':rows}); offset+=b-a
    return {**transcript,'segments':segments},0,offset


def _filter(intervals):
    parts=[]
    for i,(a,b) in enumerate(intervals):
        parts.extend([f'[0:v]trim=start={a:.6f}:end={b:.6f},setpts=PTS-STARTPTS[v{i}]',
            f'[0:a]atrim=start={a:.6f}:end={b:.6f},asetpts=PTS-STARTPTS'
            + (',afade=t=in:d=0.015' if i else '')
            + (f',afade=t=out:st={b-a-.015:.6f}:d=0.015' if i+1<len(intervals) else '') + f'[a{i}]'])
    parts.append(''.join(f'[v{i}][a{i}]' for i in range(len(intervals))) + f'concat=n={len(intervals)}:v=1:a=1[v][a]')
    return ';'.join(parts)


def still_interval(path, start, end):
    import numpy as np

    frame_size = 64 * 64
    # Downsample only the candidate cut and its edges. This rejects motion; it does
    # not infer that a visually still moment is unimportant.
    result = subprocess.run(['ffmpeg','-nostdin','-v','error','-ss',str(max(0,start-.12)),
        '-t',str(end-start+.24),'-threads','1','-i',str(path),'-an','-filter_threads','1',
        '-vf','fps=10,scale=64:64,format=gray','-c:v','rawvideo','-threads','1','-f','rawvideo','-'],
        capture_output=True,check=True,timeout=15)
    if not 2 * frame_size <= len(result.stdout) or len(result.stdout) % frame_size:
        return False
    frames = np.frombuffer(result.stdout,dtype=np.uint8).reshape(-1,frame_size).astype(np.int16)
    change = np.abs(frames - frames[0])
    return bool(np.all((change >= 16).sum(axis=1) <= frame_size*.01))


def polish(path, transcript, clip, *, branded, threshold):
    path=Path(path); duration=clip['end']-clip['start']
    # Require every word intersecting this clip to have usable timings. In
    # particular, a low-confidence neighbor must not be mistaken for silence.
    if not 15 <= duration <= 60 or 'framing_plan' in clip:
        return []
    start, end = clip['start'], clip['end']
    evidence, uncertain = speech_evidence(transcript)
    words = [(a-start,b-start,t) for a,b,t in evidence if start < b and a < end]
    if not words or any(start < b and a < end for a,b in uncertain):
        return []
    if any(c < b-.01 for (_,b,_),(c,_,_) in zip(words,words[1:])):
        return []
    try:
        cmd=['ffmpeg','-nostdin','-hide_banner','-i',str(path),'-t',str(duration),'-vn','-af',
             f'silencedetect=noise=-45dB:d={threshold}', '-f','null','-']
        log=subprocess.run(cmd,capture_output=True,text=True,check=True,timeout=35).stderr
        edges=re.findall(r'silence_(start|end):\s*(-?\d+(?:\.\d+)?)',log)
        silences=[(float(a),float(b)) for (first,a),(second,b) in zip(edges,edges[1:]) if first=='start' and second=='end'
                  and not any(x<float(b) and y>float(a) for x,y,_ in words)]
        intervals=keeps(duration,words,silences,threshold)
        if not intervals:
            return []
        if not all(still_interval(path, b, a) for (_,b),(a,_) in zip(intervals,intervals[1:])):
            return []
        assets=[path]+([path.with_name(path.stem+'_clean.mp4')] if branded else [])
        with tempfile.TemporaryDirectory(prefix='polish-',dir=path.parent) as staging:
            outputs=[]
            for i,asset in enumerate(assets):
                target=Path(staging)/f'{i}.mp4'
                subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(asset),'-filter_complex',_filter(intervals),
                    '-map','[v]','-map','[a]','-c:v','libx264','-preset','fast','-crf','17','-threads','2','-c:a','aac','-b:a','192k',str(target)],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=180)
                timing=inspect_timing(target)
                previous, edited = probe_media(asset), probe_media(target)
                if (not timing['ok'] or abs(timing['streams']['video']['duration']-sum(b-a for a,b in intervals))>.15
                        or any(previous[k] != edited[k] for k in ('width','height','fps_fraction'))):
                    return []
                backup = target.with_suffix('.original.mp4')
                os.link(asset, backup)
                outputs.append((target,backup,asset))
            replaced = []
            try:
                for target,backup,asset in outputs:
                    os.replace(target,asset)
                    replaced.append((backup,asset))
            except OSError:
                try:
                    for backup,asset in reversed(replaced):
                        os.replace(backup,asset)
                except OSError as error:
                    raise RuntimeError('Trim rollback could not restore both generated exports; do not archive this job.') from error
                raise
        return intervals
    except (OSError,subprocess.SubprocessError,ValueError,KeyError):
        return []
