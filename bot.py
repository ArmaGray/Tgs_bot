import os
import io
import re
import json
import gzip
import math
import time
import asyncio
import threading
import xml.etree.ElementTree as ET
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import List, Tuple, Dict, Any

import numpy as np
from PIL import Image
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ================= КОНФИГУРАЦИЯ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "10000"))

CANVAS_SIZE = 512
CENTER = 256.0
FPS = 60
TOTAL_FRAMES = 120  # 2 секунды при 60 FPS
ITEMS_PER_PAGE = 6

# ================= HTTP SERVER ДЛЯ RENDER =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def run_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    server.serve_forever()


# ================= 30 ПРЕСЕТОВ АНИМАЦИИ =================
PRESETS: Dict[str, Dict[str, Any]] = {
    "bounce": {"name": "🦘 Прыжок", "keywords": ["прыжок", "прыг", "bounce", "jump"], "margin": 0.14},
    "pulse": {"name": "💓 Пульс", "keywords": ["пульс", "сердце", "сердцебиение", "pulse", "heart"], "margin": 0.12},
    "wobble": {"name": "🍮 Желе", "keywords": ["желе", "wobble", "jelly", "холодец"], "margin": 0.12},
    "swing": {"name": "🕰 Маятник", "keywords": ["маятник", "качание", "swing", "pendulum"], "margin": 0.14},
    "spin": {"name": "🔄 Вращение", "keywords": ["вращение", "крутить", "оборот", "spin", "rotate"], "margin": 0.22},
    "shake": {"name": "📳 Дрожь", "keywords": ["дрожь", "тряска", "вибрация", "shake", "vibrate"], "margin": 0.08},
    "float": {"name": "🎈 Левитация", "keywords": ["левитация", "парение", "вверх", "float", "levitate"], "margin": 0.10},
    "wave": {"name": "🌊 Волна", "keywords": ["волна", "плавно", "wave", "flow"], "margin": 0.12},
    "pop": {"name": "💥 Поп-ап", "keywords": ["поп", "появление", "всплытие", "pop", "appear"], "margin": 0.12},
    "rubber": {"name": "🪀 Резина", "keywords": ["резина", "растяжение", "rubber", "stretch"], "margin": 0.14},
    "tada": {"name": "🎉 Та-да!", "keywords": ["тада", "праздник", "салют", "tada"], "margin": 0.14},
    "jello": {"name": "🧊 Тряска-желе", "keywords": ["тряска-желе", "jello", "дрожание"], "margin": 0.12},
    "blink": {"name": "✨ Мерцание", "keywords": ["мерцание", "мигание", "блеск", "blink", "flash"], "margin": 0.05},
    "sway": {"name": "🌿 Покачивание", "keywords": ["покачивание", "ветерок", "sway", "breeze"], "margin": 0.12},
    "orbit": {"name": "🪐 Орбита", "keywords": ["орбита", "круг", "orbit", "circle"], "margin": 0.14},
    "flip_x": {"name": "🪞 Отражение X", "keywords": ["отражение", "переворот", "flip", "mirror"], "margin": 0.06},
    "zoom_in": {"name": "🔍 Приближение", "keywords": ["приближение", "зум", "zoom", "увеличение"], "margin": 0.14},
    "breath": {"name": "🌬 Дыхание", "keywords": ["дыхание", "вдох", "breath", "calm"], "margin": 0.10},
    "glitch": {"name": "⚡ Глитч", "keywords": ["глитч", "сбой", "помехи", "glitch", "error"], "margin": 0.10},
    "slide_lr": {"name": "↔️ Влево-вправо", "keywords": ["влево", "вправо", "слайд", "slide", "horizontal"], "margin": 0.14},
    "slide_ud": {"name": "↕️ Вверх-вниз", "keywords": ["вниз", "верх-низ", "vertical", "лифт"], "margin": 0.14},
    "nod": {"name": "🙇 Кивок", "keywords": ["кивок", "да", "согласие", "nod", "yes"], "margin": 0.12},
    "headshake": {"name": "🙅 Нет-нет", "keywords": ["нет", "отказ", "headshake", "no"], "margin": 0.12},
    "spiral": {"name": "🌀 Спираль", "keywords": ["спираль", "вихрь", "spiral", "vortex"], "margin": 0.22},
    "pendulum_top": {"name": "🎐 Подвес", "keywords": ["подвес", "колокольчик", "bell", "hang"], "margin": 0.15},
    "squish": {"name": "🥞 Сплющивание", "keywords": ["сплющивание", "блин", "squish", "squash"], "margin": 0.14},
    "twist": {"name": "🥨 Твист", "keywords": ["твист", "скручивание", "twist"], "margin": 0.18},
    "radar": {"name": "📡 Радар", "keywords": ["радар", "сканер", "radar", "scan"], "margin": 0.22},
    "boing": {"name": "🏀 Отскок", "keywords": ["отскок", "мяч", "boing", "ball"], "margin": 0.15},
    "party": {"name": "🪩 Вечеринка", "keywords": ["вечеринка", "диско", "рейв", "party", "disco"], "margin": 0.16},
}

