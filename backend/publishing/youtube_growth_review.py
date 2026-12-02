"""Deterministic evidence checks, explicit Studio imports and observational experiments. No AI calls."""
import csv
import io
import math
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')
SUPPLEMENT_METRICS = {'stayed_to_watch', 'average_view_percentage'}


def number(value, maximum=1e15):
    if isinstance(value, bool): raise ValueError('Expected a finite nonnegative number.')
    try: value = float(value)
    except (TypeError, ValueError): raise ValueError('Expected a finite nonnegative number.') from None
    if not math.isfinite(value) or not 0 <= value <= maximum: raise ValueError('Expected a finite nonnegative number within the metric limit.')
    return value


def review_clip(clip, metadata):
    start, end = number(clip['start']), number(clip['end'])
    if not start < end <= start + 21600: raise ValueError('Invalid saved clip boundaries.')
    duration = end - start; words = []; skipped = 0
    transcript = metadata.get('transcript') or {}
    if not isinstance(transcript, dict): transcript = {}
    segments = transcript.get('segments', [])
    if not isinstance(segments, list): segments = []
    for segment in segments[:5000]:
        if not isinstance(segment, dict): skipped += 1; continue
        try:
            speech = number(segment.get('no_speech_prob', 0), 1)
            logprob = float(segment.get('avg_logprob', 0))
            if speech > .6 or not math.isfinite(logprob) or logprob < -1: raise ValueError()
        except (ValueError, TypeError): skipped += 1; continue
        cached_words = segment.get('words', [])
        if not isinstance(cached_words, list): skipped += 1; continue
        for word in cached_words[:2000]:
            try:
                if not isinstance(word, dict): raise ValueError()
                a, b = number(word['start']), number(word['end'])
                if b <= start or a >= end: continue  # A source transcript legitimately covers other clips.
                confidence = number(word.get('probability', 1), 1)
                if not isinstance(word.get('word'), str): raise ValueError()
                text = word['word'].strip()
                if confidence < .5 or not start <= a < b <= end or not text or len(text) > 100: raise ValueError()
                if words and a < words[-1]['end'] - .05: raise ValueError()
                words.append({'text': text, 'start': round(a-start, 3), 'end': round(b-start, 3)})
                if len(words) >= 1000: break
            except (KeyError, TypeError, ValueError): skipped += 1
        if len(words) >= 1000: break
    def evidence(subset):
        return {'quote': ' '.join(w['text'] for w in subset)[:500],
                'range': [subset[0]['start'], subset[-1]['end']] if subset else None}
    opening = evidence([w for w in words if w['start'] <= 3][:30])
    opening.update(status='evidence_available' if opening['quote'] and not skipped else 'needs_human_review',
                   prompt='Does this opening make a clear promise or show the central moment? Timing/words alone cannot judge appeal.')
    payoff = evidence([w for w in words if w['end'] >= duration - 5][-30:])
    payoff.update(status='needs_human_review', prompt='Play the ending: does it deliver the opening promise without cutting off the reaction?')
    gaps = []
    for left, right in zip(words, words[1:]):
        if right['start'] - left['end'] >= 1.5: gaps.append([left['end'], right['start']])
    warnings = []
    layers = clip.get('render_layers') or {}
    config = layers.get('subtitles') if isinstance(layers, dict) else None
    if not isinstance(config, dict): config = (clip.get('automatic_captions') or {}).get('config')
    if not isinstance(config, dict): config = {}
    captions = config.get('captions', config.get('entries', [])); previous = 0
    if not isinstance(captions, list): captions = []; warnings.append('Saved caption configuration cannot be inspected.')
    for item in captions[:1000]:
        try:
            a = number(item.get('startMs', item.get('fromMs'))); b = number(item.get('endMs', item.get('toMs')))
            text = str(item.get('text', ''))
            if not previous <= a < b <= duration * 1000 + 100: warnings.append('Caption timing overlaps, is reversed or extends beyond the clip.')
            previous = b
            if len(text) > 80 or (b > a and len(text) / ((b-a)/1000) > 25): warnings.append('Dense caption: check reading time and wrapping in the preview.')
        except (TypeError, ValueError): warnings.append('Caption timing is missing or nonfinite.')
    style = config.get('style') or {}
    if not isinstance(style, dict): style = {}; warnings.append('Saved caption style cannot be inspected.')
    if style.get('animation') == 'pop': warnings.append('Pop animation may overlap nearby words. Inspect the existing preview at your chosen Word Spacing.')
    if style.get('fontColor') and style.get('fontColor') == style.get('bgColor') and style.get('bgOpacity', 0) >= .8:
        warnings.append('Caption foreground and background match; check contrast.')
    if style.get('fontColor') and not style.get('borderWidth') and not style.get('bgOpacity'):
        warnings.append('No outline or background: contrast varies with the actual video frame.')
    copy = str((clip.get('details') or {}).get('description', ''))
    internal = bool(re.search(r'\b(manual|synthetic|storage|export test|not.?AI|fixture|test excerpt)\b', copy, re.I))
    trim = None
    if words and not skipped and (words[0]['start'] > .5 or duration - words[-1]['end'] > 1):
        trim = {'start': round(max(0, words[0]['start']-.3), 3), 'end': round(min(duration, words[-1]['end']+.4), 3),
                'basis': 'Speech-only candidate, clip-relative seconds. Watch first: silence may contain essential action. Not applied.'}
    return {'opening': opening, 'context': {'status':'needs_human_review', 'prompt':'Can a new viewer identify who/what matters without the source video? Do not invent a caption to fill missing facts.'},
            'pacing': {'speech_gaps':gaps[:30], 'prompt':'Review these speech gaps for intentional action, music or dead time; do not automatically remove silence.'},
            'payoff':payoff, 'captions': {'status':'inspect_preview' if captions else 'unavailable', 'warnings':list(dict.fromkeys(warnings)),
            'note':'Timing/density/style checks only. Exact overflow, safe area and frame-by-frame contrast still need visual preview.'},
            'metadata': {'internal_copy_detected':internal, 'note':'Keep diagnostics in review notes. Use the existing Saved-evidence metadata preview below; approve accurate viewer-facing copy and relevant hashtags. Popularity is not verified.'},
            'proposed_trim':trim, 'limitations':['No entertainment/view score. No new model, transcription or frame analysis was run.',
                'Quotes are cached transcript evidence, not verified identities or visual scene facts. Review pronunciation and the actual saved video.'],
            'words_reviewed':len(words), 'unreliable_entries_skipped':skipped}


