import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections import deque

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
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

user_state = {}


def is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


def remove_solid_bg(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    alpha_extrema = img.getchannel("A").getextrema()
    if alpha_extrema and alpha_extrema[0] < 250:
        return img

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    bg = corners[0]
    if sum(abs(c[i] - bg[i]) for c in corners for i in range(3)) > 60:
        return img

    visited = set()
    queue = deque([(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)])
    tol = 36

    while queue:
        x, y = queue.popleft()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        r, g, b, a = pixels[x, y]
        if abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2]) <= tol:
            pixels[x, y] = (r, g, b, 0)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in visited:
                    queue.append((nx, ny))
    return img


def is_in_place_animation(prompt: str) -> bool:
    p = prompt.lower()
    in_place_keywords = [
        "волна", "волн", "монет", "прозрачн", "исчез", "появ", "мига",
        "неон", "пульс", "сердц", "дыш", "дрож", "вибр", "злит", "бешен",
        "на месте", "без рамки", "мерца"
    ]
    return any(k in p for k in in_place_keywords)


def prepare_canvas(image_bytes: bytes, prompt: str) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_solid_bg(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    # Адаптивный размер: 496 для анимаций на месте без рамки, 444 для прыжков и размаха с небольшой рамкой
    target_dim = 496 if is_in_place_animation(prompt) else 444

    # Апскейл до 1024x1024 со сглаживанием маски краев для идеально ровных кривых
    scale_up = 2
    hi_canvas = Image.new("RGBA", (512 * scale_up, 512 * scale_up), (0, 0, 0, 0))
    hi_target = target_dim * scale_up

    img_hi = img.copy()
    img_hi.thumbnail((hi_target, hi_target), Image.Resampling.LANCZOS)

    r, g, b, a = img_hi.split()
    a = a.filter(ImageFilter.GaussianBlur(radius=1.2))
    a = a.point(lambda p: 255 if p > 128 else (0 if p < 40 else int((p - 40) * 255 / 88)))
    img_hi = Image.merge("RGBA", (r, g, b, a))

    offset = ((1024 - img_hi.width) // 2, (1024 - img_hi.height) // 2)
    hi_canvas.paste(img_hi, offset, img_hi)
    return hi_canvas


def parse_svg_path_to_lottie(d: str, scale: float = 0.5, tx: float = 0.0, ty: float = 0.0):
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d)
    shapes = []
    idx = 0
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    v_list, i_list, o_list = [], [], []
    closed = False
    cmd = None

    def flush():
        nonlocal v_list, i_list, o_list, closed
        if len(v_list) >= 3:
            shapes.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "i": i_list,
                        "o": o_list,
                        "v": v_list,
                        "c": closed,
                    },
                },
            })
        v_list, i_list, o_list = [], [], []
        closed = False

    def pt(x, y):
        return [round((x + tx) * scale, 2), round((y + ty) * scale, 2)]

    def vec(dx, dy):
        return [round(dx * scale, 2), round(dy * scale, 2)]

    while idx < len(tokens):
        t = tokens[idx]
        if t.isalpha():
            cmd = t
            idx += 1
            if cmd in ("Z", "z"):
                closed = True
                cx, cy = sx, sy
                flush()
                continue
        if cmd is None:
            break

        if cmd in ("M", "m"):
            flush()
            x, y = float(tokens[idx]), float(tokens[idx + 1])
            idx += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            v_list.append(pt(cx, cy))
            i_list.append([0, 0])
            o_list.append([0, 0])
            cmd = "L" if cmd == "M" else "l"
        elif cmd in ("L", "l"):
            x, y = float(tokens[idx]), float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            v_list.append(pt(cx, cy))
            i_list.append([0, 0])
            o_list.append([0, 0])
        elif cmd in ("H", "h"):
            x = float(tokens[idx])
            idx += 1
            if cmd == "h":
                x += cx
            cx = x
            v_list.append(pt(cx, cy))
            i_list.append([0, 0])
            o_list.append([0, 0])
        elif cmd in ("V", "v"):
            y = float(tokens[idx])
            idx += 1
            if cmd == "v":
                y += cy
            cy = y
            v_list.append(pt(cx, cy))
            i_list.append([0, 0])
            o_list.append([0, 0])
        elif cmd in ("C", "c"):
            x1, y1, x2, y2, x, y = map(float, tokens[idx:idx + 6])
            idx += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if o_list:
                o_list[-1] = vec(x1 - cx, y1 - cy)
            v_list.append(pt(x, y))
            i_list.append(vec(x2 - x, y2 - y))
            o_list.append([0, 0])
            cx, cy = x, y
        elif cmd in ("Q", "q"):
            qx, qy, x, y = map(float, tokens[idx:idx + 4])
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
            if o_list:
                o_list[-1] = vec(c1x - cx, c1y - cy)
            v_list.append(pt(x, y))
            i_list.append(vec(c2x - x, c2y - y))
            o_list.append([0, 0])
            cx, cy = x, y
        else:
            idx += 1

    flush()
    return shapes


