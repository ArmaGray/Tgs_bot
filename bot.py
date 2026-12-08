import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from groq import AsyncGroq
from PIL import Image, ImageFilter
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

user_state = {}


def is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


def prepare_clean_image(image_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")

    alpha = img.getchannel("A")
    extrema = alpha.getextrema()
    has_transparency = extrema[0] < 245

    if not has_transparency:
        w, h = img.size
        pixels = img.load()
        corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
        bg_colors = [pixels[x, y][:3] for x, y in corners]

        def is_bg(rgb):
            for bg in bg_colors:
                if abs(rgb[0] - bg[0]) + abs(rgb[1] - bg[1]) + abs(rgb[2] - bg[2]) < 55:
                    return True
            return False

        visited = set()
        stack = [c for c in corners if is_bg(pixels[c[0], c[1]][:3])]
        for c in stack:
            visited.add(c)

        while stack:
            cx, cy = stack.pop()
            pixels[cx, cy] = (0, 0, 0, 0)
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in visited:
                    if is_bg(pixels[nx, ny][:3]):
                        visited.add((nx, ny))
                        stack.append((nx, ny))

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas_1024 = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    img.thumbnail((992, 992), Image.Resampling.LANCZOS)
    offset = ((1024 - img.width) // 2, (1024 - img.height) // 2)
    canvas_1024.paste(img, offset)

    r, g, b, a = canvas_1024.split()
    a_blurred = a.filter(ImageFilter.GaussianBlur(radius=1.8))
    a_smooth = a_blurred.point(lambda p: 0 if p < 90 else (255 if p > 180 else int((p - 90) * (255 / 90))))
    canvas_1024 = Image.merge("RGBA", (r, g, b, a_smooth))

    return canvas_1024


def trace_to_lottie_shapes(canvas_1024: Image.Image, precision: int = 3) -> list:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_png:
        png_path = tmp_png.name
    svg_path = png_path + ".svg"

    try:
        canvas_1024.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            for attr, val in {
                "colormode": "color",
                "hierarchical": "stacked",
                "mode": "spline",
                "filter_speckle": 12,
                "color_precision": 6,
                "layer_difference": 16,
                "corner_threshold": 80,
                "length_threshold": 5.0,
                "max_iterations": 15,
                "splice_threshold": 60,
                "path_precision": precision,
            }.items():
                if hasattr(cfg, attr):
                    setattr(cfg, attr, val)
            cfg.convert_file(png_path, svg_path)
        elif hasattr(vtracer, "convert_file"):
            vtracer.convert_file(
                png_path,
                svg_path,
                colormode="color",
                hierarchical="stacked",
                mode="spline",
                filter_speckle=12,
                color_precision=6,
                layer_difference=16,
                corner_threshold=80,
                length_threshold=5.0,
                max_iterations=15,
                splice_threshold=60,
                path_precision=precision,
            )
        else:
            vtracer.convert_image_to_svg_py(
                png_path,
                svg_path,
                colormode="color",
                hierarchical="stacked",
                mode="spline",
                filter_speckle=12,
                color_precision=6,
                layer_difference=16,
                corner_threshold=80,
                length_threshold=5.0,
                max_iterations=15,
                splice_threshold=60,
                path_precision=precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()
    finally:
        if os.path.exists(png_path):
            os.remove(png_path)
        if os.path.exists(svg_path):
            os.remove(svg_path)

    groups = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag == "path":
            d = elem.attrib.get("d", "")
            fill_hex = elem.attrib.get("fill", "#000000")
            if not d or fill_hex == "none":
                continue

            tx, ty = 0.0, 0.0
            transform = elem.attrib.get("transform", "")
            m_tr = re.search(r"translate\(([-0-9.]+)[,\s]+([-0-9.]+)\)", transform)
            if m_tr:
                tx, ty = float(m_tr.group(1)), float(m_tr.group(2))

            subpaths = parse_svg_path_to_lottie(d, tx, ty, scale=0.5)
            if not subpaths:
                continue

            rgb = hex_to_rgb01(fill_hex)
            items = []
            for sp in subpaths:
                items.append({
                    "ty": "sh",
                    "d": 1,
                    "ks": {"a": 0, "k": sp},
                    "nm": "Path",
                })
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": rgb + [1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "bm": 0,
                "nm": "Fill",
            })
            items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            })
            groups.append({"ty": "gr", "it": items, "nm": "ShapeGroup"})

    groups.reverse()
    return groups


