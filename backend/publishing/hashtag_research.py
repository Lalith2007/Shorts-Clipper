"""Official public YouTube evidence, bounded quota, and opt-in metadata suggestions.

No model calls, scraping, uploads or publication. Credentials exist only in the
backend environment and outbound Google request headers, never in persisted data.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.publishing.publishing_context import source_context, tokens
from backend.publishing.publishing_pack import atomic_json

RECENT = 'Recent-activity estimate'
EVERGREEN = 'Evergreen / unverified'
POLICY = {'cache_hours': 6, 'window_days': 7, 'region': 'US', 'max_sample_videos': 25,
          'automatic_searches_per_topic_job': 2, 'refresh_searches_per_topic_job_day': 2,
          'refresh_cooldown_minutes': 15, 'daily_search_limit': 10,
          'searches_per_lookup': 1, 'statistics_requests_per_lookup': 1}
CAVEAT = ('US search region is not confirmed US popularity. Short duration does not verify Shorts format. '
          'Counts are cumulative public statistics of sampled recent videos, not global hashtag counts, '
          'seven-day view growth, or verified trending rankings.')
MESSAGES = {'not_configured': 'Live trend research not configured',
            'ready': 'Recent topic research available. Trend interpretation is an estimate, not a verified ranking.',
            'not_researched': 'No current research saved. Evergreen suggestions are unverified.',
            'expired': 'Research expired. Evergreen suggestions shown; refresh to recheck.',
            'unavailable': 'Live research unavailable. Evergreen suggestions shown; no automatic retry.',
            'cooldown': 'API-quota safeguard: wait 15 minutes between topic lookups. Current cached evidence, if valid, is unchanged.',
            'in_progress': 'Research already in progress for this topic. No duplicate API search was sent.',
            'automatic_limit': 'API-quota safeguard: two automatic searches per topic per job have been used.',
            'refresh_limit': 'API-quota safeguard: two refresh searches per topic per job have been used today.',
            'daily_limit': 'API-quota safeguard: the application daily limit of ten searches has been reached.',
            'quota_exhausted': 'YouTube API quota exhausted. Research stopped until the next Pacific-day reset.',
            'unknown_topic': 'Source subject is insufficient for live research. Evergreen suggestions are unverified.'}
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')
HASHTAG = re.compile(r'(?<![\w#])#([^\W_\d][\w]{1,49})(?!\w)', re.UNICODE)
STOP = set('a an the and or of to for in on with from video videos clip clips short shorts guide tutorial official'.split())


class YouTubeAPIError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a credential to a redirected host.


def youtube_get(resource, params):
    if resource not in ('search', 'videos'):
        raise ValueError('Unsupported YouTube resource')
    key = os.environ.get('YOUTUBE_DATA_API_KEY', '').strip()
    if not key:
        raise YouTubeAPIError('not_configured')
    url = 'https://www.googleapis.com/youtube/v3/' + resource + '?' + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={'X-Goog-Api-Key': key, 'Accept': 'application/json'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=12) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024:
            raise ValueError('Response too large')
        data = json.loads(body)
        if not isinstance(data, dict) or 'error' in data:
            raise ValueError('Invalid response')
        return data
    except urllib.error.HTTPError as error:
        try:
            data = json.loads(error.read(65536))
            reasons = {row.get('reason') for row in data.get('error', {}).get('errors', []) if isinstance(row, dict)}
        except Exception:
            reasons = set()
        finally:
            error.close()
        if error.code == 429 or reasons & {'quotaExceeded', 'dailyLimitExceeded', 'dailyLimitExceededUnreg', 'rateLimitExceeded', 'userRateLimitExceeded'}:
            raise YouTubeAPIError('quota_exhausted') from None
        raise YouTubeAPIError('unavailable') from None
    except Exception:
        raise YouTubeAPIError('unavailable') from None


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _date(text):
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Missing timezone')
    return value.astimezone(timezone.utc)


def _compact(text):
    return ''.join(tokens(text))


def _base_tags(context):
    if context.get('hashtags'):
        return context['hashtags'][:3]
    words = [w for w in tokens(context['subject']) if w not in STOP and not w.isdigit()][:5]
    if not words:
        return ['#Video', '#VideoClips', '#VideoShorts']
    tags = list(dict.fromkeys(['#' + ''.join(w.title() for w in words[:3])[:40]] + ['#' + w.title()[:40] for w in words]))
    for suffix in ('Clips', 'Shorts'):
        tags.append(tags[0] + suffix)
    return list(dict.fromkeys(tags))[:3]


def _relevant_title(title, context):
    title = HASHTAG.sub('', title)  # Topic-stuffed hashtags do not make an unrelated title relevant.
    title_words = set(tokens(title))
    if context.get('hashtags'):
        return bool(re.search(r'\b(?:gta[\s_-]*(?:6|vi)|grand[\s_-]*theft[\s_-]*auto[\s_-]*(?:6|vi))\b', title, re.I))
    subject = set(tokens(context['subject'])) - STOP
    return bool(subject) and len(subject & title_words) >= min(2, len(subject))


def _relevant_tag(hashtag, context, scene=''):
    compact = _compact(hashtag)
    if re.search(r'viral|fyp|trending|giveaway|freecash|subscribe', compact):
        return False
    if context.get('hashtags'):
        allowed = {'gta6', 'gtavi', 'grandtheftauto6', 'grandtheftautovi', 'rockstargames', 'rockstar', 'gaming', 'gtashorts'}
        allowed |= {base + suffix for base in ('gta6', 'gtavi', 'grandtheftauto6') for suffix in ('clips', 'shorts', 'gaming')}
    else:
        words = [t for t in tokens(context['subject']) if t not in STOP]
        allowed = {''.join(words[i:i+n]) for i in range(len(words)) for n in range(1, 5)}
        allowed |= {t + suffix for t in list(allowed) for suffix in ('clips', 'shorts')}
    scene_words = tokens(scene)
    allowed |= {''.join(scene_words[i:i+n]) for i in range(len(scene_words)) for n in range(1, 4)
                if all(w not in STOP and len(w) > 2 for w in scene_words[i:i+n])}
    return compact in allowed


def _count(value):
    return int(value) if isinstance(value, str) and re.fullmatch(r'\d{1,15}', value) else None


def _collect(fetch, context, now):
    query = context['subject'] if not context.get('hashtags') else 'GTA 6|Grand Theft Auto VI|Rockstar Games'
    search = fetch('search', {'part': 'snippet', 'type': 'video', 'q': query[:250], 'regionCode': 'US',
                              'publishedAfter': _iso(now - timedelta(days=7)), 'publishedBefore': _iso(now),
                              'videoDuration': 'short', 'order': 'relevance', 'maxResults': 25})
    if not isinstance(search.get('items'), list):
        raise ValueError('Invalid search response')
    ids = []
    for item in search['items'][:25]:
        video_id = item.get('id', {}).get('videoId') if isinstance(item, dict) and isinstance(item.get('id'), dict) else None
        if isinstance(video_id, str) and VIDEO_ID.fullmatch(video_id) and video_id not in ids:
            ids.append(video_id)
    if not ids:
        return []
    details = fetch('videos', {'part': 'snippet,statistics,contentDetails', 'id': ','.join(ids), 'maxResults': 25})
    if not isinstance(details.get('items'), list):
        raise ValueError('Invalid statistics response')
    observations, seen = {}, set()
    for video in details['items'][:25]:
        try:
            video_id = video['id']; snippet = video['snippet']; duration = video['contentDetails']['duration']
            title = snippet['title']
            if not isinstance(title, str) or not _relevant_title(title, context):
                continue
            published = _date(snippet['publishedAt'])
            length = re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?', duration)
            if not length or not timedelta(0) <= now - published <= timedelta(days=7):
                continue
            seconds = sum(float(n or 0) * scale for n, scale in zip(length.groups(), (3600, 60, 1)))
            if not 0 < seconds <= 180 or snippet.get('liveBroadcastContent', 'none') != 'none':
                continue
            if video_id not in ids or video_id in seen:
                continue
            seen.add(video_id)
            statistics = video.get('statistics', {})
            source = {'url': f'https://www.youtube.com/watch?v={video_id}', 'title': title[:200],
                      'published_at': _iso(published), 'views': _count(statistics.get('viewCount')),
                      'likes': _count(statistics.get('likeCount')), 'comments': _count(statistics.get('commentCount'))}
            hashtags = HASHTAG.findall(title[:300] + ' ' + str(snippet.get('description', ''))[:10000])
            for tag in dict.fromkeys(t.casefold() for t in hashtags):
                if re.search(r'viral|fyp|trending|giveaway|freecash|subscribe', tag):
                    continue
                entry = observations.setdefault(tag, {'hashtag': '#' + next(t for t in hashtags if t.casefold() == tag), 'sources': []})
                entry['sources'].append(source)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
    return list(observations.values())


class HashtagResearch:
    def __init__(self, root, fetch=None, clock=None):
        self.root = Path(root)
        self.fetch = fetch or youtube_get
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = threading.RLock()
        self.inflight = set()

    def _read(self, name):
        path = self.root / name
        if self.root.is_symlink() or self.root.parent.is_symlink() or path.is_symlink():
            raise OSError('Invalid research storage')
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}

    def _write(self, name, data):
        self._read(name)  # Refuse a symlink or corrupted ledger rather than reset its safeguards.
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.root / name, data)

    def _topic(self, pack):
        context = source_context(pack['source'])
        key = hashlib.sha256((' '.join(tokens(context['subject'])) + '|US|7|v1').encode()).hexdigest()
        return context, key

    def _valid(self, cache, now):
        return cache and cache.get('status') == 'ready' and _date(cache['expires_at']) > now

    def _view(self, pack, context, cache, now, status=None, ledger=None):
        valid = self._valid(cache, now)
        status = status or ('ready' if valid else 'expired' if cache else 'not_researched')
        observations = cache.get('observations', []) if valid else []
        clips = []
        for clip in pack['clips']:
            scene = clip['details'].get('scene_summary', '')
            available = [o for o in observations if _relevant_tag(o['hashtag'], context, scene)]
            def score(item):
                return (int(_compact(item['hashtag']) in _compact(scene)), len(item['sources']),
                        sum(s['views'] or 0 for s in item['sources']), max(s['published_at'] for s in item['sources']))
            available.sort(key=score, reverse=True)
            by_tag = {_compact(o['hashtag']): o for o in available}
            selected = _base_tags(context)
            for item in available:
                if _compact(item['hashtag']) not in {_compact(t) for t in selected}:
                    selected.append(item['hashtag'])
                if len(selected) == 5:
                    break
            recommendations = []
            for tag in selected:
                observed = by_tag.get(_compact(tag)); sources = observed['sources'] if observed else []
                known_views = [s['views'] for s in sources if s['views'] is not None]
                recommendations.append({'hashtag': tag, 'label': RECENT if sources else EVERGREEN,
                    'researched_at': cache.get('researched_at') if valid else None,
                    'sample_video_count': len(sources) if sources else None,
                    'sample_views': sum(known_views) if known_views else None,
                    'videos_with_view_counts': len(known_views),
                    'sources': sources[:5], 'source_links_shown': min(5, len(sources)),
                    'basis': 'Observed on sampled topical videos; heuristic recent-activity estimate, not a global ranking.' if sources else 'Relevant topic/format suggestion; current usage is unverified.'})
            # Preserve scene prose; replace only standalone hashtag lines after explicit acceptance.
            description = '\n'.join(line for line in clip['details'].get('description', '').splitlines()
                                    if not re.fullmatch(r'\s*(?:#[\w]+\s*)+', line)).rstrip()
            existing = {_compact(h) for h in HASHTAG.findall(description)}
            additions = [t for t in selected if _compact(t) not in existing]
            if additions:
                description += ('\n\n' if description else '') + ' '.join(additions)
            studio = [t.strip() for t in clip['details'].get('tags', '').split(',') if t.strip()]
            for tag in selected:
                if _compact(tag) not in {_compact(t) for t in studio}:
                    studio.append(tag.lstrip('#'))
            changes = {'hashtags': ' '.join(selected), 'description': description, 'tags': ', '.join(studio)}
            human = clip['details'].get('status') == 'user_edited'
            fits = len(description) <= 4500 and len(changes['tags']) <= 500 and len(changes['hashtags']) <= 300
            clips.append({'index': clip['index'], 'recommendations': recommendations, 'changes': changes,
                          'can_apply': not human and fits,
                          'apply_notice': 'Human-edited metadata is protected; copy suggestions manually.' if human else
                          'Proposed fields exceed YouTube limits; edit manually.' if not fits else
                          'Suggestions only. Apply explicitly to change description hashtags and Studio tags.'})
        result = {'status': status, 'message': MESSAGES[status], 'revision': pack['revision'],
                  'subject': context['subject'], 'policy': POLICY, 'caveat': CAVEAT,
                  'researched_at': cache.get('researched_at') if valid else None,
                  'expires_at': cache.get('expires_at') if valid else None,
                  'window_start': cache.get('window_start') if valid else None,
                  'clips': clips, 'daily_searches_used': (ledger or {}).get('daily_count', 0)}
        if status == 'ready' and not any(t['label'] == RECENT for c in clips for t in c['recommendations']):
            result['message'] = 'No relevant recent hashtag evidence found in the sample. Evergreen suggestions are unverified.'
        identity = {'revision': pack['revision'], 'clips': clips, 'expires_at': result['expires_at']}
        result['suggestion_id'] = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return result

    def status(self, pack):
        now = self.clock(); context, key = self._topic(pack)
        if not os.environ.get('YOUTUBE_DATA_API_KEY', '').strip():
            return self._view(pack, context, {}, now, 'not_configured')
        try:
            with self.lock:
                cache = self._read(key + '.json'); ledger = self._read('limits.json')
                day = str(now.astimezone(ZoneInfo('America/Los_Angeles')).date())
                if ledger.get('day') != day:
                    ledger = {**ledger, 'daily_count': 0}
                status = None
                if ledger.get('blocked_until') and _date(ledger['blocked_until']) > now:
                    status = 'quota_exhausted'
                elif cache and cache.get('status') != 'ready' and _date(cache['expires_at']) > now:
                    status = cache['status']
                return self._view(pack, context, cache, now, status, ledger)
        except (OSError, ValueError, KeyError, TypeError):
            return self._view(pack, context, {}, now, 'unavailable')

    def research(self, pack, refresh=False):
        now = self.clock(); context, key = self._topic(pack)
        if not os.environ.get('YOUTUBE_DATA_API_KEY', '').strip():
            return self._view(pack, context, {}, now, 'not_configured')
        if not (set(tokens(context['subject'])) - STOP):
            return self._view(pack, context, {}, now, 'unknown_topic')
        try:
            with self.lock:
                cache = self._read(key + '.json'); ledger = self._read('limits.json')
                day = str(now.astimezone(ZoneInfo('America/Los_Angeles')).date())
                if ledger.get('day') != day:
                    ledger.update(day=day, daily_count=0, refresh={})
                def view(status=None):
                    return self._view(pack, context, cache, now, status, ledger)
                if ledger.get('blocked_until') and _date(ledger['blocked_until']) > now:
                    return view('quota_exhausted')
                if cache and cache.get('status') != 'ready' and _date(cache['expires_at']) > now:
                    return view(cache['status'])
                if key in self.inflight:
                    return view('in_progress')
                if not refresh and self._valid(cache, now):
                    return view()
                last = ledger.get('last', {}).get(key)
                if last and now - _date(last) < timedelta(minutes=15):
                    return view('cooldown')
                job_key = pack['job_id'] + ':' + key
                bucket = ledger.setdefault('refresh' if refresh else 'automatic', {})
                if bucket.get(job_key, 0) >= 2:
                    return view('refresh_limit' if refresh else 'automatic_limit')
                if ledger.get('daily_count', 0) >= 10:
                    return view('daily_limit')
                bucket[job_key] = bucket.get(job_key, 0) + 1
                ledger['daily_count'] = ledger.get('daily_count', 0) + 1
                ledger.setdefault('last', {})[key] = _iso(now)
                self._write('limits.json', ledger)  # Durable reservation before the network; no retries.
                self.inflight.add(key)
            try:
                observations = _collect(self.fetch, context, now)
                cache = {'status': 'ready', 'researched_at': _iso(now), 'expires_at': _iso(now + timedelta(hours=6)),
                         'window_start': _iso(now - timedelta(days=7)), 'observations': observations}
            except Exception as error:
                status = 'quota_exhausted' if isinstance(error, YouTubeAPIError) and str(error) == 'quota_exhausted' else 'unavailable'
                cache = {'status': status, 'expires_at': _iso(now + timedelta(minutes=15)), 'observations': []}
                if status == 'quota_exhausted':
                    with self.lock:
                        ledger = self._read('limits.json')
                        local = now.astimezone(ZoneInfo('America/Los_Angeles'))
                        reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                        ledger['blocked_until'] = _iso(reset)
                        self._write('limits.json', ledger)
            finally:
                with self.lock:
                    self.inflight.discard(key)
            with self.lock:
                self._write(key + '.json', cache)
                return self._view(pack, context, cache, now, cache['status'], self._read('limits.json'))
        except (OSError, ValueError, KeyError, TypeError):
            return self._view(pack, context, {}, now, 'unavailable')
