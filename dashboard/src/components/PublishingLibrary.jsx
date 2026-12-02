import React, { useState } from 'react';
import { getApiUrl } from '../config';

export default function PublishingLibrary({ onOpen, disabled }) {
    const [open, setOpen] = useState(false);
    const [jobs, setJobs] = useState([]);
    const [message, setMessage] = useState('');
    async function toggle() {
        if (open) { setOpen(false); return; }
        setOpen(true);
        setMessage('Loading saved packs…');
        try {
            const response = await fetch(getApiUrl('/api/generated'));
            if (!response.ok) throw new Error('Saved packs are available from the local loopback website only.');
            const data = await response.json();
            setJobs(data.jobs);
            setMessage(data.jobs.length ? '' : 'No publishing packs yet. Generate clips to create one.');
        } catch (error) { setMessage(error.message); }
    }
    async function select(jobId) {
        try { await onOpen(jobId); setOpen(false); }
        catch (error) { setMessage(error.message); }
    }
    return (
        <div className="relative">
            <button type="button" disabled={disabled} aria-expanded={open} onClick={toggle}
                className="text-sm text-yellow-300 disabled:opacity-40">Saved publishing packs</button>
            {open && <section aria-label="Saved publishing packs" className="absolute top-9 left-0 w-80 max-h-80 overflow-y-auto rounded-lg bg-zinc-900 border border-white/20 p-3 shadow-xl z-50">
                {jobs.map(job => <button type="button" key={job.job_id} onClick={() => select(job.job_id)}
                    className="block w-full text-left text-sm text-white border-b border-white/10 py-3 break-words">
                    {job.title}<span className="block text-xs text-zinc-400">{job.clip_count} clips · {job.created_at.slice(0, 10)} · {job.job_id.slice(0, 8)}</span>
                </button>)}
                <p role="status" className="text-xs text-zinc-400">{message}</p>
            </section>}
        </div>
    );
}
