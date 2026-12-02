import React, {useEffect,useRef,useState} from 'react';
import {X} from 'lucide-react';
import {getApiUrl} from '../config';

export async function segmentedRequest(path='',body) {
  const options={cache:'no-store'};
  if(body!==undefined){
    const config=await fetch(getApiUrl('/api/config'),{cache:'no-store'});
    const token=config.ok?(await config.json()).csrf_token:null;
    if(!token)throw new Error('Local session unavailable. Try again after the backend starts.');
    Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':token},body:JSON.stringify(body)});
  }
  const r=await fetch(getApiUrl('/api/segmented'+path),options);
  const result=await r.json().catch(()=>null);
  if(!r.ok || !result)throw new Error(typeof result?.detail==='string'?result.detail:'Segmented processing unavailable. Check the local backend.');
  return result;
}

const mib=n=>`${((n || 0)/1048576).toFixed(1)} MiB`;
const time=n=>`${Math.floor(n/3600)}:${String(Math.floor(n/60)%60).padStart(2,'0')}:${String(Math.floor(n)%60).padStart(2,'0')}`;

const hiddenJobsKey='openshorts.hiddenSegmentedJobs';

function readHiddenJobs(){
  try{
    const ids=JSON.parse(localStorage.getItem(hiddenJobsKey));
    return Array.isArray(ids)?ids.filter(id=>typeof id==='string'):[];
  }catch{return [];}
}

export default function SegmentedJobs({onOpen,refresh}) {
  const [jobs,setJobs]=useState([]),[busy,setBusy]=useState(''),[error,setError]=useState(''),[refreshAction,setRefreshAction]=useState(0);
  const [hidden,setHidden]=useState(readHiddenJobs);
  const heading=useRef(null),restore=useRef(null),nextFocus=useRef(null);
  useEffect(()=>{
    nextFocus.current?.current?.focus();
    nextFocus.current=null;
  },[hidden]);
  function updateHidden(ids,focus){
    nextFocus.current=focus;
    setHidden(ids);
    try{localStorage.setItem(hiddenJobsKey,JSON.stringify(ids));}catch{/* Hide for this session if storage is unavailable. */}
  }
  useEffect(()=>{
    let active=true,timer;
    async function poll(){
      try{const r=await segmentedRequest();if(active)setJobs(r.jobs || []);}catch{/* Existing progress stays visible during restart. */}
      if(active)timer=setTimeout(poll,2500);
    }
    poll();return()=>{active=false;clearTimeout(timer);};
  },[refresh,refreshAction]);
  async function change(job,action){
    setBusy(job);setError('');
    try{await segmentedRequest(`/${job}/${action}`,{});setRefreshAction(n=>n+1);}
    catch(e){setError(e.message);}finally{setBusy('');}
  }
  if(!jobs.length)return null;
  const visible=jobs.filter(j=>!hidden.includes(j.id));
  const hiddenCount=jobs.length-visible.length;
  return <section aria-label="Segmented source jobs" className="rounded-xl border border-white/10 p-4 space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-x-3">
      <h2 ref={heading} tabIndex={-1} className="font-semibold">Segmented source jobs</h2>
      {hiddenCount>0&&<button ref={restore} type="button" className="min-h-[44px] text-sm underline" onClick={()=>updateHidden([],heading)}>Show hidden jobs ({hiddenCount})</button>}
    </div>
    {error&&<p role="alert" className="text-amber-200">{error}</p>}
    {visible.sort((a,b)=>b.created-a.created).map(j=><div key={j.id} className="space-y-2 border-t border-white/10 pt-3">
      <div className="flex items-start justify-between gap-2">
        <h3 className="min-w-0 break-words pt-2 font-medium">{j.source?.title || j.url}</h3>
        <button type="button" className="grid h-[44px] w-[44px] shrink-0 place-items-center rounded text-zinc-300 hover:bg-white/10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2"
          aria-label={`Hide ${j.source?.title || j.url} from dashboard`} title="Hide from dashboard without stopping the job" onClick={()=>updateHidden([...hidden,j.id],restore)}>
          <X size={18} aria-hidden="true"/>
        </button>
      </div>
      <p className="text-sm">{j.percent}% analyzed · {j.shorts} saved Shorts · {j.windows} committed segments · {j.status.replaceAll('_',' ')}</p>
      {j.status==='queued'&&<p className="text-sm text-zinc-300">Waiting for a processing slot. Only one segmented job runs at a time.</p>}
      <progress className="w-full" aria-label="Source analyzed" max="100" value={j.percent}/>
      {j.current&&<p className="text-sm">Current segment: {time(j.current.start)}–{time(j.current.end)}</p>}
      <p className="text-sm text-zinc-300">Temporary: {mib(j.temporary_bytes)} ({mib(j.native_bytes)} footage, {mib(j.intermediate_bytes)} working files) · Saved at archive: {mib(j.saved_bytes)} · Reclaimed: {mib(j.reclaimed_bytes)}</p>
      {j.tier&&<p className="text-xs text-zinc-300">Native {j.tier.transport==='indexed_mp4'?'indexed MP4':'HLS'} {j.tier.height}p{j.tier.fps?` · ${j.tier.fps} fps`:''} · {j.tier.vcodec} / {j.tier.acodec}. {j.tier.higher_not_bounded?'Higher formats were not usable in segmented mode; no download re-encode.':'Highest compatible bounded rendition.'}</p>}
      {j.error&&<p className="text-sm text-amber-200">{j.error}</p>}
      {j.prepare_notice&&<p className="text-sm text-amber-200">{j.prepare_notice}</p>}
      {['failed','waiting_network','paused'].includes(j.status)&&<button type="button" className="min-h-[44px] px-3 rounded border border-white/20" disabled={busy===j.id} onClick={()=>change(j.id,'resume')}>Resume segmented job</button>}
      {['queued','processing','waiting_network'].includes(j.status)&&<button type="button" className="min-h-[44px] px-3 rounded border border-white/20" disabled={busy===j.id} onClick={()=>change(j.id,'pause')}>Pause at next checkpoint</button>}
      {!!j.packs.length&&<details><summary className="cursor-pointer min-h-[44px] py-3">Saved segment packs ({j.packs.length})</summary>
        {j.packs.map((pack,i)=><button key={pack} type="button" className="block min-h-[44px] underline" onClick={async()=>{setError('');try{await onOpen?.(pack);}catch(e){setError(e.message);}}}>Open saved pack {i+1}</button>)}
      </details>}
    </div>)}
  </section>;
}
