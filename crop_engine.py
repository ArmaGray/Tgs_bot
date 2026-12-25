import os
import io
import gc
import gzip
import json
import math
import shutil
import tempfile
import subprocess
import numpy as np
from PIL import Image

try:
    import imageio_ffmpeg
    FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG_BIN = shutil.which("ffmpeg")

try:
    from rlottie_python import LottieAnimation
except Exception:
    LottieAnimation = None

MAX_BYTES_64K = 63000
MAX_DURATION_SEC = 2.95


def _get_ffmpeg():
    if not FFMPEG_BIN:
        raise RuntimeError("FFmpeg не найден (установите imageio-ffmpeg)")
    return FFMPEG_BIN


def _run_ffmpeg(cmd, timeout=20):
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="ignore")[-300:]
        raise RuntimeError(f"FFmpeg error: {err}")
    return proc


def _strip_solid_bg_if_opaque(img_rgba):
    arr = np.array(img_rgba, dtype=np.uint8)
    alpha = arr[:, :, 3]
    if np.any(alpha < 250):
        return img_rgba

    h, w = arr.shape[:2]
    if h < 4 or w < 4:
        return img_rgba

    corners = np.array([
        arr[0, 0, :3],
        arr[0, w - 1, :3],
        arr[h - 1, 0, :3],
        arr[h - 1, w - 1, :3],
    ], dtype=np.int16)

    if np.max(np.ptp(corners, axis=0)) > 18:
        return img_rgba

    bg_color = np.median(corners, axis=0)
    rgb = arr[:, :, :3].astype(np.int16)
    dist = np.sqrt(np.sum((rgb - bg_color) ** 2, axis=2))

    visited = np.zeros((h, w), dtype=bool)
    mask_bg = np.zeros((h, w), dtype=bool)
    tol = 22.0
    stack = [(0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)]

    while stack:
        y, x = stack.pop()
        if y < 0 or y >= h or x < 0 or x >= w or visited[y, x]:
            continue
        visited[y, x] = True
        if dist[y, x] <= tol:
            mask_bg[y, x] = True
            stack.append((y - 1, x))
            stack.append((y + 1, x))
            stack.append((y, x - 1))
            stack.append((y, x + 1))

    bg_ratio = float(np.mean(mask_bg))
    if 0.02 <= bg_ratio <= 0.96:
        arr[mask_bg, 3] = 0
        near = (dist <= tol + 12.0) & (~mask_bg)
        arr[near, 3] = np.clip((dist[near] - tol) / 12.0 * 255.0, 0, 255).astype(np.uint8)
        return Image.fromarray(arr, "RGBA")

    return img_rgba


