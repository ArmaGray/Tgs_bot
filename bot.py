import gzip
import io
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer


def ensure_pillow():
    try:
        import PIL  # noqa: F401
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "Pillow"])


ensure_pillow()

from PIL import Image, ImageOps  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("tgs_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

USER_IMAGES: dict[int, bytes] = {}
USER_ORIGINAL_SIZE: dict[int, tuple[int, int]] = {}

EFFECTS = [
    ("bounce", "🎾 Прыжок"),
    ("pulse", "💓 Пульс"),
    ("spin", "🌀 Вращение"),
    ("shake", "📳 Тряска"),
    ("swing", "🔔 Маятник"),
    ("float", "🎈 Парение"),
    ("zoom_in", "🔍 Приближение"),
    ("zoom_out", "🔭 Отдаление"),
    ("flip_h", "🪞 Отражение X"),
    ("flip_v", "🙃 Отражение Y"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("jello", "🍮 Желе"),
    ("rubber", "🩹 Резинка"),
    ("tada", "🎉 Та-дам!"),
    ("wobble", "🥴 Покачивание"),
    ("slide_up", "⬆️ Выезд снизу"),
    ("slide_down", "⬇️ Выезд сверху"),
    ("slide_left", "⬅️ Выезд справа"),
    ("slide_right", "➡️ Выезд слева"),
    ("fade_blink", "✨ Мерцание"),
    ("spiral", "🌪 Спираль"),
    ("wave", "🌊 Волна"),
    ("drop", "💧 Падение"),
    ("pop", "💥 Хлопок"),
    ("orbit", "🪐 Орбита"),
    ("pendulum", "🕰 Качели"),
    ("squash", "🥞 Сплющивание"),
    ("glitch", "📺 Глитч"),
    ("nod", "🙂 Кивок"),
    ("party", "🥳 Вечеринка"),
]
EFFECT_MAP = dict(EFFECTS)
PAGE_SIZE = 10


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health server started on port %s", port)


def tg_api(method: str, payload: dict | None = None, timeout: int = 35) -> dict:
    url = f"{API_BASE}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_download_file(file_id: str) -> bytes:
    info = tg_api("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    url = f"{FILE_BASE}/{file_path}"
    with urllib.request.urlopen(url, timeout=35) as resp:
        return resp.read()


def tg_send_document(chat_id: int, filename: str, file_bytes: bytes, caption: str = "", reply_markup: dict | None = None):
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    body = bytearray()

    def add_field(name: str, value: str):
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(value.encode("utf-8"))
        body.extend(b"\r\n")

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption)
        add_field("parse_mode", "HTML")
    if reply_markup:
        add_field("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode("utf-8")
    )
    body.extend(b"Content-Type: application/x-tgsticker\r\n\r\n")
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        f"{API_BASE}/sendDocument",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_effects_keyboard(page: int = 0) -> dict:
    total_pages = math.ceil(len(EFFECTS) / PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = EFFECTS[start : start + PAGE_SIZE]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff_id, eff_name in chunk[i : i + 2]:
            row.append({"text": eff_name, "callback_data": f"eff:{eff_id}:{page}"})
        rows.append(row)

    nav = []
    if page > 0:
        nav.append({"text": "◀️ Назад", "callback_data": f"page:{page - 1}"})
    nav.append({"text": f"{page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav.append({"text": "Вперёд ▶️", "callback_data": f"page:{page + 1}"})
    rows.append(nav)
    return {"inline_keyboard": rows}


def prepare_canvas_image(raw_bytes: bytes) -> tuple[Image.Image, tuple[int, int]]:
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img).convert("RGBA")
    orig_size = img.size

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    w, h = img.size
    if w == 0 or h == 0:
        img = Image.new("RGBA", (64, 64), (255, 255, 255, 255))
        w, h = 64, 64

    max_side = 440
    scale = min(max_side / w, max_side / h)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    offset = ((512 - new_w) // 2, (512 - new_h) // 2)
    canvas.paste(resized, offset, resized)
    return canvas, orig_size


def image_to_vector_shapes(canvas: Image.Image, grid_size: int = 44, color_step: int = 24) -> list[dict]:
    small = canvas.resize((grid_size, grid_size), Image.Resampling.BILINEAR)
    pixels = small.load()
    cell = 512.0 / grid_size

    buckets: dict[tuple[int, int, int, int], list[tuple[float, float, float, float]]] = {}

    for y in range(grid_size):
        x = 0
        while x < grid_size:
            r, g, b, a = pixels[x, y]
            if a < 48:
                x += 1
                continue

            qr = min(255, (r // color_step) * color_step + color_step // 2)
            qg = min(255, (g // color_step) * color_step + color_step // 2)
            qb = min(255, (b // color_step) * color_step + color_step // 2)
            qa = 255 if a >= 210 else (a // 32) * 32
            key = (qr, qg, qb, qa)

            run_end = x + 1
            while run_end < grid_size:
                nr, ng, nb, na = pixels[run_end, y]
                if na < 48:
                    break
                nqr = min(255, (nr // color_step) * color_step + color_step // 2)
                nqg = min(255, (ng // color_step) * color_step + color_step // 2)
                nqb = min(255, (nb // color_step) * color_step + color_step // 2)
                nqa = 255 if na >= 210 else (na // 32) * 32
                if (nqr, nqg, nqb, nqa) != key:
                    break
                run_end += 1

            rw = (run_end - x) * cell + 0.35
            rh = cell + 0.35
            cx = (x + (run_end - x) * 0.5) * cell - 256.0
            cy = (y + 0.5) * cell - 256.0
            buckets.setdefault(key, []).append((round(cx, 2), round(cy, 2), round(rw, 2), round(rh, 2)))
            x = run_end

    shapes = []
    for idx, ((r, g, b, a), rects) in enumerate(buckets.items()):
        items = []
        for cx, cy, rw, rh in rects:
            items.append(
                {
                    "ty": "rc",
                    "d": 1,
                    "s": {"a": 0, "k": [rw, rh]},
                    "p": {"a": 0, "k": [cx, cy]},
                    "r": {"a": 0, "k": 0},
                }
            )
        items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": round((a / 255.0) * 100.0, 1)},
                "r": 1,
                "bm": 0,
            }
        )
        items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shapes.append({"ty": "gr", "nm": f"g{idx}", "it": items})
    return shapes


def build_smooth_keyframes(frames_values: list[tuple[int, float | list[float]]], linear: bool = False) -> list[dict]:
    kfs = []
    n = len(frames_values)
    for i, (t, val) in enumerate(frames_values):
        is_vec = isinstance(val, list)
        dim = len(val) if is_vec else 1
        if i == n - 1:
            kfs.append({"t": t, "s": val if is_vec else [val]})
        else:
            if linear:
                o = {"x": [0.0] * dim, "y": [0.0] * dim}
                it = {"x": [1.0] * dim, "y": [1.0] * dim}
            else:
                o = {"x": [0.42] * dim, "y": [0.0] * dim}
                it = {"x": [0.58] * dim, "y": [1.0] * dim}
            kfs.append(
                {
                    "t": t,
                    "s": val if is_vec else [val],
                    "o": o,
                    "i": it,
                }
            )
    return kfs


def get_effect_transform(effect_id: str) -> dict:
    # 60 FPS, 180 frames = 3.0 seconds seamless loop
    pos = {"a": 0, "k": [256, 256, 0]}
    scale = {"a": 0, "k": [100, 100, 100]}
    rot = {"a": 0, "k": 0}
    opac = {"a": 0, "k": 100}

    if effect_id == "bounce":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [256, 256, 0]),
                    (30, [256, 175, 0]),
                    (60, [256, 256, 0]),
                    (90, [256, 200, 0]),
                    (120, [256, 256, 0]),
                    (150, [256, 228, 0]),
                    (180, [256, 256, 0]),
                ]
            ),
        }
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (30, [94, 108, 100]),
                    (60, [110, 88, 100]),
                    (90, [96, 105, 100]),
                    (120, [106, 93, 100]),
                    (150, [98, 102, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
    elif effect_id == "pulse":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (45, [116, 116, 100]),
                    (90, [94, 94, 100]),
                    (135, [116, 116, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
    elif effect_id == "spin":
        rot = {"a": 1, "k": build_smooth_keyframes([(0, 0), (180, 360)], linear=True)}
    elif effect_id == "shake":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [256, 256, 0]),
                    (20, [232, 256, 0]),
                    (45, [280, 256, 0]),
                    (70, [236, 256, 0]),
                    (95, [276, 256, 0]),
                    (120, [242, 256, 0]),
                    (150, [270, 256, 0]),
                    (180, [256, 256, 0]),
                ]
            ),
        }
    elif effect_id == "swing":
        rot = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, 0), (30, 16), (75, -14), (120, 10), (155, -6), (180, 0)]
            ),
        }
    elif effect_id == "float":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [256, 256, 0]), (45, [256, 224, 0]), (135, [256, 288, 0]), (180, [256, 256, 0])]
            ),
        }
    elif effect_id == "zoom_in":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [75, 75, 100]), (90, [122, 122, 100]), (180, [75, 75, 100])]),
        }
    elif effect_id == "zoom_out":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [122, 122, 100]), (90, [75, 75, 100]), (180, [122, 122, 100])]),
        }
    elif effect_id == "flip_h":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [100, 100, 100]), (90, [-100, 100, 100]), (180, [100, 100, 100])]
            ),
        }
    elif effect_id == "flip_v":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [100, 100, 100]), (90, [100, -100, 100]), (180, [100, 100, 100])]
            ),
        }
    elif effect_id == "heartbeat":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (24, [122, 122, 100]),
                    (48, [96, 96, 100]),
                    (72, [118, 118, 100]),
                    (110, [100, 100, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
    elif effect_id == "jello":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (35, [122, 78, 100]),
                    (70, [82, 118, 100]),
                    (105, [112, 88, 100]),
                    (140, [94, 106, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
    elif effect_id == "rubber":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (40, [126, 74, 100]),
                    (85, [80, 120, 100]),
                    (130, [110, 90, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
    elif effect_id == "tada":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [100, 100, 100]),
                    (30, [88, 88, 100]),
                    (75, [116, 116, 100]),
                    (135, [116, 116, 100]),
                    (180, [100, 100, 100]),
                ]
            ),
        }
        rot = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, 0), (30, -8), (60, 8), (90, -8), (120, 8), (150, -4), (180, 0)]
            ),
        }
    elif effect_id == "wobble":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [256, 256, 0]), (45, [224, 256, 0]), (135, [288, 256, 0]), (180, [256, 256, 0])]
            ),
        }
        rot = {
            "a": 1,
            "k": build_smooth_keyframes([(0, 0), (45, -10), (135, 10), (180, 0)]),
        }
    elif effect_id == "slide_up":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [256, 360, 0]), (70, [256, 256, 0]), (140, [256, 256, 0]), (180, [256, 360, 0])]),
        }
        opac = {"a": 1, "k": build_smooth_keyframes([(0, 0), (50, 100), (140, 100), (180, 0)])}
    elif effect_id == "slide_down":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [256, 152, 0]), (70, [256, 256, 0]), (140, [256, 256, 0]), (180, [256, 152, 0])]),
        }
        opac = {"a": 1, "k": build_smooth_keyframes([(0, 0), (50, 100), (140, 100), (180, 0)])}
    elif effect_id == "slide_left":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [360, 256, 0]), (70, [256, 256, 0]), (140, [256, 256, 0]), (180, [360, 256, 0])]),
        }
        opac = {"a": 1, "k": build_smooth_keyframes([(0, 0), (50, 100), (140, 100), (180, 0)])}
    elif effect_id == "slide_right":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [152, 256, 0]), (70, [256, 256, 0]), (140, [256, 256, 0]), (180, [152, 256, 0])]),
        }
        opac = {"a": 1, "k": build_smooth_keyframes([(0, 0), (50, 100), (140, 100), (180, 0)])}
    elif effect_id == "fade_blink":
        opac = {
            "a": 1,
            "k": build_smooth_keyframes([(0, 100), (45, 25), (90, 100), (135, 25), (180, 100)]),
        }
    elif effect_id == "spiral":
        rot = {"a": 1, "k": build_smooth_keyframes([(0, 0), (180, 360)], linear=True)}
        scale = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [65, 65, 100]), (90, [115, 115, 100]), (180, [65, 65, 100])]),
        }
    elif effect_id == "wave":
        pts = []
        for step in range(13):
            f = step * 15
            ang = (step / 12.0) * 2.0 * math.pi
            pts.append((f, [round(256 + 26 * math.sin(ang), 2), round(256 + 18 * math.cos(ang), 2), 0]))
        pos = {"a": 1, "k": build_smooth_keyframes(pts, linear=True)}
    elif effect_id == "drop":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [256, 150, 0]), (65, [256, 256, 0]), (95, [256, 232, 0]), (125, [256, 256, 0]), (180, [256, 150, 0])]
            ),
        }
    elif effect_id == "pop":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [40, 40, 100]), (55, [118, 118, 100]), (90, [100, 100, 100]), (145, [100, 100, 100]), (180, [40, 40, 100])]
            ),
        }
    elif effect_id == "orbit":
        pts = []
        for step in range(17):
            f = int(round((step / 16.0) * 180))
            ang = (step / 16.0) * 2.0 * math.pi
            pts.append((f, [round(256 + 34 * math.cos(ang), 2), round(256 + 34 * math.sin(ang), 2), 0]))
        pos = {"a": 1, "k": build_smooth_keyframes(pts, linear=True)}
    elif effect_id == "pendulum":
        rot = {
            "a": 1,
            "k": build_smooth_keyframes([(0, -18), (90, 18), (180, -18)]),
        }
    elif effect_id == "squash":
        scale = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [100, 100, 100]), (50, [128, 72, 100]), (110, [84, 116, 100]), (180, [100, 100, 100])]
            ),
        }
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [256, 256, 0]), (50, [256, 290, 0]), (110, [256, 236, 0]), (180, [256, 256, 0])]
            ),
        }
    elif effect_id == "glitch":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [
                    (0, [256, 256, 0]),
                    (25, [274, 248, 0]),
                    (50, [238, 264, 0]),
                    (80, [268, 252, 0]),
                    (110, [244, 260, 0]),
                    (145, [262, 254, 0]),
                    (180, [256, 256, 0]),
                ]
            ),
        }
    elif effect_id == "nod":
        pos = {
            "a": 1,
            "k": build_smooth_keyframes(
                [(0, [256, 256, 0]), (35, [256, 282, 0]), (70, [256, 256, 0]), (105, [256, 282, 0]), (140, [256, 256, 0]), (180, [256, 256, 0])]
            ),
        }
        rot = {
            "a": 1,
            "k": build_smooth_keyframes([(0, 0), (35, 7), (70, 0), (105, 7), (140, 0), (180, 0)]),
        }
    elif effect_id == "party":
        rot = {
            "a": 1,
            "k": build_smooth_keyframes([(0, -12), (45, 12), (90, -12), (135, 12), (180, -12)]),
        }
        scale = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [94, 94, 100]), (45, [114, 114, 100]), (90, [94, 94, 100]), (135, [114, 114, 100]), (180, [94, 94, 100])]),
        }
        pos = {
            "a": 1,
            "k": build_smooth_keyframes([(0, [256, 264, 0]), (45, [256, 232, 0]), (90, [256, 264, 0]), (135, [256, 232, 0]), (180, [256, 264, 0])]),
        }

    return {
        "o": opac,
        "r": rot,
        "p": pos,
        "a": {"a": 0, "k": [0, 0, 0]},
        "s": scale,
    }


