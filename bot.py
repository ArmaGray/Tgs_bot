import asyncio
import gzip
import io
import json
import logging
import math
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
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "")
ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def is_allowed(user_id: int | None) -> bool:
    return user_id in ALLOWED_USERS


def remove_solid_bg(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    w, h = rgba.size
    pixels = rgba.load()

    alpha_extrema = rgba.getchannel("A").getextrema()
    if alpha_extrema[0] < 240:
        return rgba

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    visited = set()
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    tolerance = 42

    while stack:
        x, y = stack.pop()
        if (x, y) in visited or not (0 <= x < w and 0 <= y < h):
            continue
        visited.add((x, y))
        r, g, b, a = pixels[x, y]
        dist = math.sqrt((r - bg_r) ** 2 + (g - bg_g) ** 2 + (b - bg_b) ** 2)
        if dist <= tolerance:
            pixels[x, y] = (r, g, b, 0)
            stack.extend([(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)])

    alpha = rgba.getchannel("A").filter(ImageFilter.GaussianBlur(radius=0.8))
    rgba.putalpha(alpha)
    return rgba


def prepare_canvas_1024(image_bytes: bytes) -> Image.Image:
    raw_img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    clean_img = remove_solid_bg(raw_img)

    bbox = clean_img.getbbox()
    if bbox:
        clean_img = clean_img.crop(bbox)

    canvas = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    max_dim = 760
    clean_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    alpha = clean_img.getchannel("A").filter(ImageFilter.GaussianBlur(radius=0.6))
    clean_img.putalpha(alpha)

    offset = ((1024 - clean_img.width) // 2, (1024 - clean_img.height) // 2)
    canvas.paste(clean_img, offset)
    return canvas


def parse_svg_path_to_lottie(d_attr: str, tx: float = 0.0, ty: float = 0.0) -> list[dict]:
    tokens = re.findall(r"[MLCQZmlcqz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    vertices, in_tangents, out_tangents = [], [], []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def pt(x: float, y: float) -> list[float]:
        return [round((x + tx) * 0.5, 2), round((y + ty) * 0.5, 2)]

    def vec(dx: float, dy: float) -> list[float]:
        return [round(dx * 0.5, 2), round(dy * 0.5, 2)]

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

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                flush(True)
                cx, cy = sx, sy
            continue

        try:
            if cmd == "M":
                flush(False)
                cx, cy = float(tokens[i]), float(tokens[i + 1])
                sx, sy = cx, cy
                vertices.append(pt(cx, cy))
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
                i += 2
                cmd = "L"
            elif cmd == "m":
                flush(False)
                cx += float(tokens[i])
                cy += float(tokens[i + 1])
                sx, sy = cx, cy
                vertices.append(pt(cx, cy))
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
                i += 2
                cmd = "l"
            elif cmd == "L":
                cx, cy = float(tokens[i]), float(tokens[i + 1])
                vertices.append(pt(cx, cy))
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
                i += 2
            elif cmd == "l":
                cx += float(tokens[i])
                cy += float(tokens[i + 1])
                vertices.append(pt(cx, cy))
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
                i += 2
            elif cmd == "C":
                x1, y1 = float(tokens[i]), float(tokens[i + 1])
                x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
                x, y = float(tokens[i + 4]), float(tokens[i + 5])
                if vertices:
                    out_tangents[-1] = vec(x1 - cx, y1 - cy)
                vertices.append(pt(x, y))
                in_tangents.append(vec(x2 - x, y2 - y))
                out_tangents.append([0, 0])
                cx, cy = x, y
                i += 6
            elif cmd == "c":
                x1, y1 = cx + float(tokens[i]), cy + float(tokens[i + 1])
                x2, y2 = cx + float(tokens[i + 2]), cy + float(tokens[i + 3])
                x, y = cx + float(tokens[i + 4]), cy + float(tokens[i + 5])
                if vertices:
                    out_tangents[-1] = vec(x1 - cx, y1 - cy)
                vertices.append(pt(x, y))
                in_tangents.append(vec(x2 - x, y2 - y))
                out_tangents.append([0, 0])
                cx, cy = x, y
                i += 6
            elif cmd == "Q":
                qx, qy = float(tokens[i]), float(tokens[i + 1])
                x, y = float(tokens[i + 2]), float(tokens[i + 3])
                c1x, c1y = cx + 2 / 3 * (qx - cx), cy + 2 / 3 * (qy - cy)
                c2x, c2y = x + 2 / 3 * (qx - x), y + 2 / 3 * (qy - y)
                if vertices:
                    out_tangents[-1] = vec(c1x - cx, c1y - cy)
                vertices.append(pt(x, y))
                in_tangents.append(vec(c2x - x, c2y - y))
                out_tangents.append([0, 0])
                cx, cy = x, y
                i += 4
            elif cmd == "q":
                qx, qy = cx + float(tokens[i]), cy + float(tokens[i + 1])
                x, y = cx + float(tokens[i + 2]), cy + float(tokens[i + 3])
                c1x, c1y = cx + 2 / 3 * (qx - cx), cy + 2 / 3 * (qy - cy)
                c2x, c2y = x + 2 / 3 * (qx - x), y + 2 / 3 * (qy - y)
                if vertices:
                    out_tangents[-1] = vec(c1x - cx, c1y - cy)
                vertices.append(pt(x, y))
                in_tangents.append(vec(c2x - x, c2y - y))
                out_tangents.append([0, 0])
                cx, cy = x, y
                i += 4
            else:
                i += 1
        except (IndexError, ValueError):
            break

    flush(False)
    return shapes


def hex_to_rgba(color_str: str) -> list[float]:
    color_str = color_str.strip()
    if color_str.startswith("#"):
        hex_val = color_str.lstrip("#")
        if len(hex_val) == 3:
            hex_val = "".join(c * 2 for c in hex_val)
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 3), round(g, 3), round(b, 3), 1]
    if color_str.startswith("rgb"):
        nums = [int(n) for n in re.findall(r"\d+", color_str)]
        if len(nums) >= 3:
            return [round(nums[0] / 255.0, 3), round(nums[1] / 255.0, 3), round(nums[2] / 255.0, 3), 1]
    return [0.5, 0.5, 0.5, 1]


def vectorize_to_lottie_groups(canvas_1024: Image.Image, precision: int = 3) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "input.png")
        svg_path = os.path.join(tmpdir, "output.svg")
        canvas_1024.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            opts = {
                "colormode": "color",
                "hierarchical": "stacked",
                "mode": "spline",
                "filter_speckle": 6,
                "color_precision": 6,
                "layer_difference": 16,
                "corner_threshold": 75,
                "length_threshold": 4.0,
                "max_iterations": 10,
                "splice_threshold": 55,
                "path_precision": precision,
            }
            for k, v in opts.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
            cfg.convert_file(png_path, svg_path)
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
                corner_threshold=75,
                length_threshold=4.0,
                max_iterations=10,
                splice_threshold=55,
                path_precision=precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    for elem in root.iter():
        if elem.tag.endswith("path"):
            d_attr = elem.attrib.get("d", "")
            fill = elem.attrib.get("fill", "#808080")
            if not d_attr or fill.lower() == "none":
                continue

            tx, ty = 0.0, 0.0
            transform = elem.attrib.get("transform", "")
            m = re.search(r"translate\(\s*([-+\d.]+)[,\s]+([-+\d.]+)\s*\)", transform)
            if m:
                tx, ty = float(m.group(1)), float(m.group(2))

            sh_items = parse_svg_path_to_lottie(d_attr, tx, ty)
            if not sh_items:
                continue

            items = sh_items + [
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": hex_to_rgba(fill)},
                    "o": {"a": 0, "k": 100},
                    "r": 1,
                },
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                },
            ]
            groups.append({"ty": "gr", "it": items, "nm": f"Shape_{len(groups)}"})

    groups.reverse()
    return groups


