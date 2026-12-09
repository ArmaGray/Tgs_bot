import asyncio
import gzip
import io
import json
import logging
import os
import tempfile
from typing import List, Tuple

import cv2
import numpy as np
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, Message
from PIL import Image

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
MAX_TGS_SIZE = 63 * 1024  # Safe margin under 64 KB Telegram limit
CANVAS_SIZE = 512

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()


def extract_frames_from_gif(data: bytes) -> Tuple[List[Image.Image], int]:
    frames: List[Image.Image] = []
    durations: List[int] = []
    with Image.open(io.BytesIO(data)) as im:
        n_frames = getattr(im, "n_frames", 1)
        for i in range(n_frames):
            im.seek(i)
            duration = im.info.get("duration", 40)
            durations.append(max(duration, 16))
            frame = im.convert("RGBA")
            frames.append(frame)

    avg_duration = sum(durations) / max(len(durations), 1)
    raw_fps = 1000.0 / avg_duration if avg_duration > 0 else 30.0
    fps = 60 if raw_fps >= 45 else 30

    max_frames = fps * 3  # Telegram TGS max duration is 3 seconds
    if len(frames) > max_frames:
        indices = np.linspace(0, len(frames) - 1, max_frames, dtype=int)
        frames = [frames[idx] for idx in indices]

    return frames, fps


def extract_frames_from_mp4(data: bytes) -> Tuple[List[Image.Image], int]:
    frames: List[Image.Image] = []
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name

    try:
        cap = cv2.VideoCapture(tmp_path)
        raw_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        fps = 60 if raw_fps >= 45 else 30
        max_frames = fps * 3

        all_frames: List[Image.Image] = []
        while True:
            ret, frame_bgr = cap.read()
            if not ret:
                break
            frame_rgba = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGBA)
            all_frames.append(Image.fromarray(frame_rgba))
        cap.release()

        if len(all_frames) > max_frames:
            indices = np.linspace(0, len(all_frames) - 1, max_frames, dtype=int)
            frames = [all_frames[idx] for idx in indices]
        else:
            frames = all_frames
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return frames, fps


def resize_with_padding(img: Image.Image, target_size: int) -> Image.Image:
    w, h = img.size
    scale = min(target_size / w, target_size / h)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (target_size, target_size), (0, 0, 0, 0))
    offset_x = (target_size - new_w) // 2
    offset_y = (target_size - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)
    return canvas