def generate_tgs(raw_bytes: bytes, effect_id: str) -> bytes:
    canvas, _ = prepare_canvas_image(raw_bytes)
    ks = get_effect_transform(effect_id)

    for grid_size, color_step in [(48, 20), (40, 28), (32, 36), (26, 48)]:
        shapes = image_to_vector_shapes(canvas, grid_size=grid_size, color_step=color_step)
        lottie_doc = {
            "tgs": 1,
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 180,
            "w": 512,
            "h": 512,
            "nm": f"sticker_{effect_id}",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "StickerVector",
                    "sr": 1,
                    "ks": ks,
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": 180,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(gz_bytes) <= 60 * 1024:
            return gz_bytes

    return gz_bytes


def handle_message(msg: dict):
    chat_id = msg["chat"]["id"]
    user_id = msg["from"]["id"]
    text = msg.get("text", "")

    if text.startswith("/start"):
        tg_api(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    "👋 <b>Привет! Я превращаю любую картинку в плавный анимированный .TGS стикер (60 FPS).</b>\n\n"
                    "📸 Просто отправь мне <b>фото</b> или <b>PNG/WebP файлом</b> (лучше без фона), "
                    "и выбери один из <b>30 эффектов</b>!"
                ),
                "parse_mode": "HTML",
            },
        )
        return

    file_id = None
    if "photo" in msg and msg["photo"]:
        file_id = msg["photo"][-1]["file_id"]
    elif "document" in msg:
        mime = msg["document"].get("mime_type", "")
        if mime.startswith("image/"):
            file_id = msg["document"]["file_id"]
    elif "sticker" in msg:
        if not msg["sticker"].get("is_animated") and not msg["sticker"].get("is_video"):
            file_id = msg["sticker"]["file_id"]

    if file_id:
        tg_api("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        raw_bytes = tg_download_file(file_id)
        _, orig_size = prepare_canvas_image(raw_bytes)
        USER_IMAGES[user_id] = raw_bytes
        USER_ORIGINAL_SIZE[user_id] = orig_size
        tg_api(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"🖼 Картинка получена (<code>{orig_size[0]}×{orig_size[1]}</code>).\n"
                    "Выбери эффект анимации (<b>60 FPS</b>):"
                ),
                "parse_mode": "HTML",
                "reply_markup": build_effects_keyboard(0),
            },
        )
    else:
        tg_api(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "📸 Отправь изображение (фото, PNG или WebP), чтобы создать анимированный .TGS стикер.",
            },
        )


