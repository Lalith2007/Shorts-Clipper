import React from 'react';
import { Img, useVideoConfig } from 'remotion';
import type { BrandingConfig } from '../lib/types';
import { brandingLogoUrl } from '../../lib/mediaUrl';

export const Branding: React.FC<{ settings: BrandingConfig; videoUrl: string }> = ({ settings, videoUrl }) => {
  const { width } = useVideoConfig();
  if (!settings.enabled) return null;
  const scale = width / 1080;
  return <div aria-hidden="true" style={{ position: 'absolute', top: '5.5%',
    ...(settings.position === 'top-right' ? { right: '5%' } : { left: '5%' }),
    opacity: settings.opacity, pointerEvents: 'none', fontFamily: 'Arial, sans-serif',
    color: 'white', fontSize: 24 * scale, lineHeight: 1, whiteSpace: 'nowrap' }}>
    <Img src={brandingLogoUrl(videoUrl)} crossOrigin="anonymous"
      style={{ display: 'block', width: settings.size * scale, height: settings.size * scale, objectFit: 'contain' }} />
    <div style={{ marginTop: 6 * scale }}>{settings.text}</div>
  </div>;
};
