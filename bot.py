import os
import io
import gzip
import json
import asyncio
import logging
import tempfile
from typing import List, Tuple, Optional

import cv2
import numpy as np
from PIL import Image, ImageSequence
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
MAX_TGS_BYTES = 63500
CANVAS_SIZE = 512

USER_MODES = {}


def get_user_mode(user_id: int) -> str:
    return USER_MODES.get(user_id, "smooth")


def build_mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    smooth_label = "✅ Плавный (HD)" if current_mode == "smooth" else "Плавный (HD)"
    pixel_label = "✅ Пиксель-арт (Чёткие грани)" if current_mode == "pixel" else "Пиксель-арт (Чёткие грани)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=smooth_label, callback_data="mode:smooth"),
                InlineKeyboardButton(text=pixel_label, callback_data="mode:pixel"),
            ]
        ]
    )


def auto_remove_black_background(rgba: np.ndarray, threshold: int = 28) -> np.ndarray:
    h, w, _ = rgba.shape
    alpha = rgba[:, :, 3]
    if np.any(alpha < 250):
        return rgba

    rgb = rgba[:, :, :3].astype(np.int16)
    brightness = rgb.max(axis=2)

    border_pixels = np.concatenate([
        brightness[0, :],
        brightness[-1, :],
        brightness[:, 0],
        brightness[:, -1]
    ])
    if np.mean(border_pixels < threshold) < 0.65:
        return rgba

    dark_mask = (brightness < threshold).astype(np.uint8) * 255
    flood = dark_mask.copy()
    mask = np.zeros((h + 2, w + 2), np.uint8)

    for x in range(w):
        if flood[0, x] == 255:
            cv2.floodFill(flood, mask, (x, 0), 128)
        if flood[h - 1, x] == 255:
            cv2.floodFill(flood, mask, (x, h - 1), 128)
    for y in range(h):
        if flood[y, 0] == 255:
            cv2.floodFill(flood, mask, (0, y), 128)
        if flood[y, w - 1] == 255:
            cv2.floodFill(flood, mask, (w - 1, y), 128)

    bg_mask = (flood == 128).astype(np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    bg_dilated = cv2.dilate(bg_mask, kernel, iterations=1)
    edge_zone = (bg_dilated == 1) & (bg_mask == 0)

    out = rgba.copy()
    out[bg_mask == 1, 3] = 0

    edge_brightness = brightness[edge_zone]
    edge_alpha = np.clip((edge_brightness.astype(np.float32) / max(threshold, 1)) * 255.0, 0, 255).astype(np.uint8)
    out[edge_zone, 3] = edge_alpha
    return out


def load_frames_from_gif(data: bytes) -> Tuple[List[np.ndarray], List[int]]:
    im = Image.open(io.BytesIO(data))
    frames = []
    durations = []

    canvas = Image.new("RGBA", im.size, (0, 0, 0, 0))
    prev_canvas = canvas.copy()

    for frame in ImageSequence.Iterator(im):
        dur = frame.info.get("duration", 100)
        if dur <= 10:
            dur = 100
        disposal = getattr(frame, "disposal_method", 2)

        if disposal == 3:
            prev_canvas = canvas.copy()

        rgba_frame = frame.convert("RGBA")
        canvas.paste(rgba_frame, (0, 0), rgba_frame)
        arr = np.array(canvas, dtype=np.uint8)
        arr = auto_remove_black_background(arr)
        frames.append(arr)
        durations.append(int(dur))

        if disposal == 2:
            canvas = Image.new("RGBA", im.size, (0, 0, 0, 0))
        elif disposal == 3:
            canvas = prev_canvas.copy()

    return frames, durations


def load_frames_from_video(data: bytes) -> Tuple[List[np.ndarray], List[int]]:
    frames = []
    durations = []
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name

    try:
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0 or fps > 120:
            fps = 24.0
        frame_dur = max(16, int(round(1000.0 / fps)))

        while True:
            ret, bgr = cap.read()
            if not ret:
                break
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            alpha = np.full((rgb.shape[0], rgb.shape[1], 1), 255, dtype=np.uint8)
            rgba = np.concatenate([rgb, alpha], axis=2)
            rgba = auto_remove_black_background(rgba)
            frames.append(rgba)
            durations.append(frame_dur)
        cap.release()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return frames, durations


def load_frames_from_webp(data: bytes) -> Tuple[List[np.ndarray], List[int]]:
    im = Image.open(io.BytesIO(data))
    frames = []
    durations = []
    for frame in ImageSequence.Iterator(im):
        dur = frame.info.get("duration", 100)
        if dur <= 10:
            dur = 100
        arr = np.array(frame.convert("RGBA"), dtype=np.uint8)
        arr = auto_remove_black_background(arr)
        frames.append(arr)
        durations.append(int(dur))
    return frames, durations


def normalize_timeline(
    frames: List[np.ndarray],
    durations: List[int],
    max_unique_frames: int = 45
) -> Tuple[List[np.ndarray], List[Tuple[int, int]], int]:
    fps = 60
    if len(frames) > max_unique_frames:
        step = len(frames) / max_unique_frames
        new_frames = []
        new_durations = []
        idx = 0.0
        while int(idx) < len(frames):
            i_start = int(idx)
            i_end = min(len(frames), int(idx + step))
            if i_end <= i_start:
                i_end = i_start + 1
            new_frames.append(frames[i_start])
            new_durations.append(sum(durations[i_start:i_end]))
            idx += step
        frames = new_frames
        durations = new_durations

    intervals = []
    current_tick = 0
    for dur in durations:
        ticks = max(1, int(round((dur / 1000.0) * fps)))
        intervals.append((current_tick, current_tick + ticks))
        current_tick += ticks

    total_ticks = max(1, current_tick)
    if total_ticks > 180:
        scale = 180.0 / total_ticks
        scaled_intervals = []
        cur = 0
        for st, en in intervals:
            span = max(1, int(round((en - st) * scale)))
            scaled_intervals.append((cur, cur + span))
            cur += span
        intervals = scaled_intervals
        total_ticks = cur

    return frames, intervals, total_ticks


def fit_to_square(rgba: np.ndarray, size: int, is_pixel: bool) -> np.ndarray:
    h, w, _ = rgba.shape
    scale = min(size / float(w), size / float(h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))

    interp = cv2.INTER_NEAREST if is_pixel else cv2.INTER_LANCZOS4
    resized = cv2.resize(rgba, (new_w, new_h), interpolation=interp)

    canvas = np.zeros((size, size, 4), dtype=np.uint8)
    off_x = (size - new_w) // 2
    off_y = (size - new_h) // 2
    canvas[off_y:off_y + new_h, off_x:off_x + new_w] = resized
    return canvas


def detect_pixel_grid(rgba: np.ndarray) -> int:
    h, w, _ = rgba.shape
    alpha = rgba[:, :, 3]
    ys, xs = np.where(alpha > 64)
    if len(xs) == 0:
        return 48

    x0, x1 = xs.min(), xs.max() + 1
    y0, y1 = ys.min(), ys.max() + 1
    crop = rgba[y0:y1, x0:x1, :3].astype(np.float32)
    ch, cw, _ = crop.shape
    if cw < 16 or ch < 16:
        return 32

    diff_x = np.mean(np.abs(crop[:, 1:, :] - crop[:, :-1, :]), axis=(0, 2))
    diff_y = np.mean(np.abs(crop[1:, :, :] - crop[:-1, :, :]), axis=(1, 2))

    best_block = 1
    best_score = 0.0
    max_b = min(20, cw // 8, ch // 8)
    for b in range(2, max_b + 1):
        gx = diff_x[b - 1::b]
        gy = diff_y[b - 1::b]
        if len(gx) < 4 or len(gy) < 4:
            continue
        score = (np.mean(gx) + np.mean(gy)) / (np.mean(diff_x) + np.mean(diff_y) + 1e-5)
        if score > best_score:
            best_score = score
            best_block = b

    if best_score > 1.35 and best_block > 1:
        est_w = max(16, min(64, int(round(w / best_block))))
        return est_w
    return 48


def quantize_colors(rgba: np.ndarray, num_colors: int) -> Tuple[np.ndarray, np.ndarray]:
    mask = rgba[:, :, 3] >= 110
    fg_pixels = rgba[mask][:, :3].astype(np.float32)
    if len(fg_pixels) == 0:
        return np.zeros((rgba.shape[0], rgba.shape[1]), dtype=np.int32) - 1, np.zeros((0, 3), dtype=np.uint8)

    k = min(num_colors, len(fg_pixels))
    if k <= 1:
        mean_col = np.mean(fg_pixels, axis=0).astype(np.uint8)[None, :]
        labels_full = np.full((rgba.shape[0], rgba.shape[1]), -1, dtype=np.int32)
        labels_full[mask] = 0
        return labels_full, mean_col

    if len(fg_pixels) > 8000:
        step = len(fg_pixels) // 8000
        sample = fg_pixels[::step]
    else:
        sample = fg_pixels

    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 18, 1.0)
    _, _, centers = cv2.kmeans(sample, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
    centers_u8 = np.clip(centers, 0, 255).astype(np.uint8)

    dists = np.sum((fg_pixels[:, None, :] - centers[None, :, :]) ** 2, axis=2)
    nearest = np.argmin(dists, axis=1)

    labels_full = np.full((rgba.shape[0], rgba.shape[1]), -1, dtype=np.int32)
    labels_full[mask] = nearest
    return labels_full, centers_u8


def contour_to_lottie_shape(pts: np.ndarray, scale: float, smooth: bool) -> Optional[dict]:
    if len(pts) < 3:
        return None
    pts_scaled = pts.astype(np.float32) * scale
    n = len(pts_scaled)

    v = []
    i_tan = []
    o_tan = []

    if not smooth:
        for p in pts_scaled:
            v.append([round(float(p[0]), 2), round(float(p[1]), 2)])
            i_tan.append([0, 0])
            o_tan.append([0, 0])
    else:
        tension = 0.22
        for idx in range(n):
            p_prev = pts_scaled[(idx - 1) % n]
            p_curr = pts_scaled[idx]
            p_next = pts_scaled[(idx + 1) % n]
            tangent = (p_next - p_prev) * tension
            v.append([round(float(p_curr[0]), 2), round(float(p_curr[1]), 2)])
            i_tan.append([round(float(-tangent[0]), 2), round(float(-tangent[1]), 2)])
            o_tan.append([round(float(tangent[0]), 2), round(float(tangent[1]), 2)])

    return {
        "ty": "sh",
        "ks": {
            "a": 0,
            "k": {
                "i": i_tan,
                "o": o_tan,
                "v": v,
                "c": True
            }
        }
    }


def vectorize_frame_smooth(
    rgba: np.ndarray,
    trace_size: int,
    num_colors: int,
    epsilon_ratio: float,
    min_area: float
) -> List[dict]:
    work = fit_to_square(rgba, trace_size, is_pixel=False)
    labels, palette = quantize_colors(work, num_colors)
    if len(palette) == 0:
        return []

    scale = CANVAS_SIZE / float(trace_size)
    color_items = []

    for c_idx, rgb in enumerate(palette):
        mask = (labels == c_idx).astype(np.uint8) * 255
        if np.count_nonzero(mask) < min_area:
            continue

        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue

        shapes = []
        total_area = 0.0
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < min_area:
                continue
            total_area += area
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, epsilon_ratio * peri, True)
            pts = approx.reshape(-1, 2)
            sh = contour_to_lottie_shape(pts, scale, smooth=True)
            if sh:
                shapes.append(sh)

        if shapes:
            r, g, b = [round(int(ch) / 255.0, 4) for ch in rgb]
            shapes.append({
                "ty": "fl",
                "c": {"a": 0, "k": [r, g, b, 1]},
                "o": {"a": 0, "k": 100},
                "r": 1
            })
            shapes.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            })
            color_items.append((total_area, {"ty": "gr", "it": shapes}))

    color_items.sort(key=lambda x: x[0], reverse=True)
    return [item[1] for item in color_items]


