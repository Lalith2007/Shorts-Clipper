import React, {useState} from 'react';
import {getApiUrl} from '../config';
import {growthRequest} from './YouTubeGrowth';

const field='w-full min-w-0 bg-black/30 border border-white/20 rounded-lg p-2 text-sm min-h-[44px]';
const button='min-h-[44px] border border-white/20 rounded-lg px-3 py-2 text-sm hover:bg-white/10 disabled:opacity-40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-yellow-300';
export default function ClipGrowthReview({jobId, clipIndex, csrfToken}) {
    const [review,setReview]=useState(null), [pack,setPack]=useState(null), [message,setMessage]=useState(''), [busy,setBusy]=useState(false);
    const [url,setUrl]=useState(''), [topic,setTopic]=useState(''), [zone,setZone]=useState('Asia/Kolkata'), [slot,setSlot]=useState('18:00'), [preview,setPreview]=useState(null);
    const stem=`/review/${jobId}/${clipIndex}`;
    async function inspect() {
        setBusy(true);setMessage('');setPreview(null);
        try{
            const response=await fetch(getApiUrl(`/api/generated/${jobId}`),{cache:'no-store'});
            if(!response.ok)throw new Error('Saved pack not available. Your downloadable video is unchanged.');
            const saved=await response.json();setPack(saved);
            setReview(await growthRequest(stem));
        }catch(error){setMessage(error.message);}finally{setBusy(false);}
    }
    async function act(path,body) {
        setBusy(true);setMessage('');
        try{return await growthRequest(path,body,csrfToken);}
        catch(error){setMessage(error.message);return null;}finally{setBusy(false);}
    }
    return <details className="mt-4 border border-white/15 rounded-lg p-3 text-zinc-200 min-w-0">
        <summary className="cursor-pointer text-sm font-semibold text-yellow-200 py-2">Evidence review &amp; channel tracking</summary>
        <p className="text-xs text-zinc-400 my-2">No paid analysis, transcription or render. This reads saved evidence; it does not promise views or silently change your video.</p>
        <button className={button} disabled={busy} onClick={inspect}>Review saved clip evidence</button>
        {review&&<section aria-label="Saved clip evidence review" className="space-y-3 text-sm mt-3">
            <div><h4 className="font-semibold">Opening hook</h4><p>{review.opening.status === 'evidence_available'?'Cached speech evidence available; judge appeal in playback.':'Needs human review; insufficient reliable opening evidence.'}</p>{review.opening.range&&<p className="text-yellow-100">{review.opening.range.join('–')}s: “{review.opening.quote}”</p>}<p className="text-xs text-zinc-400">{review.opening.prompt}</p></div>
            <div><h4 className="font-semibold">Standalone context</h4><p>{review.context.prompt}</p></div>
            <div><h4 className="font-semibold">Pacing</h4><p>{review.pacing.speech_gaps.length?`Speech gaps to inspect (seconds): ${review.pacing.speech_gaps.map(r=>r.join('–')).join(', ')}`:'No long gaps found in the inspected reliable words, or insufficient word timing.'}</p><p className="text-xs text-zinc-400">{review.pacing.prompt}</p></div>
            <div><h4 className="font-semibold">Payoff</h4>{review.payoff.range&&<p>{review.payoff.range.join('–')}s: “{review.payoff.quote}”</p>}<p>{review.payoff.prompt}</p></div>
            <div><h4 className="font-semibold">Caption readability</h4><p>{review.captions.note}</p>{review.captions.warnings.map((s,i)=><p key={i} className="text-amber-200">{s}</p>)}{review.captions.status==='unavailable'&&<p className="text-zinc-400">No inspectable saved caption configuration.</p>}</div>
            {review.proposed_trim&&<p className="rounded-lg border border-yellow-200/20 p-2">Candidate trim: {review.proposed_trim.start}–{review.proposed_trim.end}s. {review.proposed_trim.basis}</p>}
            <div><h4 className="font-semibold">Viewer-facing metadata</h4>{review.metadata.internal_copy_detected&&<p className="text-amber-200">Possible internal test/diagnostic wording in the description. Replace it before publication.</p>}<p>{review.metadata.note}</p><p className="text-xs text-zinc-400">Use “Preview from saved evidence (free)” in YouTube publishing details below, or edit the fields yourself. Apply separately; human edits and prior files remain protected.</p></div>
            {review.limitations.map((s,i)=><p key={i} className="text-xs text-zinc-400">{s}</p>)}
        </section>}
        {pack&&<div className="mt-4 space-y-4 border-t border-white/10 pt-3">
            <form className="space-y-2" onSubmit={async e=>{e.preventDefault();const r=await act('/link',{job_id:jobId,clip_index:clipIndex,revision:pack.revision,url,topic});if(r)setMessage('Published video ownership verified and linked to this exported revision. Open YouTube Growth for analytics. Nothing was uploaded.');}}>
                <p className="text-xs text-zinc-400 break-all">Linking saved export: {pack.clips.find(c=>c.index===clipIndex)?.filename}. Connect and confirm your channel in YouTube Growth first.</p>
                <label className="block text-sm">Published YouTube Short URL<input className={field} value={url} onChange={e=>setUrl(e.target.value)} required type="url" maxLength={1000} placeholder="https://www.youtube.com/shorts/…"/></label>
                <label className="block text-sm">Comparable topic / format<input className={field} value={topic} onChange={e=>setTopic(e.target.value)} required maxLength={80} placeholder="For example: chess tips, gaming reactions"/></label>
                <button className={button} disabled={busy}>Link published Short (read-only)</button>
            </form>
            <form className="space-y-2" onSubmit={async e=>{e.preventDefault();const r=await act('/schedule/preview',{job_id:jobId,clip_index:clipIndex,revision:pack.revision,timezone:zone,slot});if(r)setPreview(r);}}>
                <p className="text-sm font-semibold">Preview a sustainable test time</p><p className="text-xs text-zinc-400">User-chosen experiment, not a proven optimal hour. This is a local upload-details plan, never a YouTube scheduling request.</p>
                <label className="block text-sm">Test timezone (IANA)<input className={field} value={zone} onChange={e=>{setZone(e.target.value);setPreview(null);}} required maxLength={80}/></label>
                <label className="block text-sm">Test posting time<input className={field} value={slot} onChange={e=>{setSlot(e.target.value);setPreview(null);}} required type="time"/></label>
                <button className={button} disabled={busy}>Preview test schedule</button>
            </form>
            {preview&&<div className="space-y-2 text-sm" aria-label="Test schedule preview"><p className="whitespace-pre-wrap">{preview.recommendation}</p><button className={button} disabled={busy} onClick={async()=>{const r=await act('/schedule/apply',{preview_id:preview.preview_id,revision:preview.revision});if(r){setPack(r);setPreview(null);setMessage('Accepted local test schedule saved to YOUTUBE_UPLOAD_DETAILS.txt with a new revision. Reload saved details below before editing. Nothing was uploaded or scheduled.');}}}>Accept test schedule in upload details</button><button className={button} disabled={busy} onClick={()=>setPreview(null)}>Discard schedule preview</button></div>}
        </div>}
        <p role="status" aria-live="polite" className="text-sm text-yellow-200 mt-2 break-words">{message}</p>
    </details>;
}
