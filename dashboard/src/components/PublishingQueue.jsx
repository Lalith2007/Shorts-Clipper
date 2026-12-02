import React, {useEffect, useState} from 'react';
import {getApiUrl} from '../config';
import ChannelManagerPanel from './ChannelManagerPanel';
import {writeChannelManager} from '../lib/writeChannelManager';
const button='min-h-[44px] px-4 py-2 rounded-lg border border-white/20 text-sm disabled:opacity-40';
const needs=new Set(['failed','uncertain','blocked','needs_investigation','paused','publication_pending','private','unlisted','unavailable']);
const stamp=(value,zone)=>value?new Intl.DateTimeFormat('en-IN',{dateStyle:'medium',timeStyle:'short',timeZone:zone}).format(new Date(value)):'Not scheduled';
function ClipClearance({row,onOpen,write}) {
  const [checks,setChecks]=useState({});
  const labels={footage_metadata_accurate:'I watched this exact clip; its title and description are accurate',captions_readable:'I verified the finished captions are readable and correctly timed',audio_correct:'I listened to the final audio and checked it is correct',no_copyright_or_reuse_concerns:'I checked rights, substantive originality and unresolved reuse concerns'};
  return <details><summary className="min-h-[44px] py-3 cursor-pointer text-sm">Review this blocked clip</summary>
    <button className={button} onClick={()=>onOpen?.(row.job_id)}>Open exact saved clip for review</button>
    <p className="text-xs text-zinc-400 my-3 break-all">Approval applies only to file/metadata fingerprint {row.fingerprint}. Changed files require new checks. This does not bypass technical, duplicate or scheduling gates.</p>
    {Object.entries(labels).map(([key,label])=><label className="flex gap-3 min-h-[44px] text-xs" key={key}><input type="checkbox" checked={!!checks[key]} onChange={e=>setChecks({...checks,[key]:e.target.checked})}/>{label}</label>)}
    <button className={button} disabled={!Object.keys(labels).every(k=>checks[k])} onClick={()=>write('clearance',{id:row.id,fingerprint:row.fingerprint,checks})}>Record exact-file review and retry QC</button>
  </details>;
}
export default function PublishingQueue({ledgerOnly=false,onOpen}) {
  const [data,setData]=useState(null),[manager,setManager]=useState(null),[channel,setChannel]=useState(null),[error,setError]=useState(''),[query,setQuery]=useState(''),[filter,setFilter]=useState('All'),[page,setPage]=useState(0),[refresh,setRefresh]=useState(0);
  const [clearOpen,setClearOpen]=useState(false),[clearing,setClearing]=useState(false),[clearNotice,setClearNotice]=useState('');
  useEffect(()=>{
    const abort=new AbortController();let stopped=false,timer;
    async function poll(){try{
      const params=new URLSearchParams({limit:'20',offset:String(page*20),q:query,status:filter,order:ledgerOnly?'history':'queue'});
      const paths=['/manager/ledger?'+params,'/manager','/status'];const results=await Promise.all(paths.map(async path=>{const r=await fetch(getApiUrl('/api/youtube-publisher'+path),{signal:abort.signal,cache:'no-store'});if(!r.ok)throw new Error('Channel manager backend unavailable. No automation activated.');return r.json();}));
      if(!stopped){setData(results[0]);setManager(results[1]);setChannel(results[2].channel);setError('');}
    }catch(e){if(!stopped)setError(e.message);}if(!stopped)timer=setTimeout(poll,10000);}
    poll();return()=>{stopped=true;abort.abort();clearTimeout(timer);};
  },[page,query,filter,ledgerOnly,refresh]);
  async function write(path,body){try{await writeChannelManager(path,body);setRefresh(n=>n+1);}catch(e){setError(e.message);}}
  async function clearWebsiteHistory(){
    setClearing(true);setClearNotice('');setError('');
    try{
      await writeChannelManager('ledger/clear',{confirm:true});
      setClearOpen(false);setPage(0);setFilter('All');setQuery('');setRefresh(n=>n+1);
      setClearNotice('Website history cleared. The full ledger remains in the database and CSV export.');
    }catch(e){setError(e.message);}finally{setClearing(false);}
  }
  const items=data?.items || [], queued=items.filter(r=>['queued','draft','ready','approved','uploading','initiating','verifying'].includes(r.status)),scheduled=items.filter(r=>r.status==='scheduled'),published=items.filter(r=>r.status==='published'),attention=items.filter(r=>needs.has(r.status));
  const days=data?.summary?.coverage_days ?? Math.ceil((queued.filter(r=>r.eligible || ['approved','uploading','initiating','verifying'].includes(r.status)).length+scheduled.filter(r=>new Date(r.scheduled_at)>new Date()).length)/(manager?.policy?.posts_per_day || 1));
  const future=scheduled.filter(r=>new Date(r.scheduled_at)>new Date()).sort((a,b)=>a.scheduled_at.localeCompare(b.scheduled_at));
  const ordered=ledgerOnly?items:[...items].sort((a,b)=>(a.scheduled_at || a.proposed_at || '9999').localeCompare(b.scheduled_at || b.proposed_at || '9999'));
  const filtered=ordered.filter(r=>(filter==='All'||(filter==='Queued'&&queued.includes(r))||(filter==='Scheduled'&&scheduled.includes(r))||(filter==='Published'&&published.includes(r))||(filter==='Needs Attention'&&needs.has(r.status)))&&`${r.title} ${r.source_title} ${r.job_id} ${r.video_id || ''}`.toLowerCase().includes(query.toLowerCase()));
  const paged=Number.isInteger(data?.total),pages=Math.max(1,Math.ceil((paged?data.total:filtered.length)/20)),at=Math.min(page,pages-1);
  const visible=paged?items:filtered.slice(at*20,(at+1)*20);
  const next=data?.summary?.next_publication || future[0];
  const jobs={};for(const r of items)if(['queued','approved','uploading','scheduled'].includes(r.status))jobs[r.job_id]=(jobs[r.job_id] || 0)+1;
  const remaining=data?.summary?.remaining_by_job || jobs;
  return <div role="region" aria-label={ledgerOnly?'Upload ledger':'Publishing queue workspace'} tabIndex={0} className="h-full min-h-0 overflow-y-auto text-zinc-200"><div className="max-w-6xl mx-auto p-4 sm:p-6 space-y-5 pb-16 min-w-0">
    <header><h1 className="text-2xl font-bold">{ledgerOnly?'Upload Ledger':'Publishing Queue'}</h1><p className="text-sm text-zinc-400 mt-2">Permanent local upload history. Google Sheets is not required. No filler or reposting to meet targets.</p></header>
    {ledgerOnly && clearNotice && <p role="status" className="text-sm text-blue-200">{clearNotice}</p>}
    {error && <p role="alert" className="text-amber-200 text-sm">{error}</p>}
    {!ledgerOnly && <>
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">{[['Awaiting publication',data?.summary?.awaiting_publication ?? queued.length+scheduled.length],['Uploaded / scheduled',data?.summary?.scheduled ?? scheduled.length],['Published (verified)',data?.summary?.published ?? published.length],['Needs attention',data?.summary?.needs_attention ?? attention.length]].map(([label,value])=><div className="rounded-xl border border-white/10 p-4" key={label}><p className="text-xs text-zinc-400">{label}</p><p className="text-2xl mt-2">{value}</p></div>)}</div>
      <p role="status" className="rounded-xl border border-amber-500/20 p-3 text-sm">{days<7?`Only ${days} days of Shorts remain. Generate more authorized content to maintain your publishing schedule.`:`About ${days} days of eligible content remain.`} This is an estimate, not permission to generate filler.</p>
      <section className="rounded-xl border border-white/10 p-4"><h2 className="font-medium">Next verified scheduled publication</h2>{next?<><p className="mt-2 break-words">{next.title}</p><p className="text-xs text-zinc-400 mt-2">IST: {stamp(next.scheduled_at,'Asia/Kolkata')}<br/>Eastern: {stamp(next.scheduled_at,'America/New_York')}<br/>Pacific: {stamp(next.scheduled_at,'America/Los_Angeles')}</p></>:<p className="text-sm text-zinc-400 mt-2">Nothing verified on YouTube yet.</p>}</section>
      <ChannelManagerPanel channel={channel}/>
    </>}
    <div className="flex flex-wrap gap-3"><label className="flex-1 min-w-0 basis-48 text-sm">Search ledger<input className="w-full min-h-[44px] bg-zinc-950 border border-white/20 rounded-lg p-2" value={query} onChange={e=>{setQuery(e.target.value);setPage(0);}} placeholder="Title, source, job or YouTube ID"/></label><label className="text-sm">Status filter<select className="block min-h-[44px] bg-zinc-950 border border-white/20 rounded-lg p-2" value={filter} onChange={e=>{setFilter(e.target.value);setPage(0);}}>{['All','Queued','Scheduled','Published','Needs Attention'].map(f=><option key={f}>{f}</option>)}</select></label><a className={button+' self-end'} href={getApiUrl('/api/youtube-publisher/manager/ledger.csv')} download>Export full ledger as CSV</a>{ledgerOnly && <button className={button} type="button" aria-expanded={clearOpen} aria-controls="clear-ledger-view" onClick={()=>setClearOpen(open=>!open)}>Clear website history</button>}</div>
    {ledgerOnly && clearOpen && <section id="clear-ledger-view" className="rounded-xl border border-amber-500/30 p-4 space-y-3" aria-label="Confirm clear website history">
      <p className="text-sm">Hide all existing entries from Upload Ledger, Publishing Queue and Publisher review, including entries outside this search. Database records, media, duplicate protection and YouTube schedules stay unchanged. The full CSV still includes them.</p>
      {manager?.policy?.enabled && <p className="text-sm text-amber-200">Pause standing publishing before clearing.</p>}
      <div className="flex flex-wrap gap-2"><button type="button" className={button+' border-amber-500/40'} disabled={clearing || !manager || manager?.policy?.enabled} onClick={clearWebsiteHistory}>Confirm clear website view</button><button type="button" className={button} disabled={clearing} onClick={()=>setClearOpen(false)}>Cancel</button></div>
    </section>}
    <ul className="divide-y divide-white/10">{visible.map(r=><li key={r.id} className="py-5 space-y-3 min-w-0"><div className="flex gap-4 items-start">
      <img width="80" height="120" loading="lazy" className="rounded-lg object-contain bg-black w-20 h-28 shrink-0" src={getApiUrl('/api/youtube-publisher/manager/thumbnail/'+r.id)} alt={`Thumbnail: ${r.title}`} onError={e=>{e.currentTarget.style.display='none';}}/>
      <div className="min-w-0"><h2 className="font-medium break-words">{r.position?`${r.position}. `:''}{r.title}</h2><p className="text-xs mt-2 text-blue-200">{r.status} · {stamp(r.scheduled_at || r.proposed_at,'Asia/Kolkata')} IST</p><p className="text-xs text-zinc-400 mt-2 break-words">{r.priority_reason}</p>{r.source_url && <a className="text-xs underline block py-3 min-h-[44px] break-words" href={r.source_url} target="_blank" rel="noopener noreferrer">{r.source_title || 'Original source'}</a>}{r.video_url && <a className="text-xs underline block py-3 min-h-[44px]" href={r.video_url} target="_blank" rel="noopener noreferrer">{r.verified_upload?'View verified YouTube video':'Inspect known YouTube ID (upload unverified)'}</a>}</div>
    </div>{!r.verified_upload && r.publication_check?.status === 'public' && <p className="text-sm text-blue-200">YouTube reports this video is public. Upload verification is still incomplete.</p>}<p className="text-xs text-amber-200 break-words">{r.blocker || r.notice}</p>
    {r.editorial_features && <EditorialEvidence row={r} />}
    {r.status==='blocked' && !r.video_id && <ClipClearance row={r} onOpen={onOpen} write={write}/>}<label className="flex gap-3 min-h-[44px] text-sm"><input type="checkbox" checked={r.keep_local} disabled={r.cleanup?.state==='deleted'} onChange={e=>write('keep-local',{id:r.id,keep:e.target.checked})}/>Keep Local Copy {r.cleanup?.state==='deleted'?'(already reclaimed)':''}</label><p className="text-xs text-zinc-400">Storage: {r.cleanup?.state} · {r.cleanup?.reclaimed_bytes || 0} bytes reclaimed</p><details><summary className="min-h-[44px] cursor-pointer py-3 text-sm">Receipt, metadata & file identity</summary><pre className="text-xs whitespace-pre-wrap break-words">{JSON.stringify(r,null,2)}</pre></details></li>)}</ul>
    {!visible.length && <p className="text-sm text-zinc-400">No matching records. The queue never creates filler.</p>}
    {pages>1 && <div className="flex flex-wrap gap-3"><button className={button} disabled={!at} onClick={()=>setPage(at-1)}>Previous</button><span className="py-3 text-sm">Page {at+1} of {pages}</span><button className={button} disabled={at>=pages-1} onClick={()=>setPage(at+1)}>Next</button></div>}
    <details><summary className="min-h-[44px] cursor-pointer py-3 text-sm">Remaining Shorts per job</summary>{Object.entries(remaining).map(([job,n])=><p className="text-xs break-all py-2" key={job}>{job}: {n} remaining</p>)}</details>
  </div></div>;
}

