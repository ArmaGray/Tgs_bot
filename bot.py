import os
import io
import json
import gzip
import math
import time
import asyncio
import logging
from typing import List, Tuple, Dict, Any

import numpy as np
import cv2
from PIL import Image, ImageSequence, ImageEnhance
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    BufferedInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.exceptions import TelegramConflictError

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
PORT = int(os.getenv("PORT", "10000"))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

USER_CACHE: Dict[int, Dict[str, Any]] = {}


def make_keyboard(mode: str, contrast: str, grid_size: int) -> InlineKeyboardMarkup:
    p_mark = "✅ " if mode == "pixel" else ""
    s_mark = "✅ " if mode == "smooth" else ""
    c_norm = "✅ " if contrast == "normal" else ""
    c_high = "✅ " if contrast == "high" else ""

    rows = [
        [
            InlineKeyboardButton(text=f"{p_mark}Пиксель-арт", callback_data="cfg:mode:pixel"),
            InlineKeyboardButton(text=f"{s_mark}Плавный", callback_data="cfg:mode:smooth"),
        ],
        [
            InlineKeyboardButton(text=f"{c_norm}Обычный контр.", callback_data="cfg:contrast:normal"),
            InlineKeyboardButton(text=f"{c_high}Высокий контр.", callback_data="cfg:contrast:high"),
        ],
    ]

    if mode == "pixel":
        sizes = [16, 24, 28, 36]
        size_row = []
        for sz in sizes:
            mark = "✅ " if grid_size == sz else ""
            size_row.append(
                InlineKeyboardButton(text=f"{mark}{sz}x{sz}", callback_data=f"cfg:grid:{sz}")
            )
        rows.append(size_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def remove_outer_black_background(rgba: np.ndarray) -> np.ndarray:
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]

    if np.any(alpha < 200):
        out = rgba.copy()
        out[alpha < 128, 3] = 0
        return out

    rgb = rgba[:, :, :3].astype(np.int32)
    brightness = rgb.max(axis=2)

    border_vals = np.concatenate([
        brightness[0, :],
        brightness[-1, :],
        brightness[:, 0],
        brightness[:, -1]
    ])
    if np.median(border_vals) > 85:
        return rgba

    # Повышенный порог захвата тёмного фона (убирает сжатые MP4-артефакты вокруг кота)
    dark_mask = (brightness <= 68).astype(np.uint8)
    num_labels, labels = cv2.connectedComponents(dark_mask, connectivity=4)

    border_labels = set()
    border_labels.update(labels[0, :].tolist())
    border_labels.update(labels[-1, :].tolist())
    border_labels.update(labels[:, 0].tolist())
    border_labels.update(labels[:, -1].tolist())
    border_labels.discard(0)

    bg_mask = np.isin(labels, list(border_labels))

    # Мягко подчищаем тёмную полупрозрачную кайму толщиной 1-2 пикселя на границе с фоном
    kernel = np.ones((3, 3), np.uint8)
    dilated_bg = cv2.dilate(bg_mask.astype(np.uint8), kernel, iterations=1).astype(bool)
    halo_mask = dilated_bg & (~bg_mask) & (brightness <= 105)

    out = rgba.copy()
    out[bg_mask | halo_mask, 3] = 0
    return out


def enhance_contrast_and_blacks(rgba: np.ndarray, contrast_mode: str) -> np.ndarray:
    pil_img = Image.fromarray(rgba, mode="RGBA")
    r, g, b, a = pil_img.split()
    rgb_img = Image.merge("RGB", (r, g, b))

    if contrast_mode == "high":
        rgb_img = ImageEnhance.Contrast(rgb_img).enhance(1.55)
        rgb_img = ImageEnhance.Color(rgb_img).enhance(1.30)
    else:
        rgb_img = ImageEnhance.Contrast(rgb_img).enhance(1.15)
        rgb_img = ImageEnhance.Color(rgb_img).enhance(1.10)

    arr = np.array(rgb_img, dtype=np.float32)
    a_arr = np.array(a, dtype=np.uint8)

    # Переводим тёмно-серые пиксели в насыщенный чёрный, а светлые подтягиваем к чистому белому
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]

    dark_thresh = 135.0 if contrast_mode == "high" else 110.0
    mid_thresh = 175.0 if contrast_mode == "high" else 150.0

    # Всё, что темнее dark_thresh (глаза, рот, контуры), становится чисто чёрным
    arr[lum < dark_thresh] = [0.0, 0.0, 0.0]

    # Переходные серые тона слегка затемняем, чтобы не было грязного ореола
    mid_mask = (lum >= dark_thresh) & (lum < mid_thresh)
    arr[mid_mask] *= 0.45

    if contrast_mode == "high":
        arr[lum > 215.0] = np.clip(arr[lum > 215.0] * 1.15, 0, 255)

    out = np.dstack([np.clip(arr, 0, 255).astype(np.uint8), a_arr])
    return out


