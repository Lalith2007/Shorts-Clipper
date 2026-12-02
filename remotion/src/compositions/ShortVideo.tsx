import React from "react";
import { AbsoluteFill, useCurrentFrame, useVideoConfig } from "remotion";
import { Video } from "@remotion/media";
import type { ShortVideoProps } from "../lib/types";
import { Subtitles } from "./Subtitles";
import { HookOverlay } from "./HookOverlay";
import { VideoEffects } from "./VideoEffects";
import { Branding } from './Branding';

/**
 * Main composition that layers all post-processing on top of the base video.
 * Uses @remotion/media Video for browser-side rendering compatibility.
 */
export const ShortVideo: React.FC<Record<string, unknown>> = (rawProps) => {
  const { videoUrl, subtitles, hook, effects, branding } =
    rawProps as unknown as ShortVideoProps;
  const { width, height, fps } = useVideoConfig();
  const frame = useCurrentFrame();
  const lane = subtitles?.safeArea && hook && frame < Math.round(hook.displayDurationSec * fps)
    ? hook.position === 'bottom' ? 'top' : 'bottom' : undefined;
  const split = hook?.position === 'center' ? 66 : 55;
  return (
    <AbsoluteFill style={{ backgroundColor: "#000" }}>
      {/* Layer 1: Base video with optional zoom/color effects */}
      <VideoEffects config={effects}>
        <Video
          src={videoUrl}
          style={{ width: "100%", height: "100%", objectFit: "cover" }}
        />
      </VideoEffects>

      {/* Keep existing 1080-wide caption/hook design units at native output sizes. */}
      <AbsoluteFill style={{ width: 1080, height: height * 1080 / width,
        transform: `scale(${width / 1080})`, transformOrigin: 'top left' }}>
        {subtitles && <AbsoluteFill style={{clipPath:lane === 'top' ? `inset(0 0 ${100-split}% 0)` : lane === 'bottom' ? `inset(${split}% 0 0 0)` : undefined}}>
          <Subtitles config={subtitles} lane={lane} />
        </AbsoluteFill>}
        {hook && <AbsoluteFill style={{clipPath:lane === 'top' ? `inset(${split}% 0 0 0)` : lane === 'bottom' ? `inset(0 0 ${100-split}% 0)` : undefined}}>
          <HookOverlay config={hook} />
        </AbsoluteFill>}
      </AbsoluteFill>
      {branding && <Branding settings={branding} videoUrl={videoUrl} />}
    </AbsoluteFill>
  );
};
