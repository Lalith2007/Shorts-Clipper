# What Shorts-Clipper adds

This guide describes additions and extensions relative to the [OpenShorts baseline](https://github.com/mutonby/openshorts/tree/fe87af6dd599b854e6eab2de0ca247ebafe13885). For inherited features and first-run steps, see the [README](../README.md).

## Editing new Shorts

**Selection and opening.** Gemini proposes timestamped highlights using the available source evidence. For eligible selections, the local opening score favors a clear first line and the loop score favors adjacent ideas that make sense across the end and start. These scores do not make extra model calls, repeat footage, or reorder events. An eligible boundary change is limited to 400 ms and must land on a reliable speech edge or pause. Where supported, a short optional text hook is based on clip evidence. A hook is an overlay, not a rewrite of what a speaker said; existing editable hooks can be changed or removed in the clip editor.

**Retention trims.** Ordinary non-heuristic jobs look for removable pauses after the opening, using a 0.6-second threshold by default. They skip uncertain speech, significant movement and framed gameplay. Audio and video use the same keep ranges, and caption words are remapped onto the trimmed clip. The worker keeps the original render if timing or media checks fail. Segmented replays do not get this automatic trim. In the dashboard uncheck **Trim silence and isolated fillers after the opening** to retain pauses; in the CLI use `--no-retention-silence`. This doesn’t turn off clip selection or the other editing defaults.

**Framing.** The editor keeps the inherited portrait crop/blur options. On eligible landscape conversations it can stack two clearly separated face regions, returning to the normal crop as soon as a check fails. Face geometry is not reliable active-speaker or reaction detection. Gameplay framing is a separate path: it keeps gameplay and HUD visible unless there’s an eligible framing cue. It takes precedence over conversation framing.

**Captions and clean versions.** Reliably timed words can be burned as captions while keeping a clean video base and editable layer. Low-confidence or missing timings can leave a valid video uncaptioned. Native-safe captions use conservative margins and up to four words per block by default. Remotion can move captions away from the hook while it is active; the native burn uses fixed lanes. When editing a saved clip, use the clean base instead of stacking new text over previously burned overlays, if that base is available. Custom branding is opt-in, with no bundled personal watermark.

**Export checks.** The pipeline checks timing on affected renders and preserves a playable version if an edit cannot be verified. Optional advisory QA additionally checks geometry, length, audio, loudness, and sampled dark opening frames. It does not replace media or approve or block publication. The pipeline aims to preserve the source’s cadence and original audio; portrait output necessarily changes framing, and these are not bit-for-bit copies. Missing evidence still requires a human review. There are no guarantees about reach, retention lift, or a minimum number of clips.

## Replays and live streams

These are different modes. A finalized replay can be processed in windows from the start; rolling live capture can only clip from the media currently in its buffer.

### Bounded replay processing

Under **YouTube URL → Processing mode**, choose **Process in segments — bounded downloads only** for a compatible finalized replay. Use only downloads YouTube permits. This mode needs a backend `GEMINI_API_KEY`, writable scratch space, enough free disk, and native tracks accessible with **YouTube Authentication: Off**. The adapter selects the highest compatible native rendition from supported finalized muxed HLS or indexed fragmented MP4; a higher format may exist but be unusable in this mode. It pins the selected video and original audio tracks across resume, without a full-download fallback or a switch to dubbed or lower-quality media to finish.

1. Start the replay job. It plans roughly ten-minute windows, with overlap for context and deduplication.
2. A window is acquired, analyzed and rendered. Accepted clips are archived before the checkpoint advances. A window can legitimately yield zero Shorts.
3. After the checkpoint is durable, the job reclaims only its owned scratch. It shrinks windows rather than lowering quality to stay inside the 1,000,000,000-byte working-file cap. Plan for at least 4 GiB free. Finished packs are separate from this cap and still consume disk space.
4. If a transient failure interrupts the job, check the dashboard. It may defer and retry within a bounded budget. If it needs your intervention, resume the **same job** after checking disk, source availability and access. Don’t delete `.segmented-vod/` to retry: that loses its progress and deduplication evidence.

Some public replays still lack a compatible manifest, index, or exact byte-range support. Unavailable/private/age-gated sources and rejected range requests can stop a job. No access workaround or full-download fallback is built into this mode. For a normal authorized file or short URL, use ordinary clip generation instead.

### Live Stream Clipper

Start a supported live URL in the **Live Stream Clipper** and let its rolling buffer fill. Mark an interesting moment or use the available suggestions to choose a range while it remains buffered. Review the prepared highlight before saving it. This path is intentionally separate from finalized replay recovery and ordinary intelligent editing. It requires an available stream and an awake local machine. Optional Twitch chat features use a separately configured user token; never paste it into a browser field or commit it.

## Folder-first output and writing tools

The local pack is the place to find finished Shorts. It can contain the final videos, clean copies, source timestamps, rendering layers, and a `YOUTUBE_UPLOAD_DETAILS.txt` sidecar alongside `pack.json`. Use the clips and files the pack actually lists; optional steps don't guarantee every file exists. `output/` is a working directory, not a substitute for a verified saved pack.

Publishing metadata suggestions use source/clip context. Review the titles, descriptions, hashtags, and any claims before use. Saved human edits should not be replaced by automatic refresh. Optional keyword and series-copy settings do not manufacture extra hashtags or append series copy to live jobs or owned replay resumes. Topic suggestions are not proof of current trends.

## YouTube: preparation is not approval

The optional [publisher](youtube-publisher.md) stages finished clips for review. Approval freezes the exact finished media, metadata, visibility, disclosures and schedule. A changed clip or changed request needs a fresh review. Local records track approvals, upload attempts, results, and known duplicates. A request that may have been accepted by YouTube is reconciled rather than blindly repeated.

[Growth](youtube-growth.md) uses an independent read-only connection. It can show linked channel/video evidence and metrics YouTube actually returns. Missing metrics are unknown, not zero. Optional editorial diagnostics can show export attributes alongside dated raw metrics when the exact asset is verified; production API data is not used to score, rank, or correlate editing features.
