import os
import io
import gzip
import json
import asyncio
import logging
import numpy as np
import cv2
from PIL import Image, ImageEnhance, ImageOps
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message,
    CallbackQuery,
    BufferedInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.filters import CommandStart

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

USER_CACHE = {}
USER_SETTINGS = {}

DEFAULT_SETTINGS = {
    "mode": "pixel",      # "pixel" или "smooth"
    "contrast": "high",   # "high" или "normal"
    "grid": 28,           # 16, 24, 28, 36
}


def get_settings(user_id: int) -> dict:
    if user_id not in USER_SETTINGS:
        USER_SETTINGS[user_id] = DEFAULT_SETTINGS.copy()
    return USER_SETTINGS[user_id]


def build_keyboard(settings: dict) -> InlineKeyboardMarkup:
    is_pixel = settings["mode"] == "pixel"
    is_high = settings["contrast"] == "high"
    grid = settings["grid"]

    rows = [
        [
            InlineKeyboardButton(
                text=("✅ Пиксель-арт" if is_pixel else "Пиксель-арт"),
                callback_data="set_mode:pixel",
            ),
            InlineKeyboardButton(
                text=("✅ Плавный" if not is_pixel else "Плавный"),
                callback_data="set_mode:smooth",
            ),
        ],
        [
            InlineKeyboardButton(
                text=("✅ Обычный контр." if not is_high else "Обычный контр."),
                callback_data="set_contrast:normal",
            ),
            InlineKeyboardButton(
                text=("✅ Высокий контр." if is_high else "Высокий контр."),
                callback_data="set_contrast:high",
            ),
        ],
    ]

    if is_pixel:
        grid_row = []
        for g in [16, 24, 28, 36]:
            label = f"✅ {g}x{g}" if grid == g else f"{g}x{g}"
            grid_row.append(
                InlineKeyboardButton(text=label, callback_data=f"set_grid:{g}")
            )
        rows.append(grid_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def extract_frames(file_bytes: bytes, is_video: bool = False):
    frames = []
    durations = []

    if is_video:
        tmp_path = "/tmp/input_anim.mp4"
        with open(tmp_path, "wb") as f:
            f.write(file_bytes)
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0 or fps > 120:
            fps = 15.0
        frame_dur = int(round(1000.0 / fps))

        while True:
            ret, frame_bgr = cap.read()
            if not ret:
                break
            frame_rgba = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGBA)
            frames.append(Image.fromarray(frame_rgba))
            durations.append(frame_dur)
        cap.release()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    else:
        im = Image.open(io.BytesIO(file_bytes))
        try:
            while True:
                dur = im.info.get("duration", 100)
                if dur <= 0:
                    dur = 100
                rgba = im.convert("RGBA")
                frames.append(rgba)
                durations.append(int(dur))
                im.seek(im.tell() + 1)
        except EOFError:
            pass

    if not frames:
        return [], []

    # Ограничиваем до 30 кадров для стабильности и укладки в 64 КБ
    if len(frames) > 30:
        step = len(frames) / 30.0
        new_frames = []
        new_durations = []
        for i in range(30):
            idx = int(i * step)
            next_idx = int((i + 1) * step)
            new_frames.append(frames[idx])
            new_durations.append(sum(durations[idx:max(idx + 1, next_idx)]))
        frames, durations = new_frames, new_durations

    return frames, durations


