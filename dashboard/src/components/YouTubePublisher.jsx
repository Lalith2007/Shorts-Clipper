import React, {useEffect, useRef, useState} from 'react';
import {CheckCircle2, ChevronLeft, ChevronRight, FileVideo, Plus, RefreshCw, Search} from 'lucide-react';
import {getApiUrl} from '../config';

const field = 'w-full min-w-0 min-h-[44px] rounded-lg border border-white/20 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400';
const button = 'inline-flex min-h-[44px] items-center justify-center gap-2 rounded-lg border border-white/20 px-4 py-2 text-sm font-medium text-zinc-100 hover:bg-white/10 disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400';
const primary = button + ' bg-blue-600 border-blue-500 text-white hover:bg-blue-700';
const panel = 'min-w-0 rounded-2xl border border-white/10 bg-zinc-900/50 p-4 sm:p-6';
const editable = ['title','description','hashtags','tags','category_id','made_for_kids','synthetic_media','paid_promotion','rights_confirmed','preview_reviewed','historical_upload_reviewed','publish_at'];
const pageSize = 8;
const states = {draft:'Needs review',ready:'Ready for review',blocked:'Needs attention',approved:'Waiting to upload',initiating:'Starting upload',uploading:'Uploading',paused:'Paused',verifying:'Checking YouTube',scheduled:'Scheduled',private_test_uploaded:'Uploaded privately',uploaded:'Uploaded and verified',failed:'Upload failed',needs_investigation:'Check original upload'};