PRESET_KEYS = list(PRESETS.keys())


def detect_preset_from_text(text: str) -> str | None:
    if not text:
        return None
    low = text.lower().strip()
    for key, info in PRESETS.items():
        if key in low:
            return key
        for kw in info["keywords"]:
            if kw in low:
                return key
    return None


# ================= ПАРСИНГ SVG =================
def parse_svg_color(color_str: str, opacity: float = 1.0) -> List[float] | None:
    if not color_str or color_str.strip().lower() in ("none", "transparent"):
        return None
    c = color_str.strip()
    if c.startswith("#"):
        h = c[1:]
        if len(h) == 3:
            r, g, b = [int(ch * 2, 16) / 255.0 for ch in h]
            return [r, g, b, opacity]
        if len(h) == 6:
            r = int(h[0:2], 16) / 255.0
            g = int(h[2:4], 16) / 255.0
            b = int(h[4:6], 16) / 255.0
            return [r, g, b, opacity]
        if len(h) == 8:
            r = int(h[0:2], 16) / 255.0
            g = int(h[2:4], 16) / 255.0
            b = int(h[4:6], 16) / 255.0
            a = (int(h[6:8], 16) / 255.0) * opacity
            return [r, g, b, a]
    m = re.match(r"rgba?\(([^)]+)\)", c, re.I)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]
        if len(parts) >= 3:
            r = float(parts[0]) / 255.0
            g = float(parts[1]) / 255.0
            b = float(parts[2]) / 255.0
            a = float(parts[3]) * opacity if len(parts) >= 4 else opacity
            return [r, g, b, a]
    named = {
        "black": [0, 0, 0, opacity],
        "white": [1, 1, 1, opacity],
        "red": [1, 0, 0, opacity],
        "green": [0, 0.5, 0, opacity],
        "blue": [0, 0, 1, opacity],
        "yellow": [1, 1, 0, opacity],
        "cyan": [0, 1, 1, opacity],
        "magenta": [1, 0, 1, opacity],
        "gray": [0.5, 0.5, 0.5, opacity],
        "grey": [0.5, 0.5, 0.5, opacity],
    }
    return named.get(c.lower())


def parse_style(elem: ET.Element) -> Dict[str, str]:
    styles = {}
    style_attr = elem.attrib.get("style", "")
    for item in style_attr.split(";"):
        if ":" in item:
            k, v = item.split(":", 1)
            styles[k.strip()] = v.strip()
    for k in ("fill", "stroke", "stroke-width", "opacity", "fill-opacity", "stroke-opacity"):
        if k in elem.attrib:
            styles[k] = elem.attrib[k]
    return styles


