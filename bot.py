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

user_last_image = {}
user_pending_prompt = {}


def is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


def remove_background_clean(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    has_transparency = any(pixels[x, y][3] < 245 for y in range(0, h, 4) for x in range(0, w, 4))
    if not has_transparency:
        corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
        bg = corners[0]
        tol = 38

        def is_bg(c):
            return abs(c[0] - bg[0]) <= tol and abs(c[1] - bg[1]) <= tol and abs(c[2] - bg[2]) <= tol

        visited = [[False] * h for _ in range(w)]
        q = deque()
        for x in range(w):
            for y in (0, h - 1):
                if is_bg(pixels[x, y]):
                    visited[x][y] = True
                    q.append((x, y))
        for y in range(h):
            for x in (0, w - 1):
                if not visited[x][y] and is_bg(pixels[x, y]):
                    visited[x][y] = True
                    q.append((x, y))

        while q:
            cx, cy = q.popleft()
            pixels[cx, cy] = (0, 0, 0, 0)
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny]:
                    visited[nx][ny] = True
                    if is_bg(pixels[nx, ny]):
                        q.append((nx, ny))

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    # Апскейл и сглаживание краев
    scale_up = 1024 / max(img.width, img.height)
    up_w = max(1, int(img.width * scale_up))
    up_h = max(1, int(img.height * scale_up))
    img = img.resize((up_w, up_h), Image.Resampling.LANCZOS)

    r, g, b, a = img.split()
    a = a.filter(ImageFilter.GaussianBlur(radius=1.2))
    a = a.point(lambda p: 255 if p > 128 else 0)
    img = Image.merge("RGBA", (r, g, b, a))

    # Максимально крупный размер на холсте 512x512 с минимальным безопасным отступом
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((496, 496), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


def hex_to_rgba_norm(hex_str: str):
    hex_str = hex_str.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) < 6:
        return [0.5, 0.5, 0.5, 1.0]
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return [round(r, 4), round(g, 4), round(b, 4), 1.0]


