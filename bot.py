import asyncio
import gzip
import io
import json
import logging
import os
import sys
import numpy as np
import cv2
from aiohttp import web
from PIL import Image, ImageSequence

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.exceptions import TelegramConflictError

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
MAX_TGS_BYTES = 64 * 1024

logging.basicConfig(level=logging.INFO, stream=sys.stdout)
logger = logging.getLogger("tgs_bot")

user_modes = {}


def get_mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    pixel_label = "✅ Пиксель-арт (Чёткий)" if current_mode == "pixel" else "Пиксель-арт (Чёткий)"
    smooth_label = "✅ Плавный (Вектор)" if current_mode == "smooth" else "Плавный (Вектор)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=pixel_label, callback_data="mode:pixel"),
                InlineKeyboardButton(text=smooth_label, callback_data="mode:smooth"),
            ]
        ]
    )


def remove_outer_black_background(rgba: np.ndarray) -> np.ndarray:
    """
    Удаляет ТОЛЬКО внешний чёрный фон с помощью заливки от границ кадра (floodFill).
    Чёрные глаза, рот и контуры внутри персонажа остаются нетронутыми.
    """
    alpha = rgba[:, :, 3]
    if np.any(alpha < 250):
        return rgba

    rgb = rgba[:, :, :3].copy()
    h, w = rgb.shape[:2]

    # Переводим в оттенки серого для поиска тёмного фона
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    # Проверяем, действительно ли углы кадра тёмные (фон от Telegram MP4)
    corners = [gray[0, 0], gray[0, w - 1], gray[h - 1, 0], gray[h - 1, w - 1]]
    if sum(1 for c in corners if c < 35) < 2:
        return rgba

    # Маска для floodFill должна быть на 2 пикселя больше изображения
    ff_mask = np.zeros((h + 2, w + 2), np.uint8)
    # Заливаем только пиксели яркости <= 32, связанные с краями кадра
    dark_binary = (gray <= 32).astype(np.uint8) * 255

    # Запускаем floodFill со всех граничных тёмных пикселей
    for x in range(w):
        if dark_binary[0, x] == 255 and ff_mask[1, x + 1] == 0:
            cv2.floodFill(dark_binary, ff_mask, (x, 0), 128, loDiff=0, upDiff=0, flags=4)
        if dark_binary[h - 1, x] == 255 and ff_mask[h, x + 1] == 0:
            cv2.floodFill(dark_binary, ff_mask, (x, h - 1), 128, loDiff=0, upDiff=0, flags=4)

    for y in range(h):
        if dark_binary[y, 0] == 255 and ff_mask[y + 1, 1] == 0:
            cv2.floodFill(dark_binary, ff_mask, (0, y), 128, loDiff=0, upDiff=0, flags=4)
        if dark_binary[y, w - 1] == 255 and ff_mask[y + 1, w] == 0:
            cv2.floodFill(dark_binary, ff_mask, (w - 1, y), 128, loDiff=0, upDiff=0, flags=4)

    # bg_mask == True только для внешнего фона (значение 128 после floodFill)
    bg_mask = (dark_binary == 128)

    # Убираем 1-пиксельный тёмный ореол сжатия MP4 строго на границе с внешним фоном
    dilated_bg = cv2.dilate(bg_mask.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=1) > 0
    halo_mask = dilated_bg & (~bg_mask) & (gray < 55)

    out = rgba.copy()
    out[bg_mask, 3] = 0
    out[halo_mask, 3] = 0
    return out


def extract_frames_and_durations(file_bytes: bytes, is_mp4: bool):
    frames = []
    durations_ms = []

    if is_mp4:
        tmp_path = "/tmp/input_anim.mp4"
        with open(tmp_path, "wb") as f:
            f.write(file_bytes)
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
        if fps <= 0 or fps > 60:
            fps = 15.0
        frame_dur = 1000.0 / fps
        while True:
            ret, bgr = cap.read()
            if not ret:
                break
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            rgba = np.dstack([rgb, np.full((rgb.shape[0], rgb.shape[1]), 255, dtype=np.uint8)])
            rgba = remove_outer_black_background(rgba)
            frames.append(Image.fromarray(rgba, "RGBA"))
            durations_ms.append(frame_dur)
        cap.release()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    else:
        im = Image.open(io.BytesIO(file_bytes))
        for frame in ImageSequence.Iterator(im):
            dur = frame.info.get("duration", 100)
            if dur <= 10:
                dur = 100
            rgba = np.array(frame.convert("RGBA"))
            rgba = remove_outer_black_background(rgba)
            frames.append(Image.fromarray(rgba, "RGBA"))
            durations_ms.append(float(dur))

    return frames, durations_ms