def vectorize_frame_pixel(
    rgba: np.ndarray,
    grid_size: int,
    num_colors: int
) -> List[dict]:
    work = fit_to_square(rgba, grid_size, is_pixel=True)
    labels, palette = quantize_colors(work, num_colors)
    if len(palette) == 0:
        return []

    cell = CANVAS_SIZE / float(grid_size)
    groups = []

    for c_idx, rgb in enumerate(palette):
        mask = (labels == c_idx).astype(np.uint8)
        if np.count_nonzero(mask) == 0:
            continue

        shapes = []
        visited = np.zeros_like(mask, dtype=np.uint8)

        for y in range(grid_size):
            x = 0
            while x < grid_size:
                if mask[y, x] == 1 and visited[y, x] == 0:
                    w_run = 1
                    while x + w_run < grid_size and mask[y, x + w_run] == 1 and visited[y, x + w_run] == 0:
                        w_run += 1

                    h_run = 1
                    while y + h_run < grid_size:
                        row_slice = mask[y + h_run, x:x + w_run]
                        vis_slice = visited[y + h_run, x:x + w_run]
                        if np.all(row_slice == 1) and np.all(vis_slice == 0):
                            h_run += 1
                        else:
                            break

                    visited[y:y + h_run, x:x + w_run] = 1

                    x0 = round(x * cell, 2)
                    y0 = round(y * cell, 2)
                    x1 = round((x + w_run) * cell, 2)
                    y1 = round((y + h_run) * cell, 2)

                    pts = np.array([
                        [x0, y0],
                        [x1, y0],
                        [x1, y1],
                        [x0, y1]
                    ], dtype=np.float32)
                    sh = contour_to_lottie_shape(pts, scale=1.0, smooth=False)
                    if sh:
                        shapes.append(sh)
                    x += w_run
                else:
                    x += 1

        if shapes:
            r, g, b = [round(int(ch) / 255.0, 4) for ch in rgb]
            shapes.append({
                "ty": "fl",
                "c": {"a": 0, "k": [r, g, b, 1]},
                "o": {"a": 0, "k": 100},
                "r": 1
            })
            shapes.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            })
            groups.append({"ty": "gr", "it": shapes})

    return groups