def hex_to_rgba(hex_str: str):
    h = hex_str.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) >= 6:
        r = int(h[0:2], 16) / 255.0
        g = int(h[2:4], 16) / 255.0
        b = int(h[4:6], 16) / 255.0
        return [round(r, 3), round(g, 3), round(b, 3), 1]
    return [0.5, 0.5, 0.5, 1]


def vectorize_to_lottie_groups(hi_canvas: Image.Image, precision: int = 3) -> list:
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        hi_canvas.save(png_path, "PNG")

        if hasattr(vtracer, "Config") and hasattr(vtracer.Config, "convert_file"):
            cfg = vtracer.Config()
            settings = {
                "colormode": "color",
                "hierarchical": "stacked",
                "mode": "spline",
                "filter_speckle": 6,
                "color_precision": 6,
                "layer_difference": 16,
                "corner_threshold": 80,
                "length_threshold": 4.0,
                "max_iterations": 10,
                "splice_threshold": 60,
                "path_precision": precision,
            }
            for k, v in settings.items():
                if hasattr(cfg, k):
                    try:
                        setattr(cfg, k, v)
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
                filter_speckle=6,
                color_precision=6,
                layer_difference=16,
                corner_threshold=80,
                length_threshold=4.0,
                max_iterations=10,
                splice_threshold=60,
                path_precision=precision,
            )
        else:
            vtracer.convert_file(png_path, svg_path)

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    for elem in root.iter():
        if elem.tag.endswith("path"):
            d = elem.attrib.get("d", "")
            fill = elem.attrib.get("fill", "")
            if not d or not fill or fill == "none":
                continue
            tx, ty = 0.0, 0.0
            tf = elem.attrib.get("transform", "")
            m = re.search(r"translate\(\s*([-+]?\d*\.?\d+)(?:[\s,]+([-+]?\d*\.?\d+))?\s*\)", tf)
            if m:
                tx = float(m.group(1))
                ty = float(m.group(2)) if m.group(2) else 0.0

            shapes = parse_svg_path_to_lottie(d, scale=0.5, tx=tx, ty=ty)
            if not shapes:
                continue

            items = list(shapes)
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": hex_to_rgba(fill)},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "bm": 0,
            })
            items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
                "sk": {"a": 0, "k": 0},
                "sa": {"a": 0, "k": 0},
            })
            groups.append({"ty": "gr", "it": items, "bm": 0})

    groups.reverse()
    return groups


def make_kf(t: int, s: list):
    return {
        "t": t,
        "s": s,
        "i": {"x": [0.42] * len(s), "y": [1.0] * len(s)},
        "o": {"x": [0.58] * len(s), "y": [0.0] * len(s)},
    }