def normalize_timeline(frames, durations_ms, max_frames=36):
    if not frames:
        return [], [], 30

    total_ms = sum(durations_ms)
    # Ограничиваем длительность 3.0 сек (стандарт Telegram для стикеров)
    if total_ms > 3000.0:
        scale = 3000.0 / total_ms
        durations_ms = [d * scale for d in durations_ms]
        total_ms = 3000.0

    # Если кадров слишком много, объединяем соседние с суммированием длительности
    while len(frames) > max_frames:
        new_f = []
        new_d = []
        for i in range(0, len(frames), 2):
            if i + 1 < len(frames):
                new_f.append(frames[i])
                new_d.append(durations_ms[i] + durations_ms[i + 1])
            else:
                new_f.append(frames[i])
                new_d.append(durations_ms[i])
        frames, durations_ms = new_f, new_d

    fps = 60
    tick_ms = 1000.0 / fps
    frame_ticks = []
    acc = 0.0
    for d in durations_ms:
        start_t = int(round(acc / tick_ms))
        acc += d
        end_t = int(round(acc / tick_ms))
        if end_t <= start_t:
            end_t = start_t + 1
        frame_ticks.append((start_t, end_t))

    total_ticks = frame_ticks[-1][1]
    return frames, frame_ticks, fps, total_ticks


def quantize_image_clean(rgba: np.ndarray, num_colors: int) -> np.ndarray:
    """
    Чистая квантизация цветов через PIL MEDIANCUT + сохранение чистых тёмных контуров.
    """
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]
    opaque_mask = alpha >= 128

    if not np.any(opaque_mask):
        return np.zeros((h, w, 4), dtype=np.uint8)

    rgb = rgba[:, :, :3].copy()

    # Выделяем тёмные линии/глаза, чтобы квантизация не размыла их в серый
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    dark_features = opaque_mask & (gray < 65)

    # K-Means только по непрозрачным пикселям
    pts = rgb[opaque_mask].reshape(-1, 3).astype(np.float32)
    k = min(num_colors, len(np.unique(pts, axis=0)))
    if k < 1:
        k = 1

    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 15, 1.0)
    _, labels, centers = cv2.kmeans(pts, k, None, criteria, 2, cv2.KMEANS_PP_CENTERS)
    centers = np.uint8(centers)

    # Привязываем очень тёмные центры к чисто-чёрному/тёмно-графитовому для контраста
    for idx in range(len(centers)):
        if np.mean(centers[idx]) < 55:
            centers[idx] = [20, 20, 24]
        elif np.mean(centers[idx]) > 235:
            centers[idx] = [255, 255, 255]

    quant_rgb = np.zeros_like(rgb)
    quant_rgb[opaque_mask] = centers[labels.flatten()]
    if np.any(dark_features):
        quant_rgb[dark_features] = [20, 20, 24]

    out = np.zeros((h, w, 4), dtype=np.uint8)
    out[:, :, :3] = quant_rgb
    out[:, :, 3] = np.where(opaque_mask, 255, 0)
    return out


