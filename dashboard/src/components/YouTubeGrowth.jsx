import React, {useEffect, useState} from 'react';
import {getApiUrl} from '../config';

const prefix = '/api/youtube-growth';
const field = 'w-full min-w-0 min-h-[44px] rounded-lg border border-white/20 bg-black/30 p-2 text-sm text-zinc-100';
const panel = 'rounded-xl border border-white/15 bg-white/[0.02] p-4 space-y-3 min-w-0';
const button = 'min-h-[44px] rounded-lg border border-white/25 px-3 py-2 text-sm text-white hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline focus-visible:outline-2 focus-visible:outline-yellow-300';
export async function growthRequest(path, payload, csrfToken, signal) {
    const response = await fetch(getApiUrl(prefix + path), {
        ...(payload !== undefined ? {method:'POST', headers:{'Content-Type':'application/json', 'X-CSRF-Token':csrfToken || ''}, body:JSON.stringify(payload)} : {}),
        cache:'no-store', signal,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'YouTube Growth request failed. Saved clips are unchanged.');
    return data;
}
const dateLabel = stamp => stamp ? new Date(stamp * 1000).toLocaleString() : 'Not fetched yet';
const metricLabel = value => value === null || value === undefined ? 'Unavailable (not zero)' : Number(value).toLocaleString(undefined,{maximumFractionDigits:2});

function Retention({report}) {
    const rows = report?.rows || [];
    if (!rows.length) return <p className="text-zinc-400 text-sm">Retention: unavailable or not fetched. {report?.note}</p>;
    const maximum = Math.max(1, ...rows.map(r => r.audienceWatchRatio || 0));
    const points = rows.filter(r => r.audienceWatchRatio !== null).map(r => `${r.elapsedVideoTimeRatio * 300},${100 - r.audienceWatchRatio / maximum * 95}`).join(' ');
    return <div className="space-y-1">
        <svg viewBox="0 0 300 110" className="w-full max-w-md" role="img" aria-label="Reported audience watch ratio by video position">
            <title>Video position from start to end; watch ratio up to {maximum.toFixed(2)}</title>
            <line x1="0" y1="100" x2="300" y2="100" stroke="#888" />
            <polyline fill="none" stroke="#facc15" strokeWidth="2" points={points} />
        </svg>
        <p className="text-xs text-zinc-400">Watch ratio, not stayed-to-watch rate. Replays can exceed 1. Fetched {dateLabel(report.fetched_at)}.</p>
    </div>;
}

function Experiments({data, action, busy}) {
    const [zone,setZone] = useState(data.timezone || 'Asia/Kolkata');
    const [slots,setSlots] = useState(data.slots || ['18:00','21:00']);
    return <section className={panel} aria-label="Schedule experiments">
        <h2 className="font-semibold text-white">Schedule experiments — not automatic scheduling</h2>
        <p className="text-sm text-zinc-300">Choose two sustainable test times. There is no proven Saturday/US recommendation without your channel evidence. Geography does not reveal audience activity by hour.</p>
        <form className="grid sm:grid-cols-3 gap-3" onSubmit={e => {e.preventDefault(); action('/experiment',{timezone:zone,slots});}}>
            <label className="text-sm">IANA timezone<input className={field} value={zone} onChange={e=>setZone(e.target.value)} required maxLength={80}/></label>
            {slots.map((value,i)=><label key={i} className="text-sm">Test slot {i+1}<input className={field} type="time" required value={value} onChange={e=>setSlots(old=>old.map((s,n)=>n===i?e.target.value:s))}/></label>)}
            <button className={button} disabled={busy}>Save experiment settings</button>
        </form>
        <p role="status" className="text-yellow-200">API-based timing comparisons are disabled until the YouTube III.L amendment is accepted. These slots are user-chosen experiments, not performance recommendations.</p>
    </section>;
}

function StudioSupplements({data, action, busy}) {
    const [file,setFile] = useState(null), [columns,setColumns] = useState({video_id:'Video',date:'Date',value:'Stayed to watch (%)'});
    const [metric,setMetric] = useState('stayed_to_watch'), [zone,setZone] = useState(data.timezone || 'Asia/Kolkata');
    const [preview,setPreview] = useState(null), [text,setText] = useState(''), [start,setStart] = useState(''), [end,setEnd] = useState('');
    return <details className={panel}>
        <summary className="cursor-pointer font-semibold text-white">Studio-only supplements</summary>
        <p className="text-sm text-zinc-300">YouTube’s audience-activity heatmap and stayed-to-watch rate are not supplied by these API reports. Enter observations or import a CSV you obtained from Studio. Never infer them from engaged views / views.</p>
        <form className="space-y-3" onSubmit={async e=>{e.preventDefault();if(file && file.size<=2000000){const result=await action('/import/preview',{text:await file.text(),columns,metric,timezone:zone});if(result)setPreview(result);}}}>
            <label className="block text-sm">Studio CSV (UTF-8, at most 2 MB)<input className={field} type="file" accept=".csv,text/csv" onChange={e=>{setFile(e.target.files?.[0]||null);setPreview(null);}}/></label>
            <p className="text-xs text-zinc-400">Map actual header names. Rows need an 11-character video ID, YYYY-MM-DD date and a numeric percentage. Unsupported exports need explicit conversion, not guessed columns. Link every video first.</p>
            <div className="grid sm:grid-cols-3 gap-3">{Object.entries(columns).map(([key,value])=><label className="text-sm" key={key}>{key === 'video_id' ? 'Video ID column' : key === 'date' ? 'Date column' : 'Percentage value column'}<input className={field} value={value} maxLength={100} required onChange={e=>{setColumns({...columns,[key]:e.target.value});setPreview(null);}}/></label>)}</div>
            <label className="block text-sm">CSV metric<select className={field} value={metric} onChange={e=>{setMetric(e.target.value);setPreview(null);}}><option value="stayed_to_watch">Stayed to watch (%) — Studio supplement</option><option value="average_view_percentage">Average percentage viewed — Studio supplement</option></select></label>
            <label className="block text-sm">Supplement IANA timezone<input className={field} value={zone} onChange={e=>{setZone(e.target.value);setPreview(null);}} required/></label>
            {file?.size>2000000 && <p role="alert" className="text-amber-300">File exceeds 2 MB. It has not been uploaded.</p>}
            <button className={button} disabled={busy||!file||file.size>2000000}>Preview Studio CSV</button>
        </form>
        {preview && <div className="space-y-2 text-sm" aria-label="Studio import preview">
            <p>{preview.rows.length} rows. {preview.source}. Timezone: {preview.timezone}.</p>
            {preview.rows.slice(0,10).map((row,i)=><p key={i} className="font-mono break-all">{row.video_id} · {row.date} · {row.metric}: {row.value}</p>)}
            <button className={button} disabled={busy} onClick={async()=>{if(await action('/import/accept',{preview_id:preview.preview_id}))setPreview(null);}}>Accept Studio supplement</button>
        </div>}
        <form className="space-y-2 border-t border-white/10 pt-3" onSubmit={async e=>{e.preventDefault();if(await action('/observation',{text,start,end,timezone:zone}))setText('');}}>
            <label className="block text-sm">Dated Studio audience observations<textarea className={field} value={text} onChange={e=>setText(e.target.value)} maxLength={2000} required rows={3} placeholder="For example: Studio showed most audience activity on Friday 18:00–21:00 in the displayed timezone. This is my observation, not an API heatmap."/></label>
            <div className="grid sm:grid-cols-2 gap-3"><label className="text-sm">Observation period start<input className={field} type="date" value={start} onChange={e=>setStart(e.target.value)} required/></label><label className="text-sm">Observation period end<input className={field} type="date" value={end} onChange={e=>setEnd(e.target.value)} required/></label></div>
            <button className={button} disabled={busy}>Save dated observation</button>
        </form>
        <p className="text-xs text-zinc-400">{data.supplements?.length || 0} accepted supplements. These do not overwrite API metrics or silently change saved upload details.</p>
        {data.supplements?.slice(-5).map((s,i)=><div key={i} className="text-sm border-t border-white/10 pt-2 break-words"><p>{s.source} · entered {dateLabel(s.entered_at)} · {s.timezone}</p><p>{s.text || `${s.rows?.length || 0} CSV rows · ${s.metric}`}</p>{s.period&&<p>{s.period.start}–{s.period.end}</p>}</div>)}
    </details>;
}

function ExistingShortForm({action,busy}) {
    const [url,setUrl]=useState(''),[topic,setTopic]=useState('');
    return <form className="space-y-2 border border-white/15 rounded-lg p-3" onSubmit={async e=>{
        e.preventDefault();
        if(await action('/link-existing',{url,topic})){setUrl('');setTopic('');}
    }}>
        <h3 className="font-semibold text-white">Track existing Short</h3>
        <p className="text-xs text-zinc-400">Already uploaded and the local file is gone? Track an owned public or unlisted video by URL. Ownership is verified; its original local export stays unavailable / unverified. No download, regeneration or upload.</p>
        <label className="block text-sm">Existing published Short URL<input className={field} type="url" required maxLength={1000} value={url} onChange={e=>setUrl(e.target.value)} placeholder="https://www.youtube.com/shorts/…"/></label>
        <label className="block text-sm">Existing Short topic / format<input className={field} required maxLength={80} value={topic} onChange={e=>setTopic(e.target.value)} placeholder="For example: GTA gaming edits"/></label>
        <button className={button} disabled={busy}>Track existing Short (read-only)</button>
    </form>;
}

export default function YouTubeGrowth({csrfToken, onOpen}) {
    const [data,setData] = useState(null), [file,setFile] = useState(null), [authUrl,setAuthUrl] = useState('');
    const [busy,setBusy] = useState(false), [message,setMessage] = useState('');
    useEffect(()=>{
        let disposed=false,timer;const abort=new AbortController();
        const poll=async()=>{
            let delay=30000;
            try{
                const result=await growthRequest('/status',undefined,undefined,abort.signal);
                if(!disposed){setData(result);if(result.state==='connected')setAuthUrl('');}
                if(result.refreshing||['authorizing','confirm_channel'].includes(result.state))delay=2000;
            }catch(error){if(!disposed)setMessage(error.message);}
            if(!disposed)timer=setTimeout(poll,delay);
        };
        poll();return()=>{disposed=true;abort.abort();clearTimeout(timer);};
    },[data?.state, data?.refreshing]);
    async function action(path,payload={}) {
        setBusy(true);setMessage('');
        try{
            const result=await growthRequest(path,payload,csrfToken);
            if(result.state)setData(result);
            setMessage(path.includes('preview') ? 'Preview only. Nothing was applied.' : 'Saved locally. Nothing was published or scheduled.');
            return result;
        }catch(error){setMessage(error.message);return null;}
        finally{setBusy(false);}
    }
    async function connect() {
        if(!file||file.size>16300)return;
        try{
            const client_config=JSON.parse(await file.text());
            const result=await action('/connect',{client_config});
            if(result){setAuthUrl(result.authorization_url);setData(await growthRequest('/status'));}
        }catch{setMessage('Choose a valid Google Desktop-app OAuth client JSON. Its contents are not saved in the browser.');}
    }
    const connected=data?.state==='connected';
    return <div className="h-full overflow-y-auto p-4 sm:p-6 text-zinc-200">
        <div className="max-w-5xl mx-auto space-y-5 pb-10 min-w-0">
            <div><h1 className="text-2xl font-bold text-white">YouTube Growth</h1><p className="text-sm text-zinc-400 mt-2">Read-only analytics, evidence reviews and sustainable posting experiments. No Gemini key needed. No uploading, channel editing or guaranteed views.</p></div>
            <p role="status" aria-live="polite" className="text-sm text-yellow-200 break-words">{message || data?.notice || (!data ? 'Loading local connection status…' : '')}</p>
            <section className={panel} aria-label="YouTube channel connection">
                <h2 className="font-semibold text-white">1. Connect your YouTube channel</h2>
                <a className="inline-block underline text-yellow-200 py-2 text-sm" href={getApiUrl(prefix+'/setup')} target="_blank" rel="noopener">Read the step-by-step connection guide</a>
                {!connected && !['authorizing','confirm_channel','authorizing_other_session'].includes(data?.state) && <>
                    <p className="text-sm">Create a Google Cloud Desktop OAuth client and enable YouTube Data API v3 plus YouTube Analytics API. Select its JSON here. The two permissions are read-only; tokens stay in the OS keyring, not output folders or browser storage.</p>
                    <label className="block text-sm">Google Desktop OAuth client JSON<input className={field} type="file" accept=".json,application/json" onChange={e=>setFile(e.target.files?.[0]||null)}/></label>
                    {file?.size>16300&&<p role="alert" className="text-amber-300">Client JSON exceeds the 16 KB input limit.</p>}
                    <button type="button" className={button} disabled={busy||!file||file.size>16300||data?.state==='reconnect_required'} onClick={connect}>Connect YouTube</button>
                </>}
                {authUrl && data?.state==='authorizing' && <a href={authUrl} target="_blank" rel="noopener noreferrer" className="inline-block rounded-lg bg-yellow-300 px-4 py-2 text-black font-semibold">Open Google sign-in</a>}
                {data?.state==='authorizing'&&<p className="text-sm">Finish consent in Google’s tab, then return here. Sign-in expires after five minutes.</p>}
                {data?.state==='confirm_channel'&&<div className="space-y-2"><p>2. Confirm the correct channel (including the intended Brand Account):</p>{data.channels.map(c=><button type="button" key={c.id} className={button+' block max-w-full text-left break-words'} disabled={busy} onClick={async()=>{const r=await action('/confirm',{channel_id:c.id});if(r){setAuthUrl('');setData(await growthRequest('/status'));}}}>Confirm {c.title} · {c.id}</button>)}</div>}
                {['authorizing','confirm_channel'].includes(data?.state)&&<button className={button} disabled={busy} onClick={async()=>{if(await action('/cancel'))setAuthUrl('');}}>Cancel sign-in</button>}
                {connected&&<div className="space-y-2"><p className="font-semibold break-words">Connected read-only: {data.channel.title}</p><p className="font-mono text-xs break-all">Channel ID: {data.channel.id}</p><p className="text-sm">Automatic refresh runs every six hours while the backend is running. The Mac/app being off stops refresh. Manual refresh has a 15-minute cooldown.</p></div>}
                {(connected||data?.channel)&&<button className={button} disabled={busy} onClick={async()=>{if(window.confirm('Disconnect read-only YouTube access and delete cached Growth API data and manager analytics? Automatic recollection will pause. Saved videos and original local upload attempts will not change.'))await action('/disconnect');}}>Disconnect YouTube</button>}
                <p className="text-xs text-zinc-400">No upload, edit, delete, revenue or scheduling permissions. Google may require consent again after a testing-mode refresh token expires. A native unlocked keyring is required; there is no plaintext fallback.</p>
            </section>
            {connected&&<>
                <section className={panel} aria-label="Automatic analytics">
                    <h2 className="font-semibold text-white">2. Actual audience and performance data</h2>
                    <p className="text-sm">Last successful refresh: {dateLabel(data.last_success)}. {data.quota?.attempts || 0}/200 local analytics-related requests in the recorded Pacific day. This is not Google’s project-wide quota.</p>
                    <button className={button} disabled={busy||data.refreshing||Date.now()/1000<data.next_allowed_refresh} onClick={()=>action('/refresh')}>{data.refreshing?'Refreshing…':'Refresh analytics'}</button>
                    {data.error&&<p role="alert" className="text-amber-300 text-sm">{data.error} Previously cached data may be stale.</p>}
                    <p className="text-xs text-zinc-400">Lookback: at most 90 days. Recent days are conservatively delayed; each report shows its requested period, not an invented exact-first-24-hours count. Missing/suppressed/delayed values are not zero.</p>
                    <details><summary className="cursor-pointer text-sm">Metric definitions and unavailable Studio metrics</summary><dl className="text-xs space-y-2 mt-2">{Object.entries(data.metric_definitions||{}).map(([k,v])=><div key={k}><dt className="font-semibold">{k}</dt><dd>{v}</dd></div>)}</dl><p className="text-xs mt-2">Stayed-to-watch and audience-activity heatmaps require Studio supplements. Engaged views / views is not a valid stayed-to-watch estimate.</p></details>
                    {!data.geography?.rows?.length&&<p className="text-sm text-zinc-400">Geography: unavailable or not fetched. No returned rows are not a zero audience.</p>}
                    {!!data.geography?.rows?.length&&<div className="text-sm space-y-1"><h3 className="font-medium">Channel geography — first ten returned countries, not hourly activity</h3><p>{data.geography.period.start}–{data.geography.period.end} · Pacific reporting days</p>{data.geography.rows.slice(0,10).map(r=><p key={r.country}>{r.country}: {metricLabel(r.views)} views · {metricLabel(r.engagedViews)} engaged views</p>)}</div>}
                </section>
                <section className={panel} aria-label="Linked published Shorts">
                    <h2 className="font-semibold text-white">3. Linked published Shorts</h2>
                    <p className="text-sm">To link an exact saved export, open its current results or a live highlight’s Review in OpenShorts, then Evidence review &amp; channel tracking. Otherwise use the URL-only form below. We never guess which render you published.</p>
                    <ExistingShortForm action={action} busy={busy}/>
                    {!data.links.length&&<p className="text-zinc-400 text-sm">No published Shorts linked yet.</p>}
                    {data.links.map(link=><article key={link.video_id} className="border-t border-white/15 pt-4 space-y-2 min-w-0">
                        <h3 className="font-semibold break-words">{link.title}</h3><p className="text-xs text-zinc-400 break-all">{link.video_id} · {link.topic} · {link.duration}s · {link.classification}</p>
                        <p className="text-xs text-zinc-400">Published {link.published_at}.</p>
                        <p className="text-xs text-zinc-400">{link.provenance==='published_video_only'?'Local export unavailable / unverified. Tracking this published video only.':link.tracking_previous_export?'Tracking a previously exported version.':'Tracking the linked export.'}</p>
                        {link.analytics ? <><p className="text-xs text-zinc-400">{link.analytics.period.start}–{link.analytics.period.end}, Pacific · fetched {dateLabel(link.analytics.fetched_at)}. End date is requested, not guaranteed available-through.</p><dl className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-sm">{Object.entries(link.analytics.metrics).map(([k,v])=><div key={k} className="min-w-0"><dt className="text-zinc-400 break-words">{k}</dt><dd>{metricLabel(v)}</dd></div>)}</dl></> : <p className="text-sm text-zinc-400">Metrics not fetched yet. Refresh when available.</p>}
                        <Retention report={link.retention}/>
                        {link.comparison&&<p className="text-xs text-zinc-400">First-week comparison: {link.comparison.complete_days?'seven returned Pacific reporting-day rows; still revisable':'insufficient/missing or ineligible reporting-day evidence'}. {link.comparison.period?.start}–{link.comparison.period?.end}. Fetched {dateLabel(link.comparison.fetched_at)}. {link.comparison.note}</p>}
                        <div className="flex flex-wrap gap-2">{link.job_id&&<button className={button} onClick={()=>onOpen?.(link.job_id)}>Review linked clip in OpenShorts</button>}<a className={button} href={`https://www.youtube.com/watch?v=${encodeURIComponent(link.video_id)}`} target="_blank" rel="noopener noreferrer">View YouTube video</a><button className={button} disabled={busy} onClick={()=>{if(window.confirm('Remove this analytics link only? Saved media remains unchanged.'))action('/unlink',{video_id:link.video_id});}}>Unlink analytics</button></div>
                    </article>)}
                </section>
                <Experiments key={[data.channel.id,data.timezone,...(data.slots||[])].join(':')} data={data} action={action} busy={busy}/>
                <StudioSupplements data={data} action={action} busy={busy}/>
            </>}
            <details className={panel}><summary className="cursor-pointer text-sm">Private cache controls</summary><p className="text-sm">Disconnecting or detected revocation deletes cached Growth API data and manager analytics. Clearing also removes Growth links, experiments and Studio supplements, and pauses automatic recollection until an explicit refresh. Saved clips, original local upload attempts, duplicate protections, credentials and quota ledgers remain. This deletes local data only; YouTube videos and schedules are unchanged. Authorized statistics can remain beyond 30 days only with current authorization and video-existence checks; other API metadata expires or refreshes within 30 days.</p><button className={button} disabled={busy||data?.refreshing} onClick={()=>{if(window.confirm('Clear all private growth caches and Studio supplements? Saved clips and upload details will remain.'))action('/cache/clear');}}>Clear cached growth data</button></details>
        </div>
    </div>;
}
