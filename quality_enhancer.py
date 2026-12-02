"""
Quality Enhancer module for OpenShorts.
Integrates MediaUpscaler's Real-ESRGAN super-resolution model with
fast, high-quality algorithmic resampling (Lanczos4 + unsharp mask).

Designed specifically for Apple Silicon (Metal Performance Shaders / MPS),
NVIDIA CUDA, and CPU environments with strict memory bounds (e.g., 8 GB RAM).

Modes:
  - 'lanczos': High-quality Lanczos4 resampling + adaptive edge contrast. (Fast: ~65 FPS)
  - 'realesrgan': MediaUpscaler Real-ESRGAN x4 super-resolution with tiled inference.
  - 'realesrgan_crisp': Real-ESRGAN x4 + CLAHE local contrast detail enhancement.
"""

import os
import time
import math
import json
from enum import Enum
from typing import Optional, Tuple, Dict, Any

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

DELIVERY_WIDTH = 1080
DELIVERY_HEIGHT = 1920
ASPECT_RATIO = 9 / 16


class EnhancementMode(str, Enum):
    NONE = "none"
    LANCZOS = "lanczos"
    REAL_ESRGAN = "realesrgan"
    REAL_ESRGAN_CRISP = "realesrgan_crisp"


# --- RRDBNet Architecture (MediaUpscaler Compatible) ---

def _make_layer(basic_block, num_basic_block, **kwarg):
    return nn.Sequential(*[basic_block(**kwarg) for _ in range(num_basic_block)])


class ResidualDenseBlock_5C(nn.Module):
    def __init__(self, nf=64, gc=32, bias=True):
        super().__init__()
        self.conv1 = nn.Conv2d(nf, gc, 3, 1, 1, bias=bias)
        self.conv2 = nn.Conv2d(nf + gc, gc, 3, 1, 1, bias=bias)
        self.conv3 = nn.Conv2d(nf + 2 * gc, gc, 3, 1, 1, bias=bias)
        self.conv4 = nn.Conv2d(nf + 3 * gc, gc, 3, 1, 1, bias=bias)
        self.conv5 = nn.Conv2d(nf + 4 * gc, nf, 3, 1, 1, bias=bias)
        self.lrelu = nn.LeakyReLU(0.2, inplace=True)

    def forward(self, x):
        x1 = self.lrelu(self.conv1(x))
        x2 = self.lrelu(self.conv2(torch.cat((x, x1), 1)))
        x3 = self.lrelu(self.conv3(torch.cat((x, x1, x2), 1)))
        x4 = self.lrelu(self.conv4(torch.cat((x, x1, x2, x3), 1)))
        x5 = self.conv5(torch.cat((x, x1, x2, x3, x4), 1))
        return x5 * 0.2 + x


class RRDB(nn.Module):
    def __init__(self, nf, gc=32):
        super().__init__()
        self.RDB1 = ResidualDenseBlock_5C(nf, gc)
        self.RDB2 = ResidualDenseBlock_5C(nf, gc)
        self.RDB3 = ResidualDenseBlock_5C(nf, gc)

    def forward(self, x):
        return self.RDB3(self.RDB2(self.RDB1(x))) * 0.2 + x


class RRDBNet(nn.Module):
    def __init__(self, in_nc=3, out_nc=3, nf=64, nb=23, gc=32):
        super().__init__()
        self.conv_first = nn.Conv2d(in_nc, nf, 3, 1, 1, bias=True)
        self.RRDB_trunk = _make_layer(RRDB, nb, nf=nf, gc=gc)
        self.trunk_conv = nn.Conv2d(nf, nf, 3, 1, 1, bias=True)
        self.upconv1 = nn.Conv2d(nf, nf, 3, 1, 1, bias=True)
        self.upconv2 = nn.Conv2d(nf, nf, 3, 1, 1, bias=True)
        self.HRconv = nn.Conv2d(nf, nf, 3, 1, 1, bias=True)
        self.conv_last = nn.Conv2d(nf, out_nc, 3, 1, 1, bias=True)
        self.lrelu = nn.LeakyReLU(0.2, inplace=True)

    def forward(self, x):
        fea = self.conv_first(x)
        trunk = self.trunk_conv(self.RRDB_trunk(fea))
        fea = fea + trunk
        fea = self.lrelu(self.upconv1(F.interpolate(fea, scale_factor=2, mode='nearest')))
        fea = self.lrelu(self.upconv2(F.interpolate(fea, scale_factor=2, mode='nearest')))
        return self.conv_last(self.lrelu(self.HRconv(fea)))


