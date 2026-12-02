import { useEffect, useId, useState } from 'react';
import { getApiUrl } from '../config';

export default function FinishedQuality({ jobId, index, videoUrl, csrfToken, working, onBusy, onVersion, onBranding }) {
    const id = useId();
    const [pack, setPack] = useState(null);
    const [media, setMedia] = useState(null);
    const [method, setMethod] = useState('none');
    const [branding, setBranding] = useState(null);
    const [notice, setNotice] = useState('');
    const [busy, setBusy] = useState(false);
    useEffect(() => {
        const controller = new AbortController();
        fetch(getApiUrl(`/api/generated/${jobId}`), { signal: controller.signal })
            .then(r => r.ok ? r.json() : null).then(async data => {
                if (!data) return;
                setPack(data);
                const clip = data.clips.find(c => c.index === index);
                setBranding(clip?.branding || null);
                if (clip?.filename) {
                    const response = await fetch(getApiUrl(`/api/generated/${jobId}/clips/${clip.filename}/info`), { signal: controller.signal });
                    if (response.ok) setMedia(await response.json());
                }
            }).catch(error => { if (error.name !== 'AbortError') setNotice('Could not verify saved quality information. Reload the pack.'); });
        return () => controller.abort();
    }, [jobId, index, videoUrl]);
    const clip = pack?.clips.find(c => c.index === index);
    const source = pack?.source_quality?.acquired_stream;
    const qa = clip?.export_qa?.filename === clip?.filename ? clip?.export_qa : null;
    const unsaved = videoUrl?.startsWith('blob:') || false;
    const run = async (action) => {
        setBusy(true); onBusy(true); setNotice('');
        try { await action(); }
        catch (error) { setNotice(error.message); }
        finally { setBusy(false); onBusy(false); }
    };
    const enhance = () => {
        if (unsaved || method === 'none' || !window.confirm('Finished editing, subtitles and quality review? Create a separate enhanced variant now? Original remains saved. Sharpening/upscaling or AI synthesis cannot guarantee real detail recovery and may introduce artifacts.')) return;
        run(async () => {
            const latestResponse = await fetch(getApiUrl(`/api/generated/${jobId}`));
            if (!latestResponse.ok) throw new Error('Reload the saved pack before enhancing.');
            const latest = await latestResponse.json();
            const response = await fetch(getApiUrl(`/api/generated/${jobId}/clips/${index}/enhance`), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
                body: JSON.stringify({ revision: latest.revision, mode: method, confirmed: true }) });
            const updated = await response.json();
            if (!response.ok) throw new Error(updated.detail || 'Enhancement failed; original retained.');
            const saved = updated.clips.find(c => c.index === index);
            setPack(updated); setMethod('none'); onVersion(getApiUrl(`/api/generated/${jobId}/clips/${saved.filename}`));
            setNotice('Separate enhanced variant saved. Original retained; inspect quality and artifacts before publishing.');
        });
    };
    return <details className="mb-4 rounded-lg border border-white/10 p-3 text-xs text-zinc-300">
        <summary className="cursor-pointer">Quality, original versions & branding</summary>
        {unsaved && <p id={`${id}-unsaved`} role="alert" className="mt-2">Current preview is an unsaved browser render. Download it before leaving. Enhancement is unavailable until these edits are saved.</p>}
        {media && <p className="mt-2">{unsaved ? 'Last saved file' : 'Current actual file'}: {media.width}×{media.height} · {Number(media.fps).toFixed(3)} FPS · {media.codec} / {media.pix_fmt} · {media.audio ? `${media.audio.codec_name}, ${media.audio.sample_rate} Hz, ${media.audio.channels} channel(s)` : 'no audio stream'}. {media.bitrate ? `${Math.round(Number(media.bitrate)/1000)} kb/s video.` : 'Video bitrate unavailable.'}</p>}
        {qa && <section className="mt-2" aria-label="Saved export QA">
            <p><strong>Saved export QA: {qa.status}</strong> · {qa.filename} · {qa.loudness_lufs == null ? 'Loudness unavailable' : `${qa.loudness_lufs} LUFS`}</p>
            {qa.reasons.length > 0 && <ul className="list-disc ml-5">{qa.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>}
            <p>Advisory delivery check only. It does not resize files or control publishing.</p>
        </section>}
        {source && <p className="mt-2">Acquired source: {source.width}×{source.height} · {Number(source.fps).toFixed(3)} FPS · {source.codec} / {source.pix_fmt} · transfer {source.color_transfer || 'unspecified'}. {pack.source_quality.download_reencoded === false ? 'Original streams downloaded without enhancement or video re-encoding.' : 'See the saved diagnostics; acquisition re-encoding status is not verified for this older pack.'}</p>}
        {pack?.source_quality?.fallback_reasons?.length > 0 && <p className="mt-2">Next-best original-stream fallback: {pack.source_quality.fallback_reasons.join('; ')}.</p>}
        <p className="mt-2">A native vertical crop has fewer pixels than its landscape source. New generation does not upscale or sharpen. This editor exports SDR, not HDR. Visual edits encode H.264; saving restores compatible original audio, or uses AAC 320 kb/s when conversion is necessary. Previous versions remain saved.</p>
        {clip && <a className="block mt-2 text-primary underline" href={getApiUrl(`/api/generated/${jobId}/clips/${clip.original_filename}`)} download>Download original saved Short</a>}
        <fieldset disabled={busy || working || !csrfToken} className="mt-3 space-y-2">
            <label className="block" htmlFor={`${id}-method`}>After editing/subtitles and quality review</label>
            <select id={`${id}-method`} value={method} onChange={e => setMethod(e.target.value)} className="input-field">
                <option value="none">Keep Original Quality (default)</option><option value="lanczos">Optional Lanczos upscale/sharpen</option>
                <option value="realesrgan">Optional local Real-ESRGAN</option><option value="realesrgan_crisp">Optional local Real-ESRGAN + crisp contrast</option>
            </select>
            <button type="button" disabled={method === 'none' || !clip || unsaved} aria-describedby={unsaved ? `${id}-unsaved` : undefined} onClick={enhance} className="btn-secondary">{busy ? 'Exporting…' : 'Enhance Quality — separate version'}</button>
            <p>No model downloads or paid calls. Local enhancement can take minutes. Missing/incompatible AI weights cause an error, not silent fallback.</p>
            {branding?.enabled && <>
                <label className="block" htmlFor={`${id}-corner`}>Move branding if it obstructs important content</label>
                <select id={`${id}-corner`} value={branding.position} onChange={e => setBranding({ ...branding, position: e.target.value })} className="input-field"><option value="top-left">Upper left</option><option value="top-right">Upper right</option></select>
                <label className="block" htmlFor={`${id}-opacity`}>Opacity: {Math.round(branding.opacity * 100)}%</label>
                <input id={`${id}-opacity`} type="range" min="3" max="20" value={Math.round(branding.opacity * 100)} onChange={e => setBranding({ ...branding, opacity: Number(e.target.value)/100 })} />
                <label className="block" htmlFor={`${id}-size`}>Size: {branding.size}px at 1080-wide output</label>
                <input id={`${id}-size`} type="range" min="30" max="100" value={branding.size} onChange={e => setBranding({ ...branding, size: Number(e.target.value) })} />
                <button type="button" className="btn-secondary" onClick={() => run(async () => { await onBranding(branding); setNotice('Branding variant exported once from the clean base; previous versions retained.'); })}>Export adjusted branding</button>
            </>}
        </fieldset>
        {clip?.enhancement && <p className="mt-2">{clip.enhancement.notice}</p>}
        <p role="status" className="mt-2">{notice}</p>
    </details>;
}