def parse_svg_path_to_lottie(d_attr: str, tx: float = 0.0, ty: float = 0.0, precision: int = 2):
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    cur_v = []
    cur_i = []
    cur_o = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    idx = 0

    def rd(val):
        return round(val, precision)

    def close_subpath(closed: bool):
        nonlocal cur_v, cur_i, cur_o
        if len(cur_v) >= 2:
            shapes.append({
                "c": closed,
                "v": cur_v,
                "i": cur_i,
                "o": cur_o,
            })
        cur_v, cur_i, cur_o = [], [], []

    while idx < len(tokens):
        t = tokens[idx]
        if t.isalpha():
            cmd = t
            idx += 1
            if cmd in ("Z", "z"):
                close_subpath(True)
                cx, cy = sx, sy
            continue

        if cmd in ("M", "m"):
            if cur_v:
                close_subpath(False)
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
            idx += 2
            if cmd == "m":
                cx += x
                cy += y
            else:
                cx, cy = x, y
            sx, sy = cx, cy
            cur_v.append([rd(cx + tx), rd(cy + ty)])
            cur_i.append([0, 0])
            cur_o.append([0, 0])
            cmd = "l" if cmd == "m" else "L"

        elif cmd in ("L", "l"):
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                cx += x
                cy += y
            else:
                cx, cy = x, y
            cur_v.append([rd(cx + tx), rd(cy + ty)])
            cur_i.append([0, 0])
            cur_o.append([0, 0])

        elif cmd in ("H", "h"):
            x = float(tokens[idx])
            idx += 1
            cx = cx + x if cmd == "h" else x
            cur_v.append([rd(cx + tx), rd(cy + ty)])
            cur_i.append([0, 0])
            cur_o.append([0, 0])

        elif cmd in ("V", "v"):
            y = float(tokens[idx])
            idx += 1
            cy = cy + y if cmd == "v" else y
            cur_v.append([rd(cx + tx), rd(cy + ty)])
            cur_i.append([0, 0])
            cur_o.append([0, 0])

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[idx]), float(tokens[idx + 1])
            x2, y2 = float(tokens[idx + 2]), float(tokens[idx + 3])
            x, y = float(tokens[idx + 4]), float(tokens[idx + 5])
            idx += 6
            if cmd == "c":
                x1, y1 = cx + x1, cy + y1
                x2, y2 = cx + x2, cy + y2
                x, y = cx + x, cy + y
            if not cur_v:
                cur_v.append([rd(cx + tx), rd(cy + ty)])
                cur_i.append([0, 0])
                cur_o.append([0, 0])
            cur_o[-1] = [rd(x1 - cx), rd(y1 - cy)]
            cur_v.append([rd(x + tx), rd(y + ty)])
            cur_i.append([rd(x2 - x), rd(y2 - y)])
            cur_o.append([0, 0])
            cx, cy = x, y

        elif cmd in ("Q", "q"):
            x1, y1 = float(tokens[idx]), float(tokens[idx + 1])
            x, y = float(tokens[idx + 2]), float(tokens[idx + 3])
            idx += 4
            if cmd == "q":
                x1, y1 = cx + x1, cy + y1
                x, y = cx + x, cy + y
            c1x = cx + (2.0 / 3.0) * (x1 - cx)
            c1y = cy + (2.0 / 3.0) * (y1 - cy)
            c2x = x + (2.0 / 3.0) * (x1 - x)
            c2y = y + (2.0 / 3.0) * (y1 - y)
            if not cur_v:
                cur_v.append([rd(cx + tx), rd(cy + ty)])
                cur_i.append([0, 0])
                cur_o.append([0, 0])
            cur_o[-1] = [rd(c1x - cx), rd(c1y - cy)]
            cur_v.append([rd(x + tx), rd(y + ty)])
            cur_i.append([rd(c2x - x), rd(c2y - y)])
            cur_o.append([0, 0])
            cx, cy = x, y
        else:
            idx += 1

    if cur_v:
        close_subpath(False)
    return shapes


def trace_image_to_lottie_groups(canvas: Image.Image, precision: int = 2, filter_speckle: int = 8):
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "in.png")
        svg_path = os.path.join(tmpdir, "out.svg")
        canvas.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config()
            for attr, val in (
                ("colormode", "color"),
                ("hierarchical", "stacked"),
                ("mode", "spline"),
                ("filter_speckle", filter_speckle),
                ("color_precision", 6),
                ("layer_difference", 16),
                ("corner_threshold", 75),
                ("length_threshold", 4.0),
                ("max_iterations", 10),
                ("splice_threshold", 55),
                ("path_precision", precision),
            ):
                if hasattr(cfg, attr):
                    try:
                        setattr(cfg, attr, val)
                    except Exception:
                        pass
            cfg.convert_file(png_path, svg_path)
        elif hasattr(vtracer, "convert_file"):
            vtracer.convert_file(png_path, svg_path)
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
                path_precision=precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    for elem in root.iter():
        if elem.tag.endswith("path"):
            d = elem.attrib.get("d", "")
            fill = elem.attrib.get("fill", "#000000")
            if not d or fill == "none":
                continue
            tx, ty = 0.0, 0.0
            transform = elem.attrib.get("transform", "")
            m = re.search(r"translate\(([-0-9.]+)[,\s]+([-0-9.]+)\)", transform)
            if m:
                tx, ty = float(m.group(1)), float(m.group(2))

            shapes = parse_svg_path_to_lottie(d, tx, ty, precision=precision)
            if not shapes:
                continue

            items = []
            for idx_s, sh in enumerate(shapes):
                items.append({
                    "ty": "sh",
                    "ind": idx_s,
                    "ks": {"a": 0, "k": sh},
                    "nm": f"Path_{idx_s}",
                })
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": hex_to_rgba_norm(fill)},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "nm": "Fill",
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
                "nm": "Transform",
            })
            groups.append({
                "ty": "gr",
                "it": items,
                "nm": f"Group_{len(groups)}",
            })

    groups.reverse()
    return groups