def remove_outer_black_background(img_rgba: Image.Image) -> Image.Image:
    arr = np.array(img_rgba)
    alpha = arr[:, :, 3]

    # Если уже есть прозрачный фон (хотя бы 10% прозрачных пикселей), не трогаем
    if np.mean(alpha < 128) > 0.10:
        return img_rgba

    h, w = arr.shape[:2]
    rgb = arr[:, :, :3]
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    # Проверяем углы: если фон тёмный (после пережатия GIF в MP4 Телеграмом)
    corners = [gray[0, 0], gray[0, w - 1], gray[h - 1, 0], gray[h - 1, w - 1]]
    if np.mean(corners) > 55:
        return img_rgba

    # Заливка floodFill только от внешних границ, чтобы не задеть глаза/контур внутри
    mask = np.zeros((h + 2, w + 2), np.uint8)
    visited = np.zeros((h, w), np.uint8)

    tolerance = 42
    seeds = []
    for x in range(w):
        seeds.append((x, 0))
        seeds.append((x, h - 1))
    for y in range(h):
        seeds.append((0, y))
        seeds.append((w - 1, y))

    for sx, sy in seeds:
        if gray[sy, sx] <= 55 and visited[sy, sx] == 0:
            ff_mask = np.zeros((h + 2, w + 2), np.uint8)
            cv2.floodFill(
                gray.copy(),
                ff_mask,
                (sx, sy),
                255,
                loDiff=tolerance,
                upDiff=tolerance,
                flags=4 | (255 << 8) | cv2.FLOODFILL_MASK_ONLY,
            )
            region = ff_mask[1:-1, 1:-1] > 0
            visited[region] = 255

    # Если вырезалось больше 95% кадра — отменяем, чтобы не получить пустой стикер
    if np.mean(visited > 0) > 0.95:
        return img_rgba

    out = arr.copy()
    out[visited > 0, 3] = 0
    return Image.fromarray(out)


def crop_to_content(frames: list[Image.Image]) -> list[Image.Image]:
    bbox = None
    for f in frames:
        b = f.getbbox()
        if b:
            if bbox is None:
                bbox = list(b)
            else:
                bbox[0] = min(bbox[0], b[0])
                bbox[1] = min(bbox[1], b[1])
                bbox[2] = max(bbox[2], b[2])
                bbox[3] = max(bbox[3], b[3])

    if not bbox:
        return frames

    # Делаем квадратный кроп с небольшим отступом
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    side = max(w, h)
    pad = int(side * 0.06)
    cx = (bbox[0] + bbox[2]) // 2
    cy = (bbox[1] + bbox[3]) // 2
    half = side // 2 + pad

    res = []
    for f in frames:
        canvas = Image.new("RGBA", (half * 2, half * 2), (0, 0, 0, 0))
        paste_x = half - cx
        paste_y = half - cy
        canvas.paste(f, (paste_x, paste_y))
        res.append(canvas)
    return res


def apply_contrast(img_rgba: Image.Image, contrast_mode: str) -> Image.Image:
    r, g, b, a = img_rgba.split()
    rgb = Image.merge("RGB", (r, g, b))
    if contrast_mode == "high":
        rgb = ImageEnhance.Contrast(rgb).enhance(1.55)
        rgb = ImageEnhance.Color(rgb).enhance(1.30)
        rgb = ImageEnhance.Sharpness(rgb).enhance(1.40)
    else:
        rgb = ImageEnhance.Contrast(rgb).enhance(1.12)
        rgb = ImageEnhance.Color(rgb).enhance(1.10)
    r2, g2, b2 = rgb.split()
    return Image.merge("RGBA", (r2, g2, b2, a))


