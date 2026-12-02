import React, {useEffect, useState} from 'react';
import {getApiUrl} from '../config';
import {writeChannelManager} from '../lib/writeChannelManager';

const field='w-full min-h-[44px] bg-zinc-950 border border-white/20 rounded-lg p-2 text-sm';
const button='min-h-[44px] rounded-lg border border-white/20 px-4 py-2 text-sm disabled:opacity-40 focus-visible:outline focus-visible:outline-blue-400';

export default function ChannelManagerPanel({channel}) {
  const [data,setData]=useState(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);
  const [cleanup,setCleanup]=useState(false),[delay,setDelay]=useState(15),[resume,setResume]=useState('');
  const [count,setCount]=useState(1),[horizon,setHorizon]=useState(3),[analytics,setAnalytics]=useState(false),[consent,setConsent]=useState(false),[phrase,setPhrase]=useState('');
  const expected='AUTO-PUBLISH FUTURE AUTHORIZED JOBS TO '+(channel?.id || '');
  useEffect(()=>{
    const abort=new AbortController();let timer,stopped=false;
    async function poll(){
      try{const r=await fetch(getApiUrl('/api/youtube-publisher/manager'),{signal:abort.signal,cache:'no-store'});if(!r.ok)throw new Error('Channel manager backend unavailable. Existing manual publisher remains available.');const d=await r.json();if(!stopped)setData(d);}
      catch(e){if(!stopped)setError(e.message);}
      if(!stopped)timer=setTimeout(poll,10000);
    }
    poll();return()=>{stopped=true;abort.abort();clearTimeout(timer);};
  },[]);
  async function action(path,body){
    setBusy(true);setError('');
    try{setData(await writeChannelManager(path,body));setPhrase('');setConsent(false);setResume('');}
    catch(e){setError(e.message);}finally{setBusy(false);}
  }
  const policy=data?.policy;
  const canResume=channel?.id && channel.id===policy?.channel_id;
  const resumePhrase='RESUME '+policy?.channel_id;
  return <section aria-label="YouTube channel manager" className="rounded-2xl border border-blue-400/20 p-4 sm:p-6 space-y-4 min-w-0">
    <div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="text-xl font-semibold">YouTube Channel Manager</h2><p className="text-sm text-zinc-400 mt-1">One persistent backlog across authorized jobs. Source originals are never cleanup targets.</p></div><span role="status" className="text-sm text-blue-200">Auto-publishing: {policy ? (policy.enabled?'ON':'OFF') : 'checking…'}</span></div>
    {error && <p role="alert" className="text-sm text-amber-200">{error}</p>}
    {policy?.enabled && <button className={button+' border-amber-400/40 text-amber-200'} disabled={busy} onClick={()=>action('pause',{})}>Pause Auto-Publishing</button>}
    {policy && !policy.enabled && policy.version>0 && <form className="space-y-3" onSubmit={e=>{e.preventDefault();if(canResume && !busy && resume.trim()===resumePhrase)action('resume',{version:policy.version,confirmation:resumePhrase});}}>
      <p className="text-sm">Resume existing policy v{policy.version}. Previously authorized jobs can continue. Finished batches still need your approval before upload.</p>
      {!canResume && <p className="text-sm text-amber-200">Connect the publisher to the channel that authorized this policy to resume it.</p>}
      <label className="block text-sm">Type {resumePhrase}<input className={field} value={resume} onChange={e=>setResume(e.target.value)} autoComplete="off" autoCapitalize="none" spellCheck={false}/></label>
      <button className={button+' bg-blue-600'} disabled={busy || !canResume || resume.trim()!==resumePhrase}>Resume Publishing</button>
    </form>}
    <p className="text-xs text-zinc-400">Pause stops subsequent automatic requests; an in-flight request may finish. Already accepted YouTube schedules still publish. Cancel those in YouTube Studio. Disconnect or revoke Google access to withdraw publisher access.</p>
    <details><summary className="cursor-pointer min-h-[44px] py-3 text-sm">Set up auto-publishing future authorized jobs</summary>
      <form className="space-y-4 mt-3" onSubmit={e=>{e.preventDefault();action('policy',{channel_id:channel.id,posts_per_day:count,horizon_days:horizon,lead_minutes:120,experiment:false,analytics,cleanup,cleanup_delay_minutes:delay,consent,visibility:'scheduled_public',confirmation:phrase});}}>
        <p className="text-sm break-words">Channel: <strong>{channel?.title || 'Connect publisher first'}</strong><br/><span className="font-mono text-xs break-all">{channel?.id}</span></p>
        <p className="text-sm text-zinc-300">This authorizes future source jobs you explicitly submit for automation. The manager proposes slots. In YouTube Auto-Publisher, review each finished clip, select Scheduled public and approve the exact batch once. Only those approved files, metadata and times may be sent unattended. Existing saved clips are excluded. No uploads are authorized merely by connecting. Each source still needs rights, audience and disclosure answers.</p>
        <div className="grid sm:grid-cols-2 gap-3"><label className="text-sm">Shorts per IST day<select className={field} value={count} onChange={e=>setCount(Number(e.target.value))}><option value={1}>1 — 05:30 IST</option><option value={2}>Up to 2 — 01:30 and 05:30 IST</option></select></label><label className="text-sm">Advance-upload horizon<select className={field} value={horizon} onChange={e=>setHorizon(Number(e.target.value))}><option value={2}>2 days</option><option value={3}>3 days</option></select></label></div>
        <label className="flex gap-3 min-h-[44px] text-sm"><input type="checkbox" checked={analytics} onChange={e=>setAnalytics(e.target.checked)}/>Collect dated performance with my separate read-only Growth connection</label>
        <p className="text-sm text-amber-200">API-based scheduling optimization is disabled: no accepted YouTube III.L amendment is recorded. Fixed experimental baseline: 05:30 IST, with no audience guarantee.</p>
        <p className="text-xs text-zinc-400">Default baseline stays 05:30. Minimum two-hour lead and four-hour spacing. Experiments do not guarantee US reach. The Mac must run for uploads, queue replenishment and analytics; accepted schedules can publish while offline. No hosting is provisioned. Rights do not guarantee monetization eligibility.</p>
        <label className="flex gap-3 min-h-[44px] text-sm"><input type="checkbox" checked={cleanup} onChange={e=>setCleanup(e.target.checked)}/>Authorize automatic cleanup of verified uploads' unshared, application-owned generated copies (future jobs only)</label>
        <label className="block text-sm">Cleanup safety delay (minutes, 5–1440)<input className={field} type="number" required min={5} max={1440} value={delay} onChange={e=>setDelay(Number(e.target.value))}/></label>
        <p className="text-xs text-amber-200">Automatic deletion defaults OFF and requires a separate explicit checkbox choice. If enabled, Keep Local Copy still protects individual clips. Verified generated copies may be permanently deleted after this delay, only when no active edit/reader or retained asset depends on them. Original sources, clean editing bases, metadata and upload history stay. Changing this policy never opts existing saved clips into cleanup.</p>
        <label className="flex gap-3 min-h-[44px] text-sm"><input required type="checkbox" checked={consent} onChange={e=>setConsent(e.target.checked)}/>I expressly authorize these private uploads and scheduled public releases for future specifically authorized sources.</label>
        <label className="block text-sm space-y-2"><span>Type the standing authorization phrase</span><code className="block text-xs break-all text-blue-200">{expected}</code><input className={field} value={phrase} onChange={e=>setPhrase(e.target.value)} autoComplete="off"/></label>
        <p className="text-xs text-zinc-400">Enabling or changing this policy creates a new version. Jobs authorized under earlier versions remain halted. Changing the policy does not renew old consent.</p>
        <button className={button+' bg-blue-600'} disabled={busy || !channel || !consent || phrase!==expected}>Enable auto-publishing future authorized jobs</button>
      </form>
    </details>
    {data && <>
      <p className="text-sm">Local backlog: <strong>{data.backlog}</strong> · Blocked clips: <strong>{data.blockers}</strong> · Policy version: {data.policy?.version}</p>
      <div className="space-y-3">{data.jobs?.filter(j=>j.blocker || j.state==='generating').map(j=><p className="text-xs break-all text-amber-200" key={j.job_id}>Job {j.job_id}: {j.blocker || 'Generation pending; interrupted jobs require recovery, never assumed complete.'}</p>)}</div>
      <details><summary className="min-h-[44px] cursor-pointer py-3">Channel queue & uploaded Shorts ({data.queue?.length || 0})</summary>
        <ul className="divide-y divide-white/10">{data.queue?.slice(0,20).map(r=><li key={r.id} className="py-4 space-y-2 min-w-0"><p className="font-medium break-words">{r.position ? `${r.position}. `:''}{r.title}</p><p className="text-xs text-blue-200">{r.state} · {r.publish_at || r.proposed_at ? new Intl.DateTimeFormat('en-IN',{dateStyle:'medium',timeStyle:'short',timeZone:'Asia/Kolkata'}).format(new Date(r.publish_at || r.proposed_at))+' IST' : 'Not scheduled'}</p><p className="text-xs text-zinc-400 break-words">{r.priority_reason}</p><a className="inline-block min-h-[44px] py-3 text-xs underline break-all" href={r.source_url} target="_blank" rel="noopener noreferrer">Source: {r.source_id}</a>{r.video_id && <a className="inline-block min-h-[44px] py-3 ml-3 text-xs underline" href={`https://www.youtube.com/watch?v=${r.video_id}`} target="_blank" rel="noopener noreferrer">YouTube receipt</a>}{r.blocker && <p className="text-sm text-amber-200">{r.blocker}</p>}
          {r.state==='blocked' && <p className="text-xs text-zinc-400">Review exact footage through Publishing Queue, or use the manual Auto-Publisher. Missing evidence is never treated as approval.</p>}
        </li>)}</ul>
      </details>
      <details><summary className="min-h-[44px] cursor-pointer py-3">Weekly results & evidence</summary><p className="text-sm text-zinc-300">{data.weekly_summary?.reason || 'Not enough mature evidence yet. Baseline: 05:30 IST.'}</p><p className="text-xs text-zinc-400 mt-2">{data.analytics_notice}</p>
        {data.weekly_summary?.at && <p className="text-xs my-2">Review: {new Date(data.weekly_summary.at*1000).toLocaleString()} · {data.weekly_summary.old_primary} to {data.weekly_summary.new_primary} IST</p>}
        {data.metrics?.map((s,i)=><div className="py-3 text-xs border-t border-white/10" key={s.video_id+':'+i}><p>{s.video_id} · {s.window_name || 'Publication check'} · {s.status}</p><p>{s.period_start} – {s.period_end} · snapshot {new Date(s.fetched_at*1000).toLocaleString()}</p><p>Views: {s.metrics?.views ?? 'Unavailable'} · Engaged: {s.metrics?.engagedViews ?? 'Unavailable'} · US engaged: {s.us_engaged ?? 'Unavailable'} · US average viewed: {s.us_average_percentage ?? 'Unavailable'}</p><details><summary className="cursor-pointer min-h-[44px] py-3">All reported metrics & caveats</summary><pre className="whitespace-pre-wrap break-words">{JSON.stringify(s,null,2)}</pre></details></div>)}
      </details>
    </>}
  </section>;
}
