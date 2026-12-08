import os
import io
import re
import math
import gzip
import json
import time
import asyncio
import logging
import threading
import xml.etree.ElementTree as ET
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Dict, Any, Optional, Tuple, List

import numpy as np
from PIL import Image, ImageFilter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PORT = int(os.environ.get("PORT", "10000"))

CANVAS_SIZE = 512
DEFAULT_FPS = 30
DEFAULT_FRAMES = 60

ANIMATIONS: List[Dict[str, Any]] = [
    {"id": "pulse", "name": "💓 Пульсация", "type": "scale", "amp": 0.12, "cycles": 2, "keywords": ["пульс", "пульсац", "дыхан"]},
    {"id": "heartbeat", "name": "❤️ Сердцебиение", "type": "heartbeat", "amp": 0.16, "cycles": 2, "keywords": ["сердц", "биени", "тук"]},
    {"id": "bounce", "name": "🦘 Прыжок", "type": "bounce", "amp": 42.0, "cycles": 2, "keywords": ["прыж", "прыг", "скач", "подпрыг"]},
    {"id": "jelly", "name": "🍮 Желе", "type": "jelly", "amp": 0.15, "cycles": 2, "keywords": ["желе", "желей", "сжат", "растяж", "мягк"]},
    {"id": "wobble", "name": "🔔 Покачивание", "type": "rotate", "amp": 14.0, "cycles": 2, "keywords": ["покач", "качан", "маятник", "наклон"]},
    {"id": "spin_cw", "name": "🔄 Вращение по ч.с.", "type": "spin", "dir": 1, "cycles": 1, "keywords": ["вращ", "крут", "оборот", "по часовой"]},
    {"id": "spin_ccw", "name": "🔃 Вращение пр. ч.с.", "type": "spin", "dir": -1, "cycles": 1, "keywords": ["против часовой", "обратн"]},
    {"id": "float", "name": "🎈 Парение", "type": "float", "amp": 26.0, "cycles": 1, "keywords": ["парен", "парит", "левит", "плавн", "вверх"]},
    {"id": "sway_x", "name": "↔️ Сдвиг в стороны", "type": "sway_x", "amp": 32.0, "cycles": 2, "keywords": ["сторон", "влево", "вправо", "сдвиг"]},
    {"id": "nod_y", "name": "↕️ Кивок вверх-вниз", "type": "nod_y", "amp": 28.0, "cycles": 2, "keywords": ["кив", "вверх вниз", "вертикал"]},
    {"id": "shake", "name": "📳 Дрожь", "type": "shake", "amp": 12.0, "cycles": 8, "keywords": ["дрож", "тряс", "вибрац", "вибр"]},
    {"id": "wave", "name": "🌊 Волна", "type": "wave", "amp": 22.0, "rot": 10.0, "cycles": 2, "keywords": ["волн", "плыв"]},
    {"id": "zoom_in", "name": "🔍 Приближение", "type": "zoom", "amp": 0.22, "cycles": 1, "keywords": ["приближ", "увелич", "зум"]},
    {"id": "vortex", "name": "🌀 Вихрь", "type": "vortex", "amp": 0.18, "rot": 360.0, "cycles": 1, "keywords": ["вихр", "водоворот", "спирал"]},
    {"id": "swing", "name": "🎐 Качели", "type": "swing", "amp": 20.0, "cycles": 1, "keywords": ["качел", "размах"]},
    {"id": "pop", "name": "💥 Появление (Pop)", "type": "pop", "amp": 0.25, "cycles": 1, "keywords": ["появлен", "поп", "всплыт", "хлоп"]},
    {"id": "rubber", "name": "橡 Резинка", "type": "rubber", "amp": 0.20, "cycles": 2, "keywords": ["резин", "пружин"]},
    {"id": "tada", "name": "🎉 Та-дам!", "type": "tada", "amp": 0.14, "rot": 12.0, "cycles": 1, "keywords": ["тадам", "та-дам", "праздн", "салют"]},
    {"id": "orbit", "name": "🪐 Орбита", "type": "orbit", "amp": 24.0, "cycles": 1, "keywords": ["орбит", "круг", "по кругу"]},
    {"id": "figure8", "name": "♾️ Восьмёрка", "type": "figure8", "amp": 28.0, "cycles": 1, "keywords": ["восьмер", "восьмёр", "бесконеч"]},
    {"id": "slant", "name": "📐 Наклон (Skew)", "type": "skew", "amp": 15.0, "cycles": 2, "keywords": ["скос", "перекос", "курсив"]},
    {"id": "hop_rotate", "name": "🤸 Прыжок с поворотом", "type": "hop_rotate", "amp": 34.0, "rot": 15.0, "cycles": 2, "keywords": ["кувырок", "сальто", "с поворот"]},
    {"id": "breathe_slow", "name": "🧘 Глубокий вдох", "type": "scale", "amp": 0.16, "cycles": 1, "keywords": ["вдох", "спокой", "медитац"]},
    {"id": "jitter", "name": "⚡ Нервный тик", "type": "jitter", "amp": 10.0, "rot": 6.0, "cycles": 6, "keywords": ["тик", "нерв", "импульс"]},
    {"id": "pendulum_fast", "name": "⏱️ Метроном", "type": "rotate", "amp": 18.0, "cycles": 4, "keywords": ["метроном", "тик-так", "часы"]},
    {"id": "squish_floor", "name": "🥞 Приплющивание", "type": "squish_floor", "amp": 0.22, "cycles": 2, "keywords": ["плющ", "лепеш", "удар"]},
    {"id": "twist", "name": "🥨 Скручивание", "type": "twist", "amp": 0.14, "rot": 22.0, "cycles": 2, "keywords": ["скруч", "твист"]},
    {"id": "float_rotate", "name": "🍃 Листок на ветру", "type": "leaf", "amp": 30.0, "rot": 18.0, "cycles": 1, "keywords": ["лист", "ветер", "осен"]},
    {"id": "stamp", "name": "📛 Штамп", "type": "stamp", "amp": 0.30, "cycles": 1, "keywords": ["штамп", "печат", "удар"]},
    {"id": "disco", "name": "🪩 Диско-ритм", "type": "disco", "amp": 0.15, "rot": 10.0, "cycles": 4, "keywords": ["диско", "танц", "ритм", "бит", "музык"]},
]

