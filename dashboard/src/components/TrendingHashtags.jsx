import React, { useEffect, useRef, useState } from 'react';
import { getApiUrl } from '../config';

async function readResponse(response) {
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Hashtag research unavailable. Saved details are unchanged.');
    return data;
}

function timestamp(value) {
    return value ? `${new Date(value).toLocaleString('en-US', { timeZone: 'UTC', dateStyle: 'medium', timeStyle: 'short' })} UTC` : 'No live research';
}

export default function TrendingHashtags({ jobId, clipIndex, revision, csrfToken, disabled, onBusyChange, onApplied }) {
    const [research, setResearch] = useState(null);
    const [message, setMessage] = useState('');
    const [busy, setBusy] = useState(false);
    const requestRunning = useRef(false);
    const mounted = useRef(true);
    const endpoint = `/api/generated/${jobId}`;

    useEffect(() => {
        mounted.current = true;
        const controller = new AbortController();
        setResearch(null);
        fetch(getApiUrl(`${endpoint}/hashtags`), { signal: controller.signal }).then(readResponse).then(data => {
            if (!controller.signal.aborted) setResearch(data);
        }).catch(error => { if (!controller.signal.aborted) setMessage(error.message); });
        return () => { mounted.current = false; controller.abort(); };
    }, [endpoint, revision]);

    const suggestion = research?.clips?.find(clip => clip.index === clipIndex);
    const stale = research && research.revision !== revision;
    const protectedEdit = disabled || busy;

    async function act(apply) {
        if (requestRunning.current || protectedEdit || !research) return;
        if (apply && (stale || !suggestion?.can_apply)) return;
        if (apply && !window.confirm('Apply these suggested hashtags to this clip’s hashtag field, description hashtag line and Studio tags? Your title, scene prose, schedule and video stay unchanged. No AI request, upload or publication.')) return;
        requestRunning.current = true;
        setBusy(true);
        onBusyChange(true);
        setMessage('');
        try {
            const path = apply ? `/clips/${clipIndex}/hashtags/apply` : '/hashtags/refresh';
            const data = await readResponse(await fetch(getApiUrl(endpoint + path), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || '' },
                body: JSON.stringify({ revision, ...(apply ? { suggestion_id: research.suggestion_id } : {}) }),
            }));
            if (!mounted.current) return;
            if (apply) {
                onApplied(data);
                setMessage('Accepted hashtag suggestions. Previous revisions retained; reload other open clip panels. Nothing was published.');
            } else {
                setResearch(data);
                setMessage(data.message);
            }
        } catch (error) {
            if (mounted.current) setMessage(error.message);
        } finally {
            requestRunning.current = false;
            if (mounted.current) setBusy(false);
            onBusyChange(false);
        }
    }

    return <section aria-label={`Hashtag research for clip ${clipIndex + 1}`} className="mt-4 border-t border-white/10 pt-3 text-xs">
        <h4 className="font-semibold text-yellow-300">Hashtag research — suggestions only</h4>
        <p className="text-zinc-300 my-2">{research?.message || 'Loading saved hashtag research…'}</p>
        <p className="text-zinc-400 my-2">{research?.caveat || 'No verified trend rankings. Evergreen suggestions have no verified recent-activity evidence.'}</p>
        <p className="text-zinc-400 my-2">API-quota safeguard: six-hour topic cache; one search and at most one statistics request per lookup. Google applies its current quota buckets. Two automatic searches per topic/job; two refreshes per topic/job/Pacific day; 15-minute cooldown; ten searches per Pacific day across this app. No retries or paid providers.</p>
        {research?.policy && <p className="text-zinc-300 my-2">Application searches reserved today: {research.daily_searches_used} / {research.policy.daily_search_limit}.</p>}
        {research?.researched_at && <p className="my-2">Researched: {timestamp(research.researched_at)}. Expires: {timestamp(research.expires_at)}. Window starts: {timestamp(research.window_start)}.</p>}
        {suggestion?.recommendations?.map(tag => <div key={tag.hashtag} className="my-3 rounded border border-white/10 p-2 break-words">
            <p><strong className="text-white">{tag.hashtag}</strong> — {tag.label}</p>
            <p className="text-zinc-400 my-1">{tag.basis}</p>
            {tag.sample_video_count != null && <p>Observed in {tag.sample_video_count} sampled video(s). Cumulative sampled views: {tag.sample_views == null ? 'not public' : tag.sample_views.toLocaleString('en-US')} (counts available for {tag.videos_with_view_counts} video(s)).</p>}
            {tag.sources?.length > 0 && <>
                <p>Supporting links shown: {tag.sources.length} of {tag.sample_video_count}. Research timestamp: {timestamp(tag.researched_at)}.</p>
                <ul className="list-disc pl-5">
                    {tag.sources.filter(source => /^https:\/\/www\.youtube\.com\/watch\?v=[A-Za-z0-9_-]{11}$/.test(source.url)).map(source => <li key={source.url} className="my-2">
                        <a href={source.url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer" className="text-yellow-300 underline inline-block min-h-8">{source.title}</a>
                        <p>Published: {timestamp(source.published_at)}. Views: {source.views == null ? 'not public' : source.views.toLocaleString('en-US')}. Likes: {source.likes == null ? 'not public' : source.likes.toLocaleString('en-US')}. Comments: {source.comments == null ? 'not public' : source.comments.toLocaleString('en-US')}.</p>
                    </li>)}
                </ul>
            </>}
        </div>)}
        {suggestion && <>
            <details className="my-3 rounded border border-white/10 p-2">
                <summary className="cursor-pointer min-h-8">Review proposed description and Studio tags</summary>
                <p className="my-2 whitespace-pre-wrap"><strong>Description:</strong>{'\n'}{suggestion.changes.description}</p>
                <p className="my-2"><strong>Hashtags:</strong> {suggestion.changes.hashtags}</p>
                <p className="my-2"><strong>Studio tags:</strong> {suggestion.changes.tags}</p>
            </details>
            <p className="text-amber-200 my-2">{suggestion.apply_notice}</p>
        </>}
        {disabled && <p className="text-amber-200 my-2">Save or copy unsaved edits before researching or applying suggestions. Existing human-edited fields are protected.</p>}
        {stale && <p role="alert" className="text-amber-200 my-2">Saved details changed. Reload saved details before accepting suggestions.</p>}
        <div className="flex flex-wrap gap-4 [&>button]:min-h-9">
            <button type="button" disabled={protectedEdit || !research || research.status === 'not_configured'} onClick={() => act(false)} className="disabled:opacity-40">{busy ? 'Working…' : 'Refresh Trending Hashtags'}</button>
            <button type="button" disabled={protectedEdit || stale || !suggestion?.can_apply} onClick={() => act(true)} className="text-yellow-300 disabled:opacity-40">Apply suggested hashtags</button>
        </div>
        <p role="status" aria-live="polite" className="text-amber-200 mt-2">{message}</p>
    </section>;
}