def build_tgs_bytes(
    frames: List[np.ndarray],
    intervals: List[Tuple[int, int]],
    total_ticks: int,
    mode: str
) -> Tuple[bytes, str]:
    if mode == "pixel":
        base_grid = detect_pixel_grid(frames[0])
        presets = [
            (base_grid, 18),
            (max(24, int(base_grid * 0.85)), 14),
            (max(20, int(base_grid * 0.7)), 12),
            (24, 10),
            (18, 8),
        ]
    else:
        presets = [
            (320, 22, 0.0045, 5.0),
            (280, 18, 0.0065, 7.0),
            (240, 15, 0.009, 10.0),
            (200, 12, 0.013, 14.0),
            (160, 10, 0.018, 18.0),
        ]

    best_gz = b""
    best_info = ""

    for preset in presets:
        layers = []
        for idx, (frame, (st, en)) in enumerate(zip(frames, intervals)):
            if mode == "pixel":
                grid_sz, n_col = preset
                shapes = vectorize_frame_pixel(frame, grid_sz, n_col)
                desc = f"Пиксель-сетка {grid_sz}×{grid_sz}, {n_col} цв."
            else:
                tr_sz, n_col, eps, min_a = preset
                shapes = vectorize_frame_smooth(frame, tr_sz, n_col, eps, min_a)
                desc = f"Плавный вектор {tr_sz}px, {n_col} цв."

            if not shapes:
                continue

            layers.append({
                "ddd": 0,
                "ind": idx + 1,
                "ty": 4,
                "nm": f"f_{idx}",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [100, 100, 100]}
                },
                "ao": 0,
                "shapes": shapes,
                "ip": st,
                "op": en,
                "st": st,
                "bm": 0
            })

        lottie_doc = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": total_ticks,
            "w": CANVAS_SIZE,
            "h": CANVAS_SIZE,
            "nm": "tgs_sticker",
            "ddd": 0,
            "assets": [],
            "layers": layers
        }

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        best_gz = gz_bytes
        best_info = desc

        if len(gz_bytes) <= MAX_TGS_BYTES:
            return gz_bytes, best_info

    return best_gz, best_info


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    mode = get_user_mode(message.from_user.id)
    lines = [
        "Привет! Я конвертирую анимации в векторные стикеры .TGS (до 64 КБ).",
        "",
        "Доступны два режима обработки:",
        "• Плавный (HD) — сглаженные контуры для рисунков и эмодзи.",
        "• Пиксель-арт (Чёткие грани) — ровные квадратные пиксели без замыливания.",
        "",
        "Просто отправьте GIF из галереи или как файл (документ)."
    ]
    sep = chr(10)
    await message.answer(sep.join(lines), reply_markup=build_mode_keyboard(mode))


