"""Advisory local delivery checks. Never alter an export or decide publish eligibility."""
import math
import os
import re
import subprocess
from pathlib import Path

from backend.editing.native_quality import probe_media


class Unavailable(ValueError):
    pass


def duration_limit():
    try:
        limit = float(os.getenv('OPENSHORTS_QA_MAX_SECONDS', '180'))
        if 1 <= limit <= 180:
            return limit
    except ValueError:
        pass
    return 180


def _loudness(path, duration):
    result = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'info', '-threads', '1',
        '-i', str(path), '-vn', '-map', '0:a:0', '-t', str(duration), '-af', 'ebur128=framelog=verbose',
        '-f', 'null', '-'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=35, check=True)
    match = re.findall(rb'(?m)^\s+I:\s+(-?\d+(?:\.\d+)?) LUFS\s*$', result.stderr)
    if not match:
        raise Unavailable('Integrated loudness unavailable.')
    return float(match[-1])


def _black_opening(path):
    result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-t', '0.5',
        '-i', str(path), '-an', '-map', '0:v:0', '-filter_threads', '1', '-vf', 'fps=12,scale=64:64,format=gray',
        '-frames:v', '4', '-c:v', 'rawvideo', '-threads', '1', '-f', 'rawvideo', '-'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True)
    frame = 64 * 64
    if not result.stdout or len(result.stdout) % frame or len(result.stdout) > 4 * frame:
        raise Unavailable('Opening image samples unavailable.')
    return all(sum(pixel <= 16 for pixel in result.stdout[i:i + frame]) >= frame * .98
               for i in range(0, len(result.stdout), frame))


def check_export(path, media=None):
    limit = duration_limit()
    lufs = None
    reasons = []
    errors = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration)
    try:
        media = media or probe_media(path)
        duration = media['duration']
        if (media['width'], media['height']) != (1080, 1920):
            reasons.append('Delivery target is 1080×1920; native geometry retained.')
        if not math.isfinite(duration) or not 0 < duration <= limit:
            reasons.append(f'Finished duration is outside the (0, {limit:g}] second limit.')
        if not media.get('audio'):
            reasons.append('No audio stream found.')
        elif 0 < duration <= 180:
            try:
                lufs = _loudness(path, duration)
                if not -24 <= lufs <= -10:
                    reasons.append('Integrated loudness is outside −24 to −10 LUFS.')
            except errors:
                reasons.append('Integrated loudness unavailable.')
        else:
            reasons.append('Loudness not measured outside the bounded 180-second scan.')
        try:
            if _black_opening(path):
                reasons.append('Opening samples are almost entirely black.')
        except errors:
            reasons.append('Opening image samples unavailable.')
    except errors:
        reasons.append('Finished export could not be probed.')
    return {'status': 'FAIL' if reasons else 'PASS', 'filename': Path(path).name,
            'duration_limit': limit, 'loudness_lufs': lufs, 'reasons': reasons}
