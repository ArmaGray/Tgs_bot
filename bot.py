import os
import io
import gzip
import json
import asyncio
import logging
import tempfile
import subprocess
from collections import defaultdict
from aiohttp import web
from PIL import Image, ImageSequence, ImageOps, ImageEnhance
import numpy as np
import cv2

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

USER_MEDIA_CACHE = {}
USER_SETTINGS = {}


def get_user_settings(user_id: int) -> dict:
    if user_id not in USER_SETTINGS:
        USER_SETTINGS[user_id] = {
            "grid": 24,
            "black_thresh": 115,
            "outline": True,
        }
    return USER_SETTINGS[user_id]


def build_keyboard(settings: dict) -> InlineKeyboardMarkup:
    g = settings["grid"]
    bt = settings["black_thresh"]
    ol = settings["outline"]

    row1 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if g == 20 else ''}20x20",
            callback_data="set_grid_20"
        ),
        InlineKeyboardButton(
            text=f"{'✅ ' if g == 24 else ''}24x24",
            callback_data="set_grid_24"
        ),
        InlineKeyboardButton(
            text=f"{'✅ ' if g == 28 else ''}28x28",
            callback_data="set_grid_28"
        ),
        InlineKeyboardButton(
            text=f"{'✅ ' if g == 32 else ''}32x32",
            callback_data="set_grid_32"
        ),
    ]

    row2 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if bt == 95 else ''}Светлее",
            callback_data="set_bt_95"
        ),
        InlineKeyboardButton(
            text=f"{'✅ ' if bt == 115 else ''}Эталон контр.",
            callback_data="set_bt_115"
        ),
        InlineKeyboardButton(
            text=f"{'✅ ' if bt == 140 else ''}Жирнее",
            callback_data="set_bt_140"
        ),
    ]

    row3 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if ol else '⬜ '}Чёрная обводка",
            callback_data="toggle_outline"
        ),
    ]

    return InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3])


def remove_outer_black_background(rgba: np.ndarray) -> np.ndarray:
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]
    if np.min(alpha) < 200:
        return rgba

    rgb = rgba[:, :, :3].astype(np.int16)
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    max_c = np.max(rgb, axis=2)
    min_c = np.min(rgb, axis=2)
    sat = max_c - min_c

    is_bg = (gray < 68) & (sat < 35)
    mask = np.zeros((h + 2, w + 2), np.uint8)
    bg_uint8 = is_bg.astype(np.uint8) * 255

    seeds = []
    for x in range(0, w, 2):
        seeds.append((x, 0))
        seeds.append((x, h - 1))
    for y in range(0, h, 2):
        seeds.append((0, y))
        seeds.append((w - 1, y))

    for sx, sy in seeds:
        if bg_uint8[sy, sx] == 255 and mask[sy + 1, sx + 1] == 0:
            cv2.floodFill(bg_uint8, mask, (sx, sy), 128)

    outer_bg = (mask[1:-1, 1:-1] == 1)
    kernel = np.ones((3, 3), np.uint8)
    outer_bg_dilated = cv2.dilate(outer_bg.astype(np.uint8), kernel, iterations=1) > 0

    result = rgba.copy()
    result[outer_bg, 3] = 0
    halo = outer_bg_dilated & (~outer_bg) & (gray < 95)
    result[halo, 3] = 0
    return result


def crop_frames_to_content(frames_rgba: list) -> list:
    bboxes = []
    for arr in frames_rgba:
        ys, xs = np.where(arr[:, :, 3] > 128)
        if len(xs) > 0 and len(ys) > 0:
            bboxes.append((int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())))

    if not bboxes:
        return frames_rgba

    x1 = min(b[0] for b in bboxes)
    y1 = min(b[1] for b in bboxes)
    x2 = max(b[2] for b in bboxes)
    y2 = max(b[3] for b in bboxes)

    cropped_list = []
    for arr in frames_rgba:
        crop = arr[y1:y2 + 1, x1:x2 + 1]
        ch, cw = crop.shape[:2]
        side = max(ch, cw)
        square = np.zeros((side, side, 4), dtype=np.uint8)
        ox = (side - cw) // 2
        oy = (side - ch) // 2
        square[oy:oy + ch, ox:ox + cw] = crop
        cropped_list.append(square)

    return cropped_list


