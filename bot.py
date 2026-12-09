import os
import io
import json
import gzip
import time
import asyncio
import logging
from typing import List, Tuple, Dict

import cv2
import numpy as np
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

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
PORT = int(os.getenv("PORT", "10000"))

MAX_TGS_BYTES = 58 * 1024
CANVAS_SIZE = 512

USER_SETTINGS: Dict[int, dict] = {}
USER_LAST_MEDIA: Dict[int, dict] = {}


def get_settings(user_id: int) -> dict:
    if user_id not in USER_SETTINGS:
        USER_SETTINGS[user_id] = {
            "grid": 20,
            "black_thresh": 122,
            "bg_clean": True,
        }
    return USER_SETTINGS[user_id]


def build_keyboard(user_id: int) -> InlineKeyboardMarkup:
    st = get_settings(user_id)
    g = st["grid"]
    bt = st["black_thresh"]
    bg = st["bg_clean"]

    def g_btn(val: int) -> InlineKeyboardButton:
        mark = "✅ " if g == val else ""
        return InlineKeyboardButton(text=f"{mark}{val}x{val}", callback_data=f"grid:{val}")

    def b_btn(val: int, label: str) -> InlineKeyboardButton:
        mark = "✅ " if bt == val else ""
        return InlineKeyboardButton(text=f"{mark}{label}", callback_data=f"blk:{val}")

    bg_text = "✅ Удалять фон" if bg else "❌ Оставить фон"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [g_btn(18), g_btn(20), g_btn(24), g_btn(28)],
            [b_btn(95, "Мягк. чёрный"), b_btn(122, "Эталон чёрный"), b_btn(150, "Жёстк. чёрный")],
            [InlineKeyboardButton(text=bg_text, callback_data="toggle_bg")],
        ]
    )


def remove_outer_black_background(rgba: np.ndarray) -> np.ndarray:
    alpha = rgba[:, :, 3]
    if np.mean(alpha < 250) > 0.08:
        return rgba

    rgb = rgba[:, :, :3].astype(np.uint8)
    h, w = rgb.shape[:2]

    max_ch = np.max(rgb, axis=2)
    lum = (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).astype(np.uint8)
    dark_mask = ((max_ch < 75) & (lum < 65)).astype(np.uint8) * 255

    ff_mask = np.zeros((h + 2, w + 2), np.uint8)
    work = dark_mask.copy()

    seeds = []
    for x in range(w):
        if work[0, x] == 255:
            seeds.append((x, 0))
        if work[h - 1, x] == 255:
            seeds.append((x, h - 1))
    for y in range(h):
        if work[y, 0] == 255:
            seeds.append((0, y))
        if work[y, w - 1] == 255:
            seeds.append((w - 1, y))

    for sx, sy in seeds:
        if work[sy, sx] == 255:
            cv2.floodFill(work, ff_mask, (sx, sy), 128)

    outer_bg = (work == 128).astype(np.uint8)

    kernel = np.ones((3, 3), np.uint8)
    dilated_bg = cv2.dilate(outer_bg, kernel, iterations=1)
    halo = (dilated_bg == 1) & (outer_bg == 0) & (lum < 82)
    outer_bg[halo] = 1

    out = rgba.copy()
    out[outer_bg == 1, 3] = 0
    return out


def crop_to_content_square(frames: List[Image.Image], padding_ratio: float = 0.02) -> List[Image.Image]:
    min_x, min_y = 999999, 999999
    max_x, max_y = -1, -1

    for img in frames:
        arr = np.array(img)
        ys, xs = np.where(arr[:, :, 3] > 32)
        if len(xs) > 0:
            min_x = min(min_x, int(xs.min()))
            max_x = max(max_x, int(xs.max()))
            min_y = min(min_y, int(ys.min()))
            max_y = max(max_y, int(ys.max()))

    if max_x < min_x or max_y < min_y:
        return frames

    bw = max_x - min_x + 1
    bh = max_y - min_y + 1
    side = max(bw, bh)
    pad = max(1, int(round(side * padding_ratio)))
    total_side = side + pad * 2

    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0

    result = []
    for img in frames:
        canvas = Image.new("RGBA", (total_side, total_side), (0, 0, 0, 0))
        paste_x = int(round(total_side / 2.0 - cx))
        paste_y = int(round(total_side / 2.0 - cy))
        canvas.paste(img, (paste_x, paste_y))
        result.append(canvas)
    return result