def extract_frames_from_bytes(file_bytes: bytes, is_video: bool) -> Tuple[List[np.ndarray], List[int]]:
    frames: List[np.ndarray] = []
    durations: List[int] = []

    if is_video:
        tmp_path = f"/tmp/in_{int(time.time() * 1000)}.mp4"
        with open(tmp_path, "wb") as f:
            f.write(file_bytes)
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0 or fps > 120:
            fps = 15.0
        frame_ms = max(40, int(round(1000.0 / fps)))

        raw_frames = []
        while True:
            ret, bgr = cap.read()
            if not ret:
                break
            rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
            raw_frames.append(rgba)
        cap.release()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

        if len(raw_frames) > 36:
            step = math.ceil(len(raw_frames) / 36)
            raw_frames = raw_frames[::step]
            frame_ms *= step

        for fr in raw_frames:
            frames.append(fr)
            durations.append(frame_ms)
    else:
        im = Image.open(io.BytesIO(file_bytes))
        raw_seq = []
        raw_dur = []
        for frame in ImageSequence.Iterator(im):
            dur = frame.info.get("duration", 100)
            if dur < 30:
                dur = 100
            rgba = np.array(frame.convert("RGBA"), dtype=np.uint8)
            raw_seq.append(rgba)
            raw_dur.append(dur)

        if len(raw_seq) > 36:
            step = math.ceil(len(raw_seq) / 36)
            new_seq = []
            new_dur = []
            for i in range(0, len(raw_seq), step):
                new_seq.append(raw_seq[i])
                new_dur.append(sum(raw_dur[i:i + step]))
            raw_seq, raw_dur = new_seq, new_dur

        frames = raw_seq
        durations = raw_dur

    return frames, durations


def fit_square_canvas(rgba: np.ndarray, size: int, is_pixel: bool) -> np.ndarray:
    h, w = rgba.shape[:2]
    scale = size / max(h, w)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))

    pil_img = Image.fromarray(rgba, mode="RGBA")
    resample = Image.Resampling.NEAREST if is_pixel else Image.Resampling.LANCZOS
    resized = pil_img.resize((nw, nh), resample=resample)

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ox = (size - nw) // 2
    oy = (size - nh) // 2
    canvas.paste(resized, (ox, oy))
    return np.array(canvas, dtype=np.uint8)


def quantize_rgba(rgba: np.ndarray, max_colors: int) -> np.ndarray:
    alpha = rgba[:, :, 3]
    mask = alpha >= 128
    if not np.any(mask):
        return np.zeros_like(rgba)

    pil_rgb = Image.fromarray(rgba[:, :, :3], mode="RGB")
    quantized = pil_rgb.quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT).convert("RGB")
    q_arr = np.array(quantized, dtype=np.uint8)

    out = np.zeros_like(rgba)
    out[mask, :3] = q_arr[mask]
    out[mask, 3] = 255
    return out