def detect_pixel_grid_size(rgba: np.ndarray) -> int:
    """
    Определяет реальный размер пикселя в пиксель-арте по автокорреляции градиентов.
    """
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY).astype(np.float32)
    alpha = rgba[:, :, 3] > 128
    if np.sum(alpha) < 16:
        return 32

    ys, xs = np.where(alpha)
    crop = gray[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    ch, cw = crop.shape
    if ch < 8 or cw < 8:
        return max(ch, cw)

    dx = np.mean(np.abs(np.diff(crop, axis=1)), axis=0)
    best_step = 1
    best_score = 0.0

    for step in range(2, max(3, cw // 8)):
        # Ищем периодичность скачков яркости с шагом step
        peaks = [np.mean(dx[offset::step]) for offset in range(step)]
        score = max(peaks) - np.median(peaks)
        if score > best_score:
            best_score = score
            best_step = step

    grid_dim = int(round(max(rgba.shape[0], rgba.shape[1]) / max(1, best_step)))
    return int(np.clip(grid_dim, 16, 64))


def build_pixel_shapes(rgba: np.ndarray, grid_size: int, num_colors: int):
    pil_im = Image.fromarray(rgba, "RGBA")
    # Используем BOX-усреднение для снятия мыла апскейла, затем NEAREST
    small = pil_im.resize((grid_size, grid_size), Image.Resampling.BOX)
    arr = np.array(small)
    q = quantize_image_clean(arr, num_colors)

    scale = 512.0 / grid_size
    alpha = q[:, :, 3] >= 128
    rgb = q[:, :, :3]

    # Группируем по цветам, сортируем от больших пятен к мелким деталям
    unique_colors, counts = np.unique(rgb[alpha], axis=0, return_counts=True)
    order = np.argsort(-counts)

    shapes = []
    for idx in order:
        color = unique_colors[idx]
        mask = alpha & np.all(rgb == color, axis=2)
        visited = np.zeros_like(mask, dtype=bool)
        hex_color = [round(float(c) / 255.0, 3) for c in color] + [1.0]

        rects = []
        for y in range(grid_size):
            x = 0
            while x < grid_size:
                if mask[y, x] and not visited[y, x]:
                    # Расширяем по ширине
                    w_rect = 1
                    while x + w_rect < grid_size and mask[y, x + w_rect] and not visited[y, x + w_rect]:
                        w_rect += 1
                    # Расширяем по высоте
                    h_rect = 1
                    while y + h_rect < grid_size:
                        if np.all(mask[y + h_rect, x:x + w_rect]) and not np.any(visited[y + h_rect, x:x + w_rect]):
                            h_rect += 1
                        else:
                            break
                    visited[y:y + h_rect, x:x + w_rect] = True

                    # Небольшое перекрытие 0.35 px убирает щели антиалиасинга между квадратами
                    rx = round((x + w_rect / 2.0) * scale, 2)
                    ry = round((y + h_rect / 2.0) * scale, 2)
                    rw = round(w_rect * scale + 0.35, 2)
                    rh = round(h_rect * scale + 0.35, 2)
                    rects.append(
                        {
                            "ty": "rc",
                            "d": 1,
                            "s": {"a": 0, "k": [rw, rh]},
                            "p": {"a": 0, "k": [rx, ry]},
                            "r": {"a": 0, "k": 0},
                        }
                    )
                    x += w_rect
                else:
                    x += 1

        if rects:
            group_items = rects + [
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": hex_color},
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
            ]
            shapes.append({"ty": "gr", "it": group_items})

    return shapes


def build_smooth_shapes(rgba: np.ndarray, res: int, num_colors: int, eps_factor: float):
    pil_im = Image.fromarray(rgba, "RGBA").resize((res, res), Image.Resampling.LANCZOS)
    arr = np.array(pil_im)
    q = quantize_image_clean(arr, num_colors)

    scale = 512.0 / res
    alpha = q[:, :, 3] >= 128
    rgb = q[:, :, :3]

    unique_colors, counts = np.unique(rgb[alpha], axis=0, return_counts=True)
    # Рисуем от самых крупных цветовых зон к самым мелким (глаза, блики, контуры поверх тела)
    order = np.argsort(-counts)

    shapes = []
    for idx in order:
        color = unique_colors[idx]
        mask = (alpha & np.all(rgb == color, axis=2)).astype(np.uint8) * 255
        # Лёгкое морфологическое сглаживание убирает лесенку пикселей
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))

        contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue

        hex_color = [round(float(c) / 255.0, 3) for c in color] + [1.0]
        paths = []

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 2.0:
                continue
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, eps_factor * peri, True)
            if len(approx) < 3:
                continue

            pts = approx.reshape(-1, 2).astype(np.float32) * scale
            n = len(pts)
            verts = []
            in_t = []
            out_t = []

            for i in range(n):
                p_prev = pts[(i - 1) % n]
                p_curr = pts[i]
                p_next = pts[(i + 1) % n]

                # Мягкие касательные Безье (0.22 от вектора между соседями) без перехлёстов
                tangent = (p_next - p_prev) * 0.22
                verts.append([round(float(p_curr[0]), 2), round(float(p_curr[1]), 2)])
                in_t.append([round(float(-tangent[0]), 2), round(float(-tangent[1]), 2)])
                out_t.append([round(float(tangent[0]), 2), round(float(tangent[1]), 2)])

            paths.append(
                {
                    "ty": "sh",
                    "d": 1,
                    "ks": {
                        "a": 0,
                        "k": {
                            "i": in_t,
                            "o": out_t,
                            "v": verts,
                            "c": True,
                        },
                    },
                }
            )

        if paths:
            group_items = paths + [
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": hex_color},
                    "o": {"a": 0, "k": 100},
                    "r": 2,  # Even-Odd корректно вырезает дырки (глаза/рот внутри белого тела)
                },
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                },
            ]
            shapes.append({"ty": "gr", "it": group_items})

    return shapes


