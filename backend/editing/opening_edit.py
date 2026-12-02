"""Validate and apply bounded introductory edits without touching the clean base."""
import os
import re
import subprocess
import unicodedata
from pathlib import Path


OPENING_RULES = '''
Edit the first five seconds on purpose. Start on a clear action, revealing line or
reaction; cut lead-in and dead air while preserving the meaning and word boundaries.
Keep the real payoff in the clip. Don't reorder events or invent a quote.
Optionally return opening inside each clip. Write opening.text only if a short,
specific hook adds a reason to stay; no generic POV, “wait for it”, or unsupported
claims. Use the source language. Give an exact contiguous supporting quote from
this clip in opening.quote, or cite an actual image timestamp in opening.frame_second.
If a tighter shot would direct attention to an already centered subject, you may
return opening.punch_start and opening.punch_end in clip-relative seconds (0–5),
with frame_second from inside that beat. Don't punch in over gameplay/HUD, multiple
speakers, or an existing camera change. Never add an edit just to fill the opening.
'''


def _words(text):
    return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold()))


def opening_plan(raw, clip, evidence, frame_seconds):
    if not isinstance(raw, dict):
        return None, None
    start, end = clip['start'], clip['end']
    t = raw.get('frame_second')
    still = next((s for s in frame_seconds if type(t) in (int, float) and start <= t < end
                  and start <= s < end and abs(s-t) <= .05), None)
    quote = raw.get('quote')
    words = _words(quote) if isinstance(quote, str) and len(quote) <= 220 else ''
    backed = bool(evidence['reliable'] and len(words.split()) >= 3
                  and f' {words} ' in f" {_words(evidence['text'])} ")
    text = raw.get('text')
    hook = effects = None
    if (isinstance(text, str) and 4 <= len(text) <= 72 and 2 <= len(text.split()) <= 10
            and not any(unicodedata.category(c).startswith('C') for c in text)
            and not re.search(r'https?://|www\.', text, re.I)
            and _words(text) not in {'wait for it','you won t believe this','watch till the end','keep watching'}
            and not _words(text).startswith('pov ')
            and (still is not None or backed)
            and not any(row['start'] < start+2.8 and row['end'] > start for row in clip.get('framing_plan', []))):
        hook = {'text':' '.join(text.split()), 'position':'top', 'size':'S',
                'entranceAnimation':'none', 'displayDurationSec':2.8}
    a, b = raw.get('punch_start'), raw.get('punch_end')
    if ('framing_plan' not in clip and still is not None and type(a) in (int,float) and type(b) in (int,float)
            and .35 <= a <= still-start < b <= min(5,end-start) and b-a >= .8):
        effects = {'segments':[dict(startSec=a,endSec=b,zoom=1.12,zoomCenterX=.5,zoomCenterY=.5,
                                    brightness=1,contrast=1,saturate=1)]}
    return hook, effects


def apply_opening(path, hook, effects, *, branded):
    """The edit is optional. On failure, keep the previously rendered export."""
    from backend.editing.hooks import add_hook_to_video
    from backend.editing.media_timing import inspect_timing

    path = Path(path)
    clean = path.with_stem(path.stem+'_clean')
    output = path.with_stem(path.stem+'_opening')
    try:
        add_hook_to_video(str(path),hook['text'] if hook else None,str(output),position='top',font_scale=.8,
                          display_duration=hook['displayDurationSec'] if hook else 0,
                          punch=effects['segments'][0] if effects else None)
        if not inspect_timing(output).get('ok'):
            return False
        if not branded:
            os.link(path,clean)
        os.replace(output,path)
        return True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    finally:
        output.unlink(missing_ok=True)