def stylize_pixel_frame(
    img: Image.Image,
    grid_size: int,
    black_thresh: int,
    num_colors: int,
) -> np.ndarray:
    small = img.resize((grid_size, grid_size), Image.Resampling.BOX)
    arr = np.array(small, dtype=np.uint8)

    rgb = arr[:, :, :3].astype(np.float32)
    alpha = arr[:, :, 3]

    opaque = alpha >= 115
    alpha_clean = np.where(opaque, 255, 0).astype(np.uint8)

    pil_rgb = Image.fromarray(rgb.astype(np.uint8), mode="RGB")
    pil_rgb = ImageEnhance.Contrast(pil_rgb).enhance(1.30)
    pil_rgb = ImageEnhance.Color(pil_rgb).enhance(1.25)
    rgb = np.array(pil_rgb, dtype=np.float32)

    lum = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]

    # Тёмно-серые пиксели делаем насыщенно чёрными/графитовыми как в эталоне
    black_mask = opaque & (lum < float(black_thresh))
    rgb[black_mask] = [0.0, 0.0, 0.0]

    # Почти белые пиксели делаем чисто белыми
    max_c = np.max(rgb, axis=2)
    min_c = np.min(rgb, axis=2)
    sat = max_c - min_c
    white_mask = opaque & (lum > 220.0) & (sat < 26.0)
    rgb[white_mask] = [255.0, 255.0, 255.0]

    out = np.zeros((grid_size, grid_size, 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    out[:, :, 3] = alpha_clean

    ys, xs = np.where(alpha_clean > 0)
    if len(xs) > 0:
        pixels = out[ys, xs, :3]
        unique_cols = np.unique(pixels, axis=0)
        if len(unique_cols) > num_colors:
            is_pure_bw = (
                ((pixels[:, 0] == 0) & (pixels[:, 1] == 0) & (pixels[:, 2] == 0))
                | ((pixels[:, 0] == 255) & (pixels[:, 1] == 255) & (pixels[:, 2] == 255))
            )
            other_idx = np.where(~is_pure_bw)[0]
            if len(other_idx) > 0:
                target_k = max(2, num_colors - 2)
                other_px = pixels[other_idx]
                uniq_other = np.unique(other_px, axis=0)
                if len(uniq_other) > target_k:
                    strip = other_px.reshape(1, len(other_px), 3)
                    q_img = Image.fromarray(strip, mode="RGB").quantize(
                        colors=target_k, method=Image.Quantize.MEDIANCUT
                    )
                    q_arr = np.array(q_img.convert("RGB"), dtype=np.uint8).reshape(-1, 3)
                    pixels[other_idx] = q_arr
                    out[ys, xs, :3] = pixels

    return out


def build_reference_atlas_tgs(
    stylized_frames: List[np.ndarray],
    durations_ms: List[int],
    fps: int = 60,
) -> bytes:
    """
    Собирает TGS по архитектуре эталонного файла:
    - Единая прекомпозиция (assets) размером grid_size x grid_size (например 20x20),
      масштабированная на главном слое до 512x512 (s: [2560, 2560, 100] для 20x20).
    - Вместо перерисовки всего кадра с нуля используется один слой "px", где для каждой
      координаты (x + 0.5, y + 0.5) хранятся ключевые кадры с мгновенным переключением ("h": 1)
      цвета (c) и прозрачности (o).
    - Соседние пиксели с одинаковой анимацией объединяются в единые прямоугольники.
    """
    num_frames = len(stylized_frames)
    gh, gw, _ = stylized_frames[0].shape

    frame_ticks = []
    for d_ms in durations_ms:
        ticks = max(2, int(round((d_ms / 1000.0) * fps)))
        frame_ticks.append(ticks)

    total_ticks = sum(frame_ticks)
    if total_ticks > 180:
        scale = 180.0 / total_ticks
        frame_ticks = [max(1, int(round(t * scale))) for t in frame_ticks]
        total_ticks = sum(frame_ticks)

    start_times = []
    acc = 0
    for dt in frame_ticks:
        start_times.append(acc)
        acc += dt

    # Собираем временную шкалу (timeline) для каждого пикселя сетки (y, x)
    # timeline = tuple((rgba_tuple), ...) по всем кадрам
    pixel_timelines: Dict[Tuple[int, int], Tuple[Tuple[int, int, int, int], ...]] = {}
    for y in range(gh):
        for x in range(gw):
            tl = tuple(
                (
                    int(stylized_frames[f][y, x, 0]),
                    int(stylized_frames[f][y, x, 1]),
                    int(stylized_frames[f][y, x, 2]),
                    int(stylized_frames[f][y, x, 3]),
                )
                for f in range(num_frames)
            )
            # Если пиксель прозрачный во всех кадрах, пропускаем его
            if all(px[3] == 0 for px in tl):
                continue
            pixel_timelines[(y, x)] = tl

    # Группируем координаты (y, x) с абсолютно одинаковой историей анимации
    tl_to_mask: Dict[Tuple[Tuple[int, int, int, int], ...], np.ndarray] = {}
    for (y, x), tl in pixel_timelines.items():
        if tl not in tl_to_mask:
            tl_to_mask[tl] = np.zeros((gh, gw), dtype=bool)
        tl_to_mask[tl][y, x] = True

    # Сортируем группы так, чтобы более крупные и статичные слои шли первыми
    sorted_groups = sorted(
        tl_to_mask.items(),
        key=lambda item: (int(item[1].sum()), len(set(item[0])) == 1),
        reverse=True,
    )

    shapes = []
    # Перекрытие 1.058 на единичный пиксель (как в эталонном файле [1.058, 1.058])
    bleed = 0.058

    for tl, mask in sorted_groups:
        visited = np.zeros_like(mask, dtype=bool)
        rect_items = []

        for y in range(gh):
            for x in range(gw):
                if not mask[y, x] or visited[y, x]:
                    continue
                w_run = 1
                while x + w_run < gw and mask[y, x + w_run] and not visited[y, x + w_run]:
                    w_run += 1
                h_run = 1
                while y + h_run < gh:
                    ok = True
                    for dx in range(w_run):
                        if not mask[y + h_run, x + dx] or visited[y + h_run, x + dx]:
                            ok = False
                            break
                    if not ok:
                        break
                    h_run += 1

                visited[y : y + h_run, x : x + w_run] = True

                rw = round(w_run + bleed, 3)
                rh = round(h_run + bleed, 3)
                cx = round(x + w_run / 2.0, 3)
                cy = round(y + h_run / 2.0, 3)

                rect_items.append(
                    {
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [rw, rh]},
                        "p": {"a": 0, "k": [cx, cy]},
                        "r": {"a": 0, "k": 0},
                    }
                )

        # Формируем ключевые кадры цвета (c) и прозрачности (o) с hold-интерполяцией ("h": 1)
        opaque_colors = [(px[0], px[1], px[2]) for px in tl if px[3] > 0]
        first_col = opaque_colors[0] if opaque_colors else (0, 0, 0)

        color_kfs = []
        last_rgb = None
        for f_idx, px in enumerate(tl):
            if px[3] == 0:
                continue
            cur_rgb = (round(px[0] / 255.0, 3), round(px[1] / 255.0, 3), round(px[2] / 255.0, 3))
            if cur_rgb != last_rgb:
                color_kfs.append(
                    {
                        "t": start_times[f_idx],
                        "s": [cur_rgb[0], cur_rgb[1], cur_rgb[2], 1],
                        "h": 1,
                    }
                )
                last_rgb = cur_rgb

        if len(color_kfs) <= 1:
            c_prop = {
                "a": 0,
                "k": [
                    round(first_col[0] / 255.0, 3),
                    round(first_col[1] / 255.0, 3),
                    round(first_col[2] / 255.0, 3),
                    1,
                ],
            }
        else:
            c_prop = {"a": 1, "k": color_kfs}

        op_kfs = []
        last_op = None
        for f_idx, px in enumerate(tl):
            cur_op = 100 if px[3] > 0 else 0
            if cur_op != last_op:
                op_kfs.append(
                    {
                        "t": start_times[f_idx],
                        "s": [cur_op],
                        "h": 1,
                    }
                )
                last_op = cur_op

        if len(op_kfs) <= 1:
            o_prop = {"a": 0, "k": 100}
        else:
            o_prop = {"a": 1, "k": op_kfs}

        rect_items.append(
            {
                "ty": "fl",
                "c": c_prop,
                "o": o_prop,
                "r": 1,
            }
        )
        rect_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )

        shapes.append(
            {
                "ty": "gr",
                "it": rect_items,
            }
        )

    scale_pct = round((CANVAS_SIZE / float(gw)) * 100.0, 2)

    lottie_obj = {
        "tgs": 1,
        "v": "5.7.4",
        "meta": {"g": "PixelTGS", "a": "PixelTGS"},
        "fr": fps,
        "ip": 0,
        "op": total_ticks,
        "w": CANVAS_SIZE,
        "h": CANVAS_SIZE,
        "nm": "PixelTGS",
        "ddd": 0,
        "assets": [
            {
                "id": "px_comp",
                "nm": "px_comp",
                "fr": fps,
                "layers": [
                    {
                        "ddd": 0,
                        "ind": 1,
                        "ty": 4,
                        "nm": "px",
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
                        "ip": 0,
                        "op": total_ticks,
                        "st": 0,
                        "bm": 0,
                    }
                ],
            }
        ],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 0,
                "nm": "px_comp",
                "refId": "px_comp",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [scale_pct, scale_pct, 100]},
                },
                "ao": 0,
                "w": gw,
                "h": gh,
                "ip": 0,
                "op": total_ticks,
                "st": 0,
                "bm": 0,
            }
        ],
        "markers": [],
    }

    raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