def hex_to_rgb01(hex_str: str) -> list:
    hex_str = hex_str.lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) != 6:
        return [0.0, 0.0, 0.0]
    return [
        round(int(hex_str[0:2], 16) / 255.0, 3),
        round(int(hex_str[2:4], 16) / 255.0, 3),
        round(int(hex_str[4:6], 16) / 255.0, 3),
    ]


def parse_svg_path_to_lottie(d: str, tx: float, ty: float, scale: float = 0.5) -> list:
    tokens = re.findall(r"[MmLlHhVvCcQqZz]|[-+]?(?:\d+\.\d+|\d+|\.\d+)(?:[eE][-+]?\d+)?", d)
    subpaths = []
    v = []
    i_tan = []
    o_tan = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    idx = 0

    def next_f():
        nonlocal idx
        val = float(tokens[idx])
        idx += 1
        return val

    def add_pt(px, py, ix=0.0, iy=0.0, ox=0.0, oy=0.0):
        v.append([round((px + tx) * scale, 2), round((py + ty) * scale, 2)])
        i_tan.append([round(ix * scale, 2), round(iy * scale, 2)])
        o_tan.append([round(ox * scale, 2), round(oy * scale, 2)])

    def close_subpath(closed: bool):
        nonlocal v, i_tan, o_tan
        if len(v) >= 2:
            subpaths.append({"c": closed, "v": v, "i": i_tan, "o": o_tan})
        v, i_tan, o_tan = [], [], []

    while idx < len(tokens):
        t = tokens[idx]
        if re.match(r"^[MmLlHhVvCcQqZz]$", t):
            cmd = t
            idx += 1
            if cmd in ("Z", "z"):
                close_subpath(True)
                cx, cy = sx, sy
                continue

        if cmd in ("M", "m"):
            close_subpath(False)
            x, y = next_f(), next_f()
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            add_pt(cx, cy)
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x, y = next_f(), next_f()
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            add_pt(cx, cy)

        elif cmd in ("H", "h"):
            x = next_f()
            if cmd == "h":
                x += cx
            cx = x
            add_pt(cx, cy)

        elif cmd in ("V", "v"):
            y = next_f()
            if cmd == "v":
                y += cy
            cy = y
            add_pt(cx, cy)

        elif cmd in ("C", "c"):
            x1, y1 = next_f(), next_f()
            x2, y2 = next_f(), next_f()
            x, y = next_f(), next_f()
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if o_tan:
                o_tan[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            add_pt(x, y, ix=(x2 - x), iy=(y2 - y))
            cx, cy = x, y

        elif cmd in ("Q", "q"):
            x1, y1 = next_f(), next_f()
            x, y = next_f(), next_f()
            if cmd == "q":
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            c1x = cx + (2.0 / 3.0) * (x1 - cx)
            c1y = cy + (2.0 / 3.0) * (y1 - cy)
            c2x = x + (2.0 / 3.0) * (x1 - x)
            c2y = y + (2.0 / 3.0) * (y1 - y)
            if o_tan:
                o_tan[-1] = [round((c1x - cx) * scale, 2), round((c1y - cy) * scale, 2)]
            add_pt(x, y, ix=(c2x - x), iy=(c2y - y))
            cx, cy = x, y
        else:
            idx += 1

    close_subpath(False)
    return subpaths


def make_smooth_keyframes(frames: list) -> list:
    res = []
    for idx, f in enumerate(frames):
        item = {"t": f["t"], "s": f["s"]}
        if idx < len(frames) - 1:
            dim = len(f["s"]) if isinstance(f["s"], list) else 1
            item["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
            item["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
        res.append(item)
    return res


def fallback_animation(prompt: str) -> dict:
    p_low = prompt.lower()

    if any(w in p_low for w in ["монет", "3d", "разворот", "переворот", "крутит"]):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [256, 256, 0]},
                {"t": 30, "s": [256, 232, 0]},
                {"t": 60, "s": [256, 256, 0]},
                {"t": 90, "s": [256, 232, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ])},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [100, 100, 100]},
                {"t": 30, "s": [4, 106, 100]},
                {"t": 60, "s": [-100, 100, 100]},
                {"t": 90, "s": [-4, 106, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ])},
        }

    if any(w in p_low for w in ["хихик", "смех", "смеет", "ржет", "весел", "улыб"]):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [0]},
                {"t": 15, "s": [-14]},
                {"t": 30, "s": [14]},
                {"t": 45, "s": [-12]},
                {"t": 60, "s": [12]},
                {"t": 75, "s": [-14]},
                {"t": 90, "s": [14]},
                {"t": 105, "s": [-8]},
                {"t": 120, "s": [0]},
            ])},
            "p": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [256, 256, 0]},
                {"t": 15, "s": [256, 224, 0]},
                {"t": 30, "s": [256, 268, 0]},
                {"t": 45, "s": [256, 228, 0]},
                {"t": 60, "s": [256, 266, 0]},
                {"t": 75, "s": [256, 224, 0]},
                {"t": 90, "s": [256, 268, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ])},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [100, 100, 100]},
                {"t": 15, "s": [94, 112, 100]},
                {"t": 30, "s": [112, 90, 100]},
                {"t": 45, "s": [95, 110, 100]},
                {"t": 60, "s": [110, 92, 100]},
                {"t": 75, "s": [94, 112, 100]},
                {"t": 90, "s": [112, 90, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ])},
        }

    if any(w in p_low for w in ["прозрач", "появ", "исчез", "тает", "мига", "неон"]):
        return {
            "o": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [0]},
                {"t": 35, "s": [100]},
                {"t": 85, "s": [100]},
                {"t": 120, "s": [0]},
            ])},
            "r": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [-12]},
                {"t": 40, "s": [4]},
                {"t": 85, "s": [0]},
                {"t": 120, "s": [12]},
            ])},
            "p": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [256, 290, 0]},
                {"t": 35, "s": [256, 250, 0]},
                {"t": 85, "s": [256, 256, 0]},
                {"t": 120, "s": [256, 222, 0]},
            ])},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [65, 65, 100]},
                {"t": 35, "s": [108, 108, 100]},
                {"t": 85, "s": [100, 100, 100]},
                {"t": 120, "s": [65, 65, 100]},
            ])},
        }

    if any(w in p_low for w in ["зл", "дрож", "тряс", "шок", "испуг", "беш"]):
        frames_p = []
        frames_r = []
        for t in range(0, 121, 10):
            if t in (0, 120):
                frames_p.append({"t": t, "s": [256, 256, 0]})
                frames_r.append({"t": t, "s": [0]})
            else:
                dx = 16 if (t // 10) % 2 == 1 else -16
                dy = -10 if (t // 10) % 3 == 0 else 10
                ang = 9 if (t // 10) % 2 == 1 else -9
                frames_p.append({"t": t, "s": [256 + dx, 256 + dy, 0]})
                frames_r.append({"t": t, "s": [ang]})
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": make_smooth_keyframes(frames_r)},
            "p": {"a": 1, "k": make_smooth_keyframes(frames_p)},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [100, 100, 100]},
                {"t": 60, "s": [112, 112, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ])},
        }

    if any(w in p_low for w in ["сальт", "кувыр", "360", "оборот", "волч"]):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [0]},
                {"t": 60, "s": [180]},
                {"t": 120, "s": [360]},
            ])},
            "p": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [256, 256, 0]},
                {"t": 60, "s": [256, 226, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ])},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": make_smooth_keyframes([
                {"t": 0, "s": [100, 100, 100]},
                {"t": 60, "s": [82, 82, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ])},
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": {"a": 1, "k": make_smooth_keyframes([
            {"t": 0, "s": [0]},
            {"t": 30, "s": [-12]},
            {"t": 60, "s": [0]},
            {"t": 90, "s": [12]},
            {"t": 120, "s": [0]},
        ])},
        "p": {"a": 1, "k": make_smooth_keyframes([
            {"t": 0, "s": [256, 256, 0]},
            {"t": 30, "s": [256, 224, 0]},
            {"t": 60, "s": [256, 268, 0]},
            {"t": 90, "s": [256, 224, 0]},
            {"t": 120, "s": [256, 256, 0]},
        ])},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 1, "k": make_smooth_keyframes([
            {"t": 0, "s": [100, 100, 100]},
            {"t": 30, "s": [94, 112, 100]},
            {"t": 60, "s": [112, 92, 100]},
            {"t": 90, "s": [94, 112, 100]},
            {"t": 120, "s": [100, 100, 100]},
        ])},
    }


