import asyncio
import gzip
import io
import json
import logging
import math
import os
import traceback

import cv2
import numpy as np
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageFilter

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

USER_IMAGES: dict[int, bytes] = {}

PRESETS = {
    "coin": ("🪙 Монетка", "Крутится как монетка", False),
    "flip": ("🤸 Сальто 360°", "Сальто 360", True),
    "giggle": ("😂 Хихикает", "Хихикает", True),
    "jump": ("🥳 Прыжки (желе)", "Прыгает от радости", True),
    "angry": ("😡 Злится (дрожь)", "Злится и дрожит", False),
    "sad": ("😢 Грустный вздох", "Грустный вздох", False),
    "scared": ("😱 Испуг", "Испугался", True),
    "heart": ("💓 Сердцебиение", "Сердцебиение", False),
    "wave": ("🌊 Волна", "Плавная волна", False),
    "fade": ("✨ Появление", "Появление из прозрачности", False),
    "neon": ("💡 Неон", "Неон", False),
    "pendulum": ("⚖️ Маятник", "Маятник", True),
}


def get_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for key, (label, _, _) in PRESETS.items():
        row.append(InlineKeyboardButton(text=label, callback_data=f"anim:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        InlineKeyboardButton(
            text="✍️ Свой текст (просто напиши в чат)",
            callback_data="anim:custom_hint",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def remove_solid_bg(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    h, w = arr.shape[:2]

    alpha = arr[:, :, 3]
    if np.min(alpha) < 240:
        return rgba

    corners = [
        arr[0, 0, :3].astype(np.int32),
        arr[0, w - 1, :3].astype(np.int32),
        arr[h - 1, 0, :3].astype(np.int32),
        arr[h - 1, w - 1, :3].astype(np.int32),
    ]
    bg_color = np.mean(corners, axis=0)

    rgb = arr[:, :, :3].astype(np.int32)
    diff = np.sum(np.abs(rgb - bg_color), axis=2)
    bg_mask = (diff < 48).astype(np.uint8)

    flood_mask = np.zeros((h + 2, w + 2), np.uint8)
    work = bg_mask.copy()

    for x in range(w):
        if work[0, x] == 1:
            cv2.floodFill(work, flood_mask, (x, 0), 2)
        if work[h - 1, x] == 1:
            cv2.floodFill(work, flood_mask, (x, h - 1), 2)
    for y in range(h):
        if work[y, 0] == 1:
            cv2.floodFill(work, flood_mask, (0, y), 2)
        if work[y, w - 1] == 1:
            cv2.floodFill(work, flood_mask, (w - 1, y), 2)

    arr[work == 2, 3] = 0
    return Image.fromarray(arr, mode="RGBA")


def smooth_closed_polygon(pts: np.ndarray, iterations: int = 1) -> np.ndarray:
    if len(pts) < 4:
        return pts
    res = pts.astype(np.float64)
    for _ in range(iterations):
        n = len(res)
        new_pts = np.empty((n * 2, 2), dtype=np.float64)
        p0 = res
        p1 = np.roll(res, -1, axis=0)
        new_pts[0::2] = 0.75 * p0 + 0.25 * p1
        new_pts[1::2] = 0.25 * p0 + 0.75 * p1
        res = new_pts
    return res


def contour_to_lottie_path(pts: np.ndarray) -> dict:
    vertices = [[round(float(x), 1), round(float(y), 1)] for x, y in pts]
    zeros = [[0, 0]] * len(vertices)
    return {
        "i": zeros,
        "o": zeros,
        "v": vertices,
        "c": True,
    }


def trace_contours_to_shapes(
    img: Image.Image,
    work_size: int,
    max_colors: int,
    canvas_target: int,
    eps_factor: float,
    smooth_iters: int,
) -> list:
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    pad = 8
    inner = work_size - pad * 2
    scale_in = inner / max(img.width, img.height)
    nw = max(1, int(round(img.width * scale_in)))
    nh = max(1, int(round(img.height * scale_in)))

    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (work_size, work_size), (0, 0, 0, 0))
    ox = (work_size - nw) // 2
    oy = (work_size - nh) // 2
    canvas.paste(resized, (ox, oy))

    alpha_ch = canvas.getchannel("A")
    alpha_ch = alpha_ch.filter(ImageFilter.GaussianBlur(radius=0.6))
    alpha_arr = np.array(alpha_ch, dtype=np.uint8)
    fg_mask = (alpha_arr >= 120).astype(np.uint8) * 255

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)

    rgb_arr = np.array(canvas.convert("RGB"), dtype=np.uint8)
    fg_pixels = rgb_arr[fg_mask > 0]
    if len(fg_pixels) == 0:
        return []

    k_colors = min(max_colors, len(np.unique(fg_pixels.reshape(-1, 3), axis=0)))
    k_colors = max(1, k_colors)

    if k_colors == 1:
        mean_col = np.mean(fg_pixels, axis=0)
        palette = [mean_col]
        label_map = np.full((work_size, work_size), -1, dtype=np.int32)
        label_map[fg_mask > 0] = 0
    else:
        sample = fg_pixels.astype(np.float32)
        if len(sample) > 15000:
            rng = np.random.default_rng(42)
            idx = rng.choice(len(sample), size=15000, replace=False)
            sample = sample[idx]
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 15, 1.0)
        _, _, centers = cv2.kmeans(
            sample, k_colors, None, criteria, 3, cv2.KMEANS_PP_CENTERS
        )
        palette = centers
        all_fg = fg_pixels.astype(np.float32)
        dists = np.sum((all_fg[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        nearest = np.argmin(dists, axis=1)
        label_map = np.full((work_size, work_size), -1, dtype=np.int32)
        label_map[fg_mask > 0] = nearest

    scale_out = canvas_target / work_size
    offset_out = (512.0 - canvas_target) / 2.0
    shapes = []

    color_counts = [
        (c_idx, int(np.sum(label_map == c_idx))) for c_idx in range(k_colors)
    ]
    color_counts.sort(key=lambda x: x[1], reverse=True)

    for grp_idx, (c_idx, count) in enumerate(color_counts):
        if count == 0:
            continue

        c_mask = (label_map == c_idx).astype(np.uint8) * 255
        if k_colors > 1:
            c_mask = cv2.dilate(c_mask, kernel, iterations=1)
            c_mask = cv2.bitwise_and(c_mask, fg_mask)

        contours, hierarchy = cv2.findContours(
            c_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
        )
        if not contours or hierarchy is None:
            continue

        group_items = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 4.0:
                continue

            peri = cv2.arcLength(cnt, True)
            eps = max(0.45, eps_factor * peri)
            approx = cv2.approxPolyDP(cnt, eps, True)
            pts = approx.reshape(-1, 2).astype(np.float64)

            if len(pts) < 3:
                continue

            if smooth_iters > 0 and len(pts) <= 90:
                pts = smooth_closed_polygon(pts, iterations=smooth_iters)

            pts_canvas = pts * scale_out + offset_out
            path_data = contour_to_lottie_path(pts_canvas)

            group_items.append({
                "ty": "sh",
                "d": 1,
                "ks": {"a": 0, "k": path_data},
                "nm": "Path",
            })

        if not group_items:
            continue

        r, g, b = palette[c_idx] / 255.0
        group_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(float(r), 3), round(float(g), 3), round(float(b), 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "nm": "Fill",
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
            "nm": "Transform",
        })

        shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": f"ColorGroup_{grp_idx}",
            "np": len(group_items),
            "cix": 2,
            "ix": grp_idx + 1,
        })

    return shapes