@dp.callback_query(F.data.startswith("mode:"))
async def cb_set_mode(callback: CallbackQuery):
    new_mode = callback.data.split(":", 1)[1]
    USER_MODES[callback.from_user.id] = new_mode
    mode_name = "Пиксель-арт (Чёткие грани)" if new_mode == "pixel" else "Плавный (HD)"
    await callback.answer(f"Выбран режим: {mode_name}")
    try:
        await callback.message.edit_reply_markup(reply_markup=build_mode_keyboard(new_mode))
    except Exception:
        pass


async def process_media_bytes(message: Message, file_bytes: bytes, kind: str):
    mode = get_user_mode(message.from_user.id)
    mode_title = "Пиксель-арт" if mode == "pixel" else "Плавный (HD)"
    status_msg = await message.answer(f"Конвертирую в .TGS ({mode_title})...")

    try:
        def _convert():
            if kind == "gif":
                frames, durations = load_frames_from_gif(file_bytes)
            elif kind == "webp":
                frames, durations = load_frames_from_webp(file_bytes)
            else:
                frames, durations = load_frames_from_video(file_bytes)

            if not frames:
                raise ValueError("Не удалось извлечь кадры из файла.")

            max_f = 36 if mode == "pixel" else 48
            frames, intervals, total_ticks = normalize_timeline(frames, durations, max_unique_frames=max_f)
            tgs_data, info = build_tgs_bytes(frames, intervals, total_ticks, mode)
            return tgs_data, info, len(frames), round(total_ticks / 60.0, 2)

        tgs_bytes, info, f_count, sec_len = await asyncio.to_thread(_convert)
        kb_size = round(len(tgs_bytes) / 1024.0, 1)

        if len(tgs_bytes) > 65536:
            await status_msg.edit_text(
                f"Файл получился слишком тяжёлым ({kb_size} КБ при лимите 64 КБ). Попробуйте более короткий GIF."
            )
            return

        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_sticker(doc)
        await status_msg.edit_text(
            f"Готово! {info} | {f_count} кадр. ({sec_len} сек) | {kb_size} КБ",
            reply_markup=build_mode_keyboard(mode)
        )
    except Exception as exc:
        logger.exception("Conversion failed")
        await status_msg.edit_text(f"Ошибка при обработке: {exc}")