def parse_supplement_csv(text, columns, metric):
    if not isinstance(text, str) or len(text.encode('utf-8')) > 2_000_000: raise ValueError('Studio CSV must be at most 2 MB.')
    if metric not in SUPPLEMENT_METRICS or set(columns) != {'video_id','date','value'}:
        raise ValueError('Choose an allowed metric and explicitly map video_id, date and value columns.')
    if any(not isinstance(v, str) or not 1 <= len(v) <= 100 for v in columns.values()) or len(set(columns.values())) != 3:
        raise ValueError('Map three different named CSV columns.')
    if '\x00' in text: raise ValueError('NUL bytes are not supported in CSV.')
    reader = csv.DictReader(io.StringIO(text)); names = reader.fieldnames or []
    if len(names) != len(set(names)) or len(names) > 100 or not set(columns.values()) <= set(names):
        raise ValueError('CSV columns do not match your mapping. Use plain UTF-8 CSV with YYYY-MM-DD dates and numeric percentages.')
    rows = []; seen = set()
    try:
        for row in reader:
            if len(rows) >= 2000: raise ValueError('CSV may contain at most 2,000 data rows.')
            video = (row.get(columns['video_id']) or '').strip(); day = (row.get(columns['date']) or '').strip()
            if not VIDEO_ID.fullmatch(video) or date.fromisoformat(day).isoformat() != day: raise ValueError('CSV requires a video ID and an ISO date on every row.')
            key = (video, day)
            if key in seen: raise ValueError('Duplicate video/date rows require explicit aggregation outside OpenShorts.')
            seen.add(key)
            rows.append({'video_id':video, 'date':day, 'metric':metric, 'value':number(row.get(columns['value']), 100 if metric == 'stayed_to_watch' else 10000)})
    except csv.Error: raise ValueError('Unsupported or oversized CSV field. Use a plain Studio CSV export.') from None
    if not rows: raise ValueError('CSV contains no data rows.')
    return rows


def slots_and_zone(zone, slots):
    tz = ZoneInfo(zone)
    if len(slots) != 2 or len(set(slots)) != 2 or any(not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', s) for s in slots):
        raise ValueError('Choose two different HH:MM test slots and a valid IANA timezone.')
    minutes = [int(s[:2])*60+int(s[3:]) for s in slots]
    if min(abs(minutes[0]-minutes[1]),1440-abs(minutes[0]-minutes[1])) < 180:
        raise ValueError('Keep test slots at least three hours apart.')
    return tz, minutes


def compare_slots(links, zone, slots):
    from backend.publishing.youtube_data_policy import DERIVED_NOTICE
    slots_and_zone(zone, slots)
    return {'status':'disabled_by_policy','suggested_slot':None,'timezone':zone,'groups':[],
            'caveat':DERIVED_NOTICE,'requirements':'Explicit acceptance of the YouTube III.L amendment is not recorded.'}


def next_slot(zone, slot, now=None):
    tz = ZoneInfo(zone)
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',slot): raise ValueError('Use HH:MM.')
    now = now or datetime.now(timezone.utc); local = now.astimezone(tz)
    for days in range(3):
        day = local.date()+timedelta(days=days)
        value = datetime(day.year,day.month,day.day,int(slot[:2]),int(slot[3:]),tzinfo=tz)
        roundtrip = value.astimezone(timezone.utc).astimezone(tz)
        if roundtrip.replace(tzinfo=None) == value.replace(tzinfo=None) and value.astimezone(timezone.utc) > now.astimezone(timezone.utc)+timedelta(minutes=5):
            return value
    raise ValueError('No valid future local time found. Choose another test slot.')
