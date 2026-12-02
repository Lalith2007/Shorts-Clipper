"""Bounded reads of two independently indexed fragmented MP4 tracks."""
from dataclasses import dataclass
import hashlib
import re
import struct
import subprocess
import time

import httpx

from backend.editing.native_quality import best_audio_format, original_audio_formats
from backend.replay.segmented_vod import MIB, MAX_FRAGMENT, SCRATCH_LIMIT, SegmentedError, TransferError, WindowOverflow, media_url

INDEX_LIMIT = 256 * 1024
RANGE_LIMIT = 16 * MIB


@dataclass(frozen=True)
class Span:
    start: float
    end: float
    offset: int
    size: int


@dataclass(frozen=True)
class Track:
    url: str
    length: int
    init: bytes
    spans: tuple


@dataclass(frozen=True)
class PairedIndex:
    video: Track
    audio: Track

    def digest(self):
        fingerprint = hashlib.sha256()
        for track in self.video, self.audio:
            fingerprint.update(hashlib.sha256(track.init).digest())
            fingerprint.update(struct.pack('>Q',track.length))
            for span in track.spans:
                fingerprint.update(struct.pack('>ddQQ',span.start,span.end,span.offset,span.size))
        return fingerprint.hexdigest()


def replay_audio(info, offered):
    originals = original_audio_formats(offered)
    if not originals:
        # Some YouTube replays label the original via ASR rather than audioTrack.
        # Require a single consistent language and no numbered alternate track IDs.
        captions = info.get('automatic_captions') or {}
        audio = [f for f in offered if f.get('acodec') not in (None, 'none')]
        labels = {key[:-5].lower() for key, rows in captions.items() if key.endswith('-orig') and rows}
        if (len(labels) == 1 and audio and all(isinstance(f.get('language'), str) and f['language'].lower() in labels
                and f.get('language_preference') == -1 and re.fullmatch(r'\d+(?:-drc)?', str(f.get('format_id'))) for f in audio)):
            originals = audio
    return best_audio_format(f for f in originals if not f.get('has_drm') and f.get('protocol') == 'https'
                             and f.get('ext') == 'm4a' and not str(f.get('format_id')).endswith('-drc'))


def ranged(url, start, end, size):
    if not 0 <= start < end <= size or end-start > RANGE_LIMIT:
        raise SegmentedError('Invalid bounded media byte range.')
    last = end-1
    deadline = time.monotonic()+75
    try:
        with httpx.stream('GET', media_url(url), timeout=12, follow_redirects=False, trust_env=False,
                          headers={'Range':f'bytes={start}-{last}', 'Accept-Encoding':'identity'}) as r:
            if r.status_code in (403,408,429,500,502,503,504):
                raise TransferError('YouTube media range temporarily unavailable. Refresh the index and retry the same window.')
            if (r.status_code != 206 or r.headers.get('content-range') != f'bytes {start}-{last}/{size}'
                    or r.headers.get('content-encoding','identity').lower() != 'identity'
                    or r.headers.get('content-length',str(end-start)) != str(end-start)):
                message = 'Server did not honor the exact media byte range. No full download was attempted.'
                # An ignored or mismatched range can clear with a fresh signed URL.
                # Never inspect its body or substitute a different rendition.
                if r.status_code in (200, 206, 416):
                    raise TransferError(message + ' Retrying with a refreshed index.')
                raise SegmentedError(message)
            seen = 0
            for block in r.iter_raw(128 * 1024):
                seen += len(block)
                if seen > end-start:raise SegmentedError('Media byte range exceeded its bound.')
                if time.monotonic() > deadline:raise TransferError('Bounded media range timed out.')
                yield block
            if seen != end-start:raise TransferError('Incomplete media byte range.')
    except httpx.HTTPError:
        raise TransferError('Network interrupted bounded media retrieval.') from None


