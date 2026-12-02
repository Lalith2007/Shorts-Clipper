import fs from "node:fs";
import path from "node:path";
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { selectComposition, renderMedia } from "@remotion/renderer";
import { getBundleLocation } from "./bundle.js";
import { renderJobs } from "./server.js";

export interface RenderParams {
  renderId: string;
  jobId: string;
  clipIndex: number;
  props: {
    videoUrl: string;
    durationInFrames: number;
    fps: number;
    width: number;
    height: number;
    subtitles: unknown;
    hook: unknown;
    effects: unknown;
    branding?: { enabled: boolean; opacity: number; size: number; position: 'top-left' | 'top-right'; text: string } | null;
  };
}

/**
 * Executes a Remotion render in the background.
 * Updates the in-memory render job map with progress and final status.
 */
export async function executeRender(params: RenderParams): Promise<void> {
  const { renderId, jobId, clipIndex, props } = params;
  const job = renderJobs.get(renderId);

  if (!job) {
    console.error(`[render-worker] Job ${renderId} not found in map`);
    return;
  }

  try {
    job.status = "rendering";
    job.progress = 0;

    console.log(
      `[render-worker] Starting render ${renderId} (job=${jobId}, clip=${clipIndex})`
    );

    const bundleLocation = getBundleLocation();
    const source = new URL(props.videoUrl);
    const savedSource = source.pathname.startsWith('/api/generated/');
    let audioArgs = ['-c:a', 'copy'];
    if (savedSource) {
      if (!['127.0.0.1', 'localhost', '[::1]'].includes(source.hostname)) throw new Error('Saved packs require the local backend');
      const response = await fetch(props.videoUrl + '/info', { headers: { Origin: 'http://127.0.0.1:3100' }, signal: AbortSignal.timeout(15000) });
      if (!response.ok) throw new Error('Cannot verify original dimensions/FPS or clean branding base');
      const info = await response.json() as { width: number; height: number; fps: number; duration: number;
        branding?: RenderParams['props']['branding']; clean_video_url?: string; color_transfer?: string; audio?: {codec_name?: string} };
      if (![info.width, info.height, info.fps, info.duration].every(Number.isFinite)) throw new Error('Invalid original media metadata');
      if (['smpte2084', 'arib-std-b67'].includes(info.color_transfer ?? '')) throw new Error('HDR visual edits require an explicitly converted SDR source; previous versions retained');
      if (info.audio && !['aac', 'mp3', 'opus', 'alac'].includes(info.audio.codec_name ?? '')) audioArgs = ['-c:a', 'aac', '-b:a', '320k'];
      const seconds = Math.min(props.durationInFrames / props.fps, info.duration);
      Object.assign(props, { width: info.width, height: info.height, fps: info.fps,
        durationInFrames: Math.max(1, Math.round(seconds * info.fps)),
        branding: props.branding ?? info.branding ?? null,
        videoUrl: info.clean_video_url ? new URL(info.clean_video_url, source).href : props.videoUrl });
    }

    // Use an installed browser only: rendering must never trigger a hidden browser download.
    const browserExecutable = process.env.REMOTION_BROWSER_EXECUTABLE ||
      (process.platform === 'darwin' ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' : '/usr/bin/chromium');
    if (!fs.existsSync(browserExecutable)) throw new Error('Installed Chrome/Chromium unavailable. Set REMOTION_BROWSER_EXECUTABLE; no browser was downloaded.');
    const browserOptions = { browserExecutable,
      onBrowserDownload: () => { throw new Error('Automatic browser downloads are disabled. Configure an installed browser.'); } };
    // Select the composition with the provided input props
    const composition = await selectComposition({
      ...browserOptions,
      serveUrl: bundleLocation,
      id: "ShortVideo",
      inputProps: props,
    });

    // Determine output directory and file path
    const outputDir = process.env.OUTPUT_DIR
      ? path.resolve(process.env.OUTPUT_DIR)
      : path.resolve(import.meta.dirname, "../../output");

    const jobOutputDir = path.join(outputDir, jobId);
    fs.mkdirSync(jobOutputDir, { recursive: true });

    const timestamp = Date.now();
    const outputFileName = `remotion_${clipIndex}_${timestamp}.mp4`;
    const outputLocation = path.join(jobOutputDir, outputFileName);

    console.log(`[render-worker] Output: ${outputLocation}`);

    // Render the video
    await renderMedia({
      ...browserOptions,
      concurrency: 1,
      inputProps: props,
      composition,
      serveUrl: bundleLocation,
      codec: "h264",
      crf: 18,
      outputLocation,
      onProgress: ({ progress }) => {
        const percent = Math.round(progress * 100);
        job.progress = percent;

        if (percent % 10 === 0) {
          console.log(`[render-worker] ${renderId} progress: ${percent}%`);
        }
      },
    });

    let cleanLocation: string | undefined;
    if (props.branding?.enabled) {
      cleanLocation = outputLocation.replace(/\.mp4$/, '-clean.mp4');
      const cleanProps = { ...props, branding: null };
      // Cached composition props otherwise override the clean input's branding: null.
      await renderMedia({ ...browserOptions, concurrency: 1, inputProps: cleanProps, composition: { ...composition, props: cleanProps },
        serveUrl: bundleLocation, codec: 'h264', crf: 18, outputLocation: cleanLocation });
    }
    if (savedSource) {
      // These layers are visual-only. Preserve source sound, not Remotion's audio mix.
      for (const file of [outputLocation, cleanLocation].filter((value): value is string => Boolean(value))) {
        const remuxed = file.replace(/\.mp4$/, '-audio.mp4');
        await promisify(execFile)('ffmpeg', ['-v', 'error', '-y', '-i', file,
          '-headers', 'Origin: http://127.0.0.1:3100\r\n',
          '-i', props.videoUrl, '-map', '0:v:0', '-map', '1:a?', '-c:v', 'copy', ...audioArgs, '-movflags', '+faststart', remuxed], { timeout: 180000 });
        fs.renameSync(remuxed, file);
      }
    }
    // Success
    job.cleanOutputUrl = cleanLocation;
    job.status = "done";
    job.progress = 100;
    job.outputUrl = outputLocation;

    console.log(`[render-worker] Render ${renderId} completed: ${outputLocation}`);
  } catch (err) {
    job.status = "error";
    job.error = err instanceof Error ? err.message : String(err);

    console.error(`[render-worker] Render ${renderId} failed:`, err);
  }
}
