import io
import math
import zipfile
from typing import List, Tuple, Optional
import numpy as np
from PIL import Image, ImageSequence
import imageio.v3 as iio


def _get_union_bbox(frames_rgba: List[Image.Image], alpha_threshold: int = 8) -> Optional[Tuple[int, int, int, int]]:
    min_x, min_y = math.inf, math.inf
    max_x, max_y = -1, -1

    for frame in frames_rgba:
        arr = np.array(frame, dtype=np.uint8)
        alpha = arr[:, :, 3]
        ys, xs = np.where(alpha > alpha_threshold)
        if xs.size == 0 or ys.size == 0:
            continue
        min_x = min(min_x, int(xs.min()))
        min_y = min(min_y, int(ys.min()))
        max_x = max(max_x, int(xs.max()))
        max_y = max(max_y, int(ys.max()))

    if max_x < 0 or max_y < 0:
        return None
    return (int(min_x), int(min_y), int(max_x) + 1, int(max_y) + 1)


def _fit_frame_512(
    frame: Image.Image,
    bbox: Tuple[int, int, int, int],
    target_size: int = 512,
    resample=Image.Resampling.LANCZOS,
) -> Image.Image:
    cropped = frame.crop(bbox)
    cw, ch = cropped.size
    if cw <= 0 or ch <= 0:
        return Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))

    scale = target_size / max(cw, ch)
    new_w = max(1, int(round(cw * scale)))
    new_h = max(1, int(round(ch * scale)))

    resized = cropped.resize((new_w, new_h), resample=resample)
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    offset_x = (target_size - new_w) // 2
    offset_y = (target_size - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)
    return canvas


def crop_static_png_to_512(image_bytes: bytes, pixel_mode: bool = False) -> bytes:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    bbox = _get_union_bbox([img])
    resample = Image.Resampling.NEAREST if pixel_mode else Image.Resampling.LANCZOS

    if bbox is None:
        out_img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    else:
        out_img = _fit_frame_512(img, bbox, 512, resample=resample)

    out_buf = io.BytesIO()
    out_img.save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue()


def _load_frames_from_gif_or_webp(data: bytes) -> Tuple[List[Image.Image], List[int]]:
    im = Image.open(io.BytesIO(data))
    frames: List[Image.Image] = []
    durations: List[int] = []

    for frame in ImageSequence.Iterator(im):
        rgba = frame.convert("RGBA")
        frames.append(rgba)
        dur = frame.info.get("duration", im.info.get("duration", 40))
        durations.append(max(20, int(dur)))

    return frames, durations


def _load_frames_from_webm(data: bytes) -> Tuple[List[Image.Image], List[int]]:
    frames: List[Image.Image] = []
    try:
        meta = iio.immeta(data, plugin="pyav")
        fps = float(meta.get("fps", 30.0)) or 30.0
    except Exception:
        fps = 30.0

    dur_ms = max(20, int(round(1000.0 / fps)))
    raw_frames = iio.imread(data, plugin="pyav")
    for arr in raw_frames:
        if arr.shape[2] == 3:
            alpha = np.full((arr.shape[0], arr.shape[1], 1), 255, dtype=np.uint8)
            arr = np.concatenate([arr, alpha], axis=2)
        frames.append(Image.fromarray(arr, mode="RGBA"))

    durations = [dur_ms] * len(frames)
    return frames, durations


def _encode_transparent_gif(frames: List[Image.Image], durations: List[int]) -> bytes:
    gif_frames: List[Image.Image] = []
    for frame in frames:
        arr = np.array(frame, dtype=np.uint8)
        alpha = arr[:, :, 3]
        rgb = Image.fromarray(arr[:, :, :3], mode="RGB")
        pal_img = rgb.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        pal_arr = np.array(pal_img, dtype=np.uint8)
        pal_arr[alpha < 128] = 255

        palette = pal_img.getpalette() or []
        palette = palette[: 255 * 3] + [0] * max(0, 255 * 3 - len(palette))
        palette += [0, 0, 0]

        out_p = Image.fromarray(pal_arr, mode="P")
        out_p.putpalette(palette)
        out_p.info["transparency"] = 255
        out_p.info["disposal"] = 2
        gif_frames.append(out_p)

    out_buf = io.BytesIO()
    gif_frames[0].save(
        out_buf,
        format="GIF",
        save_all=True,
        append_images=gif_frames[1:],
        duration=durations,
        loop=0,
        transparency=255,
        disposal=2,
        optimize=False,
    )
    return out_buf.getvalue()


def crop_animated_to_512_gif(
    data: bytes,
    ext: str = "webp",
    pixel_mode: bool = False,
) -> bytes:
    ext_clean = ext.lower().lstrip(".")
    if ext_clean == "webm":
        frames, durations = _load_frames_from_webm(data)
    else:
        frames, durations = _load_frames_from_gif_or_webp(data)

    if not frames:
        raise ValueError("Не удалось извлечь кадры из анимации.")

    bbox = _get_union_bbox(frames)
    resample = Image.Resampling.NEAREST if pixel_mode else Image.Resampling.LANCZOS

    fitted_frames: List[Image.Image] = []
    for f in frames:
        if bbox is None:
            fitted_frames.append(Image.new("RGBA", (512, 512), (0, 0, 0, 0)))
        else:
            fitted_frames.append(_fit_frame_512(f, bbox, 512, resample=resample))

    return _encode_transparent_gif(fitted_frames, durations)


def build_zip_chunks(
    files: List[Tuple[str, bytes]],
    base_name: str,
    max_bytes: int = 45 * 1024 * 1024,
) -> List[Tuple[str, bytes]]:
    chunks: List[Tuple[str, bytes]] = []
    current_buf = io.BytesIO()
    current_zip = zipfile.ZipFile(current_buf, mode="w", compression=zipfile.ZIP_DEFLATED)
    part_idx = 1
    items_in_current = 0

    for filename, content in files:
        if items_in_current > 0 and (current_buf.tell() + len(content)) > max_bytes:
            current_zip.close()
            chunks.append((f"{base_name}_part{part_idx}.zip", current_buf.getvalue()))
            part_idx += 1
            current_buf = io.BytesIO()
            current_zip = zipfile.ZipFile(current_buf, mode="w", compression=zipfile.ZIP_DEFLATED)
            items_in_current = 0

        current_zip.writestr(filename, content)
        items_in_current += 1

    current_zip.close()
    if items_in_current > 0:
        name = f"{base_name}.zip" if part_idx == 1 else f"{base_name}_part{part_idx}.zip"
        chunks.append((name, current_buf.getvalue()))

    return chunks
