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
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

user_state: dict[int, dict] = {}


def is_allowed(user_id: int | None) -> bool:
    return user_id in ALLOWED_USERS


def remove_bg_and_fit(image_bytes: bytes, target_box: int = 470) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    w, h = img.size

    alpha_extrema = img.getchannel("A").getextrema()
    has_transparency = alpha_extrema[0] < 250

    if not has_transparency:
        pixels = img.load()
        corners = [
            pixels[0, 0][:3],
            pixels[w - 1, 0][:3],
            pixels[0, h - 1][:3],
            pixels[w - 1, h - 1][:3],
        ]
        bg_color = max(set(corners), key=corners.count)

        def color_dist(c1, c2):
            return abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])

        visited = bytearray(w * h)
        queue = deque()

        for x in range(w):
            for y in (0, h - 1):
                idx = y * w + x
                if not visited[idx] and color_dist(pixels[x, y][:3], bg_color) < 48:
                    visited[idx] = 1
                    queue.append((x, y))
        for y in range(h):
            for x in (0, w - 1):
                idx = y * w + x
                if not visited[idx] and color_dist(pixels[x, y][:3], bg_color) < 48:
                    visited[idx] = 1
                    queue.append((x, y))

        while queue:
            cx, cy = queue.popleft()
            pixels[cx, cy] = (0, 0, 0, 0)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < w and 0 <= ny < h:
                    nidx = ny * w + nx
                    if not visited[nidx] and color_dist(pixels[nx, ny][:3], bg_color) < 48:
                        visited[nidx] = 1
                        queue.append((nx, ny))

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    scale = min(target_box / max(img.width, 1), target_box / max(img.height, 1))
    new_w = max(1, int(round(img.width * scale)))
    new_h = max(1, int(round(img.height * scale)))
    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    offset = ((512 - new_w) // 2, (512 - new_h) // 2)
    canvas.paste(img, offset, img)
    return canvas


def smooth_upscale_1024(canvas_512: Image.Image) -> Image.Image:
    up = canvas_512.resize((1024, 1024), Image.Resampling.LANCZOS)
    r, g, b, a = up.split()
    a = a.filter(ImageFilter.GaussianBlur(radius=1.2))
    a = a.point(lambda p: 0 if p < 40 else (255 if p > 215 else int((p - 40) * 255 / 175)))
    return Image.merge("RGBA", (r, g, b, a))


def hex_to_rgba_norm(hex_str: str) -> list[float]:
    hex_str = hex_str.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) < 6:
        return [0.0, 0.0, 0.0, 1.0]
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return [round(r, 4), round(g, 4), round(b, 4), 1.0]


