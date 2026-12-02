import { renderMediaOnWeb } from '@remotion/web-renderer';
import { Input, BlobSource, ALL_FORMATS, Output, Mp4OutputFormat, BufferTarget,
    EncodedVideoPacketSource, EncodedAudioPacketSource, EncodedPacketSink } from 'mediabunny';
import { ShortVideo } from '../remotion/compositions/ShortVideo';
import { absoluteMediaUrl } from './mediaUrl';

/**
 * Renders a Remotion composition directly in the browser using WebCodecs.
 * Returns a blob URL to the rendered MP4.
 *
 * @param {object} params
 * @param {string} params.videoUrl - Source video URL
 * @param {number} params.durationInSeconds - Video duration
 * @param {object|null} params.subtitles - SubtitleConfig
 * @param {object|null} params.hook - HookConfig
 * @param {object|null} params.effects - EffectsConfig
 * @param {function} [params.onProgress] - Progress callback (0-1)
 * @param {AbortSignal} [params.signal] - Abort signal for cancellation
 * @returns {Promise<string>} Blob URL of the rendered MP4
 */
const cleanRenders = new Map();
export function takeCleanRender(url) {
    const blob = cleanRenders.get(url);
    cleanRenders.delete(url);
    return blob;
}

async function finalizeFrameDurations(blob, fps, signal) {
    // Web-renderer can leave the final H.264 packet duration at zero. Remux, never re-encode.
    const input = new Input({ source: new BlobSource(blob), formats: ALL_FORMATS });
    try {
        const video = await input.getPrimaryVideoTrack();
        const audio = await input.getPrimaryAudioTrack();
        if (!video?.codec) throw new Error('Rendered video codec unavailable');
        const target = new BufferTarget();
        const output = new Output({ format: new Mp4OutputFormat(), target });
        const videoSource = new EncodedVideoPacketSource(video.codec);
        output.addVideoTrack(videoSource, { frameRate: fps });
        const audioSource = audio?.codec ? new EncodedAudioPacketSource(audio.codec) : null;
        if (audioSource) output.addAudioTrack(audioSource);
        await output.start();
        for await (const packet of new EncodedPacketSink(video).packets()) {
            signal?.throwIfAborted();
            await videoSource.add(packet.clone({ duration: 1 / fps }), { decoderConfig: await video.getDecoderConfig() });
        }
        if (audioSource) for await (const packet of new EncodedPacketSink(audio).packets()) {
            signal?.throwIfAborted();
            await audioSource.add(packet, { decoderConfig: await audio.getDecoderConfig() });
        }
        await output.finalize();
        return new Blob([target.buffer], { type: 'video/mp4' });
    } finally { input.dispose(); }
}

async function sourceMedia(videoUrl, supplied, signal) {
    if (videoUrl.includes('/api/generated/') && !videoUrl.startsWith('blob:')) {
        const response = await fetch(`${videoUrl}/info`, { signal });
        if (!response.ok) throw new Error('Cannot verify source dimensions/FPS; export stopped rather than silently resize. Reload the pack.');
        return response.json();
    }
    if (supplied?.width && supplied?.height && supplied?.fps) return supplied;
    throw new Error('Source dimensions/FPS are unavailable. Save and reload the publishing pack before exporting.');
}

export async function renderInBrowser({
    videoUrl,
    durationInSeconds = 30,
    subtitles = null,
    hook = null,
    effects = null,
    media = null,
    branding = null,
    onProgress,
    signal,
}) {
    videoUrl = absoluteMediaUrl(videoUrl);
    const info = await sourceMedia(videoUrl, media, signal);
    if (['smpte2084', 'arib-std-b67'].includes(info.color_transfer)) {
        throw new Error('HDR visual edits need an explicitly converted SDR source; original and previous versions remain unchanged.');
    }
    if (info.clean_video_url) videoUrl = new URL(info.clean_video_url, videoUrl).href;
    branding = branding ?? info.branding ?? null;
    const { width, height, fps } = info;
    if (![width, height, fps].every(Number.isFinite) || width < 2 || height < 2 || fps <= 0) throw new Error('Invalid source media metadata');
    const durationInFrames = Math.max(1, Math.round(durationInSeconds * fps));

    const renderBlob = async (brandingLayer) => {
    const { getBlob } = await renderMediaOnWeb({
        composition: {
            component: ShortVideo,
            durationInFrames,
            fps,
            width,
            height,
            id: 'ShortVideo',
            calculateMetadata: null,
        },
        inputProps: {
            videoUrl,
            durationInFrames,
            fps,
            width,
            height,
            subtitles,
            hook,
            effects,
            branding: brandingLayer,
        },
        container: 'mp4',
        videoCodec: 'h264',
        videoBitrate: 'high',
        audioCodec: 'aac',
        audioBitrate: 320000,
        onProgress: onProgress
            ? ({ progress }) => onProgress(progress)
            : undefined,
        signal,
    });

    return finalizeFrameDurations(await getBlob(), fps, signal);
    };
    const clean = branding?.enabled ? await renderBlob(null) : null;
    const blob = await renderBlob(branding);
    signal?.throwIfAborted();
    const url = URL.createObjectURL(blob);
    if (clean) cleanRenders.set(url, clean);
    return url;
}

/**
 * Triggers a download of a blob URL as an MP4 file.
 */
export function downloadBlobUrl(blobUrl, filename = 'output.mp4') {
    const link = document.createElement('a');
    link.href = blobUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}
