import os
import io
import math
import gzip
import json
import asyncio
import logging
from PIL import Image
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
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
PORT = int(os.getenv("PORT", 10000))

USER_IMAGES: dict[int, bytes] = {}

EFFECTS = [
    ("pulse", "💓 Пульсация"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("float", "☁️ Парение"),
    ("bounce", "🏀 Прыжки"),
    ("jelly", "🍮 Желе"),
    ("wobble", "〰️ Покачивание"),
    ("swing", "🔔 Маятник"),
    ("shake", "📳 Тряска"),
    ("vibrate", "⚡ Вибрация"),
    ("nod", "🙂 Кивок"),
    ("spin_cw", "🔄 Вращение вправо"),
    ("spin_ccw", "🔃 Вращение влево"),
    ("tilt_wave", "🌊 Волна наклона"),
    ("zoom_in_out", "🔍 Приближение"),
    ("pop_in", "💥 Появление Pop"),
    ("rubber", "🎈 Резинка"),
    ("tada", "🎉 Та-дам!"),
    ("jello_h", "↔️ Сдвиг-желе"),
    ("flip_h", "🪞 Отражение X"),
    ("flip_v", "🔃 Отражение Y"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾️ Восьмёрка"),
    ("zigzag", "⚡ Зигзаг"),
    ("slide_lr", "↔️ Влево-вправо"),
    ("slide_ud", "↕️ Вверх-вниз"),
    ("sway_pop", "💃 Танец"),
    ("glitch", "📺 Глитч"),
    ("breathe", "🌬️ Дыхание"),
    ("spring", "🌀 Пружина"),
    ("disco", "🪩 Диско"),
]


def get_effects_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    per_page = 10
    total_pages = math.ceil(len(EFFECTS) / per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    end = start + per_page
    chunk = EFFECTS[start:end]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff_id, eff_name in chunk[i : i + 2]:
            row.append(
                InlineKeyboardButton(
                    text=eff_name,
                    callback_data=f"eff:{eff_id}:{page}",
                )
            )
        rows.append(row)

    nav_row = []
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


def image_to_vector_shapes(img_bytes: bytes, max_gz_bytes: int = 52000) -> tuple[list, int, int]:
    """
    Преобразует PNG/WebP/JPEG с прозрачностью в оптимизированные векторные шейпы Lottie (ty: 4)
    с горизонтальным RLE-объединением пикселей, чтобы Telegram rlottie отрисовывал картинку
    без блокировки растровых ассетов и укладывался в лимит 64 КБ.
    """
    im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)

    orig_w, orig_h = im.size
    canvas_size = 512.0
    scale_fit = min((canvas_size * 0.72) / max(orig_w, 1), (canvas_size * 0.72) / max(orig_h, 1))
    target_w = orig_w * scale_fit
    target_h = orig_h * scale_fit

    for grid_dim in [84, 72, 60, 50, 42]:
        ratio = min(grid_dim / max(orig_w, 1), grid_dim / max(orig_h, 1))
        gw = max(1, int(round(orig_w * ratio)))
        gh = max(1, int(round(orig_h * ratio)))

        small = im.resize((gw, gh), Image.Resampling.LANCZOS)
        rgb_q = small.convert("RGB").quantize(colors=48, method=Image.Quantize.MEDIANCUT).convert("RGB")
        alpha = small.getchannel("A")

        px_w = target_w / gw
        px_h = target_h / gh
        offset_x = -target_w / 2.0
        offset_y = -target_h / 2.0

        color_groups: dict[tuple[int, int, int, int], list[tuple[float, float, float, float]]] = {}

        for y in range(gh):
            x = 0
            while x < gw:
                a_val = alpha.getpixel((x, y))
                if a_val < 40:
                    x += 1
                    continue

                a_bucket = 255 if a_val >= 220 else (190 if a_val >= 150 else 110)
                r, g, b = rgb_q.getpixel((x, y))
                key = (r, g, b, a_bucket)

                run_len = 1
                while x + run_len < gw:
                    na = alpha.getpixel((x + run_len, y))
                    if na < 40:
                        break
                    na_bucket = 255 if na >= 220 else (190 if na >= 150 else 110)
                    nr, ng, nb = rgb_q.getpixel((x + run_len, y))
                    if (nr, ng, nb, na_bucket) == key:
                        run_len += 1
                    else:
                        break

                rect_w = run_len * px_w + 0.35
                rect_h = px_h + 0.35
                cx = offset_x + (x + run_len / 2.0) * px_w
                cy = offset_y + (y + 0.5) * px_h

                color_groups.setdefault(key, []).append((cx, cy, rect_w, rect_h))
                x += run_len

        shapes = []
        for (r, g, b, a_bucket), rects in color_groups.items():
            group_items = []
            for cx, cy, rw, rh in rects:
                group_items.append(
                    {
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [round(rw, 2), round(rh, 2)]},
                        "p": {"a": 0, "k": [round(cx, 2), round(cy, 2)]},
                        "r": {"a": 0, "k": 0},
                    }
                )
            group_items.append(
                {
                    "ty": "fl",
                    "c": {
                        "a": 0,
                        "k": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1],
                    },
                    "o": {"a": 0, "k": round((a_bucket / 255.0) * 100, 1)},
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

        test_raw = json.dumps(shapes, separators=(",", ":")).encode("utf-8")
        test_gz = gzip.compress(test_raw, compresslevel=9)
        if len(test_gz) <= max_gz_bytes or grid_dim == 42:
            return shapes, gw, gh

    return [], 0, 0


def build_smooth_keyframes(points: list[tuple[int, list[float]]], linear: bool = False) -> dict:
    """
    Строит плавные ключевые кадры Lottie 60 FPS с кубическими кривыми Безье (ease-in-out).
    """
    if len(points) == 1:
        return {"a": 0, "k": points[0][1]}

    dim = len(points[0][1])
    kfs = []
    for idx, (frame, val) in enumerate(points):
        kf: dict = {"t": frame, "s": val}
        if idx < len(points) - 1:
            if linear:
                kf["i"] = {"x": [0.5] * dim, "y": [0.5] * dim}
                kf["o"] = {"x": [0.5] * dim, "y": [0.5] * dim}
            else:
                kf["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
                kf["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
        kfs.append(kf)

    return {"a": 1, "k": kfs}


def build_effect_transform(effect_id: str, total_frames: int = 180) -> dict:
    """
    Генерирует трансформации (p, s, r, o) для 60 FPS (180 кадров = 3.0 сек)
    с бесшовным зацикливанием (кадр 0 == кадр 180).
    """
    cx, cy = 256.0, 256.0
    pos_pts = [(0, [cx, cy]), (total_frames, [cx, cy])]
    scale_pts = [(0, [100.0, 100.0]), (total_frames, [100.0, 100.0])]
    rot_pts = [(0, [0.0]), (total_frames, [0.0])]
    op_pts = [(0, [100.0]), (total_frames, [100.0])]
    linear_rot = False

    if effect_id == "pulse":
        scale_pts = [
            (0, [100.0, 100.0]),
            (45, [114.0, 114.0]),
            (90, [100.0, 100.0]),
            (135, [114.0, 114.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "heartbeat":
        scale_pts = [
            (0, [100.0, 100.0]),
            (18, [118.0, 118.0]),
            (36, [98.0, 98.0]),
            (54, [112.0, 112.0]),
            (80, [100.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "float":
        pos_pts = [
            (0, [cx, cy]),
            (45, [cx, cy - 18.0]),
            (90, [cx, cy]),
            (135, [cx, cy + 18.0]),
            (180, [cx, cy]),
        ]
    elif effect_id == "bounce":
        pos_pts = [
            (0, [cx, cy + 12.0]),
            (30, [cx, cy - 32.0]),
            (60, [cx, cy + 12.0]),
            (90, [cx, cy - 22.0]),
            (120, [cx, cy + 12.0]),
            (150, [cx, cy - 12.0]),
            (180, [cx, cy + 12.0]),
        ]
        scale_pts = [
            (0, [108.0, 92.0]),
            (30, [95.0, 106.0]),
            (60, [106.0, 94.0]),
            (90, [97.0, 104.0]),
            (120, [104.0, 96.0]),
            (150, [99.0, 102.0]),
            (180, [108.0, 92.0]),
        ]
    elif effect_id == "jelly":
        scale_pts = [
            (0, [100.0, 100.0]),
            (25, [118.0, 84.0]),
            (50, [86.0, 115.0]),
            (75, [110.0, 91.0]),
            (100, [94.0, 107.0]),
            (130, [103.0, 97.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "wobble":
        rot_pts = [
            (0, [0.0]),
            (30, [-10.0]),
            (60, [10.0]),
            (90, [-7.0]),
            (120, [7.0]),
            (150, [-3.0]),
            (180, [0.0]),
        ]
    elif effect_id == "swing":
        rot_pts = [
            (0, [-14.0]),
            (45, [14.0]),
            (90, [-14.0]),
            (135, [14.0]),
            (180, [-14.0]),
        ]
    elif effect_id == "shake":
        pts = [(0, [cx, cy])]
        for step in range(1, 18):
            dx = 9.0 if step % 2 == 1 else -9.0
            pts.append((step * 10, [cx + dx, cy]))
        pts.append((180, [cx, cy]))
        pos_pts = pts
    elif effect_id == "vibrate":
        pts = [(0, [cx, cy])]
        offsets = [(4, -3), (-4, 3), (3, 4), (-3, -4)]
        for step in range(1, 30):
            ox, oy = offsets[step % 4]
            pts.append((step * 6, [cx + ox, cy + oy]))
        pts.append((180, [cx, cy]))
        pos_pts = pts
    elif effect_id == "nod":
        rot_pts = [
            (0, [0.0]),
            (30, [12.0]),
            (60, [-4.0]),
            (90, [10.0]),
            (120, [0.0]),
            (180, [0.0]),
        ]
        pos_pts = [
            (0, [cx, cy]),
            (30, [cx, cy + 12.0]),
            (60, [cx, cy - 4.0]),
            (90, [cx, cy + 10.0]),
            (120, [cx, cy]),
            (180, [cx, cy]),
        ]
    elif effect_id == "spin_cw":
        rot_pts = [(0, [0.0]), (180, [360.0])]
        linear_rot = True
    elif effect_id == "spin_ccw":
        rot_pts = [(0, [0.0]), (180, [-360.0])]
        linear_rot = True
    elif effect_id == "tilt_wave":
        rot_pts = [
            (0, [0.0]),
            (45, [12.0]),
            (90, [0.0]),
            (135, [-12.0]),
            (180, [0.0]),
        ]
        pos_pts = [
            (0, [cx, cy]),
            (45, [cx + 14.0, cy - 10.0]),
            (90, [cx, cy]),
            (135, [cx - 14.0, cy - 10.0]),
            (180, [cx, cy]),
        ]
    elif effect_id == "zoom_in_out":
        scale_pts = [
            (0, [85.0, 85.0]),
            (90, [118.0, 118.0]),
            (180, [85.0, 85.0]),
        ]
    elif effect_id == "pop_in":
        scale_pts = [
            (0, [20.0, 20.0]),
            (28, [116.0, 116.0]),
            (45, [95.0, 95.0]),
            (60, [103.0, 103.0]),
            (75, [100.0, 100.0]),
            (155, [100.0, 100.0]),
            (180, [20.0, 20.0]),
        ]
        op_pts = [
            (0, [0.0]),
            (15, [100.0]),
            (160, [100.0]),
            (180, [0.0]),
        ]
    elif effect_id == "rubber":
        scale_pts = [
            (0, [100.0, 100.0]),
            (30, [126.0, 76.0]),
            (60, [78.0, 124.0]),
            (90, [114.0, 88.0]),
            (120, [92.0, 108.0]),
            (150, [104.0, 96.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "tada":
        scale_pts = [
            (0, [100.0, 100.0]),
            (20, [90.0, 90.0]),
            (45, [115.0, 115.0]),
            (135, [115.0, 115.0]),
            (180, [100.0, 100.0]),
        ]
        rot_pts = [
            (0, [0.0]),
            (20, [-6.0]),
            (45, [8.0]),
            (65, [-8.0]),
            (85, [8.0]),
            (105, [-8.0]),
            (125, [6.0]),
            (180, [0.0]),
        ]
    elif effect_id == "jello_h":
        pos_pts = [
            (0, [cx, cy]),
            (30, [cx + 18.0, cy]),
            (60, [cx - 14.0, cy]),
            (90, [cx + 10.0, cy]),
            (120, [cx - 6.0, cy]),
            (150, [cx + 3.0, cy]),
            (180, [cx, cy]),
        ]
        scale_pts = [
            (0, [100.0, 100.0]),
            (30, [112.0, 90.0]),
            (60, [90.0, 110.0]),
            (90, [106.0, 95.0]),
            (120, [96.0, 104.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "flip_h":
        scale_pts = [
            (0, [100.0, 100.0]),
            (45, [5.0, 100.0]),
            (90, [-100.0, 100.0]),
            (135, [5.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "flip_v":
        scale_pts = [
            (0, [100.0, 100.0]),
            (45, [100.0, 5.0]),
            (90, [100.0, -100.0]),
            (135, [100.0, 5.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "orbit":
        pts = []
        r_orb = 20.0
        for step in range(13):
            f = step * 15
            ang = (step / 12.0) * 2.0 * math.pi
            pts.append((f, [round(cx + r_orb * math.cos(ang), 2), round(cy + r_orb * math.sin(ang), 2)]))
        pos_pts = pts
    elif effect_id == "figure8":
        pts = []
        for step in range(13):
            f = step * 15
            t = (step / 12.0) * 2.0 * math.pi
            dx = 26.0 * math.sin(t)
            dy = 14.0 * math.sin(2.0 * t)
            pts.append((f, [round(cx + dx, 2), round(cy + dy, 2)]))
        pos_pts = pts
    elif effect_id == "zigzag":
        pos_pts = [
            (0, [cx - 20.0, cy - 16.0]),
            (30, [cx + 20.0, cy - 8.0]),
            (60, [cx - 20.0, cy]),
            (90, [cx + 20.0, cy + 8.0]),
            (120, [cx - 20.0, cy + 16.0]),
            (150, [cx + 10.0, cy]),
            (180, [cx - 20.0, cy - 16.0]),
        ]
    elif effect_id == "slide_lr":
        pos_pts = [
            (0, [cx - 26.0, cy]),
            (90, [cx + 26.0, cy]),
            (180, [cx - 26.0, cy]),
        ]
    elif effect_id == "slide_ud":
        pos_pts = [
            (0, [cx, cy - 26.0]),
            (90, [cx, cy + 26.0]),
            (180, [cx, cy - 26.0]),
        ]
    elif effect_id == "sway_pop":
        rot_pts = [
            (0, [-10.0]),
            (45, [10.0]),
            (90, [-10.0]),
            (135, [10.0]),
            (180, [-10.0]),
        ]
        scale_pts = [
            (0, [96.0, 96.0]),
            (45, [110.0, 110.0]),
            (90, [96.0, 96.0]),
            (135, [110.0, 110.0]),
            (180, [96.0, 96.0]),
        ]
    elif effect_id == "glitch":
        pos_pts = [
            (0, [cx, cy]),
            (30, [cx, cy]),
            (34, [cx + 16.0, cy - 4.0]),
            (38, [cx - 14.0, cy + 5.0]),
            (42, [cx, cy]),
            (110, [cx, cy]),
            (114, [cx - 18.0, cy - 3.0]),
            (118, [cx + 12.0, cy + 4.0]),
            (122, [cx, cy]),
            (180, [cx, cy]),
        ]
        scale_pts = [
            (0, [100.0, 100.0]),
            (30, [100.0, 100.0]),
            (34, [115.0, 88.0]),
            (42, [100.0, 100.0]),
            (110, [100.0, 100.0]),
            (114, [88.0, 114.0]),
            (122, [100.0, 100.0]),
            (180, [100.0, 100.0]),
        ]
    elif effect_id == "breathe":
        scale_pts = [
            (0, [94.0, 94.0]),
            (90, [108.0, 108.0]),
            (180, [94.0, 94.0]),
        ]
        op_pts = [
            (0, [85.0]),
            (90, [100.0]),
            (180, [85.0]),
        ]
    elif effect_id == "spring":
        pos_pts = [
            (0, [cx, cy + 24.0]),
            (25, [cx, cy - 28.0]),
            (50, [cx, cy + 16.0]),
            (75, [cx, cy - 12.0]),
            (100, [cx, cy + 6.0]),
            (125, [cx, cy - 3.0]),
            (150, [cx, cy]),
            (180, [cx, cy + 24.0]),
        ]
    elif effect_id == "disco":
        rot_pts = [
            (0, [0.0]),
            (45, [15.0]),
            (90, [0.0]),
            (135, [-15.0]),
            (180, [0.0]),
        ]
        scale_pts = [
            (0, [95.0, 95.0]),
            (30, [112.0, 112.0]),
            (60, [95.0, 95.0]),
            (90, [112.0, 112.0]),
            (120, [95.0, 95.0]),
            (150, [112.0, 112.0]),
            (180, [95.0, 95.0]),
        ]

    return {
        "a": {"a": 0, "k": [0, 0]},
        "p": build_smooth_keyframes(pos_pts),
        "s": build_smooth_keyframes(scale_pts),
        "r": build_smooth_keyframes(rot_pts, linear=linear_rot),
        "o": build_smooth_keyframes(op_pts),
    }


def generate_tgs_sticker(img_bytes: bytes, effect_id: str) -> bytes:
    """
    Собирает полноценный анимированный стикер Telegram (.tgs):
    - 512x512
    - 60 FPS (fr: 60), 180 кадров (3.0 сек)
    - 100% нативные векторные шейпы (ty: 4)
    - GZIP-сжатый JSON <= 64 КБ
    """
    shapes, _, _ = image_to_vector_shapes(img_bytes, max_gz_bytes=56000)
    total_frames = 180
    ks = build_effect_transform(effect_id, total_frames=total_frames)

    lottie_doc = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": total_frames,
        "w": 512,
        "h": 512,
        "nm": f"sticker_{effect_id}",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "VectorArt",
                "sr": 1,
                "ks": ks,
                "ao": 0,
                "shapes": shapes,
                "ip": 0,
                "op": total_frames,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 <b>Привет! Я бот для создания плавных 60 FPS анимированных стикеров (.tgs) для Telegram.</b>\n\n"
        "📎 Отправь мне любую картинку (желательно PNG с прозрачным фоном, логотип или надпись — как фото или как файл), "
        "а затем выбери один из <b>30 эффектов анимации</b>!"
    )


@dp.message(F.photo)
async def handle_photo(message: Message, bot: Bot):
    photo = message.photo[-1]
    buf = io.BytesIO()
    await bot.download(photo, destination=buf)
    USER_IMAGES[message.from_user.id] = buf.getvalue()

    await message.answer(
        "✅ Картинка получена! Выбери эффект анимации (60 FPS):",
        reply_markup=get_effects_keyboard(page=0),
    )


@dp.message(F.document)
async def handle_document(message: Message, bot: Bot):
    doc = message.document
    if not doc.mime_type or not doc.mime_type.startswith("image/"):
        await message.answer("⚠️ Пожалуйста, отправь файл изображения (PNG, WebP или JPG).")
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    USER_IMAGES[message.from_user.id] = buf.getvalue()

    await message.answer(
        "✅ Изображение получено! Выбери эффект анимации (60 FPS):",
        reply_markup=get_effects_keyboard(page=0),
    )


@dp.callback_query(F.data == "noop")
async def handle_noop(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data.startswith("page:"))
async def handle_page(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    await callback.message.edit_reply_markup(reply_markup=get_effects_keyboard(page=page))
    await callback.answer()


@dp.callback_query(F.data.startswith("eff:"))
async def handle_effect(callback: CallbackQuery):
    user_id = callback.from_user.id
    img_bytes = USER_IMAGES.get(user_id)
    if not img_bytes:
        await callback.answer("⚠️ Сначала отправь картинку!", show_alert=True)
        return

    _, eff_id, page_str = callback.data.split(":")
    page = int(page_str)
    eff_name = dict(EFFECTS).get(eff_id, eff_id)

    await callback.answer(f"⏳ Создаю 60 FPS стикер: {eff_name}...")

    try:
        tgs_bytes = await asyncio.to_thread(generate_tgs_sticker, img_bytes, eff_id)
        sticker_file = BufferedInputFile(tgs_bytes, filename=f"sticker_{eff_id}.tgs")
        await callback.message.answer_sticker(sticker=sticker_file)
        await callback.message.answer(
            f"✨ <b>Готово!</b> Эффект: <b>{eff_name}</b> (60 FPS)\n"
            "Выбери другой эффект для этой же картинки или отправь новую:",
            reply_markup=get_effects_keyboard(page=page),
        )
    except Exception as e:
        logger.exception("Ошибка генерации TGS")
        await callback.message.answer(f"❌ Не удалось создать стикер: {e}")


async def health_check(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"HTTP healthcheck server started on port {PORT}")

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
