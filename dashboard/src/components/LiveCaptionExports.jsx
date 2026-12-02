import { useEffect, useState } from 'react';
import { getApiUrl } from '../config';
import { exportLiveCaptions } from '../lib/liveCaptionExport';

export default function LiveCaptionExports({ csrfToken }) {
    const [notice, setNotice] = useState('');
    const [download, setDownload] = useState(null);
    const [paused, setPaused] = useState(false);
    useEffect(() => {
        if (!csrfToken || paused) return;
        const controller = new AbortController();
        const seen = new Set();
        let timer;
        const poll = async () => {
            let failed = false;
            let jobId;
            try {
                const response = await fetch(getApiUrl('/api/live'), { signal: controller.signal });
                if (!response.ok) return;
                const state = await response.json();
                const row = state.highlights?.find(item => item.status === 'ready' && item.job_id && !seen.has(item.job_id));
                if (row) {
                    jobId = row.job_id;
                    seen.add(row.job_id);
                    if (seen.size > 200) seen.delete(seen.values().next().value);
                    setNotice('Checking cached live captions. Keep this website open for automatic export.');
                    const saved = await exportLiveCaptions(row.job_id, csrfToken, controller.signal, setDownload);
                    setNotice(saved ? 'Animated live captions saved. Use Review in OpenShorts on the live highlight to check framing, words, watermark and publishing details.' : 'Live draft retained. If captions are unavailable or an export was interrupted, use Subtitles for manual review and export.');
                }
            } catch (error) {
                if (error.retryable) {
                    seen.delete(jobId);
                    setNotice('Animated captions are waiting for the existing local media worker. Rolling capture remains bounded.');
                } else if (!controller.signal.aborted) {
                    setNotice(`Automatic caption export stopped: ${error.message}. Original and previous versions retained. No automatic retry.`);
                    setPaused(true);
                    failed = true;
                }
            } finally {
                if (!controller.signal.aborted && !failed) timer = setTimeout(poll, 2000);
            }
        };
        poll();
        return () => { controller.abort(); clearTimeout(timer); };
    }, [csrfToken, paused]);
    if (!notice && !download) return null;
    return <aside className="mx-auto max-w-5xl rounded-xl border border-white/10 p-3 my-3 text-sm text-zinc-300" aria-label="Automatic live caption exports">
        <p role="status">{notice}</p>
        {download && <a className="block underline mt-2" href={download} download="live-captioned.mp4">Download unsaved captioned MP4 before leaving</a>}
        {paused && <button type="button" className="mt-2 underline" onClick={() => {
            if (download) URL.revokeObjectURL(download);
            setDownload(null); setPaused(false);
        }}>I have downloaded any unsaved MP4; continue with other highlights</button>}
    </aside>;
}