def decode_media_frames(data: bytes, is_video: bool) -> Tuple[List[Image.Image], List[int]]:
    frames: List[Image.Image] = []
    durations: List[int] = []

    if is_video:
        tmp_path = f"/tmp/in_{time.time_ns()}.mp4"
        with open(tmp_path, "wb") as f:
            f.write(data)
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 1 or fps > 120:
            fps = 24.0
        frame_ms = int(round(1000.0 / fps))

        raw_frames = []
        while True:
            ret, bgr = cap.read()
            if not ret:
                break
            rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
            raw_frames.append(Image.fromarray(rgba, mode="RGBA"))
        cap.release()
        try:
            os.remove(tmp_path)
        except OSError:
            pass

        if not raw_frames:
            return [], []

        dedup_frames = [raw_frames[0]]
        dedup_durs = [frame_ms]
        prev_arr = np.array(raw_frames[0].resize((32, 32)), dtype=np.int16)

        for img in raw_frames[1:]:
            cur_arr = np.array(img.resize((32, 32)), dtype=np.int16)
            diff = np.mean(np.abs(cur_arr - prev_arr))
            if diff < 2.2:
                dedup_durs[-1] += frame_ms
            else:
                dedup_frames.append(img)
                dedup_durs.append(frame_ms)
                prev_arr = cur_arr

        frames = dedup_frames
        durations = dedup_durs
    else:
        im = Image.open(io.BytesIO(data))
        for frame in ImageSequence.Iterator(im):
            rgba = frame.convert("RGBA")
            dur = int(frame.info.get("duration", 100))
            if dur <= 10:
                dur = 100
            frames.append(rgba)
            durations.append(dur)

    if len(frames) > 36:
        step = len(frames) / 36.0
        new_frames = []
        new_durs = []
        for i in range(36):
            idx_start = int(round(i * step))
            idx_end = int(round((i + 1) * step))
            idx_end = max(idx_start + 1, min(len(frames), idx_end))
            new_frames.append(frames[idx_start])
            new_durs.append(sum(durations[idx_start:idx_end]))
        frames = new_frames
        durations = new_durs

    return frames, durations