def detect_native_pixel_resolution(arr: np.ndarray) -> int:
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2GRAY).astype(np.float32)
    alpha = arr[:, :, 3] > 128
    if np.sum(alpha) < 16:
        return 0

    best_n = 0
    best_score = -1.0
    for n in range(16, 40):
        cell_w = w / n
        cell_h = h / n
        if cell_w < 2.0 or cell_h < 2.0:
            continue
        gx = [int(round(i * cell_w)) for i in range(1, n)]
        gy = [int(round(i * cell_h)) for i in range(1, n)]
        gx = [x for x in gx if 1 <= x < w - 1]
        gy = [y for y in gy if 1 <= y < h - 1]
        if not gx or not gy:
            continue
        dx = np.abs(gray[:, 1:] - gray[:, :-1])
        dy = np.abs(gray[1:, :] - gray[:-1, :])
        on_grid = (np.mean(dx[:, [x - 1 for x in gx]]) + np.mean(dy[[y - 1 for y in gy], :])) * 0.5
        all_mean = (np.mean(dx) + np.mean(dy)) * 0.5 + 1e-5
        score = on_grid / all_mean
        if score > best_score:
            best_score = score
            best_n = n

    if best_score > 1.25:
        return best_n
    return 0


def sample_crisp_grid(rgba: np.ndarray, grid: int, add_outline: bool) -> np.ndarray:
    target_inner = grid - 2 if add_outline else grid
    target_inner = max(12, target_inner)

    h, w = rgba.shape[:2]
    # Сначала слегка повышаем резкость исходника, чтобы убрать MP4-мыло Telegram перед дискретизацией
    rgb_f = rgba[:, :, :3].astype(np.float32)
    blur = cv2.GaussianBlur(rgb_f, (0, 0), sigmaX=max(1.0, w / (target_inner * 2.5)))
    sharp = np.clip(rgb_f * 1.45 - blur * 0.45, 0, 255).astype(np.uint8)

    # Центральное сэмплирование каждой ячейки сетки (исключает размытие границ пикселей!)
    out_inner = np.zeros((target_inner, target_inner, 4), dtype=np.uint8)
    for gy in range(target_inner):
        y0 = int(round(gy * h / target_inner))
        y1 = int(round((gy + 1) * h / target_inner))
        y1 = max(y0 + 1, min(h, y1))
        cy = (y0 + y1) // 2
        for gx in range(target_inner):
            x0 = int(round(gx * w / target_inner))
            x1 = int(round((gx + 1) * w / target_inner))
            x1 = max(x0 + 1, min(w, x1))
            cx = (x0 + x1) // 2

            patch_a = rgba[y0:y1, x0:x1, 3]
            if np.mean(patch_a) < 110:
                out_inner[gy, gx] = [0, 0, 0, 0]
            else:
                # Берём центральный пиксель блока (или 3x3 вокруг центра), чтобы избежать усреднения краёв
                ry0 = max(y0, cy - 1)
                ry1 = min(y1, cy + 2)
                rx0 = max(x0, cx - 1)
                rx1 = min(x1, cx + 2)
                sub_rgb = sharp[ry0:ry1, rx0:rx1]
                sub_a = rgba[ry0:ry1, rx0:rx1, 3]
                valid = sub_a > 128
                if np.any(valid):
                    pix = np.median(sub_rgb[valid], axis=0).astype(np.uint8)
                else:
                    pix = sharp[cy, cx]
                out_inner[gy, gx] = [int(pix[0]), int(pix[1]), int(pix[2]), 255]

    if add_outline:
        canvas = np.zeros((grid, grid, 4), dtype=np.uint8)
        canvas[1:1 + target_inner, 1:1 + target_inner] = out_inner
        alpha_mask = (canvas[:, :, 3] > 0).astype(np.uint8)
        # 4-связное расширение (крест) как в классическом пиксель-арте
        cross_kernel = np.array([[0, 1, 0],
                                 [1, 1, 1],
                                 [0, 1, 0]], dtype=np.uint8)
        dilated = cv2.dilate(alpha_mask, cross_kernel, iterations=1)
        outline_mask = (dilated > 0) & (alpha_mask == 0)
        canvas[outline_mask] = [30, 30, 30, 255]
        return canvas

    return out_inner