def parse_svg_path_d(d: str) -> List[Tuple[List[List[float]], bool]]:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    subpaths = []
    curr_pts: List[List[float]] = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def next_float() -> float:
        nonlocal i
        val = float(tokens[i])
        i += 1
        return val

    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z]$", t):
            cmd = t
            i += 1
        if cmd in ("M", "m"):
            if curr_pts:
                subpaths.append((curr_pts, False))
                curr_pts = []
            x, y = next_float(), next_float()
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            curr_pts.append([cx, cy])
            cmd = "L" if cmd == "M" else "l"
        elif cmd in ("L", "l"):
            x, y = next_float(), next_float()
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            curr_pts.append([cx, cy])
        elif cmd in ("H", "h"):
            x = next_float()
            if cmd == "h":
                x += cx
            cx = x
            curr_pts.append([cx, cy])
        elif cmd in ("V", "v"):
            y = next_float()
            if cmd == "v":
                y += cy
            cy = y
            curr_pts.append([cx, cy])
        elif cmd in ("C", "c"):
            x1, y1, x2, y2, x, y = [next_float() for _ in range(6)]
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            steps = 8
            for s in range(1, steps + 1):
                u = s / steps
                iu = 1.0 - u
                px = (iu**3) * cx + 3 * (iu**2) * u * x1 + 3 * iu * (u**2) * x2 + (u**3) * x
                py = (iu**3) * cy + 3 * (iu**2) * u * y1 + 3 * iu * (u**2) * y2 + (u**3) * y
                curr_pts.append([px, py])
            cx, cy = x, y
        elif cmd in ("S", "s"):
            x2, y2, x, y = [next_float() for _ in range(4)]
            if cmd == "s":
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            steps = 6
            for s in range(1, steps + 1):
                u = s / steps
                iu = 1.0 - u
                px = (iu**2) * cx + 2 * iu * u * x2 + (u**2) * x
                py = (iu**2) * cy + 2 * iu * u * y2 + (u**2) * y
                curr_pts.append([px, py])
            cx, cy = x, y
        elif cmd in ("Q", "q"):
            x1, y1, x, y = [next_float() for _ in range(4)]
            if cmd == "q":
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            steps = 6
            for s in range(1, steps + 1):
                u = s / steps
                iu = 1.0 - u
                px = (iu**2) * cx + 2 * iu * u * x1 + (u**2) * x
                py = (iu**2) * cy + 2 * iu * u * y1 + (u**2) * y
                curr_pts.append([px, py])
            cx, cy = x, y
        elif cmd in ("T", "t"):
            x, y = next_float(), next_float()
            if cmd == "t":
                x += cx
                y += cy
            cx, cy = x, y
            curr_pts.append([cx, cy])
        elif cmd in ("A", "a"):
            _, _, _, _, _, x, y = [next_float() for _ in range(7)]
            if cmd == "a":
                x += cx
                y += cy
            cx, cy = x, y
            curr_pts.append([cx, cy])
        elif cmd in ("Z", "z"):
            if curr_pts:
                subpaths.append((curr_pts, True))
                curr_pts = []
            cx, cy = sx, sy
        else:
            i += 1
    if curr_pts:
        subpaths.append((curr_pts, False))
    return subpaths