def make_smooth_kf(keyframes: list[tuple[int, list[float] | float]]) -> dict:
    if len(keyframes) <= 1:
        val = keyframes[0][1] if keyframes else [0]
        return {"a": 0, "k": val if isinstance(val, list) else [val]}

    res = []
    for idx, (t, val) in enumerate(keyframes):
        v_list = val if isinstance(val, list) else [val]
        if idx < len(keyframes) - 1:
            dim = len(v_list)
            res.append({
                "t": t,
                "s": v_list,
                "i": {"x": [0.42] * dim, "y": [1.0] * dim},
                "o": {"x": [0.58] * dim, "y": [0.0] * dim},
            })
        else:
            res.append({"t": t, "s": v_list})
    return {"a": 1, "k": res}


def get_builtin_animation(prompt: str) -> dict:
    p = prompt.lower()

    if any(w in p for w in ("прозрачн", "появл", "исчез", "раствор", "fade")):
        o_kf = make_smooth_kf([(0, 0), (35, 100), (95, 100), (120, 0)])
        s_kf = make_smooth_kf([(0, [75, 75]), (35, [102, 102]), (60, [100, 100]), (95, [100, 100]), (120, [80, 80])])
        r_kf = make_smooth_kf([(0, -6), (40, 4), (80, -3), (120, 0)])
        return {
            "o": o_kf,
            "r": r_kf,
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": s_kf,
        }

    if any(w in p for w in ("монет", "оси", "3d", "разворот", "переворот")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([
                (0, [100, 100]),
                (30, [4, 100]),
                (60, [-100, 100]),
                (90, [-4, 100]),
                (120, [100, 100]),
            ]),
        }

    if any(w in p for w in ("сердц", "пульс", "тук", "биен")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([
                (0, [95, 95]),
                (14, [112, 112]),
                (28, [96, 96]),
                (42, [110, 110]),
                (65, [95, 95]),
                (120, [95, 95]),
            ]),
        }

    if any(w in p for w in ("смех", "смеет", "смеёт", "хихи", "рж", "весел")):
        return {
            "o": {"a": 0, "k": 100},
            "r": make_smooth_kf([(0, 0), (15, -6), (30, 6), (45, -6), (60, 6), (75, -5), (90, 5), (120, 0)]),
            "p": make_smooth_kf([
                (0, [256, 256, 0]),
                (15, [256, 240, 0]),
                (30, [256, 256, 0]),
                (45, [256, 240, 0]),
                (60, [256, 256, 0]),
                (75, [256, 242, 0]),
                (90, [256, 256, 0]),
                (120, [256, 256, 0]),
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([(0, [100, 100]), (30, [104, 96]), (60, [97, 104]), (120, [100, 100])]),
        }

    if any(w in p for w in ("дрож", "вибр", "зл", "беш", "тряс", "испуг", "шок")):
        return {
            "o": {"a": 0, "k": 100},
            "r": make_smooth_kf([(0, 0), (10, -5), (20, 5), (30, -5), (40, 5), (50, -4), (60, 4), (80, -2), (120, 0)]),
            "p": make_smooth_kf([
                (0, [256, 256, 0]),
                (10, [247, 253, 0]),
                (20, [265, 259, 0]),
                (30, [248, 258, 0]),
                (40, [264, 252, 0]),
                (50, [250, 256, 0]),
                (60, [262, 256, 0]),
                (120, [256, 256, 0]),
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([(0, [100, 100]), (30, [108, 108]), (60, [108, 108]), (120, [100, 100])]),
        }

    if any(w in p for w in ("груст", "устал", "вздох", "осед", "печал")):
        return {
            "o": {"a": 0, "k": 100},
            "r": make_smooth_kf([(0, 0), (50, -5), (85, -5), (120, 0)]),
            "p": make_smooth_kf([(0, [256, 256, 0]), (55, [256, 274, 0]), (85, [256, 274, 0]), (120, [256, 256, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([(0, [100, 100]), (55, [107, 90]), (85, [107, 90]), (120, [100, 100])]),
        }

    if any(w in p for w in ("сальто", "кувырок", "крут", "вращ", "оборот", "волч")):
        return {
            "o": {"a": 0, "k": 100},
            "r": make_smooth_kf([(0, 0), (120, 360)]),
            "p": make_smooth_kf([(0, [256, 256, 0]), (60, [256, 232, 0]), (120, [256, 256, 0])]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([(0, [100, 100]), (60, [105, 105]), (120, [100, 100])]),
        }

    if any(w in p for w in ("прыг", "желе", "мяч", "рад", "лику")):
        return {
            "o": {"a": 0, "k": 100},
            "r": make_smooth_kf([(0, 0), (30, -5), (60, 0), (90, 5), (120, 0)]),
            "p": make_smooth_kf([
                (0, [256, 266, 0]),
                (15, [256, 272, 0]),
                (45, [256, 224, 0]),
                (75, [256, 272, 0]),
                (100, [256, 240, 0]),
                (120, [256, 266, 0]),
            ]),
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([
                (0, [104, 94]),
                (15, [110, 88]),
                (45, [93, 108]),
                (75, [110, 88]),
                (100, [96, 104]),
                (120, [104, 94]),
            ]),
        }

    if any(w in p for w in ("миг", "неон", "мерц", "вспыш")):
        return {
            "o": make_smooth_kf([(0, 100), (20, 35), (40, 100), (60, 35), (80, 100), (120, 100)]),
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": make_smooth_kf([(0, [100, 100]), (40, [106, 106]), (80, [100, 100]), (120, [100, 100])]),
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": make_smooth_kf([(0, 0), (30, -8), (90, 8), (120, 0)]),
        "p": make_smooth_kf([(0, [256, 256, 0]), (30, [256, 244, 0]), (60, [256, 256, 0]), (90, [256, 244, 0]), (120, [256, 256, 0])]),
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": make_smooth_kf([(0, [98, 98]), (60, [104, 104]), (120, [98, 98])]),
    }


def clamp_ks(ks: dict) -> dict:
    ks["a"] = {"a": 0, "k": [256, 256, 0]}

    p_prop = ks.get("p", {"a": 0, "k": [256, 256, 0]})
    if isinstance(p_prop, dict):
        if p_prop.get("a") == 0 and isinstance(p_prop.get("k"), list) and len(p_prop["k"]) >= 2:
            x = max(226, min(286, float(p_prop["k"][0])))
            y = max(226, min(286, float(p_prop["k"][1])))
            p_prop["k"] = [x, y, 0]
        elif p_prop.get("a") == 1 and isinstance(p_prop.get("k"), list):
            for kf in p_prop["k"]:
                if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                    kf["s"][0] = max(226, min(286, float(kf["s"][0])))
                    kf["s"][1] = max(226, min(286, float(kf["s"][1])))
    ks["p"] = p_prop

    s_prop = ks.get("s", {"a": 0, "k": [100, 100]})
    if isinstance(s_prop, dict):
        if s_prop.get("a") == 0 and isinstance(s_prop.get("k"), list) and len(s_prop["k"]) >= 2:
            sx = max(-112, min(112, float(s_prop["k"][0])))
            sy = max(-112, min(112, float(s_prop["k"][1])))
            s_prop["k"] = [sx, sy]
        elif s_prop.get("a") == 1 and isinstance(s_prop.get("k"), list):
            for kf in s_prop["k"]:
                if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                    kf["s"][0] = max(-112, min(112, float(kf["s"][0])))
                    kf["s"][1] = max(-112, min(112, float(kf["s"][1])))
    ks["s"] = s_prop
    return ks


async def generate_ks_with_groq(prompt: str) -> dict:
    if not GROQ_API_KEY:
        return get_builtin_animation(prompt)

    sys_msg = (
        "Ты создаешь 2D-анимацию Lottie JSON для Telegram TGS (60 FPS, 120 кадров, от t=0 до t=120). "
        "Верни ТОЛЬКО валидный JSON-объект для свойства 'ks' с ключами 'o' (прозрачность 0..100), "
        "'r' (угол наклона), 'p' (позиция центра [256, 256, 0], сдвиг не больше +-25 px), "
        "'a' (всегда {'a': 0, 'k': [256, 256, 0]}), 's' (масштаб [100, 100], не больше 110). "
        "Кадры t=0 и t=120 должны совпадать для плавного цикла. Добавляй кривые плавности "
        "'i': {'x': [0.42], 'y': [1]}, 'o': {'x': [0.58], 'y': [0]} в ключевые кадры. "
        "Для эффекта монетки меняй масштаб по X от 100 до 4, потом -100, -4, 100. "
        "Для появления из прозрачности меняй 'o' от 0 до 100."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        raw_ks = json.loads(resp.choices[0].message.content)
        if all(k in raw_ks for k in ("o", "r", "p", "a", "s")):
            return clamp_ks(raw_ks)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")

    return get_builtin_animation(prompt)


def build_tgs_from_canvas(canvas_1024: Image.Image, ks_data: dict) -> bytes | None:
    for precision in (3, 2, 1):
        groups = vectorize_to_lottie_groups(canvas_1024, precision=precision)
        if not groups:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji2D",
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
        tgs_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    text = (
        "Привет! Отправь мне картинку, а в подписи напиши желаемую 2D-анимацию (60 FPS, 512x512).\n\n"
        "Примеры запросов:\n"
        "- плавно появляется из прозрачности\n"
        "- крутится как монетка\n"
        "- смеется и подпрыгивает\n"
        "- злится и дрожит\n"
        "- сердцебиение (тук-тук)\n"
        "- грустит и оседает\n"
        "- делает сальто\n"
        "- мигает как неон"
    )
    await message.answer(text)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    prompt = (message.caption or "плавное парение и покачивание").strip()
    status_msg = await message.answer(f"Обрабатываю картинку и делаю анимацию: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Отправь изображение (фото или файлом).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        canvas_1024 = await asyncio.to_thread(prepare_canvas_1024, img_io.getvalue())
        ks_data = await generate_ks_with_groq(prompt)
        tgs_bytes = await asyncio.to_thread(build_tgs_from_canvas, canvas_1024, ks_data)

        if not tgs_bytes:
            await status_msg.edit_text(
                "Картинка слишком сложная для вектора — не удалось уложиться в лимит Telegram (64 КБ). "
                "Попробуй изображение с более крупными деталями."
            )
            return

        result_file = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt} (512x512, 60 FPS)",
        )
        await status_msg.delete()

    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}). Попробуй ещё раз.")


async def health_check(request):
    return web.Response(text="Bot is running 24/7!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL, timeout=10) as resp:
                        logging.info(f"Keep-alive ping: {resp.status}")
            except Exception as e:
                logging.warning(f"Keep-alive ping error: {e}")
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