def stylize_pixel_palette(grid_rgba: np.ndarray, black_thresh: int) -> np.ndarray:
    res = grid_rgba.copy()
    alpha = res[:, :, 3] > 0
    if not np.any(alpha):
        return res

    rgb = res[:, :, :3].astype(np.float32)
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    sat = max_c - min_c

    # 1. Тёмно-серые и чёрные детали (глаза, рот, контур) -> насыщенный тёмно-угольный/чёрный как в эталоне
    dark_mask = alpha & (lum < black_thresh) & (sat < 45)
    res[dark_mask, :3] = [34, 34, 34]

    # 2. Светло-белые участки (тело, мордочка) -> чистый яркий белый без грязно-серого шума
    white_mask = alpha & (~dark_mask) & (lum > 195) & (sat < 35)
    res[white_mask, :3] = [252, 252, 252]

    # 3. Средние тени на белом (объём лапок и подбородка) -> чистый светло-серый оттенок
    mid_gray_mask = alpha & (~dark_mask) & (~white_mask) & (sat < 35)
    res[mid_gray_mask, :3] = [188, 188, 192]

    # 4. Цветные акценты (розовые щёчки, красный ротик, золотые искорки) -> усиливаем насыщенность
    color_mask = alpha & (sat >= 35)
    if np.any(color_mask):
        c_rgb = res[color_mask, :3].astype(np.float32)
        mean_c = np.mean(c_rgb, axis=1, keepdims=True)
        boosted = np.clip(mean_c + (c_rgb - mean_c) * 1.45, 0, 255)
        # Квантуем цветные акценты по шагу 24 для чистоты палитры
        boosted = np.clip(np.round(boosted / 24.0) * 24.0, 0, 255).astype(np.uint8)
        res[color_mask, :3] = boosted

    return res


def extract_frames_and_durations(raw_bytes: bytes, is_video: bool):
    frames_rgba = []
    durations_ms = []

    if not is_video:
        im = Image.open(io.BytesIO(raw_bytes))
        for frame in ImageSequence.Iterator(im):
            dur = frame.info.get("duration", 100)
            if not dur or dur < 20:
                dur = 100
            rgba = np.array(frame.convert("RGBA"))
            rgba = remove_outer_black_background(rgba)
            frames_rgba.append(rgba)
            durations_ms.append(int(dur))
    else:
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = os.path.join(tmpdir, "input.mp4")
            with open(in_path, "wb") as f:
                f.write(raw_bytes)

            cap = cv2.VideoCapture(in_path)
            fps = cap.get(cv2.CAP_PROP_FPS)
            if not fps or fps <= 1 or fps > 120:
                fps = 15.0
            frame_dur = int(round(1000.0 / fps))

            raw_list = []
            while True:
                ret, bgr = cap.read()
                if not ret:
                    break
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                rgba = np.dstack([rgb, np.full((rgb.shape[0], rgb.shape[1]), 255, dtype=np.uint8)])
                rgba = remove_outer_black_background(rgba)
                raw_list.append(rgba)
            cap.release()

            # Склеиваем дублирующиеся соседние кадры, если MP4 был закодирован в 30/60 FPS из медленного GIF
            for rgba in raw_list:
                if not frames_rgba:
                    frames_rgba.append(rgba)
                    durations_ms.append(frame_dur)
                else:
                    diff = np.mean(np.abs(rgba[:, :, :3].astype(np.float32) - frames_rgba[-1][:, :, :3].astype(np.float32)))
                    if diff < 2.2:
                        durations_ms[-1] += frame_dur
                    else:
                        frames_rgba.append(rgba)
                        durations_ms.append(frame_dur)

    if len(frames_rgba) > 45:
        step = int(np.ceil(len(frames_rgba) / 45.0))
        new_f, new_d = [], []
        for i in range(0, len(frames_rgba), step):
            new_f.append(frames_rgba[i])
            new_d.append(sum(durations_ms[i:i + step]))
        frames_rgba, durations_ms = new_f, new_d

    return frames_rgba, durations_ms