def _fit_single_image_to_512(img_rgba):
    arr = np.array(img_rgba, dtype=np.uint8)
    ys, xs = np.where(arr[:, :, 3] > 10)
    if len(xs) > 0:
        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    else:
        w, h = img_rgba.size
        x0, y0, x1, y1 = 0, 0, w, h

    cropped = img_rgba.crop((x0, y0, x1, y1))
    cw, ch = max(1, x1 - x0), max(1, y1 - y0)
    if cw >= ch:
        nw = 512
        nh = max(1, min(512, int(round(ch * (512.0 / cw)))))
    else:
        nh = 512
        nw = max(1, min(512, int(round(cw * (512.0 / ch)))))

    resized = cropped.resize((nw, nh), Image.Resampling.BILINEAR)
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    canvas.paste(resized, ((512 - nw) // 2, (512 - nh) // 2), resized)
    return canvas


def _compress_png_under_64k(canvas_rgba):
    buf = io.BytesIO()
    canvas_rgba.save(buf, format="PNG", optimize=False, compress_level=6)
    data = buf.getvalue()
    if len(data) <= MAX_BYTES_64K:
        return data

    out = data
    for colors in (256, 128, 64, 32, 16, 8):
        q = canvas_rgba.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
        b = io.BytesIO()
        q.save(b, format="PNG", optimize=False, compress_level=6)
        out = b.getvalue()
        if len(out) <= MAX_BYTES_64K:
            return out

    return out


def _scale_lottie_keyframes_and_layers(obj, time_scale, target_fr):
    if isinstance(obj, dict):
        if "fr" in obj and isinstance(obj["fr"], (int, float)):
            obj["fr"] = target_fr
        for k in ("ip", "op", "st"):
            if k in obj and isinstance(obj[k], (int, float)):
                obj[k] = round(obj[k] * time_scale, 3)
        if "t" in obj and isinstance(obj["t"], (int, float)) and ("s" in obj or "e" in obj or "i" in obj or "o" in obj or "h" in obj):
            obj["t"] = round(obj["t"] * time_scale, 3)
        for v in obj.values():
            _scale_lottie_keyframes_and_layers(v, time_scale, target_fr)
    elif isinstance(obj, list):
        for item in obj:
            _scale_lottie_keyframes_and_layers(item, time_scale, target_fr)


def _round_lottie_floats(obj, decimals=2):
    if isinstance(obj, float):
        val = round(obj, decimals)
        return int(val) if decimals == 0 or val.is_integer() else val
    if isinstance(obj, dict):
        return {k: _round_lottie_floats(v, decimals) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_lottie_floats(v, decimals) for v in obj]
    return obj


def _sanitize_lottie_for_telegram(lottie_dict):
    for bad_root in ("markers", "fonts", "chars", "meta", "metadata", "props", "mb"):
        lottie_dict.pop(bad_root, None)

    def _clean_node(node):
        if isinstance(node, dict):
            node.pop("x", None)
            node.pop("ef", None)
            for k in list(node.keys()):
                _clean_node(node[k])
        elif isinstance(node, list):
            for item in node:
                _clean_node(item)

    _clean_node(lottie_dict)

    allowed_layer_types = {0, 1, 2, 3, 4}

    def _filter_layers(layers_list):
        if not isinstance(layers_list, list):
            return []
        valid = []
        for ly in layers_list:
            if not isinstance(ly, dict):
                continue
            if ly.get("ty") not in allowed_layer_types:
                continue
            ly.pop("ef", None)
            ly.pop("sy", None)
            ly.pop("mb", None)
            if "ddd" not in ly:
                ly["ddd"] = 0
            valid.append(ly)
        return valid

    lottie_dict["layers"] = _filter_layers(lottie_dict.get("layers"))
    assets = lottie_dict.get("assets")
    if isinstance(assets, list):
        clean_assets = []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            if "layers" in asset:
                asset["layers"] = _filter_layers(asset["layers"])
            clean_assets.append(asset)
        lottie_dict["assets"] = clean_assets


def _compute_lottie_union_bbox(lottie_dict, alpha_threshold=8):
    w = int(lottie_dict.get("w") or 512)
    h = int(lottie_dict.get("h") or 512)
    if LottieAnimation is None:
        return (0, 0, w, h)

    ip = float(lottie_dict.get("ip") or 0.0)
    op = float(lottie_dict.get("op") or 60.0)
    total_frames = max(1, int(round(op - ip)))

    # Для крупных сцен (2000-3000 px) повышаем разрешение сканирования,
    # чтобы тонкие линии и края объекта не терялись при даунскейле.
    max_dim = max(1, max(w, h))
    probe_size = 384 if max_dim >= 1200 else 256
    scale_probe = probe_size / float(max_dim)
    pw = max(64, int(round(w * scale_probe)))
    ph = max(64, int(round(h * scale_probe)))

    if total_frames <= 75:
        indices = list(range(total_frames))
    else:
        indices = sorted(set(np.linspace(0, total_frames - 1, 75).astype(int).tolist()))

    raw_bytes = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = tmp.name

    min_x, min_y = 10**9, 10**9
    max_x, max_y = -1, -1
    try:
        anim = LottieAnimation.from_file(tmp_path)
        for idx in indices:
            buf = anim.lottie_animation_render(idx, width=pw, height=ph)
            arr = np.frombuffer(buf, dtype=np.uint8).reshape((ph, pw, 4))
            ys, xs = np.where(arr[:, :, 3] > alpha_threshold)
            if len(xs) > 0:
                min_x = min(min_x, int(xs.min()))
                max_x = max(max_x, int(xs.max()))
                min_y = min(min_y, int(ys.min()))
                max_y = max(max_y, int(ys.max()))
        del anim
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        gc.collect()

    if max_x < min_x or max_y < min_y:
        return (0, 0, w, h)

    inv_x = w / float(pw)
    inv_y = h / float(ph)
    # Увеличиваем защитный отступ с учётом шага одного пикселя probe-буфера
    pad_x = max(6, int(math.ceil(inv_x * 2.5)))
    pad_y = max(6, int(math.ceil(inv_y * 2.5)))
    x0 = max(0, int(math.floor(min_x * inv_x)) - pad_x)
    y0 = max(0, int(math.floor(min_y * inv_y)) - pad_y)
    x1 = min(w, int(math.ceil((max_x + 1) * inv_x)) + pad_x)
    y1 = min(h, int(math.ceil((max_y + 1) * inv_y)) + pad_y)
    if x1 <= x0 or y1 <= y0:
        return (0, 0, w, h)
    return (x0, y0, x1, y1)


def _transform_lottie_to_512(lottie_dict):
    orig_fr = float(lottie_dict.get("fr") or 60.0)
    ip = float(lottie_dict.get("ip") or 0.0)
    op = float(lottie_dict.get("op") or 60.0)

    target_fr = 30 if orig_fr <= 35 else 60
    dur_sec = max(0.05, (op - ip) / max(1.0, orig_fr))
    speed_factor = (dur_sec / MAX_DURATION_SEC) if dur_sec > MAX_DURATION_SEC else 1.0
    time_scale = (target_fr / max(1.0, orig_fr)) / speed_factor

    if abs(time_scale - 1.0) > 1e-4 or orig_fr != target_fr:
        _scale_lottie_keyframes_and_layers(lottie_dict, time_scale, target_fr)

    raw_ip = float(lottie_dict.get("ip") or 0.0)
    raw_op = float(lottie_dict.get("op") or float(target_fr))
    span = max(1, int(round(raw_op - raw_ip)))
    max_allowed_frames = (target_fr * 3) - 1
    span = min(span, max_allowed_frames)

    if abs(raw_ip) > 1e-3:
        def _shift_time(node, delta):
            if isinstance(node, dict):
                for k in ("ip", "op", "st"):
                    if k in node and isinstance(node[k], (int, float)):
                        node[k] = round(node[k] - delta, 3)
                if "t" in node and isinstance(node["t"], (int, float)) and ("s" in node or "e" in node or "i" in node or "o" in node or "h" in node):
                    node["t"] = round(node["t"] - delta, 3)
                for v in node.values():
                    _shift_time(v, delta)
            elif isinstance(node, list):
                for it in node:
                    _shift_time(it, delta)

        _shift_time(lottie_dict, raw_ip)

    new_ip = 0
    new_op = max(1, span)
    lottie_dict["ip"] = new_ip
    lottie_dict["op"] = new_op
    lottie_dict["fr"] = target_fr
    lottie_dict["tgs"] = 1
    lottie_dict["ddd"] = 0
    if "v" not in lottie_dict or not isinstance(lottie_dict["v"], str):
        lottie_dict["v"] = "5.5.2"

    _sanitize_lottie_for_telegram(lottie_dict)

    # Сначала нормализуем 3D-слои, чтобы рендер границ и итоговый рендер совпадали 1-в-1
    layers = lottie_dict.get("layers", [])
    for ly in layers:
        if isinstance(ly, dict) and ly.get("ddd") == 1:
            ly["ddd"] = 0
            ks = ly.get("ks")
            if isinstance(ks, dict):
                ks.pop("rx", None)
                ks.pop("ry", None)
                ks.pop("rz", None)
                ks.pop("or", None)

    x0, y0, x1, y1 = _compute_lottie_union_bbox(lottie_dict)
    cw = max(1.0, float(x1 - x0))
    ch = max(1.0, float(y1 - y0))
    scale_factor = 512.0 / max(cw, ch)

    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0

    # В After Effects / Lottie у Null-слоя (ty=3) и некоторых версий rlottie
    # якорная точка "a" у Null может игнорироваться, если у него нулевой размер!
    # Поэтому у CropRoot512 ставим a = [0, 0, 0], а смещение задаём напрямую через p:
    # point' = (point - center) * scale + 256  =>  p = [256 - cx * scale, 256 - cy * scale, 0]
    tx = 256.0 - cx * scale_factor
    ty = 256.0 - cy * scale_factor

    used_inds = {ly.get("ind") for ly in layers if isinstance(ly, dict) and "ind" in ly}
    root_ind = 9999
    while root_ind in used_inds:
        root_ind += 1

    # Проверяем цепочки родителей на циклы и на наличие валидного предка
    parent_map = {}
    for ly in layers:
        if isinstance(ly, dict) and "ind" in ly:
            parent_map[ly["ind"]] = ly.get("parent")

    def _has_valid_root_ancestor(ind):
        visited = set()
        cur = parent_map.get(ind)
        while cur is not None:
            if cur in visited or cur == ind:
                return False
            if cur not in parent_map:
                return False
            visited.add(cur)
            cur = parent_map.get(cur)
        return True

    for ly in layers:
        if not isinstance(ly, dict):
            continue
        p_val = ly.get("parent")
        if p_val is None or p_val not in parent_map or not _has_valid_root_ancestor(ly.get("ind")):
            ly["parent"] = root_ind

    root_null = {
        "ddd": 0,
        "ind": root_ind,
        "ty": 3,
        "nm": "CropRoot512",
        "sr": 1,
        "ks": {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [round(tx, 3), round(ty, 3), 0]},
            "a": {"a": 0, "k": [0, 0, 0]},
            "s": {"a": 0, "k": [round(scale_factor * 100.0, 3), round(scale_factor * 100.0, 3), 100]},
        },
        "ao": 0,
        "ip": new_ip,
        "op": new_op,
        "st": new_ip,
        "bm": 0,
    }
    layers.append(root_null)
    lottie_dict["layers"] = layers
    lottie_dict["w"] = 512
    lottie_dict["h"] = 512

    gz = b""
    for dec in (2, 1, 0):
        cleaned = _round_lottie_floats(lottie_dict, dec)
        cleaned["v"] = str(lottie_dict.get("v", "5.5.2"))
        cleaned["fr"] = int(target_fr)
        cleaned["w"] = 512
        cleaned["h"] = 512
        cleaned["ip"] = int(new_ip)
        cleaned["op"] = int(new_op)
        cleaned["tgs"] = 1
        raw = json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6)
        if len(gz) <= MAX_BYTES_64K:
            return gz

    return gz


