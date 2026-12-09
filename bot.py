import os
import io
import gzip
import json
import asyncio
import logging
import subprocess
import tempfile
from PIL import Image, ImageSequence
import numpy as np
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile

# Вставьте токен вашего бота от @BotFather
BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

MAX_TGS_BYTES = 63500  # Лимит Telegram 64 КБ (оставляем небольшой запас)
CANVAS_SIZE = 512      # Стандартный размер холста TGS


def trace_frame_to_shapes(img_rgba: Image.Image, target_size: int, epsilon_factor: float = 0.004) -> list:
    """
    Векторизует один кадр RGBA в список контуров (shapes) формата Lottie.
    Использует квантование цветов и трассировку полигонов (potrace / contour tracing).
    """
    import cv2

    # Масштабируем кадр с сохранением пропорций под целевое разрешение трассировки
    w, h = img_rgba.size
    scale = target_size / max(w, h)
    new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
    resized = img_rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Создаём холст target_size x target_size по центру
    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    offset_x = (target_size - new_w) // 2
    offset_y = (target_size - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))

    arr = np.array(canvas)
    alpha = arr[:, :, 3]

    # Если кадр полностью прозрачный
    if np.max(alpha) < 128:
        return []

    # Квантуем цвета (до 24 основных цветов для высокой чёткости без превышения 64 КБ)
    rgb_img = canvas.convert("RGB")
    quantized = rgb_img.quantize(colors=24, method=Image.Quantize.MEDIANCUT).convert("RGB")
    q_arr = np.array(quantized)

    # Находим уникальные цвета на непрозрачных пикселях
    mask_opaque = alpha >= 128
    opaque_pixels = q_arr[mask_opaque]
    if len(opaque_pixels) == 0:
        return []

    unique_colors, counts = np.unique(opaque_pixels.reshape(-1, 3), axis=0, return_counts=True)
    # Сортируем от самого крупного цветового пятна (фона/базы) к мелким деталям
    sorted_idx = np.argsort(-counts)
    unique_colors = unique_colors[sorted_idx]

    coord_scale = CANVAS_SIZE / target_size
    shapes = []

    for color in unique_colors:
        # Маска пикселей текущего цвета
        color_mask = (
            (q_arr[:, :, 0] == color[0]) &
            (q_arr[:, :, 1] == color[1]) &
            (q_arr[:, :, 2] == color[2]) &
            mask_opaque
        ).astype(np.uint8) * 255

        # Слегка сглаживаем ступеньки пикселей
        contours, _ = cv2.findContours(color_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        r_norm = round(float(color[0]) / 255.0, 3)
        g_norm = round(float(color[1]) / 255.0, 3)
        b_norm = round(float(color[2]) / 255.0, 3)

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 2.0:  # Отсеиваем микрошум
                continue

            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, epsilon_factor * peri, True)

            if len(approx) < 3:
                continue

            vertices = []
            for pt in approx:
                x = round(float(pt[0][0]) * coord_scale, 1)
                y = round(float(pt[0][1]) * coord_scale, 1)
                vertices.append([x, y])

            zeros = [[0, 0]] * len(vertices)

            shape_group = {
                "ty": "gr",
                "it": [
                    {
                        "ty": "sh",
                        "ks": {
                            "a": 0,
                            "k": {
                                "i": zeros,
                                "o": zeros,
                                "v": vertices,
                                "c": True
                            }
                        }
                    },
                    {
                        "ty": "fl",
                        "c": {"a": 0, "k": [r_norm, g_norm, b_norm, 1]},
                        "o": {"a": 0, "k": 100},
                        "r": 1
                    },
                    {
                        "ty": "tr",
                        "p": {"a": 0, "k": [0, 0]},
                        "a": {"a": 0, "k": [0, 0]},
                        "s": {"a": 0, "k": [100, 100]},
                        "r": {"a": 0, "k": 0},
                        "o": {"a": 0, "k": 100}
                    }
                ]
            }
            shapes.append(shape_group)

    return shapes


def build_lottie_json(frames_rgba: list, fps: int, trace_size: int, epsilon: float) -> dict:
    """
    Собирает покадровую Lottie-анимацию из последовательности RGBA-кадров.
    """
    total_frames = len(frames_rgba)
    layers = []

    for idx, frame in enumerate(frames_rgba):
        shapes = trace_frame_to_shapes(frame, target_size=trace_size, epsilon_factor=epsilon)
        if not shapes:
            continue

        layer = {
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
            "ip": idx,
            "op": idx + 1,
            "st": 0,
            "bm": 0
        }
        layers.append(layer)

    lottie_data = {
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": total_frames,
        "w": CANVAS_SIZE,
        "h": CANVAS_SIZE,
        "nm": "gif_to_tgs",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }
    return lottie_data