def build_reference_style_tgs(frames_rgba: list, durations_ms: list, grid: int, black_thresh: int, add_outline: bool) -> tuple:
    cropped = crop_frames_to_content(frames_rgba)

    # Переводим длительности кадров в тики 60 FPS (максимум 180 тиков = 3.0 сек по правилам Telegram TGS)
    fr = 60
    ticks = [max(2, int(round(d * fr / 1000.0))) for d in durations_ms]
    total_ticks = sum(ticks)
    if total_ticks > 180:
        scale = 180.0 / total_ticks
        ticks = [max(2, int(round(t * scale))) for t in ticks]
        total_ticks = sum(ticks)
    if total_ticks < 6:
        ticks = [max(3, t) for t in ticks]
        total_ticks = sum(ticks)

    frame_starts = []
    cur = 0
    for t in ticks:
        frame_starts.append(cur)
        cur += t

    processed_grids = []
    for arr in cropped:
        sampled = sample_crisp_grid(arr, grid, add_outline)
        stylized = stylize_pixel_palette(sampled, black_thresh)
        processed_grids.append(stylized)

    num_frames = len(processed_grids)
    # Группируем координаты (x, y) по одинаковой временной последовательности (цвет, прозрачность)
    seq_groups = defaultdict(list)

    for y in range(grid):
        for x in range(grid):
            seq = []
            has_visible = False
            for f_idx in range(num_frames):
                r, g, b, a = processed_grids[f_idx][y, x]
                if a < 128:
                    seq.append((0, None))
                else:
                    has_visible = True
                    c_tuple = (round(int(r) / 255.0, 3), round(int(g) / 255.0, 3), round(int(b) / 255.0, 3), 1)
                    seq.append((100, c_tuple))
            if has_visible:
                seq_groups[tuple(seq)].append((x, y))

    shapes = []
    # Перекрытие граней 1.055 как в эталоне, чтобы между квадратами не было белых щелей
    pix_size = [1.055, 1.055]

    for seq, coords in seq_groups.items():
        # Объединяем горизонтальные соседние пиксели в одной строке для экономии веса
        by_row = defaultdict(list)
        for x, y in coords:
            by_row[y].append(x)

        rects = []
        for y, xs in by_row.items():
            xs.sort()
            start_x = xs[0]
            prev_x = xs[0]
            for x in xs[1:]:
                if x == prev_x + 1:
                    prev_x = x
                else:
                    w_run = prev_x - start_x + 1
                    rects.append((start_x + w_run / 2.0, y + 0.5, w_run + 0.055, 1.055))
                    start_x = x
                    prev_x = x
            w_run = prev_x - start_x + 1
            rects.append((start_x + w_run / 2.0, y + 0.5, w_run + 0.055, 1.055))

        group_items = []
        for cx, cy, rw, rh in rects:
            group_items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [round(rw, 3), round(rh, 3)]},
                "p": {"a": 0, "k": [round(cx, 3), round(cy, 3)]},
                "r": {"a": 0, "k": 0}
            })

        # Формируем ключевые кадры цвета ("h": 1) и прозрачности ("h": 1) как в эталоне
        c_keyframes = []
        o_keyframes = []
        last_c = None
        last_o = None
        first_visible_c = next((c for o, c in seq if c is not None), (0.0, 0.0, 0.0, 1))

        for f_idx, (o_val, c_val) in enumerate(seq):
            t_tick = frame_starts[f_idx]
            cur_c = c_val if c_val is not None else (last_c if last_c is not None else first_visible_c)
            if cur_c != last_c:
                c_keyframes.append({"t": t_tick, "s": list(cur_c), "h": 1})
                last_c = cur_c
            if o_val != last_o:
                o_keyframes.append({"t": t_tick, "s": [o_val], "h": 1})
                last_o = o_val

        if len(c_keyframes) <= 1:
            c_prop = {"a": 0, "k": list(first_visible_c)}
        else:
            c_prop = {"a": 1, "k": c_keyframes}

        if len(o_keyframes) <= 1:
            o_prop = {"a": 0, "k": o_keyframes[0]["s"][0]}
        else:
            o_prop = {"a": 1, "k": o_keyframes}

        group_items.append({
            "ty": "fl",
            "c": c_prop,
            "o": o_prop,
            "r": 1
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100}
        })

        shapes.append({
            "ty": "gr",
            "it": group_items
        })

    scale_pct = round(512.0 / grid * 100.0, 2)
    lottie_dict = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": fr,
        "ip": 0,
        "op": total_ticks,
        "w": 512,
        "h": 512,
        "nm": "PixelTGS",
        "ddd": 0,
        "assets": [
            {
                "id": "comp_px",
                "nm": "comp_px",
                "fr": fr,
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
                            "s": {"a": 0, "k": [100, 100, 100]}
                        },
                        "ao": 0,
                        "shapes": shapes,
                        "ip": 0,
                        "op": total_ticks,
                        "st": 0,
                        "bm": 0
                    }
                ]
            }
        ],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 0,
                "nm": "comp_px",
                "refId": "comp_px",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [scale_pct, scale_pct, 100]}
                },
                "ao": 0,
                "w": grid,
                "h": grid,
                "ip": 0,
                "op": total_ticks,
                "st": 0,
                "bm": 0
            }
        ],
        "markers": []
    }

    raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
    tgs_bytes = gzip.compress(raw_json, compresslevel=9)
    duration_sec = round(total_ticks / fr, 2)
    return tgs_bytes, duration_sec, num_frames


