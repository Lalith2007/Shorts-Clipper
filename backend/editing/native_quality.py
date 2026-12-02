"""Source-aware geometry and original-stream selection; never enhances media."""
import json
import math
import re
import subprocess
from functools import lru_cache
from fractions import Fraction


def native_vertical_dimensions(width, height):
    if width < 2 or height < 2:
        raise ValueError('Valid source dimensions required')
    h = int(min(height, width * 16 / 9)) // 2 * 2
    w = int(min(width, h * 9 / 16)) // 2 * 2
    return max(2, w), max(2, h)


def ranked_video_formats(formats):
    def number(row, key):
        value = row.get(key) or 0
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else 0
    def score(row):
        codec = (row.get('vcodec') or '').lower()
        # Resolution and cadence precede codec convenience. Prefer SDR on ties
        # because the current OpenCV editor is an 8-bit SDR path, not an HDR grader.
        return (number(row, 'width') * number(row, 'height'), number(row, 'fps'),
                int((row.get('dynamic_range') or 'SDR') == 'SDR'), number(row, 'tbr'),
                2 if 'avc' in codec else 1 if 'vp9' in codec or 'vp09' in codec else 0)
    return sorted((f for f in formats if f.get('format_id') and f.get('vcodec') not in (None, 'none')
                   and number(f, 'width') > 0 and number(f, 'height') > 0), key=score, reverse=True)


def original_audio_formats(formats):
    """YouTube extractor uses 10 for Original; Default (5) may be a dub."""
    original = [f for f in formats if not f.get('has_drm') and f.get('acodec') not in (None, 'none')
                and f.get('language_preference') == 10 and isinstance(f.get('language'), str)
                and re.fullmatch(r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*', f['language'])
                and not f['language'].lower().endswith('-desc')]
    return original if len({f['language'].casefold() for f in original}) == 1 else []


def best_audio_format(formats):
    audio = [f for f in formats if f.get('acodec') not in (None, 'none') and f.get('vcodec') == 'none' and f.get('format_id')]
    return max(audio, key=lambda f: (f.get('abr') or f.get('tbr') or 0, f.get('asr') or 0,
                                    f.get('audio_channels') or 0), default=None)


def probe_media(path, *, pass_fds=()):
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                            capture_output=True, check=True, timeout=30, pass_fds=tuple(pass_fds))
    data = json.loads(result.stdout)
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    audio = next((s for s in data['streams'] if s['codec_type'] == 'audio'), None)
    try:
        rate = Fraction(video.get('avg_frame_rate') or video.get('r_frame_rate') or '0/1')
    except (ValueError, ZeroDivisionError):
        rate = Fraction(video.get('r_frame_rate') or '0/1')
    if rate <= 0:
        rate = Fraction(video.get('r_frame_rate') or '0/1')
    if rate <= 0:
        raise ValueError('Source frame rate unavailable')
    return {'width': video['width'], 'height': video['height'], 'fps': float(rate), 'fps_fraction': str(rate),
            'codec': video.get('codec_name'), 'pix_fmt': video.get('pix_fmt'),
            'bitrate': video.get('bit_rate'), 'color_transfer': video.get('color_transfer'),
            'audio': ({k: audio.get(k) for k in ('codec_name', 'sample_rate', 'channels', 'bit_rate')} if audio else None),
            'duration': float(data.get('format', {}).get('duration') or 0)}


HDR_TO_SDR = 'zscale=t=linear:npl=100,format=gbrpf32le,tonemap=tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=bgr24'


@lru_cache(maxsize=1)
def supports_hdr_tonemap():
    try:
        filters = subprocess.run(['ffmpeg', '-hide_banner', '-filters'], check=True,
                                 capture_output=True, text=True, timeout=10).stdout
        names = {line.split()[1] for line in filters.splitlines() if len(line.split()) >= 3}
        return {'zscale', 'tonemap'}.issubset(names)
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_hdr_support(metadata):
    if metadata.get('color_transfer') in ('smpte2084', 'arib-std-b67') and not supports_hdr_tonemap():
        raise ValueError('HDR rendering unavailable: installed FFmpeg lacks zscale/tonemap. Use an SDR source. Original source retained; no incorrect-color HDR conversion or automatic enhancement was attempted.')


class HDRFrames:
    """Stream source PTS onto the encoder's CFR clock; tone-map only declared HDR.

    Kept name for compatibility. SDR also uses this reader: OpenCV's frame-index
    iteration advances slow VFR sections and delays fast ones. No lossy intermediate.
    """
    def __init__(self, path, metadata, *, clip_range=None):
        import cv2
        ensure_hdr_support(metadata)
        self.info = metadata
        self.frame_bytes = metadata['width'] * metadata['height'] * 3
        color = HDR_TO_SDR if metadata.get('color_transfer') in ('smpte2084', 'arib-std-b67') else 'format=bgr24'
        filters = f"{color},fps=fps={metadata['fps_fraction']}:start_time=0:round=near"
        self.frame_count = round((clip_range[1]-clip_range[0] if clip_range else metadata['duration']) * metadata['fps'])
        seek = ['-ss', str(clip_range[0])] if clip_range else []
        limit = ['-frames:v', str(self.frame_count)] if clip_range else []
        self.process = subprocess.Popen(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '2', *seek, '-i', str(path), '-vf', filters,
                                         *limit, '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-'],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.opened = True
        self.failed = False
        self.frame_count_property = cv2.CAP_PROP_FRAME_COUNT

    def isOpened(self):
        return self.opened

    def get(self, prop):
        return self.frame_count if prop == self.frame_count_property else 0

    def read(self):
        import numpy as np
        data = self.process.stdout.read(self.frame_bytes)
        if not data:
            self.opened = False
            try:
                self.failed = self.process.wait(timeout=30) != 0
            except subprocess.TimeoutExpired:
                self.failed = True
            return False, None
        if len(data) != self.frame_bytes:
            self.failed = True
            self.opened = False
            return False, None
        return True, np.frombuffer(data, dtype=np.uint8).reshape(self.info['height'], self.info['width'], 3)

    def release(self):
        self.opened = False
        self.process.stdout.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def remux_original_audio(rendered, original, destination, *, pipe_runner=None):
    """Visual-only browser edits must not replace source sound with the browser mix."""
    info = probe_media(original)
    media = probe_media(rendered)
    if (media['width'], media['height']) != (info['width'], info['height']) or abs(media['fps'] - info['fps']) > .02:
        raise ValueError('Visual-only edits must preserve source dimensions and FPS')
    if abs(media['duration'] - info['duration']) > max(0.15, 2 / info['fps']):
        raise ValueError('Rendered duration differs from original audio; refusing an unsynchronized export')
    command = ['ffmpeg', '-v', 'error', '-y', '-i', str(rendered), '-i', str(original), '-map', '0:v:0']
    if info['audio']:
        command += ['-map', '1:a:0', *output_audio_args(info)]
    if pipe_runner is not None:
        # Live-owned archival supplies a byte-checked pipe sink instead of an unbounded encoder file.
        pipe_runner([*command, '-c:v', 'copy', '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'])
    else:
        command += ['-c:v', 'copy', '-movflags', '+faststart', str(destination)]
        subprocess.run(command, check=True, capture_output=True, timeout=180)


def output_audio_args(metadata):
    audio = metadata.get('audio')
    if not audio or audio.get('codec_name') in ('aac', 'mp3', 'opus', 'alac'):
        return ['-c:a', 'copy']
    return ['-c:a', 'aac', '-b:a', '320k']  # Compatibility fallback; keep source channels/sample rate.
