import os
import io
import gzip
import json
import math
import asyncio
import logging
import zipfile
from typing import List, Tuple, Optional

import numpy as np
from PIL import Image, ImageFilter, ImageOps
import imageio.v3 as iio
import cv2
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "8080"))
MAX_TGS_BYTES = 63 * 1024
SEMAPHORE = asyncio.Semaphore(3)

USER_SETTINGS = {}


def get_user_settings(user_id: int) -> dict:
    if user_id not in USER_SETTINGS:
        USER_SETTINGS[user_id] = {
            "colors": 16,
            "smooth": 1.2,
            "grid": 64,
            "motion": "none",
            "fps": 24,
        }
    return USER_SETTINGS[user_id]


def build_menu(user_id: int) -> InlineKeyboardMarkup:
    s = get_user_settings(user_id)
    motions = {
        "none": "Без движения",
        "pulse": "Пульс",
        "bounce": "Прыжок",
        "swing": "Качание",
        "spin": "Вращение",
    }
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"Цвета: {s['colors']}",
                    callback_data="toggle_colors",
                ),
                InlineKeyboardButton(
                    text=f"Детали: {s['grid']}x{s['grid']}",
                    callback_data="toggle_grid",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"Сглаживание: {s['smooth']}",
                    callback_data="toggle_smooth",
                ),
                InlineKeyboardButton(
                    text=f"Анимация: {motions.get(s['motion'], s['motion'])}",
                    callback_data="toggle_motion",
                ),
            ],
        ]
    )


def extract_frames(file_bytes: bytes, filename: str = "") -> Tuple[List[Image.Image], int]:
    frames: List[Image.Image] = []
    fps = 24
    lower_name = filename.lower()

    try:
        if lower_name.endswith((".mp4", ".webm", ".mov")) or file_bytes[:4] == b"\x00\x00\x00\x18" or b"ftyp" in file_bytes[:32]:
            meta = iio.immeta(file_bytes, plugin="pyav")
            raw_fps = meta.get("fps", 24)
            fps = max(12, min(60, int(round(raw_fps))))
            for frame in iio.imiter(file_bytes, plugin="pyav"):
                img = Image.fromarray(frame).convert("RGBA")
                frames.append(img)
        else:
            im = Image.open(io.BytesIO(file_bytes))
            durations = []
            try:
                while True:
                    durations.append(im.info.get("duration", 42))
                    frames.append(im.convert("RGBA"))
                    im.seek(im.tell() + 1)
            except EOFError:
                pass
            if durations:
                avg_ms = sum(durations) / len(durations)
                if avg_ms > 0:
                    fps = max(12, min(60, int(round(1000.0 / avg_ms))))
    except Exception as e:
        logger.warning(f"Primary decode failed ({e}), trying fallback pyav")
        for frame in iio.imiter(file_bytes, plugin="pyav"):
            frames.append(Image.fromarray(frame).convert("RGBA"))

    if not frames:
        raise ValueError("Не удалось извлечь кадры из файла.")

    max_frames = 45
    if len(frames) > max_frames:
        step = len(frames) / max_frames
        frames = [frames[int(i * step)] for i in range(max_frames)]
        fps = max(12, int(round(fps / step)))

    return frames, fps