def boost_and_clamp_ks(ks: dict) -> dict:
    default_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }
    if not isinstance(ks, dict):
        return default_ks

    ks["a"] = {"a": 0, "k": [256, 256, 0]}

    p_prop = ks.get("p", default_ks["p"])
    if isinstance(p_prop, dict) and p_prop.get("a") == 1 and isinstance(p_prop.get("k"), list):
        frames = []
        for kf in p_prop["k"]:
            t = int(kf.get("t", 0))
            s = kf.get("s", [256, 256, 0])
            if t == 0 or t >= 118:
                frames.append({"t": 0 if t == 0 else 120, "s": [256, 256, 0]})
            else:
                dx = max(-34, min(34, float(s[0]) - 256.0))
                dy = max(-34, min(34, float(s[1]) - 256.0))
                if 0 < abs(dx) < 12:
                    dx = 16.0 if dx > 0 else -16.0
                if 0 < abs(dy) < 12:
                    dy = 18.0 if dy > 0 else -18.0
                frames.append({"t": t, "s": [round(256 + dx, 1), round(256 + dy, 1), 0]})
        ks["p"] = {"a": 1, "k": make_smooth_keyframes(frames)}
    else:
        ks["p"] = {"a": 0, "k": [256, 256, 0]}

    s_prop = ks.get("s", default_ks["s"])
    if isinstance(s_prop, dict) and s_prop.get("a") == 1 and isinstance(s_prop.get("k"), list):
        frames = []
        for kf in s_prop["k"]:
            t = int(kf.get("t", 0))
            s = kf.get("s", [100, 100, 100])
            if t == 0 or t >= 118:
                frames.append({"t": 0 if t == 0 else 120, "s": [100, 100, 100]})
            else:
                sx = max(-112.0, min(114.0, float(s[0])))
                sy = max(65.0, min(114.0, float(s[1])))
                frames.append({"t": t, "s": [round(sx, 1), round(sy, 1), 100]})
        ks["s"] = {"a": 1, "k": make_smooth_keyframes(frames)}
    else:
        ks["s"] = {"a": 0, "k": [100, 100, 100]}

    r_prop = ks.get("r", default_ks["r"])
    if isinstance(r_prop, dict) and r_prop.get("a") == 1 and isinstance(r_prop.get("k"), list):
        frames = []
        for kf in r_prop["k"]:
            t = int(kf.get("t", 0))
            val = kf.get("s", [0])
            ang = float(val[0]) if isinstance(val, list) else float(val)
            if 0 < abs(ang) < 8 and t not in (0, 120):
                ang = 12.0 if ang > 0 else -12.0
            frames.append({"t": t, "s": [round(ang, 1)]})
        ks["r"] = {"a": 1, "k": make_smooth_keyframes(frames)}
    else:
        ks["r"] = {"a": 0, "k": 0}

    o_prop = ks.get("o", default_ks["o"])
    if isinstance(o_prop, dict) and o_prop.get("a") == 1 and isinstance(o_prop.get("k"), list):
        frames = []
        for kf in o_prop["k"]:
            t = int(kf.get("t", 0))
            val = kf.get("s", [100])
            op = float(val[0]) if isinstance(val, list) else float(val)
            op = max(0.0, min(100.0, op))
            frames.append({"t": t, "s": [round(op, 1)]})
        ks["o"] = {"a": 1, "k": make_smooth_keyframes(frames)}
    else:
        ks["o"] = {"a": 0, "k": 100}

    return ks


