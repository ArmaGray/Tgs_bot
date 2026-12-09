import asyncio
import gzip
import io
import json
import logging
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Tuple

from PIL import Image
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("tgs-sticker-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))

MAX_TGS_BYTES = 60 * 1024
FPS = 60
DURATION_FRAMES = 180
CANVAS_SIZE = 512

EFFECTS: List[Tuple[str, str]] = [
    ("pulse", "💓 Пульс"),
    ("float", "🎈 Парение"),
    ("wobble", "🍮 Желе"),
    ("spin", "🔄 Вращение 360°"),
    ("pendulum", "🕰 Маятник"),
    ("bounce", "🏀 Прыжок"),
    ("shake", "⚡ Дрожь"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("swing", "🪢 Качели"),
    ("zoom_in", "🔍 Наезд"),
    ("zoom_out", "🔭 Отдаление"),
    ("slide_lr", "↔️ Влево-вправо"),
    ("slide_ud", "↕️ Вверх-вниз"),
    ("wave", "🌊 Волна"),
    ("pop", "💥 Появление"),
    ("flip_h", "🪞 Отражение X"),
    ("flip_v", "🙃 Отражение Y"),
    ("rubber", "🪀 Резинка"),
    ("jello", "🍧 Мармелад"),
    ("tada", "🎉 Та-да!"),
    ("flash", "✨ Вспышка"),
    ("fade_pulse", "👻 Мерцание"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾ Восьмёрка"),
    ("tilt_zoom", "🎬 Кино-наклон"),
    ("spring", "🌀 Пружина"),
    ("breath", "🧘 Дыхание"),
    ("nod", "🙂 Кивок"),
    ("vibrate", "📳 Вибрация"),
    ("drift", "🍃 Дрейф"),
]

EFFECT_NAMES: Dict[str, str] = dict(EFFECTS)
USER_IMAGES: Dict[int, bytes] = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    logger.info(f"Healthcheck HTTP server started on port {PORT}")
    server.serve_forever()


def build_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    per_page = 10
    total_pages = math.ceil(len(EFFECTS) / per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = EFFECTS[page * per_page : (page + 1) * per_page]

    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        row = [
            InlineKeyboardButton(
                text=chunk[i][1], callback_data=f"eff:{chunk[i][0]}"
            )
        ]
        if i + 1 < len(chunk):
            row.append(
                InlineKeyboardButton(
                    text=chunk[i + 1][1], callback_data=f"eff:{chunk[i + 1][0]}"
                )
            )
        rows.append(row)

    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"page:{page - 1}")
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"📄 {page + 1}/{total_pages}", callback_data="noop"
        )
    )
    if page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"page:{page + 1}")
        )
    rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def quantize_channel(val: int, step: int) -> int:
    return min(255, int(round(val / step) * step))