def build_fallback_ks(prompt: str) -> dict:
    p = prompt.lower()

    if "волн" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": [make_kf(0, [0]), make_kf(30, [-5]), make_kf(60, [0]), make_kf(90, [5]), make_kf(120, [0])]},
            "p": {"a": 1, "k": [make_kf(0, [256, 256, 0]), make_kf(30, [250, 252, 0]), make_kf(60, [256, 256, 0]), make_kf(90, [262, 252, 0]), make_kf(120, [256, 256, 0])]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [make_kf(0, [100, 100]), make_kf(30, [103, 97]), make_kf(60, [98, 102]), make_kf(90, [103, 97]), make_kf(120, [100, 100])]},
        }

    if "монет" in p or "разворот" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [make_kf(0, [100, 100]), make_kf(30, [4, 102]), make_kf(60, [-100, 100]), make_kf(90, [-4, 102]), make_kf(120, [100, 100])]},
        }

    if "прозрачн" in p or "появ" in p or "исчез" in p:
        return {
            "o": {"a": 1, "k": [make_kf(0, [0]), make_kf(35, [100]), make_kf(85, [100]), make_kf(120, [0])]},
            "r": {"a": 0, "k": 0},
            "p": {"a": 1, "k": [make_kf(0, [256, 268, 0]), make_kf(35, [256, 256, 0]), make_kf(85, [256, 256, 0]), make_kf(120, [256, 244, 0])]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [make_kf(0, [85, 85]), make_kf(35, [100, 100]), make_kf(85, [100, 100]), make_kf(120, [92, 92])]},
        }

    if "хихик" in p or "сме" in p or "рж" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": [
                make_kf(0, [0]), make_kf(15, [-9]), make_kf(30, [9]), make_kf(45, [-9]),
                make_kf(60, [9]), make_kf(75, [-7]), make_kf(90, [7]), make_kf(120, [0])
            ]},
            "p": {"a": 1, "k": [
                make_kf(0, [256, 256, 0]), make_kf(15, [256, 236, 0]), make_kf(30, [256, 258, 0]),
                make_kf(45, [256, 236, 0]), make_kf(60, [256, 258, 0]), make_kf(75, [256, 240, 0]),
                make_kf(90, [256, 258, 0]), make_kf(120, [256, 256, 0])
            ]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [
                make_kf(0, [100, 100]), make_kf(15, [95, 106]), make_kf(30, [106, 94]),
                make_kf(45, [95, 106]), make_kf(60, [106, 94]), make_kf(120, [100, 100])
            ]},
        }

    if "злит" in p or "дрож" in p or "вибр" in p or "бешен" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": [
                make_kf(0, [0]), make_kf(10, [-6]), make_kf(20, [6]), make_kf(30, [-7]),
                make_kf(40, [7]), make_kf(50, [-6]), make_kf(60, [6]), make_kf(70, [-7]),
                make_kf(80, [7]), make_kf(90, [-5]), make_kf(100, [5]), make_kf(120, [0])
            ]},
            "p": {"a": 1, "k": [
                make_kf(0, [256, 256, 0]), make_kf(15, [248, 254, 0]), make_kf(30, [264, 258, 0]),
                make_kf(45, [248, 258, 0]), make_kf(60, [264, 254, 0]), make_kf(75, [249, 256, 0]),
                make_kf(90, [263, 256, 0]), make_kf(120, [256, 256, 0])
            ]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [make_kf(0, [100, 100]), make_kf(40, [106, 106]), make_kf(80, [106, 106]), make_kf(120, [100, 100])]},
        }

    if "сердц" in p or "пульс" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [
                make_kf(0, [100, 100]), make_kf(14, [108, 108]), make_kf(28, [97, 97]),
                make_kf(42, [106, 106]), make_kf(60, [100, 100]), make_kf(120, [100, 100])
            ]},
        }

    if "сальто" in p or "кувыр" in p or "оборот" in p or "волч" in p:
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": [make_kf(0, [0]), make_kf(60, [180]), make_kf(120, [360])]},
            "p": {"a": 1, "k": [make_kf(0, [256, 256, 0]), make_kf(60, [256, 224, 0]), make_kf(120, [256, 256, 0])]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": [make_kf(0, [100, 100]), make_kf(60, [94, 94]), make_kf(120, [100, 100])]},
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": {"a": 1, "k": [make_kf(0, [0]), make_kf(30, [-8]), make_kf(60, [0]), make_kf(90, [8]), make_kf(120, [0])]},
        "p": {"a": 1, "k": [
            make_kf(0, [256, 256, 0]), make_kf(15, [256, 266, 0]), make_kf(40, [256, 220, 0]),
            make_kf(65, [256, 264, 0]), make_kf(90, [256, 228, 0]), make_kf(120, [256, 256, 0])
        ]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 1, "k": [
            make_kf(0, [100, 100]), make_kf(15, [108, 92]), make_kf(40, [94, 108]),
            make_kf(65, [106, 94]), make_kf(90, [95, 106]), make_kf(120, [100, 100])
        ]},
    }


