import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageFilter
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

user_state = {}


def is_allowed(user_id: int | None) -> bool:
    return user_id in ALLOWED_USERS


def classify_motion_type(prompt: str) -> str:
    p = prompt.lower()
    in_place_keywords = [
        "волна", "волн", "монетк", "прозрач", "исчез", "появл",
        "мига", "неон", "пульс", "сердц", "тук", "дыш", "дрож",
        "зл", "беш", "вибр", "на месте", "крутит", "оборот", "волч"
    ]
    for kw in in_place_keywords:
        if kw in p:
            return "in_place"
    return "dynamic"


def bezier_ease(val_from, val_to):
    if isinstance(val_from, list):
        dim = len(val_from)
        return {
            "i": {"x": [0.42] * dim, "y": [1.0] * dim},
            "o": {"x": [0.58] * dim, "y": [0.0] * dim},
        }
    return {
        "i": {"x": [0.42], "y": [1.0]},
        "o": {"x": [0.58], "y": [0.0]},
    }


def make_animated_prop(keyframes: list[tuple[int, list | float]]) -> dict:
    if len(keyframes) <= 1:
        val = keyframes[0][1] if keyframes else [0]
        return {"a": 0, "k": val}
    result = []
    for idx, (t, s) in enumerate(keyframes):
        item = {"t": int(t), "s": s}
        if idx < len(keyframes) - 1:
            next_s = keyframes[idx + 1][1]
            item.update(bezier_ease(s, next_s))
        result.append(item)
    return {"a": 1, "k": result}