def extract_svg_shapes(svg_bytes: bytes, margin_ratio: float) -> List[Dict[str, Any]]:
    root = ET.fromstring(svg_bytes)
    vb = root.attrib.get("viewBox")
    if vb:
        nums = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
        vx, vy, vw, vh = nums[0], nums[1], nums[2], nums[3]
    else:
        vx, vy = 0.0, 0.0
        vw = float(re.sub(r"[^\d.]", "", root.attrib.get("width", "512")) or 512)
        vh = float(re.sub(r"[^\d.]", "", root.attrib.get("height", "512")) or 512)

    target_size = CANVAS_SIZE * (1.0 - 2.0 * margin_ratio)
    scale = target_size / max(vw, vh, 1e-5)
    off_x = (CANVAS_SIZE - vw * scale) / 2.0 - vx * scale
    off_y = (CANVAS_SIZE - vh * scale) / 2.0 - vy * scale

    def tx(x: float, y: float) -> List[float]:
        return [round(x * scale + off_x, 2), round(y * scale + off_y, 2)]

    shapes_out = []

    def walk(elem: ET.Element, inherited_styles: Dict[str, str]):
        tag = elem.tag.split("}")[-1].lower()
        styles = dict(inherited_styles)
        styles.update(parse_style(elem))

        opacity = float(styles.get("opacity", "1.0"))
        fill_op = float(styles.get("fill-opacity", "1.0")) * opacity
        stroke_op = float(styles.get("stroke-opacity", "1.0")) * opacity

        fill_raw = styles.get("fill", "#000000" if tag in ("path", "rect", "circle", "ellipse", "polygon") else "none")
        stroke_raw = styles.get("stroke", "none")
        stroke_w = float(re.sub(r"[^\d.]", "", styles.get("stroke-width", "1")) or 1) * scale

        fill_rgba = parse_svg_color(fill_raw, fill_op)
        stroke_rgba = parse_svg_color(stroke_raw, stroke_op)

        paths_data: List[Tuple[List[List[float]], bool]] = []

        if tag == "path":
            d = elem.attrib.get("d", "")
            if d:
                for pts, closed in parse_svg_path_d(d):
                    paths_data.append(([tx(p[0], p[1]) for p in pts], closed))
        elif tag == "rect":
            x = float(elem.attrib.get("x", 0))
            y = float(elem.attrib.get("y", 0))
            w = float(elem.attrib.get("width", 0))
            h = float(elem.attrib.get("height", 0))
            pts = [tx(x, y), tx(x + w, y), tx(x + w, y + h), tx(x, y + h)]
            paths_data.append((pts, True))
        elif tag == "circle":
            cx = float(elem.attrib.get("cx", 0))
            cy = float(elem.attrib.get("cy", 0))
            r = float(elem.attrib.get("r", 0))
            pts = [tx(cx + r * math.cos(2 * math.pi * k / 24), cy + r * math.sin(2 * math.pi * k / 24)) for k in range(24)]
            paths_data.append((pts, True))
        elif tag == "ellipse":
            cx = float(elem.attrib.get("cx", 0))
            cy = float(elem.attrib.get("cy", 0))
            rx = float(elem.attrib.get("rx", 0))
            ry = float(elem.attrib.get("ry", 0))
            pts = [tx(cx + rx * math.cos(2 * math.pi * k / 24), cy + ry * math.sin(2 * math.pi * k / 24)) for k in range(24)]
            paths_data.append((pts, True))
        elif tag in ("polygon", "polyline"):
            raw_pts = [float(v) for v in re.split(r"[\s,]+", elem.attrib.get("points", "").strip()) if v]
            pts = [tx(raw_pts[k], raw_pts[k + 1]) for k in range(0, len(raw_pts) - 1, 2)]
            if pts:
                paths_data.append((pts, tag == "polygon"))
        elif tag == "line":
            x1 = float(elem.attrib.get("x1", 0))
            y1 = float(elem.attrib.get("y1", 0))
            x2 = float(elem.attrib.get("x2", 0))
            y2 = float(elem.attrib.get("y2", 0))
            paths_data.append(([tx(x1, y1), tx(x2, y2)], False))

        if paths_data and (fill_rgba or stroke_rgba):
            items = []
            for pts, closed in paths_data:
                if len(pts) < 2:
                    continue
                items.append({
                    "ty": "sh",
                    "ks": {
                        "a": 0,
                        "k": {
                            "i": [[0, 0]] * len(pts),
                            "o": [[0, 0]] * len(pts),
                            "v": pts,
                            "c": closed,
                        },
                    },
                })
            if stroke_rgba:
                items.append({
                    "ty": "st",
                    "c": {"a": 0, "k": stroke_rgba[:3]},
                    "o": {"a": 0, "k": round(stroke_rgba[3] * 100, 1)},
                    "w": {"a": 0, "k": max(1.0, round(stroke_w, 2))},
                    "lc": 2,
                    "lj": 2,
                })
            if fill_rgba:
                items.append({
                    "ty": "fl",
                    "c": {"a": 0, "k": fill_rgba[:3]},
                    "o": {"a": 0, "k": round(fill_rgba[3] * 100, 1)},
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
            shapes_out.append({"ty": "gr", "it": items})

        for child in elem:
            walk(child, styles)

    walk(root, {})
    return shapes_out


# ================= ВЕКТОРИЗАЦИЯ РАСТРА (PNG/WEBP/JPG) =================
def chaikin_smooth(pts: List[List[float]], iterations: int = 2) -> List[List[float]]:
    if len(pts) < 3:
        return pts
    res = pts
    for _ in range(iterations):
        nxt = []
        n = len(res)
        for i in range(n):
            p0 = res[i]
            p1 = res[(i + 1) % n]
            nxt.append([0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]])
            nxt.append([0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]])
        res = nxt
    return [[round(p[0], 2), round(p[1], 2)] for p in res]


def rdp_simplify(pts: List[List[float]], eps: float) -> List[List[float]]:
    if len(pts) < 3:
        return pts
    start, end = np.array(pts[0]), np.array(pts[-1])
    line_vec = end - start
    line_len = np.linalg.norm(line_vec)
    max_dist = -1.0
    idx = 0
    for i in range(1, len(pts) - 1):
        p = np.array(pts[i])
        if line_len < 1e-6:
            dist = np.linalg.norm(p - start)
        else:
            dist = abs(np.cross(line_vec, start - p)) / line_len
        if dist > max_dist:
            max_dist = dist
            idx = i
    if max_dist > eps:
        left = rdp_simplify(pts[: idx + 1], eps)
        right = rdp_simplify(pts[idx:], eps)
        return left[:-1] + right
    return [pts[0], pts[-1]]


def trace_binary_mask(mask: np.ndarray) -> List[List[List[float]]]:
    h, w = mask.shape
    padded = np.pad(mask.astype(np.uint8), 1, mode="constant", constant_values=0)
    visited = np.zeros_like(padded, dtype=bool)
    contours = []

    dirs = [(-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1)]

    for r in range(1, h + 1):
        for c in range(1, w + 1):
            if padded[r, c] == 1 and padded[r, c - 1] == 0 and not visited[r, c]:
                contour = []
                cr, cc = r, c
                back_dir = 6  # запад
                for _ in range(4000):
                    visited[cr, cc] = True
                    contour.append([float(cc - 1), float(cr - 1)])
                    found = False
                    start_d = (back_dir + 1) % 8
                    for step in range(8):
                        d = (start_d + step) % 8
                        nr, nc = cr + dirs[d][0], cc + dirs[d][1]
                        if padded[nr, nc] == 1:
                            back_dir = (d + 4) % 8
                            cr, cc = nr, nc
                            found = True
                            break
                    if not found or (cr == r and cc == c):
                        break
                if len(contour) >= 6:
                    contours.append(contour)
    return contours