def quantize_rgba(img_rgba: Image.Image, num_colors: int) -> np.ndarray:
    arr = np.array(img_rgba)
    alpha = arr[:, :, 3]
    mask = alpha >= 100

    out = np.zeros_like(arr)
    if not np.any(mask):
        return out

    rgb_valid = arr[mask][:, :3]
    pil_strip = Image.fromarray(rgb_valid.reshape(1, -1, 3), mode="RGB")
    quantized = pil_strip.quantize(colors=num_colors, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette()
    indices = np.array(quantized).flatten()

    colors = np.zeros((len(indices), 3), dtype=np.uint8)
    for idx in np.unique(indices):
        colors[indices == idx] = [
            palette[idx * 3],
            palette[idx * 3 + 1],
            palette[idx * 3 + 2],
        ]

    out[mask, :3] = colors
    out[mask, 3] = 255
    return out


def build_pixel_shapes(rgba_arr: np.ndarray, canvas_size: int = 512) -> list:
    h, w = rgba_arr.shape[:2]
    cell_w = canvas_size / w
    cell_h = canvas_size / h
    overlap = 0.35

    visited = np.zeros((h, w), dtype=bool)
    color_rects = {}

    for y in range(h):
        for x in range(w):
            if visited[y, x] or rgba_arr[y, x, 3] < 128:
                continue
            r, g, b = int(rgba_arr[y, x, 0]), int(rgba_arr[y, x, 1]), int(rgba_arr[y, x, 2])
            color_key = (r, g, b)

            # Расширяем прямоугольник вправо
            rw = 1
            while (
                x + rw < w
                and not visited[y, x + rw]
                and rgba_arr[y, x + rw, 3] >= 128
                and tuple(rgba_arr[y, x + rw, :3]) == color_key
            ):
                rw += 1

            # Расширяем прямоугольник вниз
            rh = 1
            while y + rh < h:
                ok = True
                for dx in range(rw):
                    if (
                        visited[y + rh, x + dx]
                        or rgba_arr[y + rh, x + dx, 3] < 128
                        or tuple(rgba_arr[y + rh, x + dx, :3]) != color_key
                    ):
                        ok = False
                        break
                if ok:
                    rh += 1
                else:
                    break

            visited[y : y + rh, x : x + rw] = True

            rect_w = round(rw * cell_w + overlap, 2)
            rect_h = round(rh * cell_h + overlap, 2)
            cx = round((x + rw / 2.0) * cell_w, 2)
            cy = round((y + rh / 2.0) * cell_h, 2)

            if color_key not in color_rects:
                color_rects[color_key] = []
            color_rects[color_key].append((cx, cy, rect_w, rect_h))

    # Важно: в Lottie внутри одной группы ("ty": "gr") элементы рендерятся снизу вверх,
    # поэтому заливка ("ty": "fl") ОБЯЗАТЕЛЬНО должна идти ПОСЛЕ прямоугольников ("ty": "rc")!
    shapes = []
    for (r, g, b), rects in color_rects.items():
        items = []
        for cx, cy, rw, rh in rects:
            items.append(
                {
                    "ty": "rc",
                    "p": {"a": 0, "k": [cx, cy]},
                    "s": {"a": 0, "k": [rw, rh]},
                    "r": {"a": 0, "k": 0},
                }
            )
        items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
            }
        )
        items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shapes.append({"ty": "gr", "it": items})

    return shapes


