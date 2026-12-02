import React, {useEffect, useState} from 'react';
import {getApiUrl} from '../config';
const field='w-full min-h-[44px] rounded-lg bg-zinc-950 border border-white/20 p-2 text-sm';
const initial={rights:false,repurpose:false,historical_uploads_checked:false,made_for_kids:null,synthetic_media:null,paid_promotion:null,content_basis:'',topic:'',source_context:'',no_unresolved_concerns:false,authorize_uploads:true};
export default function SourcePublishingConsent({onChange}) {
  const [policy,setPolicy]=useState(null),[enabled,setEnabled]=useState(false),[values,setValues]=useState(initial);
  useEffect(()=>{const controller=new AbortController();fetch(getApiUrl('/api/youtube-publisher/manager'),{signal:controller.signal}).then(r=>r.ok?r.json():null).then(d=>setPolicy(d?.policy || null)).catch(()=>{});return()=>controller.abort();},[]);
  function update(next){setValues(next);onChange({...next,policy_version:policy.version});}
  return <section className="mt-4 border border-blue-500/20 rounded-xl p-4 text-left space-y-3">
    <label className="flex min-h-[44px] gap-3 text-sm"><input type="checkbox" checked={enabled} disabled={!policy?.enabled} onChange={e=>{setEnabled(e.target.checked);onChange(e.target.checked?{...values,policy_version:policy.version}:null);}}/>Add this source's eligible Shorts to the channel queue</label>
    {!policy?.enabled && <p className="text-xs text-zinc-400">Automation is OFF or unavailable. Enable and review the standing policy in Publishing Queue first. Normal clipping is unchanged.</p>}
    {enabled && <>
      <p className="text-xs text-amber-200 break-all">This source only · channel {policy.channel_id} · policy v{policy.version}. Planned visibility: private until public release. Calendar: {policy.posts_per_day === 2 ? 'up to two per day (01:30 and 05:30 IST)' : 'one per day (05:30 IST)'}. The queue proposes times but does not authorize uploads. Review the finished Shorts and approve their exact files, details and times once as a batch. Only then can OpenShorts upload them privately for later public release.</p>
      <label className="block text-sm">Content ownership/basis<select className={field} required value={values.content_basis} onChange={e=>update({...values,content_basis:e.target.value})}><option value="">Choose</option><option value="original">My original material</option><option value="licensed_transformative">Licensed material with substantive original transformation</option></select></label>
      <label className="block text-sm">Topic / comparable format<input className={field} required minLength={3} maxLength={80} value={values.topic} onChange={e=>update({...values,topic:e.target.value})}/></label>
      <label className="block text-sm">Actual source context and original contribution<textarea className={field} required minLength={3} maxLength={1000} value={values.source_context} onChange={e=>update({...values,source_context:e.target.value})}/></label>
      {[['made_for_kids','Source is made for kids'],['synthetic_media','Realistic altered / synthetic media in this source'],['paid_promotion','Paid promotion in this source']].map(([key,label])=><label key={key} className="block text-sm">{label}<select className={field} required value={values[key]===null?'':values[key]?'yes':'no'} onChange={e=>update({...values,[key]:e.target.value===''?null:e.target.value==='yes'})}><option value="">Choose truthfully</option><option value="yes">Yes</option><option value="no">No</option></select></label>)}
      {[['rights','I own or hold rights to upload this material to this channel'],['repurpose','My authorization covers clipping, repurposing and scheduled public distribution'],['historical_uploads_checked','I checked that these source moments have not already been uploaded manually'],['no_unresolved_concerns','No unresolved copyright, reused-content, factual or disclosure concerns apply']].map(([key,label])=><label className="flex gap-3 min-h-[44px] text-xs" key={key}><input type="checkbox" required checked={values[key]} onChange={e=>update({...values,[key]:e.target.checked})}/>{label}</label>)}
      <p className="text-xs text-zinc-400">If different moments require different disclosures, do not authorize the entire source; use individual manual review. Rights do not guarantee YouTube monetization eligibility.</p>
    </>}
  </section>;
}
