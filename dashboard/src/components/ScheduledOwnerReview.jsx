import React, {useEffect,useState} from 'react';
import {getApiUrl} from '../config';

// Read-only: a link is not a persisted approval or an assertion of human review.
export default function ScheduledOwnerReview({draftId}) {
  const [data,setData]=useState(null),[error,setError]=useState('');
  useEffect(()=>{
    const controller=new AbortController();
    fetch(getApiUrl(`/api/youtube-publisher/scheduled-review/${draftId}`),{cache:'no-store',signal:controller.signal})
      .then(async r=>{const d=await r.json();if(!r.ok)throw new Error(d.detail || 'Review unavailable');setData(d);})
      .catch(e=>{if(e.name!=='AbortError')setError(e.message);});
    return ()=>controller.abort();
  },[draftId]);
  return <main className="min-h-screen bg-zinc-950 text-zinc-100 p-5"><div className="max-w-3xl mx-auto space-y-4">
    <h1 className="text-2xl font-bold">Scheduled upload · owner review</h1>
    <p>Not authorized or uploaded. Watch and listen before deciding. This screen cannot send an upload.</p>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">Loading the exact draft…</p> : <>
      <h2 className="text-xl">{data.request.snippet.title}</h2>
      <video controls playsInline preload="metadata" className="max-h-[42vh] max-w-full" aria-label="Play exact candidate with audio" src={getApiUrl(`/api/generated/${data.job_id}/clips/${encodeURIComponent(data.filename)}`)}/>
      <p>Channel: {data.channel_id}<br/>Initial visibility: Private<br/>Intended release: Public at {data.times.ist} ({data.request.status.publishAt})</p>
      <p className="break-all">{data.filename} · {data.size} bytes<br/>File SHA-256: {data.sha256}<br/>Request SHA-256: {data.request_sha256}</p>
      <h2>Proposed metadata and disclosures</h2><pre className="whitespace-pre-wrap break-words text-sm">{JSON.stringify(data.request,null,2)}</pre>
    </>}
    <a className="underline" href="#app">Return to OpenShorts</a>
  </div></main>;
}