def image_to_vector_shapes(
    image_bytes: bytes, grid_size: int = 64, color_step: int = 24
) -> Tuple[List[dict], int, int]:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    max_side = max(img.width, img.height)
    scale = grid_size / max_side
    new_w = max(1, int(round(img.width * scale)))
    new_h = max(1, int(round(img.height * scale)))
    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    pixel_size = (CANVAS_SIZE * 0.78) / max(new_w, new_h)
    offset_x = -(new_w * pixel_size) / 2.0
    offset_y = -(new_h * pixel_size) / 2.0

    pixels = img.load()
    color_groups: Dict[Tuple[int, int, int, int], List[dict]] = {}

    for y in range(new_h):
        x = 0
        while x < new_w:
            r, g, b, a = pixels[x, y]
            if a < 40:
                x += 1
                continue

            qr = quantize_channel(r, color_step)
            qg = quantize_channel(g, color_step)
            qb = quantize_channel(b, color_step)
            qa = 255 if a > 220 else quantize_channel(a, 32)
            key = (qr, qg, qb, qa)

            run_len = 1
            while x + run_len < new_w:
                nr, ng, nb, na = pixels[x + run_len, y]
                if na < 40:
                    break
                nkey = (
                    quantize_channel(nr, color_step),
                    quantize_channel(ng, color_step),
                    quantize_channel(nb, color_step),
                    255 if na > 220 else quantize_channel(na, 32),
                )
                if nkey == key:
                    run_len += 1
                else:
                    break

            rect_w = round(run_len * pixel_size + 0.35, 2)
            rect_h = round(pixel_size + 0.35, 2)
            cx = round(offset_x + (x + run_len / 2.0) * pixel_size, 2)
            cy = round(offset_y + (y + 0.5) * pixel_size, 2)

            rect_shape = {
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [rect_w, rect_h]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0},
            }
            color_groups.setdefault(key, []).append(rect_shape)
            x += run_len

    shapes: List[dict] = []
    for (r, g, b, a), rects in color_groups.items():
        items = list(rects)
        items.append(
            {
                "ty": "fl",
                "c": {
                    "a": 0,
                    "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1],
                },
                "o": {"a": 0, "k": round((a / 255.0) * 100, 1)},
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

    return shapes, new_w, new_h


def build_smooth_keyframes(
    frames_values: List[Tuple[int, List[float]]], is_scalar: bool = False
) -> dict:
    if len(frames_values) <= 1:
        val = frames_values[0][1][0] if is_scalar else frames_values[0][1]
        return {"a": 0, "k": val}

    keyframes = []
    dims = 1 if is_scalar else len(frames_values[0][1])

    for idx in range(len(frames_values)):
        t, vals = frames_values[idx]
        if idx == len(frames_values) - 1:
            kf = {
                "t": t,
                "s": vals,
            }
        else:
            kf = {
                "i": {"x": [0.42] * dims, "y": [1.0] * dims},
                "o": {"x": [0.58] * dims, "y": [0.0] * dims},
                "t": t,
                "s": vals,
            }
        keyframes.append(kf)

    return {"a": 1, "k": keyframes}


def generate_transform_for_effect(effect: str) -> dict:
    cx, cy = CANVAS_SIZE / 2.0, CANVAS_SIZE / 2.0
    pos_frames = [(0, [cx, cy]), (DURATION_FRAMES, [cx, cy])]
    scale_frames = [(0, [100.0, 100.0]), (DURATION_FRAMES, [100.0, 100.0])]
    rot_frames = [(0, [0.0]), (DURATION_FRAMES, [0.0])]
    op_frames = [(0, [100.0]), (DURATION_FRAMES, [100.0])]

    if effect == "pulse":
        scale_frames = [
            (0, [100.0, 100.0]),
            (45, [114.0, 114.0]),
            (90, [100.0, 100.0]),
            (135, [114.0, 114.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "float":
        pos_frames = [
            (0, [cx, cy]),
            (45, [cx, cy - 26.0]),
            (90, [cx, cy]),
            (135, [cx, cy + 26.0]),
            (180, [cx, cy]),
        ]
    elif effect == "wobble":
        scale_frames = [
            (0, [100.0, 100.0]),
            (30, [112.0, 88.0]),
            (60, [90.0, 110.0]),
            (90, [106.0, 94.0]),
            (120, [95.0, 105.0]),
            (150, [102.0, 98.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "spin":
        rot_frames = [
            (0, [0.0]),
            (180, [360.0]),
        ]
    elif effect == "pendulum":
        rot_frames = [
            (0, [0.0]),
            (45, [18.0]),
            (90, [0.0]),
            (135, [-18.0]),
            (180, [0.0]),
        ]
    elif effect == "bounce":
        pos_frames = [
            (0, [cx, cy]),
            (30, [cx, cy - 45.0]),
            (60, [cx, cy]),
            (90, [cx, cy - 30.0]),
            (120, [cx, cy]),
            (150, [cx, cy - 15.0]),
            (180, [cx, cy]),
        ]
        scale_frames = [
            (0, [106.0, 94.0]),
            (30, [95.0, 105.0]),
            (60, [105.0, 95.0]),
            (90, [97.0, 103.0]),
            (120, [103.0, 97.0]),
            (150, [99.0, 101.0]),
            (180, [106.0, 94.0]),
        ]
    elif effect == "shake":
        pts = [0, 15, 30, 45, 60, 75, 90, 105, 120, 135, 150, 165, 180]
        offsets = [0, -14, 14, -12, 12, -10, 10, -8, 8, -5, 5, -2, 0]
        pos_frames = [(t, [cx + dx, cy]) for t, dx in zip(pts, offsets)]
    elif effect == "heartbeat":
        scale_frames = [
            (0, [100.0, 100.0]),
            (18, [118.0, 118.0]),
            (36, [102.0, 102.0]),
            (54, [114.0, 114.0]),
            (90, [100.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "swing":
        rot_frames = [
            (0, [0.0]),
            (30, [15.0]),
            (60, [-12.0]),
            (90, [9.0]),
            (120, [-6.0]),
            (150, [3.0]),
            (180, [0.0]),
        ]
    elif effect == "zoom_in":
        scale_frames = [
            (0, [85.0, 85.0]),
            (90, [112.0, 112.0]),
            (180, [85.0, 85.0]),
        ]
    elif effect == "zoom_out":
        scale_frames = [
            (0, [112.0, 112.0]),
            (90, [85.0, 85.0]),
            (180, [112.0, 112.0]),
        ]
    elif effect == "slide_lr":
        pos_frames = [
            (0, [cx, cy]),
            (45, [cx - 38.0, cy]),
            (90, [cx, cy]),
            (135, [cx + 38.0, cy]),
            (180, [cx, cy]),
        ]
    elif effect == "slide_ud":
        pos_frames = [
            (0, [cx, cy]),
            (45, [cx, cy - 38.0]),
            (90, [cx, cy]),
            (135, [cx, cy + 38.0]),
            (180, [cx, cy]),
        ]
    elif effect == "wave":
        pos_frames = [
            (0, [cx - 24.0, cy]),
            (45, [cx, cy - 24.0]),
            (90, [cx + 24.0, cy]),
            (135, [cx, cy + 24.0]),
            (180, [cx - 24.0, cy]),
        ]
        rot_frames = [
            (0, [-8.0]),
            (45, [0.0]),
            (90, [8.0]),
            (135, [0.0]),
            (180, [-8.0]),
        ]
    elif effect == "pop":
        scale_frames = [
            (0, [75.0, 75.0]),
            (35, [115.0, 115.0]),
            (65, [96.0, 96.0]),
            (95, [103.0, 103.0]),
            (140, [100.0, 100.0]),
            (180, [75.0, 75.0]),
        ]
    elif effect == "flip_h":
        scale_frames = [
            (0, [100.0, 100.0]),
            (45, [0.0, 100.0]),
            (90, [-100.0, 100.0]),
            (135, [0.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "flip_v":
        scale_frames = [
            (0, [100.0, 100.0]),
            (45, [100.0, 0.0]),
            (90, [100.0, -100.0]),
            (135, [100.0, 0.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "rubber":
        scale_frames = [
            (0, [100.0, 100.0]),
            (25, [122.0, 78.0]),
            (50, [82.0, 118.0]),
            (75, [112.0, 88.0]),
            (105, [94.0, 106.0]),
            (140, [103.0, 97.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "jello":
        rot_frames = [
            (0, [0.0]),
            (25, [-11.0]),
            (50, [9.0]),
            (75, [-6.5]),
            (100, [4.5]),
            (130, [-2.5]),
            (155, [1.0]),
            (180, [0.0]),
        ]
        scale_frames = [
            (0, [100.0, 100.0]),
            (45, [106.0, 94.0]),
            (90, [95.0, 105.0]),
            (135, [103.0, 97.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "tada":
        scale_frames = [
            (0, [100.0, 100.0]),
            (20, [92.0, 92.0]),
            (45, [112.0, 112.0]),
            (75, [112.0, 112.0]),
            (105, [112.0, 112.0]),
            (145, [100.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
        rot_frames = [
            (0, [0.0]),
            (20, [-6.0]),
            (40, [8.0]),
            (60, [-8.0]),
            (80, [8.0]),
            (100, [-6.0]),
            (135, [0.0]),
            (180, [0.0]),
        ]
    elif effect == "flash":
        op_frames = [
            (0, [100.0]),
            (30, [35.0]),
            (60, [100.0]),
            (90, [35.0]),
            (120, [100.0]),
            (180, [100.0]),
        ]
    elif effect == "fade_pulse":
        op_frames = [
            (0, [100.0]),
            (90, [45.0]),
            (180, [100.0]),
        ]
        scale_frames = [
            (0, [100.0, 100.0]),
            (90, [94.0, 94.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect == "orbit":
        pts = 12
        r = 28.0
        pos_frames = []
        for i in range(pts + 1):
            t = int(round(i * DURATION_FRAMES / pts))
            ang = 2 * math.pi * i / pts
            pos_frames.append((t, [cx + r * math.cos(ang), cy + r * math.sin(ang)]))
    elif effect == "figure8":
        pts = 16
        rx, ry = 34.0, 20.0
        pos_frames = []
        for i in range(pts + 1):
            t = int(round(i * DURATION_FRAMES / pts))
            ang = 2 * math.pi * i / pts
            pos_frames.append(
                (t, [cx + rx * math.sin(ang), cy + ry * math.sin(2 * ang)])
            )
    elif effect == "tilt_zoom":
        scale_frames = [
            (0, [96.0, 96.0]),
            (90, [112.0, 112.0]),
            (180, [96.0, 96.0]),
        ]
        rot_frames = [
            (0, [-7.0]),
            (90, [7.0]),
            (180, [-7.0]),
        ]
    elif effect == "spring":
        pos_frames = [
            (0, [cx, cy + 28.0]),
            (35, [cx, cy - 28.0]),
            (70, [cx, cy + 16.0]),
            (105, [cx, cy - 10.0]),
            (140, [cx, cy + 5.0]),
            (180, [cx, cy + 28.0]),
        ]
    elif effect == "breath":
        scale_frames = [
            (0, [96.0, 96.0]),
            (90, [108.0, 108.0]),
            (180, [96.0, 96.0]),
        ]
        pos_frames = [
            (0, [cx, cy + 6.0]),
            (90, [cx, cy - 6.0]),
            (180, [cx, cy + 6.0]),
        ]
    elif effect == "nod":
        pos_frames = [
            (0, [cx, cy]),
            (25, [cx, cy + 18.0]),
            (50, [cx, cy]),
            (75, [cx, cy + 18.0]),
            (100, [cx, cy]),
            (180, [cx, cy]),
        ]
        rot_frames = [
            (0, [0.0]),
            (25, [6.0]),
            (50, [0.0]),
            (75, [6.0]),
            (100, [0.0]),
            (180, [0.0]),
        ]
    elif effect == "vibrate":
        pts = list(range(0, 181, 10))
        pos_frames = []
        for idx, t in enumerate(pts):
            if idx == 0 or idx == len(pts) - 1:
                pos_frames.append((t, [cx, cy]))
            else:
                dx = 7.0 if idx % 2 == 0 else -7.0
                dy = -5.0 if (idx // 2) % 2 == 0 else 5.0
                pos_frames.append((t, [cx + dx, cy + dy]))
    elif effect == "drift":
        pos_frames = [
            (0, [cx, cy]),
            (60, [cx + 22.0, cy - 16.0]),
            (120, [cx - 22.0, cy - 12.0]),
            (180, [cx, cy]),
        ]
        rot_frames = [
            (0, [0.0]),
            (60, [8.0]),
            (120, [-8.0]),
            (180, [0.0]),
        ]

    if effect == "spin":
        rot_prop = {
            "a": 1,
            "k": [
                {
                    "i": {"x": [0.5], "y": [0.5]},
                    "o": {"x": [0.5], "y": [0.5]},
                    "t": 0,
                    "s": [0.0],
                },
                {"t": DURATION_FRAMES, "s": [360.0]},
            ],
        }
    else:
        rot_prop = build_smooth_keyframes(rot_frames, is_scalar=True)

    return {
        "o": build_smooth_keyframes(op_frames, is_scalar=True),
        "r": rot_prop,
        "p": build_smooth_keyframes(pos_frames, is_scalar=False),
        "a": {"a": 0, "k": [0, 0, 0]},
        "s": build_smooth_keyframes(scale_frames, is_scalar=False),
    }


def create_tgs_sticker(image_bytes: bytes, effect: str) -> bytes:
    presets = [
        (72, 20),
        (60, 28),
        (48, 36),
        (38, 48),
        (30, 64),
    ]

    transform = generate_transform_for_effect(effect)

    for grid_size, color_step in presets:
        shapes, _, _ = image_to_vector_shapes(
            image_bytes, grid_size=grid_size, color_step=color_step
        )
        lottie_data = {
            "v": "5.7.4",
            "fr": FPS,
            "ip": 0,
            "op": DURATION_FRAMES,
            "w": CANVAS_SIZE,
            "h": CANVAS_SIZE,
            "nm": f"sticker_{effect}",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "Artwork",
                    "sr": 1,
                    "ks": transform,
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": DURATION_FRAMES,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie_data, separators=(",", ":")).encode("utf-8")
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
            gz.write(raw_json)
        tgs_bytes = buf.getvalue()

        if len(tgs_bytes) <= MAX_TGS_BYTES:
            logger.info(
                f"Generated TGS ({effect}): grid={grid_size}, size={len(tgs_bytes)} bytes"
            )
            return tgs_bytes

    return tgs_bytes


router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 <b>Привет!</b> Отправь мне любую картинку (фото или PNG-файл без фона), "
        "и я превращу её в плавный анимированный <b>.tgs</b> стикер (60 FPS) с 30 эффектами на выбор!"
    )


@router.message(F.photo)
async def handle_photo(message: Message, bot: Bot) -> None:
    photo = message.photo[-1]
    buf = io.BytesIO()
    await bot.download(photo, destination=buf)
    USER_IMAGES[message.from_user.id] = buf.getvalue()
    await message.answer(
        "✨ <b>Картинка получена!</b> Выбери эффект анимации:",
        reply_markup=build_keyboard(0),
    )


@router.message(F.document)
async def handle_document(message: Message, bot: Bot) -> None:
    doc = message.document
    if not doc.mime_type or not doc.mime_type.startswith("image/"):
        await message.answer("⚠️ Пожалуйста, отправь изображение (PNG, JPG, WEBP).")
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    USER_IMAGES[message.from_user.id] = buf.getvalue()
    await message.answer(
        "✨ <b>Файл получен!</b> Выбери эффект анимации:",
        reply_markup=build_keyboard(0),
    )


@router.callback_query(F.data == "noop")
async def handle_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("page:"))
async def handle_page(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    await callback.message.edit_reply_markup(reply_markup=build_keyboard(page))
    await callback.answer()


@router.callback_query(F.data.startswith("eff:"))
async def handle_effect(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    img_bytes = USER_IMAGES.get(user_id)
    if not img_bytes:
        await callback.answer(
            "Сначала отправь картинку в чат!", show_alert=True
        )
        return

    effect = callback.data.split(":", 1)[1]
    eff_name = EFFECT_NAMES.get(effect, effect)
    await callback.answer(f"Создаю стикер: {eff_name}...")

    try:
        tgs_bytes = await asyncio.to_thread(
            create_tgs_sticker, img_bytes, effect
        )
        filename = f"sticker_{effect}_{int(time.time())}.tgs"
        sticker_file = BufferedInputFile(tgs_bytes, filename=filename)

        await callback.message.answer_sticker(sticker=sticker_file)
        await callback.message.answer(
            f"✨ <b>Готово!</b> Эффект: <b>{eff_name}</b> (60 FPS)" + chr(10) + "Можешь сразу выбрать другой эффект ниже:",
            reply_markup=callback.message.reply_markup,
        )
    except Exception as exc:
        logger.exception("Failed to generate TGS sticker")
        await callback.message.answer(f"❌ Ошибка при создании стикера: {exc}")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Переменная окружения BOT_TOKEN не задана!")

    threading.Thread(target=start_health_server, daemon=True).start()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Bot polling started...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
