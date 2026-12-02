"""Opt-in, text-only opening evidence. Not a retention prediction."""
import math
import os
import re

FILLER = {'um', 'uh', 'erm', 'hmm', 'uhh', 'umm'}
QUESTION = {'who', 'what', 'when', 'where', 'why', 'how', 'can', 'did', 'would', 'is'}
CLAIM = {'found', 'proved', 'won', 'lost', 'broke', 'failed', 'saved', 'changed', 'cost'}
CONTRAST = {'but', 'instead', 'except', 'until', 'although', 'yet', 'versus'}
EMOTION = {'scared', 'angry', 'surprised', 'shocked', 'love', 'hate', 'wow', 'terrified'}


def weight(name, default=0):
    try:
        value = float(os.getenv(name, default))
        return value if math.isfinite(value) and 0 < value <= 1 else 0
    except ValueError:
        return 0


def speech_evidence(transcript):
    rows, uncertain = [], []
    for segment in transcript.get('segments', []):
        if not isinstance(segment, dict):
            uncertain.append((0, math.inf))
            continue
        speech = segment.get('no_speech_prob', 0)
        confidence = segment.get('avg_logprob', 0)
        reliable = (type(speech) in (int,float) and 0 <= speech <= .5
                    and type(confidence) in (int,float) and math.isfinite(confidence) and confidence >= -1)
        segment_words = segment.get('words', [])
        if not isinstance(segment_words, list) or (not segment_words and segment.get('text')):
            a, b = segment.get('start'), segment.get('end')
            uncertain.append((a,b) if all(type(n) in (int,float) and math.isfinite(n) for n in (a,b))
                             and 0 <= a < b else (0, math.inf))
            continue
        for row in segment_words:
            a, b = (row.get(k) if isinstance(row, dict) else None for k in ('start','end'))
            if not all(type(n) in (int,float) and math.isfinite(n) for n in (a,b)) or not 0 <= a < b:
                uncertain.append((0, math.inf))
                continue
            p, text = row.get('probability'), row.get('word')
            if reliable and type(p) in (int,float) and .65 <= p <= 1 and isinstance(text, str) and text.strip():
                rows.append((a, b, text.strip()))
            else:
                uncertain.append((a, b))
    return sorted(rows), uncertain


def speech_words(transcript):
    return speech_evidence(transcript)[0]


def _snap(edge, words, uncertain, *, opening, allow_gap):
    crossing = [(a,b) for a,b,_ in words if a < edge < b]
    if len(crossing) == 1:
        a,b = crossing[0]
        if sum(x < b and a < y for x,y,_ in words) != 1:
            return edge
        candidate = a if opening else b
    elif crossing or not allow_gap:
        return edge
    else:
        prior = max((b for _,b,_ in words if b <= edge), default=None)
        following = min((a for a,_,_ in words if a >= edge), default=None)
        if prior is None or following is None or following-prior < .4:
            return edge
        candidate = max(edge, following-.08) if opening else min(edge, prior+.08)
    low, high = sorted((edge, candidate))
    if high-low > .4 or any(a <= high and low <= b for a,b in uncertain):
        return edge
    return candidate


def score(text):
    words = re.findall(r'[^\W_]+', text.casefold())
    if not words:
        return None
    terms = set(words)
    points = (2 * ('?' in text or words[0] in QUESTION) + 2 * bool(terms & CLAIM)
              + bool(re.search(r'\d', text)) + bool(terms & CONTRAST)
              + bool(terms & EMOTION) - min(3, sum(w in FILLER for w in words)))
    return round(max(0, min(1, (points + 3) / 10)), 3)


def rank_openings(clips, transcript, duration, strength):
    if not strength or not clips:
        return clips
    words, uncertain = speech_evidence(transcript)
    occupied = {(c['start'], c['end']) for c in clips}
    ranked = []
    for index, clip in enumerate(clips):
        start, end = clip['start'], clip['end']
        # Only snap local word boundaries. Never remove silent action from a gameplay candidate
        # or shorten its payoff at the end based on speech alone.
        a = _snap(start, words, uncertain, opening=True, allow_gap=clip.get('gameplay') is not True)
        b = _snap(end, words, uncertain, opening=False, allow_gap=False)
        if (end - start <= 60 and 0 <= a < b <= duration and 15 <= b-a <= 60
                and (a, b) not in occupied
                and not any(x < a < y or x < b < y for x, y, _ in words)):
            start, end = a, b
            occupied.add((a, b))
        value = score(' '.join(t for a, b, t in words if start <= a < b <= min(end, start+3)))
        item = {**clip, 'start': start, 'end': end}
        if value is not None:
            item['opening_strength'] = value
        base = 1 - index / max(len(clips)-1, 1)
        ranked.append(((1-strength)*base + strength*(value if value is not None else .3), item))
    return [item for _, item in sorted(ranked, key=lambda x: -x[0])]
