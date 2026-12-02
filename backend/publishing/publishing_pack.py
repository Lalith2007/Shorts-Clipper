"""Private, restart-safe publishing drafts. This module never publishes or schedules."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import nullcontext
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from backend.publishing.publishing_context import expanded_hashtags, source_context, transcript_evidence, mentions_subject, tokens

DETAIL_FIELDS = ('title', 'description', 'hashtags', 'tags', 'publishing_recommendation')
GRAMMAR = set('a an the this that these those how why what when where which who to of in on at for from with and or but is are was were be been being do does did can could would should will it its as by about into your you we our their they i my me us learn watch explained explanation guide tip tips'.split())
UNSAFE_COPY = re.compile(r"(?:i['’]?ll|we['’]?ll|will)\s+(?:send|give)|comment\s+\w+\s+(?:and|to)|guaranteed|trending|most popular|#(?:viral|fyp|trending)\b", re.I)
MEDIA_NAME = re.compile(r'clip-\d{2,4}(?:-[a-f0-9]{32})?\.mp4\Z')


class RevisionConflict(ValueError):
    pass


class CaptionExportBusy(ValueError):
    pass


def safe_component(value: str) -> str:
    value = unicodedata.normalize('NFKC', str(value))
    value = ''.join(c if c.isalnum() or c in '-_ ' else '_' for c in value)
    # Byte bound, not just character bound (Unicode filenames have a byte limit).
    return re.sub(r'[_\s]+', '_', value).strip(' ._-').encode()[:100].decode('utf-8', 'ignore') or 'video'


def _job_id(value):
    if str(uuid.UUID(str(value))) != value:
        raise ValueError('Invalid job ID')
    return value


def atomic_text(path: Path, text: str):
    fd, name = tempfile.mkstemp(prefix='.writing-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_json(path: Path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def _copy_new(source: Path, target: Path):
    """Never replace a completed video; only expose its name after the copy finishes."""
    fd, name = tempfile.mkstemp(prefix='.copying-', dir=target.parent)
    try:
        with source.open('rb') as src, os.fdopen(fd, 'wb') as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.link(name, target)  # Fails rather than replacing an existing target.
    finally:
        Path(name).unlink(missing_ok=True)


def probe_finished_video(path: Path) -> bool:
    try:
        result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                                 'format=duration:stream=codec_type', '-of', 'json', str(path)],
                                capture_output=True, timeout=30, check=True)
        data = json.loads(result.stdout)
        return float(data['format']['duration']) > 0 and any(s['codec_type'] == 'video' for s in data['streams'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return False


def clip_transcript(transcript, start, end):
    words = []
    for segment in (transcript or {}).get('segments', []):
        for word in segment.get('words', []):
            if word.get('end', 0) > start and word.get('start', 0) < end:
                words.append(str(word.get('word', '')).strip())
    return ' '.join(words).strip()


def _tokens(text):
    return re.findall(r'[^\W_]+', text.casefold(), re.UNICODE)


def hashtag_count(hashtags):
    return isinstance(hashtags, list) and 2 <= len(hashtags) <= (5 if expanded_hashtags() else 3)


def series_copy(details, part, total):
    if not part or total < 2 or total > 99:
        return details
    title = f'Part {part}: {details["title"]}'
    description = details['description']
    if part < total:
        description += f'\n\nNext in this series: Part {part + 1}.'
    if len(title) > 100 or len(description) > 600:
        return details
    return {**details, 'title': title, 'description': description}


def validate_analysis(value, transcript, context=None, evidence=None):
    """Validate evidence provenance and subject retention, not semantic truth."""
    if context and context.get('subject'):
        return _validate_contextual(value, transcript, context, evidence or {})
    if not isinstance(value, dict) or not transcript:
        return None
    title, description = value.get('title'), value.get('description')
    quote, hashtags, tags = value.get('evidence_quote'), value.get('hashtags'), value.get('tags')
    if not all(isinstance(t, str) and t.strip() for t in [title, description, quote]):
        return None
    if len(title) > 100 or len(description) > 4500 or UNSAFE_COPY.search(title + ' ' + description):
        return None
    if ' '.join(_tokens(quote)) not in ' '.join(_tokens(transcript)) or len(_tokens(quote)) < 2:
        return None
    if not hashtag_count(hashtags) or not isinstance(tags, list) or not tags:
        return None
    allowed = set(_tokens(transcript)) | GRAMMAR
    if any(token not in allowed for token in _tokens(title + ' ' + description)):
        return None
    transcript_tokens = _tokens(transcript)
    topic_phrases = {''.join(transcript_tokens[i:i + count])
                     for i in range(len(transcript_tokens)) for count in range(1, 4)}
    if len({str(tag).casefold() for tag in hashtags}) != len(hashtags):
        return None
    for hashtag in hashtags:
        if not isinstance(hashtag, str) or not re.fullmatch(r'#[^\W_][\w]*', hashtag, re.UNICODE):
            return None
        if ''.join(_tokens(hashtag)) not in topic_phrases or UNSAFE_COPY.search(hashtag):
            return None
    if any(not isinstance(tag, str) or not tag.strip() or ',' in tag or tag.startswith('#') or
           any(token not in allowed for token in _tokens(tag)) for tag in tags):
        return None
    if len(', '.join(tags)) > 500:
        return None
    return {'title': title.strip(), 'description': description.strip(),
            'hashtags': ' '.join(dict.fromkeys(hashtags)), 'tags': ', '.join(dict.fromkeys(tags)),
            'evidence_quote': quote.strip(), 'status': 'draft',
            'notice': 'AI draft grounded in this clip transcript; review against the finished video. Hashtag popularity is not verified.'}


def _validate_contextual(value, transcript, context, evidence):
    if not isinstance(value, dict):
        return None
    title, description = value.get('title'), value.get('description')
    hashtags, tags = value.get('hashtags'), value.get('tags')
    if not all(isinstance(v, str) and v.strip() for v in (title, description)):
        return None
    if len(title) > 100 or len(description) > 600:
        return None
    if not hashtag_count(hashtags) or not isinstance(tags, list) or not tags:
        return None
    if any(not isinstance(t, str) or not t.strip() for t in hashtags + tags):
        return None
    def unsafe_copy(text):
        # A source label cannot establish these claims.
        return (UNSAFE_COPY.search(text) or '\x00' in text or
                re.search(r'\b(?:official|confirmed|gameplay|trailer|leaks?|leaked|release date)\b', text, re.I))
    if unsafe_copy(' '.join([title, description, *hashtags])):
        return None
    if not all(mentions_subject(v, context) for v in (title, description, ' '.join(hashtags))):
        return None
    quote = value.get('evidence_quote', '')
    spoken = (' ' + ' '.join(tokens(transcript)) + ' ')
    speech_ok = (evidence.get('reliable', True) and isinstance(quote, str) and len(tokens(quote)) >= 2
                 and (' ' + ' '.join(tokens(quote)) + ' ') in spoken)
    scene = value.get('scene_summary', '')
    visual = value.get('visual_evidence', {})
    supplied = evidence.get('frame_seconds', [])
    cited = visual.get('frame_seconds', []) if isinstance(visual, dict) else []
    visual_ok = (isinstance(scene, str) and 3 <= len(tokens(scene)) <= 80 and isinstance(cited, list)
                 and bool(cited) and all(type(t) in (int, float) and t in supplied
                 and evidence.get('start', 0) <= t < evidence.get('end', float('inf')) for t in cited))
    if not speech_ok and not visual_ok:
        return None
    if len(tokens(description)) > 24 and description.strip().casefold() in transcript.casefold():
        return None
    allowed_text = context['subject'] + ' ' + ' '.join(context['aliases'])
    if speech_ok:
        allowed_text += ' ' + transcript
    if visual_ok:
        allowed_text += ' ' + scene
    phrase_tokens = tokens(allowed_text)
    phrases_by_source = ([tokens(t) for t in (context['subject'], *context['aliases'],
                          transcript if speech_ok else '', scene if visual_ok else '')]
                         if expanded_hashtags() else [phrase_tokens])
    phrases = {''.join(row[i:i + n]) for row in phrases_by_source
               for i in range(len(row)) for n in range(1, 5)}
    phrases |= {h.lstrip('#').casefold() for h in context.get('hashtags', [])}
    if len({h.casefold() for h in hashtags}) != len(hashtags):
        return None
    if any(not re.fullmatch(r'#[^\W_][\w]*', h, re.UNICODE) or ''.join(tokens(h)) not in phrases for h in hashtags):
        return None
    allowed = set(phrase_tokens) | GRAMMAR
    # Discard unsupported optional tags; never repair the title, claims, or evidence.
    tags = [t.strip() for t in tags if tokens(t) and not t.strip().startswith('#') and ',' not in t
            and not unsafe_copy(t) and all(w in allowed for w in tokens(t))]
    if not mentions_subject(' '.join(tags), context) or len(', '.join(tags)) > 500:
        return None
    warnings = evidence.get('warnings', [])
    return {'title': title.strip(), 'description': description.strip(), 'hashtags': ' '.join(hashtags),
            'tags': ', '.join(dict.fromkeys(tags)), 'evidence_quote': quote if speech_ok else '',
            'scene_summary': scene if visual_ok else '', 'visual_evidence': visual if visual_ok else {},
            'status': 'needs_review' if warnings else 'draft',
            'notice': 'Source-aware draft; source identity is not proof of authenticity. Review against the finished video. '
                      + ('ASR warnings: ' + ', '.join(warnings) + '. ' if warnings else '')
                      + 'Hashtag popularity is not verified.'}


def draft_using_saved_evidence(value, transcript, context, evidence):
    """Recover rejected copy from the original AI's cited scene, not from rejected claims."""
    draft = validate_analysis(value, transcript, context, evidence)
    if draft or not (context and context.get('subject') and isinstance(value, dict)):
        return draft
    scene, visual = value.get('scene_summary'), value.get('visual_evidence')
    if not isinstance(scene, str) or not isinstance(visual, dict):
        return None
    scene = ' '.join(scene.split()).rstrip('.!? ')
    if not 3 <= len(tokens(scene)) <= 80 or len(scene) > 430:
        return None
    subject = context['subject'].strip()
    if not subject or len(subject) > 80 or any(c in subject + scene for c in '<>\x00'):
        return None
    title = f'{subject}: {scene}'
    if len(title) > 100:
        title = title[:97].rsplit(' ', 1)[0].rstrip(',:; ') + '…'
    hashtags = context.get('hashtags') or list(dict.fromkeys(
        '#' + word.title() for word in tokens(subject) + sorted(set(tokens(scene)), key=lambda w: (-len(w), w))
        if len(word) > 2))[:3]
    candidate = {'title': title, 'description': f'{scene}. Source label: {subject}.',
                 'tags': [subject], 'hashtags': hashtags, 'scene_summary': scene, 'visual_evidence': visual}
    draft = validate_analysis(candidate, transcript, context, evidence)
    if draft:
        draft.update(status='needs_review', notice='Draft rebuilt from the AI’s cited scene. Review the footage and source label before approval; authenticity is not verified.')
    return draft