def build_smooth_shapes(rgba_arr: np.ndarray, canvas_size: int = 512) -> list:
    h, w = rgba_arr.shape[:2]
    scale = canvas_size / float(w)
    alpha_mask = (rgba_arr[:, :, 3] >= 128).astype(np.uint8) * 255

    # Собираем уникальные цвета
    valid = rgba_arr[alpha_mask > 0][:, :3]
    if len(valid) == 0:
        return []
    unique_colors = np.unique(valid, axis=0)

    shapes = []
    # Сначала рисуем силуэт (общую подложку), чтобы не было дыр между цветами
    contours, _ = cv2.findContours(alpha_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if contours:
        main_cnt = max(contours, key=cv2.contourArea)
        eps = 0.008 * cv2.arcLength(main_cnt, True)
        approx = cv2.approxPolyDP(main_cnt, eps, True)
        if len(approx) >= 3:
            pts = [[round(float(p[0][0]) * scale, 1), round(float(p[0][1]) * scale, 1)] for p in approx]
            # Берём средний цвет края для подложки
            edge_color = np.median(valid, axis=0)
            shapes.append(
                {
                    "ty": "gr",
                    "it": [
                        {
                            "ty": "sh",
                            "ks": {"a": 0, "k": {"i": [[0, 0]] * len(pts), "o": [[0, 0]] * len(pts), "v": pts, "c": True}},
                        },
                        {
                            "ty": "fl",
                            "c": {
                                "a": 0,
                                "k": [
                                    round(float(edge_color[0]) / 255.0, 3),
                                    round(float(edge_color[1]) / 255.0, 3),
                                    round(float(edge_color[2]) / 255.0, 3),
                                    1,
                                ],
                            },
                            "o": {"a": 0, "k": 100},
                            "r": 1,
                        },
                        {
                            "ty": "tr",
                            "p": {"a": 0, "k": [0, 0]},
                            "a": {"a": 0, "k": [0, 0]},
                            "s": {"a": 0, "k": [100, 100]},
                            "r": {"a": 0, "k": 0},
                            "o": {"a": 0, "k": 100},
                        },
                    ],
                }
            )

    # Сортируем цвета от самых больших площадей к мелким деталям (глаза, рот поверх)
    color_layers = []
    for col in unique_colors:
        cmask = (
            (rgba_arr[:, :, 0] == col[0])
            & (rgba_arr[:, :, 1] == col[1])
            & (rgba_arr[:, :, 2] == col[2])
            & (alpha_mask > 0)
        ).astype(np.uint8) * 255
        area = int(np.sum(cmask > 0))
        color_layers.append((area, col, cmask))

    color_layers.sort(key=lambda x: x[0], reverse=True)

    for _, col, cmask in color_layers:
        cnts, _ = cv2.findContours(cmask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        path_items = []
        for cnt in cnts:
            if cv2.contourArea(cnt) < 2.0:
                continue
            eps = 0.012 * cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, eps, True)
            if len(approx) < 3:
                continue
            pts = [[round(float(p[0][0]) * scale, 1), round(float(p[0][1]) * scale, 1)] for p in approx]
            path_items.append(
                {
                    "ty": "sh",
                    "ks": {"a": 0, "k": {"i": [[0, 0]] * len(pts), "o": [[0, 0]] * len(pts), "v": pts, "c": True}},
                }
            )
        if path_items:
            path_items.append(
                {
                    "ty": "fl",
                    "c": {
                        "a": 0,
                        "k": [round(int(col[0]) / 255.0, 3), round(int(col[1]) / 255.0, 3), round(int(col[2]) / 255.0, 3), 1],
                    },
                    "o": {"a": 0, "k": 100},
                    "r": 1,
                }
            )
            path_items.append(
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                }
            )
            shapes.append({"ty": "gr", "it": path_items})

    return shapes


