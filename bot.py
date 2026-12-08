import asyncio
import gzip
import io
import json
import logging
import math
import os
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageFilter
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

CANVAS_SIZE = 512
FPS = 60
DURATION_FRAMES = 120
MAX_TGS_BYTES = 63 * 1024
ITEMS_PER_PAGE = 6

EFFECTS: List[Dict[str, str]] = [
    {"id": "bounce", "label": "🦘 Прыжок", "keywords": "прыжок jump bounce"},
    {"id": "pulse", "label": "💓 Пульс", "keywords": "пульс pulse сердцебиение"},
    {"id": "jelly", "label": "🍮 Желе", "keywords": "желе jelly сквош"},
    {"id": "pendulum", "label": "🕰 Маятник", "keywords": "маятник pendulum качание"},
    {"id": "spin", "label": "🔄 Вращение", "keywords": "вращение spin кручение"},
    {"id": "shake", "label": "📳 Дрожь", "keywords": "дрожь shake тряска"},
    {"id": "float", "label": "🎈 Парение", "keywords": "парение float левитация"},
    {"id": "wave", "label": "🌊 Волна", "keywords": "волна wave"},
    {"id": "swing", "label": "🎐 Покачивание", "keywords": "покачивание swing"},
    {"id": "heartbeat", "label": "❤️ Сердцебиение", "keywords": "сердцебиение heartbeat"},
    {"id": "tada", "label": "🎉 Та-дам!", "keywords": "тадам tada фанфары"},
    {"id": "wobble", "label": "🥴 Шатание", "keywords": "шатание wobble"},
    {"id": "zoom_in_out", "label": "🔍 Приближение", "keywords": "приближение zoom зум"},
    {"id": "flip_h", "label": "🪞 Отражение X", "keywords": "отражение flip зеркало"},
    {"id": "spin_step", "label": "⚙️ Рывки 90°", "keywords": "рывки step дискретно"},
    {"id": "orbit", "label": "🪐 Орбита", "keywords": "орбита orbit круг"},
    {"id": "figure8", "label": "♾ Восьмёрка", "keywords": "восьмерка восьмёрка figure8"},
    {"id": "rubber", "label": "🫧 Резинка", "keywords": "резинка rubber батут"},
    {"id": "nod", "label": "🙇 Кивок", "keywords": "кивок nod"},
    {"id": "sway", "label": "🌿 На ветру", "keywords": "ветер sway ветерок"},
    {"id": "vibrate", "label": "⚡ Вибрация", "keywords": "вибрация vibrate ток"},
    {"id": "pop", "label": "💥 Всплеск", "keywords": "всплеск pop поп"},
    {"id": "drift", "label": "☁️ Дрейф", "keywords": "дрейф drift облако"},
    {"id": "pendulum_fast", "label": "⏱ Тик-так", "keywords": "тиктака тик так"},
    {"id": "breathe", "label": "🧘 Дыхание", "keywords": "дыхание breathe"},
    {"id": "glitch_shake", "label": "📺 Глитч", "keywords": "глитч glitch сбой"},
    {"id": "spiral_pulse", "label": "🌀 Вихрь", "keywords": "вихрь spiral"},
    {"id": "bell", "label": "🔔 Колокольчик", "keywords": "колокольчик bell звон"},
    {"id": "hop", "label": "🐇 Подскок", "keywords": "подскок hop заяц"},
    {"id": "tilt", "label": "📐 Наклон", "keywords": "наклон tilt"},
]

EFFECT_MAP = {e["id"]: e for e in EFFECTS}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format: str, *args: Any) -> None:
        return


def start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()