def format_schedule(moment: datetime):
    if moment.tzinfo is None:
        raise ValueError('Publishing date must have a timezone')
    def label(zone, name):
        local = moment.astimezone(ZoneInfo(zone))
        return f'{name}: {local:%Y-%m-%d %H:%M} {local:%A %Z} (UTC{local.isoformat()[-6:]})'
    return {'eastern': label('America/New_York', 'Eastern'),
            'pacific': label('America/Los_Angeles', 'Pacific'),
            'ist': label('Asia/Kolkata', 'IST'),
            'basis': 'Experimental US-audience test, not an optimal-time claim or a view/revenue guarantee. Start with 1 quality Short/day; test up to 2/day only with enough good clips, initially 4–6 hours apart (for example 01:30 and 05:30 IST). Primary window: 04:30–08:30 IST; secondary: 01:30–04:30 IST. Initial test: Saturday 05:30 IST; prioritize Saturday, Friday, then Sunday mornings IST. Keep channel country India. Schedule manually in YouTube Studio. No audience analytics connected; compare results and adjust. Nothing is scheduled.'}


def recommend_schedule(now: datetime, index: int, posts_per_day=1):
    if now.tzinfo is None or index < 0 or posts_per_day not in (1, 2):
        raise ValueError('Use a timezone-aware date, nonnegative clip index and 1 or 2 posts/day')
    india = now.astimezone(ZoneInfo('Asia/Kolkata'))
    candidate = india.replace(hour=5, minute=30, second=0, microsecond=0)
    # First experiment starts Saturday; later suggested dates stay chronological.
    while candidate <= india or candidate.weekday() != 5:
        candidate += timedelta(days=1)
    found = 0
    while True:
        if candidate.weekday() in (4, 5, 6):
            hours = (1, 5) if posts_per_day == 2 else (5,)
            for hour in hours:
                slot = candidate.replace(hour=hour)
                if slot > india:
                    if found == index:
                        return format_schedule(slot)
                    found += 1
        candidate += timedelta(days=1)