class QualityDiagnosticReport:
    """Diagnostic ledger tracking source quality, reframing, and lossy stages."""

    def __init__(self):
        self.data: Dict[str, Any] = {
            "source": {},
            "crop": {},
            "enhancement": {},
            "encoding": {},
            "stages": []
        }

    def record_source(self, url_or_path: str, width: int, height: int, fps: Any,
                      codec: str, bitrate: Optional[int], pix_fmt: str, format_id: Optional[str] = None,
                      original_format_id: Optional[str] = None, download_duration: Optional[float] = None):
        self.data["source"] = {
            "input": os.path.basename(url_or_path) if os.path.isfile(url_or_path) else url_or_path,
            "width": int(width),
            "height": int(height),
            "fps": round(float(fps), 2) if fps else 30.0,
            "codec": str(codec),
            "bitrate": bitrate,
            "pix_fmt": str(pix_fmt),
            "format_id": format_id,
            "original_selected_format": original_format_id or format_id,
            "actual_downloaded_format": format_id,
            "download_duration_seconds": round(float(download_duration), 2) if download_duration is not None else None,
            "is_sub_hd": height < 720
        }

    def record_crop(self, x1: int, y1: int, x2: int, y2: int, strategy: str, output_res=None):
        crop_w = x2 - x1
        crop_h = y2 - y1
        crop_pixels = crop_w * crop_h
        delivery_pixels = (output_res[0] * output_res[1]) if output_res else DELIVERY_WIDTH * DELIVERY_HEIGHT
        scaling_ratio = round(delivery_pixels / crop_pixels, 2) if crop_pixels > 0 else 1.0

        self.data["crop"] = {
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "crop_width": crop_w,
            "crop_height": crop_h,
            "effective_crop_pixels": crop_pixels,
            "delivery_pixels": delivery_pixels,
            "scaling_ratio": scaling_ratio,
            "strategy": strategy,
            "detail_notice": "Geometric interpolation remaps crop pixels; it does not synthesize new optical detail."
        }

    def record_enhancement(self, mode: str, device: str, input_res: Tuple[int, int],
                           output_res: Tuple[int, int], tile_size: Optional[int] = None,
                           avg_fps: Optional[float] = None):
        self.data["enhancement"] = {
            "mode": mode,
            "device": device,
            "input_resolution": f"{input_res[0]}x{input_res[1]}",
            "output_resolution": f"{output_res[0]}x{output_res[1]}",
            "tile_size": tile_size,
            "avg_fps": avg_fps
        }

    def record_stage(self, stage_name: str, lossy: bool, details: str):
        self.data["stages"].append({
            "stage": stage_name,
            "lossy": lossy,
            "details": details,
            "timestamp": time.time()
        })

    def save(self, output_json_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(output_json_path)), exist_ok=True)
        with open(output_json_path, 'w') as f:
            json.dump(self.data, f, indent=2, default=str)

    def summary(self) -> str:
        s = self.data.get("source", {})
        c = self.data.get("crop", {})
        e = self.data.get("enhancement", {})
        lossy_count = sum(1 for st in self.data.get("stages", []) if st.get("lossy"))
        return (
            f"Quality Diagnostic Summary:\n"
            f"  Source Acquisition: {s.get('width')}x{s.get('height')} @ {s.get('fps')} fps ({s.get('codec')}, {s.get('pix_fmt')})\n"
            f"  Format ID: {s.get('format_id', 'local')} | Sub-HD Alert: {s.get('is_sub_hd')}\n"
            f"  Effective Crop: {c.get('crop_width')}x{c.get('crop_height')} ({c.get('effective_crop_pixels')} px, scaling ratio: {c.get('scaling_ratio')}x, strategy: {c.get('strategy')})\n"
            f"  Enhancement Mode: {e.get('mode')} on {e.get('device')} -> Final Delivery: {e.get('output_resolution')}\n"
            f"  Total Lossy Encode Stages: {lossy_count}"
        )