def _encode_frames_to_webm_under_64k(frames_rgba, fps=30):
    ffmpeg = _get_ffmpeg()
    with tempfile.TemporaryDirectory() as tmpdir:
        raw_pipe = bytearray()
        for img in frames_rgba:
            raw_pipe.extend(img.tobytes())

        out_path = os.path.join(tmpdir, "out.webm")
        attempts = [
            (46, "85k"),
            (56, "48k"),
            (63, "26k"),
        ]
        last_bytes = None
        for crf, bitrate in attempts:
            cmd = [
                ffmpeg,
                "-y",
                "-threads", "1",
                "-f", "rawvideo",
                "-pix_fmt", "rgba",
                "-s", "512x512",
                "-r", str(fps),
                "-i", "pipe:0",
                "-c:v", "libvpx-vp9",
                "-pix_fmt", "yuva420p",
                "-r", str(fps),
                "-crf", str(crf),
                "-b:v", bitrate,
                "-deadline", "realtime",
                "-cpu-used", "8",
                "-auto-alt-ref", "0",
                "-an",
                out_path,
            ]
            proc = subprocess.run(
                cmd,
                input=bytes(raw_pipe),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="ignore")[-300:]
                raise RuntimeError(f"FFmpeg encode error: {err}")
            with open(out_path, "rb") as f:
                last_bytes = f.read()
            if len(last_bytes) <= MAX_BYTES_64K:
                return last_bytes

        return last_bytes