def indexed_track(fmt, duration, *, video=False):
    length = fmt.get('filesize')
    if type(length) is not int or length < 84:
        raise SegmentedError('Exact media stream length is unavailable; no full download was attempted.')
    url = media_url(fmt.get('url'))
    prefix = b''.join(ranged(url,0,min(length,INDEX_LIMIT),length))
    generic = 'This fragmented MP4 has no usable flat segment index. No full download was attempted.'
    cursor, boxes = 0, []
    while cursor+8 <= len(prefix):
        size, kind = struct.unpack_from('>I4s',prefix,cursor)
        if not 8 <= size <= len(prefix)-cursor:break
        if kind == b'sidx':break
        if kind not in (b'ftyp', b'moov', b'free'):raise SegmentedError(generic)
        if kind==b'moov' and any(tag in prefix[cursor+8:cursor+size] for tag in (b'encv',b'enca',b'pssh')):
            raise SegmentedError('Encrypted media is not supported by segmented mode.')
        boxes.append(kind);cursor += size
    else:
        raise SegmentedError(generic)
    if kind != b'sidx' or boxes.count(b'ftyp') != 1 or boxes.count(b'moov') != 1 or not 32 <= size <= len(prefix)-cursor:
        raise SegmentedError(generic)
    version = prefix[cursor+8];scale = struct.unpack_from('>I',prefix,cursor+16)[0]
    header = 32 if version==0 else 40
    if version not in (0,1) or not scale or size < header:raise SegmentedError(generic)
    earliest, gap = struct.unpack_from('>II' if version==0 else '>QQ',prefix,cursor+20)
    count = struct.unpack_from('>H',prefix,cursor+header-2)[0]
    if not count or size != header+12*count or earliest/scale > .15:raise SegmentedError(generic)
    offset = cursor+size+gap; ticks = earliest; spans = []
    for n in range(count):
        size, step, sap = struct.unpack_from('>III',prefix,cursor+header+12*n)
        # Reject hierarchical indexes, huge segments and video without a clean random-access boundary.
        if not 0 < size <= MAX_FRAGMENT or not 0 < step/scale <= 90 or (video and sap not in (0x90000000,0xa0000000)):
            raise SegmentedError(generic)
        spans.append(Span(round(ticks/scale,6),round((ticks+step)/scale,6),offset,size))
        offset += size;ticks += step
    if offset > length:raise SegmentedError(generic)
    # YouTube metadata can round a valid indexed duration to the nearest second.
    tolerance = .5 if duration % 1 == 0 else .25
    if abs(spans[-1].end-duration)>tolerance:
        raise SegmentedError('Indexed media duration does not match the reported source. No full download was attempted.')
    return Track(url,length,prefix[:cursor],tuple(spans))


def verify_window(path, duration):
    import av

    try:
        with av.open(str(path)) as container:
            video, audio = container.streams.video[0], container.streams.audio[0]
            timelines = {video.index: [], audio.index: []}
            for packet in container.demux(video,audio):
                if not packet.size:continue
                start = float(packet.pts*packet.time_base)
                end = start+float(packet.duration*packet.time_base)
                timelines[packet.stream.index].append((start,end))
            for points in timelines.values():
                points.sort()
                if (not points or abs(points[0][0])>.15 or abs(max(end for _,end in points)-duration)>.15
                        or any(b[0]-a[1]>.15 for a,b in zip(points,points[1:]))):
                    raise ValueError('incomplete timeline')
            bounds=[(points[0][0],max(end for _,end in points)) for points in timelines.values()]
            if any(abs(a-b)>.15 for a,b in zip(*bounds)):raise ValueError('misaligned streams')
    except (OSError,ValueError,TypeError,IndexError,av.FFmpegError):
        raise SegmentedError('Paired window failed the 150 ms A/V timeline check. No analysis was started.') from None


def transfer_pair(path, window, index, check, *, pass_fds=()):
    audio = tuple(s for s in index.audio.spans if s.end>window.start and s.start<window.end)
    if not audio or audio[0].start>window.start+.15 or audio[-1].end<window.end-.15:
        raise SegmentedError('Original audio does not cover the selected video window.')
    tracks = ((index.video,window.fragments,path.with_suffix('.video.mp4')),
              (index.audio,audio,path.with_suffix('.audio.m4a')))
    size = sum(len(track.init)+sum(s.size for s in spans) for track,spans,_ in tracks)
    if size>min(window.limit,(SCRATCH_LIMIT-MIB)//2):
        raise WindowOverflow(size/(window.end-window.start)*1.15)
    check(size*2 + MIB)  # Both local inputs plus the stream-copied output coexist during mux.
    owned = []
    try:
        for track, spans, target in tracks:
            with target.open('xb') as output:
                owned.append(target);check(len(track.init));output.write(track.init)
                start,end = spans[0].offset,spans[-1].offset+spans[-1].size
                for a in range(start,end,RANGE_LIMIT):
                    for block in ranged(track.url,a,min(a+RANGE_LIMIT,end),track.length):
                        check(len(block));output.write(block)
        if path.exists() or path.is_symlink():raise SegmentedError('Refusing to overwrite a saved segment.')
        try:
            with path.open('xb'):owned.append(path)
            command=['ffmpeg','-y','-nostdin','-v','error','-xerror','-copyts',
                     '-protocol_whitelist','file','-i',str(tracks[0][2]),'-protocol_whitelist','file','-i',str(tracks[1][2]),
                     '-ss',str(window.start),'-t',str(window.end-window.start),'-map','0:v:0','-map','1:a:0',
                     '-c','copy','-avoid_negative_ts','make_zero','-fs',str(size+MIB),'-f','matroska',str(path)]
            subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=90,pass_fds=pass_fds)
            if not 0 < path.stat().st_size <= size+MIB:raise ValueError('unexpected mux size')
        except (OSError,ValueError,subprocess.SubprocessError):
            raise SegmentedError('Native video/original-audio window could not be muxed. No transcode or full download was attempted.') from None
        check(0)
        verify_window(path,window.end-window.start)
        owned.remove(path)
    finally:
        for target in owned:target.unlink(missing_ok=True)
    return size