def _schedule_text(schedule):
    return '\n'.join(schedule[key] for key in ('basis', 'eastern', 'pacific', 'ist'))


def details_text(pack):
    lines = ['YOUTUBE UPLOAD DETAILS', f"Source: {pack['source'].get('title', 'video')}",
             f"Source URL: {pack['source'].get('url', 'Local upload')}", f"Job: {pack['job_id']}",
             'Review every draft against its finished clip before uploading. Nothing has been published or scheduled.',
             'Hashtag popularity is not verified. Tags are separate YouTube Studio metadata.', '']
    for clip in pack['clips']:
        d = clip['details']
        lines.extend([f"=== CLIP {clip['index'] + 1}: {clip['filename']} ===",
                      f"Source timestamps: {clip['start']}–{clip['end']} seconds", f"Status: {d['status']}"])
        for key, label in [('title', 'TITLE'), ('description', 'DESCRIPTION'), ('hashtags', 'HASHTAGS'),
                           ('tags', 'STUDIO TAGS'), ('publishing_recommendation', 'PUBLISHING RECOMMENDATION')]:
            lines.extend([label + ':', d.get(key, ''), ''])
        lines.extend(['REVIEW NOTES:', d.get('notice', ''), ''])
        research = clip.get('accepted_hashtag_research')
        if research:
            lines.extend(['ACCEPTED HASHTAG RESEARCH:', research['caveat'],
                          'Research timestamp: ' + (research['researched_at'] or 'No live evidence; evergreen / unverified')])
            for tag in research['recommendations']:
                lines.append(f"{tag['hashtag']} — {tag['label']}")
                for source in tag['sources']:
                    lines.append(f"  {source['url']} (published {source['published_at']}; sampled views: {source['views']})")
            lines.append('')
    lines.extend(['PACK WARNINGS:', *pack.get('warnings', [])])
    return '\n'.join(lines) + '\n'