def add_easing(prop: dict) -> dict:
    if not isinstance(prop, dict) or prop.get("a") != 1:
        return prop
    kfs = prop.get("k", [])
    if not isinstance(kfs, list) or len(kfs) < 2:
        return prop
    for idx in range(len(kfs) - 1):
        kf = kfs[idx]
        if "s" not in kf:
            continue
        dim = len(kf["s"]) if isinstance(kf["s"], list) else 1
        kf["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
        kf["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
    return prop


def clamp_ks(ks: dict) -> dict:
    """Минимальный выход за края только в пике движения, возврат в 512x512 в начале и конце."""
    default_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }
    if not isinstance(ks, dict):
        return default_ks

    res = {}
    for key in ("o", "r", "p", "a", "s"):
        val = ks.get(key, default_ks[key])
        if not isinstance(val, dict):
            val = default_ks[key]
        res[key] = val

    res["a"] = {"a": 0, "k": [256, 256, 0]}

    # Позиция: минимальное смещение (не более +-10px в пике)
    p = res["p"]
    if p.get("a") == 0 and isinstance(p.get("k"), list):
        x = max(246, min(266, float(p["k"][0])))
        y = max(246, min(266, float(p["k"][1])))
        p["k"] = [round(x, 1), round(y, 1), 0]
    elif p.get("a") == 1 and isinstance(p.get("k"), list):
        for kf in p["k"]:
            if isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                x = max(246, min(266, float(kf["s"][0])))
                y = max(246, min(266, float(kf["s"][1])))
                kf["s"] = [round(x, 1), round(y, 1), 0]
        if p["k"] and "s" in p["k"][0]:
            p["k"][0]["s"] = [256, 256, 0]
            p["k"][-1]["s"] = [256, 256, 0]

    # Масштаб: 100% на старте/финише, до 104% в пике (минимальный выход за края)
    s = res["s"]
    if s.get("a") == 0 and isinstance(s.get("k"), list):
        sx = max(-104, min(104, float(s["k"][0])))
        sy = max(85, min(104, float(s["k"][1])))
        s["k"] = [round(sx, 1), round(sy, 1), 100]
    elif s.get("a") == 1 and isinstance(s.get("k"), list):
        for kf in s["k"]:
            if isinstance(kf.get("s"), list) and len(kf["s"]) >= 2:
                sx = max(-104, min(104, float(kf["s"][0])))
                sy = max(85, min(104, float(kf["s"][1])))
                kf["s"] = [round(sx, 1), round(sy, 1), 100]
        if s["k"] and "s" in s["k"][0]:
            s["k"][0]["s"] = [100, 100, 100]
            s["k"][-1]["s"] = [100, 100, 100]

    # Прозрачность
    o = res["o"]
    if o.get("a") == 0:
        o["k"] = max(0, min(100, float(o.get("k", 100))))
    elif o.get("a") == 1 and isinstance(o.get("k"), list):
        for kf in o["k"]:
            if isinstance(kf.get("s"), list) and kf["s"]:
                kf["s"] = [max(0, min(100, float(kf["s"][0])))]

    # Поворот
    r = res["r"]
    if r.get("a") == 1 and isinstance(r.get("k"), list):
        for kf in r["k"]:
            if isinstance(kf.get("s"), list) and kf["s"]:
                kf["s"] = [float(kf["s"][0])]

    for key in ("o", "r", "p", "s"):
        res[key] = add_easing(res[key])

    return res


def fallback_animation(prompt: str) -> dict:
    p = prompt.lower()

    if any(w in p for w in ("монет", "крут", "вокруг", "разворот", "верт")):
        return clamp_ks({
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100]},
                    {"t": 30, "s": [5, 102, 100]},
                    {"t": 60, "s": [-100, 100, 100]},
                    {"t": 90, "s": [-5, 102, 100]},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        })

    if any(w in p for w in ("хихик", "смех", "смеет", "смеёт", "ржет", "ржёт", "весел")):
        return clamp_ks({
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 15, "s": [-5]},
                    {"t": 30, "s": [5]},
                    {"t": 45, "s": [-6]},
                    {"t": 60, "s": [6]},
                    {"t": 75, "s": [-4]},
                    {"t": 90, "s": [4]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 15, "s": [256, 248, 0]},
                    {"t": 30, "s": [256, 256, 0]},
                    {"t": 45, "s": [256, 247, 0]},
                    {"t": 60, "s": [256, 256, 0]},
                    {"t": 75, "s": [256, 249, 0]},
                    {"t": 90, "s": [256, 256, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100]},
                    {"t": 30, "s": [103, 97, 100]},
                    {"t": 60, "s": [98, 103, 100]},
                    {"t": 90, "s": [103, 98, 100]},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        })

    if any(w in p for w in ("прозрач", "появл", "исчез", "тает", "мига", "неон")):
        return clamp_ks({
            "o": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 40, "s": [100]},
                    {"t": 85, "s": [100]},
                    {"t": 120, "s": [0]},
                ],
            },
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [92, 92, 100]},
                    {"t": 40, "s": [103, 103, 100]},
                    {"t": 85, "s": [100, 100, 100]},
                    {"t": 120, "s": [92, 92, 100]},
                ],
            },
        })

    if any(w in p for w in ("злост", "злит", "дрож", "тряс", "бешен", "испуг", "шок")):
        return clamp_ks({
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 10, "s": [-4]},
                    {"t": 20, "s": [4]},
                    {"t": 30, "s": [-4]},
                    {"t": 40, "s": [4]},
                    {"t": 50, "s": [-3]},
                    {"t": 60, "s": [3]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 10, "s": [250, 256, 0]},
                    {"t": 20, "s": [262, 256, 0]},
                    {"t": 30, "s": [250, 256, 0]},
                    {"t": 40, "s": [262, 256, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100]},
                    {"t": 30, "s": [104, 104, 100]},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        })

    if any(w in p for w in ("сердц", "пульс", "тук")):
        return clamp_ks({
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100]},
                    {"t": 15, "s": [104, 104, 100]},
                    {"t": 30, "s": [97, 97, 100]},
                    {"t": 45, "s": [104, 104, 100]},
                    {"t": 65, "s": [100, 100, 100]},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        })

    if any(w in p for w in ("прыг", "радост", "лику", "мяч")):
        return clamp_ks({
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 30, "s": [256, 246, 0]},
                    {"t": 60, "s": [256, 260, 0]},
                    {"t": 90, "s": [256, 247, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100]},
                    {"t": 30, "s": [97, 103, 100]},
                    {"t": 60, "s": [104, 95, 100]},
                    {"t": 90, "s": [98, 103, 100]},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        })

    # По умолчанию: плавное парение и покачивание
    return clamp_ks({
        "o": {"a": 0, "k": 100},
        "r": {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-5]},
                {"t": 90, "s": [5]},
                {"t": 120, "s": [0]},
            ],
        },
        "p": {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 60, "s": [256, 248, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        },
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 60, "s": [103, 103, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ],
        },
    })


