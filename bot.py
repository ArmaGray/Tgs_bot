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

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageFilter
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

USER_STATE: dict[int, dict] = {}


def is_authorized(user_id: int | None) -> bool:
    return user_id in ALLOWED_USERS


def classify_animation_mode(prompt: str) -> str:
    p = prompt.lower()
    in_place_keywords = [
        "волна", "волн", "монет", "крутится как монет", "разворот",
        "прозрачн", "появл", "исчез", "мига", "пульс", "сердц",
        "дрож", "вибр", "злит", "бешен", "на месте", "свеч", "неон"
    ]
    bouncy_keywords = [
        "прыг", "подпрыг", "хихик", "смех", "смеет", "раду", "лику",
        "сальто", "кувырок", "маятник", "неваляш", "кача", "испуг",
        "шок", "парит", "летит", "полет", "полёт", "кива", "стук",
        "волч", "оборот", "вращ", "груст", "устал", "оседа"
    ]
    for kw in bouncy_keywords:
        if kw in p:
            return "bouncy"
    for kw in in_place_keywords:
        if kw in p:
            return "in_place"
    return "bouncy"


def remove_outer_bg(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    alpha_vals = [pixels[x, y][3] for x in range(0, w, max(1, w // 20)) for y in range(0, h, max(1, h // 20))]
    if any(a < 240 for a in alpha_vals):
        return img

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    def is_bg(r, g, b):
        return abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b) < 65

    visited = [[False] * h for _ in range(w)]
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            if is_bg(*pixels[x, y][:3]):
                visited[x][y] = True
                q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not visited[x][y] and is_bg(*pixels[x, y][:3]):
                visited[x][y] = True
                q.append((x, y))

    while q:
        cx, cy = q.popleft()
        pixels[cx, cy] = (0, 0, 0, 0)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny]:
                if is_bg(*pixels[nx, ny][:3]):
                    visited[nx][ny] = True
                    q.append((nx, ny))

    return img


def prepare_canvas_1024(image_bytes: bytes, mode: str) -> Image.Image:
    raw = Image.open(io.BytesIO(image_bytes))
    img = remove_outer_bg(raw)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    target_512 = 496 if mode == "in_place" else 444
    target_1024 = target_512 * 2

    img.thumbnail((target_1024, target_1024), Image.Resampling.LANCZOS)

    r, g, b, a = img.split()
    a = a.filter(ImageFilter.GaussianBlur(radius=1.2))
    a = a.point(lambda v: 0 if v < 60 else (255 if v > 195 else int((v - 60) * 255 / 135)))
    img = Image.merge("RGBA", (r, g, b, a))

    canvas = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    offset = ((1024 - img.width) // 2, (1024 - img.height) // 2)
    canvas.paste(img, offset, img)
    return canvas


def trace_to_svg(canvas_1024: Image.Image, precision: int = 4) -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        canvas_1024.save(png_path, "PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            opts = {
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
            for k, v in opts.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
            if hasattr(cfg, "convert_file"):
                cfg.convert_file(png_path, svg_path)
            else:
                vtracer.convert_file(png_path, svg_path, cfg)
        else:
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

        with open(svg_path, "r", encoding="utf-8") as f:
            return f.read()


def hex_to_lottie_rgb(hex_color: str) -> list[float]:
    h = hex_color.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return [0.5, 0.5, 0.5, 1.0]
    return [
        round(int(h[0:2], 16) / 255.0, 4),
        round(int(h[2:4], 16) / 255.0, 4),
        round(int(h[4:6], 16) / 255.0, 4),
        1.0,
    ]


def parse_svg_path_to_lottie_shapes(d: str, tx: float = 0.0, ty: float = 0.0) -> list[dict]:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    idx = 0
    cmd = ""
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    vertices, in_tangents, out_tangents = [], [], []
    closed = False

    def scale_pt(x: float, y: float) -> list[float]:
        return [round((x + tx) * 0.5, 2), round((y + ty) * 0.5, 2)]

    def flush():
        nonlocal vertices, in_tangents, out_tangents, closed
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
        closed = False

    def next_f() -> float:
        nonlocal idx
        val = float(tokens[idx])
        idx += 1
        return val

    while idx < len(tokens):
        tok = tokens[idx]
        if tok.isalpha():
            cmd = tok
            idx += 1
            if cmd in ("Z", "z"):
                cx, cy = sx, sy
                closed = True
                flush()
            continue

        if cmd in ("M", "m"):
            flush()
            x, y = next_f(), next_f()
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            vertices.append(scale_pt(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x, y = next_f(), next_f()
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            vertices.append(scale_pt(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("H", "h"):
            x = next_f()
            if cmd == "h":
                x += cx
            cx = x
            vertices.append(scale_pt(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("V", "v"):
            y = next_f()
            if cmd == "v":
                y += cy
            cy = y
            vertices.append(scale_pt(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("C", "c"):
            x1, y1, x2, y2, x, y = next_f(), next_f(), next_f(), next_f(), next_f(), next_f()
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if vertices:
                out_tangents[-1] = [round((x1 - cx) * 0.5, 2), round((y1 - cy) * 0.5, 2)]
            vertices.append(scale_pt(x, y))
            in_tangents.append([round((x2 - x) * 0.5, 2), round((y2 - y) * 0.5, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y

        elif cmd in ("Q", "q"):
            x1, y1, x, y = next_f(), next_f(), next_f(), next_f()
            if cmd == "q":
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            c1x = cx + (2.0 / 3.0) * (x1 - cx)
            c1y = cy + (2.0 / 3.0) * (y1 - cy)
            c2x = x + (2.0 / 3.0) * (x1 - x)
            c2y = y + (2.0 / 3.0) * (y1 - y)
            if vertices:
                out_tangents[-1] = [round((c1x - cx) * 0.5, 2), round((c1y - cy) * 0.5, 2)]
            vertices.append(scale_pt(x, y))
            in_tangents.append([round((c2x - x) * 0.5, 2), round((c2y - y) * 0.5, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
        else:
            idx += 1

    flush()
    return shapes


def svg_to_lottie_groups(svg_text: str) -> list[dict]:
    root = ET.fromstring(svg_text)
    groups = []

    def walk(elem, tx: float = 0.0, ty: float = 0.0):
        tr = elem.attrib.get("transform", "")
        m = re.search(r"translate\(\s*([-+\d.eE]+)(?:[\s,]+([-+\d.eE]+))?\s*\)", tr)
        if m:
            tx += float(m.group(1))
            ty += float(m.group(2) or 0.0)

        tag = elem.tag.split("}")[-1]
        if tag == "path":
            d = elem.attrib.get("d", "")
            fill = elem.attrib.get("fill", "#000000")
            if fill.lower() == "none" or not d:
                return
            sh_list = parse_svg_path_to_lottie_shapes(d, tx, ty)
            if not sh_list:
                return
            items = list(sh_list)
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": hex_to_lottie_rgb(fill)},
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
        else:
            for child in elem:
                walk(child, tx, ty)

    walk(root)
    groups.reverse()
    return groups


def make_kf(t: int, start_val: list[float], end_val: list[float] | None = None, is_last: bool = False) -> dict:
    if is_last:
        return {"t": t, "s": start_val}
    dim = len(start_val)
    return {
        "t": t,
        "s": start_val,
        "e": end_val if end_val is not None else start_val,
        "i": {"x": [0.42] * dim, "y": [1.0] * dim},
        "o": {"x": [0.58] * dim, "y": [0.0] * dim},
    }


def build_keyframe_series(points: list[tuple[int, list[float]]]) -> dict:
    kfs = []
    for idx, (t, val) in enumerate(points):
        if idx == len(points) - 1:
            kfs.append(make_kf(t, val, is_last=True))
        else:
            kfs.append(make_kf(t, val, points[idx + 1][1], is_last=False))
    return {"a": 1, "k": kfs}


def fallback_ks(prompt: str, mode: str) -> dict:
    p = prompt.lower()
    ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "разворот" in p:
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]),
            (30, [4, 102, 100]),
            (60, [-100, 100, 100]),
            (90, [-4, 102, 100]),
            (120, [100, 100, 100]),
        ])
    elif "волна" in p or "волн" in p:
        ks["r"] = build_keyframe_series([
            (0, [0]), (30, [-5]), (60, [0]), (90, [5]), (120, [0])
        ])
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]),
            (30, [103, 97, 100]),
            (60, [100, 100, 100]),
            (90, [97, 103, 100]),
            (120, [100, 100, 100]),
        ])
    elif "прозрачн" in p or "появл" in p:
        ks["o"] = build_keyframe_series([
            (0, [0]), (30, [100]), (90, [100]), (120, [0])
        ])
        ks["s"] = build_keyframe_series([
            (0, [82, 82, 100]), (30, [100, 100, 100]), (90, [100, 100, 100]), (120, [82, 82, 100])
        ])
    elif "мига" in p or "неон" in p:
        ks["o"] = build_keyframe_series([
            (0, [100]), (20, [25]), (40, [100]), (60, [25]), (80, [100]), (100, [25]), (120, [100])
        ])
    elif "сердц" in p or "пульс" in p:
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]),
            (15, [110, 110, 100]),
            (30, [98, 98, 100]),
            (45, [112, 112, 100]),
            (70, [100, 100, 100]),
            (120, [100, 100, 100]),
        ])
    elif "хихик" in p or "смех" in p or "смеет" in p:
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]),
            (15, [256, 236, 0]),
            (30, [256, 256, 0]),
            (45, [256, 236, 0]),
            (60, [256, 256, 0]),
            (75, [256, 236, 0]),
            (90, [256, 256, 0]),
            (120, [256, 256, 0]),
        ])
        ks["r"] = build_keyframe_series([
            (0, [0]), (15, [-9]), (30, [9]), (45, [-9]), (60, [9]), (75, [-6]), (90, [0]), (120, [0])
        ])
    elif "злит" in p or "дрож" in p or "вибр" in p:
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]), (10, [244, 252, 0]), (20, [268, 260, 0]),
            (30, [244, 260, 0]), (40, [268, 252, 0]), (50, [246, 256, 0]),
            (60, [266, 256, 0]), (75, [250, 254, 0]), (90, [262, 258, 0]),
            (120, [256, 256, 0])
        ])
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]), (45, [106, 106, 100]), (120, [100, 100, 100])
        ])
    elif "сальто" in p or "кувырок" in p or "волч" in p or "оборот" in p:
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]), (60, [256, 218, 0]), (120, [256, 256, 0])
        ])
        ks["r"] = build_keyframe_series([
            (0, [0]), (60, [180]), (120, [360])
        ])
    elif "маятник" in p or "неваляш" in p or "кача" in p:
        ks["r"] = build_keyframe_series([
            (0, [0]), (30, [-18]), (60, [0]), (90, [18]), (120, [0])
        ])
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]), (30, [238, 252, 0]), (60, [256, 256, 0]), (90, [274, 252, 0]), (120, [256, 256, 0])
        ])
    elif "груст" in p or "устал" in p or "оседа" in p:
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]), (60, [256, 282, 0]), (120, [256, 256, 0])
        ])
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]), (60, [108, 88, 100]), (120, [100, 100, 100])
        ])
    else:
        ks["p"] = build_keyframe_series([
            (0, [256, 256, 0]),
            (30, [256, 224, 0]),
            (60, [256, 264, 0]),
            (90, [256, 232, 0]),
            (120, [256, 256, 0]),
        ])
        ks["s"] = build_keyframe_series([
            (0, [100, 100, 100]),
            (30, [94, 108, 100]),
            (60, [108, 92, 100]),
            (90, [96, 106, 100]),
            (120, [100, 100, 100]),
        ])
        ks["r"] = build_keyframe_series([
            (0, [0]), (30, [-8]), (60, [0]), (90, [8]), (120, [0])
        ])

    return ks