def normalize_and_clamp_ks(ks: dict, in_place: bool) -> dict:
    max_shift = 8.0 if in_place else 34.0
    max_scale = 104.0 if in_place else 112.0
    min_scale = 92.0 if in_place else 86.0

    p_prop = ks.get("p", {"a": 0, "k": [256, 256, 0]})
    if p_prop.get("a") == 1 and isinstance(p_prop.get("k"), list):
        kfs = p_prop["k"]
        for kf in kfs:
            s = kf.get("s", [256, 256, 0])
            if len(s) >= 2:
                dx = max(-max_shift, min(max_shift, s[0] - 256))
                dy = max(-max_shift, min(max_shift, s[1] - 256))
                kf["s"] = [round(256 + dx, 1), round(256 + dy, 1), 0]
            if "i" not in kf:
                kf["i"] = {"x": [0.42, 0.42, 0.42], "y": [1.0, 1.0, 1.0]}
                kf["o"] = {"x": [0.58, 0.58, 0.58], "y": [0.0, 0.0, 0.0]}
        kfs[0]["s"] = [256, 256, 0]
        kfs[-1]["s"] = [256, 256, 0]
    else:
        ks["p"] = {"a": 0, "k": [256, 256, 0]}

    s_prop = ks.get("s", {"a": 0, "k": [100, 100]})
    if s_prop.get("a") == 1 and isinstance(s_prop.get("k"), list):
        kfs = s_prop["k"]
        for kf in kfs:
            s = kf.get("s", [100, 100])
            if len(s) >= 2:
                sx, sy = s[0], s[1]
                if sx < 0:
                    sx = max(-max_scale, sx)
                else:
                    sx = max(4.0 if sx < 20 else min_scale, min(max_scale, sx))
                sy = max(min_scale, min(max_scale, sy))
                kf["s"] = [round(sx, 1), round(sy, 1)]
            if "i" not in kf:
                kf["i"] = {"x": [0.42, 0.42], "y": [1.0, 1.0]}
                kf["o"] = {"x": [0.58, 0.58], "y": [0.0, 0.0]}
        kfs[0]["s"] = [100, 100]
        kfs[-1]["s"] = [100, 100]
    else:
        ks["s"] = {"a": 0, "k": [100, 100]}

    r_prop = ks.get("r", {"a": 0, "k": 0})
    if r_prop.get("a") == 1 and isinstance(r_prop.get("k"), list):
        kfs = r_prop["k"]
        for kf in kfs:
            if "i" not in kf:
                kf["i"] = {"x": [0.42], "y": [1.0]}
                kf["o"] = {"x": [0.58], "y": [0.0]}
        if abs(kfs[-1]["s"][0] % 360) > 1:
            kfs[-1]["s"] = [kfs[0]["s"][0]]
    else:
        ks["r"] = {"a": 0, "k": 0}

    o_prop = ks.get("o", {"a": 0, "k": 100})
    if o_prop.get("a") == 1 and isinstance(o_prop.get("k"), list):
        kfs = o_prop["k"]
        for kf in kfs:
            val = max(0, min(100, kf.get("s", [100])[0]))
            kf["s"] = [val]
            if "i" not in kf:
                kf["i"] = {"x": [0.42], "y": [1.0]}
                kf["o"] = {"x": [0.58], "y": [0.0]}
        kfs[-1]["s"] = [kfs[0]["s"][0]]
    else:
        ks["o"] = {"a": 0, "k": 100}

    ks["a"] = {"a": 0, "k": [256, 256, 0]}
    return ks