def _process_video_to_webm(file_bytes, ext=".webm"):
    ffmpeg = _get_ffmpeg()
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, f"in{ext}")
        with open(in_path, "wb") as f:
            f.write(file_bytes)

        probe_cmd = [
            ffmpeg,
            "-y",
            "-threads", "1",
        ]
        if ext == ".webm":
            probe_cmd.extend(["-c:v", "libvpx-vp9"])
        probe_cmd.extend([
            "-i", in_path,
            "-vf", "fps=30,scale=512:512:force_original_aspect_ratio=decrease,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000",
            "-f", "rawvideo",
            "-pix_fmt", "rgba",
            "pipe:1",
        ])
        proc = _run_ffmpeg(probe_cmd, timeout=20)
        raw_data = proc.stdout
        frame_byte_size = 512 * 512 * 4
        n_frames = len(raw_data) // frame_byte_size
        if n_frames == 0:
            raise RuntimeError("Не удалось извлечь кадры из видео")

        all_frames = []
        for i in range(n_frames):
            chunk = raw_data[i * frame_byte_size : (i + 1) * frame_byte_size]
            all_frames.append(Image.frombuffer("RGBA", (512, 512), chunk, "raw", "RGBA", 0, 1).copy())
        del raw_data

        if len(all_frames) > 88:
            indices = np.linspace(0, len(all_frames) - 1, 88).astype(int)
            all_frames = [all_frames[i] for i in indices]

        min_x, min_y = 512, 512
        max_x, max_y = -1, -1
        for img in all_frames:
            arr = np.asarray(img, dtype=np.uint8)
            ys, xs = np.where(arr[:, :, 3] > 10)
            if len(xs) > 0:
                min_x = min(min_x, int(xs.min()))
                max_x = max(max_x, int(xs.max()))
                min_y = min(min_y, int(ys.min()))
                max_y = max(max_y, int(ys.max()))

        if max_x < min_x or max_y < min_y:
            x0, y0, x1, y1 = 0, 0, 512, 512
        else:
            x0, y0, x1, y1 = min_x, min_y, max_x + 1, max_y + 1

        cw, ch = max(1, x1 - x0), max(1, y1 - y0)
        if cw >= ch:
            nw = 512
            nh = max(1, min(512, int(round(ch * (512.0 / cw)))))
        else:
            nh = 512
            nw = max(1, min(512, int(round(cw * (512.0 / ch)))))
        ox, oy = (512 - nw) // 2, (512 - nh) // 2

        fitted_frames = []
        for img in all_frames:
            cropped = img.crop((x0, y0, x1, y1)).resize((nw, nh), Image.Resampling.BILINEAR)
            canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
            canvas.paste(cropped, (ox, oy), cropped)
            fitted_frames.append(canvas)

        del all_frames
        webm_bytes = _encode_frames_to_webm_under_64k(fitted_frames, fps=30)
        del fitted_frames
        gc.collect()
        return webm_bytes