async def generate_lottie_keyframes(user_prompt: str) -> dict:
    sys_msg = (
        "Ты создаешь выразительную 2D-анимацию Lottie JSON (60 FPS, 120 кадров от t=0 до t=120, холст 512x512). "
        "Верни ТОЛЬКО валидный JSON с ключами o, r, p, a, s. "
        "Делай движения заметными, живыми и амплитудными: прыжки по Y на 24-32px, наклоны на 12-18 градусов, "
        "растяжение/сжатие масштаба от 88 до 113% (для эффекта монетки меняй scale X от 100 до 4 и -100). "
        "Обязательно верни объект в исходную позу p=[256,256,0], s=[100,100,100] на кадрах t=0 и t=120."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Сделай яркую, хорошо заметную анимацию: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.5,
                response_format={"type": "json_object"},
            ),
            timeout=20.0,
        )
        raw = resp.choices[0].message.content.strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        parsed = json.loads(m.group(0) if m else raw)
        return boost_and_clamp_ks(parsed)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return fallback_animation(user_prompt)


async def build_tgs_bytes(image_bytes: bytes, prompt: str) -> bytes | None:
    canvas_1024 = await asyncio.to_thread(prepare_clean_image, image_bytes)
    ks_data = await generate_lottie_keyframes(prompt)

    for precision in (4, 3, 2, 1):
        shapes = await asyncio.to_thread(trace_to_lottie_shapes, canvas_1024, precision)
        if not shapes:
            return None

        lottie_obj = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "EmojiTGS",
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
                    "shapes": shapes,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
        tgs_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    status = await message.answer(f"⏳ Делаю гладкий вектор и анимацию: «{prompt}»...")
    try:
        tgs_data = await build_tgs_bytes(image_bytes, prompt)
        if not tgs_data:
            await status.edit_text("❌ Не удалось уложить файл в лимит Telegram (64 КБ). Попробуй картинку попроще.")
            return

        doc = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            doc,
            caption=f"✅ Готово! Анимация: {prompt} (512×512, 60 FPS)",
        )
        await status.delete()
    except Exception as e:
        logging.exception("Build failed")
        await status.edit_text(f"❌ Ошибка при сборке: {type(e).__name__}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    msg_text = "Привет! Присылай картинку файлом (или фото), а команду движения пиши до, после или в подписи. Например: Хихикает, Крутится как монетка, Появляется из прозрачности, Злится и дрожит."
    await message.answer(msg_text)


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
    state["image"] = img_bytes

    prompt = message.caption or state.pop("pending_prompt", None)
    if not prompt:
        await message.answer("Картинку получила! Теперь напиши сообщением, какую анимацию сделать.")
        return

    await process_and_send(message, img_bytes, prompt)


@dp.message(F.text)
async def handle_text(message: types.Message):
    if not is_allowed(message.from_user.id):
        return

    prompt = message.text.strip()
    if not prompt or prompt.startswith("/"):
        return

    uid = message.from_user.id
    state = user_state.setdefault(uid, {})
    img_bytes = state.get("image")

    if not img_bytes:
        state["pending_prompt"] = prompt
        await message.answer(f"Запомнила команду: «{prompt}». Теперь отправь картинку файлом или фото!")
        return

    await process_and_send(message, img_bytes, prompt)


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL, timeout=10) as resp:
                        logging.info(f"Self-ping status: {resp.status}")
            except Exception as e:
                logging.warning(f"Self-ping error: {e}")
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
