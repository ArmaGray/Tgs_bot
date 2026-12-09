import asyncio
import base64
import gzip
import io
import json
import logging
import math
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Tuple

from PIL import Image
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

CANVAS_SIZE = 512
FPS = 60
DURATION_FRAMES = 120
MAX_TGS_BYTES = 60 * 1024


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port_str = os.environ.get("PORT", "")
    if not port_str.isdigit():
        return
    port = int(port_str)
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health server listening on port %s", port)


EFFECTS: List[Dict[str, str]] = [
    {"id": "bounce", "label": "🦘 Прыжок"},
    {"id": "pulse", "label": "💓 Пульс"},
    {"id": "jelly", "label": "🍮 Желе"},
    {"id": "pendulum", "label": "🕰 Маятник"},
    {"id": "spin", "label": "🌀 Вращение"},
    {"id": "shake", "label": "📳 Дрожь"},
    {"id": "float", "label": "🎈 Парение"},
    {"id": "heartbeat", "label": "❤️ Сердцебиение"},
    {"id": "swing", "label": "🎪 Качели"},
    {"id": "tada", "label": "🎉 Та-да!"},
    {"id": "wobble", "label": "🥴 Покачивание"},
    {"id": "rubber", "label": "🫧 Резинка"},
    {"id": "flip_h", "label": "🪙 Поворот X"},
    {"id": "flip_v", "label": "🔄 Поворот Y"},
    {"id": "zoom_in", "label": "🔍 Приближение"},
    {"id": "pop", "label": "💥 Появление"},
    {"id": "orbit", "label": "🪐 Орбита"},
    {"id": "wave", "label": "🌊 Волна"},
    {"id": "nod", "label": "🙇 Кивок"},
    {"id": "headshake", "label": "🙅 Нет-нет"},
    {"id": "jello_v", "label": "🍡 Пружина"},
    {"id": "flash", "label": "✨ Вспышка"},
    {"id": "sway_x", "label": "↔️ Сдвиг X"},
    {"id": "sway_y", "label": "↕️ Сдвиг Y"},
    {"id": "spin_pulse", "label": "💫 Вихрь"},
    {"id": "vibrate", "label": "⚡ Вибрация"},
    {"id": "tilt_left", "label": "↙️ Наклон влево"},
    {"id": "tilt_right", "label": "↘️ Наклон вправо"},
    {"id": "breathe", "label": "🌬 Дыхание"},
    {"id": "disco", "label": "🪩 Диско"},
]

EFFECT_BY_ID: Dict[str, Dict[str, str]] = {e["id"]: e for e in EFFECTS}
PAGE_SIZE = 6