def vectorize_raster_to_shapes(img_bytes: bytes, margin_ratio: float) -> List[Dict[str, Any]]:
    img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")

    # Обрезаем прозрачные края, чтобы стикер занял максимум доступного пространства
    alpha = np.array(img.split()[-1])
    ys, xs = np.where(alpha > 20)
    if len(xs) > 0 and len(ys) > 0:
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        img = img.crop((x0, y0, x1, y1))

    # Рабочее разрешение трассировки (оптимальный баланс детализации и размера TGS <= 64 КБ)
    work_dim = 144
    w, h = img.size
    ratio = work_dim / max(w, h)
    nw, nh = max(16, int(round(w * ratio))), max(16, int(round(h * ratio)))
    small = img.resize((nw, nh), Image.Resampling.LANCZOS)

    arr = np.array(small)
    opaque = arr[:, :, 3] > 80
    if not np.any(opaque):
        return []

    # Квантование цветов до 14 основных оттенков для чистой многослойной векторной графики
    rgb_img = Image.fromarray(arr[:, :, :3]).quantize(colors=14, method=Image.Quantize.MEDIANCUT).convert("RGB")
    q_arr = np.array(rgb_img)

    # Масштабирование на холст 512x512 с учетом отступа под амплитуду анимации
    target_size = CANVAS_SIZE * (1.0 - 2.0 * margin_ratio)
    scale = target_size / max(nw, nh)
    off_x = (CANVAS_SIZE - nw * scale) / 2.0
    off_y = (CANVAS_SIZE - nh * scale) / 2.0

    unique_colors, inverse = np.unique(q_arr[opaque].reshape(-1, 3), axis=0, return_inverse=True)
    counts = np.bincount(inverse)
    order = np.argsort(-counts)

    shapes_out = []
    for idx in order:
        if counts[idx] < 6:
            continue
        color = unique_colors[idx]
        mask = (
            opaque
            & (q_arr[:, :, 0] == color[0])
            & (q_arr[:, :, 1] == color[1])
            & (q_arr[:, :, 2] == color[2])
        )
        contours = trace_binary_mask(mask)
        if not contours:
            continue

        items = []
        for cnt in contours:
            scaled_cnt = [[p[0] * scale + off_x, p[1] * scale + off_y] for p in cnt]
            simp = rdp_simplify(scaled_cnt, eps=1.4)
            if len(simp) < 3:
                continue
            smooth = chaikin_smooth(simp, iterations=2)
            items.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "i": [[0, 0]] * len(smooth),
                        "o": [[0, 0]] * len(smooth),
                        "v": smooth,
                        "c": True,
                    },
                },
            })
        if not items:
            continue

        r_f, g_f, b_f = round(color[0] / 255.0, 3), round(color[1] / 255.0, 3), round(color[2] / 255.0, 3)
        items.append({
            "ty": "st",
            "c": {"a": 0, "k": [r_f, g_f, b_f]},
            "o": {"a": 0, "k": 100},
            "w": {"a": 0, "k": 1.5},
            "lc": 2,
            "lj": 2,
        })
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [r_f, g_f, b_f]},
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
        shapes_out.append({"ty": "gr", "it": items})

    return shapes_out


