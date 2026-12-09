import os
import io
import gzip
import json
import asyncio
import logging
import tempfile
import numpy as np
import cv2
from PIL import Image, ImageSequence
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, BufferedInputFile
from aiogram.filters import CommandStart

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
PORT = int(os.getenv("PORT", 10000))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def extract_frames(data: bytes, is_video: bool = False):
    frames = []
    durations = []

    if is_video:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=True) as tmp:
            tmp.write(data)
            tmp.flush()
            cap = cv2.VideoCapture(tmp.name)
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            frame_dur = 1.0 / fps
            while True:
                ret, frame = cap.read()
                if not ret:
                    break
                rgba = cv2.cvtColor(frame, cv2.COLOR_BGR2RGBA)
                frames.append(Image.fromarray(rgba))
                durations.append(frame_dur)
            cap.release()
    else:
        im = Image.open(io.BytesIO(data))
        for frame in ImageSequence.Iterator(im):
            rgba = frame.convert("RGBA")
            frames.append(rgba)
            dur = frame.info.get("duration", 40) / 1000.0
            durations.append(max(dur, 0.016))

    return frames, durations


def resample_frames(frames, durations):
    if not frames:
        return [], 30

    total_duration = sum(durations)
    if total_duration <= 0:
        total_duration = len(frames) / 30.0

    # Telegram requires <= 3 seconds and 30 or 60 fps
    max_duration = 3.0
    if total_duration > max_duration:
        scale = max_duration / total_duration
        durations = [d * scale for d in durations]
        total_duration = max_duration

    avg_fps = len(frames) / total_duration
    target_fps = 60 if avg_fps > 45 else 30
    target_count = max(1, min(int(round(total_duration * target_fps)), target_fps * 3))

    cum_times = np.cumsum(durations)
    sample_times = np.linspace(0, total_duration, target_count, endpoint=False)

    sampled = []
    for t in sample_times:
        idx = int(np.searchsorted(cum_times, t, side="right"))
        idx = min(idx, len(frames) - 1)
        sampled.append(frames[idx])

    return sampled, target_fps


def quantize_frame(img: Image.Image, size: int, num_colors: int):
    resized = img.resize((size, size), Image.Resampling.LANCZOS)
    arr = np.array(resized)
    alpha = arr[:, :, 3]
    rgb = Image.fromarray(arr[:, :, :3])
    quantized = rgb.quantize(colors=num_colors, method=Image.Quantize.FASTOCTREE)
    q_arr = np.array(quantized.convert("RGB"))
    rgba = np.dstack((q_arr, alpha))
    return rgba


def vectorize_frame_to_shapes(rgba: np.ndarray, size: int, epsilon_factor: float):
    scale = 512.0 / size
    alpha = rgba[:, :, 3]
    mask = (alpha > 127).astype(np.uint8) * 255

    if np.count_nonzero(mask) == 0:
        return []

    rgb = rgba[:, :, :3]
    # Group unique colors
    pixels = rgb[mask > 0]
    unique_colors = np.unique(pixels, axis=0)

    shapes = []
    for color in unique_colors:
        c_mask = (
            (rgb[:, :, 0] == color[0])
            & (rgb[:, :, 1] == color[1])
            & (rgb[:, :, 2] == color[2])
            & (mask > 0)
        ).astype(np.uint8) * 255

        contours, _ = cv2.findContours(c_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        r, g, b = round(color[0] / 255.0, 3), round(color[1] / 255.0, 3), round(color[2] / 255.0, 3)

        for cnt in contours:
            if cv2.contourArea(cnt) < 1.0:
                continue
            eps = epsilon_factor * cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, eps, True)
            if len(approx) < 3:
                continue

            pts = [[round(float(p[0][0]) * scale, 1), round(float(p[0][1]) * scale, 1)] for p in approx]
            zeros = [[0, 0] for _ in pts]

            shapes.append({
                "ty": "gr",
                "it": [
                    {
                        "ty": "sh",
                        "ks": {
                            "a": 0,
                            "k": {
                                "i": zeros,
                                "o": zeros,
                                "v": pts,
                                "c": True
                            }
                        }
                    },
                    {
                        "ty": "fl",
                        "c": {"a": 0, "k": [r, g, b, 1]},
                        "o": {"a": 0, "k": 100}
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
            })
    return shapes


def build_tgs(frames, fps: int, size: int, num_colors: int, epsilon_factor: float) -> bytes:
    layers = []
    for idx, frame in enumerate(frames):
        rgba = quantize_frame(frame, size, num_colors)
        shapes = vectorize_frame_to_shapes(rgba, size, epsilon_factor)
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
            "ip": idx,
            "op": idx + 1,
            "st": idx,
            "bm": 0
        })

    lottie_json = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": len(frames),
        "w": 512,
        "h": 512,
        "nm": "Sticker",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }

    raw_bytes = json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_bytes, compresslevel=9)


def convert_to_tgs(data: bytes, is_video: bool = False) -> bytes:
    frames, durations = extract_frames(data, is_video=is_video)
    if not frames:
        raise ValueError("Не удалось извлечь кадры из анимации.")

    sampled_frames, fps = resample_frames(frames, durations)

    # Quality presets: (resolution, colors, polygon_epsilon)
    presets = [
        (256, 24, 0.008),
        (220, 20, 0.010),
        (192, 16, 0.012),
        (160, 14, 0.015),
        (128, 12, 0.018),
        (96, 10, 0.022),
        (72, 8, 0.028),
    ]

    last_tgs = b""
    for size, colors, eps in presets:
        tgs_data = build_tgs(sampled_frames, fps, size, colors, eps)
        last_tgs = tgs_data
        if len(tgs_data) <= 63500:
            return tgs_data

    return last_tgs


@dp.message(CommandStart())
async def cmd_start(message: Message):
    text = (
        "Привет! Я конвертирую анимации в векторные стикеры **.TGS** (до 64 КБ).

"
        "Отправьте мне **GIF-анимацию** (или отправьте её как файл/документ, если нужен прозрачный фон)."
    )
    await message.answer(text, parse_mode="Markdown")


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
        elif "video" in mime or fname.endswith((".mp4", ".webm")):
            file_id = message.document.file_id
            is_video = True
        else:
            await message.answer("Пожалуйста, отправьте файл в формате **GIF** или **MP4**.", parse_mode="Markdown")
            return

    status_msg = await message.answer("Конвертирую в .TGS с сохранением максимальной чёткости...")

    try:
        file_info = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(file_info.file_path, buf)
        raw_data = buf.getvalue()

        tgs_bytes = await asyncio.to_thread(convert_to_tgs, raw_data, is_video)
        size_kb = len(tgs_bytes) / 1024.0

        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_document(
            doc,
            caption=f"Готово! Размер файла: **{size_kb:.1f} КБ** (лимит Telegram: 64 КБ).",
            parse_mode="Markdown"
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Ошибка конвертации")
        await status_msg.edit_text(f"Произошла ошибка при конвертации: {e}")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"HTTP server started on port {PORT}")


async def main():
    await start_web_server()
    # Сбрасываем старые вебхуки и ожидающие апдейты, чтобы избежать конфликта при перезапуске
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.sleep(2)
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
