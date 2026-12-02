"""Bounded, native, finalized YouTube HLS retrieval. No ordinary downloader fallback."""
from dataclasses import dataclass
import math
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from backend.editing.native_quality import original_audio_formats, ranked_video_formats, supports_hdr_tonemap

MIB = 1024**2
MIN_FREE = 4 * 1024**3
SCRATCH_LIMIT = 1_000_000_000
MANIFEST_LIMIT = 8 * MIB
MAX_FRAGMENT = 96 * MIB
LONG_VIDEO_SECONDS = 1800


class SegmentedError(ValueError):
    pass


class TransferError(SegmentedError):
    pass


class WindowOverflow(SegmentedError):
    def __init__(self, bytes_per_second):
        super().__init__('Native bitrate exceeded the safe window estimate. No lower-quality format was substituted.')
        self.bytes_per_second=bytes_per_second


def media_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        if (parsed.scheme == 'https' and parsed.port in (None, 443) and not parsed.username
                and not parsed.password and not parsed.fragment and (host == 'manifest.googlevideo.com'
                    or host.endswith('.googlevideo.com') or host == 'googlevideo.com')):
            return url
    except (TypeError, ValueError):
        pass
    raise SegmentedError('Bounded retrieval requires an HTTPS YouTube media host. No full download was started.')


@dataclass(frozen=True)
class Fragment:
    start: float
    end: float
    url: str


@dataclass(frozen=True)
class Window:
    start: float
    end: float
    next_at: float
    fragments: tuple
    limit: int


def parse_playlist(text, url):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != '#EXTM3U' or lines[-1] != '#EXT-X-ENDLIST':
        raise SegmentedError('Bounded retrieval needs a finalized HLS media playlist, not an active or growing stream.')
    fragments, cursor, duration, fragment_urls = [], 0., None, set()
    unsupported = ('#EXT-X-MAP', '#EXT-X-BYTERANGE', '#EXT-X-KEY', '#EXT-X-DISCONTINUITY',
                   '#EXT-X-STREAM-INF', '#EXT-X-I-FRAMES-ONLY', '#EXT-X-GAP', '#EXT-X-PART', '#EXT-X-SKIP')
    for line in lines[1:-1]:
        if line.startswith(unsupported):
            raise SegmentedError('This HLS layout is not supported for native bounded retrieval.')
        if line.startswith('#EXTINF:'):
            try:
                if duration is not None: raise ValueError
                duration = float(line.removeprefix('#EXTINF:').split(',', 1)[0])
                if not math.isfinite(duration) or not 0 < duration <= 90: raise ValueError
            except ValueError:
                raise SegmentedError('Unsupported HLS fragment duration.') from None
        elif not line.startswith('#'):
            target = media_url(urljoin(url, line))
            if duration is None or target in fragment_urls:
                raise SegmentedError('HLS fragments must have independent addresses and known lengths.')
            fragment_urls.add(target)
            fragments.append(Fragment(cursor, round(cursor + duration, 6), target))
            cursor, duration = fragments[-1].end, None
    if duration is not None or len(fragments) < 2 or cursor < 30:
        raise SegmentedError('No usable independent HLS fragments; no full download was started.')
    return tuple(fragments)


