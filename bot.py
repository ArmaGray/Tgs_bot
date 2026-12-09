import os
import io
import gzip
import json
import asyncio
import logging
import tempfile
import shutil
import cv2
import numpy as np
from PIL import Image
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, BufferedInputFile
from aiogram.exceptions import TelegramConflictError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def extract_frames(file_path: str, is_gif: bool):
    frames = []
    delays = []
    if is_gif:
        with Image.open(file_path) as im:
            n_frames = getattr(im, "n_frames", 1)
            for i in range(n_frames):
                im.seek(i)
                rgba = im.convert("RGBA")
                frames.append(rgba)
                delays.append(im.info.get("duration", 40))
    else:
        cap = cv2.VideoCapture(file_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0 or fps > 120:
            fps = 30.0
        delay = int(1000 / fps)
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            rgba = cv2.cvtColor(frame, cv2.COLOR_BGR2RGBA)
            frames.append(Image.fromarray(rgba))
            delays.append(delay)
        cap.release()
    return frames, delays


def trace_frame_to_shapes(rgba_img: Image.Image, size: int, num_colors: int, approx_eps: float):
    img = rgba_img.resize((size, size), Image.Resampling.LANCZOS)
    arr = np.array(img)
    alpha = arr[:, :, 3]
    rgb = arr[:, :, :3]

    mask_visible = alpha > 128
    if not np.any(mask_visible):
        return []

    quant = img.convert("RGB").quantize(colors=num_colors, method=Image.Quantize.FASTOCTREE)
    q_arr = np.array(quant)
    palette = quant.getpalette()

    shapes = []
    scale = 512.0 / size

    unique_indices = np.unique(q_arr[mask_visible])
    for idx in unique_indices:
        color_mask = ((q_arr == idx) & mask_visible).astype(np.uint8) * 255
        if cv2.countNonZero(color_mask) < 2:
            continue

        contours, _ = cv2.findContours(color_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        r = palette[idx * 3] / 255.0
        g = palette[idx * 3 + 1] / 255.0
        b = palette[idx * 3 + 2] / 255.0

        for cnt in contours:
            if cv2.contourArea(cnt) < 1.0:
                continue
            eps = approx_eps * cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, eps, True)
            if len(approx) < 3:
                continue

            vertices = [[round(float(pt[0][0]) * scale, 1), round(float(pt[0][1]) * scale, 1)] for pt in approx]
            zeros = [[0, 0] for _ in vertices]

            path_data = {
                "i": zeros,
                "o": zeros,
                "v": vertices,
                "c": True
            }

            shapes.append({
                "ty": "gr",
                "it": [
                    {
                        "ind": 0,
                        "ty": "sh",
                        "ix": 1,
                        "ks": {"a": 0, "k": path_data, "ix": 2}
                    },
                    {
                        "ty": "fl",
                        "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1], "ix": 4},
                        "o": {"a": 0, "k": 100, "ix": 5},
                        "r": 1,
                        "bm": 0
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


def build_tgs(frames, delays, size: int, num_colors: int, approx_eps: float, max_frames: int):
    total_ms = sum(delays) if delays else len(frames) * 33
    avg_fps = (len(frames) * 1000.0) / max(total_ms, 1)
    fr = 60 if avg_fps > 45 else 30

    target_count = min(len(frames), max_frames, fr * 3)
    if target_count < 1:
        target_count = 1

    indices = np.linspace(0, len(frames) - 1, target_count, dtype=int)
    selected_frames = [frames[i] for i in indices]

    layers = []
    for idx, f_img in enumerate(selected_frames):
        shapes = trace_frame_to_shapes(f_img, size=size, num_colors=num_colors, approx_eps=approx_eps)
        layers.append({
            "ddd": 0,
            "ind": idx + 1,
            "ty": 4,
            "nm": f"frame_{idx}",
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

    lottie = {
        "tgs": 1,
        "v": "5.5.2",
        "fr": fr,
        "ip": 0,
        "op": len(selected_frames),
        "w": 512,
        "h": 512,
        "nm": "Sticker",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }

    raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
        gz.write(raw_json)
    return buf.getvalue()


def convert_to_tgs_adaptive(file_path: str, is_gif: bool) -> bytes:
    frames, delays = extract_frames(file_path, is_gif=is_gif)
    if not frames:
        raise ValueError("Empty animation")

    presets = [
        (256, 24, 0.004, 90),
        (220, 18, 0.006, 75),
        (180, 14, 0.009, 60),
        (150, 10, 0.013, 45),
        (120, 8,  0.018, 35),
        (96,  6,  0.025, 25),
        (72,  4,  0.035, 18),
    ]

    best_tgs = None
    for size, colors, eps, max_f in presets:
        tgs_bytes = build_tgs(frames, delays, size=size, num_colors=colors, approx_eps=eps, max_frames=max_f)
        best_tgs = tgs_bytes
        if len(tgs_bytes) <= 63 * 1024:
            return tgs_bytes

    return best_tgs


@dp.message(CommandStart())
async def cmd_start(message: Message):
    text = (
        "Привет! Я конвертирую анимации в векторные стикеры .TGS (до 64 КБ).\n\n"
        "Отправьте мне GIF-анимацию или отправьте её как файл/документ, если нужен прозрачный фон."
    )
    await message.answer(text)


@dp.message(F.animation | F.document)
async def handle_media(message: Message):
    media = message.animation or message.document
    if not media:
        return

    file_name = (media.file_name or "").lower()
    mime_type = (media.mime_type or "").lower()

    is_gif = file_name.endswith(".gif") or "gif" in mime_type
    is_mp4 = file_name.endswith(".mp4") or "mp4" in mime_type or bool(message.animation)

    if not (is_gif or is_mp4):
        await message.answer("Пожалуйста, отправьте файл в формате .GIF или .MP4.")
        return

    status_msg = await message.answer("Конвертирую в .TGS с сохранением движения и чёткости...")
    tmp_dir = tempfile.mkdtemp()

    try:
        ext = ".gif" if is_gif else ".mp4"
        in_path = os.path.join(tmp_dir, f"input{ext}")
        tg_file = await bot.get_file(media.file_id)
        await bot.download_file(tg_file.file_path, in_path)

        tgs_bytes = await asyncio.to_thread(convert_to_tgs_adaptive, in_path, is_gif)
        size_kb = len(tgs_bytes) / 1024.0

        out_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await message.answer_document(
            document=out_file,
            caption=f"Готово! Размер файла: {size_kb:.1f} КБ (лимит Telegram: 64 КБ)."
        )
        await status_msg.delete()
    except Exception as e:
        logger.exception("Conversion error")
        await status_msg.edit_text(f"Ошибка при конвертации: {e}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def health_check(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"HTTP server listening on port {port}")


async def main():
    await start_web_server()
    await asyncio.sleep(3)
    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot, allowed_updates=["message"])
        except TelegramConflictError:
            logger.warning("Conflict detected, waiting 5 seconds for old instance to stop...")
            await asyncio.sleep(5)
        except Exception as e:
            logger.error(f"Polling error: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