def clean_alpha_and_upscale(img: Image.Image, target_size: int) -> np.ndarray:
    img = ImageOps.contain(img, (target_size, target_size), method=Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    offset = ((target_size - img.width) // 2, (target_size - img.height) // 2)
    canvas.paste(img, offset, img)

    arr = np.array(canvas, dtype=np.uint8)
    alpha = arr[:, :, 3]

    # Очистка полупрозрачного шума по краям (устранение ореолов и хроматических артефактов)
    alpha_blur = cv2.GaussianBlur(alpha, (3, 3), 0)
    _, clean_mask = cv2.threshold(alpha_blur, 128, 255, cv2.THRESH_BINARY)

    # Легкое морфологическое сглаживание контура
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    clean_mask = cv2.morphologyEx(clean_mask, cv2.MORPH_CLOSE, kernel)
    clean_mask = cv2.morphologyEx(clean_mask, cv2.MORPH_OPEN, kernel)

    arr[:, :, 3] = clean_mask
    # Обнуление RGB под прозрачными пикселями
    arr[clean_mask == 0, :3] = 0
    return arr


def quantize_frame_colors(rgba: np.ndarray, n_colors: int) -> Tuple[np.ndarray, List[Tuple[int, int, int]]]:
    mask = rgba[:, :, 3] > 0
    if not np.any(mask):
        return np.zeros(rgba.shape[:2], dtype=np.int32) - 1, []

    rgb_pixels = rgba[mask, :3]
    # Перевод в LAB для более точного перцептивного подбора цветов без грязи
    lab_pixels = cv2.cvtColor(rgb_pixels.reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(-1, 3).astype(np.float32)

    k = min(n_colors, len(np.unique(rgb_pixels, axis=0)))
    if k <= 1:
        mean_rgb = tuple(int(x) for x in np.mean(rgb_pixels, axis=0))
        label_map = np.full(rgba.shape[:2], -1, dtype=np.int32)
        label_map[mask] = 0
        return label_map, [mean_rgb]

    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5)
    _, labels, centers_lab = cv2.kmeans(
        lab_pixels, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS
    )

    centers_lab_u8 = np.clip(centers_lab, 0, 255).astype(np.uint8).reshape(-1, 1, 3)
    centers_rgb = cv2.cvtColor(centers_lab_u8, cv2.COLOR_LAB2RGB).reshape(-1, 3)

    label_map = np.full(rgba.shape[:2], -1, dtype=np.int32)
    label_map[mask] = labels.flatten()

    palette = [tuple(int(c) for c in color) for color in centers_rgb]
    return label_map, palette


def simplify_contour_bezier(contour: np.ndarray, smooth_factor: float, scale: float) -> Tuple[List[List[float]], List[List[float]], List[List[float]]]:
    epsilon = max(0.35, smooth_factor * 0.65)
    approx = cv2.approxPolyDP(contour, epsilon, closed=True)
    pts = approx.reshape(-1, 2).astype(np.float64) * scale

    n = len(pts)
    if n < 3:
        return [], [], []

    vertices = []
    in_tangents = []
    out_tangents = []

    tension = min(0.35, max(0.1, smooth_factor * 0.16))

    for i in range(n):
        p_prev = pts[(i - 1) % n]
        p_curr = pts[i]
        p_next = pts[(i + 1) % n]

        tangent = (p_next - p_prev) * tension
        vertices.append([round(float(p_curr[0]), 2), round(float(p_curr[1]), 2)])
        in_tangents.append([round(float(-tangent[0]), 2), round(float(-tangent[1]), 2)])
        out_tangents.append([round(float(tangent[0]), 2), round(float(tangent[1]), 2)])

    return vertices, in_tangents, out_tangents


def vectorize_frame_to_shapes(rgba: np.ndarray, n_colors: int, smooth_factor: float, canvas_size: int = 512) -> list:
    h, w = rgba.shape[:2]
    scale = canvas_size / float(w)
    label_map, palette = quantize_frame_colors(rgba, n_colors)

    if not palette:
        return []

    # Сортируем цвета от самых крупных по площади к мелким (фон/база снизу, детали сверху)
    color_counts = [(idx, int(np.sum(label_map == idx))) for idx in range(len(palette))]
    color_counts.sort(key=lambda x: x[1], reverse=True)

    shapes = []
    min_area = max(1.5, (w / 64.0) ** 2)

    for color_idx, count in color_counts:
        if count == 0:
            continue
        r, g, b = palette[color_idx]
        color_mask = np.where(label_map == color_idx, 255, 0).astype(np.uint8)

        # Слегка перекрываем маски (dilate на 1px) для устранения белых щелей между соседними цветами
        kernel = np.ones((2, 2), np.uint8)
        color_mask = cv2.dilate(color_mask, kernel, iterations=1)

        contours, hierarchy = cv2.findContours(color_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_TC89_KCOS)
        if not contours or hierarchy is None:
            continue

        group_items = []
        for idx, cnt in enumerate(contours):
            area = cv2.contourArea(cnt)
            if area < min_area:
                continue
            v, i_tan, o_tan = simplify_contour_bezier(cnt, smooth_factor, scale)
            if len(v) < 3:
                continue
            group_items.append(
                {
                    "ty": "sh",
                    "ks": {
                        "a": 0,
                        "k": {
                            "i": i_tan,
                            "o": o_tan,
                            "v": v,
                            "c": True,
                        },
                    },
                }
            )

        if group_items:
            group_items.append(
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1]},
                    "o": {"a": 0, "k": 100},
                    "r": 1,
                }
            )
            group_items.append(
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                }
            )
            shapes.append({"ty": "gr", "it": group_items})

    return shapes