function EditorialEvidence({row}) {
  const clip = row.editorial_features;
  const snapshot = row.analytics?.find(report => report.video_id === row.video_id && report.status === 'reported');
  const show = value => value ?? 'Unavailable';
  return <details className="text-sm">
    <summary className="min-h-[44px] cursor-pointer py-3">Verified export and reported metrics</summary>
    <dl className="grid gap-1 sm:grid-cols-2">
      <div><dt>Opening strength (local heuristic)</dt><dd>{show(clip.opening_strength)}</dd></div>
      <div><dt>Export duration (seconds)</dt><dd>{show(clip.duration_seconds)}</dd></div>
      <div><dt>Base framing</dt><dd>{show(clip.layout?.replaceAll('_', ' '))}</dd></div>
      <div><dt>Caption style</dt><dd>{show(clip.caption_style)}</dd></div>
      <div><dt>Hook</dt><dd>{clip.hook_present == null ? 'Unavailable' : clip.hook_present ? 'Present' : 'Absent'}</dd></div>
      <div><dt>Reported views</dt><dd>{show(snapshot?.metrics?.views)}</dd></div>
      <div><dt>Average view duration (seconds)</dt><dd>{show(snapshot?.metrics?.averageViewDuration)}</dd></div>
    </dl>
    {snapshot && <p className="mt-2 text-xs text-zinc-400">Reported period: {snapshot.period_start} to {snapshot.period_end} (Pacific){snapshot.complete ? '' : ' · coverage incomplete'}. No performance ranking.</p>}
  </details>;
}