def normalize_and_clamp_ks(ks: dict, mode: str) -> dict:
    max_shift = 8 if mode == "in_place" else 34
    max_scale = 104.0 if mode == "in_place" else 112.0
    min_scale = 85.0

    def clamp_val(prop: str, val: list[float]) -> list[float]:
        if prop == "p":
            x = max(256 - max_shift, min(256 + max_shift, float(val[0])))
            y = max(256 - max_shift, min(256 + max_shift, float(val[1])))
            return [round(x, 2), round(y, 2), 0]
        if prop == "s":
            sx = float(val[0])
            sy = float(val[1])
            if abs(sx) >= 15:
                sign_x = -1.0 if sx < 0 else 1.0
                sx = sign_x * max(min_scale, min(max_scale, abs(sx)))
            sy = max(min_scale, min(max_scale, sy))
            return [round(sx, 2), round(sy, 2), 100]
        if prop == "o":
            return [round(max(0.0, min(100.0, float(val[0]))), 2)]
        if prop == "r":
            return [round(float(val[0]), 2)]
        return val

    res = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    for prop in ("o", "r", "p", "s"):
        if prop not in ks or not isinstance(ks[prop], dict):
            continue
        block = ks[prop]
        if block.get("a") == 1 and isinstance(block.get("k"), list) and len(block["k"]) >= 2:
            pts = []
            for item in block["k"]:
                if isinstance(item, dict) and "t" in item and "s" in item:
                    t = int(item["t"])
                    s_raw = item["s"] if isinstance(item["s"], list) else [item["s"]]
                    pts.append((t, clamp_val(prop, s_raw)))
            if len(pts) >= 2:
                pts[0] = (0, pts[0][1])
                pts[-1] = (120, pts[0][1])
                res[prop] = build_keyframe_series(pts)
        elif block.get("a") == 0 and "k" in block:
            raw_k = block["k"] if isinstance(block["k"], list) else [block["k"]]
            res[prop] = {"a": 0, "k": clamp_val(prop, raw_k)}

    return res


