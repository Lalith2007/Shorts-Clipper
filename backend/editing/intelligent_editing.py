"""Default editorial policy for newly generated Shorts, independent of publishing."""
import os
from pathlib import Path
import subprocess
import tempfile


def enabled():
    return os.getenv('OPENSHORTS_INTELLIGENT_EDITING') != '0'


def retention_threshold(requested=None, *, skip=False, segmented=False, heuristic=False):
    if skip or segmented:
        return None
    if requested is not None:
        return requested
    return .6 if enabled() and not heuristic else None


def caption_short(path, transcript, clip, branding):
    """Caption only reliable speech. Never replace a finished asset on an unverified burn."""
    from backend.editing.media_timing import inspect_timing
    from backend.editing.native_quality import probe_media
    from backend.editing.opening_rank import speech_words
    from backend.editing.retention_polish import caption_timeline
    from backend.editing.subtitles import burn_subtitles, generate_srt, native_safe_area

    path = Path(path)
    words = [{'word': text, 'start': a, 'end': b} for a, b, text in speech_words(transcript)
             if clip['start'] <= a < b <= clip['end']]
    timed, start, end = caption_timeline({'segments': [{'words': words}]}, clip)
    captions = [{'text': row['word'], 'startMs': round((row['start'] - start)*1000),
                 'endMs': round((row['end'] - start)*1000)} for segment in timed['segments'] for row in segment['words']]
    if not captions:
        return 'no_timed_speech'
    area = native_safe_area(default=True)
    clean = path.with_stem(path.stem + '_clean')
    # Use the same recoverable worker filename as the legacy segmented burn.
    output = path.with_stem(path.stem + '_captioned')
    if output.exists() or output.is_symlink():
        return 'unavailable'
    linked = False
    try:
        with tempfile.TemporaryDirectory(prefix='caption-', dir=path.parent) as staging:
            srt = str(Path(staging) / 'captions.srt')
            if not generate_srt(timed, start, end, srt, max_words=area['words'] if area else None):
                return 'no_timed_speech'
            if not burn_subtitles(str(path), srt, str(output), safe_area=area, timeout=180) or not inspect_timing(output)['ok']:
                return 'unavailable'
        before, after = probe_media(path), probe_media(output)
        if (any(before[k] != after[k] for k in ('width', 'height', 'fps_fraction'))
                or abs(before['duration'] - after['duration']) > .08):
            return 'unavailable'
        if not branding.get('enabled') and not clip.get('clean_filename'):
            os.link(path, clean)
            linked = True
        os.replace(output, path)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        if linked:
            clean.unlink(missing_ok=True)
        return 'unavailable'
    finally:
        output.unlink(missing_ok=True)

    if linked:
        clip['clean_filename'] = clean.name
    layers = clip.setdefault('render_layers', {'hook': None, 'effects': None, 'branding': branding})
    layers['subtitles'] = {'captions': captions, 'position': 'bottom',
        **({'safeArea': area} if area else {}),
        'style': {'fontFamily': 'Verdana', 'fontSize': 52.8, 'fontColor': '#FFFFFF', 'highlightColor': '#FFDD00',
                  'borderColor': '#000000', 'borderWidth': 2, 'bgColor': '#000000', 'bgOpacity': 0,
                  'animation': 'none', 'wordSpacing': 0}}
    return 'burned'