def compile_tgs(frames: list[Image.Image], durations: list[int], settings: dict) -> tuple[bytes, str]:
    fps = 60
    clean_frames = [remove_outer_black_background(f) for f in frames]
    clean_frames = crop_to_content(clean_frames)

    mode = settings["mode"]
    contrast = settings["contrast"]
    target_grid = settings["grid"]

    if mode == "pixel":
        attempts = [
            (target_grid, 16),
            (target_grid, 12),
            (max(16, target_grid - 8), 12),
            (16, 8),
        ]
    else:
        attempts = [
            (128, 14),
            (96, 10),
            (72, 8),
        ]

    best_tgs = None
    best_info = ""

    for size_px, num_colors in attempts:
        layers = []
        current_tick = 0

        for idx, (frame, dur_ms) in enumerate(zip(clean_frames, durations)):
            ticks = max(1, int(round((dur_ms / 1000.0) * fps)))
            ip = current_tick
            op = current_tick + ticks
            current_tick = op

            styled = apply_contrast(frame, contrast)
            resample_method = Image.Resampling.NEAREST if mode == "pixel" else Image.Resampling.LANCZOS
            small = styled.resize((size_px, size_px), resample_method)
            q_arr = quantize_rgba(small, num_colors)

            if mode == "pixel":
                shapes = build_pixel_shapes(q_arr, 512)
            else:
                shapes = build_smooth_shapes(q_arr, 512)

            layers.append(
                {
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
                        "s": {"a": 0, "k": [100, 100, 100]},
                    },
                    "ao": 0,
                    "shapes": shapes,
                    "ip": ip,
                    "op": op,
                    "st": ip,
                    "bm": 0,
                }
            )

        total_ticks = max(1, current_tick)
        # Ограничение Telegram TGS: максимум 180 кадров (3 секунды при 60 FPS)
        if total_ticks > 180:
            scale_t = 180.0 / total_ticks
            for lyr in layers:
                lyr["ip"] = int(round(lyr["ip"] * scale_t))
                lyr["op"] = max(lyr["ip"] + 1, int(round(lyr["op"] * scale_t)))
                lyr["st"] = lyr["ip"]
            total_ticks = max(lyr["op"] for lyr in layers)

        lottie_dict = {
            "v": "5.5.2",
            "fr": fps,
            "ip": 0,
            "op": total_ticks,
            "w": 512,
            "h": 512,
            "nm": "tgs_sticker",
            "ddd": 0,
            "assets": [],
            "layers": layers,
        }

        raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
        tgs_bytes = gzip.compress(raw_json, compresslevel=9)

        sec = round(total_ticks / float(fps), 1)
        kb = round(len(tgs_bytes) / 1024.0, 1)
        mode_name = f"Пиксель-арт {size_px}x{size_px}" if mode == "pixel" else f"Плавный {size_px}px"
        c_name = "Высокий контраст" if contrast == "high" else "Обычный контраст"
        info = f"Готово! {mode_name}, {num_colors} цв. | {len(clean_frames)} кадр. ({sec} сек) | {kb} КБ | {c_name}"

        best_tgs = tgs_bytes
        best_info = info

        # Держим вес строго до 58 КБ, чтобы Telegram всегда отображал стикер, а не файл
        if len(tgs_bytes) <= 58 * 1024:
            break

    return best_tgs, best_info


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Отправьте GIF-анимацию (из галереи или как файл), и я конвертирую её в векторный стикер .TGS с прозрачным фоном."
    )


@dp.message(F.animation | F.document)
async def handle_animation(message: Message):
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
            await message.answer("Пожалуйста, отправьте файл в формате GIF или MP4.")
            return

    status_msg = await message.answer("Обрабатываю анимацию...")
    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, buf)
    file_bytes = buf.getvalue()

    USER_CACHE[message.from_user.id] = (file_bytes, is_video)
    settings = get_settings(message.from_user.id)

    frames, durations = await asyncio.to_thread(extract_frames, file_bytes, is_video)
    if not frames:
        await status_msg.edit_text("Не удалось прочитать кадры из файла.")
        return

    tgs_bytes, info_text = await asyncio.to_thread(compile_tgs, frames, durations, settings)
    await status_msg.edit_text(info_text, reply_markup=build_keyboard(settings))

    sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
    await message.answer_sticker(sticker_file)


@dp.callback_query(F.data.startswith("set_"))
async def handle_settings_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    if user_id not in USER_CACHE:
        await callback.answer("Отправьте GIF заново, чтобы применить настройки.", show_alert=True)
        return

    action, val = callback.data.split(":", 1)
    settings = get_settings(user_id)

    if action == "set_mode":
        settings["mode"] = val
    elif action == "set_contrast":
        settings["contrast"] = val
    elif action == "set_grid":
        settings["grid"] = int(val)

    await callback.answer("Пересобираю стикер...")
    file_bytes, is_video = USER_CACHE[user_id]
    frames, durations = await asyncio.to_thread(extract_frames, file_bytes, is_video)
    tgs_bytes, info_text = await asyncio.to_thread(compile_tgs, frames, durations, settings)

    await callback.message.edit_text(info_text, reply_markup=build_keyboard(settings))
    sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
    await callback.message.answer_sticker(sticker_file)


async def health_check(request):
    return web.Response(text="Bot is running")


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
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