def convert_to_tgs_pipeline(
    data: bytes,
    is_video: bool,
    grid_size: int,
    black_thresh: int,
    bg_clean: bool,
) -> Tuple[bytes, dict]:
    frames, durations = decode_media_frames(data, is_video)
    if not frames:
        raise ValueError("Не удалось извлечь кадры из файла.")

    cleaned_frames = []
    for f in frames:
        arr = np.array(f, dtype=np.uint8)
        if bg_clean:
            arr = remove_outer_black_background(arr)
        cleaned_frames.append(Image.fromarray(arr, mode="RGBA"))

    cropped_frames = crop_to_content_square(cleaned_frames, padding_ratio=0.02)

    color_steps = [12, 9, 7, 5]
    grid_candidates = [grid_size, max(18, grid_size - 4), 16]

    best_tgs = b""
    used_grid = grid_size
    used_colors = 12

    for g_try in grid_candidates:
        for c_try in color_steps:
            stylized = [
                stylize_pixel_frame(f, grid_size=g_try, black_thresh=black_thresh, num_colors=c_try)
                for f in cropped_frames
            ]
            tgs_bytes = build_reference_atlas_tgs(stylized, durations, fps=60)
            best_tgs = tgs_bytes
            used_grid = g_try
            used_colors = c_try
            if len(tgs_bytes) <= MAX_TGS_BYTES:
                break
        if len(best_tgs) <= MAX_TGS_BYTES:
            break

    total_sec = sum(durations) / 1000.0
    info = {
        "grid": used_grid,
        "colors": used_colors,
        "frames": len(cropped_frames),
        "duration": round(total_sec, 1),
        "kb": round(len(best_tgs) / 1024.0, 1),
    }
    return best_tgs, info


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    msg = (
        "Привет! Отправь мне GIF или анимацию из галереи — "
        "я соберу чёткий пиксельный .TGS стикер без фона по эталонной структуре (до 64 КБ)."
    )
    await message.answer(msg)