async def generate_lottie_ks(prompt: str) -> dict:
    sys_msg = (
        "Ты эксперт по 2D-анимации Lottie JSON для Telegram TGS (60 FPS, кадры t от 0 до 120, холст 512x512). "
        "Верни ТОЛЬКО валидный JSON для объекта 'ks' слоя. Правила: "
        "1) Цикл: t=0 и t=120 совпадают. "
        "2) Базовая позиция p=[256,256,0], якорь a=[256,256,0], базовый масштаб s=[100,100,100]. "
        "3) Объект уже очень крупный (496x496 из 512x512). В пике движения допускается минимальный выход за края: "
        "позиция p в пределах [246..266, 246..266, 0], масштаб s в пределах [90..104, 90..104, 100]. "
        "На t=0 и t=120 строго p=[256,256,0] и s=[100,100,100]. "
        "4) Для вращения как монетка меняй s[0] от 100 через 5 до -100 и обратно. "
        "5) Для прозрачности используй 'o' от 0 до 100. "
        "Ключи строго: 'o', 'r', 'p', 'a', 's'."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.45,
                response_format={"type": "json_object"},
            ),
            timeout=25.0,
        )
        raw = resp.choices[0].message.content
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        parsed = json.loads(match.group(0) if match else raw)
        return clamp_ks(parsed)
    except Exception as e:
        logging.warning(f"Groq fallback triggered for '{prompt}': {e}")
        return fallback_animation(prompt)