def extract_frames_from_media(file_bytes: bytes, is_mp4: bool = False) -> tuple[list[Image.Image], int]:
    """
    Извлекает кадры и исходный FPS из GIF или MP4 (Telegram преобразует GIF в MP4).
    """
    frames = []
    fps = 30

    if is_mp4:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_in:
            tmp_in.write(file_bytes)
            tmp_path = tmp_in.name

        try:
            import cv2
            cap = cv2.VideoCapture(tmp_path)
            raw_fps = cap.get(cv2.CAP_PROP_FPS)
            if raw_fps and raw_fps > 0:
                fps = int(round(raw_fps))
            # Telegram TGS поддерживает 30 или 60 FPS
            fps = 60 if fps > 45 else 30

            while True:
                ret, frame_bgr = cap.read()
                if not ret:
                    break
                frame_rgba = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGBA)
                frames.append(Image.fromarray(frame_rgba))
            cap.release()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
    else:
        im = Image.open(io.BytesIO(file_bytes))
        durations = []
        for frame in ImageSequence.Iterator(im):
            durations.append(frame.info.get("duration", 33))
            frames.append(frame.convert("RGBA"))

        if durations:
            avg_ms = sum(durations) / len(durations)
            calc_fps = int(round(1000.0 / max(16.0, avg_ms)))
            fps = 60 if calc_fps > 45 else 30

    # Ограничение длительности для TGS (максимум 3 секунды = 90 кадров при 30 FPS)
    max_frames = fps * 3
    if len(frames) > max_frames:
        step = len(frames) / max_frames
        frames = [frames[int(i * step)] for i in range(max_frames)]

    return frames, fps


def convert_to_tgs_adaptive(frames: list[Image.Image], fps: int) -> bytes:
    """
    Адаптивная конвертация с приоритетом на высокую чёткость в пределах 64 КБ.
    Начинает с максимальной детализации и при превышении 64 КБ плавно снижает плотность точек.
    """
    quality_presets = [
        {"trace_size": 256, "epsilon": 0.003, "frame_skip": 1},
        {"trace_size": 220, "epsilon": 0.005, "frame_skip": 1},
        {"trace_size": 192, "epsilon": 0.007, "frame_skip": 1},
        {"trace_size": 160, "epsilon": 0.009, "frame_skip": 1},
        {"trace_size": 160, "epsilon": 0.011, "frame_skip": 2},
        {"trace_size": 128, "epsilon": 0.014, "frame_skip": 2},
    ]

    best_tgs = None

    for preset in quality_presets:
        skip = preset["frame_skip"]
        sub_frames = frames[::skip]
        adj_fps = max(15, fps // skip)

        lottie_dict = build_lottie_json(
            sub_frames,
            fps=adj_fps,
            trace_size=preset["trace_size"],
            epsilon=preset["epsilon"]
        )
        raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw_json, compresslevel=9)
        best_tgs = compressed

        if len(compressed) <= MAX_TGS_BYTES:
            return compressed

    return best_tgs


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Отправьте мне **GIF-анимацию** (или отправьте её как файл/документ, если нужен прозрачный фон).

"
        "Я напрямую конвертирую её в векторный стикер **.TGS** с сохранением оригинального движения "
        "и максимальной чёткостью до 64 КБ."
    )


@dp.message(F.animation | F.document)
async def handle_gif(message: types.Message):
    is_mp4 = False
    file_id = None

    if message.animation:
        file_id = message.animation.file_id
        # Telegram автоматически перекодирует загружаемые GIF в MP4 без альфа-канала
        is_mp4 = True
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or fname.endswith(".gif"):
            file_id = message.document.file_id
            is_mp4 = False
        elif "mp4" in mime or fname.endswith(".mp4"):
            file_id = message.document.file_id
            is_mp4 = True
        else:
            await message.answer("Пожалуйста, отправьте файл в формате **GIF**.")
            return

    status_msg = await message.answer("Обрабатываю кадры и собираю векторный .TGS в высоком качестве...")

    try:
        file_info = await bot.get_file(file_id)
        downloaded = await bot.download_file(file_info.file_path)
        file_bytes = downloaded.read()

        loop = asyncio.get_running_loop()
        frames, fps = await loop.run_in_executor(None, extract_frames_from_media, file_bytes, is_mp4)

        if not frames:
            await status_msg.edit_text("Не удалось извлечь кадры из файла.")
            return

        tgs_bytes = await loop.run_in_executor(None, convert_to_tgs_adaptive, frames, fps)
        size_kb = round(len(tgs_bytes) / 1024, 1)

        out_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_document(
            document=out_file,
            caption=f"Готово! Размер: {size_kb} КБ (лимит Telegram — 64 КБ).
"
                    f"Совет: если фон был чёрным, отправьте GIF в бота **как файл (без сжатия)**, чтобы сохранить прозрачность."
        )
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка при конвертации GIF -> TGS")
        await status_msg.edit_text(f"Произошла ошибка при конвертации: {e}")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