async def get_ai_ks(prompt: str, mode: str) -> dict:
    if not GROQ_API_KEY:
        return fallback_ks(prompt, mode)

    bounds_hint = (
        "Объект почти на весь экран (496x496 из 512). Двигай на месте без сдвига позиции (p всегда [256,256,0]), масштаб не выше 103."
        if mode == "in_place"
        else "Объект размера 444x444 из 512. Сделай выразительную анимацию со сдвигом позиции до +-32 пикселей, наклоном до 16 градусов и масштабом до 110."
    )

    sys_msg = (
        "Ты генератор 2D-анимации Lottie JSON для Telegram TGS (60 FPS, 120 кадров, t от 0 до 120). "
        "Верни ТОЛЬКО чистый JSON-объект для блока 'ks' с ключами 'o', 'r', 'p', 's'. "
        "Кадр t=0 и кадр t=120 должны быть идентичны (зацикленная анимация). "
        "Базовая позиция p=[256,256,0], базовый масштаб s=[100,100,100], прозрачность o=[100], поворот r=[0]. "
        + bounds_hint
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Создай 2D анимацию для команды: {prompt}"},
                ],
                temperature=0.45,
            ),
            timeout=25.0,
        )
        text = resp.choices[0].message.content.strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return fallback_ks(prompt, mode)
        raw_ks = json.loads(m.group(0))
        return normalize_and_clamp_ks(raw_ks, mode)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return fallback_ks(prompt, mode)