ANIM_MAP: Dict[str, Dict[str, Any]] = {a["id"]: a for a in ANIMATIONS}
PAGE_SIZE = 6

user_sessions: Dict[int, Dict[str, Any]] = {}


def get_session(user_id: int) -> Dict[str, Any]:
    if user_id not in user_sessions:
        user_sessions[user_id] = {
            "anim_id": "pulse",
            "page": 0,
            "last_file_bytes": None,
            "last_file_ext": None,
            "last_file_name": None,
        }
    return user_sessions[user_id]


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK - TGS Sticker Bot is running")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info(f"Health server started on port {PORT}")


def build_menu_keyboard(current_anim_id: str, page: int) -> InlineKeyboardMarkup:
    total_pages = math.ceil(len(ANIMATIONS) / PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    end = start + PAGE_SIZE
    chunk = ANIMATIONS[start:end]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for item in chunk[i : i + 2]:
            prefix = "✅ " if item["id"] == current_anim_id else ""
            row.append(
                InlineKeyboardButton(
                    text=f"{prefix}{item['name']}",
                    callback_data=f"anim:{item['id']}:{page}",
                )
            )
        rows.append(row)

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("◀️ Назад", callback_data=f"page:{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{page + 1}"))
    rows.append(nav_row)

    rows.append([InlineKeyboardButton("🔄 Пересобрать последний файл", callback_data="rebuild")])
    return InlineKeyboardMarkup(rows)


def compute_safe_margin_ratio(anim: Dict[str, Any]) -> float:
    atype = anim["type"]
    amp = float(anim.get("amp", 0.0))
    if atype in ("scale", "heartbeat", "zoom", "pop", "rubber", "tada", "stamp", "disco", "twist"):
        return min(0.14, 0.02 + amp * 0.45)
    if atype in ("bounce", "float", "sway_x", "nod_y", "shake", "wave", "orbit", "figure8", "hop_rotate", "leaf"):
        return min(0.15, 0.025 + (amp / CANVAS_SIZE) * 1.1)
    if atype in ("spin", "vortex"):
        return 0.14
    if atype in ("rotate", "swing", "skew", "jitter", "squish_floor", "jelly"):
        return 0.06
    return 0.03


def parse_svg_color(color_str: Optional[str], default: Optional[Tuple[int, int, int, int]] = None) -> Optional[Tuple[int, int, int, int]]:
    if not color_str:
        return default
    c = color_str.strip().lower()
    if c in ("none", "transparent"):
        return None
    named = {
        "black": (0, 0, 0, 255),
        "white": (255, 255, 255, 255),
        "red": (255, 0, 0, 255),
        "green": (0, 128, 0, 255),
        "blue": (0, 0, 255, 255),
        "yellow": (255, 255, 0, 255),
        "cyan": (0, 255, 255, 255),
        "magenta": (255, 0, 255, 255),
        "gray": (128, 128, 128, 255),
        "grey": (128, 128, 128, 255),
        "orange": (255, 165, 0, 255),
        "pink": (255, 192, 203, 255),
        "purple": (128, 0, 128, 255),
    }
    if c in named:
        return named[c]
    if c.startswith("#"):
        h = c[1:]
        if len(h) == 3:
            r, g, b = int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16)
            return (r, g, b, 255)
        if len(h) == 4:
            r, g, b, a = int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), int(h[3] * 2, 16)
            return (r, g, b, a)
        if len(h) == 6:
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            return (r, g, b, 255)
        if len(h) == 8:
            r, g, b, a = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16)
            return (r, g, b, a)
    m = re.match(r"rgba?\(([^)]+)\)", c)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]
        if len(parts) >= 3:
            r = int(float(parts[0]))
            g = int(float(parts[1]))
            b = int(float(parts[2]))
            a = int(float(parts[3]) * 255) if len(parts) == 4 else 255
            return (r, g, b, max(0, min(255, a)))
    return default


def parse_style_attr(elem: ET.Element) -> Dict[str, str]:
    style_dict = {}
    for k, v in elem.attrib.items():
        style_dict[k] = v
    style_str = elem.attrib.get("style", "")
    if style_str:
        for item in style_str.split(";"):
            if ":" in item:
                sk, sv = item.split(":", 1)
                style_dict[sk.strip()] = sv.strip()
    return style_dict


