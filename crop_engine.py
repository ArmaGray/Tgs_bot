import gzip
import io
import json
import os
import subprocess
import tempfile
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageSequence

try:
    from rlottie_python import LottieAnimation
    HAS_RLOTTIE = True
except Exception:
    HAS_RLOTTIE = False

CANVAS_SIZE = 512
MAX_DURATION_SEC = 2.95
MAX_FILE_BYTES = 63500  # Strict <= 64 KB limit for all output files


def _bg_color_mask(rgba: np.ndarray, tol: int = 24) -> np.ndarray:
    """Detect solid background color from corners if image lacks transparency."""
    h, w, _ = rgba.shape
    alpha = rgba[:, :, 3]
    if np.any(alpha < 250):
        return alpha > 10

    corners = np.array([
        rgba[0, 0, :3],
        rgba[0, w - 1, :3],
        rgba[h - 1, 0, :3],
        rgba[h - 1, w - 1, :3],
    ], dtype=np.int16)

    ref = np.median(corners, axis=0)
    dists = np.max(np.abs(corners - ref), axis=1)
    if np.sum(dists <= tol) < 3:
        return np.ones((h, w), dtype=bool)

    diff = np.max(np.abs(rgba[:, :, :3].astype(np.int16) - ref), axis=2)
    return diff > tol


def get_frame_bbox(img: Image.Image) -> Optional[Tuple[int, int, int, int]]:
    """Return bounding box (left, top, right, bottom) of visible content in a single RGBA frame."""
    rgba_img = img.convert("RGBA")
    arr = np.array(rgba_img)
    mask = _bg_color_mask(arr)
    ys, xs = np.where(mask)
    if len(xs) == 0 or len(ys) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def compute_union_bbox(frames: List[Image.Image]) -> Optional[Tuple[int, int, int, int]]:
    """Compute the union bounding box across all animation frames to preserve motion amplitude."""
    union: Optional[Tuple[int, int, int, int]] = None
    for frame in frames:
        bbox = get_frame_bbox(frame)
        if bbox is None:
            continue
        if union is None:
            union = bbox
        else:
            union = (
                min(union[0], bbox[0]),
                min(union[1], bbox[1]),
                max(union[2], bbox[2]),
                max(union[3], bbox[3]),
            )
    return union


def fit_frame_to_512(
    frame: Image.Image,
    union_bbox: Tuple[int, int, int, int],
    target_size: int = CANVAS_SIZE,
    remove_solid_bg: bool = False,
) -> Image.Image:
    """Crop frame by union_bbox and scale proportionally into target_size x target_size centered."""
    rgba = frame.convert("RGBA")
    if remove_solid_bg:
        arr = np.array(rgba)
        if not np.any(arr[:, :, 3] < 250):
            mask = _bg_color_mask(arr)
            arr[:, :, 3] = np.where(mask, 255, 0)
            rgba = Image.fromarray(arr, "RGBA")

    cropped = rgba.crop(union_bbox)
    cw, ch = cropped.size
    if cw <= 0 or ch <= 0:
        return Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))

    scale = min(target_size / cw, target_size / ch)
    new_w = max(1, int(round(cw * scale)))
    new_h = max(1, int(round(ch * scale)))

    resized = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    offset_x = (target_size - new_w) // 2
    offset_y = (target_size - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)
    return canvas


def _speedup_durations_to_limit(durations_ms: List[int], max_total_sec: float = MAX_DURATION_SEC) -> List[int]:
    """
    If total duration of frames exceeds max_total_sec, proportionally speed up
    every frame's delay so the full animation fits within max_total_sec without cutting.
    """
    if not durations_ms:
        return durations_ms
    clean = [max(10, int(d or 33)) for d in durations_ms]
    total_ms = sum(clean)
    limit_ms = int(max_total_sec * 1000)
    if total_ms <= limit_ms:
        return clean

    factor = limit_ms / float(total_ms)
    return [max(10, int(round(d * factor))) for d in clean]


def _encode_png_under_limit(img: Image.Image, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """Encode 512x512 RGBA PNG under 64 KB using lossless optimization first, then adaptive palette quantization."""
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True, compress_level=9)
    data = out.getvalue()
    if len(data) <= max_bytes:
        return data

    for colors in (256, 192, 128, 96, 64, 48, 32, 24, 16):
        quantized = img.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.FLOYDSTEINBERG)
        out = io.BytesIO()
        quantized.save(out, format="PNG", optimize=True, compress_level=9)
        data = out.getvalue()
        if len(data) <= max_bytes:
            return data

    for colors in (32, 16, 8):
        quantized = img.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
        out = io.BytesIO()
        quantized.save(out, format="PNG", optimize=True, compress_level=9)
        data = out.getvalue()
        if len(data) <= max_bytes:
            return data

    return data