async def process_and_send(message: Message, user_id: int, media_rec: dict, edit_mode: bool = False):
    st = get_settings(user_id)
    loop = asyncio.get_running_loop()

    tgs_bytes, info = await loop.run_in_executor(
        None,
        convert_to_tgs_pipeline,
        media_rec["data"],
        media_rec["is_video"],
        st["grid"],
        st["black_thresh"],
        st["bg_clean"],
    )

    caption = (
        f"Готово! Сетка {info['grid']}x{info['grid']}, {info['colors']} цв. | "
        f"{info['frames']} кадр. ({info['duration']} сек) | {info['kb']} КБ"
    )
    kb = build_keyboard(user_id)

    if edit_mode:
        try:
            await message.edit_text(caption, reply_markup=kb)
        except Exception:
            await message.answer(caption, reply_markup=kb)
    else:
        await message.answer(caption, reply_markup=kb)

    sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
    await message.answer_sticker(sticker_file)


@dp.message(F.animation | F.document | F.video)
async def handle_media(message: Message, bot: Bot):
    user_id = message.from_user.id
    file_id = None
    is_video = False

    if message.animation:
        file_id = message.animation.file_id
        mime = message.animation.mime_type or ""
        is_video = "mp4" in mime or "video" in mime or not (message.animation.file_name or "").lower().endswith(".gif")
    elif message.video:
        file_id = message.video.file_id
        is_video = True
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        fname = (message.document.file_name or "").lower()
        if fname.endswith(".gif") or "gif" in mime:
            file_id = message.document.file_id
            is_video = False
        elif fname.endswith(".mp4") or "video" in mime:
            file_id = message.document.file_id
            is_video = True
        else:
            await message.answer("Отправь, пожалуйста, файл формата .GIF или .MP4.")
            return

    status_msg = await message.answer("Конвертирую в пиксельный .TGS...")

    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buf)
    data = buf.getvalue()

    media_rec = {"data": data, "is_video": is_video}
    USER_LAST_MEDIA[user_id] = media_rec

    try:
        await process_and_send(status_msg, user_id, media_rec, edit_mode=True)
    except Exception as e:
        logging.exception("Conversion error")
        await status_msg.edit_text(f"Ошибка при обработке: {e}")


@dp.callback_query(F.data.startswith(("grid:", "blk:", "toggle_bg")))
async def handle_settings_cb(callback: CallbackQuery):
    user_id = callback.from_user.id
    st = get_settings(user_id)
    data = callback.data

    if data.startswith("grid:"):
        st["grid"] = int(data.split(":")[1])
    elif data.startswith("blk:"):
        st["black_thresh"] = int(data.split(":")[1])
    elif data == "toggle_bg":
        st["bg_clean"] = not st["bg_clean"]

    media_rec = USER_LAST_MEDIA.get(user_id)
    if not media_rec:
        await callback.answer("Отправь GIF заново, чтобы применить настройки.", show_alert=True)
        return

    await callback.answer("Пересобираю стикер...")
    try:
        await process_and_send(callback.message, user_id, media_rec, edit_mode=True)
    except Exception as e:
        logging.exception("Rebuild error")
        await callback.message.answer(f"Ошибка пересборки: {e}")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"HTTP server listening on port {PORT}")


async def main():
    await start_web_server()
    bot = Bot(token=BOT_TOKEN)
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.sleep(2)

    while True:
        try:
            await dp.start_polling(bot)
        except TelegramConflictError:
            logging.warning("Conflict detected, retrying in 5s...")
            await asyncio.sleep(5)
        except Exception as e:
            logging.error(f"Polling error: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