def build_tgs_bytes(frames, durations_ms, mode: str):
    frames, frame_ticks, fps, total_ticks = normalize_timeline(frames, durations_ms)
    if not frames:
        raise ValueError("Не удалось прочитать кадры анимации.")

    # Выравниваем изображение по центру квадратного холста с небольшим отступом
    processed_frames = []
    for f in frames:
        w, h = f.size
        side = max(w, h)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(f, ((side - w) // 2, (side - h) // 2))
        processed_frames.append(canvas)

    if mode == "pixel":
        base_grid = detect_pixel_grid_size(np.array(processed_frames[0]))
        presets = [
            (min(48, base_grid), 12),
            (min(40, base_grid), 10),
            (min(32, base_grid), 8),
            (28, 7),
            (24, 6),
            (20, 5),
        ]
    else:
        presets = [
            (240, 14, 0.008),
            (200, 12, 0.011),
            (160, 10, 0.014),
            (128, 8, 0.018),
            (96, 6, 0.022),
            (72, 5, 0.028),
        ]

    best_gz = None
    best_info = ""

    for preset in presets:
        layers = []
        for idx, (frame_im, (ip, op)) in enumerate(zip(processed_frames, frame_ticks)):
            rgba = np.array(frame_im)
            if mode == "pixel":
                grid_sz, n_col = preset
                shapes = build_pixel_shapes(rgba, grid_sz, n_col)
                info = f"Пиксель-арт {grid_sz}×{grid_sz}, {n_col} цв."
            else:
                res, n_col, eps = preset
                shapes = build_smooth_shapes(rgba, res, n_col, eps)
                info = f"Плавный вектор {res}px, {n_col} цв."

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

        lottie_obj = {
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

        raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)

        if len(gz_bytes) <= MAX_TGS_BYTES:
            best_gz = gz_bytes
            best_info = info
            break
        elif best_gz is None or len(gz_bytes) < len(best_gz):
            best_gz = gz_bytes
            best_info = info

    sec = round(total_ticks / fps, 1)
    size_kb = round(len(best_gz) / 1024.0, 1)
    summary = f"{best_info} | {len(processed_frames)} кадр. ({sec} сек) | {size_kb} КБ"
    return best_gz, summary


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    uid = message.from_user.id
    mode = user_modes.setdefault(uid, "pixel")
    text = (
        "Привет! Отправь мне GIF или анимацию, и я превращу её в стикер .TGS (до 64 КБ) с прозрачным фоном."
        + chr(10)
        + chr(10)
        + "Для пиксель-арта используй режим «Пиксель-арт (Чёткий)» — он сохраняет чистые квадратные пиксели и все чёрные контуры персонажа."
    )
    await message.answer(text, reply_markup=get_mode_keyboard(mode))


@dp.callback_query(F.data.startswith("mode:"))
async def on_mode_change(callback: CallbackQuery):
    uid = callback.from_user.id
    new_mode = callback.data.split(":", 1)[1]
    user_modes[uid] = new_mode
    await callback.message.edit_reply_markup(reply_markup=get_mode_keyboard(new_mode))
    await callback.answer("Режим обновлён! Отправьте GIF заново для пересборки.")


@dp.message(F.animation | F.document | F.video)
async def handle_animation(message: Message, bot: Bot):
    uid = message.from_user.id
    mode = user_modes.setdefault(uid, "pixel")

    file_id = None
    is_mp4 = False

    if message.animation:
        file_id = message.animation.file_id
        is_mp4 = True
    elif message.video:
        file_id = message.video.file_id
        is_mp4 = True
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or fname.endswith(".gif"):
            file_id = message.document.file_id
            is_mp4 = False
        elif "mp4" in mime or fname.endswith(".mp4"):
            file_id = message.document.file_id
            is_mp4 = True

    if not file_id:
        await message.answer("Пожалуйста, отправьте GIF-анимацию или файл .gif.")
        return

    status_msg = await message.answer("Обрабатываю анимацию и вырезаю внешний фон...")

    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        file_bytes = buf.getvalue()

        loop = asyncio.get_running_loop()
        frames, durations = await loop.run_in_executor(
            None, extract_frames_and_durations, file_bytes, is_mp4
        )
        tgs_bytes, summary = await loop.run_in_executor(
            None, build_tgs_bytes, frames, durations, mode
        )

        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_sticker(doc)
        await status_msg.edit_text(
            f"Готово! {summary}",
            reply_markup=get_mode_keyboard(mode),
        )
    except Exception as e:
        logger.exception("Ошибка конвертации")
        await status_msg.edit_text(f"Ошибка при обработке файла: {e}")


async def health_check(request):
    return web.Response(text="TGS Bot is running")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"HTTP server started on port {port}")


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error("BOT_TOKEN не задан!")
        return

    await start_web_server()
    bot = Bot(token=BOT_TOKEN)

    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await asyncio.sleep(2)
            await dp.start_polling(bot)
        except TelegramConflictError:
            logger.warning("Конфликт инстансов Telegram, повтор через 5 сек...")
            await asyncio.sleep(5)
        except Exception as e:
            logger.error(f"Ошибка поллинга: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