def crop_static_image_bytes(data: bytes, out_format: str = "PNG") -> bytes:
    """Crop PNG/JPEG/WEBP static image to edges and fit into 512x512 transparent PNG (<= 64 KB)."""
    with Image.open(io.BytesIO(data)) as im:
        frame = im.convert("RGBA")

    bbox = get_frame_bbox(frame)
    if bbox is None:
        bbox = (0, 0, frame.width, frame.height)

    has_alpha = np.any(np.array(frame)[:, :, 3] < 250)
    result = fit_frame_to_512(frame, bbox, CANVAS_SIZE, remove_solid_bg=not has_alpha)

    if out_format.upper() == "PNG":
        return _encode_png_under_limit(result, MAX_FILE_BYTES)

    out = io.BytesIO()
    result.save(out, format=out_format)
    return out.getvalue()


def _encode_gif_under_limit(
    frames: List[Image.Image],
    durations: List[int],
    loop: int = 0,
    max_bytes: int = MAX_FILE_BYTES,
) -> bytes:
    """Encode 512x512 transparent GIF under 64 KB by adapting color count and frame subsampling."""
    cur_frames = list(frames)
    cur_durations = list(durations)

    for max_f in (len(cur_frames), 36, 28, 22, 16, 12):
        if len(cur_frames) > max_f:
            step = len(cur_frames) / float(max_f)
            idxs = [min(len(cur_frames) - 1, int(round(i * step))) for i in range(max_f)]
            cur_frames = [cur_frames[i] for i in idxs]
            cur_durations = [max(20, int(round(cur_durations[i] * step))) for i in idxs]
            cur_durations = _speedup_durations_to_limit(cur_durations, MAX_DURATION_SEC)

        for colors in (255, 128, 64, 32, 16):
            gif_frames: List[Image.Image] = []
            for pf in cur_frames:
                alpha = pf.getchannel("A")
                p_frame = pf.convert("RGB").quantize(
                    colors=colors,
                    method=Image.Quantize.FASTOCTREE,
                    dither=Image.Dither.NONE,
                )
                mask = Image.eval(alpha, lambda a: 255 if a <= 128 else 0)
                p_frame.paste(255, mask)
                p_frame.info["transparency"] = 255
                gif_frames.append(p_frame)

            out = io.BytesIO()
            gif_frames[0].save(
                out,
                format="GIF",
                save_all=True,
                append_images=gif_frames[1:],
                duration=cur_durations,
                loop=loop,
                disposal=2,
                transparency=255,
                optimize=True,
            )
            data = out.getvalue()
            if len(data) <= max_bytes:
                return data

    return data


def crop_gif_bytes(data: bytes) -> bytes:
    """Crop animated GIF using union bounding box across all frames, fit into 512x512, speed up to <= 3s, and keep <= 64 KB."""
    frames: List[Image.Image] = []
    durations: List[int] = []
    loop = 0

    with Image.open(io.BytesIO(data)) as im:
        loop = im.info.get("loop", 0)
        for frame in ImageSequence.Iterator(im):
            durations.append(int(frame.info.get("duration", 33) or 33))
            frames.append(frame.convert("RGBA"))

    if not frames:
        raise ValueError("Empty GIF")

    durations = _speedup_durations_to_limit(durations, MAX_DURATION_SEC)

    union_bbox = compute_union_bbox(frames)
    if union_bbox is None:
        union_bbox = (0, 0, frames[0].width, frames[0].height)

    has_alpha = any(np.any(np.array(f)[:, :, 3] < 250) for f in frames)
    processed_frames = [
        fit_frame_to_512(f, union_bbox, CANVAS_SIZE, remove_solid_bg=not has_alpha)
        for f in frames
    ]

    return _encode_gif_under_limit(processed_frames, durations, loop=loop, max_bytes=MAX_FILE_BYTES)


