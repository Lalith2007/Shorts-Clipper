import os
import re
import tempfile
import subprocess
from PIL import Image, ImageDraw, ImageFont
from backend.paths import REPO_ROOT


def native_safe_area(*, default=False):
    raw = os.getenv('OPENSHORTS_NATIVE_CAPTION_SAFE_AREA', '1' if default else '')
    if raw == '1':
        return {'top':15, 'bottom':15, 'sides':6, 'words':4}
    try:
        top, bottom, sides, words = map(int, raw.split(','))
        if 8 <= top <= 30 and 8 <= bottom <= 30 and 3 <= sides <= 20 and 1 <= words <= 4:
            return {'top':top, 'bottom':bottom, 'sides':sides, 'words':words}
    except ValueError:
        pass
    return None


def _parse_srt(srt_path):
    """Parses an SRT file into a list of (start_sec, end_sec, text) tuples."""
    if not os.path.exists(srt_path):
        return []
    with open(srt_path, "r", encoding="utf-8") as f:
        content = f.read().strip()
    blocks = []
    for item in re.split(r"\n\s*\n", content):
        lines = [line.strip() for line in item.split("\n") if line.strip()]
        if len(lines) >= 3:
            time_match = re.match(r"(\d+:\d+:\d+,\d+)\s*-->\s*(\d+:\d+:\d+,\d+)", lines[1])
            if time_match:
                def to_sec(s):
                    parts = s.replace(",", ".").split(":")
                    return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
                s_sec = to_sec(time_match.group(1))
                e_sec = to_sec(time_match.group(2))
                text = " ".join(lines[2:])
                blocks.append((s_sec, e_sec, text))
    return blocks


def _draw_spaced_text(draw, position, text, font, extra, **kwargs):
    if not extra:
        draw.text(position, text, font=font, **kwargs)
        return
    x, y = position
    for word in text.split(' '):
        draw.text((x, y), word, font=font, **kwargs)
        x += draw.textlength(word + ' ', font=font) + extra


def _spaced_width(draw, text, font, extra):
    return draw.textlength(text, font=font) + extra * text.count(' ')


def _ass_spaced_text(text, extra):
    # Only the space glyph receives ASS spacing; reset before every next word.
    text = text.replace('\\', '＼').replace('{', '｛').replace('}', '｝')
    return ('{\\fsp' + f'{extra:g}' + '} {\\fsp0}').join(text.split())