def merge_rectangles_by_color(grid_rgba: np.ndarray) -> Dict[Tuple[int, int, int], List[Tuple[int, int, int, int]]]:
    h, w = grid_rgba.shape[:2]
    visited = np.zeros((h, w), dtype=bool)
    alpha = grid_rgba[:, :, 3]
    visited[alpha < 128] = True

    color_rects: Dict[Tuple[int, int, int], List[Tuple[int, int, int, int]]] = {}

    for y in range(h):
        for x in range(w):
            if visited[y, x]:
                continue
            r, g, b = int(grid_rgba[y, x, 0]), int(grid_rgba[y, x, 1]), int(grid_rgba[y, x, 2])
            color = (r, g, b)

            rw = 1
            while x + rw < w and not visited[y, x + rw]:
                nr, ng, nb = int(grid_rgba[y, x + rw, 0]), int(grid_rgba[y, x + rw, 1]), int(grid_rgba[y, x + rw, 2])
                if (nr, ng, nb) == color:
                    rw += 1
                else:
                    break

            rh = 1
            while y + rh < h:
                ok = True
                for dx in range(rw):
                    if visited[y + rh, x + dx]:
                        ok = False
                        break
                    nr, ng, nb = int(grid_rgba[y + rh, x + dx, 0]), int(grid_rgba[y + rh, x + dx, 1]), int(grid_rgba[y + rh, x + dx, 2])
                    if (nr, ng, nb) != color:
                        ok = False
                        break
                if ok:
                    rh += 1
                else:
                    break

            visited[y:y + rh, x:x + rw] = True
            color_rects.setdefault(color, []).append((x, y, rw, rh))

    return color_rects


def build_pixel_lottie(frames: List[np.ndarray], durations: List[int], grid_size: int, max_colors: int, contrast_mode: str) -> bytes:
    fps = 60
    canvas_px = 512.0
    cell = canvas_px / grid_size
    overlap = 0.35

    layers = []
    cur_frame = 0
    layer_idx = 1

    for idx, (raw_rgba, dur_ms) in enumerate(zip(frames, durations)):
        ticks = max(2, int(round((dur_ms / 1000.0) * fps)))
        ip = cur_frame
        op = cur_frame + ticks
        cur_frame = op

        clean = remove_outer_black_background(raw_rgba)
        enhanced = enhance_contrast_and_blacks(clean, contrast_mode)
        small = fit_square_canvas(enhanced, grid_size, is_pixel=True)
        quant = quantize_rgba(small, max_colors)
        color_rects = merge_rectangles_by_color(quant)

        sorted_colors = sorted(
            color_rects.items(),
            key=lambda item: sum(rw * rh for _, _, rw, rh in item[1]),
            reverse=True
        )

        shapes = []
        for (r, g, b), rects in sorted_colors:
            group_items = []
            for (gx, gy, gw, gh) in rects:
                w_px = round(gw * cell + overlap, 2)
                h_px = round(gh * cell + overlap, 2)
                cx = round((gx + gw / 2.0) * cell, 2)
                cy = round((gy + gh / 2.0) * cell, 2)
                group_items.append({
                    "ty": "rc",
                    "d": 1,
                    "s": {"a": 0, "k": [w_px, h_px]},
                    "p": {"a": 0, "k": [cx, cy]},
                    "r": {"a": 0, "k": 0},
                    "nm": "R"
                })
            # Заливка строго ПОСЛЕ всех прямоугольников группы
            group_items.append({
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "bm": 0,
                "nm": "F"
            })
            group_items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
                "sk": {"a": 0, "k": 0},
                "sa": {"a": 0, "k": 0},
                "nm": "T"
            })
            shapes.append({
                "ty": "gr",
                "it": group_items,
                "nm": "C",
                "bm": 0
            })

        layers.append({
            "ddd": 0,
            "ind": layer_idx,
            "ty": 4,
            "nm": f"F{idx}",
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
            "ip": ip,
            "op": op,
            "st": ip,
            "bm": 0
        })
        layer_idx += 1

    lottie_obj = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": max(1, cur_frame),
        "w": 512,
        "h": 512,
        "nm": "PixelTGS",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }

    raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