def _get_ffmpeg_bin() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _decode_webm_frames(webm_bytes: bytes) -> Tuple[List[Image.Image], float]:
    """Decode WebM with alpha channel (libvpx-vp9) into RGBA PIL frames using ffmpeg."""
    ffmpeg_bin = _get_ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "input.webm")
        out_pattern = os.path.join(tmpdir, "frame_%04d.png")
        with open(in_path, "wb") as f:
            f.write(webm_bytes)

        probe_cmd = [ffmpeg_bin, "-i", in_path]
        probe_res = subprocess.run(probe_cmd, capture_output=True, text=True)
        fps = 30.0
        for token in probe_res.stderr.split(","):
            if "fps" in token:
                parts = token.strip().split()
                try:
                    fps = float(parts[0])
                except Exception:
                    pass
                break

        cmd = [
            ffmpeg_bin,
            "-y",
            "-c:v", "libvpx-vp9",
            "-i", in_path,
            "-pix_fmt", "rgba",
            out_pattern,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            fallback_cmd = [
                ffmpeg_bin,
                "-y",
                "-i", in_path,
                "-pix_fmt", "rgba",
                out_pattern,
            ]
            res2 = subprocess.run(fallback_cmd, capture_output=True, text=True)
            if res2.returncode != 0:
                raise RuntimeError(f"FFmpeg decode failed: {res2.stderr[-300:]}")

        frame_files = sorted(f for f in os.listdir(tmpdir) if f.startswith("frame_") and f.endswith(".png"))
        frames: List[Image.Image] = []
        for fn in frame_files:
            with Image.open(os.path.join(tmpdir, fn)) as im:
                frames.append(im.convert("RGBA"))

        if not frames:
            raise ValueError("No frames decoded from WebM")
        return frames, max(1.0, min(60.0, fps))


def _resample_frames_to_target_fps(frames: List[Image.Image], orig_fps: float, target_fps: int) -> List[Image.Image]:
    """
    Resample a frame sequence at orig_fps onto a strict target_fps timeline (30 or 60).
    If total duration exceeds MAX_DURATION_SEC, speeds up playback to MAX_DURATION_SEC
    and samples exact frames at target_fps.
    """
    orig_fps = max(1.0, orig_fps)
    orig_dur = len(frames) / orig_fps
    final_dur = min(orig_dur, MAX_DURATION_SEC)
    target_count = max(1, min(int(round(final_dur * target_fps)), int(MAX_DURATION_SEC * target_fps)))

    if target_count == 1:
        return [frames[0]]

    resampled: List[Image.Image] = []
    max_idx = len(frames) - 1
    for i in range(target_count):
        src_idx = int(round((i / float(target_count - 1)) * max_idx))
        resampled.append(frames[min(max_idx, max(0, src_idx))])
    return resampled


def _encode_webm_512(frames: List[Image.Image], fps: float, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """
    Encode RGBA 512x512 frames into Telegram-compliant transparent VP9 WebM (<= 3s, <= 64 KB)
    at a strict frame rate of 30 FPS (Telegram WebM video sticker standard).
    """
    ffmpeg_bin = _get_ffmpeg_bin()
    target_fps = 30
    cur_frames = _resample_frames_to_target_fps(frames, orig_fps=fps, target_fps=target_fps)

    last_data = b""
    with tempfile.TemporaryDirectory() as tmpdir:
        for idx, frame in enumerate(cur_frames, start=1):
            frame.save(os.path.join(tmpdir, f"f_{idx:04d}.png"), format="PNG")

        in_pattern = os.path.join(tmpdir, "f_%04d.png")
        out_path = os.path.join(tmpdir, "out.webm")

        for crf, bitrate in (
            ("34", "150k"),
            ("40", "110k"),
            ("46", "80k"),
            ("52", "55k"),
            ("58", "38k"),
            ("63", "24k"),
        ):
            cmd = [
                ffmpeg_bin,
                "-y",
                "-framerate", str(target_fps),
                "-i", in_pattern,
                "-c:v", "libvpx-vp9",
                "-pix_fmt", "yuva420p",
                "-r", str(target_fps),
                "-crf", crf,
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", "64k",
                "-auto-alt-ref", "0",
                "-an",
                "-t", f"{MAX_DURATION_SEC:.2f}",
                out_path,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and os.path.exists(out_path):
                with open(out_path, "rb") as f:
                    last_data = f.read()
                if len(last_data) <= max_bytes:
                    return last_data

    if last_data:
        return last_data
    raise RuntimeError("FFmpeg WebM encoding failed")


def crop_webm_bytes(data: bytes) -> bytes:
    """Crop WebM video sticker to edges (512x512), speed up if > 3s, enforce 30 FPS, and keep <= 64 KB."""
    frames, fps = _decode_webm_frames(data)
    union_bbox = compute_union_bbox(frames)
    if union_bbox is None:
        union_bbox = (0, 0, frames[0].width, frames[0].height)

    has_alpha = any(np.any(np.array(f)[:, :, 3] < 250) for f in frames)
    fitted = [
        fit_frame_to_512(f, union_bbox, CANVAS_SIZE, remove_solid_bg=not has_alpha)
        for f in frames
    ]
    return _encode_webm_512(fitted, fps=fps, max_bytes=MAX_FILE_BYTES)


def gif_to_tgs_512(gif_bytes: bytes, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """
    Crop an animated GIF to 512x512 with motion amplitude, speed up to <= 3s if longer,
    and convert into a valid Telegram animated TGS (30 or 60 FPS, <= 64 KB).
    """
    frames_rgba: List[Image.Image] = []
    durations: List[int] = []

    with Image.open(io.BytesIO(gif_bytes)) as im:
        for frame in ImageSequence.Iterator(im):
            durations.append(int(frame.info.get("duration", 33) or 33))
            frames_rgba.append(frame.convert("RGBA"))

    if not frames_rgba:
        raise ValueError("Empty GIF")

    durations = _speedup_durations_to_limit(durations, MAX_DURATION_SEC)

    union_bbox = compute_union_bbox(frames_rgba)
    if union_bbox is None:
        union_bbox = (0, 0, frames_rgba[0].width, frames_rgba[0].height)

    has_alpha = any(np.any(np.array(f)[:, :, 3] < 250) for f in frames_rgba)
    fitted = [
        fit_frame_to_512(f, union_bbox, CANVAS_SIZE, remove_solid_bg=not has_alpha)
        for f in frames_rgba
    ]

    if len(fitted) > 45:
        step = len(fitted) / 45.0
        idxs = [min(len(fitted) - 1, int(round(i * step))) for i in range(45)]
        fitted = [fitted[i] for i in idxs]
        durations = [max(20, int(round(durations[i] * step))) for i in idxs]
        durations = _speedup_durations_to_limit(durations, MAX_DURATION_SEC)

    # Pick 60 FPS for fast/high-rate GIFs (<= 20ms frame delay), otherwise 30 FPS
    min_delay = min(durations) if durations else 33
    fps = 60 if min_delay <= 20 else 30

    gz = b""
    for grid in (64, 48, 36, 28, 24, 18):
        layers = []
        cur_frame = 0
        cell = 512.0 / grid

        for f_idx, frame in enumerate(fitted):
            small = frame.resize((grid, grid), Image.Resampling.NEAREST)
            dur_ms = durations[f_idx] if f_idx < len(durations) else int(round(1000.0 / fps))
            dur_frames = max(1, round((dur_ms / 1000.0) * fps))
            ip = cur_frame
            op = cur_frame + dur_frames
            cur_frame = op

            arr = small.load()
            color_rects = {}
            for y in range(grid):
                x = 0
                while x < grid:
                    r, g, b, a = arr[x, y]
                    if a < 64:
                        x += 1
                        continue
                    rq, gq, bq = (r // 8) * 8, (g // 8) * 8, (b // 8) * 8
                    run_start = x
                    while x < grid:
                        nr, ng, nb, na = arr[x, y]
                        if na < 64 or ((nr // 8) * 8, (ng // 8) * 8, (nb // 8) * 8) != (rq, gq, bq):
                            break
                        x += 1
                    color_rects.setdefault((rq, gq, bq), []).append((run_start, y, x - run_start, 1))

            shapes = []
            for (r, g, b), rects in color_rects.items():
                items = []
                for rx, ry, rw, rh in rects:
                    items.append({
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [round(rw * cell, 1), round(rh * cell, 1)]},
                        "p": {"a": 0, "k": [round((rx + rw / 2.0) * cell, 1), round((ry + rh / 2.0) * cell, 1)]},
                        "r": {"a": 0, "k": 0},
                    })
                items.append({
                    "ty": "fl",
                    "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                    "o": {"a": 0, "k": 100},
                    "r": 1,
                })
                items.append({
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                })
                shapes.append({"ty": "gr", "it": items})

            layers.append({
                "ddd": 0,
                "ind": f_idx + 1,
                "ty": 4,
                "nm": f"f{f_idx}",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [100, 100, 100]},
                },
                "ao": 0,
                "shapes": shapes,
                "ip": ip,
                "op": max(ip + 1, op),
                "st": ip,
                "bm": 0,
            })

        total_op = min(max(1, cur_frame), int(MAX_DURATION_SEC * fps))
        lottie = {
            "v": "5.5.2",
            "fr": fps,
            "ip": 0,
            "op": total_op,
            "w": 512,
            "h": 512,
            "nm": "GifTGS",
            "ddd": 0,
            "assets": [],
            "layers": layers,
            "tgs": 1,
        }
        raw = json.dumps(lottie, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=9)
        if len(gz) <= max_bytes:
            return gz

    return gz


def _render_lottie_frames(lottie_dict: dict) -> List[Image.Image]:
    """Render frames of a Lottie dict via rlottie-python to measure true visual bounds."""
    if not HAS_RLOTTIE:
        raise RuntimeError("rlottie-python is not installed")

    raw_json = json.dumps(lottie_dict, ensure_ascii=False)
    anim = LottieAnimation.from_data(raw_json)
    total_frames = max(1, int(anim.lottie_animation_get_totalframe()))
    w, h = anim.lottie_animation_get_size()
    if w <= 0 or h <= 0:
        w = int(lottie_dict.get("w", 512)) or 512
        h = int(lottie_dict.get("h", 512)) or 512

    if total_frames <= 60:
        indices = list(range(total_frames))
    else:
        step = total_frames / 60.0
        indices = sorted(set(min(total_frames - 1, int(round(i * step))) for i in range(60)))

    rendered: List[Image.Image] = []
    for idx in indices:
        buf = anim.lottie_animation_render(idx, width=w, height=h)
        img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).copy()
        rendered.append(img)

    return rendered


def _rescale_lottie_keyframes(obj, scale_time: float, ip_offset: float):
    """Recursively rescale all keyframe times 't' in Lottie properties so animation speeds up cleanly."""
    if isinstance(obj, dict):
        if "t" in obj and isinstance(obj["t"], (int, float)):
            obj["t"] = round((float(obj["t"]) - ip_offset) * scale_time, 3)
        for v in obj.values():
            _rescale_lottie_keyframes(v, scale_time, ip_offset)
    elif isinstance(obj, list):
        for item in obj:
            _rescale_lottie_keyframes(item, scale_time, ip_offset)


def _rescale_lottie_layer_timing(layer: dict, scale_time: float, ip_offset: float):
    """Rescale layer in/out/start times and nested precomp layers."""
    if not isinstance(layer, dict):
        return
    for key in ("ip", "op", "st"):
        if key in layer and isinstance(layer[key], (int, float)):
            layer[key] = round((float(layer[key]) - ip_offset) * scale_time, 3)
    if "ks" in layer:
        _rescale_lottie_keyframes(layer["ks"], scale_time, ip_offset)
    if "shapes" in layer:
        _rescale_lottie_keyframes(layer["shapes"], scale_time, ip_offset)
    if "ef" in layer:
        _rescale_lottie_keyframes(layer["ef"], scale_time, ip_offset)
    if "masksProperties" in layer:
        _rescale_lottie_keyframes(layer["masksProperties"], scale_time, ip_offset)


def _enforce_lottie_fps_and_3s_limit(data: dict, max_sec: float = MAX_DURATION_SEC) -> dict:
    """
    Enforce Telegram-valid frame rate (strictly 30 or 60 FPS) and <= 3s duration.
    Preserves 30 FPS if source was <= 30 FPS, or 60 FPS otherwise, while speeding up
    animations longer than 3 seconds proportionally.
    """
    orig_fr = float(data.get("fr", 60) or 60)
    ip = float(data.get("ip", 0) or 0)
    op = float(data.get("op", 60) or 60)
    total_frames = max(1.0, op - ip)
    duration_sec = total_frames / orig_fr

    # Choose strictly 30 or 60 FPS
    target_fr = 30 if orig_fr <= 30.5 else 60
    target_duration = min(duration_sec, max_sec)
    target_total_frames = max(1.0, round(target_duration * target_fr, 2))

    if int(round(orig_fr)) == target_fr and duration_sec <= max_sec and ip == 0:
        data["fr"] = target_fr
        return data

    scale_time = target_total_frames / total_frames

    for lyr in data.get("layers", []):
        _rescale_lottie_layer_timing(lyr, scale_time, ip)

    for asset in data.get("assets", []):
        if isinstance(asset, dict) and "layers" in asset:
            for sub_lyr in asset["layers"]:
                _rescale_lottie_layer_timing(sub_lyr, scale_time, ip)

    data["fr"] = target_fr
    data["ip"] = 0
    data["op"] = max(1, int(round(target_total_frames)))
    return data


def _wrap_and_transform_lottie(
    lottie_dict: dict,
    union_bbox: Tuple[int, int, int, int],
    target_size: int = CANVAS_SIZE,
) -> dict:
    """
    Wrap top-level Lottie layers under a parent Null transform layer that crops
    to union_bbox, scales proportionally to fit target_size x target_size centered,
    and enforces strictly 30 or 60 FPS and <= 3s duration.
    """
    data = json.loads(json.dumps(lottie_dict))
    data = _enforce_lottie_fps_and_3s_limit(data, MAX_DURATION_SEC)

    x0, y0, x1, y1 = union_bbox
    bw = max(1.0, float(x1 - x0))
    bh = max(1.0, float(y1 - y0))

    scale_factor = min(target_size / bw, target_size / bh)
    scale_pct = round(scale_factor * 100.0, 4)

    bbox_cx = (x0 + x1) / 2.0
    bbox_cy = (y0 + y1) / 2.0

    target_cx = target_size / 2.0
    target_cy = target_size / 2.0

    layers = data.get("layers", [])
    existing_inds = [int(lyr.get("ind", 0)) for lyr in layers if isinstance(lyr, dict)]
    root_ind = (max(existing_inds) + 1) if existing_inds else 9999

    ip = data.get("ip", 0)
    op = data.get("op", 60)

    root_layer = {
        "ddd": 0,
        "ind": root_ind,
        "ty": 3,
        "nm": "CropRoot",
        "sr": 1,
        "ks": {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [round(target_cx, 3), round(target_cy, 3), 0]},
            "a": {"a": 0, "k": [round(bbox_cx, 3), round(bbox_cy, 3), 0]},
            "s": {"a": 0, "k": [scale_pct, scale_pct, 100]},
        },
        "ao": 0,
        "ip": ip,
        "op": op,
        "st": 0,
        "bm": 0,
    }

    for lyr in layers:
        if isinstance(lyr, dict) and "parent" not in lyr:
            lyr["parent"] = root_ind

    layers.append(root_layer)
    data["layers"] = layers
    data["w"] = target_size
    data["h"] = target_size
    data["tgs"] = 1
    return data


def _round_floats(obj, ndigits: int = 2):
    if isinstance(obj, float):
        r = round(obj, ndigits)
        return int(r) if r.is_integer() else r
    if isinstance(obj, list):
        return [_round_floats(x, ndigits) for x in obj]
    if isinstance(obj, dict):
        return {k: _round_floats(v, ndigits) for k, v in obj.items()}
    return obj


def _reencode_tgs_and_json_under_limit(lottie_dict: dict, max_bytes: int = MAX_FILE_BYTES) -> Tuple[bytes, bytes]:
    """Compress both gzipped TGS and raw JSON under the strict 64 KB limit."""
    raw = json.dumps(lottie_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=9)

    if len(compressed) > max_bytes or len(raw) > max_bytes:
        for digits in (2, 1, 0):
            compact_dict = _round_floats(lottie_dict, digits)
            cand_raw = json.dumps(compact_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            cand_gz = gzip.compress(cand_raw, compresslevel=9)
            raw = cand_raw
            compressed = cand_gz
            if len(compressed) <= max_bytes and len(raw) <= max_bytes:
                break

    return compressed, raw


def crop_tgs_or_json_bytes(data: bytes, is_tgs: bool = True) -> Tuple[bytes, bytes]:
    """
    Crop a .tgs or Lottie .json file to edges (512x512) across all animation frames,
    enforce strictly 30 or 60 FPS and <= 3s duration, and keep output size <= 64 KB.
    Returns (tgs_bytes, json_bytes).
    """
    if is_tgs:
        try:
            raw_json = gzip.decompress(data).decode("utf-8")
        except Exception:
            raw_json = data.decode("utf-8")
    else:
        raw_json = data.decode("utf-8")

    lottie_dict = json.loads(raw_json)
    orig_w = int(lottie_dict.get("w", 512) or 512)
    orig_h = int(lottie_dict.get("h", 512) or 512)

    frames = _render_lottie_frames(lottie_dict)
    union_bbox = compute_union_bbox(frames)
    if union_bbox is None:
        union_bbox = (0, 0, orig_w, orig_h)

    cropped_dict = _wrap_and_transform_lottie(lottie_dict, union_bbox, CANVAS_SIZE)
    tgs_bytes, json_bytes = _reencode_tgs_and_json_under_limit(cropped_dict, MAX_FILE_BYTES)
    return tgs_bytes, json_bytes