def make_tgs_keyframes(frames: list[tuple[int, list[float]]], ease: bool = True) -> dict:
    kfs = []
    for idx in range(len(frames)):
        t, s_val = frames[idx]
        if idx < len(frames) - 1:
            e_val = frames[idx + 1][1]
            dim = len(s_val)
            if ease:
                i_tan = {"x": [0.42] * dim, "y": [1.0] * dim}
                o_tan = {"x": [0.58] * dim, "y": [0.0] * dim}
            else:
                i_tan = {"x": [0.0] * dim, "y": [0.0] * dim}
                o_tan = {"x": [1.0] * dim, "y": [1.0] * dim}
            kfs.append({
                "t": t,
                "s": s_val,
                "e": e_val,
                "i": i_tan,
                "o": o_tan,
            })
        else:
            kfs.append({"t": t, "s": s_val})
    return {"a": 1, "k": kfs}


def normalize_ks_for_tgs(ks: dict) -> dict:
    defaults = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }
    clean = {}
    for prop, default_val in defaults.items():
        val = ks.get(prop)
        if not isinstance(val, dict) or "a" not in val or "k" not in val:
            clean[prop] = default_val
            continue
        if val["a"] == 0:
            k = val["k"]
            if prop in ("p", "a", "s") and isinstance(k, list):
                if len(k) == 2:
                    k = [k[0], k[1], 100 if prop == "s" else 0]
                clean[prop] = {"a": 0, "k": k[:3]}
            elif prop in ("o", "r"):
                if isinstance(k, list):
                    k = k[0]
                clean[prop] = {"a": 0, "k": k}
            else:
                clean[prop] = default_val
        else:
            raw_kfs = val["k"]
            if not isinstance(raw_kfs, list) or len(raw_kfs) < 2:
                clean[prop] = default_val
                continue
            pairs = []
            for item in raw_kfs:
                if not isinstance(item, dict) or "t" not in item or "s" not in item:
                    continue
                t = int(item["t"])
                s = item["s"]
                if not isinstance(s, list):
                    s = [s]
                if prop in ("p", "a", "s") and len(s) == 2:
                    s = [s[0], s[1], 100 if prop == "s" else 0]
                pairs.append((t, s))
            if len(pairs) < 2:
                clean[prop] = default_val
            else:
                pairs.sort(key=lambda x: x[0])
                clean[prop] = make_tgs_keyframes(pairs, ease=True)
    return clean


