"""Explicit post-edit enhancement of a clean finished Short. Never runs during generation."""
import subprocess
import threading
from pathlib import Path
import cv2
from backend.editing.branding import watermark_patch
from backend.editing.native_quality import probe_media, output_audio_args, ensure_hdr_support, HDRFrames
from backend.editing.quality_enhancer import QualityEnhancer, EnhancementMode

ENHANCEMENT_LOCK = threading.Lock()


def enhance_finished(source, destination, mode, branding=None):
    if mode not in ('lanczos', 'realesrgan', 'realesrgan_crisp'):
        raise ValueError('Choose a supported enhancement explicitly')
    info = probe_media(source)
    ensure_hdr_support(info)
    if not 0 < info['duration'] <= 180:
        raise ValueError('Enhancement requires a finished Short of at most 180 seconds')
    enhancer = QualityEnhancer(mode=EnhancementMode(mode), fail_on_error=True)
    if enhancer.mode.value != mode:
        raise ValueError('Requested enhancement is unavailable; no silent fallback was applied')
    width, height = (1080, 1920) if info['height'] < 1920 else (info['width'], info['height'])
    destination = Path(destination)
    clean = destination.with_name(destination.stem + '-clean.mp4') if (branding or {}).get('enabled') else None
    patch = destination.with_suffix('.branding.png')
    command = ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24',
               '-s', f'{width}x{height}', '-r', info['fps_fraction'], '-i', '-', '-i', str(source)]
    codec = ['-c:v', 'libx264', '-crf', '18', '-preset', 'fast', '-pix_fmt', 'yuv420p',
             *output_audio_args(info), '-movflags', '+faststart']
    if clean:
        x, y = watermark_patch(width, height, branding, patch)
        command += ['-i', str(patch), '-filter_complex',
                    f'[0:v]format=rgba,split=2[clean][layer];[layer][2:v]overlay={x}:{y}:format=rgb[branded]',
                    '-map', '[clean]', '-map', '1:a?', *codec, str(clean), '-map', '[branded]']
    else:
        command += ['-map', '0:v', '-vf', 'format=rgba']
    command += ['-map', '1:a?', *codec, str(destination)]
    cap = HDRFrames(source, info) if info.get('color_transfer') in ('smpte2084', 'arib-std-b67') else cv2.VideoCapture(str(source))
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    frames = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            enhanced = enhancer.enhance_frame(frame, width, height)
            process.stdin.write(enhanced.tobytes())
            frames += 1
        process.stdin.close()
        if process.wait(timeout=120) != 0 or frames == 0 or getattr(cap, 'failed', False):
            raise ValueError('Enhancement export failed; previous versions are retained')
        output = probe_media(destination)
        if bool(info['audio']) != bool(output['audio']):
            raise ValueError('Enhancement audio verification failed')
        return {'clean': str(clean) if clean else None, 'report': {
            'mode': mode, 'input': info, 'output': output, 'frames': frames,
            'notice': 'Explicit enhanced variant. Original retained. Upscaling/sharpening or AI synthesis cannot guarantee genuine detail recovery; inspect artifacts before publishing.'}}
    finally:
        cap.release()
        if process.stdin and not process.stdin.closed:
            process.stdin.close()
        if process.poll() is None:
            process.kill()
            process.wait()
        patch.unlink(missing_ok=True)