def build_smooth_lottie(frames: List[np.ndarray], durations: List[int], res: int, max_colors: int, eps_factor: float, contrast_mode: str) -> bytes:
    fps = 60
    scale_to_512 = 512.0 / res
    layers = []
    cur_frame = 0
    layer_idx = 1

    for idx, (raw_rgba, dur_ms) in enumerate(zip(frames, durations)):
        ticks = max(2, int(round((dur_ms / 1000.0) * fps)))
        ip = cur_frame
        op = cur_frame + ticks
        cur_frame = op

        clean = remove_outer_black_background(raw_rgba)
        enhanced = enhance_contrast_and_blacks(clean, contrast_mode)
        small = fit_square_canvas(enhanced, res, is_pixel=False)
        quant = quantize_rgba(small, max_colors)

        alpha = quant[:, :, 3]
        valid = alpha >= 128
        rgb = quant[:, :, :3]

        unique_colors, counts = np.unique(rgb[valid].reshape(-1, 3), axis=0, return_counts=True) if np.any(valid) else ([], [])
        order = np.argsort(-counts) if len(counts) > 0 else []

        shapes = []
        for ci in order:
            col = unique_colors[ci]
            r, g, b = int(col[0]), int(col[1]), int(col[2])
            mask = (valid & (rgb[:, :, 0] == r) & (rgb[:, :, 1] == g) & (rgb[:, :, 2] == b)).astype(np.uint8) * 255
            contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)

            group_items = []
            for cnt in contours:
                area = cv2.contourArea(cnt)
                if area < 1.5:
                    continue
                peri = cv2.arcLength(cnt, True)
                approx = cv2.approxPolyDP(cnt, eps_factor * peri, True)
                if len(approx) < 3:
                    continue

                pts = approx[:, 0, :].astype(np.float32) * scale_to_512
                n = len(pts)
                v = []
                i_tan = []
                o_tan = []
                for k in range(n):
                    p_prev = pts[(k - 1) % n]
                    p_curr = pts[k]
                    p_next = pts[(k + 1) % n]
                    tangent = (p_next - p_prev) * 0.16
                    v.append([round(float(p_curr[0]), 1), round(float(p_curr[1]), 1)])
                    i_tan.append([round(float(-tangent[0]), 1), round(float(-tangent[1]), 1)])
                    o_tan.append([round(float(tangent[0]), 1), round(float(tangent[1]), 1)])

                group_items.append({
                    "ty": "sh",
                    "d": 1,
                    "ks": {
                        "a": 0,
                        "k": {
                            "i": i_tan,
                            "o": o_tan,
                            "v": v,
                            "c": True
                        }
                    },
                    "nm": "P"
                })

            if not group_items:
                continue

            group_items.append({
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 2,
                "bm": 0,
                "nm": "F"
            })
            group_items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
                "sk": {"a": 0, "k": 0},
                "sa": {"a": 0, "k": 0},
                "nm": "T"
            })
            shapes.append({
                "ty": "gr",
                "it": group_items,
                "nm": "C",
                "bm": 0
            })

        layers.append({
            "ddd": 0,
            "ind": layer_idx,
            "ty": 4,
            "nm": f"F{idx}",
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
            "ip": ip,
            "op": op,
            "st": ip,
            "bm": 0
        })
        layer_idx += 1

    lottie_obj = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": max(1, cur_frame),
        "w": 512,
        "h": 512,
        "nm": "SmoothTGS",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }

    raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


def convert_to_tgs_adaptive(
    frames: List[np.ndarray],
    durations: List[int],
    mode: str,
    contrast: str,
    grid_size: int
) -> Tuple[bytes, str]:
    max_bytes = 56 * 1024
    total_sec = sum(durations) / 1000.0

    if mode == "pixel":
        for colors in [16, 12, 8, 6]:
            tgs = build_pixel_lottie(frames, durations, grid_size, colors, contrast)
            if len(tgs) <= max_bytes:
                kb = len(tgs) / 1024.0
                c_txt = "Высокий контраст" if contrast == "high" else "Обычный контраст"
                info = f"Пиксель-арт {grid_size}x{grid_size}, {colors} цв. | {len(frames)} кадр. ({total_sec:.1f} сек) | {kb:.1f} КБ | {c_txt}"
                return tgs, info

        tgs = build_pixel_lottie(frames, durations, 20, 6, contrast)
        kb = len(tgs) / 1024.0
        info = f"Пиксель-арт 20x20, 6 цв. | {len(frames)} кадр. ({total_sec:.1f} сек) | {kb:.1f} КБ"
        return tgs, info
    else:
        presets = [
            (180, 14, 0.012),
            (150, 12, 0.016),
            (120, 10, 0.020),
            (96, 8, 0.025),
        ]
        for res, colors, eps in presets:
            tgs = build_smooth_lottie(frames, durations, res, colors, eps, contrast)
            if len(tgs) <= max_bytes:
                kb = len(tgs) / 1024.0
                c_txt = "Высокий контраст" if contrast == "high" else "Обычный контраст"
                info = f"Плавный вектор {res}px, {colors} цв. | {len(frames)} кадр. ({total_sec:.1f} сек) | {kb:.1f} КБ | {c_txt}"
                return tgs, info

        tgs = build_smooth_lottie(frames, durations, 80, 6, 0.030, contrast)
        kb = len(tgs) / 1024.0
        info = f"Плавный вектор 80px, 6 цв. | {len(frames)} кадр. ({total_sec:.1f} сек) | {kb:.1f} КБ"
        return tgs, info