class PublishingStore:
    def __init__(self, root, *, output_root=None):
        self.root = Path(root).absolute()
        self.output_root = Path(output_root).absolute() if output_root is not None else None
        self.lock = threading.RLock()

    def _output_folder(self, name):
        if not self.output_root or not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..'):
            raise ValueError('Invalid output folder location')
        folder = self.output_root / name
        if any(path.is_symlink() for path in (folder, *folder.parents)):
            raise ValueError('Output folders must not use symlinks')
        return folder

    def _folder(self, job_id):
        _job_id(job_id)
        if self.root.is_symlink():
            raise ValueError('Generated root must not be a symlink')
        matches = [p for p in self.root.glob(f'*--{job_id}') if p.is_dir() and not p.is_symlink()]
        index = self.root / '.locations' / f'{job_id}.json'
        if index.parent.is_symlink() or index.is_symlink():
            raise ValueError('Invalid output folder index')
        if index.exists():
            if index.stat().st_size > 1024:
                raise ValueError('Output folder index exceeds its size limit')
            location = json.loads(index.read_text())
            if not isinstance(location, dict) or set(location) != {'folder'}:
                raise ValueError('Invalid output folder index')
            folder = self._output_folder(location['folder'])
            if folder.is_dir(): matches.append(folder)
        if len(matches) != 1:
            raise FileNotFoundError('Publishing pack not found')
        return matches[0]

    def load(self, job_id):
        folder = self._folder(job_id)
        path = folder / 'pack.json'
        if path.is_symlink():
            raise ValueError('Invalid pack manifest')
        pack = json.loads(path.read_text(encoding='utf-8'))
        if pack.get('job_id') != job_id:
            raise ValueError('Invalid pack job ID')
        pack['folder'] = str(folder)
        return pack

    def list(self):
        result = []
        identities = {folder.name.rsplit('--', 1)[-1] for folder in self.root.glob('*--*')}
        locations = self.root / '.locations'
        if locations.is_symlink(): raise ValueError('Invalid output folder index')
        identities.update(path.stem for path in locations.glob('*.json'))
        for job_id in identities:
            try:
                pack = self.load(job_id)
                result.append({'job_id': pack['job_id'], 'title': pack['source']['title'],
                               'created_at': pack['created_at'], 'clip_count': len(pack['clips'])})
            except (OSError, ValueError, KeyError):
                continue
        return sorted(result, key=lambda p: p['created_at'], reverse=True)

    def _commit(self, pack):
        self.guard_live_write(pack['job_id'], 6 * (len(json.dumps(pack).encode('utf-8')) + len(details_text(pack).encode('utf-8'))) + 8192)
        folder = Path(pack['folder'])
        pack['revision'] = uuid.uuid4().hex
        revision = folder / 'revisions' / pack['revision']
        revision.mkdir(parents=True, mode=0o700)
        atomic_json(revision / 'pack.json', pack)
        atomic_text(revision / 'YOUTUBE_UPLOAD_DETAILS.txt', details_text(pack))
        # The manifest is authoritative; the root text is a convenience copy.
        atomic_text(folder / 'YOUTUBE_UPLOAD_DETAILS.txt', details_text(pack))
        atomic_json(folder / 'pack.json', pack)

    def _create_pack_folder(self,folder,job_id,resume_owned):
        marker=folder/'.segmented-pack-owner'
        try:folder.mkdir(mode=0o700)
        except FileExistsError:
            if not resume_owned or folder.is_symlink() or not folder.is_dir() or marker.is_symlink():raise
            if marker.exists():
                if marker.stat().st_size!=len(job_id) or marker.read_text()!=job_id:raise
            elif any(folder.iterdir()):raise
        if resume_owned and not marker.exists():atomic_text(marker,job_id)

    def create(self, job_id, work_dir, metadata, base_name, source, enrich=None, *, resume_owned=False):
        with self.lock:
            _job_id(job_id)
            try:
                return self.load(job_id)
            except FileNotFoundError:
                pass
            if self.root.is_symlink():
                raise ValueError('Generated root must not be a symlink')
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            work = Path(work_dir).resolve()
            source = {key: str(source[key]) for key in ('title', 'url', 'video_id') if source.get(key)}
            source.setdefault('title', base_name)
            stem = safe_component(source['title'])
            source_id = safe_component(source.get('video_id', 'local'))
            folder = self.root / f'{stem}--{source_id}--{job_id}'
            if self.output_root is not None:
                short_name = stem.encode()[:48].decode('utf-8', 'ignore').rstrip(' ._-') or 'video'
                name = f'{short_name}-{job_id[:8]}'
                folder = self._output_folder(name)
                self.output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._create_pack_folder(folder,job_id,resume_owned)
                locations = self.root / '.locations'
                if locations.is_symlink(): raise ValueError('Invalid output folder index')
                locations.mkdir(mode=0o700, exist_ok=True)
                atomic_json(locations / f'{job_id}.json', {'folder': name})
                if resume_owned:
                    for parent in (locations,self.root,self.root.parent):
                        fd=os.open(parent,os.O_RDONLY)
                        try:os.fsync(fd)
                        finally:os.close(fd)
            else:
                if resume_owned:self._create_pack_folder(folder,job_id,True)
                else:folder.mkdir(mode=0o700,exist_ok=True)
            if folder.is_symlink():
                raise ValueError('Invalid publishing folder')
            pack = {'job_id': job_id, 'folder': str(folder), 'source': source,
                    'created_at': datetime.now(timezone.utc).isoformat(), 'clips': [],
                    'warnings': [], 'additional_request_attempted': False}
            now = datetime.now(timezone.utc)
            context = source_context(source, metadata)
            pack['publishing_context'] = context
            for key in ('analysis_provider', 'analysis_model', 'analysis_notice', 'is_heuristic', 'requires_review'):
                if key in metadata:
                    pack[key] = metadata[key]
            heuristic = metadata.get('is_heuristic') is True or metadata.get('analysis_provider') == 'heuristic'
            if metadata.get('analysis_provider') in ('google', 'omniroute', 'heuristic') or heuristic:
                enrich = None  # Archiving must not secretly restart a finished analysis chain.
            if heuristic:
                pack['warnings'].append('Heuristic candidates are unranked and require human review. Standing auto-publish is blocked.')
            if metadata.get('source_quality'):
                pack['source_quality'] = metadata['source_quality']
            missing = []
            seen_titles = set()
            export_qa = os.getenv('OPENSHORTS_EXPORT_QA') == '1' and not metadata.get('live_highlight')
            series = os.getenv('OPENSHORTS_COPY_SERIES') == '1' and not resume_owned and not metadata.get('live_highlight')
            for index, clip in enumerate(metadata.get('shorts', [])):
                original = work / f'{Path(base_name).name}_clip_{index + 1}.mp4'
                if (original.is_symlink() or not original.is_file() or original.resolve().parent != work
                        or not probe_finished_video(original) or clip.get('render_status', 'completed') != 'completed'):
                    pack['warnings'].append(f'Clip {index + 1}: no finished playable MP4; not archived.')
                    continue
                branding = clip.get('branding')
                clean = None
                if branding is not None:
                    from backend.editing.branding import BrandingSettings
                    branding = BrandingSettings.model_validate(branding).model_dump()
                    if branding['enabled'] or clip.get('opening_status')=='applied' or clip.get('caption_status')=='burned':
                        clean = work / f'{Path(base_name).name}_clip_{index + 1}_clean.mp4'
                        if clean.is_symlink() or not clean.is_file() or not probe_finished_video(clean):
                            pack['warnings'].append(f'Clip {index + 1}: clean branding base unavailable; not archived.')
                            continue
                target = folder / f'clip-{index + 1:02d}.mp4'
                if resume_owned and target.is_symlink():raise ValueError('Invalid segment export link.')
                if not target.exists():
                    _copy_new(original, target)
                evidence = transcript_evidence(metadata.get('transcript'), clip['start'], clip['end'])
                evidence['frame_seconds'] = (metadata.get('publishing_context') or {}).get('frame_seconds', [])
                transcript = evidence['text']
                details = draft_using_saved_evidence(clip.get('youtube_upload'), transcript, context, evidence)
                if details and details['title'].casefold() in seen_titles:
                    details = None
                if details:
                    seen_titles.add(details['title'].casefold())
                if details is None:
                    details = {'title': '', 'description': '', 'hashtags': '', 'tags': '', 'status': 'needs_review',
                               'notice': 'Publishing metadata unavailable or insufficient clip-local evidence. Video preserved; enter details manually after watching.'}
                    missing.append({'index': index, 'transcript': transcript, 'start': clip['start'], 'end': clip['end'],
                                    'context': context, 'evidence': evidence})
                schedule = recommend_schedule(now, len(pack['clips']))
                details['publishing_recommendation'] = _schedule_text(schedule)
                pack['clips'].append({'index': index, 'filename': target.name, 'original_filename': target.name,
                                      'start': clip['start'], 'end': clip['end'], 'details': details, 'schedule': schedule,
                                      'publishing_evidence': evidence, 'media': clip.get('media'),
                                      'analysis_provider': 'heuristic' if heuristic else metadata.get('analysis_provider', 'google')})
                if export_qa:
                    from backend.editing.export_qa import check_export
                    pack['clips'][-1]['export_qa'] = check_export(target)
                for signal in ('opening_strength', 'loop_strength', 'editorial_layout'):
                    if signal in clip:
                        pack['clips'][-1][signal] = clip[signal]
                if resume_owned:
                    pack['clips'][-1].update(source_start=clip['source_start'],source_end=clip['source_end'],
                                             caption_status=clip.get('caption_status'),render_layers=clip.get('render_layers'))
                if not resume_owned and 'caption_status' in clip:
                    pack['clips'][-1].update(caption_status=clip['caption_status'],render_layers=clip.get('render_layers'))
                if clip.get('opening_status'):
                    pack['clips'][-1].update(opening_status=clip['opening_status'],render_layers=clip.get('render_layers'))
                if metadata.get('live_highlight') and clip.get('automatic_captions'):
                    pack['clips'][-1]['automatic_captions'] = clip['automatic_captions']
                if branding is not None:
                    pack['clips'][-1]['branding'] = branding
                if clean is not None:
                    clean_suffix = 'segment-base' if resume_owned else uuid.uuid4().hex
                    clean_target = folder / f'clip-{index + 1:02d}-{clean_suffix}.mp4'
                    if clean_target.is_symlink():raise ValueError('Invalid clean media link.')
                    if not resume_owned or not clean_target.exists():_copy_new(clean, clean_target)
                    pack['clips'][-1].update(base_filename=clean_target.name,
                                            clean_versions={target.name: clean_target.name})
            if series:
                for part, saved in enumerate(pack['clips'], 1):
                    if saved['details'].get('title'):
                        saved['details'] = series_copy(saved['details'], part, len(pack['clips']))
            # Keep existing quality/source diagnostics available after temporary output cleanup.
            for suffix in ('quality_report.json', 'source_report.json'):
                report = work / f'{Path(base_name).name}_{suffix}'
                target = folder / report.name
                if report.is_file() and not report.is_symlink() and not target.exists():
                    try:
                        _copy_new(report, target)
                    except OSError:
                        pack['warnings'].append(f'Unable to preserve {suffix}; finished videos retained.')
            # Persist only content metadata, never worker environment, credentials or logs.
            saved_metadata = dict(metadata)
            saved_metadata['source'] = source
            for saved in pack['clips']:
                saved_metadata['shorts'][saved['index']]['video_url'] = (
                    f"/api/generated/{job_id}/clips/{saved['filename']}")
            if not (folder / 'source_metadata.json').exists():
                atomic_json(folder / 'source_metadata.json', saved_metadata)
            # Save media and a usable failure-state pack BEFORE any optional model work.
            self._commit(pack)
        if missing and enrich and pack['clips']:
            marker = folder / '.additional_request_attempted'
            try:
                with marker.open('x', encoding='utf-8') as stream:
                    stream.write('One batch reserved; never automatically retried.\n')
            except FileExistsError:
                return pack
            with self.lock:
                pack = self.load(job_id)
                pack['additional_request_attempted'] = True
                self._commit(pack)
            # Do not hold the filesystem lock across a model/network request.
            failed = False
            try:
                enriched = enrich(missing)
            except Exception:
                enriched, failed = {}, True
            with self.lock:
                pack = self.load(job_id)  # Preserve edits made while enrichment was in flight.
                seen_titles = {c['details']['title'].casefold() for c in pack['clips'] if c['details'].get('title')}
                for clip in pack['clips']:
                    if clip['details']['status'] != 'needs_review' or clip['details'].get('title'):
                        continue
                    request = next((m for m in missing if m['index'] == clip['index']), None)
                    if request is None:
                        continue
                    value = enriched.get(clip['index'])
                    evidence = dict(request['evidence'])
                    evidence['frame_seconds'] = value.get('_sampled_frame_seconds', []) if isinstance(value, dict) else []
                    draft = validate_analysis(value, request['transcript'], context, evidence)
                    if draft and draft['title'].casefold() not in seen_titles:
                        seen_titles.add(draft['title'].casefold())
                        draft['publishing_recommendation'] = clip['details']['publishing_recommendation']
                        clip['details'] = (series_copy(draft, pack['clips'].index(clip) + 1, len(pack['clips']))
                                           if series else draft)
                        clip['publishing_evidence'] = evidence
                if failed:
                    pack['warnings'].append('Additional publishing analysis failed. Videos preserved; no automatic retry.')
                self._commit(pack)
        return pack

    def preview_metadata(self, job_id, revision, enrich=None, request_id=None, confirmed=False):
        """Build a durable preview only. A paid attempt needs explicit, unique approval."""
        with self.lock:
            pack = self.load(job_id)
            if revision != pack['revision']:
                raise RevisionConflict('Details changed elsewhere. Reload before generating a preview.')
            if enrich and (confirmed is not True or not re.fullmatch(r'[a-f0-9]{32}', request_id or '')):
                raise ValueError('Confirm one paid Gemini request and provide a unique request ID.')
            metadata_path = Path(pack['folder']) / 'source_metadata.json'
            if metadata_path.is_symlink():
                raise ValueError('Invalid source evidence')
            metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
            context = source_context(pack['source'], metadata)
            requests, skipped = [], []
            for clip in pack['clips']:
                if clip['details']['status'] == 'user_edited':
                    skipped.append(clip['index'])
                    continue
                evidence = transcript_evidence(metadata.get('transcript'), clip['start'], clip['end'])
                evidence['frame_seconds'] = clip.get('publishing_evidence', {}).get('frame_seconds',
                    (metadata.get('publishing_context') or {}).get('frame_seconds', []))
                requests.append({'index': clip['index'], 'start': clip['start'], 'end': clip['end'],
                                 'video_filename': self.media_path(job_id, clip['filename']).name,
                                 'transcript': evidence['text'], 'evidence': evidence, 'context': context})
            preview_id = request_id if enrich else uuid.uuid4().hex
            previews = Path(pack['folder']) / '.metadata-previews'
            if previews.is_symlink():
                raise ValueError('Invalid preview directory')
            previews.mkdir(mode=0o700, exist_ok=True)
            if enrich and requests:
                # Exclusive reservation survives failures/restarts. Never automatically retry a charge.
                try:
                    with (previews / f'{preview_id}.attempted').open('x', encoding='utf-8') as stream:
                        stream.write('Explicitly approved single attempt; no retry.\n')
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError:
                    raise RevisionConflict('This paid request was already attempted. No automatic retry.') from None
        try:
            analyses = enrich(requests) if enrich and requests else {}
            if not isinstance(analyses, dict):
                raise ValueError('Invalid analysis response')
        except Exception:
            raise RuntimeError('Approved analysis failed; no automatic retry.') from None
        rows, seen = [], set()
        for request in requests:
            clip = next(c for c in pack['clips'] if c['index'] == request['index'])
            evidence = dict(request['evidence'])
            if enrich:
                analysis = analyses.get(clip['index'])
                evidence['frame_seconds'] = analysis.get('_sampled_frame_seconds', []) if isinstance(analysis, dict) else []
            else:
                analysis = dict(clip['details'])
                analysis['hashtags'] = analysis.get('hashtags', '').split()
                analysis['tags'] = [tag.strip() for tag in analysis.get('tags', '').split(',') if tag.strip()]
                if not analysis.get('title'):
                    shorts = metadata.get('shorts', [])
                    analysis = shorts[clip['index']].get('youtube_upload') if clip['index'] < len(shorts) else None
            details = draft_using_saved_evidence(analysis, request['transcript'], context, evidence)
            if details and details['title'].casefold() in seen:
                details = None
            if not details:
                subject = context['subject'] or 'Source video'
                hashtags = context['hashtags'] or list(dict.fromkeys('#' + t.title() for t in tokens(subject)))[:3]
                details = {'title': f'{subject[:75]}: excerpt {clip["index"] + 1}',
                           'description': f'A {subject} source excerpt ({clip["start"]:.1f}–{clip["end"]:.1f}s). Review the scene before uploading.',
                           'hashtags': ' '.join(hashtags), 'tags': subject, 'status': 'needs_review',
                           'notice': 'Source-label-only placeholder, not a scene analysis. Saved draft failed source/evidence validation. '
                                     + ('ASR warnings: ' + ', '.join(evidence['warnings']) + '. ' if evidence['warnings'] else '')
                                     + 'Watch the clip and edit, or explicitly approve a new AI preview.'}
            seen.add(details['title'].casefold())
            details['publishing_recommendation'] = clip['details']['publishing_recommendation']
            rows.append({'index': clip['index'], 'details': details, 'evidence': evidence})
        preview = {'id': preview_id, 'revision': revision, 'mode': 'paid' if enrich else 'saved_evidence',
                   'context': context, 'clips': rows, 'skipped_human_edits': skipped,
                   'notice': 'Preview only. Review every field before applying. Videos and schedules are unchanged.'}
        with self.lock:
            if self.load(job_id)['revision'] != revision:
                raise RevisionConflict('Details changed during analysis. Preview was not applied; reload before continuing.')
            atomic_json(previews / f'{preview_id}.json', preview)
        return preview

    def apply_metadata_preview(self, job_id, preview_id, revision):
        if not re.fullmatch(r'[a-f0-9]{32}', preview_id):
            raise ValueError('Invalid preview ID')
        with self.lock:
            pack = self.load(job_id)
            path = Path(pack['folder']) / '.metadata-previews' / f'{preview_id}.json'
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('Invalid preview path')
            preview = json.loads(path.read_text(encoding='utf-8'))
            if revision != pack['revision'] or revision != preview['revision']:
                raise RevisionConflict('Details changed elsewhere. Generate a fresh preview before applying.')
            for row in preview['clips']:
                clip = next(c for c in pack['clips'] if c['index'] == row['index'])
                if clip['details']['status'] != 'user_edited':
                    clip['details'] = row['details']
                    clip['publishing_evidence'] = row['evidence']
            pack['publishing_context'] = preview['context']
            pack['metadata_version'] = 2
            self._commit(pack)
            return pack

    def update(self, job_id, index, changes, revision):
        with self.lock:
            pack = self.load(job_id)
            if revision != pack['revision']:
                raise RevisionConflict('Details changed elsewhere. Reload before saving.')
            clip = next((c for c in pack['clips'] if c['index'] == index), None)
            if clip is None:
                raise ValueError('Clip not found')
            if not changes or set(changes) - set(DETAIL_FIELDS):
                raise ValueError('Unsupported publishing fields')
            limits = {'title': 100, 'description': 4500, 'hashtags': 300, 'tags': 500, 'publishing_recommendation': 2000}
            for key, value in changes.items():
                if not isinstance(value, str) or len(value) > limits[key] or '\x00' in value:
                    raise ValueError(f'Invalid {key}')
            clip['details'].update(changes, status='user_edited')
            if set(changes) & {'hashtags', 'description', 'tags'}:
                clip.pop('accepted_hashtag_research', None)  # Do not attribute later human copy to old research.
            self._commit(pack)
            return pack

    def apply_growth_schedule(self, job_id, index, revision, schedule, recommendation):
        """Explicitly accepted local plan only; preserves every other publishing/media field."""
        with self.lock:
            pack = self.load(job_id)
            if pack['revision'] != revision:
                raise RevisionConflict('Saved details changed. Preview the schedule again before applying.')
            clip = next((c for c in pack['clips'] if c['index'] == index), None)
            if clip is None:
                raise ValueError('Saved clip not found')
            if (set(schedule) != {'eastern', 'pacific', 'ist', 'basis'}
                    or any(not isinstance(v, str) or len(v) > 2000 or '\x00' in v for v in schedule.values())
                    or not isinstance(recommendation, str) or len(recommendation) > 2000):
                raise ValueError('Invalid schedule preview')
            clip['schedule'] = dict(schedule)
            clip['details'].update(publishing_recommendation=recommendation, status='user_edited')
            self._commit(pack)
            return pack

    def accept_hashtags(self, job_id, index, revision, proposal):
        """Accept only server-computed suggestions; caller verifies the proposal token."""
        with self.lock:
            pack = self.load(job_id)
            if revision != pack['revision'] or proposal['revision'] != revision:
                raise RevisionConflict('Details changed elsewhere. Reload suggestions before applying.')
            clip = next((c for c in pack['clips'] if c['index'] == index), None)
            suggestion = next((c for c in proposal['clips'] if c['index'] == index), None)
            if clip is None or suggestion is None:
                raise ValueError('Clip not found')
            if clip['details']['status'] == 'user_edited' or not suggestion['can_apply']:
                raise RevisionConflict('Human-edited or oversized metadata is protected. Copy suggestions manually.')
            changes = suggestion['changes']
            limits = {'description': 4500, 'hashtags': 300, 'tags': 500}
            if set(changes) != set(limits) or any(not isinstance(v, str) or len(v) > limits[k] or '\x00' in v for k, v in changes.items()):
                raise ValueError('Invalid hashtag suggestions')
            clip['details'].update(changes, status='user_edited')
            clip['accepted_hashtag_research'] = {
                'accepted_at': datetime.now(timezone.utc).isoformat(),
                'researched_at': proposal['researched_at'], 'expires_at': proposal['expires_at'],
                'caveat': proposal['caveat'], 'recommendations': suggestion['recommendations']}
            self._commit(pack)
            return pack

    def media_path(self, job_id, filename):
        if not MEDIA_NAME.fullmatch(filename):
            raise ValueError('Invalid clip filename')
        folder = self._folder(job_id)
        path = folder / filename
        if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
            raise FileNotFoundError('Clip not found')
        return path

    def guard_live_write(self, job_id, incoming=0):
        """Only live-owned packs share the explicit saved-highlight ceiling, including later revisions."""
        with self.lock:
            storage = getattr(self, 'live_storage', None)
            if storage is None:
                root = self.root.parent / '.live-clipper'
                if not (root / '.owner').is_file():
                    return False
                from backend.live.live_buffer import LiveLimits, LiveStorage
                registry = LiveStorage.read_json(root / 'packs.json', {})
                if job_id not in registry:
                    return False
                session = LiveStorage.read_json(root / 'session.json', {})
                storage = LiveStorage(root, self.root, LiveLimits.model_validate(session.get('limits', {})), output_root=self.output_root)
                storage.lock = self.lock
                self.live_storage = storage
            if job_id not in storage.packs:
                return False
            storage.check('saved', incoming)
            return True

    def caption_export(self, job_id, index, revision, status):
        """One browser owns an automatic attempt; edits and failed attempts are never retried blindly."""
        manager = getattr(self, 'live_manager', None)
        with (manager.lock if manager else nullcontext()), self.lock:
            pack = self.load(job_id)
            clip = next((c for c in pack['clips'] if c['index'] == index), None)
            automatic = (clip or {}).get('automatic_captions', {})
            expected = {'rendering': 'pending', 'failed': 'rendering'}.get(status)
            if (pack['revision'] != revision or not expected or automatic.get('status') != expected
                    or clip.get('render_layers') or clip.get('details', {}).get('status') == 'user_edited'):
                raise RevisionConflict('Pack changed or caption export already attempted. Review manually; previous files retained.')
            if status == 'rendering' and ((manager and (manager.busy() or any(not f.done() for f in manager.futures)))
                    or getattr(self, 'caption_export_until', 0) > time.monotonic()):
                raise CaptionExportBusy('Another local media operation is running. Caption export is waiting; capture remains bounded.')
            automatic['status'] = status
            self._commit(pack)
            self.caption_export_until = time.monotonic() + 610 if status == 'rendering' else 0
            return pack

    def save_render(self, job_id, index, source, layers=None, clean_source=None, revision=None, variant=None):
        with self.lock:
            pack = self.load(job_id)
            if revision is not None and pack['revision'] != revision:
                raise RevisionConflict('Pack changed during export. Previous versions are retained; reload before retrying.')
            clip = next((c for c in pack['clips'] if c['index'] == index), None)
            if clip is None or not probe_finished_video(Path(source)):
                raise ValueError('Finished MP4 required')
            if layers is not None and (not isinstance(layers, dict) or set(layers) - {'subtitles', 'hook', 'effects', 'branding'}):
                raise ValueError('Unsupported render layers')
            branding = (layers or {}).get('branding', clip.get('branding'))
            if branding is not None:
                from backend.editing.branding import BrandingSettings
                branding = BrandingSettings.model_validate(branding).model_dump()
            if branding and branding['enabled'] and (not clean_source or not probe_finished_video(Path(clean_source))):
                raise ValueError('Branded exports require a clean editing base to prevent duplicate watermarks')
            self.guard_live_write(job_id, Path(source).stat().st_size + (Path(clean_source).stat().st_size if clean_source else 0) + 2_000_000)
            target = Path(pack['folder']) / f'clip-{index + 1:02d}-{uuid.uuid4().hex}.mp4'
            clean_target = None
            if clean_source:
                clean_target = Path(pack['folder']) / f'clip-{index + 1:02d}-{uuid.uuid4().hex}.mp4'
                _copy_new(Path(clean_source), clean_target)
            _copy_new(Path(source), target)
            if branding is not None:
                clip['branding'] = branding
            if clean_target:
                clip.setdefault('clean_versions', {})[target.name] = clean_target.name
            clip['filename'] = target.name
            try:
                from backend.editing.native_quality import probe_media
                clip['media'] = probe_media(target)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, StopIteration):
                clip['media'] = None
            clip['render_layers'] = layers
            if clip.pop('export_qa', None) and os.getenv('OPENSHORTS_EXPORT_QA') == '1':
                from backend.editing.export_qa import check_export
                clip['export_qa'] = check_export(target, clip['media'])
            if clip.get('automatic_captions') and layers and layers.get('subtitles'):
                clip['automatic_captions']['status'] = 'ready'
                clip['details']['notice'] = (clip['details'].get('notice') or '').replace(
                    'Animated caption export is pending in the open website; keep it open.',
                    'Animated captions are saved in this MP4.')
                self.caption_export_until = 0
            if variant is not None:
                clip['enhancement'] = variant
            if layers is None:
                clip['base_filename'] = (clean_target or target).name  # Legacy effects are baked; branding stays separate.
            clip['details']['notice'] = ((clip['details'].get('notice') or '').split(' Edited video saved;')[0]
                                         + ' Edited video saved; review publishing details again.')
            self._commit(pack)
            return pack