def cubic_bezier_points(p0, p1, p2, p3, steps=10):
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        x = (mt**3) * p0[0] + 3 * (mt**2) * t * p1[0] + 3 * mt * (t**2) * p2[0] + (t**3) * p3[0]
        y = (mt**3) * p0[1] + 3 * (mt**2) * t * p1[1] + 3 * mt * (t**2) * p2[1] + (t**3) * p3[1]
        pts.append((x, y))
    return pts


def quad_bezier_points(p0, p1, p2, steps=8):
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        x = (mt**2) * p0[0] + 2 * mt * t * p1[0] + (t**2) * p2[0]
        y = (mt**2) * p0[1] + 2 * mt * t * p1[1] + (t**2) * p2[1]
        pts.append((x, y))
    return pts


def parse_svg_path_d(d: str) -> List[Tuple[List[Tuple[float, float]], bool]]:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    subpaths = []
    current_pts: List[Tuple[float, float]] = []
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    last_ctrl = None
    last_cmd = None
    idx = 0

    def next_float() -> float:
        nonlocal idx
        val = float(tokens[idx])
        idx += 1
        return val

    while idx < len(tokens):
        tok = tokens[idx]
        if re.match(r"^[A-Za-z]$", tok):
            cmd = tok
            idx += 1
        else:
            cmd = last_cmd
            if cmd == "M":
                cmd = "L"
            elif cmd == "m":
                cmd = "l"

        if cmd in ("M", "m"):
            if current_pts:
                subpaths.append((current_pts, False))
                current_pts = []
            x, y = next_float(), next_float()
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            current_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("L", "l"):
            x, y = next_float(), next_float()
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            current_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("H", "h"):
            x = next_float()
            if cmd == "h":
                x += cx
            cx = x
            current_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("V", "v"):
            y = next_float()
            if cmd == "v":
                y += cy
            cy = y
            current_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("C", "c"):
            x1, y1, x2, y2, x, y = [next_float() for _ in range(6)]
            if cmd == "c":
                x1 += cx; y1 += cy; x2 += cx; y2 += cy; x += cx; y += cy
            pts = cubic_bezier_points((cx, cy), (x1, y1), (x2, y2), (x, y), steps=10)
            current_pts.extend(pts)
            cx, cy = x, y
            last_ctrl = (x2, y2)
        elif cmd in ("S", "s"):
            x2, y2, x, y = [next_float() for _ in range(4)]
            if cmd == "s":
                x2 += cx; y2 += cy; x += cx; y += cy
            if last_cmd in ("C", "c", "S", "s") and last_ctrl is not None:
                x1 = 2 * cx - last_ctrl[0]
                y1 = 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            pts = cubic_bezier_points((cx, cy), (x1, y1), (x2, y2), (x, y), steps=10)
            current_pts.extend(pts)
            cx, cy = x, y
            last_ctrl = (x2, y2)
        elif cmd in ("Q", "q"):
            x1, y1, x, y = [next_float() for _ in range(4)]
            if cmd == "q":
                x1 += cx; y1 += cy; x += cx; y += cy
            pts = quad_bezier_points((cx, cy), (x1, y1), (x, y), steps=8)
            current_pts.extend(pts)
            cx, cy = x, y
            last_ctrl = (x1, y1)
        elif cmd in ("T", "t"):
            x, y = next_float(), next_float()
            if cmd == "t":
                x += cx; y += cy
            if last_cmd in ("Q", "q", "T", "t") and last_ctrl is not None:
                x1 = 2 * cx - last_ctrl[0]
                y1 = 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            pts = quad_bezier_points((cx, cy), (x1, y1), (x, y), steps=8)
            current_pts.extend(pts)
            cx, cy = x, y
            last_ctrl = (x1, y1)
        elif cmd in ("A", "a"):
            rx, ry, rot, large_arc, sweep, x, y = [next_float() for _ in range(7)]
            if cmd == "a":
                x += cx; y += cy
            steps = 12
            for s_i in range(1, steps + 1):
                t = s_i / steps
                current_pts.append((cx + (x - cx) * t, cy + (y - cy) * t))
            cx, cy = x, y
            last_ctrl = None
        elif cmd in ("Z", "z"):
            if current_pts:
                subpaths.append((current_pts, True))
                current_pts = []
            cx, cy = sx, sy
            last_ctrl = None
        else:
            idx += 1
        last_cmd = cmd

    if current_pts:
        subpaths.append((current_pts, False))
    return subpaths