async def build_tgs_from_image(image_bytes: bytes, prompt: str) -> bytes | None:
    mode = classify_animation_mode(prompt)
    canvas_1024 = await asyncio.to_thread(prepare_canvas_1024, image_bytes, mode)
    ks_data = await get_ai_ks(prompt, mode)

    for precision in (4, 3, 2, 1):
        svg_text = await asyncio.to_thread(trace_to_svg, canvas_1024, precision)
        groups = await asyncio.to_thread(svg_to_lottie_groups, svg_text)
        if not groups:
            return None

        lottie_doc = {
            "tgs": 1,
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "CustomEmoji",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorLayer",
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
        compressed = gzip.compress(raw_json, compresslevel=9)
        if len(compressed) <= 64000:
            return compressed

    return None


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    status = await message.answer(f"⏳ Создаю векторный .tgs (60 FPS): «{prompt}»...")
    try:
        tgs_bytes = await build_tgs_from_image(image_bytes, prompt)
        if not tgs_bytes:
            await status.edit_text("❌ Картинка слишком сложная для лимита 64 КБ. Попробуй изображение с меньшим числом мелких деталей.")
            return
        doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(doc, caption=f"✅ Анимация: {prompt}")
        await status.delete()
    except Exception as e:
        logging.exception("Build error")
        await status.edit_text(f"❌ Ошибка при сборке: {type(e).__name__}: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    await message.answer(
        "Привет! Отправь или перешли мне картинку файлом, а команду движения напиши ДО, ПОСЛЕ или в подписи.
"
        "Примеры: «Плавная волна», «Прыгает от радости», «Хихикает», «Крутится как монетка», «Появляется из прозрачности»."
    )


@dp.message(F.photo | F.document)
async def handle_media(message: types.Message):
    uid = message.from_user.id if message.from_user else None
    if not is_authorized(uid):
        return

    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        return

    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, buf)
    img_bytes = buf.getvalue()

    state = USER_STATE.setdefault(uid, {})
    state["last_image"] = img_bytes

    prompt = (message.caption or "").strip() or state.pop("pending_prompt", "")
    if prompt:
        await process_and_send(message, img_bytes, prompt)
    else:
        await message.answer("🖼 Картинку получила! Теперь напиши текстом, какую анимацию сделать:")


@dp.message(F.text)
async def handle_text(message: types.Message):
    uid = message.from_user.id if message.from_user else None
    if not is_authorized(uid):
        return

    prompt = (message.text or "").strip()
    if not prompt or prompt.startswith("/"):
        return

    state = USER_STATE.setdefault(uid, {})
    if "last_image" in state:
        await process_and_send(message, state["last_image"], prompt)
    else:
        state["pending_prompt"] = prompt
        await message.answer(f"✍️ Запомнила команду «{prompt}». Теперь отправь картинку файлом!")


async def health(request):
    return web.Response(text="Bot is running!")


async def keep_alive():
    while True:
        await asyncio.sleep(600)
        if RENDER_EXTERNAL_URL:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL) as resp:
                        logging.info(f"Keep-alive ping: {resp.status}")
            except Exception as e:
                logging.warning(f"Keep-alive failed: {e}")


async def main():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    asyncio.create_task(keep_alive())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