def _process_gif_or_webp_anim(file_bytes):
    im = Image.open(io.BytesIO(file_bytes))
    n_frames = getattr(im, "n_frames", 1)
    if n_frames <= 1:
        rgba = _strip_solid_bg_if_opaque(im.convert("RGBA"))
        canvas = _fit_single_image_to_512(rgba)
        return ".png", _compress_png_under_64k(canvas)

    durations = []
    for i in range(n_frames):
        im.seek(i)
        durations.append(max(20, int(im.info.get("duration", 40))))

    total_sec = sum(durations) / 1000.0
    out_sec = min(MAX_DURATION_SEC, max(0.1, total_sec))
    max_out_frames = max(2, min(88, int(round(out_sec * 30))))

    if n_frames > max_out_frames:
        indices = np.linspace(0, n_frames - 1, max_out_frames).astype(int)
    else:
        indices = list(range(n_frames))

    raw_frames = []
    min_x, min_y = 10**9, 10**9
    max_x, max_y = -1, -1

    for idx in indices:
        im.seek(int(idx))
        rgba = im.convert("RGBA").copy()
        arr = np.asarray(rgba, dtype=np.uint8)
        ys, xs = np.where(arr[:, :, 3] > 10)
        if len(xs) > 0:
            min_x = min(min_x, int(xs.min()))
            max_x = max(max_x, int(xs.max()))
            min_y = min(min_y, int(ys.min()))
            max_y = max(max_y, int(ys.max()))
        raw_frames.append(rgba)

    w, h = raw_frames[0].size
    if max_x < min_x or max_y < min_y:
        x0, y0, x1, y1 = 0, 0, w, h
    else:
        x0, y0, x1, y1 = min_x, min_y, max_x + 1, max_y + 1

    cw, ch = max(1, x1 - x0), max(1, y1 - y0)
    if cw >= ch:
        nw = 512
        nh = max(1, min(512, int(round(ch * (512.0 / cw)))))
    else:
        nh = 512
        nw = max(1, min(512, int(round(cw * (512.0 / ch)))))
    ox, oy = (512 - nw) // 2, (512 - nh) // 2

    fitted = []
    for rgba in raw_frames:
        cropped = rgba.crop((x0, y0, x1, y1)).resize((nw, nh), Image.Resampling.BILINEAR)
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        canvas.paste(cropped, (ox, oy), cropped)
        fitted.append(canvas)

    del raw_frames
    gc.collect()

    webm_bytes = _encode_frames_to_webm_under_64k(fitted, fps=30)
    del fitted
    gc.collect()
    return ".webm", webm_bytes