async def process_and_send(chat_id: int, user_id: int, status_msg: Message = None):
    if user_id not in USER_MEDIA_CACHE:
        if status_msg:
            await status_msg.edit_text("Сначала отправьте GIF или анимацию.")
        return

    raw_bytes, is_video = USER_MEDIA_CACHE[user_id]
    settings = get_user_settings(user_id)

    try:
        frames_rgba, durations_ms = await asyncio.to_thread(extract_frames_and_durations, raw_bytes, is_video)
        if not frames_rgba:
            if status_msg:
                await status_msg.edit_text("Не удалось извлечь кадры из файла.")
            return

        grid = settings["grid"]
        tgs_bytes, dur_sec, n_frames = await asyncio.to_thread(
            build_reference_style_tgs,
            frames_rgba,
            durations_ms,
            grid,
            settings["black_thresh"],
            settings["outline"]
        )

        # Если вдруг размер превысил 62 КБ, аккуратно снижаем сетку на 1 шаг
        while len(tgs_bytes) > 62 * 1024 and grid > 16:
            grid -= 4
            tgs_bytes, dur_sec, n_frames = await asyncio.to_thread(
                build_reference_style_tgs,
                frames_rgba,
                durations_ms,
                grid,
                settings["black_thresh"],
                settings["outline"]
            )

        kb_size = round(len(tgs_bytes) / 1024.0, 1)
        caption = (
            f"Готово! Пиксель-арт {grid}x{grid} | {n_frames} кадр. ({dur_sec} сек) | {kb_size} КБ"
        )

        if status_msg:
            await status_msg.delete()

        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            reply_markup=build_keyboard(settings)
        )
        await bot.send_sticker(
            chat_id=chat_id,
            sticker=BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        )
    except Exception as e:
        logger.exception("Conversion error")
        if status_msg:
            await status_msg.edit_text(f"Ошибка при обработке: {e}")


@dp.message(CommandStart())
async def cmd_start(message: Message):
    text = (
        "Привет! Отправь мне GIF (из галереи или как файл), и я сделаю чёткий "
        "анимированный пиксель-арт стикер .TGS с прозрачным фоном и чёрной обводкой."
    )
    await message.answer(text)


@dp.message(F.animation | F.document)
async def handle_media(message: Message):
    file_id = None
    is_video = False

    if message.animation:
        file_id = message.animation.file_id
        is_video = True
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or fname.endswith(".gif"):
            file_id = message.document.file_id
            is_video = False
        elif "mp4" in mime or "webm" in mime or fname.endswith(".mp4"):
            file_id = message.document.file_id
            is_video = True

    if not file_id:
        await message.answer("Отправь GIF-анимацию или MP4-файл.")
        return

    status = await message.answer("Обрабатываю пиксели и контур...")
    file_info = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file_info.file_path, destination=buf)

    USER_MEDIA_CACHE[message.from_user.id] = (buf.getvalue(), is_video)
    await process_and_send(message.chat.id, message.from_user.id, status)


@dp.callback_query(F.data.startswith("set_grid_"))
async def cb_set_grid(call: CallbackQuery):
    val = int(call.data.split("_")[-1])
    settings = get_user_settings(call.from_user.id)
    settings["grid"] = val
    await call.answer(f"Сетка {val}x{val}")
    status = await call.message.answer("Пересобираю с новой сеткой...")
    await process_and_send(call.message.chat.id, call.from_user.id, status)


@dp.callback_query(F.data.startswith("set_bt_"))
async def cb_set_bt(call: CallbackQuery):
    val = int(call.data.split("_")[-1])
    settings = get_user_settings(call.from_user.id)
    settings["black_thresh"] = val
    await call.answer("Обновляю контраст...")
    status = await call.message.answer("Пересобираю контраст...")
    await process_and_send(call.message.chat.id, call.from_user.id, status)


@dp.callback_query(F.data == "toggle_outline")
async def cb_toggle_outline(call: CallbackQuery):
    settings = get_user_settings(call.from_user.id)
    settings["outline"] = not settings["outline"]
    state_str = "включена" if settings["outline"] else "выключена"
    await call.answer(f"Обводка {state_str}")
    status = await call.message.answer("Пересобираю контур...")
    await process_and_send(call.message.chat.id, call.from_user.id, status)


async def health_check(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.sleep(2)
    while True:
        try:
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        except Exception as e:
            logger.error(f"Polling error: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
