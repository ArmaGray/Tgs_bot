import io
import os
import gzip
import json
import tempfile
import numpy as np
from PIL import Image
import imageio.v3 as iio

try:
    from rlottie_python import LottieAnimation
except ImportError:
    LottieAnimation = None


def _compute_union_bbox(frames_rgba, alpha_threshold=12):
    min_x, min_y = None, None
    max_x, max_y = None, None

    for frame in frames_rgba:
        arr = np.asarray(frame, dtype=np.uint8)
        alpha = arr[:, :, 3]
        ys, xs = np.where(alpha > alpha_threshold)
        if xs.size == 0 or ys.size == 0:
            continue
        fx0, fx1 = int(xs.min()), int(xs.max()) + 1
        fy0, fy1 = int(ys.min()), int(ys.max()) + 1

        min_x = fx0 if min_x is None else min(min_x, fx0)
        min_y = fy0 if min_y is None else min(min_y, fy0)
        max_x = fx1 if max_x is None else max(max_x, fx1)
        max_y = fy1 if max_y is None else max(max_y, fy1)

    if min_x is None:
        w, h = frames_rgba[0].size
        return (0, 0, w, h)

    return (min_x, min_y, max_x, max_y)


def _crop_and_fit_512(frames_rgba, target_size=512):
    bbox = _compute_union_bbox(frames_rgba)
    bw = max(1, bbox[2] - bbox[0])
    bh = max(1, bbox[3] - bbox[1])

    scale = target_size / float(max(bw, bh))
    new_w = max(1, int(round(bw * scale)))
    new_h = max(1, int(round(bh * scale)))

    offset_x = (target_size - new_w) // 2
    offset_y = (target_size - new_h) // 2

    out_frames = []
    for frame in frames_rgba:
        cropped = frame.crop(bbox)
        resized = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
        canvas.paste(resized, (offset_x, offset_y), resized)
        out_frames.append(canvas)

    return out_frames


def _encode_png_512(frame_rgba):
    fitted = _crop_and_fit_512([frame_rgba], target_size=512)[0]
    buf = io.BytesIO()
    fitted.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _encode_gif_512(frames_rgba, durations_ms):
    fitted_frames = _crop_and_fit_512(frames_rgba, target_size=512)
    pal_frames = []
    for fr in fitted_frames:
        arr = np.array(fr, dtype=np.uint8)
        alpha = arr[:, :, 3]
        rgb_img = Image.fromarray(arr[:, :, :3], mode="RGB")
        p_img = rgb_img.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        p_arr = np.array(p_img, dtype=np.uint8)
        p_arr[alpha < 128] = 255
        out_p = Image.fromarray(p_arr, mode="P")
        pal = p_img.getpalette()[:255 * 3]
        pal += [0, 0, 0] * (256 - len(pal) // 3)
        out_p.putpalette(pal)
        pal_frames.append(out_p)

    buf = io.BytesIO()
    pal_frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=pal_frames[1:],
        duration=durations_ms,
        loop=0,
        disposal=2,
        transparency=255,
        optimize=False,
    )
    return buf.getvalue()


def _render_tgs_frames(tgs_bytes):
    if LottieAnimation is None:
        raise RuntimeError("rlottie-python не установлен для рендера .tgs")

    raw_json = gzip.decompress(tgs_bytes).decode("utf-8")
    data = json.loads(raw_json)
    fps = float(data.get("fr", 60)) or 60.0

    with tempfile.NamedTemporaryFile(suffix=".json", mode="w", encoding="utf-8", delete=False) as tf:
        tf.write(raw_json)
        tmp_path = tf.name

    try:
        anim = LottieAnimation.from_file(tmp_path)
        total_frames = anim.lottie_animation_get_totalframe()
        step = 2 if total_frames > 90 else 1
        frames = []
        for idx in range(0, total_frames, step):
            im = anim.render_pillow_frame(frame_num=idx)
            frames.append(im.convert("RGBA"))
        frame_ms = max(20, int(round((1000.0 / fps) * step)))
        durations = [frame_ms] * len(frames)
        return frames, durations
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _read_video_frames(video_bytes, ext=".webm"):
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
        tf.write(video_bytes)
        tmp_path = tf.name

    try:
        meta = iio.immeta(tmp_path, plugin="pyav")
        fps = float(meta.get("fps", 30)) or 30.0
        raw_frames = iio.imread(tmp_path, plugin="pyav")
        total = len(raw_frames)
        step = 2 if total > 90 else 1
        frames = []
        for idx in range(0, total, step):
            fr = raw_frames[idx]
            pil_fr = Image.fromarray(fr).convert("RGBA")
            frames.append(pil_fr)
        frame_ms = max(20, int(round((1000.0 / fps) * step)))
        durations = [frame_ms] * len(frames)
        return frames, durations
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def crop_media_to_512(file_bytes, filename):
    ext = os.path.splitext(filename.lower())[1]

    if ext == ".tgs":
        frames, durations = _render_tgs_frames(file_bytes)
        out_bytes = _encode_gif_512(frames, durations)
        out_name = os.path.splitext(filename)[0] + ".gif"
        return out_name, out_bytes

    if ext in (".webm", ".mp4", ".mov"):
        frames, durations = _read_video_frames(file_bytes, ext=ext)
        out_bytes = _encode_gif_512(frames, durations)
        out_name = os.path.splitext(filename)[0] + ".gif"
        return out_name, out_bytes

    img = Image.open(io.BytesIO(file_bytes))
    n_frames = getattr(img, "n_frames", 1)

    if n_frames > 1:
        frames = []
        durations = []
        for i in range(n_frames):
            img.seek(i)
            frames.append(img.convert("RGBA"))
            durations.append(max(20, int(img.info.get("duration", 40))))
        out_bytes = _encode_gif_512(frames, durations)
        out_name = os.path.splitext(filename)[0] + ".gif"
        return out_name, out_bytes

    out_bytes = _encode_png_512(img.convert("RGBA"))
    out_name = os.path.splitext(filename)[0] + ".png"
    return out_name, out_bytes