@dp.message(CommandStart())
async def cmd_start(message: Message):
    lines = [
        "Привет! Я конвертирую анимации в векторные стикеры .TGS (до 64 КБ).",
        "",
        "Отправьте мне GIF из галереи или как файл — я автоматически уберу чёрный фон, сделаю контрастные чёрные контуры и сохраню скорость движения."
    ]
    await message.answer(" ".join([lines[0], lines[2]]))


@dp.message(F.animation | F.document)
async def handle_media(message: Message):
    user_id = message.from_user.id
    is_video = False
    file_id = None

    if message.animation:
        file_id = message.animation.file_id
        is_video = True
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or fname.endswith(".gif"):
            file_id = message.document.file_id
            is_video = False
        elif "mp4" in mime or "webm" in mime or fname.endswith((".mp4", ".webm")):
            file_id = message.document.file_id
            is_video = True
        else:
            await message.answer("Пожалуйста, отправьте GIF или MP4 анимацию.")
            return

    status_msg = await message.answer("Обрабатываю анимацию...")

    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        file_bytes = buf.getvalue()

        frames, durations = await asyncio.to_thread(extract_frames_from_bytes, file_bytes, is_video)
        if not frames:
            await status_msg.edit_text("Не удалось прочитать кадры из файла.")
            return

        prev = USER_CACHE.get(user_id, {})
        mode = prev.get("mode", "pixel")
        contrast = prev.get("contrast", "high")
        grid_size = prev.get("grid_size", 28)

        USER_CACHE[user_id] = {
            "frames": frames,
            "durations": durations,
            "mode": mode,
            "contrast": contrast,
            "grid_size": grid_size,
        }

        tgs_bytes, info = await asyncio.to_thread(
            convert_to_tgs_adaptive, frames, durations, mode, contrast, grid_size
        )

        kb = make_keyboard(mode, contrast, grid_size)
        await status_msg.edit_text(f"Готово! {info}", reply_markup=kb)

        sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_sticker(sticker=sticker_file)

    except Exception as e:
        logger.exception("Error processing media")
        await status_msg.edit_text(f"Ошибка при конвертации: {e}")


@dp.callback_query(F.data.startswith("cfg:"))
async def handle_config_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    cache = USER_CACHE.get(user_id)
    if not cache:
        await callback.answer("Отправьте GIF заново, чтобы применить настройки.", show_alert=True)
        return

    parts = callback.data.split(":")
    key, val = parts[1], parts[2]

    if key == "mode":
        cache["mode"] = val
    elif key == "contrast":
        cache["contrast"] = val
    elif key == "grid":
        cache["grid_size"] = int(val)

    await callback.answer("Пересобираю стикер...")

    try:
        tgs_bytes, info = await asyncio.to_thread(
            convert_to_tgs_adaptive,
            cache["frames"],
            cache["durations"],
            cache["mode"],
            cache["contrast"],
            cache["grid_size"],
        )
        kb = make_keyboard(cache["mode"], cache["contrast"], cache["grid_size"])
        await callback.message.edit_text(f"Готово! {info}", reply_markup=kb)

        sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await callback.message.answer_sticker(sticker=sticker_file)
    except Exception as e:
        logger.exception("Callback rebuild failed")
        await callback.message.answer(f"Ошибка пересборки: {e}")


async def healthcheck(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", healthcheck)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"HTTP server listening on port {PORT}")


async def main():
    await start_web_server()
    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await asyncio.sleep(2)
            await dp.start_polling(bot)
        except TelegramConflictError:
            logger.warning("Conflict detected, retrying in 5s...")
            await asyncio.sleep(5)
        except Exception as e:
            logger.error(f"Polling error: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