def build_rule_based_ks(prompt: str, motion_type: str) -> tuple[dict, str]:
    p = prompt.lower()
    amp_p = 14 if motion_type == "in_place" else 30
    amp_r = 10 if motion_type == "in_place" else 18
    max_s = 105 if motion_type == "in_place" else 112

    if any(k in p for k in ["прозрач", "появл", "исчез", "тает", "fade"]):
        ks = {
            "o": make_animated_prop([(0, [0]), (30, [100]), (90, [100]), (120, [0])]),
            "r": make_animated_prop([(0, [0]), (60, [3]), (120, [0])]),
            "p": make_animated_prop([(0, [256, 270, 0]), (35, [256, 256, 0]), (90, [256, 256, 0]), (120, [256, 242, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [85, 85]), (35, [100, 100]), (90, [100, 100]), (120, [85, 85])]),
        }
        return ks, "Появление из прозрачности"

    if any(k in p for k in ["монет", "flip", "перевор", "развор"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": make_animated_prop([(0, [256, 256, 0]), (30, [256, 248, 0]), (60, [256, 256, 0]), (90, [256, 248, 0]), (120, [256, 256, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([
                (0, [100, 100]),
                (30, [4, 103]),
                (60, [-100, 100]),
                (90, [-4, 103]),
                (120, [100, 100]),
            ]),
        }
        return ks, "Вращение монеткой"

    if any(k in p for k in ["сальто", "кувыр", "волч", "360", "оборот", "крут", "вращ"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": make_animated_prop([(0, [0]), (60, [180]), (120, [360])]),
            "p": make_animated_prop([(0, [256, 256, 0]), (45, [256, 256 - amp_p, 0]), (90, [256, 256 + 8, 0]), (120, [256, 256, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [100, 100]), (45, [94, 94]), (90, [104, 96]), (120, [100, 100])]),
        }
        return ks, "Полный оборот / сальто"

    if any(k in p for k in ["хихи", "сме", "ржа", "угар", "весел", "lol"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": make_animated_prop([
                (0, [0]), (15, [-10]), (30, [10]), (45, [-10]),
                (60, [10]), (75, [-8]), (90, [8]), (105, [-5]), (120, [0])
            ]),
            "p": make_animated_prop([
                (0, [256, 256, 0]), (15, [256, 240, 0]), (30, [256, 256, 0]),
                (45, [256, 238, 0]), (60, [256, 256, 0]), (75, [256, 242, 0]),
                (90, [256, 256, 0]), (105, [256, 246, 0]), (120, [256, 256, 0])
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([
                (0, [100, 100]), (15, [95, 106]), (30, [105, 95]),
                (45, [95, 106]), (60, [105, 95]), (90, [103, 97]), (120, [100, 100])
            ]),
        }
        return ks, "Хихикает"

    if any(k in p for k in ["зл", "дрож", "беш", "вибр", "тряс", "ярост"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": make_animated_prop([
                (0, [0]), (10, [-7]), (20, [7]), (30, [-8]), (40, [8]),
                (50, [-8]), (60, [8]), (70, [-7]), (80, [7]), (90, [-6]),
                (100, [6]), (110, [-4]), (120, [0])
            ]),
            "p": make_animated_prop([
                (0, [256, 256, 0]), (15, [246, 252, 0]), (30, [266, 260, 0]),
                (45, [246, 260, 0]), (60, [266, 252, 0]), (75, [248, 256, 0]),
                (90, [264, 256, 0]), (105, [250, 254, 0]), (120, [256, 256, 0])
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [100, 100]), (40, [106, 106]), (80, [106, 106]), (120, [100, 100])]),
        }
        return ks, "Дрожь / злость"

    if any(k in p for k in ["сердц", "пульс", "тук", "бьет"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([
                (0, [100, 100]), (14, [max_s + 4, max_s + 4]), (28, [96, 96]),
                (42, [max_s, max_s]), (60, [100, 100]), (120, [100, 100])
            ]),
        }
        return ks, "Сердцебиение"

    if any(k in p for k in ["мига", "неон", "мерц", "вспыш"]):
        ks = {
            "o": make_animated_prop([
                (0, [100]), (20, [20]), (40, [100]), (60, [15]),
                (80, [100]), (100, [30]), (120, [100])
            ]),
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [100, 100]), (60, [103, 103]), (120, [100, 100])]),
        }
        return ks, "Неоновое мерцание"

    if any(k in p for k in ["волн", "пар", "левит", "плавн", "кача", "маятн", "неваляш"]):
        ks = {
            "o": {"a": 0, "k": 100},
            "r": make_animated_prop([(0, [0]), (30, [-amp_r]), (60, [0]), (90, [amp_r]), (120, [0])]),
            "p": make_animated_prop([
                (0, [256, 256, 0]),
                (30, [256 - 10, 256 - amp_p // 2, 0]),
                (60, [256, 256 + amp_p // 2, 0]),
                (90, [256 + 10, 256 - amp_p // 2, 0]),
                (120, [256, 256, 0]),
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [100, 100]), (30, [103, 97]), (60, [97, 103]), (90, [103, 97]), (120, [100, 100])]),
        }
        return ks, "Плавная волна и парение"

    if any(k in p for k in ["груст", "устал", "вздох", "печал", "осед"]):
        ks = {
            "o": make_animated_prop([(0, [100]), (60, [82]), (120, [100])]),
            "r": make_animated_prop([(0, [0]), (60, [-7]), (120, [0])]),
            "p": make_animated_prop([(0, [256, 256, 0]), (60, [256, 282, 0]), (120, [256, 256, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_animated_prop([(0, [100, 100]), (60, [106, 90]), (120, [100, 100])]),
        }
        return ks, "Грустный вздох"

    ks = {
        "o": {"a": 0, "k": 100},
        "r": make_animated_prop([(0, [0]), (30, [-8]), (60, [0]), (90, [8]), (120, [0])]),
        "p": make_animated_prop([
            (0, [256, 256, 0]),
            (20, [256, 272, 0]),
            (55, [256, 256 - amp_p, 0]),
            (95, [256, 270, 0]),
            (120, [256, 256, 0]),
        ]),
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": make_animated_prop([
            (0, [100, 100]),
            (20, [108, 90]),
            (55, [92, max_s]),
            (95, [107, 91]),
            (120, [100, 100]),
        ]),
    }
    return ks, "Пружинистые прыжки"


def normalize_and_clamp_ks(raw_ks: dict, motion_type: str) -> dict:
    max_shift = 12 if motion_type == "in_place" else 32
    max_scale = 105 if motion_type == "in_place" else 113
    min_scale = 85

    def clamp_prop(prop, default_val, mode):
        if not isinstance(prop, dict) or "k" not in prop:
            return {"a": 0, "k": default_val}
        a = prop.get("a", 0)
        k = prop["k"]
        if a == 0:
            return {"a": 0, "k": default_val}
        if not isinstance(k, list) or len(k) < 2:
            return {"a": 0, "k": default_val}

        cleaned = []
        for kf in k:
            if not isinstance(kf, dict) or "t" not in kf or "s" not in kf:
                continue
            t = max(0, min(120, int(kf["t"])))
            s = kf["s"]
            if not isinstance(s, list):
                s = [s]
            if mode == "p":
                x = max(256 - max_shift, min(256 + max_shift, float(s[0])))
                y = max(256 - max_shift, min(256 + max_shift, float(s[1]) if len(s) > 1 else 256.0))
                s = [round(x, 1), round(y, 1), 0]
            elif mode == "s":
                sx = float(s[0])
                sy = float(s[1]) if len(s) > 1 else sx
                sign_x = -1 if sx < 0 else 1
                sx_abs = max(3, min(max_scale, abs(sx)))
                sy = max(min_scale, min(max_scale, sy))
                s = [round(sign_x * sx_abs, 1), round(sy, 1)]
            elif mode == "r":
                s = [round(float(s[0]), 1)]
            elif mode == "o":
                s = [round(max(0, min(100, float(s[0]))), 1)]
            cleaned.append((t, s))

        if len(cleaned) < 2:
            return {"a": 0, "k": default_val}

        cleaned.sort(key=lambda item: item[0])
        if cleaned[0][0] != 0:
            cleaned.insert(0, (0, default_val))
        else:
            cleaned[0] = (0, default_val if mode in ("p", "s") else cleaned[0][1])

        if cleaned[-1][0] != 120:
            cleaned.append((120, cleaned[0][1]))
        else:
            cleaned[-1] = (120, cleaned[0][1])

        return make_animated_prop(cleaned)

    return {
        "o": clamp_prop(raw_ks.get("o"), [100], "o"),
        "r": clamp_prop(raw_ks.get("r"), [0], "r"),
        "p": clamp_prop(raw_ks.get("p"), [256, 256, 0], "p"),
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": clamp_prop(raw_ks.get("s"), [100, 100], "s"),
    }


async def generate_animation_ks(user_prompt: str, motion_type: str) -> tuple[dict, str]:
    fallback_ks, fallback_label = build_rule_based_ks(user_prompt, motion_type)
    if not groq_client:
        return fallback_ks, fallback_label

    max_shift = 12 if motion_type == "in_place" else 30
    max_scale = 104 if motion_type == "in_place" else 112

    sys_lines = [
        "Ты аниматор Lottie 2D (60 FPS, 120 кадров t=0..120, холст 512x512).",
        "Сгенерируй JSON для transform-блока 'ks' строго по запросу пользователя.",
        "Ключи JSON: 'o' (прозрачность 0..100), 'r' (угол градусы), 'p' (позиция [x,y,0], центр [256,256,0]), 'a': {'a':0,'k':[256,256,0]}, 's' (масштаб [sx,sy], база [100,100]).",
        f"Ограничения: сдвиг 'p' не больше +-{max_shift} от 256; масштаб 's' не выше {max_scale}.",
        "Для эффекта монетки используй масштаб по X от 100 до 4, потом -100, потом -4, потом 100.",
        "Кадры t=0 и t=120 должны совпадать для плавного цикла. Верни ТОЛЬКО чистый JSON."
    ]

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": " ".join(sys_lines)},
                    {"role": "user", "content": f"Создай яркую, выразительную 2D анимацию: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.6,
                response_format={"type": "json_object"},
            ),
            timeout=20.0,
        )
        raw_text = resp.choices[0].message.content or ""
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not match:
            return fallback_ks, fallback_label
        parsed = json.loads(match.group(0))
        if "ks" in parsed and isinstance(parsed["ks"], dict):
            parsed = parsed["ks"]
        normalized = normalize_and_clamp_ks(parsed, motion_type)
        is_moving = any(normalized[k].get("a") == 1 for k in ("o", "r", "p", "s"))
        if not is_moving:
            return fallback_ks, fallback_label
        return normalized, user_prompt
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return fallback_ks, fallback_label


def remove_solid_bg_and_smooth(image_bytes: bytes, target_box: int) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    w, h = img.size

    alpha = img.getchannel("A")
    extrema = alpha.getextrema()
    has_transparency = extrema[0] < 245

    if not has_transparency:
        border_pixels = []
        px = img.load()
        for x in range(w):
            border_pixels.append(px[x, 0][:3])
            border_pixels.append(px[x, h - 1][:3])
        for y in range(h):
            border_pixels.append(px[0, y][:3])
            border_pixels.append(px[w - 1, y][:3])
        bg_color = Counter(border_pixels).most_common(1)[0][0]

        rgb_img = img.convert("RGB")
        visited = set()
        stack = []
        tol = 36

        def close_to_bg(c):
            return (abs(c[0] - bg_color[0]) + abs(c[1] - bg_color[1]) + abs(c[2] - bg_color[2])) <= tol * 3

        rgb_px = rgb_img.load()
        for x in range(w):
            if close_to_bg(rgb_px[x, 0]):
                stack.append((x, 0))
            if close_to_bg(rgb_px[x, h - 1]):
                stack.append((x, h - 1))
        for y in range(h):
            if close_to_bg(rgb_px[0, y]):
                stack.append((0, y))
            if close_to_bg(rgb_px[w - 1, y]):
                stack.append((w - 1, y))

        mask = Image.new("L", (w, h), 255)
        mask_px = mask.load()

        while stack:
            cx, cy = stack.pop()
            if (cx, cy) in visited:
                continue
            visited.add((cx, cy))
            if close_to_bg(rgb_px[cx, cy]):
                mask_px[cx, cy] = 0
                if cx > 0 and (cx - 1, cy) not in visited:
                    stack.append((cx - 1, cy))
                if cx + 1 < w and (cx + 1, cy) not in visited:
                    stack.append((cx + 1, cy))
                if cy > 0 and (cx, cy - 1) not in visited:
                    stack.append((cx, cy - 1))
                if cy + 1 < h and (cx, cy + 1) not in visited:
                    stack.append((cx, cy + 1))

        mask = mask.filter(ImageFilter.GaussianBlur(radius=1.0))
        mask = mask.point(lambda v: 0 if v < 60 else (255 if v > 200 else int((v - 60) * 255 / 140)))
        img.putalpha(mask)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    scale_target = target_box * 2
    img.thumbnail((scale_target, scale_target), Image.Resampling.LANCZOS)

    a_hi = img.getchannel("A")
    a_hi = a_hi.filter(ImageFilter.GaussianBlur(radius=1.2))
    a_hi = a_hi.point(lambda v: 0 if v < 90 else (255 if v > 170 else int((v - 90) * 255 / 80)))
    img.putalpha(a_hi)

    canvas_hi = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    offset = ((1024 - img.width) // 2, (1024 - img.height) // 2)
    canvas_hi.paste(img, offset)
    return canvas_hi


def parse_svg_path_to_lottie_shapes(d_attr: str, scale: float, tx: float, ty: float) -> list[dict]:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    idx = 0
    cmd = ""

    def tr(x, y):
        return [round((x + tx) * scale, 2), round((y + ty) * scale, 2)]

    def flush_subpath(closed: bool):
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
        vertices = []
        in_tangents = []
        out_tangents = []

    while idx < len(tokens):
        tok = tokens[idx]
        if tok.isalpha():
            cmd = tok
            idx += 1
            if cmd in ("Z", "z"):
                flush_subpath(True)
                cx, cy = sx, sy
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath(False)
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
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
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("H", "h"):
            x = float(tokens[idx])
            idx += 1
            if cmd == "h":
                x += cx
            cx = x
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("V", "v"):
            y = float(tokens[idx])
            idx += 1
            if cmd == "v":
                y += cy
            cy = y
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
        flush_subpath(False)
    return shapes


def hex_to_rgba_norm(hex_str: str) -> list[float]:
    h = hex_str.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) < 6:
        return [0.0, 0.0, 0.0, 1.0]
    r = int(h[0:2], 16) / 255.0
    g = int(h[2:4], 16) / 255.0
    b = int(h[4:6], 16) / 255.0
    return [round(r, 3), round(g, 3), round(b, 3), 1.0]


def trace_to_lottie_groups(canvas_hi: Image.Image, filter_speckle: int, path_precision: int) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        canvas_hi.save(png_path, format="PNG")

        if hasattr(vtracer, "Config") and hasattr(vtracer.Config, "convert_file"):
            cfg = vtracer.Config()
            opts = {
                "colormode": "color",
                "hierarchical": "stacked",
                "mode": "spline",
                "filter_speckle": filter_speckle,
                "color_precision": 6,
                "layer_difference": 16,
                "corner_threshold": 80,
                "length_threshold": 4.0,
                "max_iterations": 10,
                "splice_threshold": 60,
                "path_precision": path_precision,
            }
            for attr, val in opts.items():
                if hasattr(cfg, attr):
                    try:
                        setattr(cfg, attr, val)
                    except Exception:
                        pass
            cfg.convert_file(png_path, svg_path)
        else:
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
                path_precision=path_precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()
        scale = 512.0 / 1024.0
        groups = []

        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag != "path":
                continue
            d_attr = elem.attrib.get("d", "")
            fill_attr = elem.attrib.get("fill", "#000000")
            if not d_attr or fill_attr.lower() == "none":
                continue

            tx, ty = 0.0, 0.0
            transform_attr = elem.attrib.get("transform", "")
            t_match = re.search(r"translate\(\s*([-\d.]+)(?:[\s,]+([-\d.]+))?\s*\)", transform_attr)
            if t_match:
                tx = float(t_match.group(1))
                ty = float(t_match.group(2)) if t_match.group(2) else 0.0

            shapes = parse_svg_path_to_lottie_shapes(d_attr, scale, tx, ty)
            if not shapes:
                continue

            items = list(shapes)
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": hex_to_rgba_norm(fill_attr)},
                "o": {"a": 0, "k": 100},
                "r": 1,
            })
            items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            })
            groups.append({"ty": "gr", "it": items})

        groups.reverse()
        return groups


def build_tgs_bytes(image_bytes: bytes, ks_data: dict, motion_type: str) -> bytes | None:
    target_box = 496 if motion_type == "in_place" else 444
    canvas_hi = remove_solid_bg_and_smooth(image_bytes, target_box)

    presets = [
        (4, 2),
        (10, 2),
        (20, 1),
        (40, 1),
    ]
    for speckle, precision in presets:
        groups = trace_to_lottie_groups(canvas_hi, speckle, precision)
        if not groups:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "TgsEmoji",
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
                    "shapes": groups,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(gz_bytes) <= 64000:
            return gz_bytes

    return None


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    status = await message.answer(f"Делаю анимацию: «{prompt}»...")
    try:
        motion_type = classify_motion_type(prompt)
        ks_data, applied_name = await generate_animation_ks(prompt, motion_type)
        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, image_bytes, ks_data, motion_type)

        if not tgs_bytes:
            await status.edit_text("Не удалось сжать вектор в лимит Telegram 64 КБ. Попробуй картинку с меньшим числом мелких деталей.")
            return

        doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        size_mode_text = "крупный формат (на месте)" if motion_type == "in_place" else "с рамкой для прыжка"
        await message.answer_document(
            doc,
            caption=f"Готово! Анимация: {applied_name} ({size_mode_text}, 512x512, 60 FPS).\nМожешь сразу написать другую команду текстом, чтобы переделать эту же картинку.",
        )
        await status.delete()
    except Exception as e:
        logging.exception("Error while building TGS")
        await status.edit_text(f"Ошибка при обработке: {type(e).__name__}: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    await message.answer(
        "Привет! Я делаю анимированные .tgs эмодзи 512x512 на прозрачном фоне.\n\n"
        "Как пользоваться:\n"
        "1. Отправь картинку (фото или файлом) с подписью или без.\n"
        "2. Напиши желаемую анимацию отдельным сообщением (ДО или ПОСЛЕ картинки).\n"
        "Примеры: «Хихикает», «Крутится как монетка», «Появляется из прозрачности», «Плавная волна», «Прыгает от радости», «Злится и дрожит», «Сердцебиение»."
    )


@dp.message(F.photo | F.document)
async def handle_media(message: types.Message):
    uid = message.from_user.id if message.from_user else None
    if not is_allowed(uid):
        return

    file_id = None
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        return

    file_info = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file_info.file_path, buf)
    img_bytes = buf.getvalue()

    st = user_state.setdefault(uid, {})
    st["last_image"] = img_bytes
    st["image_ts"] = time.time()

    prompt = (message.caption or "").strip()
    if not prompt and st.get("pending_prompt") and (time.time() - st.get("prompt_ts", 0) < 300):
        prompt = st.pop("pending_prompt")

    if prompt:
        await process_and_send(message, img_bytes, prompt)
    else:
        await message.answer("Картинку получила! Напиши следующим сообщением, какую анимацию сделать (например: «Плавная волна», «Хихикает» или «Крутится как монетка»).")


@dp.message(F.text)
async def handle_text(message: types.Message):
    uid = message.from_user.id if message.from_user else None
    if not is_allowed(uid):
        return

    prompt = (message.text or "").strip()
    if not prompt or prompt.startswith("/"):
        return

    st = user_state.setdefault(uid, {})
    last_img = st.get("last_image")

    if last_img:
        await process_and_send(message, last_img, prompt)
    else:
        st["pending_prompt"] = prompt
        st["prompt_ts"] = time.time()
        await message.answer(f"Запомнила команду «{prompt}»! Теперь отправь или перешли картинку.")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    ext_url = os.getenv("RENDER_EXTERNAL_URL")
    if not ext_url:
        return
    await asyncio.sleep(30)
    import aiohttp
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(ext_url, timeout=10):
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