def parse_svg_path_to_lottie_shapes(d: str, tx: float = 0.0, ty: float = 0.0, scale: float = 0.5) -> list[dict]:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    last_ctrl_x, last_ctrl_y = None, None
    cmd = ""
    i = 0

    def tr(x: float, y: float) -> list[float]:
        return [round((x + tx) * scale, 2), round((y + ty) * scale, 2)]

    def flush_subpath(closed: bool):
        nonlocal vertices, in_tangents, out_tangents
        if len(vertices) >= 2:
            shapes.append({
                "ty": "sh",
                "d": 1,
                "ks": {
                    "a": 0,
                    "k": {
                        "c": closed,
                        "v": vertices,
                        "i": in_tangents,
                        "o": out_tangents,
                    },
                },
            })
        vertices = []
        in_tangents = []
        out_tangents = []

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in ("Z", "z"):
                flush_subpath(True)
                cx, cy = sx, sy
                last_ctrl_x, last_ctrl_y = None, None
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath(False)
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            cmd = "L" if cmd == "M" else "l"
            last_ctrl_x, last_ctrl_y = None, None

        elif cmd in ("L", "l"):
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            last_ctrl_x, last_ctrl_y = None, None

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            if cmd == "h":
                x += cx
            cx = x
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            last_ctrl_x, last_ctrl_y = None, None

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            if cmd == "v":
                y += cy
            cy = y
            vertices.append(tr(cx, cy))
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            last_ctrl_x, last_ctrl_y = None, None

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
            x, y = float(tokens[i + 4]), float(tokens[i + 5])
            i += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if not vertices:
                vertices.append(tr(cx, cy))
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            out_tangents[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((x2 - x) * scale, 2), round((y2 - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            last_ctrl_x, last_ctrl_y = x2, y2

        elif cmd in ("S", "s"):
            x2, y2 = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            i += 4
            if cmd == "s":
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if last_ctrl_x is not None:
                x1 = 2 * cx - last_ctrl_x
                y1 = 2 * cy - last_ctrl_y
            else:
                x1, y1 = cx, cy
            if not vertices:
                vertices.append(tr(cx, cy))
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            out_tangents[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((x2 - x) * scale, 2), round((y2 - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            last_ctrl_x, last_ctrl_y = x2, y2

        elif cmd in ("Q", "q"):
            qx, qy = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            i += 4
            if cmd == "q":
                qx += cx
                qy += cy
                x += cx
                y += cy
            x1 = cx + (2.0 / 3.0) * (qx - cx)
            y1 = cy + (2.0 / 3.0) * (qy - cy)
            x2 = x + (2.0 / 3.0) * (qx - x)
            y2 = y + (2.0 / 3.0) * (qy - y)
            if not vertices:
                vertices.append(tr(cx, cy))
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            out_tangents[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((x2 - x) * scale, 2), round((y2 - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            last_ctrl_x, last_ctrl_y = qx, qy

        elif cmd in ("T", "t"):
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "t":
                x += cx
                y += cy
            if last_ctrl_x is not None:
                qx = 2 * cx - last_ctrl_x
                qy = 2 * cy - last_ctrl_y
            else:
                qx, qy = cx, cy
            x1 = cx + (2.0 / 3.0) * (qx - cx)
            y1 = cy + (2.0 / 3.0) * (qy - cy)
            x2 = x + (2.0 / 3.0) * (qx - x)
            y2 = y + (2.0 / 3.0) * (qy - y)
            if not vertices:
                vertices.append(tr(cx, cy))
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            out_tangents[-1] = [round((x1 - cx) * scale, 2), round((y1 - cy) * scale, 2)]
            vertices.append(tr(x, y))
            in_tangents.append([round((x2 - x) * scale, 2), round((y2 - y) * scale, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            last_ctrl_x, last_ctrl_y = qx, qy
        else:
            i += 1

    if vertices:
        flush_subpath(False)
    return shapes


def trace_to_lottie_groups(img_1024: Image.Image, path_precision: int = 2, filter_speckle: int = 8) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        img_1024.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            settings = {
                "colormode": "color",
                "hierarchical": "stacked",
                "mode": "spline",
                "filter_speckle": filter_speckle,
                "color_precision": 6,
                "layer_difference": 16,
                "corner_threshold": 75,
                "length_threshold": 4.0,
                "max_iterations": 10,
                "splice_threshold": 55,
                "path_precision": path_precision,
            }
            for k, v in settings.items():
                if hasattr(cfg, k):
                    try:
                        setattr(cfg, k, v)
                    except Exception:
                        pass
            if hasattr(cfg, "convert_file"):
                cfg.convert_file(png_path, svg_path)
            elif hasattr(vtracer, "convert_file"):
                vtracer.convert_file(png_path, svg_path, cfg)
            else:
                vtracer.convert_image_to_svg_py(png_path, svg_path)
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
                corner_threshold=75,
                length_threshold=4.0,
                max_iterations=10,
                splice_threshold=55,
                path_precision=path_precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "path":
            continue
        d = elem.attrib.get("d", "")
        if not d:
            continue

        fill = elem.attrib.get("fill", "#000000")
        style = elem.attrib.get("style", "")
        if "fill:" in style:
            m = re.search(r"fill:\s*([^;]+)", style)
            if m:
                fill = m.group(1).strip()
        if fill.lower() in ("none", "transparent"):
            continue

        tx, ty = 0.0, 0.0
        transform = elem.attrib.get("transform", "")
        tm = re.search(r"translate\(\s*([-+0-9.]+)(?:[\s,]+([-+0-9.]+))?\s*\)", transform)
        if tm:
            tx = float(tm.group(1))
            ty = float(tm.group(2)) if tm.group(2) else 0.0

        shapes = parse_svg_path_to_lottie_shapes(d, tx=tx, ty=ty, scale=0.5)
        if not shapes:
            continue

        items = list(shapes)
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": hex_to_rgba_norm(fill)},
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
        groups.append({
            "ty": "gr",
            "it": items,
            "nm": f"Shape_{len(groups)}",
        })

    groups.reverse()
    return groups


def make_kf(t: int, s: list, ease: bool = True) -> dict:
    kf = {"t": t, "s": s}
    if ease:
        dim = len(s)
        kf["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
        kf["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
    return kf


def build_preset_ks(prompt: str) -> dict:
    p = prompt.lower()
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if any(w in p for w in ("прозрач", "появл", "тает", "исчез", "неон", "мига")):
        base["o"] = {
            "a": 1,
            "k": [
                make_kf(0, [0]),
                make_kf(35, [100]),
                make_kf(85, [100]),
                {"t": 120, "s": [0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [85, 85, 100]),
                make_kf(40, [106, 106, 100]),
                make_kf(85, [100, 100, 100]),
                {"t": 120, "s": [85, 85, 100]},
            ],
        }
        return base

    if any(w in p for w in ("монет", "вокруг своей", "верт", "разворот")):
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(30, [4, 104, 100]),
                make_kf(60, [-100, 100, 100]),
                make_kf(90, [-4, 104, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("хихик", "сме", "ржа", "угар")):
        base["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 256, 0]),
                make_kf(15, [256, 232, 0]),
                make_kf(30, [256, 256, 0]),
                make_kf(45, [256, 234, 0]),
                make_kf(60, [256, 256, 0]),
                make_kf(75, [256, 232, 0]),
                make_kf(90, [256, 256, 0]),
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                make_kf(0, [0]),
                make_kf(15, [-7]),
                make_kf(30, [7]),
                make_kf(45, [-7]),
                make_kf(60, [7]),
                make_kf(75, [-5]),
                {"t": 120, "s": [0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(15, [96, 108, 100]),
                make_kf(30, [107, 94, 100]),
                make_kf(60, [108, 95, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("зл", "дрож", "тряс", "беш", "шок", "испуг")):
        base["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 256, 0]),
                make_kf(12, [242, 252, 0]),
                make_kf(24, [270, 260, 0]),
                make_kf(36, [244, 260, 0]),
                make_kf(48, [268, 250, 0]),
                make_kf(60, [244, 254, 0]),
                make_kf(72, [268, 258, 0]),
                make_kf(84, [246, 252, 0]),
                make_kf(96, [264, 258, 0]),
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(60, [113, 113, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("прыг", "раду", "весел", "мяч", "желе")):
        base["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 268, 0]),
                make_kf(30, [256, 218, 0]),
                make_kf(60, [256, 268, 0]),
                make_kf(90, [256, 222, 0]),
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [108, 92, 100]),
                make_kf(30, [94, 110, 100]),
                make_kf(60, [108, 92, 100]),
                make_kf(90, [95, 108, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("сальто", "кувыр", "волч", "оборот", "круж")):
        base["r"] = {
            "a": 1,
            "k": [
                make_kf(0, [0]),
                make_kf(60, [180]),
                {"t": 120, "s": [360]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(60, [110, 110, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("сердц", "пульс", "тук")):
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(15, [115, 115, 100]),
                make_kf(30, [98, 98, 100]),
                make_kf(45, [112, 112, 100]),
                make_kf(65, [100, 100, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    if any(w in p for w in ("груст", "устал", "вздох", "осед")):
        base["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 256, 0]),
                make_kf(65, [256, 276, 0]),
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100]),
                make_kf(65, [107, 90, 100]),
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base

    base["p"] = {
        "a": 1,
        "k": [
            make_kf(0, [256, 256, 0]),
            make_kf(40, [256, 236, 0]),
            make_kf(80, [256, 270, 0]),
            {"t": 120, "s": [256, 256, 0]},
        ],
    }
    base["r"] = {
        "a": 1,
        "k": [
            make_kf(0, [0]),
            make_kf(40, [-6]),
            make_kf(80, [6]),
            {"t": 120, "s": [0]},
        ],
    }
    base["s"] = {
        "a": 1,
        "k": [
            make_kf(0, [100, 100, 100]),
            make_kf(60, [110, 110, 100]),
            {"t": 120, "s": [100, 100, 100]},
        ],
    }
    return base


def clamp_and_normalize_ks(ks: dict) -> dict:
    fallback = build_preset_ks("")
    if not isinstance(ks, dict):
        return fallback

    ks["a"] = {"a": 0, "k": [256, 256, 0]}

    p = ks.get("p")
    if isinstance(p, dict) and p.get("a") == 1 and isinstance(p.get("k"), list) and len(p["k"]) >= 2:
        for idx, kf in enumerate(p["k"]):
            if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                if idx == 0 or idx == len(p["k"]) - 1:
                    kf["s"] = [256, 256, 0]
                else:
                    x = max(210, min(302, float(kf["s"][0])))
                    y = max(210, min(302, float(kf["s"][1])))
                    kf["s"] = [x, y, 0]
                if idx < len(p["k"]) - 1 and "i" not in kf:
                    kf["i"] = {"x": [0.42, 0.42, 0.42], "y": [1.0, 1.0, 1.0]}
                    kf["o"] = {"x": [0.58, 0.58, 0.58], "y": [0.0, 0.0, 0.0]}
    else:
        ks["p"] = {"a": 0, "k": [256, 256, 0]}

    s = ks.get("s")
    if isinstance(s, dict) and s.get("a") == 1 and isinstance(s.get("k"), list) and len(s["k"]) >= 2:
        for idx, kf in enumerate(s["k"]):
            if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                if idx == 0 or idx == len(s["k"]) - 1:
                    sx = -100.0 if float(kf["s"][0]) < 0 else 100.0
                    sy = -100.0 if float(kf["s"][1]) < 0 else 100.0
                    kf["s"] = [sx, sy, 100]
                else:
                    sx = max(-115.0, min(115.0, float(kf["s"][0])))
                    sy = max(-115.0, min(115.0, float(kf["s"][1])))
                    kf["s"] = [sx, sy, 100]
                if idx < len(s["k"]) - 1 and "i" not in kf:
                    kf["i"] = {"x": [0.42, 0.42, 0.42], "y": [1.0, 1.0, 1.0]}
                    kf["o"] = {"x": [0.58, 0.58, 0.58], "y": [0.0, 0.0, 0.0]}
    else:
        ks["s"] = {"a": 0, "k": [100, 100, 100]}

    r = ks.get("r")
    if isinstance(r, dict) and r.get("a") == 1 and isinstance(r.get("k"), list) and len(r["k"]) >= 2:
        for idx, kf in enumerate(r["k"]):
            if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 1:
                if idx == 0:
                    kf["s"] = [0]
                elif idx == len(r["k"]) - 1:
                    val = float(kf["s"][0])
                    kf["s"] = [360 if abs(val) > 180 else 0]
                if idx < len(r["k"]) - 1 and "i" not in kf:
                    kf["i"] = {"x": [0.42], "y": [1.0]}
                    kf["o"] = {"x": [0.58], "y": [0.0]}
    elif not isinstance(r, dict):
        ks["r"] = {"a": 0, "k": 0}

    o = ks.get("o")
    if isinstance(o, dict) and o.get("a") == 1 and isinstance(o.get("k"), list) and len(o["k"]) >= 2:
        for idx, kf in enumerate(o["k"]):
            if isinstance(kf, dict) and isinstance(kf.get("s"), list) and len(kf["s"]) >= 1:
                val = max(0.0, min(100.0, float(kf["s"][0])))
                kf["s"] = [val]
                if idx < len(o["k"]) - 1 and "i" not in kf:
                    kf["i"] = {"x": [0.42], "y": [1.0]}
                    kf["o"] = {"x": [0.58], "y": [0.0]}
    elif not isinstance(o, dict):
        ks["o"] = {"a": 0, "k": 100}

    return ks


async def generate_ks_with_groq(prompt: str) -> dict:
    if not GROQ_API_KEY:
        return build_preset_ks(prompt)

    system_msg = (
        "Ты создаешь плавную 2D анимацию для Telegram TGS (Lottie 5.5.2, 60 FPS, кадры t от 0 до 120, холст 512x512). "
        "Верни ТОЛЬКО чистый JSON-объект для свойства 'ks' слоя. "
        "Правила: 1) Якорная точка 'a': {'a': 0, 'k': [256, 256, 0]}. "
        "2) Позиция 'p': центр [256, 256, 0]. В кадрах t=0 и t=120 строго [256, 256, 0]. В середине движения отклонение от центра максимум +-40 пикселей. "
        "3) Масштаб 's': в кадрах t=0 и t=120 строго [100, 100, 100]. В пике движения можно до [115, 115, 100] (чтобы немного выступало за край). Для вращения монеткой меняй X: [100,100,100] -> [4,104,100] -> [-100,100,100] -> [-4,104,100] -> [100,100,100]. "
        "4) Поворот 'r': в t=0 равно [0], в t=120 равно [0] или [360]. "
        "5) Прозрачность 'o': от 0 до 100 (для появления из прозрачности начни с [0] и доведи до [100]). "
        "6) На каждом ключевом кадре (кроме последнего t=120) добавляй плавные кривые Безье 'i' и 'o' соответствующей размерности."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": f"Создай 2D анимацию: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=12.0,
        )
        raw = json.loads(resp.choices[0].message.content)
        return clamp_and_normalize_ks(raw)
    except Exception as e:
        logging.warning(f"Groq fallback used due to: {e}")
        return build_preset_ks(prompt)


def build_tgs_bytes(img_1024: Image.Image, ks: dict) -> bytes | None:
    for precision, speckle in ((2, 8), (1, 12), (1, 20), (0, 32)):
        groups = trace_to_lottie_groups(img_1024, path_precision=precision, filter_speckle=speckle)
        if not groups:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "CustomEmoji512",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorLayer",
                    "sr": 1,
                    "ks": ks,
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
        if len(compressed) < 63500:
            return compressed

    return None


async def process_and_send(message: types.Message, img_1024: Image.Image, prompt: str):
    status = await message.answer(f"⏳ Создаю векторный .tgs (60 FPS) с анимацией: «{prompt}»...")
    try:
        ks = await generate_ks_with_groq(prompt)
        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, img_1024, ks)
        if not tgs_bytes:
            await status.edit_text("❌ Картинка слишком сложная для лимита 64 КБ Telegram. Попробуй изображение с меньшим числом мелких деталей.")
            return

        doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(
            doc,
            caption=f"✅ Готово! Анимация: *{prompt}*\nРазмер: 512×512, 60 FPS (подходит для @Stickers).",
            parse_mode="Markdown",
        )
        await status.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status.edit_text(f"❌ Ошибка при сборке: {type(e).__name__}: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    await message.answer(
        "👋 Привет! Отправь картинку (фото или файлом), а команду движения напиши **до**, **после** или **в подписи**.\n\n"
        "Примеры команд:\n"
        "• *Хихикает*\n"
        "• *Крутится как монетка*\n"
        "• *Появляется из прозрачности*\n"
        "• *Прыгает как желе*\n"
        "• *Злится и дрожит*\n"
        "• *Сердцебиение*\n\n"
        "Если захочешь изменить движение для уже отправленной картинки — просто напиши новую команду текстом!",
        parse_mode="Markdown",
    )


@dp.message(F.photo | F.document)
async def handle_media(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    uid = message.from_user.id
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        await message.answer("❌ Пожалуйста, отправь изображение (картинкой или файлом).")
        return

    wait_msg = await message.answer("⏳ Обрабатываю картинку и сглаживаю края...")
    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, buf)

        canvas_512 = await asyncio.to_thread(remove_bg_and_fit, buf.getvalue(), 470)
        img_1024 = await asyncio.to_thread(smooth_upscale_1024, canvas_512)

        state = user_state.setdefault(uid, {})
        state["img_1024"] = img_1024
        await wait_msg.delete()

        prompt = message.caption or state.pop("pending_prompt", None)
        if prompt:
            await process_and_send(message, img_1024, prompt)
        else:
            await message.answer("✨ Картинка готова! Какую анимацию для неё сделать? Напиши следующим сообщением.")
    except Exception as e:
        logging.exception("Image prep error")
        await wait_msg.edit_text(f"❌ Не удалось обработать картинку: {type(e).__name__}: {e}")


@dp.message(F.text)
async def handle_text(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    uid = message.from_user.id
    prompt = message.text.strip()
    if not prompt or prompt.startswith("/"):
        return

    state = user_state.setdefault(uid, {})
    img_1024 = state.get("img_1024")

    if img_1024 is not None:
        await process_and_send(message, img_1024, prompt)
    else:
        state["pending_prompt"] = prompt
        await message.answer(f"📝 Запомнила команду: «{prompt}». Теперь отправь или перешли картинку!")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    if not RENDER_EXTERNAL_URL:
        return
    import aiohttp
    await asyncio.sleep(30)
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(RENDER_EXTERNAL_URL) as resp:
                    logging.info(f"Keep-alive ping: {resp.status}")
            except Exception as e:
                logging.warning(f"Keep-alive failed: {e}")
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