def svg_to_shapes(svg_bytes: bytes) -> Tuple[List[Dict[str, Any]], float, float, float, float]:
    root = ET.fromstring(svg_bytes)
    vb = root.attrib.get("viewBox")
    if vb:
        parts = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
        vx, vy, vw, vh = parts[0], parts[1], parts[2], parts[3]
    else:
        w_str = re.sub(r"[^\d.]", "", root.attrib.get("width", "512")) or "512"
        h_str = re.sub(r"[^\d.]", "", root.attrib.get("height", "512")) or "512"
        vx, vy, vw, vh = 0.0, 0.0, float(w_str), float(h_str)

    shapes: List[Dict[str, Any]] = []

    def walk(elem: ET.Element, inherited_fill=(0, 0, 0, 255), inherited_stroke=None, inherited_sw=1.0):
        tag = elem.tag.split("}")[-1].lower()
        st = parse_style_attr(elem)

        fill = inherited_fill
        if "fill" in st:
            fill = parse_svg_color(st["fill"], None)
        if fill is not None and "fill-opacity" in st:
            fo = float(st["fill-opacity"])
            fill = (fill[0], fill[1], fill[2], int(fill[3] * fo))

        stroke = inherited_stroke
        if "stroke" in st:
            stroke = parse_svg_color(st["stroke"], None)
        if stroke is not None and "stroke-opacity" in st:
            so = float(st["stroke-opacity"])
            stroke = (stroke[0], stroke[1], stroke[2], int(stroke[3] * so))

        sw = inherited_sw
        if "stroke-width" in st:
            sw_clean = re.sub(r"[^\d.]", "", st["stroke-width"])
            if sw_clean:
                sw = float(sw_clean)

        if tag == "g":
            for child in elem:
                walk(child, fill, stroke, sw)
            return

        if tag == "path" and "d" in elem.attrib:
            subpaths = parse_svg_path_d(elem.attrib["d"])
            for pts, closed in subpaths:
                if len(pts) >= 2:
                    shapes.append({"pts": pts, "closed": closed, "fill": fill, "stroke": stroke, "sw": sw})
        elif tag == "rect":
            x = float(elem.attrib.get("x", 0))
            y = float(elem.attrib.get("y", 0))
            w = float(elem.attrib.get("width", 0))
            h = float(elem.attrib.get("height", 0))
            pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
            shapes.append({"pts": pts, "closed": True, "fill": fill, "stroke": stroke, "sw": sw})
        elif tag == "circle":
            cx = float(elem.attrib.get("cx", 0))
            cy = float(elem.attrib.get("cy", 0))
            r = float(elem.attrib.get("r", 0))
            pts = [(cx + r * math.cos(2 * math.pi * i / 36), cy + r * math.sin(2 * math.pi * i / 36)) for i in range(36)]
            shapes.append({"pts": pts, "closed": True, "fill": fill, "stroke": stroke, "sw": sw})
        elif tag == "ellipse":
            cx = float(elem.attrib.get("cx", 0))
            cy = float(elem.attrib.get("cy", 0))
            rx = float(elem.attrib.get("rx", 0))
            ry = float(elem.attrib.get("ry", 0))
            pts = [(cx + rx * math.cos(2 * math.pi * i / 36), cy + ry * math.sin(2 * math.pi * i / 36)) for i in range(36)]
            shapes.append({"pts": pts, "closed": True, "fill": fill, "stroke": stroke, "sw": sw})
        elif tag in ("polygon", "polyline"):
            raw_pts = [float(v) for v in re.split(r"[\s,]+", elem.attrib.get("points", "").strip()) if v]
            pts = [(raw_pts[i], raw_pts[i + 1]) for i in range(0, len(raw_pts) - 1, 2)]
            if len(pts) >= 2:
                shapes.append({"pts": pts, "closed": (tag == "polygon"), "fill": fill, "stroke": stroke, "sw": sw})

    walk(root)
    return shapes, vx, vy, vw, vh


def trace_binary_mask_contours(mask: np.ndarray) -> List[List[Tuple[float, float]]]:
    h, w = mask.shape
    padded = np.pad(mask.astype(np.uint8), 1, mode="constant", constant_values=0)
    edges: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}

    def add_edge(p1: Tuple[int, int], p2: Tuple[int, int]):
        edges.setdefault(p1, []).append(p2)

    ys, xs = np.where(padded[1:-1, 1:-1] == 1)
    for y0, x0 in zip(ys, xs):
        y, x = int(y0) + 1, int(x0) + 1
        if padded[y - 1, x] == 0:
            add_edge((x0, y0), (x0 + 1, y0))
        if padded[y, x + 1] == 0:
            add_edge((x0 + 1, y0), (x0 + 1, y0 + 1))
        if padded[y + 1, x] == 0:
            add_edge((x0 + 1, y0 + 1), (x0, y0 + 1))
        if padded[y, x - 1] == 0:
            add_edge((x0, y0 + 1), (x0, y0))

    contours: List[List[Tuple[float, float]]] = []
    while edges:
        start = next(iter(edges))
        poly = [start]
        curr = start
        while curr in edges and edges[curr]:
            nxt = edges[curr].pop()
            if not edges[curr]:
                del edges[curr]
            if nxt == start:
                break
            poly.append(nxt)
            curr = nxt
        if len(poly) >= 4:
            smoothed = smooth_and_simplify_polygon(poly)
            if len(smoothed) >= 3:
                contours.append(smoothed)
    return contours