async def generate_ks_with_ai(prompt: str, in_place: bool) -> dict:
    if not GROQ_API_KEY:
        return build_fallback_ks(prompt)

    mode_hint = (
        "Анимация на месте без вылетов: смещение p от [256,256,0] не более ±7 пикселей, масштаб s от 94 до 104."
        if in_place else
        "Выразительная амплитудная анимация с заступом: прыжки/смещение p от [256,256,0] на 22-34 пикселя, масштаб s от 88 до 112, наклон r на 8-16 градусов."
    )

    sys_msg = " ".join([
        "Ты создаешь 2D-анимацию Lottie JSON для Telegram TGS (60 FPS, 120 кадров, t от 0 до 120, холст 512x512).",
        "Верни ТОЛЬКО чистый JSON-объект для блока 'ks' с ключами: 'o' (прозрачность 0-100), 'r' (поворот в градусах), 'p' (позиция [x,y,0]), 'a' ([256,256,0]), 's' (масштаб [sx,sy]).",
        "Кадры t=0 и t=120 должны совпадать по значениям (для поворота на 360 допустимо t=0:[0] и t=120:[360]).",
        "В каждый ключевой кадр добавляй плавную интерполяцию: 'i':{'x':[0.42],'y':[1]},'o':{'x':[0.58],'y':[0]} (по размерности массива s).",
        "Для эффекта монетки используй сжатие масштаба X от [100,100] через [4,102] в [-100,100] и обратно.",
        mode_hint,
    ])

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Сделай заметную, живую 2D-анимацию: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.45,
                response_format={"type": "json_object"},
            ),
            timeout=22.0,
        )
        raw = resp.choices[0].message.content
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        parsed = json.loads(match.group(0) if match else raw)
        if all(k in parsed for k in ("o", "r", "p", "s")):
            return normalize_and_clamp_ks(parsed, in_place)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")

    return build_fallback_ks(prompt)


async def build_tgs_bytes(image_bytes: bytes, prompt: str) -> bytes | None:
    in_place = is_in_place_animation(prompt)
    hi_canvas = await asyncio.to_thread(prepare_canvas, image_bytes, prompt)
    ks_data = await generate_ks_with_ai(prompt, in_place)

    for precision in (3, 2, 1):
        groups = await asyncio.to_thread(vectorize_to_lottie_groups, hi_canvas, precision)
        if not groups:
            return None

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "CustomEmojiTGS",
            "ddd": 0,
            "assets": [],
            "layers": [{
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
            }],
        }

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw_json, compresslevel=9)
        if len(compressed) < 63500:
            return compressed

    return None


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    status = await message.answer(f"⏳ Делаю анимацию «{prompt}» (60 FPS, гладкий вектор)...")
    try:
        tgs_data = await build_tgs_bytes(image_bytes, prompt)
        if not tgs_data:
            await status.edit_text("❌ Картинка слишком сложная для лимита Telegram (64 КБ). Попробуй изображение попроще.")
            return

        doc = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(doc, caption=f"✅ Анимация: {prompt}")
        await status.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status.edit_text(f"❌ Ошибка при сборке: {type(e).__name__}: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    await message.answer(
        "Привет! Отправляй картинку (файлом или фото) и пиши команду движения — можно в подписи, ДО картинки или ПОСЛЕ неё.\n\n"
        "Примеры:\n"
        "• Плавная волна (без рамки, почти на весь кадр)\n"
        "• Крутится как монетка\n"
        "• Появляется из прозрачности\n"
        "• Хихикает / Прыгает от радости / Злится / Сердцебиение / Сальто"
    )


@dp.message(F.photo | F.document)
async def handle_media(message: types.Message):
    if not is_allowed(message.from_user.id):
        return

    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        return

    file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    img_bytes = buf.getvalue()

    uid = message.from_user.id
    state = user_state.setdefault(uid, {})
    state["last_image"] = img_bytes

    prompt = (message.caption or "").strip() or state.pop("pending_prompt", None)
    if prompt:
        await process_and_send(message, img_bytes, prompt)
    else:
        await message.answer("🖼 Картинку получила! Напиши следующим сообщением, какую анимацию сделать:")


@dp.message(F.text)
async def handle_text(message: types.Message):
    if not is_allowed(message.from_user.id):
        return

    text = message.text.strip()
    if not text or text.startswith("/"):
        return

    uid = message.from_user.id
    state = user_state.setdefault(uid, {})

    if "last_image" in state:
        await process_and_send(message, state["last_image"], text)
    else:
        state["pending_prompt"] = text
        await message.answer(f"✍️ Запомнила команду «{text}». Теперь отправь картинку файлом или фото!")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    import aiohttp
    async with aiohttp.ClientSession() as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(url) as resp:
                    logging.info(f"Keep-alive ping: {resp.status}")
            except Exception:
                pass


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
