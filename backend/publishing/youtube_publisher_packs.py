"""Read existing exports without changing packs, text, revisions or MP4 bytes."""
from __future__ import annotations
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from backend.publishing.publishing_pack import MEDIA_NAME, probe_finished_video

FIELDS = {'TITLE': 'title', 'DESCRIPTION': 'description', 'HASHTAGS': 'hashtags',
          'STUDIO TAGS': 'tags', 'PUBLISHING RECOMMENDATION': 'publishing_recommendation'}
SECTION = re.compile(r'^=== CLIP ([1-9][0-9]*): ([^\r\n]+) ===$', re.M)
MAX_MEDIA = 1_000_000_000


def safe_read(path, limit):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('Pack files and folders must not use symlinks.')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError('Pack file is not regular or exceeds its size bound.')
        raw = stream.read(limit + 1)
        if len(raw) > limit or signature(before) != signature(os.fstat(stream.fileno())):
            raise ValueError('Pack changed while reading. Reload it.')
        return raw


def signature(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def fingerprint(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('Export must not use symlinks.')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= MAX_MEDIA:
            raise ValueError('Export must be a regular MP4 no larger than 1 GB.')
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1_048_576), b''): digest.update(block)
        if signature(before) != signature(os.fstat(stream.fileno())):
            raise ValueError('Export changed while hashing. Reload it.')
        return digest.hexdigest(), before.st_size


def parse_details(raw):
    text = raw.decode('utf-8'); sections = list(SECTION.finditer(text)); rows = {}; names = set()
    if not text.startswith('YOUTUBE UPLOAD DETAILS\n') or not 1 <= len(sections) <= 200:
        raise ValueError('Unsupported upload-details text schema. Use explicit CLIP/filename sections.')
    for n, match in enumerate(sections):
        index, name = int(match[1]) - 1, match[2]
        if index in rows or name in names or not MEDIA_NAME.fullmatch(name):
            raise ValueError('Duplicate or invalid clip index/filename in upload details.')
        body = text[match.end():sections[n+1].start() if n+1 < len(sections) else len(text)]
        labels = list(re.finditer(r'^(TITLE|DESCRIPTION|HASHTAGS|STUDIO TAGS|PUBLISHING RECOMMENDATION|REVIEW NOTES|ACCEPTED HASHTAG RESEARCH|PACK WARNINGS):\s*$', body, re.M))
        values = {}
        for i, label in enumerate(labels):
            if label[1] not in FIELDS: continue
            key = FIELDS[label[1]]
            if key in values: raise ValueError('Ambiguous repeated metadata label in upload details.')
            values[key] = body[label.end():labels[i+1].start() if i+1 < len(labels) else len(body)].strip()
        if set(values) != set(FIELDS.values()): raise ValueError('Missing metadata fields in upload details.')
        rows[index] = {'filename': name, 'details': values}; names.add(name)
    return rows


def catalog(store):
    identities = {p.name.rsplit('--', 1)[-1] for p in store.root.glob('*--*') if p.is_dir()}
    locations = store.root / '.locations'
    if locations.is_symlink(): raise ValueError('Unsafe pack index.')
    identities.update(p.stem for p in locations.glob('*.json'))
    if len(identities) > 500: raise ValueError('Catalog exceeds 500 packs; narrow the catalog before publishing.')
    result = []
    for job in sorted(identities):
        try:
            folder = store._folder(job)
            text = parse_details(safe_read(folder / 'YOUTUBE_UPLOAD_DETAILS.txt', 2_000_000))
            for index, row in text.items(): result.append({'job_id': job, 'clip_index': index, 'filename': row['filename'], 'title': row['details']['title']})
        except (OSError, ValueError, KeyError, TypeError):
            result.append({'job_id': job, 'error': 'Pack is missing, unsafe or ambiguous; repair it before discovery.'})
    return result


def read_clip(store, job_id, index, *, probe=probe_finished_video):
    if type(index) is not int or not 0 <= index < 200: raise ValueError('Invalid clip index.')
    with store.lock:
        folder = store._folder(job_id)
        raw_text = safe_read(folder / 'YOUTUBE_UPLOAD_DETAILS.txt', 2_000_000)
        text = parse_details(raw_text)
        raw_pack = b''; revision = None; source = {'title': 'Local export', 'url': ''}
        if (folder / 'pack.json').exists() or (folder / 'pack.json').is_symlink():
            raw_pack = safe_read(folder / 'pack.json', 5_000_000); pack = json.loads(raw_pack)
            if pack['job_id'] != job_id or not isinstance(pack['clips'], list) or not 1 <= len(pack['clips']) <= 200:
                raise ValueError('Invalid pack identity or clip count.')
            clips = {}; names = set()
            for clip in pack['clips']:
                i, name = clip['index'], clip['filename']
                if type(i) is not int or i < 0 or i in clips or name in names or not MEDIA_NAME.fullmatch(name):
                    raise ValueError('Duplicate or invalid manifest clip identity.')
                if i not in text or name != text[i]['filename']: raise ValueError('Manifest and text filenames/indices disagree.')
                clips[i] = clip; names.add(name)
            if set(clips) != set(text): raise ValueError('Manifest and text clip lists disagree.')
            clip = clips[index]; revision = pack['revision']; source = pack['source']
            manifest = {key: clip['details'].get(key, '').strip() for key in FIELDS.values()}
        else:
            manifest = text[index]['details']; pack = {'job_id': job_id, 'revision': None, 'source': source, 'clips': []}
        filename = text[index]['filename']; path = folder / filename
        digest, size = fingerprint(path)
        if not probe(path): raise ValueError('Finished MP4 validation failed. Regeneration is not automatic.')
        source_hash = hashlib.sha256(raw_pack + b'\x00' + raw_text + b'\x00' + digest.encode()).hexdigest()
        return {'job_id': job_id, 'clip_index': index, 'filename': filename, 'revision': revision,
                'sha256': digest, 'size': size, 'source_fingerprint': source_hash, 'manifest': manifest,
                'text': text[index]['details'], 'conflict': manifest != text[index]['details'],
                'path': str(path), 'pack': pack}