def _burn_subtitles_with_overlay(video_path, srt_path, output_path, alignment=2, fontsize=16,
                                font_color="#FFFFFF", border_color="#000000", border_width=2,
                                bg_color="#000000", bg_opacity=0.0, word_spacing=0, safe_area=None, timeout=None):
    """
    Fallback subtitle renderer using Pillow image overlays and FFmpeg overlay filter.
    Works natively on all platforms without requiring external FFmpeg libass or drawtext libraries.
    """
    blocks = _parse_srt(srt_path)
    if not blocks:
        # If no subtitle blocks, copy video directly
        subprocess.run(['ffmpeg', '-y', '-i', video_path, '-c', 'copy', output_path], check=True, timeout=timeout)
        return True

    # Probe video dimensions
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', video_path]
    dims = subprocess.check_output(cmd).decode().strip().split('x')
    vw, vh = int(dims[0]), int(dims[1])

    font_path = os.path.join(REPO_ROOT, 'fonts', 'NotoSerif-Bold.ttf')
    # Base font size scaled to video width
    computed_font_size = max(24, int(vw * (fontsize / 320.0)))
    try:
        font = ImageFont.truetype(font_path, computed_font_size)
    except Exception:
        font = ImageFont.load_default()

    if safe_area:
        max_width = vw * (1 - 2*safe_area['sides']/100) - 2*max(16, int(border_width))
        measure = ImageDraw.Draw(Image.new('RGBA', (1, 1)))
        widest = max((measure.textlength(w, font=font) for _,_,text in blocks for w in text.split()), default=0)
        if widest > max_width > 0:
            computed_font_size = max(6, int(computed_font_size * max_width / widest))
            try:
                font = ImageFont.truetype(font_path, computed_font_size)
            except OSError:
                pass

    # Determine vertical position
    align_lower = str(alignment).lower()
    if align_lower in ('top', '6'):
        base_y_ratio = 0.15
    elif align_lower in ('middle', '10'):
        base_y_ratio = 0.45
    else:
        base_y_ratio = 0.78

    temp_dir = tempfile.mkdtemp(prefix="openshorts_subs_")
    img_inputs = []
    filter_parts = []
    curr_stream = "0:v"

    try:
        for idx, (start_sec, end_sec, text) in enumerate(blocks):
            # Create transparent canvas for this subtitle block
            extra = float(word_spacing) * vw / 1080
            measure = ImageDraw.Draw(Image.new('RGBA', (1, 1)))
            lines = [text]
            if extra or safe_area:
                allowed = vw * (1 - 2 * safe_area['sides']/100) - 36 if safe_area else vw*.85
                lines = ['']
                for word in text.split():
                    candidate = (lines[-1] + ' ' + word).strip()
                    if lines[-1] and _spaced_width(measure, candidate, font, extra) > allowed:
                        lines.append(word)
                    else:
                        lines[-1] = candidate
            line_height = int(computed_font_size * 1.3)
            box_h = int(computed_font_size * 2.2) + (len(lines) - 1) * line_height
            img = Image.new("RGBA", (vw, box_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)

            bbox = draw.textbbox((0, 0), text, font=font)
            tw = max(_spaced_width(draw, line, font, extra) for line in lines) if extra or safe_area else bbox[2] - bbox[0]
            th = bbox[3] - bbox[1] + (len(lines) - 1) * line_height
            tx = (vw - tw) // 2
            ty = (box_h - th) // 2

            if bg_opacity > 0:
                pad_x = 16
                pad_y = 8
                # Parse hex bg color
                c = bg_color.lstrip('#')
                if len(c) == 6:
                    bg_rgb = tuple(int(c[i:i+2], 16) for i in (0, 2, 4))
                else:
                    bg_rgb = (0, 0, 0)
                bg_rgba = (*bg_rgb, int(bg_opacity * 255))
                box_rect = [tx - pad_x, ty - pad_y, tx + tw + pad_x, ty + th + pad_y]
                draw.rounded_rectangle(box_rect, radius=8, fill=bg_rgba)

            # Draw outline / border
            c_border = border_color.lstrip('#')
            border_rgb = tuple(int(c_border[i:i+2], 16) for i in (0, 2, 4)) if len(c_border) == 6 else (0, 0, 0)
            bw = max(1, int(border_width))
            for ox in range(-bw, bw + 1):
                for oy in range(-bw, bw + 1):
                    if ox != 0 or oy != 0:
                        for line_index, line in enumerate(lines):
                            line_x = (vw - _spaced_width(draw, line, font, extra)) / 2 if extra or safe_area else tx
                            _draw_spaced_text(draw, (line_x + ox, ty + oy + line_index * line_height),
                                              line, font, extra, fill=border_rgb)

            # Draw primary text
            c_text = font_color.lstrip('#')
            text_rgb = tuple(int(c_text[i:i+2], 16) for i in (0, 2, 4)) if len(c_text) == 6 else (255, 255, 255)
            for line_index, line in enumerate(lines):
                line_x = (vw - _spaced_width(draw, line, font, extra)) / 2 if extra or safe_area else tx
                _draw_spaced_text(draw, (line_x, ty + line_index * line_height), line, font, extra, fill=text_rgb)

            img_path = os.path.join(temp_dir, f"sub_{idx}.png")
            img.save(img_path)
            img_inputs.extend(["-i", img_path])

            target_y = int(vh * base_y_ratio)
            if safe_area:
                if align_lower in ('top','6'):
                    target_y = round(vh * safe_area['top']/100)
                elif align_lower in ('middle','10'):
                    target_y = (vh - box_h)//2
                else:
                    target_y = round(vh * (1 - safe_area['bottom']/100)) - box_h
            next_stream = f"v{idx+1}" if idx < len(blocks) - 1 else "vout"
            filter_parts.append(
                f"[{curr_stream}][{idx+1}:v]overlay=0:{target_y}:enable='between(t,{start_sec:.3f},{end_sec:.3f})'[{next_stream}]"
            )
            curr_stream = next_stream

        filter_complex = ";".join(filter_parts)
        ff_cmd = [
            "ffmpeg", "-y", "-i", video_path
        ] + img_inputs + [
            "-filter_complex", filter_complex,
            "-map", f"[{curr_stream}]", "-map", "0:a?",
            "-c:a", "copy", "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
            output_path
        ]

        print(f"Burning subtitles with Pillow overlay fallback ({len(blocks)} blocks)...")
        subprocess.run(ff_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
        return True
    finally:
        # Cleanup temporary PNG files
        try:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


def transcribe_audio(video_path):
    """
    Transcribe audio from a video file using faster-whisper.
    Returns transcript in the same format as main.py for compatibility.
    """
    from faster_whisper import WhisperModel

    print(f" Transcribing audio from: {video_path}")

    # Run on CPU with INT8 quantization for speed
    model = WhisperModel("base", device="cpu", compute_type="int8")

    segments, info = model.transcribe(video_path, word_timestamps=True)

    transcript = {
        "segments": [],
        "language": info.language
    }

    for segment in segments:
        seg_data = {
            "start": segment.start,
            "end": segment.end,
            "text": segment.text,
            "words": []
        }
        if segment.words:
            for word in segment.words:
                seg_data["words"].append({
                    "word": word.word.strip(),
                    "start": word.start,
                    "end": word.end
                })
        transcript["segments"].append(seg_data)

    print(f"[ok] Transcription complete. Language: {info.language}")
    return transcript


def generate_srt_from_video(video_path, output_path, max_chars=20, max_duration=2.0):
    """
    Transcribe a video and generate SRT directly.
    Used for dubbed videos that don't have a pre-existing transcript.
    """
    transcript = transcribe_audio(video_path)

    # Get video duration to use as clip_end
    import cv2
    cap = cv2.VideoCapture(video_path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = frame_count / fps if fps else 0
    cap.release()

    return generate_srt(transcript, 0, duration, output_path, max_chars, max_duration)


def generate_srt(transcript, clip_start, clip_end, output_path, max_chars=20, max_duration=2.0, max_words=None):
    """
    Generates an SRT file from the transcript for a specific time range.
    Groups words into short lines suitable for vertical video.
    """
    
    words = []
    # 1. Extract and flatten words within range
    for segment in transcript.get('segments', []):
        for word_info in segment.get('words', []):
            # Check overlap
            if word_info['end'] > clip_start and word_info['start'] < clip_end:
                words.append(word_info)
    
    if not words:
        return False

    srt_content = ""
    index = 1
    
    current_block = []
    block_start = None
    
    for i, word in enumerate(words):
        # Adjust times relative to clip
        start = max(0, word['start'] - clip_start)
        end = max(0, word['end'] - clip_start)
        
        # Clip to video duration logic handled by ffmpeg usually, but good to be safe
        
        if not current_block:
            current_block.append(word)
            block_start = start
        else:
            # Decide whether to close block
            current_text_len = sum(len(w['word']) + 1 for w in current_block)
            duration = end - block_start
            
            if (current_text_len + len(word['word']) > max_chars or duration > max_duration
                    or max_words is not None and len(current_block) >= max_words):
                # Finalize current block
                # End time of block is start of this word (gap) or end of last word?
                # Usually end of last word.
                block_end = current_block[-1]['end'] - clip_start
                
                text = " ".join([w['word'] for w in current_block]).strip()
                srt_content += format_srt_block(index, block_start, block_end, text)
                index += 1
                
                current_block = [word]
                block_start = start
            else:
                current_block.append(word)
    
    # Final block
    if current_block:
        block_end = current_block[-1]['end'] - clip_start
        text = " ".join([w['word'] for w in current_block]).strip()
        srt_content += format_srt_block(index, block_start, block_end, text)
        
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(srt_content)
        
    return True

def format_srt_block(index, start, end, text):
    def format_time(seconds):
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds - int(seconds)) * 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
        
    return f"{index}\n{format_time(start)} --> {format_time(end)}\n{text}\n\n"

def hex_to_ass_color(hex_color, opacity=1.0):
    """Convert #RRGGBB to ASS &HAABBGGRR format. opacity: 0.0=transparent, 1.0=opaque"""
    hex_color = hex_color.lstrip('#')
    if len(hex_color) != 6:
        hex_color = "FFFFFF"
    r = int(hex_color[0:2], 16)
    g = int(hex_color[2:4], 16)
    b = int(hex_color[4:6], 16)
    alpha = round((1.0 - opacity) * 255)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def burn_subtitles(video_path, srt_path, output_path, alignment=2, fontsize=16,
                   font_name="Verdana", font_color="#FFFFFF",
                   border_color="#000000", border_width=2,
                   bg_color="#000000", bg_opacity=0.0, word_spacing=0, safe_area=None, timeout=None):
    """
    Burns subtitles into the video using FFmpeg.
    Supports two modes:
    - Outline mode (bg_opacity=0): Text with colored outline/border
    - Box mode (bg_opacity>0): Text with semi-transparent background box
    """
    word_spacing = float(word_spacing)
    if not 0 <= word_spacing <= 40:
        raise ValueError('Word spacing must be between 0 and 40 pixels')

    # Position mapping
    ass_alignment = 2
    align_lower = str(alignment).lower()
    if align_lower == 'top':
        ass_alignment = 6
    elif align_lower == 'middle':
        ass_alignment = 10
    elif align_lower == 'bottom':
        ass_alignment = 2

    # Font size scaling for ASS virtual resolution (PlayResY=288 default)
    # For vertical 1080x1920 video, we need larger text for readability
    final_fontsize = int(fontsize * 0.85)
    if final_fontsize < 10:
        final_fontsize = 10

    # Use an explicit virtual canvas for safe margins and space overrides.
    spaced_ass = None
    if word_spacing or safe_area:
        gap = 0
        if word_spacing:
            dims = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                            '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', video_path])
            vw, vh = map(int, dims.decode().strip().split('x'))
            gap = word_spacing * vw / 1080 * 288 / vh
        def ass_time(seconds):
            centiseconds = round(seconds * 100)
            return f'{centiseconds // 360000}:{centiseconds // 6000 % 60:02d}:{centiseconds // 100 % 60:02d}.{centiseconds % 100:02d}'
        fd, spaced_ass = tempfile.mkstemp(prefix='openshorts_spaced_', suffix='.ass')
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write('[Script Info]\nScriptType: v4.00+\nPlayResX: 384\nPlayResY: 288\nWrapStyle: 0\n'
                         '[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n'
                         'Style: Default,Verdana,16,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,2,10,10,25,1\n'
                         '[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n')
            for start, end, text in _parse_srt(srt_path):
                stream.write(f'Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{_ass_spaced_text(text, gap)}\n')

    # Path handling for FFmpeg filter syntax
    safe_srt_path = (spaced_ass or srt_path).replace('\\', '/').replace(':', '\\:').replace("'", "'\\\\''")

    # Convert colors to ASS format and build style
    primary_colour = hex_to_ass_color(font_color, 1.0)

    if bg_opacity > 0:
        # Box mode: opaque background box
        border_style = 3
        outline_colour = hex_to_ass_color(bg_color, bg_opacity)
        outline_width = 1
    else:
        # Outline mode: text border/outline
        border_style = 1
        outline_colour = hex_to_ass_color(border_color, 1.0)
        outline_width = max(1, border_width)

    back_colour = hex_to_ass_color("#000000", 0.0)

    margin_v, extra_margins = 25, ''
    if safe_area:
        ass_alignment = {'top':8, 'middle':5}.get(align_lower, 2)
        margin_v = round(288 * safe_area['top' if align_lower == 'top' else 'bottom']/100)
        margin_h = round(384 * safe_area['sides']/100)
        extra_margins = f'MarginL={margin_h},MarginR={margin_h},'
    style_string = (
        f"Alignment={ass_alignment},"
        f"Fontname={font_name},"
        f"Fontsize={final_fontsize},"
        f"PrimaryColour={primary_colour},"
        f"OutlineColour={outline_colour},"
        f"BackColour={back_colour},"
        f"BorderStyle={border_style},"
        f"Outline={outline_width},"
        f"Shadow=0,"
        f"MarginV={margin_v},{extra_margins}"
        f"Bold=1"
    )

    cmd = [
        'ffmpeg', '-y',
        '-i', video_path,
        '-vf', f"subtitles='{safe_srt_path}':force_style='{style_string}'",
        '-c:a', 'copy',
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-pix_fmt', 'yuv420p',
        output_path
    ]

    print(f"Burning subtitles: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    finally:
        if spaced_ass:
            os.remove(spaced_ass)

    if result.returncode != 0:
        err_msg = result.stderr.decode()
        print(f"[warning] FFmpeg libass subtitles filter unavailable or failed ({err_msg.strip()[:120]}...).")
        print("Engaging native Pillow image overlay subtitle fallback...")
        return _burn_subtitles_with_overlay(
            video_path=video_path,
            srt_path=srt_path,
            output_path=output_path,
            alignment=alignment,
            fontsize=fontsize,
            font_color=font_color,
            border_color=border_color,
            border_width=border_width,
            bg_color=bg_color,
            bg_opacity=bg_opacity,
            word_spacing=word_spacing,
            safe_area=safe_area,
            timeout=timeout
        )

    return True