def build_motion_transform(motion: str, total_frames: int) -> dict:
    mid = max(1, total_frames // 2)
    end = max(2, total_frames)

    pos = {"a": 0, "k": [256, 256]}
    scale = {"a": 0, "k": [100, 100]}
    rot = {"a": 0, "k": 0}

    ease_i = {"x": [0.42], "y": [1]}
    ease_o = {"x": [0.58], "y": [0]}

    if motion == "pulse":
        scale = {
            "a": 1,
            "k": [
                {"t": 0, "s": [96, 96], "i": ease_i, "o": ease_o},
                {"t": mid, "s": [104, 104], "i": ease_i, "o": ease_o},
                {"t": end, "s": [96, 96]},
            ],
        }
    elif motion == "bounce":
        pos = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 266], "i": ease_i, "o": ease_o},
                {"t": mid, "s": [256, 242], "i": ease_i, "o": ease_o},
                {"t": end, "s": [256, 266]},
            ],
        }
    elif motion == "swing":
        rot = {
            "a": 1,
            "k": [
                {"t": 0, "s": [-6], "i": ease_i, "o": ease_o},
                {"t": mid, "s": [6], "i": ease_i, "o": ease_o},
                {"t": end, "s": [-6]},
            ],
        }
    elif motion == "spin":
        rot = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0], "i": {"x": [0.5], "y": [0.5]}, "o": {"x": [0.5], "y": [0.5]}},
                {"t": end, "s": [360]},
            ],
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": rot,
        "p": pos,
        "a": {"a": 0, "k": [256, 256]},
        "s": scale,
    }


def compile_tgs(frames: List[Image.Image], fps: int, settings: dict) -> bytes:
    grid = settings["grid"]
    colors = settings["colors"]
    smooth = settings["smooth"]
    motion = settings["motion"]

    # Автоматическая адаптация детализации для укладывания в лимит Telegram 64 КБ
    for attempt in range(4):
        cur_grid = max(32, int(grid * (0.8 ** attempt)))
        cur_colors = max(6, int(colors * (0.85 ** attempt)))
        cur_smooth = smooth + attempt * 0.35

        step = 1 if attempt < 2 else 2
        active_frames = frames[::step]
        cur_fps = max(12, fps // step)

        layers = []
        total_f = len(active_frames)
        is_single = total_f == 1

        for idx, frame in enumerate(active_frames):
            rgba = clean_alpha_and_upscale(frame, cur_grid)
            shapes = vectorize_frame_to_shapes(rgba, cur_colors, cur_smooth, 512)
            if not shapes:
                continue

            ip = 0 if is_single else idx
            op = (60 if motion != "none" else 1) if is_single else (idx + 1)

            layer = {
                "ddd": 0,
                "ind": idx + 1,
                "ty": 4,
                "nm": f"f_{idx}",
                "sr": 1,
                "ks": build_motion_transform(motion, 60 if is_single else total_f) if (is_single or motion != "none") else {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [256, 256]},
                    "a": {"a": 0, "k": [256, 256]},
                    "s": {"a": 0, "k": [100, 100]},
                },
                "ao": 0,
                "shapes": shapes,
                "ip": ip,
                "op": op,
                "st": 0,
                "bm": 0,
            }
            layers.append(layer)

        total_op = (60 if motion != "none" else 1) if is_single else total_f
        lottie_data = {
            "tgs": 1,
            "v": "5.7.4",
            "fr": cur_fps,
            "ip": 0,
            "op": max(1, total_op),
            "w": 512,
            "h": 512,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [],
            "layers": layers,
        }

        raw_json = json.dumps(lottie_data, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)

        if len(gz_bytes) <= MAX_TGS_BYTES:
            return gz_bytes

    return gz_bytes