def handle_callback(cb: dict):
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    data = cb.get("data", "")

    if data == "noop":
        tg_api("answerCallbackQuery", {"callback_query_id": cb_id})
        return

    if data.startswith("page:"):
        page = int(data.split(":", 1)[1])
        tg_api("answerCallbackQuery", {"callback_query_id": cb_id})
        if chat_id and message_id:
            tg_api(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": build_effects_keyboard(page),
                },
            )
        return

    if data.startswith("eff:"):
        parts = data.split(":")
        eff_id = parts[1]
        page = int(parts[2]) if len(parts) > 2 else 0

        if user_id not in USER_IMAGES:
            tg_api(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": "Сначала отправь картинку!",
                    "show_alert": True,
                },
            )
            return

        eff_name = EFFECT_MAP.get(eff_id, eff_id)
        tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Генерирую: {eff_name}..."})
        tg_api("sendChatAction", {"chat_id": chat_id, "action": "upload_document"})

        tgs_bytes = generate_tgs(USER_IMAGES[user_id], eff_id)
        size_kb = round(len(tgs_bytes) / 1024, 1)
        tg_send_document(
            chat_id=chat_id,
            filename=f"sticker_{eff_id}.tgs",
            file_bytes=tgs_bytes,
            caption=f"✨ <b>Готово!</b> Эффект: <b>{eff_name}</b> (60 FPS, {size_kb} КБ)",
            reply_markup=build_effects_keyboard(page),
        )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN!")

    start_health_server()
    tg_api("deleteWebhook", {"drop_pending_updates": False})
    logger.info("Bot polling started (zero external Telegram framework dependencies).")

    offset = 0
    while True:
        try:
            res = tg_api("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as inner_err:
                    logger.exception("Error processing update: %s", inner_err)
        except Exception as poll_err:
            logger.warning("Polling error: %s", poll_err)
            time.sleep(2)


if __name__ == "__main__":
    main()
