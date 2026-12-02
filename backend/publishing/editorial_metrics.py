"""Exact-export editorial evidence; never use YouTube API data for derivation."""
import math
import re
from statistics import correlation

FEATURES = ('opening_strength', 'duration_seconds', 'layout', 'caption_style', 'hook_present')
OUTCOMES = ('views', 'averageViewDuration')


def number(value, limit):
    return value if type(value) in (int, float) and 0 <= value <= limit else None


def as_dict(value):
    return value if isinstance(value, dict) else {}


def export_features(source):
    clip = next((c for c in source['pack']['clips'] if c['index'] == source['clip_index']
                 and c['filename'] == source['filename']), None)
    if not clip:
        return None
    media = as_dict(clip.get('media'))
    layers = as_dict(clip.get('render_layers'))
    subtitles = as_dict(layers.get('subtitles'))
    style = as_dict(subtitles.get('style')).get('animation')
    if style not in ('none', 'pop', 'word-highlight', 'karaoke'):
        style = 'native' if clip.get('caption_status') == 'burned' and 'subtitles' not in layers else None
    layout = clip.get('editorial_layout')
    return {'sha256': source['sha256'], 'filename': source['filename'],
            'opening_strength': number(clip.get('opening_strength'), 1),
            'duration_seconds': number(media.get('duration'), 180),
            'layout': layout if layout in ('scene_reframe', 'gameplay_full', 'gameplay_with_camera') else None,
            'caption_style': style, 'hook_present': bool(layers['hook']) if 'hook' in layers else None}


def linked_features(row, verified):
    data, approval, receipt = (row.get(k) or {} for k in ('editorial_features', 'approval', 'upload_receipt'))
    if (verified and re.fullmatch(r'[a-f0-9]{64}', str(data.get('sha256')))
            and row.get('source_fingerprint') and row['source_fingerprint'] == approval.get('source_fingerprint')
            and row.get('video_id') and receipt.get('video_id') == row['video_id']
            and receipt.get('channel_id') == row.get('channel_id')
            and data.get('sha256') == row.get('sha256') == approval.get('sha256')
            and data.get('filename') == row.get('filename') == approval.get('filename')
            and all(k in data for k in FEATURES)):
        return data
    return None


def synthetic_correlations(rows):
    """Offline fixture calculation only. Not called by the ledger or Analytics."""
    seen = set()
    trials = []
    for row in rows:
        key = row.get('fixture_id')
        if row.get('provenance') != 'synthetic' or not isinstance(key, str) or not re.fullmatch(r'fixture-[0-9]+', key):
            raise ValueError('Only synthetic benchmark observations are supported; never pass API data.')
        if key in seen:
            raise ValueError('One observation per synthetic export is required.')
        seen.add(key)
        trials.append(row)
    result = {}
    for feature in ('opening_strength', 'duration_seconds', 'hook_present'):
        for metric in OUTCOMES:
            pairs = []
            for row in trials:
                x = row.get(feature)
                x = int(x) if feature == 'hook_present' and type(x) is bool else number(x, 180 if feature == 'duration_seconds' else 1)
                y = number(row.get(metric), 1e15)
                if x is not None and y is not None:
                    pairs.append((x, y))
            r = None
            if len(pairs) >= 3:
                try:
                    r = correlation(*zip(*pairs))
                except ValueError:  # A constant series has no correlation.
                    pass
            result[f'{feature}:{metric}'] = {'n': len(pairs), 'r': r if r is not None and math.isfinite(r) else None}
    return result