def assemble_tgs(canvas: Image.Image, ks: dict) -> bytes | None:
    for precision, speckle in ((2, 8), (2, 16), (1, 24), (1, 40)):
        groups = trace_image_to_lottie_groups(canvas, precision=precision, filter_speckle=speckle)
        if not groups:
            continue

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
                    "nm": "VectorShape",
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


async def process_and_send(message: types.Message, image_bytes: bytes, prompt: str):
    status = await message.answer(f"⏳ Создаю векторный .tgs (60 FPS)...\n🎬 Анимация: «{prompt}»")
    try:
        img = Image.open(io.BytesIO(image_bytes))
        canvas = await asyncio.to_thread(remove_background_clean, img)
        ks = await generate_lottie_ks(prompt)
        tgs_bytes = await asyncio.to_thread(assemble_tgs, canvas, ks)

        if not tgs_bytes:
            await status.edit_text("❌ Картинка слишком сложная для лимита 64 КБ Telegram. Попробуй изображение с меньшим числом мелких деталей.")
            return

        doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(
            doc,
            caption=f"✅ Готово! 512×512, 60 FPS\n🎬 Анимация: {prompt}",
        )
        await status.delete()
    except Exception as e:
        logging.exception("Error generating TGS")
        await status.edit_text(f"❌ Ошибка при сборке: {type(e).__name__}: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    await message.answer(
        "👋 Привет! Я создаю анимированные векторные .tgs эмодзи (512×512, 60 FPS).\n\n"
        "Как пользоваться:\n"
        "1️⃣ Отправь или перешли картинку (лучше файлом) и напиши команду движения до, после или в подписи.\n"
        "2️⃣ Чтобы поменять анимацию на той же картинке — просто отправь новый текст!\n\n"
        "Примеры: «хихикает», «крутится как монетка», «появляется из прозрачности», «сердцебиение», «злится и дрожит»."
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
    user_last_image[uid] = img_bytes

    prompt = (message.caption or "").strip() or user_pending_prompt.pop(uid, "")
    if not prompt:
        await message.answer("🎨 Картинку получил! Напиши следующим сообщением, какую анимацию сделать:")
        return

    await process_and_send(message, img_bytes, prompt)


@dp.message(F.text)
async def handle_text(message: types.Message):
    if not is_allowed(message.from_user.id):
        return

    text = message.text.strip()
    if not text or text.startswith("/"):
        return

    uid = message.from_user.id
    if uid in user_last_image:
        await process_and_send(message, user_last_image[uid], text)
    else:
        user_pending_prompt[uid] = text
        await message.answer(f"📝 Запомнил анимацию: «{text}». Теперь отправь или перешли картинку!")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    import aiohttp
    while True:
        await asyncio.sleep(600)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    logging.info(f"Keep-alive ping: {resp.status}")
        except Exception as e:
            logging.warning(f"Keep-alive error: {e}")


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