def plan_window(fragments, cursor, duration, overlap, bytes_per_second, capacity):
    # Enough room for analysis context, one scratch render and archive copies. Leave room
    # for bitrate spikes and tune the next window using actual transferred bytes.
    budget = min(int(capacity * .52), SCRATCH_LIMIT // 2)
    first = max(0, cursor - overlap)
    start_index = next(i for i, f in enumerate(fragments) if f.end > first + .001)
    start = fragments[start_index].start
    target = start + min(duration, budget / max(1, bytes_per_second))
    selected = []
    for f in fragments[start_index:]:
        if selected and f.end > target + .001: break
        if (f.end - start) * bytes_per_second > budget: break
        selected.append(f)
    if not selected:
        raise SegmentedError('Insufficient storage for even one native fragment. Free disk space; quality was not lowered.')
    end = selected[-1].end
    tail = fragments[-1].end
    if end-start < 15 or end <= cursor+1 or (end < tail and end-cursor < 15):
        raise SegmentedError('Insufficient storage for a native window with safe highlight overlap. Free disk space or reduce the configured overlap.')
    return Window(start,end,end,tuple(selected),budget)


def new_highlights(clips, start, end, source_end, existing):
    kept, known = [], list(existing)
    for clip in clips:
        a, b = round(start+clip['start'],3), round(start+clip['end'],3)
        # A candidate cut by the artificial right boundary belongs in the next window.
        if b > end or (start > 0 and a < start+1) or (end < source_end and b > end-3):
            continue
        if any(min(b,d)-max(a,c) >= .33*min(b-a,d-c) for c,d in known):
            continue
        kept.append(dict(clip,source_start=a,source_end=b));known.append((a,b))
    return kept


def blocks(url, *, manifest=False):
    url = media_url(url)
    deadline = time.monotonic() + (45 if manifest else 90)
    try:
        with httpx.stream('GET',url,timeout=12,follow_redirects=False,trust_env=False,
                          headers={'Accept-Encoding':'identity'}) as response:
            if response.status_code in (408, 429, 500, 502, 503, 504):
                raise TransferError('YouTube temporarily refused fragment access. Will retry the same window.')
            if response.status_code != 200 or response.headers.get('content-encoding','identity').lower() != 'identity':
                raise SegmentedError('YouTube did not serve an independent fragment. No full download was attempted.')
            length = response.headers.get('content-length','')
            limit = MANIFEST_LIMIT if manifest else MAX_FRAGMENT
            if length.isdecimal() and int(length)>limit:
                raise SegmentedError('A source response exceeds its bounded retrieval limit.')
            seen=0
            for block in response.iter_raw(128 * 1024):
                seen+=len(block)
                if time.monotonic()>deadline:raise TransferError('Native fragment retrieval timed out.')
                if seen>limit:raise SegmentedError('A source response exceeded its bounded retrieval limit.')
                yield block
            if not seen or (length.isdecimal() and seen!=int(length)):
                raise TransferError('Incomplete native fragment transfer.')
    except httpx.HTTPError:
        raise TransferError('Network interrupted native fragment retrieval.') from None


def transfer(path, window, read_blocks, check):
    total=0
    with path.open('xb') as output:
        for fragment in window.fragments:
            size=0
            for block in read_blocks(fragment.url):
                if not size and block[:1]!=b'\x47':
                    raise SegmentedError('Fragment is not native MPEG-TS. No full download was started.')
                size+=len(block);total+=len(block)
                if size>MAX_FRAGMENT:raise SegmentedError('A single native fragment exceeds the retrieval limit.')
                if total>window.limit:raise WindowOverflow(total/(fragment.end-window.start)*1.5)
                check(len(block));output.write(block)
            if not size or size % 188:
                raise TransferError('Incomplete or unsupported MPEG-TS fragment.')
    return total


def source_details(info):
    duration = info.get('duration')
    if type(duration) not in (int,float) or not math.isfinite(duration) or duration < 0:
        duration = None
    live = info.get('live_status') or ('was_live' if info.get('was_live') else 'not_live')
    return {'title':str(info.get('title') or 'YouTube source')[:250], 'duration':duration, 'live_status':live,
            'recommend_segmented':live=='was_live' or bool(duration and duration>=LONG_VIDEO_SECONDS),
            'native_formats':len(info.get('formats') or [])}


def native_playlist(info):
    details=source_details(info)
    if details['live_status'] in ('is_live','is_upcoming','post_live') or not details['duration']:
        raise SegmentedError('Wait for the livestream to finish processing and report a stable duration. Use the active livestream clipper for live broadcasts.')
    def number(row,key):
        value=row.get(key)
        return value if type(value) in (int,float) and math.isfinite(value) and value>0 else 0
    candidates=info.get('formats') or []
    offered=[f for f in candidates if not f.get('has_drm')]
    originals=original_audio_formats(offered)
    formats=ranked_video_formats(offered)
    from backend.replay.segmented_mp4 import PairedIndex, indexed_track, replay_audio
    audio=replay_audio(info,candidates)
    transient=None
    indexed_error=None
    hdr_blocked=False
    audio_blocked=False
    for rank,f in enumerate(formats):
        paired=f.get('protocol')=='https' and f.get('ext')=='mp4' and f.get('acodec')=='none'
        if paired:
            if not audio:
                audio_blocked=True;continue
        else:
            if f.get('protocol') not in ('m3u8','m3u8_native') or f.get('acodec') in ('none',None):continue
            if f not in originals:
                audio_blocked=True;continue
        if str(f.get('dynamic_range','')).upper().startswith(('HDR','HLG','DV')) and not supports_hdr_tonemap():
            hdr_blocked=True;continue
        try:
            if paired:
                video=indexed_track(f,details['duration'],video=True)
                audio_track=indexed_track(audio,details['duration'])
                if abs(video.spans[-1].end-audio_track.spans[-1].end)>.15:
                    raise SegmentedError('Indexed video and original audio have different timelines. No full download was attempted.')
                fragments=PairedIndex(video,audio_track)
            else:
                fragments=parse_playlist(b''.join(blocks(f['url'],manifest=True)).decode('utf-8'),f['url'])
                if abs(fragments[-1].end-details['duration'])>max(5,fragments[0].end):
                    raise SegmentedError('Final playlist does not cover the reported source timeline.')
        except TransferError as e:
            if paired:raise  # Refresh signed metadata instead of banking a lower tier after a transient error.
            transient=e;continue
        except (SegmentedError, UnicodeError, KeyError) as e:
            if paired and isinstance(e,SegmentedError):indexed_error=e
            continue
        # A known better candidate that is temporarily unavailable must not trigger an unnoticed downgrade.
        if transient is not None:raise transient
        track=audio if paired else f
        rate=(fragments.video.length+fragments.audio.length)/details['duration'] if paired else number(f,'tbr')*125
        tier = {'format_id':str(f['format_id'])[:64],'width':number(f,'width'),'height':number(f,'height'),
                'fps':number(f,'fps'),'vcodec':f['vcodec'],'acodec':track['acodec'],'audio_language':track['language'],
                'dynamic_range':str(f.get('dynamic_range') or 'unknown'),
                'estimated_bps':max(500_000,rate*1.3),'higher_not_bounded':rank>0}
        if paired:tier.update(transport='indexed_mp4',audio_format_id=str(audio['format_id'])[:64])
        return details,tier,fragments
    if transient is not None:raise transient
    if hdr_blocked:raise SegmentedError('No supported SDR HLS rendition and this FFmpeg cannot render HDR. No full download was started.')
    if indexed_error is not None:raise indexed_error
    if audio_blocked:raise SegmentedError('No supported finalized rendition with confirmed original audio. No dub or full download was started.')
    raise SegmentedError('No supported finalized, muxed MPEG-TS HLS or indexed MP4 pair. Progressive, protected or unindexed streams cannot be safely windowed; no full download was started.')