async function request(path, payload, csrfToken, signal) {
  const response = await fetch(getApiUrl('/api/youtube-publisher' + path), {
    cache:'no-store', signal,
    ...(payload !== undefined ? {method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken || ''}, body:JSON.stringify(payload)} : {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Publisher request failed. Check the saved queue before retrying.');
  return data;
}

function titleFor(clip) {
  return clip.title && !/^[a-f0-9-]{36}$/i.test(clip.title) ? clip.title : 'Untitled Short';
}

function StepHeading({number, title, children}) {
  return <div className="flex items-start gap-3 mb-5">
    <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-blue-500/15 text-sm font-bold text-blue-300" aria-hidden="true">{number}</span>
    <div className="min-w-0"><h2 className="font-semibold text-lg text-white"><span className="sr-only">{number}. </span>{title}</h2>{children && <p className="mt-1 text-sm text-zinc-400">{children}</p>}</div>
  </div>;
}

function Draft({row, selected, select, action, busy, onDirty}) {
  const [open, setOpen] = useState(!row.intent_at && ['draft','ready','blocked'].includes(row.state));
  const [values, setValues] = useState(() => Object.fromEntries(editable.map(key => [key, row[key] ?? (key === 'publish_at' ? '' : null)])));
  const [choice, setChoice] = useState(row.metadata_choice || '');
  const locked = !!row.intent_at || row.state === 'approved';
  const set = (key, value) => {onDirty(); setValues(old => ({...old, [key]:value}));};
  const reviewed = ['draft','ready'].includes(row.state) && ['made_for_kids','synthetic_media','paid_promotion'].every(key => typeof row[key] === 'boolean');
  return <article className={'min-w-0 rounded-xl border p-4 sm:p-5 space-y-4 ' + (selected ? 'border-blue-400/40 bg-blue-500/5' : 'border-white/15')} aria-label={row.filename}>
    <div className="flex flex-wrap items-start justify-between gap-3">
      <label className="flex min-h-[44px] min-w-0 items-start gap-3 cursor-pointer">
        <input className="h-5 w-5 mt-1 shrink-0" type="checkbox" aria-label={`Select ${row.filename}`} checked={selected} disabled={locked} onChange={event => select(event.target.checked)}/>
        <span className="min-w-0"><span className="block text-base font-semibold break-words">{titleFor(row)}</span><span className="block text-xs text-zinc-400 mt-1">Clip {row.clip_index + 1}{!locked && (selected ? ' · Included in this plan' : ' · Not selected')}</span></span>
      </label>
      <span className={'rounded-full px-3 py-1 text-xs font-medium ' + (reviewed && !locked ? 'bg-emerald-500/10 text-emerald-300' : 'bg-white/5 text-zinc-300')}>{reviewed && !locked ? 'Details saved' : (states[row.state] || row.state)}</span>
    </div>
    <div className="grid gap-4 sm:grid-cols-[150px_minmax(0,1fr)]">
      <video className="w-full max-w-[150px] max-h-64 rounded-lg bg-black" controls preload="none" src={getApiUrl(`/api/generated/${encodeURIComponent(row.job_id)}/clips/${encodeURIComponent(row.filename)}`)} aria-label={`Preview ${row.filename}`}/>
      <div className="space-y-3 min-w-0">
        <p className="text-sm leading-relaxed text-zinc-300">{row.state === 'draft' ? 'Playback is available here. Edit only what needs changing; unanswered disclosures can be answered together below.' : row.notice}</p>
        {row.conflict && !row.metadata_choice && <p role="alert" className="text-sm text-amber-200">The saved text and manifest disagree. Choose which details to use below.</p>}
        <div className="flex flex-wrap gap-2">
          <button className={primary} aria-expanded={open} onClick={() => setOpen(value => !value)}>{open ? 'Close details' : 'Review details'}</button>
          {!locked && row.publish_at && <a className={button} href={`#scheduled-review/${row.id}`}>Open scheduled owner review</a>}
          {row.video_id && <a className={button} href={`https://www.youtube.com/watch?v=${row.video_id}`} target="_blank" rel="noopener noreferrer">View on YouTube</a>}
          {!locked && <button className={button} disabled={busy} onClick={() => action('/remove', {id:row.id, version:row.version})}>Remove from review</button>}
        </div>
        <details className="text-xs text-zinc-400"><summary className="cursor-pointer min-h-[44px] flex items-center">File identity & technical details</summary>
          <dl className="space-y-2 break-all"><div><dt>Filename</dt><dd>{row.filename}</dd></div><div><dt>SHA-256</dt><dd>{row.sha256}</dd></div><div><dt>Job / channel</dt><dd>{row.job_id} / {row.channel_id}</dd></div></dl>
          {row.notice && <p className="mt-2 break-words">{row.notice}</p>}
        </details>
      </div>
    </div>
    {open && <form className="border-t border-white/10 pt-5 space-y-4" onSubmit={event => {
      event.preventDefault();
      const changes = Object.fromEntries(Object.entries(values).filter(([key,value]) => value !== null && value !== (row[key] ?? (key === 'publish_at' ? '' : null))));
      if ('publish_at' in changes) changes.publish_at ||= null;
      if (row.schedule_requires_resolution && !values.publish_at) changes.publish_at = null;
      if (choice && choice !== row.metadata_choice) changes.metadata_choice = choice;
      if (Object.keys(changes).length) action('/edit', {id:row.id, version:row.version, changes});
      else onDirty(false);
    }}>
      {row.conflict && <section className="space-y-2 text-sm text-amber-200">
        <p>Compare both saved versions and choose one. Neither original will be overwritten.</p>
        <details><summary className="min-h-[44px] cursor-pointer">Compare saved text and manifest</summary><pre className="whitespace-pre-wrap break-words text-xs">Manifest: {JSON.stringify(row.manifest,null,2)}{'\n'}Text: {JSON.stringify(row.text,null,2)}</pre></details>
        <label className="block">Metadata source<select className={field} required value={choice} disabled={locked} onChange={event => {
          const source = event.target.value; setChoice(source); onDirty();
          if (source) setValues(old => ({...old, ...Object.fromEntries(editable.filter(key => Object.hasOwn(row[source],key)).map(key => [key,row[source][key]]))}));
        }}><option value="">Choose a version</option><option value="manifest">Use manifest fields</option><option value="text">Use human-readable text fields</option></select></label>
      </section>}
      {[['title','Title',100],['description','Description',5000],['hashtags','Hashtags (space-separated)',1000]].map(([key,label,max]) => <label className="block text-sm space-y-1" key={key}><span>{label}</span>{key === 'description'
        ? <textarea className={field} rows={4} value={values[key] || ''} disabled={locked} required maxLength={max} onChange={event => set(key,event.target.value)}/>
        : <input className={field} value={values[key] || ''} disabled={locked} required={key === 'title'} maxLength={max} onChange={event => set(key,event.target.value)}/>}</label>)}
      <fieldset className="space-y-3"><legend className="font-medium text-sm mb-3">Required YouTube questions</legend>
        <div className="grid sm:grid-cols-3 gap-3">{[['made_for_kids','Made for kids'],['synthetic_media','Realistic altered / synthetic media'],['paid_promotion','Paid promotion']].map(([key,label]) => <label className="block text-sm space-y-1" key={key}><span>{label}</span><select className={field} disabled={locked} value={values[key] === null ? '' : values[key] ? 'yes' : 'no'} onChange={event => set(key,event.target.value === '' ? null : event.target.value === 'yes')}><option value="">Choose an answer</option><option value="yes">Yes</option><option value="no">No</option></select></label>)}</div>
        {[['preview_reviewed','Optional: I personally previewed this exact clip and checked metadata accuracy']].map(([key,label]) => <label className="flex items-start gap-3 min-h-[44px] text-sm" key={key}><input className="h-5 w-5 mt-1 shrink-0" type="checkbox" disabled={locked} checked={!!values[key]} onChange={event => set(key,event.target.checked)}/><span className="pt-1">{label}</span></label>)}
      </fieldset>
      <details className="text-sm"><summary className="min-h-[44px] cursor-pointer py-3 text-zinc-300">More options: tags, category & custom date</summary><div className="space-y-3 pt-2">
        <label className="block">Studio tags (comma-separated; no # prefixes)<input className={field} disabled={locked} maxLength={500} value={values.tags || ''} onChange={event => set('tags',event.target.value)}/></label>
        <label className="block">Category<select className={field} disabled={locked} value={values.category_id} onChange={event => set('category_id',event.target.value)}>{[['22','People & Blogs'],['20','Gaming'],['24','Entertainment'],['10','Music'],['1','Film & Animation'],['17','Sports'],['27','Education'],['28','Science & Technology'],['23','Comedy'],['2','Autos & Vehicles'],['15','Pets & Animals'],['19','Travel & Events'],['25','News & Politics'],['26','Howto & Style'],['29','Nonprofits & Activism']].map(([value,label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <label className="block">Publication date/time with explicit offset (blank: automatic proposal)<input className={field} disabled={locked} value={values.publish_at || ''} placeholder="2026-11-20T05:30:00+05:30" onChange={event => set('publish_at',event.target.value)}/></label>
        <p className="text-xs text-zinc-400">{row.schedule_notice} Saving a blank date explicitly requests a fresh time proposal. Original pack dates stay unchanged.</p>
      </div></details>
      {!locked && <button className={primary} disabled={busy}>Save details</button>}
      {locked && <p className="text-sm text-amber-200">This upload snapshot is locked. Use YouTube Studio for changes after an upload attempt; the app will not create a replacement upload.</p>}
    </form>}
    {row.research && <details className="border-t border-white/10 pt-2 text-sm"><summary className="cursor-pointer min-h-[44px] py-3">Hashtag suggestions & sources</summary>
      <p className="text-xs leading-relaxed text-zinc-400">{row.research.caveat} {row.research.message} Research date: {row.research.researched_at || 'No live evidence'}. Status: {row.research.status}. Your existing hashtags are kept.</p>
      {!locked && <button className={button + ' mt-3'} disabled={busy} onClick={() => action('/research',{id:row.id,version:row.version,refresh:true})}>Refresh hashtags</button>}
      {row.research.recommendations?.map(tag => <div key={tag.hashtag} className="py-3 space-y-2 break-words"><p>{tag.hashtag} — {tag.label}</p>{tag.sources?.map(source => <p key={source.url} className="text-xs"><a href={source.url} target="_blank" rel="noopener noreferrer" className="underline">Sample source</a> · {source.published_at} · sampled views: {source.views ?? 'Unavailable'}</p>)}
        {!locked && <button className={button} disabled={busy} onClick={() => action('/hashtags/accept',{id:row.id,version:row.version,tags:[tag.hashtag]})}>Add {tag.hashtag}</button>}
      </div>)}
    </details>}
  </article>;
}

export default function YouTubePublisher({csrfToken,packJobId=null}) {
  const [data,setData] = useState(null), [busy,setBusy] = useState(false), [message,setMessage] = useState('');
  const [file,setFile] = useState(null), [authUrl,setAuthUrl] = useState('');
  const [catalog,setCatalog] = useState([]), [catalogLoaded,setCatalogLoaded] = useState(false), [search,setSearch] = useState(''), [page,setPage] = useState(0);
  const [selected,setSelected] = useState([]), [preview,setPreview] = useState(null), [authorizedIds,setAuthorizedIds] = useState([]);
  const [omitDraftDates,setOmitDraftDates] = useState(false);
  const [replanDraftDates,setReplanDraftDates] = useState(false);
  const [dirty,setDirty] = useState({}), [unanswered,setUnanswered] = useState({});
  const [preparedPack,setPreparedPack] = useState(null);
  const [destination,setDestination] = useState(''), [perDay,setPerDay] = useState(1), [lead,setLead] = useState(120);
  const mode = destination === 'scheduled_public' ? 'schedule' : 'upload';
  const visibility = mode === 'schedule' ? 'private' : destination;
  const resultsRef = useRef(null), reviewRef = useRef(null), approvalRef = useRef(null);
  const drafts = (data?.drafts || []).filter(row => row.channel_id === data.channel?.id && (!packJobId || row.job_id === packJobId));
  const candidates = drafts.filter(r => r.channel_id === data?.channel?.id && !r.intent_at && ['draft','ready','blocked'].includes(r.state));
  const plannedRows = candidates.filter(r => selected.includes(r.id));
  const unsaved = plannedRows.some(r => dirty[r.id] === r.version);
  const connected = data?.state === 'connected';
  const matching = catalog.filter(clip => (!packJobId || clip.job_id === packJobId) && `${titleFor(clip)} ${clip.filename || ''} ${clip.job_id} clip ${clip.clip_index + 1}`.toLowerCase().includes(search.trim().toLowerCase()));
  const pages = Math.max(1,Math.ceil(matching.length / pageSize)), currentPage = Math.min(page,pages - 1);
  const visible = matching.slice(currentPage * pageSize,(currentPage + 1) * pageSize);

  useEffect(() => {
    const abort = new AbortController(); let stopped = false, timer;
    const poll = async () => {
      let delay = 5000;
      try {
        const result = await request('/status',undefined,undefined,abort.signal);
        if (!stopped) {setData(result); if (result.state === 'connected') setAuthUrl(''); if (['authorizing','confirm_channel'].includes(result.state)) delay = 2000;}
      } catch (error) {if (!stopped && error.name !== 'AbortError') setMessage(error.message);}
      if (!stopped) timer = setTimeout(poll,delay);
    };
    poll(); return () => {stopped = true; abort.abort(); clearTimeout(timer);};
  },[]);
  useEffect(() => {
    if (catalogLoaded) {resultsRef.current?.focus({preventScroll:true}); resultsRef.current?.scrollIntoView({block:'start'});}
  },[catalogLoaded]);
  const focusStep = ref => requestAnimationFrame(() => {ref.current?.focus({preventScroll:true}); ref.current?.scrollIntoView({block:'start'});});
  const invalidate = (discard=true) => {
    if (discard && preview?.preview_id) request('/preview/discard',{preview_id:preview.preview_id},csrfToken).catch(() => {}); // Non-sending; server expiry is the fallback.
    setPreview(null); setAuthorizedIds([]);
  };
  const action = async (path,payload) => {
    setBusy(true); setMessage(''); invalidate(path !== '/batch/authorize');
    try {
      const result = await request(path,path === '/catalog' ? undefined : payload,csrfToken);
      if (path === '/catalog') {setCatalog(result.clips || []); setCatalogLoaded(true); setPage(0);}
      else if (path === '/connect') setAuthUrl(result.authorization_url);
      else if (result.drafts) setData(result);
      if (!result.drafts && !['/catalog','/connect','/batch/plan'].includes(path)) setData(await request('/status'));
      if (path === '/prepare') {setSelected(old => [...new Set([...old,result.id])]); focusStep(reviewRef);}
      if (path === '/prepare-pack') {setPreparedPack(result); setSelected(result.ids); focusStep(reviewRef);}
      if (path === '/batch/authorize') {invalidate(false); setSelected([]); focusStep(reviewRef);}
      return result;
    } catch (error) {setMessage(error.message); return null;}
    finally {setBusy(false);}
  };

  return <div role="region" aria-label="YouTube publisher workspace" tabIndex={0} className="h-full min-h-0 w-full overflow-y-auto overscroll-contain text-zinc-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400 focus-visible:-outline-offset-2">
    <div className="max-w-6xl mx-auto min-w-0 p-4 sm:p-6 lg:p-8 pb-16 space-y-6">
      <header className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3"><div><h1 className="text-2xl font-bold tracking-tight text-white">YouTube Auto-Publisher</h1><p className="mt-2 text-sm text-zinc-400">Choose your Shorts, check the details, then approve the upload.</p></div>
          {!connected && <a className={button} href={getApiUrl('/api/youtube-publisher/setup')} target="_blank" rel="noopener">Setup guide</a>}
        </div>
        <p className="text-sm text-zinc-300">Nothing uploads until you approve the final plan.</p>
        {packJobId && <p className="text-sm text-zinc-300">Showing one saved pack. Open <strong>YouTube Auto-Publisher</strong> in the sidebar to review clips across jobs.</p>}
        <ol aria-label="Publishing steps" className="grid grid-cols-3 gap-2 border-b border-white/10 pb-4 text-xs sm:text-sm">{['Choose clips','Review details','Approve upload'].map((label,index) => <li key={label} className={'flex gap-2 items-center ' + ((preview ? 2 : drafts.length ? 1 : 0) === index ? 'text-blue-300' : 'text-zinc-400')}><span className="font-semibold">{index + 1}.</span>{label}</li>)}</ol>
      </header>
      {message && <p role="alert" className="rounded-xl border border-amber-400/20 bg-amber-500/10 p-4 text-sm leading-relaxed text-amber-200 break-words">{message}</p>}
      {!data ? <p role="status">Loading publisher…</p> : <>
        <section aria-label="Publisher connection" className={connected ? 'min-w-0 space-y-2' : panel + ' space-y-4'}>
          {data.channel ? <>
            <div className="flex flex-wrap items-center justify-between gap-2"><p className="flex items-center gap-2 text-sm"><CheckCircle2 className="text-emerald-400 shrink-0" size={18}/><span>Connected to <strong>{data.channel.title}</strong></span></p><span className="text-xs text-zinc-400">YouTube Growth stays read-only</span></div>
            <details className="text-sm text-zinc-400"><summary className="cursor-pointer min-h-[44px] py-3">Connection settings</summary><div className="space-y-3 pb-3">
              <p className="font-mono text-xs break-all">Publisher channel: {data.channel.id}</p>
              <p className="text-xs leading-relaxed">Credentials and upload sessions stay in your native OS keyring, not browser storage. {data.country_notice}</p>
              <div className="flex flex-wrap gap-2"><a className={button} href={getApiUrl('/api/youtube-publisher/setup')} target="_blank" rel="noopener">Setup guide</a><button className={button} disabled={busy} onClick={() => action('/disconnect',{})}>Disconnect publisher only</button></div>
            </div></details>
          </> : <>
            <h2 className="text-lg font-semibold">Connect your YouTube channel</h2><p className="text-sm text-zinc-400">Use the separate Publisher Desktop OAuth JSON. Connecting does not upload anything.</p><p className="text-sm text-amber-200">{data.notice}</p>
            <label className="block text-sm space-y-2"><span>Publisher Desktop OAuth client JSON</span><input type="file" className={field} accept="application/json,.json" onChange={event => setFile(event.target.files?.[0] || null)}/></label>
            <div className="flex gap-2 flex-wrap"><button className={primary} disabled={busy || !file || file.size > 20000 || ['authorizing','confirm_channel'].includes(data.state)} onClick={async () => {
              try {await action('/connect',{client_config:JSON.parse(await file.text())}); setFile(null);}
              catch {setMessage('Choose a valid Desktop OAuth JSON under 20 KB.');}
            }}>Prepare publisher sign-in</button>
              {authUrl && <a className={button} href={authUrl} target="_blank" rel="noopener noreferrer">Open publisher Google sign-in</a>}
              {data.channels?.map(channel => <button className={button} disabled={busy} key={channel.id} onClick={() => action('/confirm',{channel_id:channel.id})}>Confirm publisher channel {channel.title} ({channel.id})</button>)}
              {['authorizing','confirm_channel','error'].includes(data.state) && <button className={button} disabled={busy} onClick={() => {setAuthUrl(''); action('/cancel',{});}}>Cancel publisher sign-in</button>}
            </div>
            <p className="text-xs text-zinc-400">Growth stays read-only. Credentials are not saved in browser storage. Channel country is not changed.</p>
          </>}
        </section>

        <fieldset disabled={busy} className="min-w-0 space-y-6">
        {packJobId && <section className={panel + ' space-y-3'} aria-label="Saved pack handoff">
          <h2 className="text-lg font-semibold">Review this saved pack</h2>
          <p className="text-sm text-zinc-300">Prepare finished clips from this pack together, then review them and approve one exact YouTube batch. This step does not upload anything.</p>
          <button type="button" className={primary} disabled={busy || !connected || !csrfToken} onClick={() => action('/prepare-pack',{job_id:packJobId})}>Prepare saved pack for review</button>
          {preparedPack && <><p role="status" className="text-sm">{preparedPack.ids.length} prepared for review · {preparedPack.blocked.length} need attention</p>
            <ul className="text-sm text-amber-200 space-y-1">{preparedPack.blocked.map(clip => <li key={clip.clip_index}>Clip {clip.clip_index + 1}: {clip.reason}</li>)}</ul></>}
        </section>}

        <section className={panel} aria-label="Choose saved clips">
          <StepHeading number={1} title="Choose your clips">Find finished Shorts saved by OpenShorts. Adding one here does not upload it.</StepHeading>
          <div className="flex flex-wrap gap-3 items-end">
            <button className={primary} disabled={busy} onClick={() => action('/catalog',{})}><RefreshCw size={16} aria-hidden="true"/>{catalogLoaded ? 'Refresh clips' : 'Find saved clips'}</button>
            {catalogLoaded && <label className="flex-1 min-w-0 basis-52 text-sm space-y-1"><span>Search saved clips</span><span className="relative block"><Search size={16} className="absolute top-3.5 left-3 text-zinc-400" aria-hidden="true"/><input className={field + ' pl-9'} value={search} onChange={event => {setSearch(event.target.value); setPage(0);}} placeholder="Search by title or filename"/></span></label>}
          </div>
          {!catalogLoaded ? <p className="mt-5 text-sm text-zinc-400">Your saved videos will appear here. No new video will be generated.</p> : <div className="mt-5">
            <h3 ref={resultsRef} tabIndex={-1} className="text-sm font-medium text-zinc-300 scroll-mt-6 focus-visible:outline focus-visible:outline-blue-400" aria-live="polite">{matching.length} {search ? 'matching' : 'saved'} {matching.length === 1 ? 'clip' : 'clips'}</h3>
            {visible.length === 0 && <p className="py-6 text-sm text-zinc-400">{search ? 'No clips match this search. Try a different title.' : 'No saved clips found. Generate and save a Short first, then refresh.'}</p>}
            <ul className="divide-y divide-white/10 mt-2">{visible.map((clip,index) => {
              const added = drafts.some(row => row.job_id === clip.job_id && row.clip_index === clip.clip_index);
              return <li key={clip.job_id + ':' + (clip.clip_index ?? index)} className="flex flex-wrap items-center gap-3 py-4">
                <span className="hidden sm:flex h-11 w-11 shrink-0 items-center justify-center rounded-lg bg-white/5 text-zinc-400"><FileVideo size={20} aria-hidden="true"/></span>
                <div className="flex-1 min-w-0 basis-36"><h4 className="text-sm font-medium leading-relaxed break-words">{titleFor(clip)}</h4><p className="text-xs text-zinc-400 mt-1">Clip {(clip.clip_index ?? 0) + 1} · Saved on this Mac</p><details className="text-xs text-zinc-400"><summary className="cursor-pointer py-3 min-h-[44px]">File details</summary><p className="break-all pb-2">{clip.filename}<br/>Job: {clip.job_id}</p></details></div>
                {clip.error ? <p className="w-full text-sm text-amber-200">{clip.error}</p> : <button className={button + ' shrink-0'} aria-label={added ? `${titleFor(clip)} is already in review` : `Add ${titleFor(clip)} to review`} disabled={busy || !connected || added} onClick={() => action('/prepare',{job_id:clip.job_id,clip_index:clip.clip_index})}>{added ? <CheckCircle2 size={16} aria-hidden="true"/> : <Plus size={16} aria-hidden="true"/>}{added ? 'In review' : 'Add to review'}</button>}
              </li>;
            })}</ul>
            {matching.length > pageSize && <nav aria-label="Saved clips pages" className="flex flex-wrap justify-between items-center gap-3 border-t border-white/10 pt-4"><p className="text-xs text-zinc-400">Showing {currentPage * pageSize + 1}–{Math.min((currentPage + 1) * pageSize,matching.length)} of {matching.length}</p><div className="flex gap-2"><button className={button} aria-label="Previous page of clips" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}><ChevronLeft size={16} aria-hidden="true"/>Previous</button><button className={button} aria-label="Next page of clips" disabled={currentPage === pages - 1} onClick={() => setPage(currentPage + 1)}>Next<ChevronRight size={16} aria-hidden="true"/></button></div></nav>}
          </div>}
        </section>

        {!!data.preparation_exceptions?.filter(e=>!packJobId || e.job===packJobId).length && <section className={panel} aria-label="Preparation exceptions"><h2>Preparation exceptions</h2><ul>{data.preparation_exceptions.filter(e=>!packJobId || e.job===packJobId).map((e,i)=><li className="break-words" key={e.job+':'+i}>Job {e.job}: {e.blocker}</li>)}</ul></section>}
        <section ref={reviewRef} tabIndex={-1} className={panel + ' scroll-mt-6 focus-visible:outline focus-visible:outline-blue-400'} aria-label="Review selected clips">
          <StepHeading number={2} title="Review the details">{drafts.length ? 'Finished clips from your selected workspace appear together. Playback is optional unless a clip is flagged. Select candidates to check their exact upload plan.' : 'Add a clip above to review its video, title and required YouTube answers.'}</StepHeading>
          {candidates.length > 0 && <button type="button" className={button + ' mb-4'} onClick={() => {invalidate();setSelected(candidates.slice(0,50).map(r => r.id));}}>Include {candidates.length > 50 ? 'first 50 candidates' : 'all candidates'} in review</button>}
          {drafts.length === 0 ? <p className="text-sm text-zinc-400">No clips in review yet.</p> : <div className="space-y-4">{drafts.map(row => <Draft key={row.id + ':' + row.version} row={row} busy={busy} action={action} onDirty={(changed=true) => {invalidate();setDirty(old => ({...old,[row.id]:changed ? row.version : null}));}} selected={selected.includes(row.id)} select={checked => {invalidate(); setSelected(old => checked ? [...new Set([...old,row.id])] : old.filter(id => id !== row.id));}}/>)}</div>}
        </section>

        {drafts.length > 0 && <section className={panel} aria-label="Queue controls">
          <StepHeading number={3} title="Plan the upload">Review the exact channel, details and times before you approve anything.</StepHeading>
          <div className="grid sm:grid-cols-2 gap-4"><label className="text-sm space-y-1"><span>YouTube visibility</span><select className={field} required disabled={busy} value={destination} onChange={event => {setDestination(event.target.value); setOmitDraftDates(false); setReplanDraftDates(false); invalidate();}}><option value="" disabled>Choose visibility</option><option value="public">Public — no schedule</option><option value="private">Private — no public release</option><option value="unlisted">Unlisted — anyone with the link</option><option value="scheduled_public">Scheduled public — upload privately first</option></select></label>
            <p className="text-sm text-zinc-400 self-center">{mode === 'schedule' ? 'YouTube releases the private upload at the approved time. Default: one Short per day at 05:30 IST.' : 'An upload without a schedule is reviewed separately from standing publishing.'}</p></div>
          {mode === 'upload' && plannedRows.some(r=>r.publish_at || r.schedule_requires_resolution) && <label className="flex gap-3 items-center min-h-[44px] text-sm mt-3"><input type="checkbox" checked={omitDraftDates} onChange={event => {setOmitDraftDates(event.target.checked); invalidate();}}/><span>Omit saved draft dates for this batch. Dates change only for clips you authorize.</span></label>}
          {mode === 'schedule' && <label className="flex gap-3 items-center min-h-[44px] text-sm mt-3"><input type="checkbox" checked={replanDraftDates} onChange={event => {setReplanDraftDates(event.target.checked); invalidate();}}/><span>Plan fresh dates for this batch instead of using saved dates or standing proposals.</span></label>}
          {mode === 'schedule' && <details className="mt-3 text-sm"><summary className="min-h-[44px] cursor-pointer py-3 text-zinc-300">More scheduling options</summary><div className="grid sm:grid-cols-2 gap-4 py-2">
            <label className="space-y-1"><span>Shorts per IST day</span><select className={field} value={perDay} onChange={event => {setPerDay(Number(event.target.value)); invalidate();}}><option value={1}>One — preferred 05:30 AM</option><option value={2}>Two — 01:30 AM and 05:30 AM</option></select></label>
            <label className="space-y-1"><span>Minimum lead time (minutes)</span><input className={field} type="number" min={120} max={10080} value={lead} onChange={event => {setLead(Number(event.target.value)); invalidate();}}/></label>
          </div><p className="text-xs text-zinc-400">Existing channel schedules and local reservations count. Incomplete inventory or a conflict blocks scheduling. Keep at least four hours between videos.</p></details>}
          {['made_for_kids','synthetic_media','paid_promotion'].some(k => plannedRows.some(r => r[k] == null)) && <fieldset className="mt-4 grid sm:grid-cols-3 gap-3"><legend>Answer for selected clips with missing answers only</legend>{[['made_for_kids','Audience: made for kids'],['synthetic_media','Realistic altered media'],['paid_promotion','Paid product placement']].filter(([k]) => plannedRows.some(r => r[k] == null)).map(([k,label]) => <label key={k}>{label}<select className={field} value={unanswered[k] ?? ''} onChange={e => {invalidate();setUnanswered({...unanswered,[k]:e.target.value});}}><option value="">Leave unanswered (exclude clip)</option><option value="yes">Yes</option><option value="no">No</option></select></label>)}</fieldset>}
          {plannedRows.length>50 && <p role="alert">Use at most 50 clips per plan. Remaining drafts stay in review.</p>}
          {unsaved && <p role="status">Save changed details before reviewing this selection.</p>}
          <div className="flex flex-wrap gap-3 items-center mt-4"><button className={primary} disabled={busy || unsaved || !destination || !plannedRows.length || plannedRows.length>50 || !connected} onClick={async () => {const result = await action('/batch/plan',{ids:plannedRows.map(r=>r.id),batch_versions:Object.fromEntries(plannedRows.map(r=>[r.id,r.version])),unanswered:Object.fromEntries(Object.entries(unanswered).filter(([,v])=>v).map(([k,v])=>[k,v==='yes'])),mode,visibility,posts_per_day:perDay,lead_minutes:lead,omit_draft_dates:mode==='upload' && omitDraftDates,replan_draft_dates:mode==='schedule' && replanDraftDates}); if (result) {setPreview(result);setAuthorizedIds(result.items.map(i=>i.id));focusStep(approvalRef);}}}>Review upload plan<ChevronRight size={16} aria-hidden="true"/></button><p role="status" className="text-xs text-zinc-400">{selected.length} {selected.length === 1 ? 'clip' : 'clips'} selected · This button does not upload</p></div>
        </section>}

        {preview && <section ref={approvalRef} tabIndex={-1} className={panel + ' border-blue-400/30 scroll-mt-6 space-y-5 focus-visible:outline focus-visible:outline-blue-400'} aria-label="Exact batch approval">
          <div><h2 className="text-xl font-semibold">Check your upload plan</h2><p className="text-sm mt-2">Channel: <strong>{data.channel?.id === preview.channel_id ? data.channel.title : 'Channel changed — create a new plan'}</strong></p><p className="font-mono text-xs text-zinc-400 break-all mt-1">{preview.channel_id}</p></div>
          <p className="text-sm rounded-lg bg-amber-500/10 text-amber-200 p-3">{!preview.items.length ? 'No clips are eligible in this plan. Nothing can be authorized.' : preview.mode === 'schedule' ? 'These videos upload privately first. Authorizing approves public publication at the exact times below.' : 'Approving below starts a real upload with the visibility shown. No publication time is requested.'}</p>
          {!!preview.items.length && preview.replan_draft_dates && <p className="text-sm text-amber-200">Only clips you authorize get the fresh dates shown below. Standing publishing settings are unchanged.</p>}
          {!!preview.items.length && preview.omit_draft_dates && <p className="text-sm text-amber-200">Saved draft dates will be omitted for the clips you authorize. No publication date will be sent.</p>}
          {preview.expires_at && <p className="text-xs text-zinc-400">Plan expires at {new Date(preview.expires_at*1000).toLocaleTimeString()}. No upload starts on expiry.</p>}
          {!!preview.exceptions?.length && <section><h3>Not included · needs attention</h3><ul>{preview.exceptions.map(e => <li key={e.id}>{titleFor(drafts.find(r => r.id===e.id) || {})}: {e.reason}</li>)}</ul></section>}
          {!!preview.items.length && <button className={button} onClick={() => setAuthorizedIds(preview.items.map(i=>i.id))}>Select all eligible clips</button>}
          {preview.items.map(item => <article key={item.id} className="min-w-0 border-t border-white/10 pt-4 space-y-3"><label className="flex items-center gap-3 min-h-[44px] font-medium break-words"><input type="checkbox" checked={authorizedIds.includes(item.id)} onChange={e=>setAuthorizedIds(old=>e.target.checked ? [...old,item.id] : old.filter(id=>id!==item.id))}/>{item.request.snippet?.title || item.filename}</label><p className="text-sm text-zinc-300 whitespace-pre-wrap break-words">{item.request.snippet?.description}</p>
            {item.job_id && <div className="flex flex-wrap items-center gap-3 text-sm"><video className="w-28 rounded bg-black" controls preload="none" aria-label={`Play ${item.filename} from ${item.source_title || item.job_id}`} src={getApiUrl(`/api/generated/${encodeURIComponent(item.job_id)}/clips/${encodeURIComponent(item.filename)}`)}/><p>{item.source_title || 'Saved source'} · {item.filename}<br/><small className="break-all">Job {item.job_id}</small></p></div>}
            <p className="text-sm">Initial visibility: <strong className="capitalize">{item.request.status.privacyStatus}</strong><br/>Intended publication: {item.publish_at ? `Public at ${item.publish_at} (UTC)` : item.request.status.privacyStatus === 'public' ? 'Public without a schedule' : 'No public release scheduled'}</p>
            <p className="text-sm text-zinc-300">Tags: {item.request.snippet?.tags?.join(', ') || 'None'} · Category: {item.request.snippet?.categoryId}</p>
            {item.standing && <p className="text-sm text-blue-200">Standing queue · policy v{item.standing.policy_version}. This exact file and time only. Pause and the advance-upload horizon apply.</p>}
            {item.times && <dl className="grid gap-2 sm:grid-cols-3 text-sm">{Object.entries(item.times).map(([zone,label]) => <div key={zone}><dt className="text-xs text-zinc-400">{({ist:'India',eastern:'US Eastern',pacific:'US Pacific'})[zone] || zone}</dt><dd className="font-medium mt-1">{label}</dd></div>)}</dl>}
            <p className="text-xs text-zinc-400">Made for kids: {item.request.status?.selfDeclaredMadeForKids ? 'Yes' : 'No'} · Realistic synthetic media: {item.request.status?.containsSyntheticMedia ? 'Yes' : 'No'} · Paid promotion: {item.request.paidProductPlacementDetails?.hasPaidProductPlacement ? 'Yes' : 'No'}</p>
            <details className="text-xs text-zinc-400"><summary className="cursor-pointer min-h-[44px] py-3">Exact file, tags & API request</summary><p className="break-all">{item.filename}<br/>SHA-256: {item.sha256}</p><pre className="whitespace-pre-wrap break-words mt-3">{JSON.stringify(item.request,null,2)}</pre></details>
          </article>)}
          {preview.preview_id && <div className="border-t border-white/10 pt-4 space-y-3"><p id="batch-declaration">By authorizing, I confirm I have upload rights for every checked clip, checked for previous manual uploads, and approve the files, metadata, disclosures, visibility and times shown. This does not say I watched them.</p>
            <div className="flex flex-wrap gap-2"><button className={primary} aria-describedby="batch-declaration" disabled={busy || !connected || data.channel?.id !== preview.channel_id || !authorizedIds.length || preview.items.some(i=>authorizedIds.includes(i.id) && !candidates.some(r=>r.id===i.id && r.version===i.version))} onClick={() => action('/batch/authorize',{preview_id:preview.preview_id,channel_id:preview.channel_id,ids:authorizedIds,declare:true})}>Authorize {authorizedIds.length} {preview.mode === 'schedule' ? 'scheduled public' : preview.visibility} {authorizedIds.length===1?'upload':'uploads'}</button><button className={button} disabled={busy} onClick={async () => {
              setBusy(true); setMessage('');
              try {await request('/preview/discard',{preview_id:preview.preview_id},csrfToken); invalidate(false); focusStep(reviewRef);}
              catch (error) {setMessage(error.message);}
              finally {setBusy(false);}
            }}>Discard preview</button></div>
          </div>}
        </section>}
        </fieldset>
        {data.worker_notice && <p role="alert" className="text-sm text-amber-200">{data.worker_notice}</p>}
        <details className="text-xs text-zinc-400 border-t border-white/10 pt-3"><summary className="cursor-pointer min-h-[44px] py-3">Upload limits & safety information</summary><p className="leading-relaxed">Local daily requests: {data.budgets?.[0]?.requests || 0}/2000. Insert attempts: {data.budgets?.[0]?.inserts || 0}/10. These are local safeguards, not Google project-wide quota. Do not clear history to retry. Keep this Mac running until upload and verification finish. YouTube handles the later release; processing or claims may still prevent it.</p></details>
      </>}
    </div>
  </div>;
}
