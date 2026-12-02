"""Local branding asset and saved preferences. No source-video edits."""
import json
import os
import subprocess
from pathlib import Path
from backend.paths import REPO_ROOT

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, StrictBool

LOGO = REPO_ROOT / 'branding-assets' / 'logo.png'
SETTINGS = REPO_ROOT / 'generated' / '.branding' / 'settings.json'


class BrandingSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool = False
    opacity: float = Field(default=0.08, ge=0.03, le=0.20)
    size: int = Field(default=58, ge=30, le=100, strict=True)
    position: str = Field(default='top-left', pattern=r'^(top-left|top-right)$')
    text: str = Field(default='Shorts Clipper', max_length=40, pattern=r'^[^\x00-\x1f]*$')


def load_settings():
    raw = os.environ.get('OPENSHORTS_BRANDING')
    if raw:
        settings = BrandingSettings.model_validate_json(raw)
    elif SETTINGS.exists():
        if SETTINGS.is_symlink() or SETTINGS.parent.is_symlink() or SETTINGS.parent.parent.is_symlink():
            raise ValueError('Unsafe branding preferences path')
        settings = BrandingSettings.model_validate_json(SETTINGS.read_text())
    else:
        settings = BrandingSettings()
    if settings.enabled and (not LOGO.is_file() or LOGO.is_symlink()):
        raise ValueError(f'Place a logo at {LOGO} before enabling branding.')
    return settings.model_dump()


def watermark_patch(width, height, settings, destination):
    settings = BrandingSettings.model_validate(settings)
    scale = width / 1080
    logo_width = max(1, round(settings.size * scale))
    with Image.open(LOGO) as original:
        logo = original.convert('RGBA')
        logo = logo.resize((logo_width, max(1, round(logo.height * logo_width / logo.width))), Image.Resampling.LANCZOS)
    font = None
    for name in ('/System/Library/Fonts/Supplemental/Arial.ttf', 'DejaVuSans.ttf'):
        try:
            font = ImageFont.truetype(name, max(1, round(24 * scale)))
            break
        except OSError:
            pass
    font = font or ImageFont.load_default()
    box = font.getbbox(settings.text)
    text_width, text_height = box[2] - box[0], box[3] - box[1]
    gap = max(2, round(6 * scale))
    patch = Image.new('RGBA', (max(logo_width, text_width), logo.height + gap + text_height), (0, 0, 0, 0))
    patch.alpha_composite(logo, (0, 0))
    ImageDraw.Draw(patch).text((-box[0], logo.height + gap - box[1]), settings.text, font=font, fill=(255,255,255,255))
    patch.putalpha(patch.getchannel('A').point(lambda a: round(a * settings.opacity)))
    patch.save(destination)
    margin = round(width * 0.05)
    x = margin if settings.position == 'top-left' else width - margin - patch.width
    return max(0, x), round(height * 0.055)


def brand_export(source, destination, settings):
    """Legacy fallback: render one overlay from an unbranded, already edited base."""
    from backend.editing.native_quality import probe_media, output_audio_args
    info = probe_media(source)
    patch = Path(destination).with_suffix('.branding.png')
    try:
        x, y = watermark_patch(info['width'], info['height'], settings, patch)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(source), '-i', str(patch),
                        '-filter_complex', f'[0:v]format=rgba[base];[base][1:v]overlay={x}:{y}:format=rgb[v]',
                        '-map', '[v]', '-map', '0:a?', '-c:v', 'libx264', '-crf', '16',
                        '-preset', 'fast', '-pix_fmt', 'yuv420p', *output_audio_args(info),
                        '-movflags', '+faststart', str(destination)], check=True, capture_output=True, timeout=600)
    finally:
        patch.unlink(missing_ok=True)


def install_branding_routes(app, guard, verify_session):
    from fastapi import Request, HTTPException
    from fastapi.responses import FileResponse

    @app.get('/api/branding')
    def preferences(request: Request):
        guard(request)
        try:
            return {'settings': load_settings(), 'asset_available': LOGO.is_file()}
        except (ValueError, OSError):
            raise HTTPException(400, f'Branding configuration unavailable. Place the actual logo at {LOGO}; sources and existing clips are unchanged.') from None

    @app.put('/api/branding')
    def save_preferences(body: BrandingSettings, request: Request):
        from backend.publishing.publishing_pack import atomic_json
        guard(request)
        verify_session(request)
        if SETTINGS.parent.is_symlink() or SETTINGS.is_symlink() or SETTINGS.parent.parent.is_symlink():
            raise HTTPException(400, 'Unsafe branding settings path')
        if body.enabled and (not LOGO.is_file() or LOGO.is_symlink()):
            raise HTTPException(400, f'Place the actual logo at {LOGO} before rendering.')
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(SETTINGS, body.model_dump())
        return {'settings': body.model_dump(), 'asset_available': LOGO.is_file()}

    @app.get('/api/branding/logo')
    def logo(request: Request):
        guard(request)
        if not LOGO.is_file() or LOGO.is_symlink():
            raise HTTPException(404, 'Place a logo at branding-assets/logo.png before enabling branding.')
        return FileResponse(LOGO, media_type='image/png')