# ================= ГЕНЕРАЦИЯ КЛЮЧЕВЫХ КАДРОВ LOTTIE =================
def build_keyframes(preset: str) -> Dict[str, Any]:
    pos_kf = []
    scale_kf = []
    rot_kf = []
    op_kf = []

    step = 4  # каждые 4 кадра (15 точек в секунду, плавная интерполяция Lottie)
    frames = list(range(0, TOTAL_FRAMES + 1, step))

    for f in frames:
        t = f / TOTAL_FRAMES  # 0.0 -> 1.0 (замкнутый цикл)
        tau = 2.0 * math.pi * t
        px, py = CENTER, CENTER
        sx, sy = 100.0, 100.0
        rot = 0.0
        op = 100.0

        if preset == "bounce":
            b = abs(math.sin(2.0 * math.pi * t))
            py = CENTER - 48.0 * b
            squash = 1.0 - 0.14 * math.exp(-18.0 * (b**2))
            sx = 100.0 / math.sqrt(squash)
            sy = 100.0 * squash
        elif preset == "pulse":
            beat = math.sin(2.0 * tau) ** 4
            sc = 100.0 + 16.0 * beat
            sx, sy = sc, sc
        elif preset == "wobble":
            sx = 100.0 + 14.0 * math.sin(2.0 * tau)
            sy = 100.0 - 14.0 * math.sin(2.0 * tau)
            rot = 6.0 * math.cos(2.0 * tau)
        elif preset == "swing":
            rot = 18.0 * math.sin(tau)
        elif preset == "spin":
            rot = 360.0 * t
        elif preset == "shake":
            px = CENTER + 16.0 * math.sin(8.0 * tau)
            rot = 4.0 * math.cos(8.0 * tau)
        elif preset == "float":
            py = CENTER - 26.0 * math.sin(tau)
            rot = 3.0 * math.sin(tau)
        elif preset == "wave":
            px = CENTER + 20.0 * math.sin(tau)
            py = CENTER + 14.0 * math.sin(2.0 * tau)
            rot = 8.0 * math.cos(tau)
        elif preset == "pop":
            sc = 100.0 + 18.0 * math.sin(tau)
            sx, sy = sc, sc
        elif preset == "rubber":
            sx = 100.0 + 20.0 * math.sin(2.0 * tau)
            sy = 100.0 - 16.0 * math.sin(2.0 * tau)
        elif preset == "tada":
            s = math.sin(2.0 * tau)
            sc = 100.0 + 12.0 * abs(s)
            sx, sy = sc, sc
            rot = 14.0 * math.sin(4.0 * tau)
        elif preset == "jello":
            sx = 100.0 + 15.0 * math.sin(3.0 * tau) * math.cos(tau)
            sy = 100.0 - 15.0 * math.sin(3.0 * tau) * math.cos(tau)
        elif preset == "blink":
            op = 55.0 + 45.0 * math.cos(3.0 * tau)
        elif preset == "sway":
            rot = 10.0 * math.sin(tau)
            px = CENTER + 18.0 * math.sin(tau)
        elif preset == "orbit":
            px = CENTER + 26.0 * math.cos(tau)
            py = CENTER + 26.0 * math.sin(tau)
        elif preset == "flip_x":
            sx = 100.0 * math.cos(tau)
            if abs(sx) < 4.0:
                sx = 4.0 if sx >= 0 else -4.0
        elif preset == "zoom_in":
            sc = 88.0 + 24.0 * (0.5 - 0.5 * math.cos(tau))
            sx, sy = sc, sc
        elif preset == "breath":
            sc = 95.0 + 10.0 * (0.5 - 0.5 * math.cos(tau))
            sx, sy = sc, sc
            py = CENTER - 8.0 * (0.5 - 0.5 * math.cos(tau))
        elif preset == "glitch":
            px = CENTER + 18.0 * math.sin(9.0 * tau) * math.cos(5.0 * tau)
            py = CENTER + 10.0 * math.cos(7.0 * tau)
            sx = 100.0 + 10.0 * math.sin(11.0 * tau)
        elif preset == "slide_lr":
            px = CENTER + 44.0 * math.sin(tau)
        elif preset == "slide_ud":
            py = CENTER + 44.0 * math.sin(tau)
        elif preset == "nod":
            py = CENTER + 26.0 * abs(math.sin(2.0 * tau))
            sy = 100.0 - 8.0 * abs(math.sin(2.0 * tau))
        elif preset == "headshake":
            px = CENTER + 30.0 * math.sin(3.0 * tau)
            rot = 6.0 * math.sin(3.0 * tau)
        elif preset == "spiral":
            rot = 360.0 * t
            sc = 86.0 + 14.0 * math.cos(tau)
            sx, sy = sc, sc
        elif preset == "pendulum_top":
            rot = 20.0 * math.sin(tau)
            px = CENTER - 24.0 * math.sin(tau)
        elif preset == "squish":
            s = 0.5 - 0.5 * math.cos(2.0 * tau)
            sx = 100.0 + 22.0 * s
            sy = 100.0 - 20.0 * s
            py = CENTER + 24.0 * s
        elif preset == "twist":
            rot = 24.0 * math.sin(2.0 * tau)
            sx = 100.0 + 10.0 * math.cos(2.0 * tau)
        elif preset == "radar":
            rot = 360.0 * t
            op = 75.0 + 25.0 * math.cos(2.0 * tau)
        elif preset == "boing":
            b = abs(math.sin(2.0 * tau))
            py = CENTER - 50.0 * b
            sc = 100.0 + 10.0 * b
            sx, sy = sc, sc
        elif preset == "party":
            rot = 16.0 * math.sin(2.0 * tau)
            sc = 92.0 + 18.0 * abs(math.cos(2.0 * tau))
            sx, sy = sc, sc
            py = CENTER - 20.0 * abs(math.sin(2.0 * tau))

        pos_kf.append({"t": f, "s": [round(px, 2), round(py, 2), 0]})
        scale_kf.append({"t": f, "s": [round(sx, 2), round(sy, 2), 100]})
        rot_kf.append({"t": f, "s": [round(rot, 2)]})
        op_kf.append({"t": f, "s": [round(op, 2)]})

    return {
        "o": {"a": 1, "k": op_kf},
        "r": {"a": 1, "k": rot_kf},
        "p": {"a": 1, "k": pos_kf},
        "a": {"a": 0, "k": [CENTER, CENTER, 0]},
        "s": {"a": 1, "k": scale_kf},
    }