def get_builtin_ks(prompt: str) -> tuple[dict, bool]:
    p = prompt.lower()

    base_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "разворот" in p:
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (30, [6, 100, 100]),
            (60, [-100, 100, 100]),
            (90, [-6, 100, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, False

    if "сальто" in p or "кувырок" in p or "оборот" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 270, 0]),
            (60, [256, 210, 0]),
            (120, [256, 270, 0]),
        ])
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (120, [360]),
        ], ease=False)
        return base_ks, True

    if "хихик" in p or "сме" in p or "весел" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 256, 0]),
            (20, [256, 236, 0]),
            (40, [256, 256, 0]),
            (60, [256, 236, 0]),
            (80, [256, 256, 0]),
            (100, [256, 236, 0]),
            (120, [256, 256, 0]),
        ])
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (30, [-10]),
            (90, [10]),
            (120, [0]),
        ])
        return base_ks, True

    if "прыг" in p or "раду" in p or "желе" in p or "мяч" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 276, 0]),
            (30, [256, 210, 0]),
            (60, [256, 276, 0]),
            (90, [256, 210, 0]),
            (120, [256, 276, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [112, 86, 100]),
            (30, [90, 112, 100]),
            (60, [112, 86, 100]),
            (90, [90, 112, 100]),
            (120, [112, 86, 100]),
        ])
        return base_ks, True

    if "зл" in p or "дрож" in p or "вибр" in p or "тряс" in p:
        frames_p = []
        for t in range(0, 121, 10):
            dx = 0 if t in (0, 120) else (10 if (t // 10) % 2 == 1 else -10)
            frames_p.append((t, [256 + dx, 256, 0]))
        base_ks["p"] = make_tgs_keyframes(frames_p, ease=False)
        base_ks["s"] = {"a": 0, "k": [104, 104, 100]}
        return base_ks, False

    if "груст" in p or "вздох" in p or "устал" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 250, 0]),
            (65, [256, 278, 0]),
            (120, [256, 250, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (65, [106, 90, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, False

    if "испуг" in p or "шок" in p or "отскок" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 266, 0]),
            (15, [256, 218, 0]),
            (80, [256, 222, 0]),
            (120, [256, 266, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (15, [88, 114, 100]),
            (80, [92, 108, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, True

    if "сердц" in p or "пульс" in p:
        base_ks["s"] = make_tgs_keyframes([
            (0, [94, 94, 100]),
            (15, [108, 108, 100]),
            (30, [96, 96, 100]),
            (45, [106, 106, 100]),
            (70, [94, 94, 100]),
            (120, [94, 94, 100]),
        ])
        return base_ks, False

    if "появл" in p or "исчез" in p or "fade" in p:
        base_ks["o"] = make_tgs_keyframes([
            (0, [10]),
            (50, [100]),
            (90, [100]),
            (120, [10]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [85, 85, 100]),
            (50, [100, 100, 100]),
            (120, [85, 85, 100]),
        ])
        return base_ks, False

    if "неон" in p or "мига" in p or "мерц" in p:
        base_ks["o"] = make_tgs_keyframes([
            (0, [100]),
            (20, [30]),
            (40, [100]),
            (60, [25]),
            (80, [100]),
            (120, [100]),
        ], ease=False)
        return base_ks, False

    if "маятник" in p or "неваляш" in p or "кача" in p:
        base_ks["a"] = {"a": 0, "k": [256, 460, 0]}
        base_ks["p"] = {"a": 0, "k": [256, 460, 0]}
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (30, [-16]),
            (90, [16]),
            (120, [0]),
        ])
        return base_ks, True

    base_ks["p"] = make_tgs_keyframes([
        (0, [256, 266, 0]),
        (60, [256, 244, 0]),
        (120, [256, 266, 0]),
    ])
    base_ks["r"] = make_tgs_keyframes([
        (0, [-4]),
        (60, [4]),
        (120, [-4]),
    ])
    return base_ks, False


async def ask_groq_ks(prompt: str) -> dict | None:
    if not groq_client:
        return None
    sys_msg = (
        "Ты эксперт по Telegram Lottie TGS (60 FPS, 120 кадров t=0..120, холст 512x512). "
        "Верни ТОЛЬКО валидный JSON объекта 'ks' с ключами 'o', 'r', 'p', 'a', 's'. "
        "Центр: p=[256,256,0], a=[256,256,0], масштаб s=[100,100,100]. "
        "Кадр t=0 и t=120 обязаны совпадать. Без 3D и без markdown."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            return normalize_ks_for_tgs(data)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
    return None


def build_valid_tgs_bytes(
    image_bytes: bytes, ks_data: dict, wide_motion: bool
) -> bytes:
    raw_img = Image.open(io.BytesIO(image_bytes))
    clean_img = remove_solid_bg(raw_img)
    canvas_target = 440 if wide_motion else 492

    configs = [
        (360, 16, 0.0020, 1),
        (320, 12, 0.0028, 1),
        (280, 10, 0.0038, 1),
        (240, 8, 0.0050, 1),
        (200, 6, 0.0070, 0),
    ]

    last_tgs = b""
    for work_size, max_colors, eps_factor, smooth_iters in configs:
        shapes = trace_contours_to_shapes(
            clean_img,
            work_size=work_size,
            max_colors=max_colors,
            canvas_target=canvas_target,
            eps_factor=eps_factor,
            smooth_iters=smooth_iters,
        )
        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji512",
            "ddd": 0,
            "tgs": 1,
            "assets": [],
            "layers": [{
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "VectorLayer",
                "sr": 1,
                "ks": ks_data,
                "ao": 0,
                "shapes": shapes,
                "ip": 0,
                "op": 120,
                "st": 0,
                "bm": 0,
            }],
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        last_tgs = gzip.compress(raw_json, compresslevel=9)
        if len(last_tgs) < 62000:
            return last_tgs

    return last_tgs


async def process_and_send(
    chat_id: int, img_bytes: bytes, prompt: str, title: str, is_preset: bool
):
    status = await bot.send_message(
        chat_id,
        f"⏳ Собираю векторный .tgs 512×512: <b>{title}</b>...",
        parse_mode="HTML",
    )
    try:
        if is_preset:
            ks_data, wide_motion = get_builtin_ks(prompt)
        else:
            known_words = (
                "монет", "сальто", "кувырок", "хихик", "сме", "прыг", "раду",
                "желе", "мяч", "зл", "дрож", "вибр", "груст", "вздох", "испуг",
                "шок", "сердц", "пульс", "появл", "неон", "мига", "маятник", "волна",
            )
            if any(w in prompt.lower() for w in known_words):
                ks_data, wide_motion = get_builtin_ks(prompt)
            else:
                ai_ks = await ask_groq_ks(prompt)
                if ai_ks:
                    ks_data, wide_motion = ai_ks, True
                else:
                    ks_data, wide_motion = get_builtin_ks(prompt)

        tgs_bytes = await asyncio.to_thread(
            build_valid_tgs_bytes, img_bytes, ks_data, wide_motion
        )
        size_kb = round(len(tgs_bytes) / 1024, 1)

        sticker_file = types.BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await bot.send_sticker(chat_id, sticker_file)
        await status.edit_text(
            f"✅ Готово! Эффект: <b>{title}</b> ({size_kb} КБ, 512×512)\n"
            f"Просто перешли этот стикер в @Stickers!",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(traceback.format_exc())
        await status.edit_text(
            f"❌ Ошибка сборки: <code>{e}</code>", parse_mode="HTML"
        )


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Отправь мне любую картинку (фото или файлом).\n\n"
        "Я вырежу однотонный фон, переведу её в вектор 512×512 и покажу меню с 12 готовыми 2D-анимациями "
        "— или ты сможешь написать своё движение текстом!"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if message.photo:
        file_id = message.photo[-1].file_id
    elif (
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("image/")
    ):
        file_id = message.document.file_id
    else:
        await message.answer("Отправь, пожалуйста, картинку (фото или файл).")
        return

    file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    img_bytes = buf.getvalue()

    USER_IMAGES[message.from_user.id] = img_bytes

    await message.answer(
        "🎨 Картинку запомнила! Выбери готовую анимацию ниже или просто напиши своё описание в чат:",
        reply_markup=get_keyboard(),
    )

    if message.caption and message.caption.strip():
        cap = message.caption.strip()
        await process_and_send(message.chat.id, img_bytes, cap, cap, is_preset=False)


@dp.callback_query(F.data.startswith("anim:"))
async def handle_preset_callback(callback: types.CallbackQuery):
    key = callback.data.split(":", 1)[1]
    if key == "custom_hint":
        await callback.answer(
            "Просто напиши в чат текстом, как анимировать картинку!", show_alert=True
        )
        return

    img_bytes = USER_IMAGES.get(callback.from_user.id)
    if not img_bytes:
        await callback.answer(
            "Сервер перезапускался и забыл картинку — отправь её ещё раз!",
            show_alert=True,
        )
        return

    await callback.answer()
    label, prompt, _ = PRESETS[key]
    await process_and_send(
        callback.message.chat.id, img_bytes, prompt, label, is_preset=True
    )


@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_prompt(message: types.Message):
    img_bytes = USER_IMAGES.get(message.from_user.id)
    if not img_bytes:
        await message.answer(
            "Сначала отправь картинку, а потом выбери кнопку или напиши описание анимации!"
        )
        return

    prompt = message.text.strip()
    await process_and_send(
        message.chat.id, img_bytes, prompt, prompt, is_preset=False
    )


async def health_check(request):
    return web.Response(text="OK")


async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