def perpendicular_distance(pt, line_start, line_end) -> float:
    dx = line_end[0] - line_start[0]
    dy = line_end[1] - line_start[1]
    if dx == 0 and dy == 0:
        return math.hypot(pt[0] - line_start[0], pt[1] - line_start[1])
    t = ((pt[0] - line_start[0]) * dx + (pt[1] - line_start[1]) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    proj_x = line_start[0] + t * dx
    proj_y = line_start[1] + t * dy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def rdp_simplify(pts: List[Tuple[float, float]], epsilon: float) -> List[Tuple[float, float]]:
    if len(pts) < 3:
        return pts
    dmax = 0.0
    index = 0
    end = len(pts) - 1
    for i in range(1, end):
        d = perpendicular_distance(pts[i], pts[0], pts[end])
        if d > dmax:
            index = i
            dmax = d
    if dmax > epsilon:
        rec1 = rdp_simplify(pts[: index + 1], epsilon)
        rec2 = rdp_simplify(pts[index:], epsilon)
        return rec1[:-1] + rec2
    return [pts[0], pts[end]]


def smooth_and_simplify_polygon(poly: List[Tuple[int, int]]) -> List[Tuple[float, float]]:
    pts = [(float(x), float(y)) for x, y in poly]
    # Chaikin corner-cutting for crisp organic curves without stair-stepping
    for _ in range(2):
        new_pts = []
        n = len(pts)
        for i in range(n):
            p0 = pts[i]
            p1 = pts[(i + 1) % n]
            q = (0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1])
            r = (0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1])
            new_pts.append(q)
            new_pts.append(r)
        pts = new_pts
    simplified = rdp_simplify(pts + [pts[0]], epsilon=0.65)
    if len(simplified) > 1 and simplified[0] == simplified[-1]:
        simplified = simplified[:-1]
    return simplified


def raster_to_shapes(img_bytes: bytes) -> Tuple[List[Dict[str, Any]], float, float, float, float]:
    img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    arr = np.array(img)
    alpha = arr[:, :, 3]

    # Auto-remove solid background if image has no transparency
    if np.min(alpha) > 240:
        border_pixels = np.concatenate([arr[0, :, :3], arr[-1, :, :3], arr[:, 0, :3], arr[:, -1, :3]], axis=0)
        bg_color = np.median(border_pixels, axis=0)
        dist = np.linalg.norm(arr[:, :, :3].astype(np.float32) - bg_color.astype(np.float32), axis=2)
        alpha = np.where(dist > 28.0, 255, 0).astype(np.uint8)
        arr[:, :, 3] = alpha

    ys, xs = np.where(alpha > 40)
    if len(xs) == 0:
        return [], 0.0, 0.0, float(img.width), float(img.height)

    min_x, max_x = int(xs.min()), int(xs.max())
    min_y, max_y = int(ys.min()), int(ys.max())
    cropped = Image.fromarray(arr[min_y : max_y + 1, min_x : max_x + 1])

    # Upscale to high working resolution for crisp contours
    target_dim = 460
    scale_up = target_dim / max(cropped.width, cropped.height)
    new_w = max(32, int(round(cropped.width * scale_up)))
    new_h = max(32, int(round(cropped.height * scale_up)))
    hi_img = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Smooth alpha edge gently to remove pixel jaggedness
    a_channel = hi_img.split()[3].filter(ImageFilter.GaussianBlur(radius=0.8))
    hi_arr = np.array(hi_img)
    hi_arr[:, :, 3] = np.array(a_channel)

    opaque_mask = hi_arr[:, :, 3] >= 120
    visible_rgb = hi_arr[opaque_mask][:, :3]
    if len(visible_rgb) == 0:
        return [], 0.0, 0.0, float(new_w), float(new_h)

    # Quantize colors cleanly (up to 14 dominant layers)
    q_img = Image.fromarray(hi_arr[:, :, :3]).quantize(colors=14, method=Image.Quantize.MEDIANCUT)
    q_arr = np.array(q_img)
    palette = np.array(q_img.getpalette(), dtype=np.uint8).reshape(-1, 3)

    shapes: List[Dict[str, Any]] = []

    # Base silhouette layer to prevent any subpixel gaps between color regions
    base_rgb = np.median(visible_rgb, axis=0).astype(int)
    base_contours = trace_binary_mask_contours(opaque_mask)
    for cnt in base_contours:
        if len(cnt) >= 3:
            shapes.append({
                "pts": cnt,
                "closed": True,
                "fill": (int(base_rgb[0]), int(base_rgb[1]), int(base_rgb[2]), 255),
                "stroke": (int(base_rgb[0]), int(base_rgb[1]), int(base_rgb[2]), 255),
                "sw": 1.2,
            })

    # Color layers ordered from largest area to smallest detail
    unique_ids, counts = np.unique(q_arr[opaque_mask], return_counts=True)
    sorted_indices = np.argsort(-counts)

    for idx in sorted_indices:
        cid = int(unique_ids[idx])
        if counts[idx] < 12:
            continue
        color_mask = opaque_mask & (q_arr == cid)
        r, g, b = int(palette[cid][0]), int(palette[cid][1]), int(palette[cid][2])
        contours = trace_binary_mask_contours(color_mask)
        for cnt in contours:
            if len(cnt) >= 3:
                shapes.append({
                    "pts": cnt,
                    "closed": True,
                    "fill": (r, g, b, 255),
                    "stroke": (r, g, b, 255),
                    "sw": 0.6,
                })

    return shapes, 0.0, 0.0, float(new_w), float(new_h)