def crop_media_to_512(file_bytes, orig_name="item.png"):
    ext = os.path.splitext(orig_name)[1].lower()
    stem = os.path.splitext(os.path.basename(orig_name))[0] or "sticker"

    try:
        if ext == ".tgs" or file_bytes[:2] == b"\x1f\x8b":
            raw_json = gzip.decompress(file_bytes).decode("utf-8")
            lottie_dict = json.loads(raw_json)
            tgs_bytes = _transform_lottie_to_512(lottie_dict)
            return f"{stem}.tgs", tgs_bytes, "animated"

        if ext == ".json" or file_bytes.lstrip()[:1] == b"{":
            lottie_dict = json.loads(file_bytes.decode("utf-8"))
            if not isinstance(lottie_dict, dict) or "layers" not in lottie_dict:
                raise ValueError("JSON не является Lottie-анимацией")
            tgs_bytes = _transform_lottie_to_512(lottie_dict)
            return f"{stem}.tgs", tgs_bytes, "animated"

        if ext in (".webm", ".mp4", ".mov"):
            webm_bytes = _process_video_to_webm(file_bytes, ext=ext or ".webm")
            return f"{stem}.webm", webm_bytes, "video"

        if ext in (".gif", ".webp"):
            out_ext, out_bytes = _process_gif_or_webp_anim(file_bytes)
            fmt = "video" if out_ext == ".webm" else "static"
            return f"{stem}{out_ext}", out_bytes, fmt

        im = Image.open(io.BytesIO(file_bytes))
        rgba = _strip_solid_bg_if_opaque(im.convert("RGBA"))
        canvas = _fit_single_image_to_512(rgba)
        png_bytes = _compress_png_under_64k(canvas)
        return f"{stem}.png", png_bytes, "static"
    finally:
        gc.collect()