def generate_tgs_bytes(file_bytes: bytes, is_svg: bool, preset: str) -> bytes:
    margin = PRESETS.get(preset, PRESETS["bounce"])["margin"]
    if is_svg:
        shapes = extract_svg_shapes(file_bytes, margin_ratio=margin)
    else:
        shapes = vectorize_raster_to_shapes(file_bytes, margin_ratio=margin)

    if not shapes:
        # Запасной векторный круг, если изображение полностью пустое
        shapes = [{
            "ty": "gr",
            "it": [
                {"ty": "el", "p": {"a": 0, "k": [CENTER, CENTER]}, "s": {"a": 0, "k": [360, 360]}},
                {"ty": "fl", "c": {"a": 0, "k": [0.2, 0.6, 1.0]}, "o": {"a": 0, "k": 100}},
                {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}},
            ],
        }]

    lottie_obj = {
        "tgs": 1,
        "v": "5.5.2",
        "fr": FPS,
        "ip": 0,
        "op": TOTAL_FRAMES,
        "w": CANVAS_SIZE,
        "h": CANVAS_SIZE,
        "nm": f"sticker_{preset}",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "MainLayer",
                "sr": 1,
                "ks": build_keyframes(preset),
                "ao": 0,
                "shapes": shapes,
                "ip": 0,
                "op": TOTAL_FRAMES,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
        gz.write(raw_json)
    return buf.getvalue()


# ================= КЛАВИАТУРА ПРЕСЕТОВ =================
def build_presets_keyboard(page: int, active_preset: str) -> InlineKeyboardMarkup:
    total_pages = math.ceil(len(PRESET_KEYS) / ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * ITEMS_PER_PAGE
    end = start + ITEMS_PER_PAGE
    slice_keys = PRESET_KEYS[start:end]

    rows = []
    row = []
    for key in slice_keys:
        label = PRESETS[key]["name"]
        if key == active_preset:
            label = f"✅ {label}"
        row.append(InlineKeyboardButton(label, callback_data=f"preset:{key}:{page}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    prev_page = (page - 1) % total_pages
    next_page = (page + 1) % total_pages
    rows.append([
        InlineKeyboardButton("◀️ Назад", callback_data=f"page:{prev_page}"),
        InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"),
        InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{next_page}"),
    ])
    return InlineKeyboardMarkup(rows)


# ================= ОБРАБОТЧИКИ TELEGRAM =================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.setdefault("preset", "bounce")
    context.user_data.setdefault("page", 0)
    text = (
        "🎨 *Бот для создания анимированных TGS-стикеров*\n\n"
        "1. Отправь изображение (*PNG, WEBP, JPG* — желательно без фона) или векторный *SVG-файл*.\n"
        "2. Выбери любой из *30 эффектов анимации* кнопками ниже или просто напиши слово в чат (например: _прыжок_, _вращение_, _желе_, _пульс_, _волна_).\n"
        "3. Получи готовый файл `.tgs` размером 512×512 (60 FPS), который можно сразу загрузить в `@Stickers`."
    )
    await update.message.reply_text(
        text,
        parse_mode="Markdown",
        reply_markup=build_presets_keyboard(context.user_data["page"], context.user_data["preset"]),
    )


async def send_generated_sticker(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    status_msg=None,
):
    img_bytes = context.user_data.get("last_image")
    is_svg = context.user_data.get("last_is_svg", False)
    preset = context.user_data.get("preset", "bounce")
    page = context.user_data.get("page", 0)

    if not img_bytes:
        if status_msg:
            await status_msg.edit_text("Сначала отправь картинку (PNG, WEBP, JPG или SVG).")
        return

    tgs_data = await asyncio.to_thread(generate_tgs_bytes, img_bytes, is_svg, preset)
    size_kb = len(tgs_data) / 1024.0
    preset_title = PRESETS[preset]["name"]

    tgs_file = io.BytesIO(tgs_data)
    tgs_file.name = f"sticker_{preset}.tgs"

    caption = (
        f"✨ Эффект: *{preset_title}*\n"
        f"📦 Размер файла: `{size_kb:.1f} КБ` (512×512, 60 FPS)\n"
        f"Выбери другой эффект кнопками или напиши название в чат:"
    )

    if status_msg:
        try:
            await status_msg.delete()
        except Exception:
            pass

    await context.bot.send_document(
        chat_id=chat_id,
        document=tgs_file,
        caption=caption,
        parse_mode="Markdown",
        reply_markup=build_presets_keyboard(page, preset),
    )


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    detected = detect_preset_from_text(msg.caption or "")
    if detected:
        context.user_data["preset"] = detected
        context.user_data["page"] = PRESET_KEYS.index(detected) // ITEMS_PER_PAGE

    status = await msg.reply_text("⏳ Создаю анимированный TGS-стикер...")

    file_obj = None
    is_svg = False

    if msg.photo:
        file_obj = await msg.photo[-1].get_file()
    elif msg.sticker:
        if msg.sticker.is_animated or msg.sticker.is_video:
            await status.edit_text("Отправь статичный стикер, PNG/JPG или SVG-файл.")
            return
        file_obj = await msg.sticker.get_file()
    elif msg.document:
        fname = (msg.document.file_name or "").lower()
        mime = (msg.document.mime_type or "").lower()
        if fname.endswith(".svg") or "svg" in mime:
            is_svg = True
            file_obj = await msg.document.get_file()
        elif any(fname.endswith(ext) for ext in (".png", ".webp", ".jpg", ".jpeg")) or mime.startswith("image/"):
            file_obj = await msg.document.get_file()
        else:
            await status.edit_text("Поддерживаются форматы: PNG, WEBP, JPG и SVG.")
            return

    if not file_obj:
        await status.edit_text("Не удалось прочитать изображение.")
        return

    buf = io.BytesIO()
    await file_obj.download_to_memory(out=buf)
    context.user_data["last_image"] = buf.getvalue()
    context.user_data["last_is_svg"] = is_svg

    await send_generated_sticker(msg.chat_id, context, status_msg=status)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return

    detected = detect_preset_from_text(msg.text)
    if detected:
        context.user_data["preset"] = detected
        context.user_data["page"] = PRESET_KEYS.index(detected) // ITEMS_PER_PAGE
        if context.user_data.get("last_image"):
            status = await msg.reply_text(f"⏳ Применяю эффект «{PRESETS[detected]['name']}»...")
            await send_generated_sticker(msg.chat_id, context, status_msg=status)
        else:
            await msg.reply_text(
                f"Выбран эффект: *{PRESETS[detected]['name']}*.\nТеперь отправь картинку (PNG, WEBP, JPG или SVG)!",
                parse_mode="Markdown",
                reply_markup=build_presets_keyboard(context.user_data["page"], detected),
            )
    else:
        page = context.user_data.get("page", 0)
        preset = context.user_data.get("preset", "bounce")
        await msg.reply_text(
            "Отправь картинку для создания стикера или выбери один из 30 эффектов ниже:",
            reply_markup=build_presets_keyboard(page, preset),
        )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if data == "noop":
        return

    if data.startswith("page:"):
        page = int(data.split(":")[1])
        context.user_data["page"] = page
        preset = context.user_data.get("preset", "bounce")
        try:
            await query.edit_message_reply_markup(reply_markup=build_presets_keyboard(page, preset))
        except Exception:
            pass
        return

    if data.startswith("preset:"):
        parts = data.split(":")
        preset = parts[1]
        page = int(parts[2]) if len(parts) > 2 else 0
        if preset in PRESETS:
            context.user_data["preset"] = preset
            context.user_data["page"] = page
            if context.user_data.get("last_image"):
                status = await query.message.reply_text(f"⏳ Пересобираю с эффектом «{PRESETS[preset]['name']}»...")
                await send_generated_sticker(query.message.chat_id, context, status_msg=status)
            else:
                try:
                    await query.edit_message_reply_markup(reply_markup=build_presets_keyboard(page, preset))
                except Exception:
                    pass


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    threading.Thread(target=run_health_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Sticker.ALL | filters.Document.ALL, handle_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