async def send_tgs_sticker(message: Message, tgs_bytes: bytes, user_id: int):
    sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
    await message.answer_sticker(
        sticker=sticker_file,
        reply_markup=build_menu(user_id),
    )


async def process_media_bytes(message: Message, file_bytes: bytes, filename: str):
    user_id = message.from_user.id
    settings = get_user_settings(user_id)

    async with SEMAPHORE:
        try:
            loop = asyncio.get_running_loop()
            frames, fps = await loop.run_in_executor(None, extract_frames, file_bytes, filename)
            tgs_data = await loop.run_in_executor(None, compile_tgs, frames, fps, settings)
            await send_tgs_sticker(message, tgs_data, user_id)
        except Exception as e:
            logger.exception("Conversion error")
            await message.answer(f"Ошибка обработки {filename}: {e}")


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Отправьте GIF, видео, картинку или ZIP-архив с файлами, чтобы получить анимированный TGS-стикер.",
        reply_markup=build_menu(message.from_user.id),
    )


@dp.callback_query(F.data.startswith("toggle_"))
async def handle_settings_toggle(callback: CallbackQuery):
    user_id = callback.from_user.id
    s = get_user_settings(user_id)
    action = callback.data

    if action == "toggle_colors":
        cycle = [8, 12, 16, 24, 32]
        s["colors"] = cycle[(cycle.index(s["colors"]) + 1) % len(cycle)] if s["colors"] in cycle else 16
    elif action == "toggle_grid":
        cycle = [48, 64, 96, 128]
        s["grid"] = cycle[(cycle.index(s["grid"]) + 1) % len(cycle)] if s["grid"] in cycle else 64
    elif action == "toggle_smooth":
        cycle = [0.6, 1.2, 1.8, 2.5]
        s["smooth"] = cycle[(cycle.index(s["smooth"]) + 1) % len(cycle)] if s["smooth"] in cycle else 1.2
    elif action == "toggle_motion":
        cycle = ["none", "pulse", "bounce", "swing", "spin"]
        s["motion"] = cycle[(cycle.index(s["motion"]) + 1) % len(cycle)] if s["motion"] in cycle else "none"

    await callback.message.edit_reply_markup(reply_markup=build_menu(user_id))
    await callback.answer("Настройки обновлены")


@dp.message(F.animation | F.video | F.sticker | F.photo | F.document)
async def handle_incoming_media(message: Message, bot: Bot):
    status_msg = await message.answer("Обрабатываю в высоком качестве...")
    try:
        file_id = None
        filename = "file.gif"

        if message.animation:
            file_id = message.animation.file_id
            filename = message.animation.file_name or "anim.mp4"
        elif message.video:
            file_id = message.video.file_id
            filename = message.video.file_name or "video.mp4"
        elif message.sticker:
            if message.sticker.is_animated or message.sticker.is_video:
                file_id = message.sticker.file_id
                filename = "sticker.webm"
            else:
                file_id = message.sticker.file_id
                filename = "sticker.webp"
        elif message.photo:
            file_id = message.photo[-1].file_id
            filename = "photo.jpg"
        elif message.document:
            file_id = message.document.file_id
            filename = message.document.file_name or "doc.gif"

        if not file_id:
            await status_msg.edit_text("Формат не поддерживается.")
            return

        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, buf)
        raw_bytes = buf.getvalue()

        if filename.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                valid_names = [
                    n for n in zf.namelist()
                    if not n.endswith("/") and n.lower().endswith((".gif", ".mp4", ".webm", ".png", ".jpg", ".jpeg", ".webp"))
                ]
                if not valid_names:
                    await status_msg.edit_text("В архиве не найдено подходящих изображений или GIF.")
                    return
                for name in valid_names[:20]:
                    await process_media_bytes(message, zf.read(name), name)
        else:
            await process_media_bytes(message, raw_bytes, filename)

        await status_msg.delete()
    except Exception as e:
        logger.exception("Failed to handle media")
        await status_msg.edit_text(f"Ошибка: {e}")


async def health_check(request):
    return web.Response(text="OK", status=200)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")

    bot = Bot(token=BOT_TOKEN)

    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_route("HEAD", "/", health_check)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