def normalize_shapes_to_canvas(
    shapes: List[Dict[str, Any]],
    vx: float,
    vy: float,
    vw: float,
    vh: float,
    margin_ratio: float,
) -> List[Dict[str, Any]]:
    all_x, all_y = [], []
    for sh in shapes:
        for px, py in sh["pts"]:
            all_x.append(px)
            all_y.append(py)

    if all_x and all_y:
        min_x, max_x = min(all_x), max(all_x)
        min_y, max_y = min(all_y), max(all_y)
        bw = max(1e-3, max_x - min_x)
        bh = max(1e-3, max_y - min_y)
    else:
        min_x, min_y, bw, bh = vx, vy, max(1.0, vw), max(1.0, vh)

    usable = CANVAS_SIZE * (1.0 - 2.0 * margin_ratio)
    scale = usable / max(bw, bh)
    cx_src = min_x + bw / 2.0
    cy_src = min_y + bh / 2.0

    norm_shapes = []
    for sh in shapes:
        centered_pts = [
            [(px - cx_src) * scale, (py - cy_src) * scale]
            for px, py in sh["pts"]
        ]
        norm_shapes.append({
            "pts": centered_pts,
            "closed": sh["closed"],
            "fill": sh["fill"],
            "stroke": sh["stroke"],
            "sw": max(0.5, sh.get("sw", 1.0) * scale),
        })
    return norm_shapes


def generate_lottie_keyframes(anim: Dict[str, Any], frames: int = DEFAULT_FRAMES) -> Dict[str, Any]:
    atype = anim["type"]
    amp = float(anim.get("amp", 0.15))
    rot_amp = float(anim.get("rot", 12.0))
    cycles = float(anim.get("cycles", 1))
    direction = int(anim.get("dir", 1))

    pos_kf = []
    scale_kf = []
    rot_kf = []

    step = 2
    for f in range(0, frames + 1, step):
        t = f / frames
        phase = 2.0 * math.pi * cycles * t
        s_val = math.sin(phase)
        c_val = math.cos(phase)

        dx, dy = 0.0, 0.0
        sx, sy = 100.0, 100.0
        rot = 0.0

        if atype == "scale":
            factor = 1.0 + amp * s_val
            sx = sy = factor * 100.0
        elif atype == "heartbeat":
            beat = math.exp(-((t * cycles % 1.0 - 0.15) ** 2) / 0.004) + 0.65 * math.exp(-((t * cycles % 1.0 - 0.35) ** 2) / 0.005)
            factor = 1.0 + amp * beat
            sx = sy = factor * 100.0
        elif atype == "bounce":
            dy = -abs(s_val) * amp
            squish = 1.0 - 0.08 * (1.0 - abs(s_val))
            sx = (2.0 - squish) * 100.0
            sy = squish * 100.0
        elif atype == "jelly":
            sx = (1.0 + amp * s_val) * 100.0
            sy = (1.0 - amp * s_val) * 100.0
        elif atype == "rotate":
            rot = amp * s_val
        elif atype == "spin":
            rot = 360.0 * cycles * t * direction
        elif atype == "float":
            dy = -amp * s_val
            rot = 3.5 * c_val
        elif atype == "sway_x":
            dx = amp * s_val
        elif atype == "nod_y":
            dy = amp * s_val
        elif atype == "shake":
            dx = amp * math.sin(phase * 2.0) * math.exp(-2.0 * abs(t - 0.5))
            rot = 4.0 * math.cos(phase * 2.0)
        elif atype == "wave":
            dy = amp * s_val
            rot = rot_amp * c_val
        elif atype == "zoom":
            factor = 1.0 + amp * (0.5 - 0.5 * c_val)
            sx = sy = factor * 100.0
        elif atype == "vortex":
            factor = 1.0 - amp * math.sin(math.pi * t)
            sx = sy = factor * 100.0
            rot = rot_amp * t
        elif atype == "swing":
            rot = amp * s_val
            dx = amp * 0.6 * s_val
        elif atype == "pop":
            env = math.sin(math.pi * t)
            factor = 1.0 + amp * math.sin(2.5 * math.pi * t) * env
            sx = sy = factor * 100.0
        elif atype == "rubber":
            decay = math.exp(-3.0 * (t * cycles % 1.0))
            w = math.cos(14.0 * (t * cycles % 1.0)) * decay
            sx = (1.0 + amp * w) * 100.0
            sy = (1.0 - amp * w) * 100.0
        elif atype == "tada":
            env = math.sin(math.pi * t)
            factor = 1.0 + amp * env
            sx = sy = factor * 100.0
            rot = rot_amp * math.sin(6.0 * math.pi * t) * env
        elif atype == "orbit":
            dx = amp * c_val
            dy = amp * s_val
        elif atype == "figure8":
            dx = amp * s_val
            dy = (amp * 0.6) * math.sin(2.0 * phase)
        elif atype == "skew":
            rot = amp * s_val
            sx = (1.0 + 0.06 * c_val) * 100.0
        elif atype == "hop_rotate":
            dy = -abs(s_val) * amp
            rot = rot_amp * math.sin(phase / 2.0)
        elif atype == "jitter":
            dx = amp * math.sin(phase * 1.7)
            dy = (amp * 0.6) * math.cos(phase * 2.3)
            rot = rot_amp * math.sin(phase * 1.9)
        elif atype == "squish_floor":
            u = abs(s_val)
            dy = (1.0 - u) * 18.0
            sy = (1.0 - amp * (1.0 - u)) * 100.0
            sx = (1.0 + amp * 0.8 * (1.0 - u)) * 100.0
        elif atype == "twist":
            rot = rot_amp * s_val
            sx = (1.0 + amp * c_val) * 100.0
            sy = (1.0 - amp * c_val) * 100.0
        elif atype == "leaf":
            dx = amp * s_val
            dy = -amp * 0.5 * abs(c_val)
            rot = rot_amp * s_val
        elif atype == "stamp":
            env = math.sin(math.pi * t)
            factor = 1.0 + amp * (env ** 2)
            sx = sy = factor * 100.0
            rot = 5.0 * env
        elif atype == "disco":
            beat = abs(s_val)
            sx = sy = (1.0 + amp * beat) * 100.0
            rot = rot_amp * c_val

        cx = CANVAS_SIZE / 2.0 + dx
        cy = CANVAS_SIZE / 2.0 + dy

        pos_kf.append({"t": f, "s": [round(cx, 2), round(cy, 2), 0], "i": {"x": 0.42, "y": 1}, "o": {"x": 0.58, "y": 0}})
        scale_kf.append({"t": f, "s": [round(sx, 2), round(sy, 2), 100], "i": {"x": 0.42, "y": 1}, "o": {"x": 0.58, "y": 0}})
        rot_kf.append({"t": f, "s": [round(rot, 2)], "i": {"x": 0.42, "y": 1}, "o": {"x": 0.58, "y": 0}})

    # Clean final keyframe without outgoing tangent
    pos_kf[-1].pop("i", None); pos_kf[-1].pop("o", None)
    scale_kf[-1].pop("i", None); scale_kf[-1].pop("o", None)
    rot_kf[-1].pop("i", None); rot_kf[-1].pop("o", None)

    return {"pos": pos_kf, "scale": scale_kf, "rot": rot_kf}