def build_keyboard(selected_id: str, page: int) -> InlineKeyboardMarkup:
    total_pages = math.ceil(len(EFFECTS) / ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * ITEMS_PER_PAGE
    chunk = EFFECTS[start : start + ITEMS_PER_PAGE]

    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        row = []
        for item in chunk[i : i + 2]:
            prefix = "✅ " if item["id"] == selected_id else ""
            row.append(
                InlineKeyboardButton(
                    text=f"{prefix}{item['label']}",
                    callback_data=f"eff:{item['id']}:{page}",
                )
            )
        rows.append(row)

    prev_page = (page - 1) % total_pages
    next_page = (page + 1) % total_pages
    rows.append(
        [
            InlineKeyboardButton("◀️ Назад", callback_data=f"page:{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{next_page}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def match_effect_from_text(text: str) -> Optional[str]:
    clean = text.strip().lower()
    if not clean:
        return None
    for eff in EFFECTS:
        if eff["id"] == clean or clean in eff["label"].lower():
            return eff["id"]
        for kw in eff["keywords"].split():
            if kw in clean:
                return eff["id"]
    return None


def douglas_peucker(points: np.ndarray, epsilon: float) -> np.ndarray:
    if len(points) < 3:
        return points
    start, end = points[0], points[-1]
    line_vec = end - start
    line_len = np.linalg.norm(line_vec)
    if line_len < 1e-6:
        dists = np.linalg.norm(points - start, axis=1)
    else:
        dists = np.abs(np.cross(line_vec, start - points)) / line_len
    max_idx = int(np.argmax(dists))
    if dists[max_idx] > epsilon:
        left = douglas_peucker(points[: max_idx + 1], epsilon)
        right = douglas_peucker(points[max_idx:], epsilon)
        return np.vstack((left[:-1], right))
    return np.vstack((start, end))


def trace_contours_moore(mask: np.ndarray) -> List[np.ndarray]:
    padded = np.pad(mask.astype(np.uint8), 1, mode="constant", constant_values=0)
    visited = np.zeros_like(padded, dtype=bool)
    contours: List[np.ndarray] = []

    dirs = [(-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1)]
    h, w = padded.shape

    for y in range(1, h - 1):
        for x in range(1, w - 1):
            if padded[y, x] == 1 and padded[y, x - 1] == 0 and not visited[y, x]:
                pts = []
                cx, cy = x, y
                back_dir = 6
                start_pos = (cx, cy)
                steps = 0
                max_steps = h * w * 2

                while steps < max_steps:
                    pts.append([cx - 1, cy - 1])
                    visited[cy, cx] = True
                    found = False
                    for i in range(8):
                        d = (back_dir + 1 + i) % 8
                        dy, dx = dirs[d]
                        nx, ny = cx + dx, cy + dy
                        if 0 <= ny < h and 0 <= nx < w and padded[ny, nx] == 1:
                            back_dir = (d + 4) % 8
                            cx, cy = nx, ny
                            found = True
                            break
                    steps += 1
                    if not found or ((cx, cy) == start_pos and len(pts) > 3):
                        break

                if len(pts) >= 4:
                    contours.append(np.array(pts, dtype=np.float32))
    return contours


def rgb_to_lottie_color(rgb: Tuple[int, int, int]) -> List[float]:
    return [
        round(rgb[0] / 255.0, 3),
        round(rgb[1] / 255.0, 3),
        round(rgb[2] / 255.0, 3),
        1,
    ]


def extract_vector_shapes(
    img: Image.Image, max_colors: int = 12, work_size: int = 180, epsilon: float = 1.4
) -> List[Dict[str, Any]]:
    rgba = img.convert("RGBA")
    bbox = rgba.getbbox()
    if bbox:
        rgba = rgba.crop(bbox)

    w, h = rgba.size
    scale = work_size / max(w, h)
    nw, nh = max(16, int(w * scale)), max(16, int(h * scale))
    small = rgba.resize((nw, nh), Image.Resampling.LANCZOS)

    arr = np.array(small)
    alpha = arr[:, :, 3]
    fg_mask = alpha > 90
    if not np.any(fg_mask):
        return []

    rgb_img = Image.fromarray(arr[:, :, :3], mode="RGB")
    quantized = rgb_img.quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT)
    q_arr = np.array(quantized)
    palette = quantized.getpalette()

    shapes: List[Dict[str, Any]] = []
    unique_idxs, counts = np.unique(q_arr[fg_mask], return_counts=True)
    order = np.argsort(-counts)

    for idx in unique_idxs[order]:
        if counts[np.where(unique_idxs == idx)[0][0]] < 12:
            continue
        color_rgb = (
            palette[idx * 3],
            palette[idx * 3 + 1],
            palette[idx * 3 + 2],
        )
        layer_mask = (q_arr == idx) & fg_mask
        mask_img = Image.fromarray((layer_mask * 255).astype(np.uint8)).filter(
            ImageFilter.MedianFilter(size=3)
        )
        clean_mask = np.array(mask_img) > 127
        contours = trace_contours_moore(clean_mask)

        for cnt in contours:
            if len(cnt) < 5:
                continue
            simp = douglas_peucker(cnt, epsilon=epsilon)
            if len(simp) < 3:
                continue

            norm_pts = simp - np.array([nw / 2.0, nh / 2.0])
            vertices = [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in norm_pts]
            zeros = [[0, 0] for _ in vertices]

            path_item = {
                "ty": "sh",
                "d": 1,
                "ks": {
                    "a": 0,
                    "k": {
                        "i": zeros,
                        "o": zeros,
                        "v": vertices,
                        "c": True,
                    },
                },
                "nm": "Path",
            }
            fill_item = {
                "ty": "fl",
                "c": {"a": 0, "k": rgb_to_lottie_color(color_rgb)},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "nm": "Fill",
            }
            group_item = {
                "ty": "gr",
                "it": [
                    path_item,
                    fill_item,
                    {
                        "ty": "tr",
                        "p": {"a": 0, "k": [0, 0]},
                        "a": {"a": 0, "k": [0, 0]},
                        "s": {"a": 0, "k": [100, 100]},
                        "r": {"a": 0, "k": 0},
                        "o": {"a": 0, "k": 100},
                    },
                ],
                "nm": f"Shape_{idx}",
            }
            shapes.append(group_item)

    return shapes


def build_keyframes(effect_id: str, base_scale: float) -> Tuple[Any, Any, Any]:
    steps = 24
    pos_keys = []
    scale_keys = []
    rot_keys = []

    cx, cy = 256.0, 256.0

    for i in range(steps + 1):
        t = int(round(i * DURATION_FRAMES / steps))
        phase = (i / steps) * 2.0 * math.pi
        s1 = math.sin(phase)
        c1 = math.cos(phase)
        s2 = math.sin(2.0 * phase)

        dx, dy = 0.0, 0.0
        sx, sy = base_scale, base_scale
        rot = 0.0

        if effect_id == "bounce":
            dy = -abs(s1) * 38.0 + 18.0
            squash = 1.0 - 0.08 * math.cos(2.0 * phase)
            sx = base_scale * (2.0 - squash)
            sy = base_scale * squash
        elif effect_id == "pulse":
            factor = 1.0 + 0.11 * s1
            sx = sy = base_scale * factor
        elif effect_id == "jelly":
            sx = base_scale * (1.0 + 0.14 * s1)
            sy = base_scale * (1.0 - 0.14 * s1)
            rot = 4.0 * s2
        elif effect_id == "pendulum":
            rot = 16.0 * s1
            dx = 18.0 * s1
        elif effect_id == "spin":
            rot = (i / steps) * 360.0
        elif effect_id == "shake":
            dx = 14.0 * math.sin(6.0 * phase)
            rot = 5.0 * math.cos(6.0 * phase)
        elif effect_id == "float":
            dy = 22.0 * s1
            rot = 4.0 * c1
        elif effect_id == "wave":
            dx = 16.0 * s1
            dy = 12.0 * s2
            rot = 8.0 * c1
        elif effect_id == "swing":
            rot = 12.0 * s1
            dy = 8.0 * abs(s1)
        elif effect_id == "heartbeat":
            beat = max(0.0, math.sin(phase)) ** 4 + 0.6 * (max(0.0, math.sin(phase - 0.8)) ** 4)
            sx = sy = base_scale * (0.95 + 0.16 * beat)
        elif effect_id == "tada":
            rot = 12.0 * math.sin(4.0 * phase) * (0.5 + 0.5 * s1)
            sx = sy = base_scale * (1.0 + 0.1 * s1)
        elif effect_id == "wobble":
            dx = 20.0 * s1
            rot = -10.0 * s1
        elif effect_id == "zoom_in_out":
            sx = sy = base_scale * (0.88 + 0.18 * (0.5 + 0.5 * s1))
        elif effect_id == "flip_h":
            sx = base_scale * c1
            sy = base_scale
        elif effect_id == "spin_step":
            rot = (int((i / steps) * 4) % 4) * 90.0
        elif effect_id == "orbit":
            dx = 22.0 * c1
            dy = 22.0 * s1
        elif effect_id == "figure8":
            dx = 26.0 * s1
            dy = 14.0 * s2
        elif effect_id == "rubber":
            sx = base_scale * (1.0 + 0.18 * s2)
            sy = base_scale * (1.0 - 0.15 * s2)
        elif effect_id == "nod":
            dy = 16.0 * s2
            rot = 6.0 * s2
        elif effect_id == "sway":
            dx = 15.0 * s1
            rot = 9.0 * s1
        elif effect_id == "vibrate":
            dx = 8.0 * math.sin(8.0 * phase)
            dy = 6.0 * math.cos(8.0 * phase)
        elif effect_id == "pop":
            sx = sy = base_scale * (1.0 + 0.14 * abs(s1))
            dy = -14.0 * abs(s1)
        elif effect_id == "drift":
            dx = 18.0 * s1
            dy = 14.0 * c1
        elif effect_id == "pendulum_fast":
            rot = 14.0 * s2
        elif effect_id == "breathe":
            sx = sy = base_scale * (0.96 + 0.08 * (0.5 + 0.5 * s1))
        elif effect_id == "glitch_shake":
            dx = 16.0 * math.sin(7.0 * phase) if i % 3 == 0 else 0.0
            sx = base_scale * (1.08 if i % 4 == 0 else 1.0)
        elif effect_id == "spiral_pulse":
            rot = (i / steps) * 360.0
            sx = sy = base_scale * (0.9 + 0.12 * s1)
        elif effect_id == "bell":
            rot = 18.0 * math.sin(3.0 * phase)
        elif effect_id == "hop":
            dy = -abs(s2) * 32.0 + 15.0
            dx = 10.0 * s1
        elif effect_id == "tilt":
            rot = 15.0 * s1

        pos_keys.append({"t": t, "s": [round(cx + dx, 2), round(cy + dy, 2), 0]})
        scale_keys.append({"t": t, "s": [round(sx, 2), round(sy, 2), 100]})
        rot_keys.append({"t": t, "s": [round(rot, 2)]})

    return (
        {"a": 1, "k": pos_keys},
        {"a": 1, "k": scale_keys},
        {"a": 1, "k": rot_keys},
    )


def generate_tgs_bytes(img: Image.Image, effect_id: str) -> bytes:
    quality_steps = [
        (12, 180, 1.3),
        (9, 150, 1.7),
        (7, 130, 2.2),
        (5, 110, 2.8),
        (4, 96, 3.5),
    ]

    for max_colors, work_size, eps in quality_steps:
        shapes = extract_vector_shapes(
            img, max_colors=max_colors, work_size=work_size, epsilon=eps
        )
        if not shapes:
            shapes = [
                {
                    "ty": "gr",
                    "it": [
                        {
                            "ty": "el",
                            "p": {"a": 0, "k": [0, 0]},
                            "s": {"a": 0, "k": [120, 120]},
                        },
                        {
                            "ty": "fl",
                            "c": {"a": 0, "k": [0.2, 0.7, 0.9, 1]},
                            "o": {"a": 0, "k": 100},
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
            ]

        safe_canvas = 390.0 if effect_id in ("spin", "spiral_pulse", "orbit", "pendulum") else 420.0
        base_scale = round((safe_canvas / work_size) * 100.0, 2)
        pos_ks, scale_ks, rot_ks = build_keyframes(effect_id, base_scale)

        lottie_dict = {
            "v": "5.5.2",
            "fr": FPS,
            "ip": 0,
            "op": DURATION_FRAMES,
            "w": CANVAS_SIZE,
            "h": CANVAS_SIZE,
            "nm": "TGS_Sticker",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "StickerLayer",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 0, "k": 100},
                        "r": rot_ks,
                        "p": pos_ks,
                        "a": {"a": 0, "k": [0, 0, 0]},
                        "s": scale_ks,
                    },
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": DURATION_FRAMES,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(gz_bytes) <= MAX_TGS_BYTES:
            return gz_bytes

    return gz_bytes


async def send_generated_sticker(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    img: Image.Image,
    effect_id: str,
    page: int = 0,
) -> None:
    eff = EFFECT_MAP.get(effect_id, EFFECTS[0])
    tgs_data = await asyncio.to_thread(generate_tgs_bytes, img, eff["id"])

    sticker_file = io.BytesIO(tgs_data)
    sticker_file.name = "sticker.tgs"

    await context.bot.send_sticker(chat_id=chat_id, sticker=sticker_file)

    size_kb = len(tgs_data) / 1024.0
    caption = (
        f"✨ Эффект: <b>{eff['label']}</b>
"
        f"📦 Размер: <b>{size_kb:.1f} КБ</b> (512×512, 60 FPS)
"
        f"Выбери другой эффект кнопками ниже или напиши название в чат:"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=caption,
        parse_mode="HTML",
        reply_markup=build_keyboard(eff["id"], page),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    context.user_data.setdefault("effect", "bounce")
    context.user_data.setdefault("page", 0)
    await update.message.reply_text(
        "👋 Отправь картинку (PNG, JPG или WEBP) — я превращу её в живой <b>TGS-стикер</b>!
"
        "Можешь сразу указать эффект в подписи (например: <i>прыжок</i>, <i>вращение</i>, <i>желе</i>).",
        parse_mode="HTML",
        reply_markup=build_keyboard(context.user_data["effect"], 0),
    )


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return

    file_obj = None
    if msg.photo:
        file_obj = await msg.photo[-1].get_file()
    elif msg.document:
        mime = (msg.document.mime_type or "").lower()
        fname = (msg.document.file_name or "").lower()
        if "tgsticker" in mime or fname.endswith(".tgs"):
            await msg.reply_text(
                "⚠️ Это уже готовый <b>.tgs</b> стикер. Отправь обычную картинку (PNG, JPG или WEBP), чтобы я создал новый стикер.",
                parse_mode="HTML",
            )
            return
        if not (
            mime.startswith("image/")
            or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))
        ):
            await msg.reply_text(
                "❌ Неподдерживаемый формат. Отправьте изображение в формате <b>PNG, JPG или WEBP</b>.",
                parse_mode="HTML",
            )
            return
        file_obj = await msg.document.get_file()

    if not file_obj:
        return

    status_msg = await msg.reply_text("⏳ Собираю векторный TGS-стикер...")
    try:
        buf = io.BytesIO()
        await file_obj.download_to_memory(out=buf)
        buf.seek(0)
        img = Image.open(buf).convert("RGBA")

        context.user_data["last_image"] = img
        if msg.caption:
            matched = match_effect_from_text(msg.caption)
            if matched:
                context.user_data["effect"] = matched

        effect_id = context.user_data.get("effect", "bounce")
        page = context.user_data.get("page", 0)

        await send_generated_sticker(msg.chat_id, context, img, effect_id, page)
    except Exception as exc:
        logger.exception("Ошибка при генерации стикера: %s", exc)
        await msg.reply_text("❌ Не удалось обработать изображение. Попробуй другой файл.")
    finally:
        try:
            await status_msg.delete()
        except Exception:
            pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return

    matched = match_effect_from_text(msg.text)
    if not matched:
        await msg.reply_text(
            "🤔 Не узнал эффект. Нажми на одну из кнопок или напиши, например: <b>прыжок</b>, <b>вращение</b>, <b>желе</b>, <b>пульс</b>.",
            parse_mode="HTML",
            reply_markup=build_keyboard(
                context.user_data.get("effect", "bounce"),
                context.user_data.get("page", 0),
            ),
        )
        return

    context.user_data["effect"] = matched
    idx = next((i for i, e in enumerate(EFFECTS) if e["id"] == matched), 0)
    page = idx // ITEMS_PER_PAGE
    context.user_data["page"] = page

    last_img: Optional[Image.Image] = context.user_data.get("last_image")
    if last_img is None:
        eff = EFFECT_MAP[matched]
        await msg.reply_text(
            f"✅ Выбран эффект <b>{eff['label']}</b>. Теперь отправь картинку!",
            parse_mode="HTML",
            reply_markup=build_keyboard(matched, page),
        )
        return

    status_msg = await msg.reply_text("⏳ Применяю эффект...")
    try:
        await send_generated_sticker(msg.chat_id, context, last_img, matched, page)
    finally:
        try:
            await status_msg.delete()
        except Exception:
            pass


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    data = query.data
    if data == "noop":
        return

    if data.startswith("page:"):
        page = int(data.split(":")[1])
        context.user_data["page"] = page
        effect_id = context.user_data.get("effect", "bounce")
        await query.edit_message_reply_markup(reply_markup=build_keyboard(effect_id, page))
        return

    if data.startswith("eff:"):
        _, effect_id, page_str = data.split(":")
        page = int(page_str)
        context.user_data["effect"] = effect_id
        context.user_data["page"] = page

        last_img: Optional[Image.Image] = context.user_data.get("last_image")
        if last_img is None:
            await query.edit_message_reply_markup(
                reply_markup=build_keyboard(effect_id, page)
            )
            return

        await send_generated_sticker(
            query.message.chat_id, context, last_img, effect_id, page
        )


def main() -> None:
    start_health_server()
    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(
        MessageHandler(filters.PHOTO | filters.Document.ALL, handle_image)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