@dp.message(F.animation)
async def handle_animation(message: Message, bot: Bot):
    file = await bot.get_file(message.animation.file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    await process_media_bytes(message, buf.getvalue(), kind="mp4")


@dp.message(F.video)
async def handle_video(message: Message, bot: Bot):
    file = await bot.get_file(message.video.file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    await process_media_bytes(message, buf.getvalue(), kind="mp4")


@dp.message(F.document)
async def handle_document(message: Message, bot: Bot):
    doc = message.document
    fname = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()

    if fname.endswith(".gif") or "gif" in mime:
        kind = "gif"
    elif fname.endswith(".webp") or "webp" in mime:
        kind = "webp"
    elif fname.endswith((".mp4", ".webm", ".mov")) or "video" in mime:
        kind = "mp4"
    else:
        await message.answer("Поддерживаются форматы GIF, WebP и MP4.")
        return

    file = await bot.get_file(doc.file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    await process_media_bytes(message, buf.getvalue(), kind=kind)


async def health_handler(request):
    return web.Response(text="TGS Bot is running")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"HTTP server listening on port {port}")


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Не задан BOT_TOKEN!")

    await start_web_server()
    bot = Bot(token=BOT_TOKEN)

    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await asyncio.sleep(2)
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
            break
        except Exception as e:
            logger.warning(f"Polling retry due to: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