def build_tgs_bytes(shapes: List[Dict[str, Any]], anim: Dict[str, Any]) -> bytes:
    kf = generate_lottie_keyframes(anim, frames=DEFAULT_FRAMES)
    lottie_shapes = []

    for idx, sh in enumerate(shapes):
        pts = [[round(x, 2), round(y, 2)] for x, y in sh["pts"]]
        zeros = [[0, 0] for _ in pts]
        group_items = [
            {
                "ty": "sh",
                "d": 1,
                "ks": {
                    "a": 0,
                    "k": {
                        "i": zeros,
                        "o": zeros,
                        "v": pts,
                        "c": bool(sh.get("closed", True)),
                    },
                },
                "nm": f"Path {idx}",
            }
        ]

        stroke = sh.get("stroke")
        if stroke is not None and stroke[3] > 0:
            group_items.append({
                "ty": "st",
                "c": {"a": 0, "k": [round(stroke[0] / 255.0, 4), round(stroke[1] / 255.0, 4), round(stroke[2] / 255.0, 4), 1]},
                "o": {"a": 0, "k": round((stroke[3] / 255.0) * 100.0, 1)},
                "w": {"a": 0, "k": round(max(0.5, sh.get("sw", 1.0)), 2)},
                "lc": 2,
                "lj": 2,
                "nm": f"Stroke {idx}",
            })

        fill = sh.get("fill")
        if fill is not None and fill[3] > 0:
            group_items.append({
                "ty": "fl",
                "c": {"a": 0, "k": [round(fill[0] / 255.0, 4), round(fill[1] / 255.0, 4), round(fill[2] / 255.0, 4), 1]},
                "o": {"a": 0, "k": round((fill[3] / 255.0) * 100.0, 1)},
                "r": 1,
                "nm": f"Fill {idx}",
            })

        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
        })

        lottie_shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": f"ShapeGroup {idx}",
        })

    lottie_doc = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": DEFAULT_FPS,
        "ip": 0,
        "op": DEFAULT_FRAMES,
        "w": CANVAS_SIZE,
        "h": CANVAS_SIZE,
        "nm": "AnimatedSticker",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "StickerLayer",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 1, "k": kf["rot"]},
                    "p": {"a": 1, "k": kf["pos"]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 1, "k": kf["scale"]},
                },
                "ao": 0,
                "shapes": lottie_shapes,
                "ip": 0,
                "op": DEFAULT_FRAMES,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
        gz.write(raw_json)
    return buf.getvalue()


def process_image_to_tgs(file_bytes: bytes, ext: str, anim_id: str) -> bytes:
    anim = ANIM_MAP.get(anim_id, ANIMATIONS[0])
    margin = compute_safe_margin_ratio(anim)

    if ext == "svg":
        shapes, vx, vy, vw, vh = svg_to_shapes(file_bytes)
    else:
        shapes, vx, vy, vw, vh = raster_to_shapes(file_bytes)

    if not shapes:
        raise ValueError("Не удалось распознать контуры изображения.")

    norm_shapes = normalize_shapes_to_canvas(shapes, vx, vy, vw, vh, margin_ratio=margin)
    return build_tgs_bytes(norm_shapes, anim)


