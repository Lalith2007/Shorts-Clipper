import React, { useEffect, useRef, useState } from 'react';
import { getApiUrl } from '../config';
import TrendingHashtags from './TrendingHashtags';

const FIELDS = [
    ['title', 'YouTube title', 100, 2],
    ['description', 'YouTube description', 4500, 4],
    ['hashtags', 'Hashtags (3–5 suggested topics)', 300, 2],
    ['tags', 'YouTube Studio tags (comma-separated)', 500, 2],
    ['publishing_recommendation', 'Publishing recommendation (experimental)', 2000, 6],
];

async function readResponse(response) {
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Unable to save publishing details.');
    return data;
}

export default function PublishingDetails({ jobId, clipIndex, csrfToken }) {
    const [pack, setPack] = useState(null);
    const [values, setValues] = useState(null);
    const [message, setMessage] = useState('');
    const [busy, setBusy] = useState(false);
    const [preview, setPreview] = useState(null);
    const previewRequest = useRef(false);
    const baseline = useRef(null);
    const endpoint = `/api/generated/${jobId}`;

    useEffect(() => {
        let cancelled = false;
        fetch(getApiUrl(endpoint)).then(readResponse).then(data => {
            if (cancelled) return;
            const details = data.clips.find(c => c.index === clipIndex)?.details;
            baseline.current = details;
            setPack(data);
            setValues(details || null);
        }).catch(() => { if (!cancelled) setMessage('Publishing pack unavailable. Finished clips remain downloadable.'); });
        return () => { cancelled = true; };
    }, [endpoint, clipIndex]);

    async function reload() {
        try {
            const data = await readResponse(await fetch(getApiUrl(endpoint)));
            const details = data.clips.find(c => c.index === clipIndex)?.details;
            baseline.current = details;
            setPack(data);
            setValues(details);
            setPreview(null);
            setMessage('Reloaded saved details.');
        } catch (error) { setMessage(error.message); }
    }

    async function save() {
        setBusy(true);
        try {
            // Other clips may have been saved meanwhile; never silently overwrite this clip's edits.
            const latest = await readResponse(await fetch(getApiUrl(endpoint)));
            const current = latest.clips.find(c => c.index === clipIndex)?.details;
            if (JSON.stringify(current) !== JSON.stringify(baseline.current)) {
                throw new Error('This clip changed elsewhere. Copy your edits, then Reload saved details.');
            }
            const changes = Object.fromEntries(FIELDS.map(([key]) => [key, values[key] || '']));
            const data = await readResponse(await fetch(getApiUrl(`${endpoint}/clips/${clipIndex}/details`), {
                method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || '' },
                body: JSON.stringify({ revision: latest.revision, changes }),
            }));
            const details = data.clips.find(c => c.index === clipIndex).details;
            baseline.current = details;
            setValues(details);
            setPack(data);
            setPreview(null);
            setMessage('Saved to your publishing pack. Previous revisions retained.');
        } catch (error) { setMessage(error.message); }
        finally { setBusy(false); }
    }

    async function generatePreview(mode) {
        if (previewRequest.current || busy) return;
        if (JSON.stringify(values) !== JSON.stringify(baseline.current)) {
            setMessage('Save or copy your unsaved edits before generating a preview. Human-edited clips are skipped.');
            return;
        }
        if (mode === 'paid' && !window.confirm('Send ONE new paid Gemini request for this pack? It may incur a charge, even on failure. No automatic retry. Results are a preview only; human edits, videos and schedules are preserved.')) return;
        previewRequest.current = true;
        setBusy(true);
        setPreview(null);
        try {
            const data = await readResponse(await fetch(getApiUrl(`${endpoint}/metadata/preview`), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || '' },
                body: JSON.stringify({ revision: pack.revision, mode,
                    ...(mode === 'paid' ? { confirmed_paid: true, request_id: crypto.randomUUID().replaceAll('-', '') } : {}) }),
            }));
            setPreview(data);
            setMessage('Preview ready. Saved details are unchanged. Review every proposed clip before applying.');
        } catch (error) { setMessage(error.message); }
        finally { setBusy(false); previewRequest.current = false; }
    }

    async function applyPreview() {
        if (busy || !preview) return;
        setBusy(true);
        try {
            const data = await readResponse(await fetch(getApiUrl(`${endpoint}/metadata/apply`), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || '' },
                body: JSON.stringify({ revision: preview.revision, preview_id: preview.id }),
            }));
            const details = data.clips.find(c => c.index === clipIndex)?.details;
            baseline.current = details;
            setValues(details);
            setPack(data);
            setPreview(null);
            setMessage('Applied reviewed preview. Human edits, videos, schedules and previous revisions retained. Reload other open clip panels.');
        } catch (error) { setMessage(error.message); }
        finally { setBusy(false); }
    }

    async function copy(value) {
        try { await navigator.clipboard.writeText(value || ''); setMessage('Copied.'); }
        catch { setMessage('Clipboard unavailable. Select the field text and copy it manually.'); }
    }

    async function openFolder() {
        try {
            await readResponse(await fetch(getApiUrl(`${endpoint}/open-folder`), {
                method: 'POST', headers: { 'X-CSRF-Token': csrfToken || '' },
            }));
            setMessage('Requested the local file manager.');
        } catch (error) { setMessage(error.message); }
    }

    return (
        <details className="mt-4 border border-white/10 rounded-lg p-3" open>
            <summary className="cursor-pointer font-semibold text-sm text-yellow-300">YouTube publishing details</summary>
            <p className="text-xs text-zinc-400 my-2">Review against this clip. Hashtag popularity is unverified. Posting times are local experiments, not proven optimal hours. Nothing is published or scheduled.</p>
            {values && <>
                {values.status === 'needs_review' && <p role="alert" className="text-sm text-amber-300">Metadata needs manual review. Your video is preserved.</p>}
                {FIELDS.map(([key, label, maxLength, rows]) => (
                    <div key={key} className="my-3">
                        <div className="flex items-center justify-between gap-2 mb-1">
                            <label htmlFor={`publishing-${jobId}-${clipIndex}-${key}`} className="text-xs text-zinc-300">{label}</label>
                            <button type="button" onClick={() => copy(values[key])} className="text-xs text-yellow-300 min-h-6 min-w-6 px-1" aria-label={`Copy ${label}`}>Copy</button>
                        </div>
                        <textarea id={`publishing-${jobId}-${clipIndex}-${key}`} value={values[key] || ''} maxLength={maxLength} rows={rows}
                            disabled={busy}
                            onChange={e => { setValues({ ...values, [key]: e.target.value }); setPreview(null); }}
                            className="w-full bg-black/40 border border-white/10 rounded p-2 text-sm text-white resize-y" />
                    </div>
                ))}
                <p className="text-xs text-zinc-400 mb-2">{values.notice}</p>
                <div className="flex flex-wrap gap-3 text-xs [&>button]:min-h-8 [&>a]:min-h-8 [&>a]:inline-flex [&>a]:items-center">
                    <button type="button" onClick={save} disabled={busy} className="text-yellow-300 disabled:opacity-40">{busy ? 'Saving…' : 'Save details'}</button>
                    <button type="button" onClick={() => {
                        const description = values.description || '';
                        const existing = new Set((description.match(/#[\p{L}\p{N}_]+/gu) || []).map(tag => tag.toLowerCase()));
                        const missing = (values.hashtags || '').split(/\s+/).filter(tag => tag && !existing.has(tag.toLowerCase()));
                        copy([description, missing.join(' ')].filter(Boolean).join('\n\n'));
                    }}>Copy description + hashtags</button>
                    <button type="button" onClick={reload} disabled={busy}>Reload saved details</button>
                    <a href={getApiUrl(`${endpoint}/details.txt`)} download="YOUTUBE_UPLOAD_DETAILS.txt">Download upload details (.txt)</a>
                    <button type="button" onClick={openFolder}>Open generated folder</button>
                </div>
                <TrendingHashtags jobId={jobId} clipIndex={clipIndex} revision={pack.revision} csrfToken={csrfToken}
                    disabled={busy || JSON.stringify(values) !== JSON.stringify(baseline.current)} onBusyChange={setBusy}
                    onApplied={data => {
                        const details = data.clips.find(c => c.index === clipIndex)?.details;
                        baseline.current = details;
                        setValues(details);
                        setPack(data);
                        setPreview(null);
                    }} />
                <div className="mt-4 border-t border-white/10 pt-3 text-xs">
                    <p className="text-zinc-400 mb-2">Regenerate this pack’s drafts, not its videos. Human-edited clips are skipped. Preview first; apply separately.</p>
                    <div className="flex flex-wrap gap-3 [&>button]:min-h-9">
                        <button type="button" disabled={busy} onClick={() => generatePreview('saved_evidence')}>Preview from saved evidence (free)</button>
                        <button type="button" disabled={busy} onClick={() => generatePreview('paid')}>New AI preview (1 paid request…)</button>
                    </div>
                    {preview && <section aria-label="Publishing metadata preview" className="mt-3 border border-yellow-300/30 rounded p-3">
                        <h4 className="font-semibold text-yellow-300">Preview only — not saved</h4>
                        <p>{preview.notice}</p>
                        {preview.skipped_human_edits?.length > 0 && <p>Human-edited clips skipped: {preview.skipped_human_edits.map(i => i + 1).join(', ')}</p>}
                        {preview.clips.map(row => <div key={row.index} className="my-3 border-t border-white/10 pt-2">
                            <h5 className="font-semibold">Clip {row.index + 1} — {row.details.status}</h5>
                            {FIELDS.filter(([key]) => key !== 'publishing_recommendation').map(([key, label]) => (
                                <p key={key} className="my-2 whitespace-pre-wrap break-words"><strong>{label}: </strong>{row.details[key]}</p>
                            ))}
                            <p className="text-amber-200">{row.details.notice}</p>
                        </div>)}
                        <div className="flex gap-4 [&>button]:min-h-9">
                            <button type="button" disabled={busy || !preview.clips.length} onClick={applyPreview}>Apply reviewed preview to pack</button>
                            <button type="button" disabled={busy} onClick={() => setPreview(null)}>Discard preview</button>
                        </div>
                    </section>}
                </div>
                <p className="text-xs text-zinc-500 mt-2 break-all">{pack?.folder}</p>
                {pack?.warnings?.map((warning, i) => <p key={i} className="text-xs text-amber-300">{warning}</p>)}
            </>}
            <p role="status" aria-live="polite" className="text-xs text-amber-200 mt-2">{message}</p>
        </details>
    );
}