class QualityEnhancer:
    """
    Central quality engine for OpenShorts.
    Provides fast Lanczos4 resampling and deep Real-ESRGAN super-resolution.
    """

    def __init__(self, mode: EnhancementMode = EnhancementMode.LANCZOS,
                 weights_path: Optional[str] = None,
                 tile_size: int = 192,
                 tile_pad: int = 12, fail_on_error: bool = False):
        self.fail_on_error = fail_on_error
        self.mode = mode
        self.tile_size = tile_size
        self.tile_pad = tile_pad
        self.device = self._select_device()
        self.model: Optional[RRDBNet] = None

        if weights_path is None:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            candidates = [
                os.path.join(script_dir, 'weights', 'RealESRGAN_x4plus.pth'),
                os.path.join(script_dir, '..', 'MediaUpscaler', 'weights', 'RealESRGAN_x4plus.pth'),
            ]
            for c in candidates:
                if os.path.exists(c) and os.path.getsize(c) > 1000:
                    weights_path = os.path.abspath(c)
                    break
        self.weights_path = weights_path

        if self.mode in (EnhancementMode.REAL_ESRGAN, EnhancementMode.REAL_ESRGAN_CRISP):
            self._load_model()

    def _select_device(self) -> torch.device:
        if torch.backends.mps.is_available() and torch.backends.mps.is_built():
            return torch.device('mps')
        elif torch.cuda.is_available():
            return torch.device('cuda')
        return torch.device('cpu')

    def _load_model(self):
        if not self.weights_path or not os.path.exists(self.weights_path):
            print(f"[warning] Real-ESRGAN weights not found at {self.weights_path}. Falling back to Lanczos.")
            self.mode = EnhancementMode.LANCZOS
            return

        print(f"Loading Real-ESRGAN on {self.device}...")
        t0 = time.time()
        try:
            net = RRDBNet(in_nc=3, out_nc=3, nf=64, nb=23, gc=32)
            checkpoint = torch.load(self.weights_path, map_location='cpu')
            state_dict = checkpoint['params_ema'] if 'params_ema' in checkpoint else checkpoint

            new_state_dict = {}
            for k, v in state_dict.items():
                new_k = k
                if 'body.' in new_k: new_k = new_k.replace('body.', 'RRDB_trunk.')
                if 'conv_body' in new_k: new_k = new_k.replace('conv_body', 'trunk_conv')
                if 'conv_RRDB_trunk' in new_k: new_k = new_k.replace('conv_RRDB_trunk', 'trunk_conv')
                new_k = new_k.replace('rdb1', 'RDB1').replace('rdb2', 'RDB2').replace('rdb3', 'RDB3')
                if 'conv_up1' in new_k: new_k = new_k.replace('conv_up1', 'upconv1')
                if 'conv_up2' in new_k: new_k = new_k.replace('conv_up2', 'upconv2')
                if 'conv_hr' in new_k: new_k = new_k.replace('conv_hr', 'HRconv')
                new_state_dict[new_k] = v

            net.load_state_dict(new_state_dict, strict=True)
            net.eval()
            self.model = net.to(self.device)
            print(f"[ok] Real-ESRGAN Model loaded in {time.time() - t0:.2f}s")
        except Exception as e:
            print(f"[error] Failed to load Real-ESRGAN model: {e}. Falling back to Lanczos.")
            self.mode = EnhancementMode.LANCZOS

    def _tile_process(self, img_tensor: torch.Tensor, scale: int = 4) -> torch.Tensor:
        """Memory-safe tiled inference with edge padding to avoid seam artifacts."""
        batch, channel, height, width = img_tensor.shape
        output_height = height * scale
        output_width = width * scale
        output = torch.zeros((batch, channel, output_height, output_width), device=self.device)

        tiles_x = math.ceil(width / self.tile_size)
        tiles_y = math.ceil(height / self.tile_size)

        for y in range(tiles_y):
            for x in range(tiles_x):
                ofs_x = x * self.tile_size
                ofs_y = y * self.tile_size

                input_start_x = ofs_x
                input_end_x = min(ofs_x + self.tile_size, width)
                input_start_y = ofs_y
                input_end_y = min(ofs_y + self.tile_size, height)

                input_start_x_pad = max(input_start_x - self.tile_pad, 0)
                input_end_x_pad = min(input_end_x + self.tile_pad, width)
                input_start_y_pad = max(input_start_y - self.tile_pad, 0)
                input_end_y_pad = min(input_end_y + self.tile_pad, height)

                if input_end_x_pad - input_start_x_pad <= 0 or input_end_y_pad - input_start_y_pad <= 0:
                    continue

                input_tile = img_tensor[:, :, input_start_y_pad:input_end_y_pad, input_start_x_pad:input_end_x_pad]

                with torch.no_grad():
                    output_tile = self.model(input_tile)

                output_start_x = input_start_x * scale
                output_end_x = input_end_x * scale
                output_start_y = input_start_y * scale
                output_end_y = input_end_y * scale

                tile_output_start_x = (input_start_x - input_start_x_pad) * scale
                tile_output_end_x = tile_output_start_x + (input_end_x - input_start_x) * scale
                tile_output_start_y = (input_start_y - input_start_y_pad) * scale
                tile_output_end_y = tile_output_start_y + (input_end_y - input_start_y) * scale

                output[:, :, output_start_y:output_end_y, output_start_x:output_end_x] = \
                    output_tile[:, :, tile_output_start_y:tile_output_end_y, tile_output_start_x:tile_output_end_x]

        return output

    def enhance_frame(self, frame_bgr: np.ndarray, target_w: int = DELIVERY_WIDTH,
                      target_h: int = DELIVERY_HEIGHT) -> np.ndarray:
        """
        Enhances a cropped BGR frame to standard target resolution.
        Guarantees even dimensions and high visual clarity.
        """
        target_w = target_w + (target_w % 2)
        target_h = target_h + (target_h % 2)

        if self.mode == EnhancementMode.NONE:
            if frame_bgr.shape[:2] == (target_h, target_w):
                return frame_bgr
            if target_w > frame_bgr.shape[1] or target_h > frame_bgr.shape[0]:
                raise ValueError('Native-quality mode refuses upscaling')
            return cv2.resize(frame_bgr, (target_w, target_h), interpolation=cv2.INTER_AREA)

        elif self.mode == EnhancementMode.LANCZOS:
            # High-performance Lanczos4 resampling + subtle edge contrast enhancement
            scaled = cv2.resize(frame_bgr, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
            # Subtle unsharp mask to restore edge crispness lost in cropping without ringing
            blur = cv2.GaussianBlur(scaled, (0, 0), 1.5)
            sharpened = cv2.addWeighted(scaled, 1.15, blur, -0.15, 0)
            return sharpened

        elif self.mode in (EnhancementMode.REAL_ESRGAN, EnhancementMode.REAL_ESRGAN_CRISP):
            if self.model is None:
                if self.fail_on_error:
                    raise ValueError('Requested AI enhancement is unavailable')
                return cv2.resize(frame_bgr, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)

            try:
                # Preserve input detail before inference; resize the synthesized result only.
                img_norm = frame_bgr.astype(np.float32) / 255.0
                img_tensor = torch.from_numpy(np.transpose(img_norm[:, :, [2, 1, 0]], (2, 0, 1))).float().unsqueeze(0).to(self.device)

                with torch.no_grad():
                    out_tensor = self._tile_process(img_tensor, scale=4)
                    if self.device.type == 'mps':
                        torch.mps.synchronize()

                out_np = out_tensor.squeeze().float().cpu().clamp_(0, 1).numpy()
                sr_frame = (np.transpose(out_np[[2, 1, 0], :, :], (1, 2, 0)) * 255.0).round().astype(np.uint8)

                if self.mode == EnhancementMode.REAL_ESRGAN_CRISP:
                    # MediaUpscaler Crisp Preset: CLAHE + detailEnhance
                    lab = cv2.cvtColor(sr_frame, cv2.COLOR_BGR2LAB)
                    l, a, b = cv2.split(lab)
                    clahe = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(8, 8))
                    l = clahe.apply(l)
                    enhanced = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
                    sr_frame = cv2.detailEnhance(enhanced, sigma_s=8, sigma_r=0.10)

                if sr_frame.shape[:2] != (target_h, target_w):
                    sr_frame = cv2.resize(sr_frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
                return sr_frame
            except Exception as e:
                if self.fail_on_error:
                    raise ValueError('AI frame inference failed; original retained, no fallback applied') from e
                print(f"[warning] Real-ESRGAN frame inference failed ({e}). Falling back to Lanczos.")
                scaled = cv2.resize(frame_bgr, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
                blur = cv2.GaussianBlur(scaled, (0, 0), 1.5)
                return cv2.addWeighted(scaled, 1.15, blur, -0.15, 0)

        return cv2.resize(frame_bgr, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)


def get_delivery_dimensions(orig_w: int, orig_h: int) -> Tuple[int, int]:
    """Largest even approximately-9:16 crop supported by actual source pixels."""
    from native_quality import native_vertical_dimensions
    return native_vertical_dimensions(orig_w, orig_h)