def match_animation_by_text(text: str) -> Optional[Dict[str, Any]]:
    t = text.strip().lower()
    for anim in ANIMATIONS:
        if anim["name"].lower() in t:
            return anim
        for kw in anim.get("keywords", []):
            if kw in t:
                return anim
    return None


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sess = get_session(update.effective_user.id)
    curr = ANIM_MAP[sess["anim_id"]]
    kb = build_menu_keyboard(sess["anim_id"], sess["page"])
    await update.message.reply_text(
        "🎨 **Бот для создания анимированных TGS-стикеров**

"
        "1️⃣ Отправь мне **PNG** (желательно без фона) или векторный **SVG**.
"
        "2️⃣ Выбери одну из **30 анимаций** ниже или напиши текстом (например: *прыжок*, *вращение*, *сердцебиение*, *желе*, *волна*).
"
        "3️⃣ Готовый `.tgs` файл сразу подойдёт для `@Stickers`!

"
        f"Текущая анимация: **{curr['name']}**",
        reply_markup=kb,
        parse_mode="Markdown",
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    sess = get_session(user_id)
    data = query.data

    if data == "noop":
        return

    if data.startswith("page:"):
        page = int(data.split(":")[1])
        sess["page"] = page
        kb = build_menu_keyboard(sess["anim_id"], page)
        await query.edit_message_reply_markup(reply_markup=kb)
        return

    if data.startswith("anim:"):
        _, anim_id, page_str = data.split(":")
        sess["anim_id"] = anim_id
        sess["page"] = int(page_str)
        curr = ANIM_MAP[anim_id]
        kb = build_menu_keyboard(anim_id, sess["page"])
        await query.edit_message_text(
            f"✅ Выбрана анимация: **{curr['name']}**
"
            "Отправь картинку (PNG/SVG) или нажми кнопку пересборки ниже.",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        if sess["last_file_bytes"]:
            await send_converted_tgs(query.message, sess)
        return

    if data == "rebuild":
        if not sess["last_file_bytes"]:
            await query.message.reply_text("⚠️ Сначала отправь PNG или SVG файл.")
            return
        await send_converted_tgs(query.message, sess)


async def send_converted_tgs(message_obj, sess: Dict[str, Any]):
    curr = ANIM_MAP[sess["anim_id"]]
    status_msg = await message_obj.reply_text(f"⏳ Генерирую `.tgs` с эффектом **{curr['name']}**...", parse_mode="Markdown")
    try:
        tgs_data = await asyncio.to_thread(
            process_image_to_tgs,
            sess["last_file_bytes"],
            sess["last_file_ext"],
            sess["anim_id"],
        )
        base_name = os.path.splitext(sess["last_file_name"] or "sticker")[0]
        out_name = f"{base_name}_{sess['anim_id']}.tgs"
        bio = io.BytesIO(tgs_data)
        bio.name = out_name
        await message_obj.reply_document(
            document=bio,
            filename=out_name,
            caption=f"🎉 Готово! Эффект: **{curr['name']}** ({len(tgs_data) / 1024:.1f} КБ)",
            parse_mode="Markdown",
        )
        await status_msg.delete()
    except Exception as exc:
        logger.exception("Conversion error")
        await status_msg.edit_text(f"❌ Ошибка обработки: {exc}")


async def handle_document_or_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sess = get_session(update.effective_user.id)
    msg = update.message

    if msg.caption:
        matched = match_animation_by_text(msg.caption)
        if matched:
            sess["anim_id"] = matched["id"]
            idx = next(i for i, a in enumerate(ANIMATIONS) if a["id"] == matched["id"])
            sess["page"] = idx // PAGE_SIZE

    if msg.document:
        file_name = msg.document.file_name or "file.png"
        ext = os.path.splitext(file_name)[1].lower().lstrip(".")
        if ext not in ("png", "svg", "webp", "jpg", "jpeg"):
            await msg.reply_text("⚠️ Поддерживаются форматы **PNG**, **SVG**, **WEBP** и **JPG**.", parse_mode="Markdown")
            return
        tg_file = await msg.document.get_file()
        file_bytes = bytes(await tg_file.download_as_bytearray())
        sess["last_file_bytes"] = file_bytes
        sess["last_file_ext"] = ext
        sess["last_file_name"] = file_name
        await send_converted_tgs(msg, sess)
    elif msg.photo:
        photo = msg.photo[-1]
        tg_file = await photo.get_file()
        file_bytes = bytes(await tg_file.download_as_bytearray())
        sess["last_file_bytes"] = file_bytes
        sess["last_file_ext"] = "jpg"
        sess["last_file_name"] = "photo.jpg"
        await send_converted_tgs(msg, sess)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sess = get_session(update.effective_user.id)
    text = update.message.text or ""
    matched = match_animation_by_text(text)

    if matched:
        sess["anim_id"] = matched["id"]
        idx = next(i for i, a in enumerate(ANIMATIONS) if a["id"] == matched["id"])
        sess["page"] = idx // PAGE_SIZE
        kb = build_menu_keyboard(sess["anim_id"], sess["page"])
        await update.message.reply_text(
            f"🎯 Распознана анимация: **{matched['name']}**",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        if sess["last_file_bytes"]:
            await send_converted_tgs(update.message, sess)
    else:
        kb = build_menu_keyboard(sess["anim_id"], sess["page"])
        curr = ANIM_MAP[sess["anim_id"]]
        await update.message.reply_text(
            f"Не нашёл такую анимацию по тексту. Выбери из меню ниже (сейчас: **{curr['name']}**):",
            reply_markup=kb,
            parse_mode="Markdown",
        )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    start_health_server()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_document_or_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Bot polling started...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
