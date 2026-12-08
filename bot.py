import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageChops, ImageFilter
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "")

ALLOWED_IDS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

user_state: dict[int, dict] = {}


def is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_IDS


def ease_kf(keyframes: list[dict]) -> list[dict]:
    """Добавляет плавную кривую Безье (ease-in-out) к ключевым кадрам Lottie."""
    n = len(keyframes)
    if n <= 1:
        return keyframes
    out = []
    for idx, kf in enumerate(keyframes):
        item = {"t": kf["t"], "s": kf["s"]}
        if idx < n - 1:
            dim = len(kf["s"]) if isinstance(kf["s"], list) else 1
            item["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
            item["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
        out.append(item)
    return out


def classify_motion(prompt: str) -> tuple[str, bool]:
    """Определяет точный пресет движения и нужен ли отступ от краев (needs_margin)."""
    p = prompt.lower().strip()

    if any(w in p for w in ["монет", "вертикал", "вокруг своей оси", "разворот", "флип", "flip", "coin"]):
        return "coin", False

    if any(w in p for w in ["прозрач", "появл", "исчез", "раствор", "тает", "fade", "невидим"]):
        return "fade", False

    if any(w in p for w in ["мига", "неон", "вспыш", "мерца", "стробоскоп", "blink"]):
        return "blink", False

    if any(w in p for w in ["волн", "парит", "левит", "плыв", "кача", "маятник", "неваляш", "wave", "float"]):
        return "wave", False

    if any(w in p for w in ["сердц", "пульс", "бьет", "стучит", "увелич", "pulse", "heart"]):
        return "heartbeat", False

    if any(w in p for w in ["зл", "бешен", "дрож", "вибр", "тряс", "шок", "испуг", "страх", "shake", "angry"]):
        return "shake", False

    if any(w in p for w in ["сальт", "кувыр", "360", "оборот", "волч", "крут", "spin", "roll"]):
        return "spin", True

    if any(w in p for w in ["хихи", "сме", "улыб", "весел", "радост", "прыг", "скач", "мяч", "желе", "jump", "laugh"]):
        return "giggle_jump", True

    if any(w in p for w in ["груст", "печал", "вздых", "устал", "осед", "тяжел", "sad", "sigh"]):
        return "sad", False

    if any(w in p for w in ["кив", "стук", "наклон", "привет", "nod"]):
        return "nod", True

    return "llm", True


def build_preset_ks(preset: str) -> dict:
    """Строит 100% точную 2D-анимацию Lottie (60 FPS, 120 кадров = 2 секунды) строго по запросу."""
    base_o = {"a": 0, "k": 100}
    base_r = {"a": 0, "k": 0}
    base_p = {"a": 0, "k": [256, 256, 0]}
    base_a = {"a": 0, "k": [256, 256, 0]}
    base_s = {"a": 0, "k": [100, 100]}

    if preset == "coin":
        return {
            "o": base_o,
            "r": base_r,
            "p": base_p,
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100, 100]},
                    {"t": 30, "s": [5, 100]},
                    {"t": 60, "s": [-100, 100]},
                    {"t": 90, "s": [-5, 100]},
                    {"t": 120, "s": [100, 100]},
                ]),
            },
        }

    if preset == "fade":
        return {
            "o": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [0]},
                    {"t": 35, "s": [100]},
                    {"t": 95, "s": [100]},
                    {"t": 120, "s": [0]},
                ]),
            },
            "r": base_r,
            "p": base_p,
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [82, 82]},
                    {"t": 35, "s": [100, 100]},
                    {"t": 95, "s": [100, 100]},
                    {"t": 120, "s": [82, 82]},
                ]),
            },
        }

    if preset == "blink":
        return {
            "o": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100]},
                    {"t": 15, "s": [15]},
                    {"t": 30, "s": [100]},
                    {"t": 45, "s": [15]},
                    {"t": 60, "s": [100]},
                    {"t": 90, "s": [30]},
                    {"t": 120, "s": [100]},
                ]),
            },
            "r": base_r,
            "p": base_p,
            "a": base_a,
            "s": base_s,
        }

    if preset == "wave":
        return {
            "o": base_o,
            "r": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [0]},
                    {"t": 30, "s": [-6]},
                    {"t": 60, "s": [0]},
                    {"t": 90, "s": [6]},
                    {"t": 120, "s": [0]},
                ]),
            },
            "p": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 30, "s": [250, 248, 0]},
                    {"t": 60, "s": [256, 256, 0]},
                    {"t": 90, "s": [262, 248, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ]),
            },
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100, 100]},
                    {"t": 30, "s": [102, 97]},
                    {"t": 60, "s": [100, 100]},
                    {"t": 90, "s": [97, 102]},
                    {"t": 120, "s": [100, 100]},
                ]),
            },
        }

    if preset == "heartbeat":
        return {
            "o": base_o,
            "r": base_r,
            "p": base_p,
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [94, 94]},
                    {"t": 14, "s": [106, 106]},
                    {"t": 26, "s": [95, 95]},
                    {"t": 40, "s": [108, 108]},
                    {"t": 58, "s": [94, 94]},
                    {"t": 120, "s": [94, 94]},
                ]),
            },
        }

    if preset == "shake":
        return {
            "o": base_o,
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 10, "s": [-5]},
                    {"t": 20, "s": [5]},
                    {"t": 30, "s": [-6]},
                    {"t": 40, "s": [6]},
                    {"t": 50, "s": [-5]},
                    {"t": 60, "s": [5]},
                    {"t": 75, "s": [-3]},
                    {"t": 90, "s": [3]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 10, "s": [248, 253, 0]},
                    {"t": 20, "s": [264, 259, 0]},
                    {"t": 30, "s": [247, 258, 0]},
                    {"t": 40, "s": [265, 252, 0]},
                    {"t": 50, "s": [249, 256, 0]},
                    {"t": 60, "s": [263, 256, 0]},
                    {"t": 90, "s": [256, 256, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100, 100]},
                    {"t": 30, "s": [104, 104]},
                    {"t": 60, "s": [100, 100]},
                    {"t": 120, "s": [100, 100]},
                ]),
            },
        }

    if preset == "spin":
        return {
            "o": base_o,
            "r": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [0]},
                    {"t": 60, "s": [180]},
                    {"t": 120, "s": [360]},
                ]),
            },
            "p": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 60, "s": [256, 232, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ]),
            },
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100, 100]},
                    {"t": 60, "s": [108, 108]},
                    {"t": 120, "s": [100, 100]},
                ]),
            },
        }

    if preset == "sad":
        return {
            "o": base_o,
            "r": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [0]},
                    {"t": 55, "s": [-7]},
                    {"t": 95, "s": [-4]},
                    {"t": 120, "s": [0]},
                ]),
            },
            "p": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 55, "s": [256, 274, 0]},
                    {"t": 95, "s": [256, 268, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ]),
            },
            "a": base_a,
            "s": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [100, 100]},
                    {"t": 55, "s": [105, 88]},
                    {"t": 120, "s": [100, 100]},
                ]),
            },
        }

    if preset == "nod":
        return {
            "o": base_o,
            "r": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [0]},
                    {"t": 25, "s": [11]},
                    {"t": 50, "s": [-3]},
                    {"t": 75, "s": [11]},
                    {"t": 100, "s": [0]},
                    {"t": 120, "s": [0]},
                ]),
            },
            "p": {
                "a": 1,
                "k": ease_kf([
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 25, "s": [256, 268, 0]},
                    {"t": 50, "s": [256, 252, 0]},
                    {"t": 75, "s": [256, 268, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ]),
            },
            "a": base_a,
            "s": base_s,
        }

    return {
        "o": base_o,
        "r": {
            "a": 1,
            "k": ease_kf([
                {"t": 0, "s": [0]},
                {"t": 20, "s": [-9]},
                {"t": 40, "s": [0]},
                {"t": 60, "s": [9]},
                {"t": 80, "s": [0]},
                {"t": 100, "s": [-6]},
                {"t": 120, "s": [0]},
            ]),
        },
        "p": {
            "a": 1,
            "k": ease_kf([
                {"t": 0, "s": [256, 256, 0]},
                {"t": 20, "s": [256, 224, 0]},
                {"t": 40, "s": [256, 262, 0]},
                {"t": 60, "s": [256, 224, 0]},
                {"t": 80, "s": [256, 262, 0]},
                {"t": 100, "s": [256, 236, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ]),
        },
        "a": base_a,
        "s": {
            "a": 1,
            "k": ease_kf([
                {"t": 0, "s": [100, 100]},
                {"t": 20, "s": [94, 109]},
                {"t": 40, "s": [108, 92]},
                {"t": 60, "s": [94, 109]},
                {"t": 80, "s": [108, 92]},
                {"t": 100, "s": [96, 106]},
                {"t": 120, "s": [100, 100]},
            ]),
        },
    }


def sanitize_llm_ks(ks: dict) -> dict:
    """Проверяет и мягко ограничивает амплитуду от Groq, чтобы не улетало за экран."""
    default_ks = build_preset_ks("wave")
    if not isinstance(ks, dict):
        return default_ks

    out = {}
    for key in ["o", "r", "p", "a", "s"]:
        val = ks.get(key, default_ks[key])
        if not isinstance(val, dict) or "k" not in val:
            out[key] = default_ks[key]
            continue

        if val.get("a") == 1 and isinstance(val["k"], list) and len(val["k"]) >= 2:
            fixed_frames = []
            for frame in val["k"]:
                if not isinstance(frame, dict) or "t" not in frame or "s" not in frame:
                    continue
                s = frame["s"]
                if not isinstance(s, list):
                    s = [s]
                if key == "p" and len(s) >= 2:
                    x = max(226, min(286, float(s[0])))
                    y = max(222, min(286, float(s[1])))
                    s = [round(x, 1), round(y, 1), 0]
                elif key == "s" and len(s) >= 2:
                    sx = max(-114, min(114, float(s[0])))
                    sy = max(78, min(114, float(s[1])))
                    s = [round(sx, 1), round(sy, 1)]
                elif key == "r" and len(s) >= 1:
                    ang = max(-360, min(360, float(s[0])))
                    s = [round(ang, 1)]
                elif key == "o" and len(s) >= 1:
                    op = max(0, min(100, float(s[0])))
                    s = [round(op, 1)]
                fixed_frames.append({"t": int(frame["t"]), "s": s})

            if len(fixed_frames) >= 2:
                if key != "r" or abs(fixed_frames[-1]["s"][0]) != 360:
                    fixed_frames[-1]["s"] = list(fixed_frames[0]["s"])
                out[key] = {"a": 1, "k": ease_kf(fixed_frames)}
            else:
                out[key] = default_ks[key]
        else:
            out[key] = val

    out["a"] = {"a": 0, "k": [256, 256, 0]}
    return out


async def get_animation_ks(prompt: str) -> tuple[dict, bool, str]:
    """Возвращает (блок ks, нужен ли отступ от краев, человекочитаемое название режима)."""
    preset, needs_margin = classify_motion(prompt)
    preset_names = {
        "coin": "Вращение монеткой",
        "fade": "Появление из прозрачности",
        "blink": "Неоновое мигание",
        "wave": "Плавная волна",
        "heartbeat": "Сердцебиение",
        "shake": "Вибрация / дрожь",
        "spin": "Полный оборот 360°",
        "giggle_jump": "Весёлые прыжки",
        "sad": "Грустный вздох",
        "nod": "Кивание",
    }

    if preset != "llm":
        return build_preset_ks(preset), needs_margin, preset_names[preset]

    if groq_client:
        sys_msg = (
            "Ты создаешь 2D-анимацию Lottie JSON (60 FPS, 120 кадров от t=0 до t=120) для стикера 512x512. "
            "Верни ТОЛЬКО валидный JSON для объекта 'ks' с ключами 'o', 'r', 'p', 'a', 's'. "
            "Центр p=[256,256,0], якорь a=[256,256,0], масштаб s=[100,100]. "
            "Анимация должна быть выразительной, но не уходить дальше +-30 пикселей от центра и +-14% по масштабу. "
            "Кадры t=0 и t=120 должны совпадать."
        )
        try:
            resp = await asyncio.wait_for(
                groq_client.chat.completions.create(
                    messages=[
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": f"Сделай анимацию: {prompt}"},
                    ],
                    model="llama-3.3-70b-versatile",
                    temperature=0.35,
                    response_format={"type": "json_object"},
                ),
                timeout=20.0,
            )
            raw_json = json.loads(resp.choices[0].message.content)
            return sanitize_llm_ks(raw_json), True, f"ИИ: {prompt}"
        except Exception as e:
            logging.warning(f"Groq fallback: {e}")

    return build_preset_ks("wave"), False, "Плавная волна"


def remove_solid_bg_if_needed(img: Image.Image) -> Image.Image:
    """Удаляет однотонный внешний фон (если картинка без прозрачности)."""
    img = img.convert("RGBA")
    alpha = img.getchannel("A")
    extrema = alpha.getextrema()
    if extrema and extrema[0] < 240:
        return img

    bg_color = img.getpixel((0, 0))[:3]
    rgb = img.convert("RGB")
    bg_img = Image.new("RGB", img.size, bg_color)
    diff = ImageChops.difference(rgb, bg_img).convert("L")
    mask = diff.point(lambda v: 0 if v < 22 else (255 if v > 55 else int((v - 22) * 255 / 33)))
    img.putalpha(mask)
    return img


def prepare_highres_smoothed(image_bytes: bytes, needs_margin: bool) -> Image.Image:
    """Готовит сглаженное изображение 1024x1024 со строгими отступами под тип анимации."""
    raw = Image.open(io.BytesIO(image_bytes))
    img = remove_solid_bg_if_needed(raw)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    target_dim = 888 if needs_margin else 992
    img.thumbnail((target_dim, target_dim), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    offset = ((1024 - img.width) // 2, (1024 - img.height) // 2)
    canvas.paste(img, offset)

    r, g, b, a = canvas.split()
    a_smooth = a.filter(ImageFilter.GaussianBlur(radius=1.3))
    a_crisp = a_smooth.point(lambda v: 0 if v < 90 else (255 if v > 175 else int((v - 90) * 255 / 85)))
    canvas = Image.merge("RGBA", (r, g, b, a_crisp))
    return canvas


def parse_svg_path_to_lottie(d: str, scale: float, tx: float, ty: float) -> list[dict]:
    """Конвертирует SVG path (M, L, C, Q, Z) в чистые кривые Безье Lottie."""
    tokens = re.findall(r"[MLCQZmlcqz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices, in_tangents, out_tangents = [], [], []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    idx = 0
    cmd = ""

    def tr(x: float, y: float) -> list[float]:
        return [round((x + tx) * scale, 2), round((y + ty) * scale, 2)]

    def flush(closed: bool):
        nonlocal vertices, in_tangents, out_tangents
        if len(vertices) >= 2:
            shapes.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "i": in_tangents,
                        "o": out_tangents,
                        "v": vertices,
                        "c": closed,
                    },
                },
            })
        vertices, in_tangents, out_tangents = [], [], []

    while idx < len(tokens):
        t = tokens[idx]
        if t.isalpha():
            cmd = t
            idx += 1
            if cmd in ("Z", "z"):
                flush(True)
                cx, cy = sx, sy
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush(False)
            x, y = float(tokens[idx]), float(tokens[idx + 1])
            idx += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x, y = float(tokens[idx]), float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[idx]), float(tokens[idx + 1])
            x2, y2 = float(tokens[idx + 2]), float(tokens[idx + 3])
            x, y = float(tokens[idx + 4]), float(tokens[idx + 5])
            idx += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if vertices:
                out_tangents[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((x2 - x) * scale, 2), round((y2 - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y

        elif cmd in ("Q", "q"):
            qx, qy = float(tokens[idx]), float(tokens[idx + 1])
            x, y = float(tokens[idx + 2]), float(tokens[idx + 3])
            idx += 4
            if cmd == "q":
                qx += cx
                qy += cy
                x += cx
                y += cy
            c1x = cx + (2.0 / 3.0) * (qx - cx)
            c1y = cy + (2.0 / 3.0) * (qy - cy)
            c2x = x + (2.0 / 3.0) * (qx - x)
            c2y = y + (2.0 / 3.0) * (qy - y)
            if vertices:
                out_tangents[-1] = [round((c1x - cx) * scale, 2), round((c1y - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((c2x - x) * scale, 2), round((c2y - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
        else:
            idx += 1

    if vertices:
        flush(False)
    return shapes


def hex_to_rgba_norm(hex_str: str) -> list[float]:
    hex_str = hex_str.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) < 6:
        return [0.0, 0.0, 0.0, 1.0]
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return [round(r, 3), round(g, 3), round(b, 3), 1.0]


def trace_to_lottie_shapes(canvas_1024: Image.Image, precision: int = 3, filter_speckle: int = 6) -> list[dict]:
    """Векторизует сглаженное изображение 1024x1024 в гладкие сплайны Lottie 512x512."""
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        canvas_1024.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            for attr, val in [
                ("colormode", "color"),
                ("hierarchical", "stacked"),
                ("mode", "spline"),
                ("filter_speckle", filter_speckle),
                ("color_precision", 6),
                ("layer_difference", 16),
                ("corner_threshold", 80),
                ("length_threshold", 4.0),
                ("max_iterations", 10),
                ("splice_threshold", 60),
                ("path_precision", precision),
            ]:
                if hasattr(cfg, attr):
                    try:
                        setattr(cfg, attr, val)
                    except Exception:
                        pass
            cfg.convert_file(png_path, svg_path)
        elif hasattr(vtracer, "convert_image_to_svg_py"):
            vtracer.convert_image_to_svg_py(
                png_path,
                svg_path,
                colormode="color",
                hierarchical="stacked",
                mode="spline",
                filter_speckle=filter_speckle,
                color_precision=6,
                layer_difference=16,
                corner_threshold=80,
                length_threshold=4.0,
                max_iterations=10,
                splice_threshold=60,
                path_precision=precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    scale = 0.5

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "path":
            continue
        d = elem.attrib.get("d", "")
        fill = elem.attrib.get("fill", "")
        if not d or not fill or fill == "none":
            continue

        tx, ty = 0.0, 0.0
        tr_attr = elem.attrib.get("transform", "")
        m = re.search(r"translate\(\s*([-+]?\d*\.?\d+)[,\s]+([-+]?\d*\.?\d+)\s*\)", tr_attr)
        if m:
            tx, ty = float(m.group(1)), float(m.group(2))

        shapes = parse_svg_path_to_lottie(d, scale, tx, ty)
        if not shapes:
            continue

        color_rgba = hex_to_rgba_norm(fill)
        items = shapes + [
            {"ty": "fl", "c": {"a": 0, "k": color_rgba}, "o": {"a": 0, "k": 100}, "r": 1},
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            },
        ]
        groups.append({"ty": "gr", "it": items, "nm": "PathGroup"})

    groups.reverse()
    return groups


def build_tgs_bytes(image_bytes: bytes, ks_data: dict, needs_margin: bool) -> bytes | None:
    """Собирает валидный .tgs (512x512, 60 FPS, до 64 КБ) по стандарту Telegram."""
    canvas_1024 = prepare_highres_smoothed(image_bytes, needs_margin)

    for precision, speckle in [(3, 6), (2, 10), (1, 16)]:
        shapes = trace_to_lottie_shapes(canvas_1024, precision=precision, filter_speckle=speckle)
        if not shapes:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji512",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorShape",
                    "sr": 1,
                    "ks": ks_data,
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw_json, compresslevel=9)
        if len(compressed) < 63500:
            return compressed

    return None


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    ks_data, needs_margin, mode_label = await get_animation_ks(prompt)
    status = await message.answer(f"⏳ Собираю гладкий вектор 512×512 ({mode_label})...")

    try:
        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, image_bytes, ks_data, needs_margin)
    except Exception as e:
        logging.exception("Build error")
        await status.edit_text(f"❌ Ошибка при сборке: {e}")
        return

    if not tgs_bytes:
        await status.edit_text("❌ Картинка слишком сложная — не поместилась в лимит Telegram 64 КБ.")
        return

    doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
    await message.answer_document(
        doc,
        caption=f"✅ Готово! Анимация: {mode_label}\nХолст: 512×512, 60 FPS.",
    )
    await status.delete()


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not message.from_user or not is_allowed(message.from_user.id):
        return
    await message.answer(
        "👋 Привет! Я готов делать гладкие .tgs эмодзи 512×512.\n\n"
        "Отправляй картинку файлом или фото, а команду движения пиши в подписи, ДО или ПОСЛЕ картинки.\n\n"
        "Понимаю команды:\n"
        "• «Крутится как монетка»\n"
        "• «Появление из прозрачности»\n"
        "• «Плавная волна»\n"
        "• «Хихикает / прыгает»\n"
        "• «Злится / дрожит»\n"
        "• «Сердцебиение»\n"
        "• «Сальто 360»\n"
        "• «Неон / мигает»\n"
        "• «Грустный вздох»\n"
        "• или любое твоё описание!"
    )


@dp.message(F.photo | F.document)
async def handle_media(message: types.Message):
    if not message.from_user or not is_allowed(message.from_user.id):
        return

    uid = message.from_user.id
    state = user_state.setdefault(uid, {})

    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        await message.answer("Отправь, пожалуйста, именно изображение (PNG/JPG/WEBP).")
        return

    file_info = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file_info.file_path, buf)
    img_bytes = buf.getvalue()

    state["last_image"] = img_bytes
    prompt = (message.caption or "").strip() or state.pop("pending_prompt", "")

    if prompt:
        await process_and_send(message, img_bytes, prompt)
    else:
        await message.answer("🖼 Картинку получил! Напиши следующим сообщением, какую анимацию сделать:")


@dp.message(F.text)
async def handle_text(message: types.Message):
    if not message.from_user or not is_allowed(message.from_user.id):
        return

    uid = message.from_user.id
    state = user_state.setdefault(uid, {})
    prompt = (message.text or "").strip()
    if not prompt or prompt.startswith("/"):
        return

    if "last_image" in state:
        await process_and_send(message, state["last_image"], prompt)
    else:
        state["pending_prompt"] = prompt
        await message.answer(f"📝 Запомнил анимацию: «{prompt}». Теперь отправь картинку!")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        try:
            if RENDER_URL:
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.get(RENDER_URL, timeout=10):
                        pass
        except Exception:
            pass
        await asyncio.sleep(600)


async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    asyncio.create_task(keep_alive_loop())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
