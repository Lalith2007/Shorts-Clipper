"""Two-person framing from visible face geometry, not inferred speaker identity."""

import numpy as np

from backend.editing.gameplay_framing import fit_panel


def separated_faces(faces, width, height):
    """Return the permitted divider interval, or None if two safe lanes aren't visible."""
    if len(faces) != 2:
        return None
    left, right = sorted((face['box'] for face in faces), key=lambda box: box[0])
    for x, y, w, h in (left, right):
        if not (0 <= x <= width - w and 0 <= y <= height - h
                and w >= width * .035 and h >= height * .08):
            return None
    padding = max(2, round(width * .02))
    lo, hi = left[0] + left[2] + padding, right[0] - padding
    return (lo, hi) if lo <= hi else None


def scene_divider(samples, width, height):
    if len(samples) != 3:
        return None
    gaps = [separated_faces(faces, width, height) for faces in samples]
    if any(gap is None for gap in gaps):
        return None
    low = max(round(width * .32), *(gap[0] for gap in gaps))
    high = min(round(width * .68), *(gap[1] for gap in gaps))
    return (low + high) // 2 if low <= high else None


def compose_pair(frame, width, height, divider):
    canvas = np.full((height, width, 3), 18, dtype=np.uint8)
    fit_panel(canvas, frame[:, :divider], 0, height // 2 - 1)
    fit_panel(canvas, frame[:, divider:], height // 2 + 1, height)
    return canvas
