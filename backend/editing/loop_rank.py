"""Rank possible spoken loop joins. Never shorten or repeat the finished edit."""
import re

from backend.editing.opening_rank import FILLER, speech_words

COMMON = FILLER | {'there', 'their', 'which', 'would', 'could', 'should', 'about',
                   'these', 'those', 'going', 'because', 'right', 'think', 'really', 'where'}


def _terms(words):
    return {term for term in re.findall(r'[^\W_]+', ' '.join(words).casefold())
            if len(term) >= 4 and term not in COMMON}


def rank_loops(clips, transcript, strength):
    if not strength or not clips:
        return clips
    words = speech_words(transcript)
    ranked = []
    found = False
    for index, clip in enumerate(clips):
        start, end = clip['start'], clip['end']
        head = [(a, t) for a, b, t in words if start <= a < b <= start + 2.5]
        tail = [(b, t) for a, b, t in words if end - 2.5 <= a < b <= end]
        bonus = 0
        if end - start >= 5 and head and tail and head[0][0] - start <= .8 and end - tail[-1][0] <= .65:
            first, last = _terms(t for _, t in head), _terms(t for _, t in tail)
            if len(first & last) >= 2 and not any(a < start < b or a < end < b for a,b,_ in words):
                bonus = round(len(first & last) / len(first | last), 3)
        if bonus:
            found = True
            clip = {**clip, 'loop_strength': bonus}
        base = 1 - index / max(len(clips) - 1, 1)
        ranked.append(((1 - strength) * base + strength * bonus, clip))
    return [clip for _, clip in sorted(ranked, key=lambda pair: -pair[0])] if found else clips
