"""Validated layout beats on the source or segment's timebase."""
import math

import cv2
import numpy as np


def validated_cues(rows, start, end, frame_seconds):
    if not isinstance(rows, list) or len(rows) > 12:
        return []
    valid = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        a, b, witness = (row.get(k) for k in ('start', 'end', 'frame_second'))
        box, mode = row.get('camera'), row.get('mode')
        if mode not in ('face', 'split') or not isinstance(box, list) or len(box) != 4:
            continue
        if any(type(v) not in (int, float) or (type(v) is float and not math.isfinite(v)) for v in (a, b, witness, *box)):
            continue
        x, y, w, h = box
        if not (start <= a <= witness < b <= end and b-a >= 3
                and any(a <= t < b and abs(t-witness) <= .05 for t in frame_seconds)):
            continue
        if not (0 <= x <= 1-w and 0 <= y <= 1-h and .04 <= w <= .5 and .04 <= h <= .55):
            continue
        valid.append(dict(start=a, end=b, frame_second=witness, camera=box, mode=mode))
    cues = []
    for row in sorted(valid, key=lambda row: row['start']):
        if not cues or row['start'] >= cues[-1]['end']:
            cues.append(row)
    return cues


def fit_panel(canvas, image, top, bottom):
    height, width = image.shape[:2]
    scale = min(canvas.shape[1]/width, (bottom-top)/height)
    w, h = max(1, round(width*scale)), max(1, round(height*scale))
    x, y = (canvas.shape[1]-w)//2, top+(bottom-top-h)//2
    canvas[y:y+h, x:x+w] = cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)


def compose(frame, width, height, cues, second):
    cue = next((row for row in cues if row['start'] <= second < row['end']), None)
    # Quiet padding keeps the edges legible without repeating action in a blurred background.
    canvas = np.full((height, width, 3), 18, dtype=np.uint8)
    if cue:
        source_h, source_w = frame.shape[:2]
        x, y, w, h = cue['camera']
        camera = frame[round(y*source_h):round((y+h)*source_h), round(x*source_w):round((x+w)*source_w)]
        if camera.size:
            if cue['mode'] == 'face':
                fit_panel(canvas, camera, 0, height)
            else:
                fit_panel(canvas, camera, height//20, height//2 - height//25)
                fit_panel(canvas, frame, height//2, height*9//10)
            return canvas
    fit_panel(canvas, frame, 0, height)
    return canvas