def build_keyboard(selected_id: str, page: int) -> InlineKeyboardMarkup:
    total_pages = math.ceil(len(EFFECTS) / PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = EFFECTS[start : start + PAGE_SIZE]

    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff in chunk[i : i + 2]:
            prefix = "✅ " if eff["id"] == selected_id else ""
            row.append(
                InlineKeyboardButton(
                    text=f"{prefix}{eff['label']}",
                    callback_data=f"eff:{eff['id']}:{page}",
                )
            )
        rows.append(row)

    prev_page = (page - 1) % total_pages
    next_page = (page + 1) % total_pages
    rows.append(
        [
            InlineKeyboardButton("◀️ Назад", callback_data=f"page:{selected_id}:{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{selected_id}:{next_page}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def image_to_vector_shapes(raw_bytes: bytes, grid_size: int) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    Converts any raster image into pure Lottie vector rectangles (ty='rc' + ty='fl').
    Telegram's rlottie renderer strictly disables external/embedded raster assets ('ty': 2)
    in TGS stickers for security, rendering them completely transparent.
    Using pure vector shapes guarantees 100% visible, crisp rendering on iOS, Android, and Desktop.
    """
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    src_w, src_h = img.size
    if src_w == 0 or src_h == 0:
        raise ValueError("Empty image")

    scale = min(grid_size / src_w, grid_size / src_h)
    gw = max(1, int(round(src_w * scale)))
    gh = max(1, int(round(src_h * scale)))

    # Quantize colors to improve horizontal run-length merging and reduce TGS file size
    small = img.resize((gw, gh), Image.Resampling.LANCZOS)
    pixels = small.load()

    # Target display box inside 512x512 canvas (~78% to leave room for bounce/spin)
    target_max = CANVAS_SIZE * 0.78
    pixel_size = target_max / max(gw, gh)
    art_w = gw * pixel_size
    art_h = gh * pixel_size

    # Group rectangles by color (r, g, b, a) to minimize shape layer overhead
    color_buckets: Dict[Tuple[int, int, int, int], List[Tuple[float, float, float, float]]] = {}

    for y in range(gh):
        x = 0
        while x < gw:
            r, g, b, a = pixels[x, y]
            if a < 28:
                x += 1
                continue

            # Quantize slightly (step 8) so similar pixels merge into single wide rectangles
            qr = (r // 8) * 8 + 4
            qg = (g // 8) * 8 + 4
            qb = (b // 8) * 8 + 4
            qa = 255 if a > 235 else (a // 16) * 16

            qr = min(255, qr)
            qg = min(255, qg)
            qb = min(255, qb)

            run_len = 1
            while x + run_len < gw:
                nr, ng, nb, na = pixels[x + run_len, y]
                if na < 28:
                    break
                nqr = min(255, (nr // 8) * 8 + 4)
                nqg = min(255, (ng // 8) * 8 + 4)
                nqb = min(255, (nb // 8) * 8 + 4)
                nqa = 255 if na > 235 else (na // 16) * 16
                if (nqr, nqg, nqb, nqa) == (qr, qg, qb, qa):
                    run_len += 1
                else:
                    break

            # Slight overlap (+0.35px) prevents hairline anti-aliasing seams between vector cells
            rect_w = run_len * pixel_size + 0.35
            rect_h = pixel_size + 0.35
            cx = -art_w / 2.0 + (x + run_len / 2.0) * pixel_size
            cy = -art_h / 2.0 + (y + 0.5) * pixel_size

            color_buckets.setdefault((qr, qg, qb, qa), []).append((cx, cy, rect_w, rect_h))
            x += run_len

    shapes: List[Dict[str, Any]] = []
    for (r, g, b, a), rects in color_buckets.items():
        group_items: List[Dict[str, Any]] = []
        for cx, cy, rw, rh in rects:
            group_items.append(
                {
                    "ty": "rc",
                    "d": 1,
                    "s": {"a": 0, "k": [round(rw, 2), round(rh, 2)]},
                    "p": {"a": 0, "k": [round(cx, 2), round(cy, 2)]},
                    "r": {"a": 0, "k": 0},
                }
            )
        group_items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": round((a / 255.0) * 100.0, 1)},
                "r": 1,
                "bm": 0,
            }
        )
        group_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shapes.append({"ty": "gr", "it": group_items, "bm": 0})

    return shapes, gw, gh


def kf_scalar(times: List[int], values: List[float]) -> Dict[str, Any]:
    if len(times) <= 1:
        return {"a": 0, "k": float(values[0])}

    keyframes = []
    for idx in range(len(times)):
        t = int(times[idx])
        v = float(values[idx])
        if idx < len(times) - 1:
            nv = float(values[idx + 1])
            keyframes.append(
                {
                    "t": t,
                    "s": [v],
                    "e": [nv],
                    "i": {"x": [0.42], "y": [0.0]},
                    "o": {"x": [0.58], "y": [1.0]},
                }
            )
        else:
            keyframes.append({"t": t, "s": [v]})
    return {"a": 1, "k": keyframes}


def kf_vec2(times: List[int], values: List[Tuple[float, float]]) -> Dict[str, Any]:
    if len(times) <= 1:
        x, y = values[0]
        return {"a": 0, "k": [float(x), float(y), 0.0]}

    keyframes = []
    for idx in range(len(times)):
        t = int(times[idx])
        x, y = values[idx]
        if idx < len(times) - 1:
            nx, ny = values[idx + 1]
            keyframes.append(
                {
                    "t": t,
                    "s": [float(x), float(y), 0.0],
                    "e": [float(nx), float(ny), 0.0],
                    "i": {"x": [0.42, 0.42, 0.42], "y": [0.0, 0.0, 0.0]},
                    "o": {"x": [0.58, 0.58, 0.58], "y": [1.0, 1.0, 1.0]},
                }
            )
        else:
            keyframes.append({"t": t, "s": [float(x), float(y), 0.0]})
    return {"a": 1, "k": keyframes}


def build_transform(effect_id: str) -> Dict[str, Any]:
    cx = CANVAS_SIZE / 2.0
    cy = CANVAS_SIZE / 2.0
    amp = CANVAS_SIZE * 0.085

    anchor = {"a": 0, "k": [0.0, 0.0, 0.0]}
    position = kf_vec2([0], [(cx, cy)])
    scale = kf_vec2([0], [(100.0, 100.0)])
    rotation = kf_scalar([0], [0.0])
    opacity = kf_scalar([0], [100.0])

    if effect_id == "bounce":
        position = kf_vec2(
            [0, 18, 36, 54, 72, 96, 120],
            [
                (cx, cy),
                (cx, cy - amp * 1.15),
                (cx, cy),
                (cx, cy - amp * 0.55),
                (cx, cy),
                (cx, cy - amp * 0.2),
                (cx, cy),
            ],
        )
        scale = kf_vec2(
            [0, 10, 26, 36, 46, 64, 72, 120],
            [
                (104.0, 95.0),
                (95.0, 106.0),
                (100.0, 100.0),
                (103.0, 96.0),
                (98.0, 103.0),
                (100.0, 100.0),
                (102.0, 98.0),
                (104.0, 95.0),
            ],
        )
    elif effect_id == "pulse":
        scale = kf_vec2(
            [0, 30, 60, 90, 120],
            [(100.0, 100.0), (112.0, 112.0), (100.0, 100.0), (112.0, 112.0), (100.0, 100.0)],
        )
    elif effect_id == "jelly":
        scale = kf_vec2(
            [0, 20, 40, 60, 80, 100, 120],
            [
                (100.0, 100.0),
                (114.0, 88.0),
                (90.0, 112.0),
                (107.0, 94.0),
                (96.0, 105.0),
                (102.0, 98.0),
                (100.0, 100.0),
            ],
        )
    elif effect_id == "pendulum":
        rotation = kf_scalar([0, 30, 60, 90, 120], [0.0, 14.0, 0.0, -14.0, 0.0])
    elif effect_id == "spin":
        rotation = kf_scalar([0, 120], [0.0, 360.0])
    elif effect_id == "shake":
        d = CANVAS_SIZE * 0.032
        position = kf_vec2(
            [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120],
            [
                (cx, cy),
                (cx - d, cy),
                (cx + d, cy),
                (cx - d, cy),
                (cx + d, cy),
                (cx - d * 0.7, cy),
                (cx + d * 0.7, cy),
                (cx - d * 0.4, cy),
                (cx + d * 0.4, cy),
                (cx, cy),
                (cx, cy),
                (cx, cy),
                (cx, cy),
            ],
        )
    elif effect_id == "float":
        position = kf_vec2(
            [0, 30, 60, 90, 120],
            [(cx, cy), (cx, cy - amp * 0.7), (cx, cy), (cx, cy + amp * 0.5), (cx, cy)],
        )
    elif effect_id == "heartbeat":
        scale = kf_vec2(
            [0, 12, 24, 36, 55, 120],
            [
                (100.0, 100.0),
                (116.0, 116.0),
                (102.0, 102.0),
                (114.0, 114.0),
                (100.0, 100.0),
                (100.0, 100.0),
            ],
        )
    elif effect_id == "swing":
        rotation = kf_scalar([0, 24, 48, 72, 96, 120], [0.0, 12.0, -10.0, 7.0, -4.0, 0.0])
    elif effect_id == "tada":
        scale = kf_vec2(
            [0, 15, 30, 45, 60, 75, 90, 120],
            [
                (100.0, 100.0),
                (92.0, 92.0),
                (112.0, 112.0),
                (112.0, 112.0),
                (112.0, 112.0),
                (112.0, 112.0),
                (100.0, 100.0),
                (100.0, 100.0),
            ],
        )
        rotation = kf_scalar(
            [0, 15, 30, 42, 54, 66, 78, 90, 120],
            [0.0, -4.0, 5.0, -5.0, 5.0, -5.0, 4.0, 0.0, 0.0],
        )
    elif effect_id == "wobble":
        d = CANVAS_SIZE * 0.045
        position = kf_vec2(
            [0, 20, 40, 60, 80, 100, 120],
            [
                (cx, cy),
                (cx - d, cy),
                (cx + d * 0.85, cy),
                (cx - d * 0.65, cy),
                (cx + d * 0.45, cy),
                (cx - d * 0.2, cy),
                (cx, cy),
            ],
        )
        rotation = kf_scalar([0, 20, 40, 60, 80, 100, 120], [0.0, -7.0, 6.0, -4.5, 3.0, -1.5, 0.0])
    elif effect_id == "rubber":
        scale = kf_vec2(
            [0, 24, 36, 48, 64, 80, 120],
            [
                (100.0, 100.0),
                (118.0, 84.0),
                (86.0, 116.0),
                (110.0, 92.0),
                (96.0, 104.0),
                (100.0, 100.0),
                (100.0, 100.0),
            ],
        )
    elif effect_id == "flip_h":
        scale = kf_vec2(
            [0, 30, 60, 90, 120],
            [(100.0, 100.0), (15.0, 100.0), (-100.0, 100.0), (15.0, 100.0), (100.0, 100.0)],
        )
    elif effect_id == "flip_v":
        scale = kf_vec2(
            [0, 30, 60, 90, 120],
            [(100.0, 100.0), (100.0, 15.0), (100.0, -100.0), (100.0, 15.0), (100.0, 100.0)],
        )
    elif effect_id == "zoom_in":
        scale = kf_vec2(
            [0, 60, 120],
            [(88.0, 88.0), (114.0, 114.0), (88.0, 88.0)],
        )
    elif effect_id == "pop":
        scale = kf_vec2(
            [0, 20, 35, 95, 110, 120],
            [
                (20.0, 20.0),
                (112.0, 112.0),
                (100.0, 100.0),
                (100.0, 100.0),
                (106.0, 106.0),
                (20.0, 20.0),
            ],
        )
        opacity = kf_scalar([0, 12, 108, 120], [0.0, 100.0, 100.0, 0.0])
    elif effect_id == "orbit":
        r = CANVAS_SIZE * 0.045
        pts = []
        ts = []
        steps = 8
        for step in range(steps + 1):
            t = int(round(DURATION_FRAMES * step / steps))
            ang = 2.0 * math.pi * step / steps
            ts.append(t)
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        position = kf_vec2(ts, pts)
    elif effect_id == "wave":
        position = kf_vec2(
            [0, 30, 60, 90, 120],
            [
                (cx - amp * 0.5, cy),
                (cx, cy - amp * 0.5),
                (cx + amp * 0.5, cy),
                (cx, cy + amp * 0.5),
                (cx - amp * 0.5, cy),
            ],
        )
        rotation = kf_scalar([0, 30, 60, 90, 120], [-6.0, 0.0, 6.0, 0.0, -6.0])
    elif effect_id == "nod":
        position = kf_vec2(
            [0, 20, 40, 60, 80, 120],
            [
                (cx, cy),
                (cx, cy + amp * 0.65),
                (cx, cy),
                (cx, cy + amp * 0.65),
                (cx, cy),
                (cx, cy),
            ],
        )
        scale = kf_vec2(
            [0, 20, 40, 60, 80, 120],
            [
                (100.0, 100.0),
                (103.0, 95.0),
                (100.0, 100.0),
                (103.0, 95.0),
                (100.0, 100.0),
                (100.0, 100.0),
            ],
        )
    elif effect_id == "headshake":
        d = CANVAS_SIZE * 0.045
        position = kf_vec2(
            [0, 18, 36, 54, 72, 90, 120],
            [
                (cx, cy),
                (cx - d, cy),
                (cx + d, cy),
                (cx - d * 0.65, cy),
                (cx + d * 0.65, cy),
                (cx, cy),
                (cx, cy),
            ],
        )
    elif effect_id == "jello_v":
        scale = kf_vec2(
            [0, 24, 48, 72, 96, 120],
            [
                (100.0, 100.0),
                (88.0, 114.0),
                (110.0, 91.0),
                (94.0, 107.0),
                (103.0, 97.0),
                (100.0, 100.0),
            ],
        )
    elif effect_id == "flash":
        opacity = kf_scalar(
            [0, 15, 30, 45, 60, 75, 90, 120],
            [100.0, 25.0, 100.0, 25.0, 100.0, 25.0, 100.0, 100.0],
        )
    elif effect_id == "sway_x":
        position = kf_vec2(
            [0, 30, 60, 90, 120],
            [(cx, cy), (cx + amp * 0.85, cy), (cx, cy), (cx - amp * 0.85, cy), (cx, cy)],
        )
    elif effect_id == "sway_y":
        position = kf_vec2(
            [0, 30, 60, 90, 120],
            [(cx, cy), (cx, cy - amp * 0.85), (cx, cy), (cx, cy + amp * 0.85), (cx, cy)],
        )
    elif effect_id == "spin_pulse":
        rotation = kf_scalar([0, 120], [0.0, 360.0])
        scale = kf_vec2(
            [0, 30, 60, 90, 120],
            [(95.0, 95.0), (110.0, 110.0), (95.0, 95.0), (110.0, 110.0), (95.0, 95.0)],
        )
    elif effect_id == "vibrate":
        d = CANVAS_SIZE * 0.016
        ts = list(range(0, 121, 10))
        pts = []
        for idx, _ in enumerate(ts):
            if idx in (0, len(ts) - 1):
                pts.append((cx, cy))
            else:
                dx = d if idx % 2 == 0 else -d
                dy = d if (idx // 2) % 2 == 0 else -d
                pts.append((cx + dx, cy + dy))
        position = kf_vec2(ts, pts)
    elif effect_id == "tilt_left":
        rotation = kf_scalar([0, 35, 85, 120], [0.0, -14.0, -14.0, 0.0])
        scale = kf_vec2(
            [0, 35, 85, 120],
            [(100.0, 100.0), (106.0, 106.0), (106.0, 106.0), (100.0, 100.0)],
        )
    elif effect_id == "tilt_right":
        rotation = kf_scalar([0, 35, 85, 120], [0.0, 14.0, 14.0, 0.0])
        scale = kf_vec2(
            [0, 35, 85, 120],
            [(100.0, 100.0), (106.0, 106.0), (106.0, 106.0), (100.0, 100.0)],
        )
    elif effect_id == "breathe":
        scale = kf_vec2(
            [0, 60, 120],
            [(96.0, 96.0), (108.0, 108.0), (96.0, 96.0)],
        )
    elif effect_id == "disco":
        rotation = kf_scalar([0, 30, 60, 90, 120], [0.0, 12.0, -12.0, 12.0, 0.0])
        scale = kf_vec2(
            [0, 20, 40, 60, 80, 100, 120],
            [
                (100.0, 100.0),
                (112.0, 112.0),
                (94.0, 94.0),
                (112.0, 112.0),
                (94.0, 94.0),
                (112.0, 112.0),
                (100.0, 100.0),
            ],
        )

    return {
        "o": opacity,
        "r": rotation,
        "p": position,
        "a": anchor,
        "s": scale,
    }


def build_tgs_bytes(raw_image_bytes: bytes, effect_id: str) -> bytes:
    """
    Builds a 100% pure-vector TGS sticker ('ty': 4 shape layer, 'tgs': 1)
    by adaptively selecting the highest vector resolution that compresses under 60 KB.
    """
    grid_candidates = [110, 96, 84, 72, 64, 56, 48, 40, 32]
    transform = build_transform(effect_id)
    last_gzipped = b""

    for grid_dim in grid_candidates:
        shapes, _, _ = image_to_vector_shapes(raw_image_bytes, grid_dim)
        lottie_doc: Dict[str, Any] = {
            "tgs": 1,
            "v": "5.5.2",
            "fr": FPS,
            "ip": 0,
            "op": DURATION_FRAMES,
            "w": CANVAS_SIZE,
            "h": CANVAS_SIZE,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorArt",
                    "sr": 1,
                    "ks": transform,
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": DURATION_FRAMES,
                    "st": 0,
                    "bm": 0,
                }
            ],
            "markers": [],
        }

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        gz_buf = io.BytesIO()
        with gzip.GzipFile(fileobj=gz_buf, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(raw_json)
        last_gzipped = gz_buf.getvalue()

        if len(last_gzipped) <= MAX_TGS_BYTES:
            return last_gzipped

    return last_gzipped


def format_caption(effect_id: str, byte_len: int) -> str:
    eff = EFFECT_BY_ID.get(effect_id, EFFECTS[0])
    kb = byte_len / 1024.0
    lines = [
        f"✨ Эффект: <b>{eff['label']}</b>",
        f"📦 Размер файла: <code>{kb:.1f} КБ</code> (512×512, 60 FPS)",
        "",
        "Выберите другой эффект кнопками или напишите название в чат:",
    ]
    return "\n".join(lines)


async def send_animated_sticker_bundle(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    raw_bytes: bytes,
    effect_id: str,
    page: int = 0,
) -> None:
    tgs_bytes = await asyncio.to_thread(build_tgs_bytes, raw_bytes, effect_id)
    bio = io.BytesIO(tgs_bytes)
    bio.name = f"sticker_{effect_id}.tgs"

    await context.bot.send_sticker(chat_id=chat_id, sticker=bio)
    await context.bot.send_message(
        chat_id=chat_id,
        text=format_caption(effect_id, len(tgs_bytes)),
        parse_mode=ParseMode.HTML,
        reply_markup=build_keyboard(effect_id, page),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "👋 Привет! Отправь мне любую картинку (<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>), "
        "и я превращу её в живой анимированный <b>TGS-стикер</b> (512×512, 60 FPS) с выбором из 30 эффектов.",
        parse_mode=ParseMode.HTML,
    )


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message:
        return

    file_obj = None
    if message.photo:
        file_obj = await message.photo[-1].get_file()
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        fname = (message.document.file_name or "").lower()
        if fname.endswith(".tgs") or "tgsticker" in mime:
            await message.reply_text(
                "ℹ️ Это уже готовый файл <code>.tgs</code>. Чтобы сделать новую анимацию, "
                "пришлите исходную картинку в формате <b>PNG</b>, <b>JPG</b> или <b>WEBP</b>.",
                parse_mode=ParseMode.HTML,
            )
            return
        if mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
            file_obj = await message.document.get_file()
        else:
            await message.reply_text(
                "❌ Неподдерживаемый формат. Отправьте картинку в формате <b>PNG</b>, <b>JPG</b> или <b>WEBP</b>.",
                parse_mode=ParseMode.HTML,
            )
            return
    elif message.sticker:
        if message.sticker.is_animated:
            await message.reply_text(
                "ℹ️ Это анимированный TGS-стикер. Пришлите статичный стикер или картинку "
                "(<b>PNG</b>, <b>JPG</b>, <b>WEBP</b>), и я сделаю из неё анимацию!",
                parse_mode=ParseMode.HTML,
            )
            return
        if message.sticker.is_video:
            await message.reply_text(
                "❌ Видеостикеры WEBM не подходят. Пришлите картинку <b>PNG</b>, <b>JPG</b> или обычный стикер.",
                parse_mode=ParseMode.HTML,
            )
            return
        file_obj = await message.sticker.get_file()

    if not file_obj:
        return

    raw_bytes = bytes(await file_obj.download_as_bytearray())
    context.user_data["last_image"] = raw_bytes
    context.user_data["last_effect"] = "bounce"
    context.user_data["last_page"] = 0

    await send_animated_sticker_bundle(
        chat_id=message.chat_id,
        context=context,
        raw_bytes=raw_bytes,
        effect_id="bounce",
        page=0,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    if data == "noop":
        await query.answer()
        return

    parts = data.split(":")
    action = parts[0]

    if action == "page" and len(parts) == 3:
        selected_id = parts[1]
        page = int(parts[2])
        context.user_data["last_page"] = page
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=build_keyboard(selected_id, page))
        except Exception:
            pass
        return

    if action == "eff" and len(parts) == 3:
        effect_id = parts[1]
        page = int(parts[2])
        raw_bytes = context.user_data.get("last_image")
        if not raw_bytes:
            await query.answer("Сначала отправьте картинку в чат!", show_alert=True)
            return

        context.user_data["last_effect"] = effect_id
        context.user_data["last_page"] = page
        await query.answer("Создаю стикер...")

        try:
            await query.edit_message_reply_markup(reply_markup=build_keyboard(effect_id, page))
        except Exception:
            pass

        if query.message:
            await send_animated_sticker_bundle(
                chat_id=query.message.chat_id,
                context=context,
                raw_bytes=raw_bytes,
                effect_id=effect_id,
                page=page,
            )


async def handle_text_effect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.text:
        return

    raw_bytes = context.user_data.get("last_image")
    if not raw_bytes:
        await message.reply_text(
            "📸 Сначала отправьте мне картинку (<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>).",
            parse_mode=ParseMode.HTML,
        )
        return

    needle = message.text.strip().lower()
    matched_idx = None
    for idx, eff in enumerate(EFFECTS):
        clean_name = eff["label"].split(" ", 1)[-1].lower()
        if needle == eff["id"] or needle in clean_name or clean_name in needle:
            matched_idx = idx
            break

    if matched_idx is None:
        await message.reply_text(
            "🤔 Не нашёл такой эффект. Выберите вариант кнопками под стикером или напишите название (например: <i>Пульс</i>, <i>Желе</i>, <i>Вращение</i>).",
            parse_mode=ParseMode.HTML,
        )
        return

    eff = EFFECTS[matched_idx]
    page = matched_idx // PAGE_SIZE
    context.user_data["last_effect"] = eff["id"]
    context.user_data["last_page"] = page

    await send_animated_sticker_bundle(
        chat_id=message.chat_id,
        context=context,
        raw_bytes=raw_bytes,
        effect_id=eff["id"],
        page=page,
    )


def main() -> None:
    start_health_server()
    token = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN")
    if not token:
        raise RuntimeError("Missing BOT_TOKEN or TELEGRAM_TOKEN environment variable.")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL,
            handle_image,
        )
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_effect))

    logger.info("Bot polling started...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
