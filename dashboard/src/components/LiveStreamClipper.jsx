import { useEffect, useState } from 'react';
import { getApiUrl } from '../config';

const defaults = { buffer_bytes: 512000000, saved_bytes: 1000000000, scratch_bytes: 1000000000,
    reserve_bytes: 2000000000, history_seconds: 120, chunk_seconds: 5, pre_seconds: 25, post_seconds: 30,
    latency_seconds: 0, duration_seconds: 21600, wait_offline_seconds: 0 };
const mb = value => `${((value || 0) / 1000000).toFixed(1)} MB`;
const clock = seconds => `${Math.floor((seconds || 0) / 60)}m ${Math.floor((seconds || 0) % 60)}s`;
const terminal = ['idle', 'stopped', 'ended', 'failed', 'interrupted'];

export default function LiveStreamClipper({ csrfToken, onOpen }) {
    const [state, setState] = useState(null);
    const [url, setUrl] = useState('');
    const [permission, setPermission] = useState(false);
    const [limits, setLimits] = useState(defaults);
    const [quality, setQuality] = useState('best');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');
    useEffect(() => {
        const controller = new AbortController();
        let timer;
        const poll = async () => {
            try {
                const response = await fetch(getApiUrl('/api/live'), { signal: controller.signal });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Live monitoring unavailable. Backend may need to load the new code.');
                setState(data);
            } catch (failure) { if (!controller.signal.aborted) setError(failure.message); }
            if (!controller.signal.aborted) timer = setTimeout(poll, 2000);
        };
        poll();
        return () => { controller.abort(); clearTimeout(timer); };
    }, []);
    const active = state && !terminal.includes(state.status);
    const mutate = async action => {
        setBusy(true); setError('');
        try {
            const response = await fetch(getApiUrl(`/api/live/${action}`), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || '' },
                ...(action === 'start' ? { body: JSON.stringify({ url, permission_confirmed: permission, limits, quality }) } : {}),
            });
            const data = await response.json();
            if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the stream URL, permission confirmation and storage settings.');
            setState(data);
        } catch (failure) { setError(failure.message); }
        finally { setBusy(false); }
    };
    const openReview = async id => {
        try { await onOpen(id); }
        catch (failure) { setError(failure.message || 'Unable to open this review pack.'); }
    };
    const update = (key, value) => setLimits(previous => ({ ...previous, [key]: value }));
    const graph = state?.graph || [];
    const maximum = Math.max(1, ...graph.map(row => row.count));
    const storage = state?.storage;
    return <section className="max-w-5xl mx-auto space-y-6 text-zinc-200 min-w-0" aria-labelledby="live-heading">
        <header><h2 id="live-heading" className="text-2xl font-bold text-white">Live Stream Clipper</h2>
            <p className="text-sm text-zinc-400 mt-2">Temporary rolling history only. Selected highlights become review drafts. No Gemini key, full-stream recording or automatic publishing.</p></header>
        <div className="rounded-2xl border border-white/10 p-4 sm:p-6 space-y-4 bg-white/[0.02]">
            <label className="block text-sm">Stream URL
                <input className="block w-full min-w-0 rounded-lg p-3 mt-2 bg-black/30 border border-white/15" type="url" value={url} disabled={active || busy}
                    onChange={event => setUrl(event.target.value)} placeholder="https://www.twitch.tv/channel or YouTube live/watch URL" aria-describedby="live-access" /></label>
            <p id="live-access" className="text-xs text-zinc-400">Use an authorized HTTPS feed. Twitch chat needs local OAuth permissions; YouTube chat needs the backend API key. No account secrets are entered here.</p>
            {state?.credentials && <p className="text-xs text-zinc-400">Backend chat: YouTube {state.credentials.youtube_configured ? 'configured' : 'not configured'} · Twitch {state.credentials.twitch_configured ? 'configured' : 'not configured'}. Configuration is not proof of authorization.</p>}
            <label className="flex items-start gap-3 text-sm"><input type="checkbox" className="mt-1" checked={permission} disabled={active || busy} onChange={event => setPermission(event.target.checked)} />
                I own this stream or have permission to record and repurpose it</label>
            <details className="text-sm"><summary className="cursor-pointer">Storage, timing and monitoring quality</summary>
                <fieldset disabled={active || busy} className="grid sm:grid-cols-2 gap-4 mt-4">
                    {[
                        ['buffer_bytes', 'Rolling buffer ceiling (MB)', 1, 4000, 1000000],
                        ['saved_bytes', 'Saved highlights ceiling (MB)', 1, 20000, 1000000],
                        ['scratch_bytes', 'Processing ceiling (MB)', 1, 10000, 1000000],
                        ['reserve_bytes', 'Minimum free disk reserve (MB)', 2000, 20000, 1000000],
                        ['history_seconds', 'Recent history (seconds)', 90, 120, 1],
                        ['pre_seconds', 'Before reaction (seconds)', 20, 30, 1],
                        ['post_seconds', 'After reaction (seconds)', 20, 40, 1],
                        ['latency_seconds', 'Reaction delay offset (seconds)', -60, 60, 1],
                        ['duration_seconds', 'Maximum monitoring (minutes)', 1, 360, 60],
                        ['wait_offline_seconds', 'Wait for offline stream (minutes)', 0, 30, 60],
                    ].map(([key, label, min, max, scale]) => <label key={key}>{label}<input type="number" min={min} max={max} step={key === 'latency_seconds' ? '0.5' : '1'}
                        value={limits[key] / scale} onChange={event => update(key, Number(event.target.value) * scale)} className="block w-full rounded-lg p-2 mt-1 bg-zinc-900 border border-white/15" /></label>)}
                    <label>Monitoring stream quality<select value={quality} onChange={event => setQuality(event.target.value)} className="block w-full bg-zinc-900 p-2 rounded-lg mt-1">
                        <option value="best">Highest available original (no silent fallback)</option>
                        {(state?.qualities || []).map(name => <option key={name} value={name}>{name} — explicit lower-quality choice</option>)}
                    </select></label>
                </fieldset>
                <p className="text-xs text-zinc-400 mt-3">Ceilings do not preallocate disk. Positive delay shifts selection earlier. Exact chat/video latency is not guaranteed. A high-bitrate feed may not fit: change quality or storage explicitly before restarting.</p>
            </details>
            <div className="flex flex-wrap gap-3"><button type="button" disabled={!state || active || busy || !permission || !url || !csrfToken} onClick={() => mutate('start')}
                className="rounded-lg bg-primary text-black font-semibold px-4 py-3 disabled:opacity-40">Start Monitoring</button>
                <button type="button" disabled={!active || busy || !csrfToken} onClick={() => mutate('stop')} className="rounded-lg border border-white/20 px-4 py-3 disabled:opacity-40">Stop Monitoring</button></div>
            {error && <p role="alert" className="text-red-300 text-sm break-words">{error}</p>}
        </div>
        <div role="status" className="rounded-xl border border-white/10 p-4 text-sm">
            <p><strong>{state?.status || 'Loading local status'}</strong> · Chat: {state?.chat_status || 'not connected'} · Monitoring: {clock(state?.monitoring_seconds)}</p>
            <p className="text-zinc-400 mt-2 break-words">{state?.notice}</p>
            {state?.media && <p className="mt-2">Original feed: {state.media.width} × {state.media.height} · {Number(state.media.fps).toFixed(2)} FPS · {state.media.codec}. No automatic enhancement.</p>}
            {state?.youtube_quota && <p className="mt-2">YouTube local daily budget: {state.youtube_quota.remaining_chat_calls} / {state.youtube_quota.chat_limit} chat requests remaining (Pacific day). {state.youtube_estimated_minutes_remaining != null ? `About ${state.youtube_estimated_minutes_remaining} minutes at the current server polling interval; available platform quota may end sooner.` : 'At a 5-second server interval, 1,000 calls cover about 83 minutes—not six hours. Other API usage also consumes quota.'}</p>}
            {state?.bitrate > 0 && <p className="mt-2">Measured feed: {(state.bitrate / 1000000).toFixed(2)} Mb/s. Estimated rolling need: {mb(state.required_buffer_bytes)}.</p>}
        </div>
        {storage && <dl className="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
            {[['Rolling buffer', `${mb(storage.buffer_bytes)} / ${mb(storage.limits.buffer_bytes)} · ${state.buffered_seconds || 0}s`],
                ['Available disk', mb(storage.free_bytes)], ['Saved highlights', `${state.saved_count || 0} · ${mb(storage.saved_bytes)} / ${mb(storage.limits.saved_bytes)}`],
                ['Processing files', `${mb(storage.scratch_bytes)} / ${mb(storage.limits.scratch_bytes)}`]].map(([label, value]) => <div key={label} className="rounded-xl border border-white/10 p-3 min-w-0"><dt className="text-zinc-400">{label}</dt><dd className="mt-2 break-words">{value}</dd></div>)}
        </dl>}
        <section aria-labelledby="live-activity"><h3 id="live-activity" className="font-semibold">Chat activity · 10-second windows</h3>
            <svg role="img" aria-label={`Chat activity: ${graph.length} recent windows, ${graph.filter(row => row.spike).length} detected spikes`} viewBox="0 0 720 120" className="w-full h-32 mt-3 rounded-lg bg-black/20">
                {graph.map((row, index) => <rect key={row.seconds} x={index * 720 / Math.max(graph.length, 1)} y={120 - 110 * row.count / maximum} width={Math.max(1, 720 / Math.max(graph.length, 1) - 1)} height={110 * row.count / maximum} fill={row.spike ? '#fbbf24' : '#60a5fa'} />)}
            </svg><p className="text-xs text-zinc-400">{graph.at(-1)?.count || 0} accepted messages in the latest window; {graph.at(-1)?.suppressed || 0} duplicate/spam/capped events suppressed. {graph.at(-1)?.saturated ? 'Traffic saturated this window; spike confidence was suppressed. ' : ''}Spikes use a rolling baseline after warmup; signal confidence does not prove entertainment.</p></section>
        <section aria-labelledby="live-highlights"><h3 id="live-highlights" className="font-semibold">Detected highlights</h3>
            {!state?.highlights?.length && <p className="mt-3 text-sm text-zinc-400">No highlights yet. Only newly recorded footage can be selected.</p>}
            <div className="grid md:grid-cols-2 gap-4 mt-3">{[...(state?.highlights || [])].sort((a, b) => b.score - a.score).map(row => <article key={row.id} className="rounded-xl border border-white/10 p-4 space-y-3 min-w-0">
                <h4 className="font-medium">{clock(row.start)}–{clock(row.end)} · {row.status}</h4>
                {row.session_id && row.session_id !== state.id && <p className="text-xs text-zinc-400">From a previous monitoring session</p>}
                {row.actual_start != null && row.actual_start < row.start - 0.05 && <p className="text-xs text-zinc-400">Original source starts at {clock(row.actual_start)} on a preceding keyframe to preserve pre-roll.</p>}
                <p className="text-sm">Signal confidence: {Math.round(row.confidence * 100)}% · normalized score {row.score}</p>
                {row.missing_preroll && <p className="text-amber-300 text-sm">Some pre-reaction footage predates monitoring and is unavailable.</p>}
                <p className="text-xs text-zinc-400 break-words">{row.notice}</p>
                {row.source_file && <><video controls preload="none" className="w-full max-h-64" src={getApiUrl(`/api/live/highlights/${row.source_file}`)} aria-label="Original selected highlight preview" />
                    <a className="inline-block underline text-sm" download href={getApiUrl(`/api/live/highlights/${row.source_file}`)}>Download original highlight</a></>}
                {row.job_id && <button type="button" className="block rounded-lg border border-primary/40 text-primary px-3 py-2 text-sm" onClick={() => openReview(row.job_id)}>Review in OpenShorts</button>}
            </article>)}</div>
        </section>
    </section>;
}