def trace_frame_shapes(
    frame: Image.Image,
    trace_size: int,
    num_colors: int,
    epsilon_factor: float,
    min_area: float,
) -> list:
    scaled = resize_with_padding(frame, trace_size)
    arr = np.array(scaled)
    alpha = arr[:, :, 3]
    mask_opaque = alpha > 127

    if not np.any(mask_opaque):
        return []

    rgb_img = Image.fromarray(arr[:, :, :3], mode="RGB")
    quantized = rgb_img.quantize(colors=num_colors, method=Image.Quantize.FASTOCTREE)
    q_arr = np.array(quantized)
    palette = quantized.getpalette() or []

    scale_factor = CANVAS_SIZE / float(trace_size)
    shapes = []

    unique_indices = np.unique(q_arr[mask_opaque])
    for idx in unique_indices:
        color_mask = ((q_arr == idx) & mask_opaque).astype(np.uint8) * 255
        contours, _ = cv2.findContours(
            color_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        r = palette[idx * 3] if idx * 3 + 2 < len(palette) else 0
        g = palette[idx * 3 + 1] if idx * 3 + 2 < len(palette) else 0
        b = palette[idx * 3 + 2] if idx * 3 + 2 < len(palette) else 0

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < min_area:
                continue

            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, epsilon_factor * peri, True)
            if len(approx) < 3:
                continue

            vertices = [
                [
                    round(float(pt[0][0]) * scale_factor, 1),
                    round(float(pt[0][1]) * scale_factor, 1),
                ]
                for pt in approx
            ]
            zeros = [[0.0, 0.0]] * len(vertices)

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
                                "c": True,
                            },
                        },
                    },
                    {
                        "ty": "fl",
                        "c": {
                            "a": 0,
                            "k": [
                                round(r / 255.0, 3),
                                round(g / 255.0, 3),
                                round(b / 255.0, 3),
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
            shapes.append(shape_group)

    return shapes


def build_tgs_bytes(frames: List[Image.Image], fps: int) -> bytes:
    quality_presets = [
        (256, 24, 0.004, 4.0, 1),
        (224, 20, 0.006, 5.0, 1),
        (192, 16, 0.008, 6.0, 1),
        (160, 14, 0.010, 7.0, 1),
        (128, 12, 0.012, 8.0, 1),
        (128, 10, 0.015, 10.0, 2),
        (96, 8, 0.018, 10.0, 2),
        (80, 6, 0.022, 12.0, 3),
    ]

    last_gz = b""
    for trace_size, num_colors, eps, min_area, step in quality_presets:
        sampled_frames = frames[::step]
        total_out_frames = len(frames)
        layers = []

        for idx, frame in enumerate(sampled_frames):
            ip = idx * step
            op = min((idx + 1) * step, total_out_frames)
            shapes = trace_frame_shapes(
                frame, trace_size, num_colors, eps, min_area
            )
            if not shapes:
                continue

            layers.append(
                {
                    "ddd": 0,
                    "ind": idx + 1,
                    "ty": 4,
                    "nm": f"f{idx}",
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

        lottie_data = {
            "v": "5.5.2",
            "fr": fps,
            "ip": 0,
            "op": total_out_frames,
            "w": CANVAS_SIZE,
            "h": CANVAS_SIZE,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [],
            "layers": layers,
        }

        raw_json = json.dumps(lottie_data, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        last_gz = gz_bytes

        if len(gz_bytes) <= MAX_TGS_SIZE:
            return gz_bytes

    return last_gz


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        "Отправьте мне GIF-анимацию (или отправьте её как файл/документ, "
        "если нужен прозрачный фон).\n\n"
        "Я напрямую сконвертирую её в векторный стикер .TGS с сохранением "
        "оригинального движения и максимальной чёткостью до 64 КБ."
    )
    await message.answer(text)


@dp.message(F.animation)
async def handle_animation(message: Message, bot: Bot) -> None:
    status = await message.answer("Конвертирую анимацию в .TGS...")
    try:
        file = await bot.get_file(message.animation.file_id)
        buf = io.BytesIO()
        await bot.download_file(file.file_path, buf)
        frames, fps = extract_frames_from_mp4(buf.getvalue())

        if not frames:
            await status.edit_text("Не удалось прочитать кадры анимации.")
            return

        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, frames, fps)
        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        size_kb = round(len(tgs_bytes) / 1024, 1)
        await message.answer_document(
            doc,
            caption=f"Готово! Размер: {size_kb} КБ. Добавьте файл через @Stickers.",
        )
        await status.delete()
    except Exception as exc:
        logging.exception("Error processing animation")
        await status.edit_text(f"Ошибка при конвертации: {exc}")


@dp.message(F.document)
async def handle_document(message: Message, bot: Bot) -> None:
    mime = message.document.mime_type or ""
    fname = (message.document.file_name or "").lower()
    if "gif" not in mime and not fname.endswith(".gif"):
        await message.answer("Пожалуйста, отправьте файл в формате .GIF.")
        return

    status = await message.answer("Конвертирую GIF с прозрачностью в .TGS...")
    try:
        file = await bot.get_file(message.document.file_id)
        buf = io.BytesIO()
        await bot.download_file(file.file_path, buf)
        frames, fps = extract_frames_from_gif(buf.getvalue())

        if not frames:
            await status.edit_text("Не удалось прочитать кадры GIF.")
            return

        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, frames, fps)
        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        size_kb = round(len(tgs_bytes) / 1024, 1)
        await message.answer_document(
            doc,
            caption=f"Готово! Размер: {size_kb} КБ. Добавьте файл через @Stickers.",
        )
        await status.delete()
    except Exception as exc:
        logging.exception("Error processing GIF document")
        await status.edit_text(f"Ошибка при конвертации: {exc}")


@dp.message()
async def handle_other(message: Message) -> None:
    await message.answer(
        "Отправьте GIF-анимацию или файл .GIF, чтобы получить стикер .TGS."
    )


async def main() -> None:
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Укажите BOT_TOKEN в переменных окружения Render.")
    bot = Bot(token=BOT_TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
