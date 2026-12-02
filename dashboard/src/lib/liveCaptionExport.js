import { getApiUrl } from '../config';

async function jsonResponse(response) {
    const data = await response.json();
    if (!response.ok) {
        const error = new Error(typeof data.detail === 'string' ? data.detail : 'Caption export could not be saved. Previous files retained.');
        error.retryable = response.status === 423;
        throw error;
    }
    return data;
}

// Same renderer and bounded multipart archive as manual exports. Never publish or call an AI provider.
export async function exportLiveCaptions(jobId, csrfToken, signal, onRendered, renderer) {
    signal = signal ? AbortSignal.any([signal, AbortSignal.timeout(600000)]) : AbortSignal.timeout(600000);
    const packUrl = getApiUrl(`/api/generated/${jobId}`);
    let pack = await jsonResponse(await fetch(packUrl, { signal }));
    const clip = pack.clips.find(item => item.automatic_captions?.status === 'pending');
    if (!clip || clip.render_layers || clip.details?.status === 'user_edited') return null;
    const url = `${packUrl}/clips/${clip.index}`;
    const headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken };
    pack = await jsonResponse(await fetch(`${url}/caption-export`, {
        method: 'POST', headers, signal, body: JSON.stringify({ revision: pack.revision, status: 'rendering' }),
    }));
    let blobUrl;
    try {
        const { renderInBrowser, takeCleanRender } = renderer || await import('./renderInBrowser');
        const layers = { subtitles: clip.automatic_captions.config, hook: null, effects: null, branding: clip.branding };
        blobUrl = await renderInBrowser({
            videoUrl: getApiUrl(`/api/generated/${jobId}/clips/${clip.base_filename || clip.original_filename}`),
            durationInSeconds: clip.media.duration, media: clip.media, signal, ...layers,
        });
        onRendered(blobUrl); // Keep one downloadable MP4 if archival fails, never an unbounded blob queue.
        const clean = takeCleanRender(blobUrl);
        const body = new FormData();
        body.append('file', await (await fetch(blobUrl, { signal })).blob(), 'captioned.mp4');
        if (clean) body.append('clean_file', clean, 'captioned-clean.mp4');
        body.append('layers', JSON.stringify(layers));
        body.append('revision', pack.revision);
        const saved = await jsonResponse(await fetch(`${url}/render`, {
            method: 'POST', signal, headers: { 'X-CSRF-Token': csrfToken }, body,
        }));
        URL.revokeObjectURL(blobUrl);
        onRendered(null);
        return saved.pack;
    } catch (error) {
        // Claim survives closing the tab: a second tab/restart cannot silently repeat a failed render.
        await fetch(`${url}/caption-export`, { method: 'POST', headers, signal: AbortSignal.timeout(10000),
            body: JSON.stringify({ revision: pack.revision, status: 'failed' }) }).catch(() => {});
        throw error;
    }
}
