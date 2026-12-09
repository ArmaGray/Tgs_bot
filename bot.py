import os
import io
import sys
import json
import gzip
import time
import math
import uuid
import random
import hashlib
import subprocess
import threading
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler


def ensure_deps():
    try:
        import PIL  # noqa: F401
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "Pillow"])
    try:
        import cairosvg  # noqa: F401
    except ImportError:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "cairosvg"])
        except Exception:
            pass


ensure_deps()
from PIL import Image

try:
    import cairosvg
    HAS_CAIROSVG = True
except Exception:
    cairosvg = None
    HAS_CAIROSVG = False

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "10000"))
MAX_TGS_BYTES = 60 * 1024  # 60 KB strict Telegram limit

# Белый список пользователей (приватный доступ)
DEFAULT_ALLOWED_IDS = {473133388, 6829293240}
env_allowed = os.environ.get("ALLOWED_USERS", "").strip()
if env_allowed:
    for part in env_allowed.split(","):
        part = part.strip()
        if part.isdigit():
            DEFAULT_ALLOWED_IDS.add(int(part))

ALLOWED_USERS = DEFAULT_ALLOWED_IDS

USER_IMAGES = {}
USER_MODES = {}
USER_PAGE = {}
VECTOR_CACHE = {}


def is_authorized(user_id):
    return user_id in ALLOWED_USERS


# ---------------------------------------------------------
# 1. RENDER HEALTHCHECK SERVER (INSTANT STARTUP)
# ---------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        svg_flag = "ON" if HAS_CAIROSVG else "OFF"
        msg = f"OK - Private Vector Lottie TGS Bot Running (50 Effects, SVG:{svg_flag})".encode("utf-8")
        self.wfile.write(msg)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()


# ---------------------------------------------------------
# 2. TELEGRAM BOT API CLIENT (ZERO EXTERNAL DEPENDENCIES)
# ---------------------------------------------------------
def tg_request(method, data=None, files=None, retries=2):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    last_err = None

    for attempt in range(retries + 1):
        try:
            if files:
                boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
                body = bytearray()
                if data:
                    for k, v in data.items():
                        if v is None:
                            continue
                        val_str = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                        body.extend(f"--{boundary}\r\n".encode("utf-8"))
                        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
                        body.extend(f"{val_str}\r\n".encode("utf-8"))
                for k, (filename, file_bytes, content_type) in files.items():
                    body.extend(f"--{boundary}\r\n".encode("utf-8"))
                    body.extend(
                        f'Content-Disposition: form-data; name="{k}"; filename="{filename}"\r\n'.encode("utf-8")
                    )
                    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
                    body.extend(file_bytes)
                    body.extend(b"\r\n")
                body.extend(f"--{boundary}--\r\n".encode("utf-8"))
                req = urllib.request.Request(
                    url,
                    data=bytes(body),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                )
            else:
                payload = json.dumps(data or {}).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                )
            with urllib.request.urlopen(req, timeout=35) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {e.code} on {method}: {err_body}")
            if e.code in (400, 401, 403, 404):
                raise last_err
            time.sleep(0.8 * (attempt + 1))
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (attempt + 1))

    raise last_err


def safe_answer_callback(cb_id, text=None, show_alert=False):
    try:
        payload = {"callback_query_id": cb_id}
        if text:
            payload["text"] = text[:190]
        if show_alert:
            payload["show_alert"] = True
        tg_request("answerCallbackQuery", payload, retries=0)
    except Exception:
        pass


def tg_download_file(file_id):
    info = tg_request("getFile", {"file_id": file_id})
    if not info.get("ok"):
        raise RuntimeError(f"getFile failed: {info}")
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(dl_url, timeout=35) as resp:
        return resp.read()


def normalize_input_image(raw_bytes, filename="", mime_type=""):
    fname_low = (filename or "").lower()
    mime_low = (mime_type or "").lower()
    head = raw_bytes[:512].lstrip().lower()
    is_svg = (
        fname_low.endswith(".svg")
        or "svg" in mime_low
        or head.startswith(b"<svg")
        or (head.startswith(b"<?xml") and b"<svg" in head)
    )
    if is_svg:
        if not HAS_CAIROSVG:
            raise RuntimeError("Библиотека cairosvg не установлена. Добавьте cairosvg в requirements.txt.")
        return cairosvg.svg2png(bytestring=raw_bytes, output_width=512, output_height=512)
    return raw_bytes


# ---------------------------------------------------------
# 3. HIGH-QUALITY VECTOR TRACER (MARCHING SQUARES + RDP + BEZIER)
# ---------------------------------------------------------
def rdp_simplify(points, epsilon):
    if len(points) < 3:
        return points
    sx, sy = points[0]
    ex, ey = points[-1]
    dx = ex - sx
    dy = ey - sy
    seg_len_sq = dx * dx + dy * dy
    max_dist_sq = -1.0
    index = 0
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if seg_len_sq == 0.0:
            dist_sq = (px - sx) ** 2 + (py - sy) ** 2
        else:
            t = ((px - sx) * dx + (py - sy) * dy) / seg_len_sq
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            proj_x = sx + t * dx
            proj_y = sy + t * dy
            dist_sq = (px - proj_x) ** 2 + (py - proj_y) ** 2
        if dist_sq > max_dist_sq:
            max_dist_sq = dist_sq
            index = i
    if max_dist_sq > epsilon * epsilon:
        left = rdp_simplify(points[: index + 1], epsilon)
        right = rdp_simplify(points[index:], epsilon)
        return left[:-1] + right
    return [points[0], points[-1]]


def chaikin_smooth(pts, iterations=1):
    n = len(pts)
    if n < 3 or iterations <= 0:
        return pts
    cur = pts
    for _ in range(iterations):
        nxt = []
        m = len(cur)
        for i in range(m):
            p0 = cur[i]
            p1 = cur[(i + 1) % m]
            nxt.append((0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]))
            nxt.append((0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]))
        cur = nxt
    return cur


def trace_binary_contours(mask_grid, w, h):
    padded = [[0] * (w + 2) for _ in range(h + 2)]
    for y in range(h):
        row = mask_grid[y]
        prow = padded[y + 1]
        for x in range(w):
            if row[x]:
                prow[x + 1] = 1

    adj = {}

    def add_seg(x1, y1, x2, y2):
        adj.setdefault((x1, y1), []).append((x2, y2))

    for y in range(h + 1):
        r0 = padded[y]
        r1 = padded[y + 1]
        y2 = y * 2
        for x in range(w + 1):
            tl = r0[x]
            tr = r0[x + 1]
            br = r1[x + 1]
            bl = r1[x]
            code = (tl << 3) | (tr << 2) | (br << 1) | bl
            if code == 0 or code == 15:
                continue
            x2 = x * 2
            top = (x2 + 1, y2)
            right = (x2 + 2, y2 + 1)
            bottom = (x2 + 1, y2 + 2)
            left = (x2, y2 + 1)

            if code == 1:
                add_seg(left, bottom)
            elif code == 2:
                add_seg(bottom, right)
            elif code == 3:
                add_seg(left, right)
            elif code == 4:
                add_seg(right, top)
            elif code == 5:
                add_seg(left, top)
                add_seg(right, bottom)
            elif code == 6:
                add_seg(bottom, top)
            elif code == 7:
                add_seg(left, top)
            elif code == 8:
                add_seg(top, left)
            elif code == 9:
                add_seg(top, bottom)
            elif code == 10:
                add_seg(top, right)
                add_seg(bottom, left)
            elif code == 11:
                add_seg(top, right)
            elif code == 12:
                add_seg(right, left)
            elif code == 13:
                add_seg(right, bottom)
            elif code == 14:
                add_seg(bottom, left)

    loops = []
    for start in list(adj.keys()):
        while adj.get(start):
            curr = start
            loop = []
            guard = 0
            while guard < 100000:
                guard += 1
                nxts = adj.get(curr)
                if not nxts:
                    break
                nxt = nxts.pop()
                loop.append(((curr[0] - 2) * 0.5, (curr[1] - 2) * 0.5))
                curr = nxt
                if curr == start:
                    break
            if len(loop) >= 4:
                loops.append(loop)
    return loops


def polygon_area(pts):
    area = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def build_bezier_path_data(pts, scale_x, scale_y, offset_x, offset_y, smooth_curve=True):
    n = len(pts)
    v = []
    i_tan = []
    o_tan = []
    for idx in range(n):
        px, py = pts[idx]
        vx = round(px * scale_x + offset_x, 2)
        vy = round(py * scale_y + offset_y, 2)
        v.append([vx, vy])
        if smooth_curve and n >= 4:
            prev_p = pts[(idx - 1) % n]
            next_p = pts[(idx + 1) % n]
            tx = (next_p[0] - prev_p[0]) * scale_x * 0.18
            ty = (next_p[1] - prev_p[1]) * scale_y * 0.18
            i_tan.append([round(-tx, 2), round(-ty, 2)])
            o_tan.append([round(tx, 2), round(ty, 2)])
        else:
            i_tan.append([0, 0])
            o_tan.append([0, 0])
    return {"c": True, "v": v, "i": i_tan, "o": o_tan}


def vectorize_image_to_lottie_shapes(img_bytes, n_colors=12, grid_size=160, epsilon=0.65, smooth_iters=1):
    im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")

    alpha = im.split()[3]
    bbox = alpha.point(lambda a: 255 if a > 24 else 0).getbbox()
    if bbox:
        im = im.crop(bbox)

    w0, h0 = im.size
    if w0 <= 0 or h0 <= 0:
        im = Image.new("RGBA", (64, 64), (255, 100, 100, 255))
        w0, h0 = 64, 64

    target_max = 450.0
    ratio = min(target_max / w0, target_max / h0)
    disp_w = w0 * ratio
    disp_h = h0 * ratio
    offset_x = (512.0 - disp_w) * 0.5
    offset_y = (512.0 - disp_h) * 0.5

    trace_scale = min(grid_size / w0, grid_size / h0)
    tw = max(16, int(round(w0 * trace_scale)))
    th = max(16, int(round(h0 * trace_scale)))
    small = im.resize((tw, th), Image.Resampling.LANCZOS)

    rgba_pixels = list(small.getdata())
    opaque_rgb = [(r, g, b) for (r, g, b, a) in rgba_pixels if a >= 96]
    if not opaque_rgb:
        opaque_rgb = [(255, 255, 255)]

    actual_colors = max(1, min(n_colors, len(set(opaque_rgb))))
    sample_img = Image.new("RGB", (len(opaque_rgb), 1))
    sample_img.putdata(opaque_rgb)
    pal_img = sample_img.quantize(colors=actual_colors, method=Image.Quantize.MEDIANCUT)
    raw_pal = pal_img.getpalette()[: actual_colors * 3]
    palette = []
    for i in range(0, len(raw_pal), 3):
        palette.append((raw_pal[i], raw_pal[i + 1], raw_pal[i + 2]))
    if not palette:
        palette = [(255, 255, 255)]

    label_grid = [[-1] * tw for _ in range(th)]
    color_counts = [0] * len(palette)
    for idx, (r, g, b, a) in enumerate(rgba_pixels):
        if a < 96:
            continue
        best_c = 0
        best_d = 10**9
        for ci, (pr, pg, pb) in enumerate(palette):
            d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
            if d < best_d:
                best_d = d
                best_c = ci
        y = idx // tw
        x = idx % tw
        label_grid[y][x] = best_c
        color_counts[best_c] += 1

    color_order = sorted(
        [ci for ci in range(len(palette)) if color_counts[ci] > 0],
        key=lambda ci: color_counts[ci],
        reverse=True,
    )

    sx = disp_w / tw
    sy = disp_h / th
    smooth_curve = smooth_iters > 0

    shape_groups = []
    sil_mask = [[1 if label_grid[y][x] != -1 else 0 for x in range(tw)] for y in range(th)]
    sil_loops = trace_binary_contours(sil_mask, tw, th)
    sil_paths = []
    for loop in sil_loops:
        if polygon_area(loop) < 2.0:
            continue
        simp = rdp_simplify(loop + [loop[0]], epsilon)[:-1]
        if len(simp) < 3:
            continue
        if smooth_iters > 0:
            simp = chaikin_smooth(simp, smooth_iters)
            simp = rdp_simplify(simp + [simp[0]], epsilon * 0.45)[:-1]
        if len(simp) >= 3:
            sil_paths.append(build_bezier_path_data(simp, sx, sy, offset_x, offset_y, smooth_curve))

    if sil_paths and color_order:
        base_r, base_g, base_b = palette[color_order[0]]
        sil_items = [{"ty": "sh", "d": 1, "ks": {"a": 0, "k": p}} for p in sil_paths]
        sil_items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(base_r / 255.0, 3), round(base_g / 255.0, 3), round(base_b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
            }
        )
        sil_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shape_groups.append({"ty": "gr", "it": sil_items, "nm": "base"})

    for ci in color_order:
        mask = [[1 if label_grid[y][x] == ci else 0 for x in range(tw)] for y in range(th)]
        loops = trace_binary_contours(mask, tw, th)
        paths = []
        for loop in loops:
            if polygon_area(loop) < 1.8:
                continue
            simp = rdp_simplify(loop + [loop[0]], epsilon)[:-1]
            if len(simp) < 3:
                continue
            if smooth_iters > 0:
                simp = chaikin_smooth(simp, smooth_iters)
                simp = rdp_simplify(simp + [simp[0]], epsilon * 0.45)[:-1]
            if len(simp) >= 3:
                paths.append(build_bezier_path_data(simp, sx, sy, offset_x, offset_y, smooth_curve))
        if not paths:
            continue
        r, g, b = palette[ci]
        items = [{"ty": "sh", "d": 1, "ks": {"a": 0, "k": p}} for p in paths]
        items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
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
        shape_groups.append({"ty": "gr", "it": items, "nm": f"c_{ci}"})

    return shape_groups


# ---------------------------------------------------------
# 4. 50 SMOOTH 60 FPS LOTTIE ANIMATION PRESETS (BEZIER)
# ---------------------------------------------------------
EFFECTS = [
    # Страница 1 (1-10): Пульсации и дыхание
    ("pulse", "💓 Пульс"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("double_beat", "💗 Двойной стук"),
    ("breathe", "🌬️ Дыхание"),
    ("deep_breathe", "🧘 Глубокий вдох"),
    ("zoom_in", "🔍 Наезд"),
    ("zoom_out", "🔭 Отдаление"),
    ("pop_in", "💥 Поп-ап"),
    ("elastic_pop", "🫧 Упругий поп"),
    ("throb", "🔥 Сильный ритм"),

    # Страница 2 (11-20): Прыжки, парение и физика
    ("float", "🎈 Парение"),
    ("hover_soft", "☁️ Лёгкое облако"),
    ("bounce", "🏀 Прыжок"),
    ("high_jump", "🦘 Высокий прыжок"),
    ("double_hop", "🐇 Двойной скок"),
    ("drop_bounce", "⬇️ Падение с отскоком"),
    ("jelly", "🍮 Желе"),
    ("squish", "🧽 Сжатие"),
    ("rubber", "🪢 Резинка"),
    ("trampoline", "🤸 Батут"),

    # Страница 3 (21-30): Покачивания, вибрация и тряска
    ("wobble", "〰️ Покачивание"),
    ("swing", "🕰️ Маятник"),
    ("pendulum_wide", "⚓ Широкий маятник"),
    ("metronome", "🎼 Метроном"),
    ("nod", "🙂 Кивок"),
    ("shake", "📳 Тряска"),
    ("vibrate", "⚡ Вибрация"),
    ("shiver", "🥶 Озноб"),
    ("alarm_ring", "⏰ Будильник"),
    ("tada", "🎉 Та-дам!"),

    # Страница 4 (31-40): Вращение, флипы и траектории
    ("spin_cw", "🔄 Вращение 360°"),
    ("spin_ccw", "🔃 Вращение влево"),
    ("spin_fast2", "🌪️ Двойной вихрь"),
    ("spin_pulse", "💫 Вращение + пульс"),
    ("rock_roll", "🎸 Рок-н-ролл"),
    ("flip_h", "🪞 Зеркало X"),
    ("flip_v", "🙃 Переворот Y"),
    ("coin_flip", "🪙 Монетка"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾️ Восьмёрка"),

    # Страница 5 (41-50): Сдвиги, волны и спецэффекты
    ("slide_lr", "↔️ Влево-вправо"),
    ("slide_ud", "↕️ Вверх-вниз"),
    ("diag_sway", "↗️ Диагональ"),
    ("square_walk", "🔲 По квадрату"),
    ("triangle_walk", "🔺 По треугольнику"),
    ("blink", "✨ Мерцание"),
    ("fade_pulse", "👻 Призрак"),
    ("strobe_soft", "💡 Вспышка света"),
    ("spiral_zoom", "🌀 Спираль"),
    ("party", "🥳 Вечеринка"),
]


def make_kf(keyframes, linear=False):
    out = []
    n = len(keyframes)
    for idx, (t, val) in enumerate(keyframes):
        s_val = val if isinstance(val, list) else [val]
        entry = {"t": t, "s": s_val}
        if idx < n - 1:
            dim = len(s_val)
            if linear:
                entry["i"] = {"x": [1.0] * dim, "y": [1.0] * dim}
                entry["o"] = {"x": [0.0] * dim, "y": [0.0] * dim}
            else:
                entry["i"] = {"x": [0.42] * dim, "y": [1.0] * dim}
                entry["o"] = {"x": [0.58] * dim, "y": [0.0] * dim}
        out.append(entry)
    return {"a": 1, "k": out}


def get_transform_for_effect(eff_id):
    p = {"a": 0, "k": [256, 256]}
    a = {"a": 0, "k": [256, 256]}
    s = {"a": 0, "k": [100, 100]}
    r = {"a": 0, "k": 0}
    o = {"a": 0, "k": 100}

    # --- 1..10 ---
    if eff_id == "pulse":
        s = make_kf([(0, [95, 95]), (90, [108, 108]), (180, [95, 95])])
    elif eff_id == "heartbeat":
        s = make_kf([
            (0, [96, 96]), (22, [112, 112]), (45, [97, 97]),
            (68, [110, 110]), (100, [96, 96]), (180, [96, 96])
        ])
    elif eff_id == "double_beat":
        s = make_kf([
            (0, [95, 95]), (18, [114, 114]), (36, [95, 95]),
            (54, [108, 108]), (78, [95, 95]), (180, [95, 95])
        ])
    elif eff_id == "breathe":
        s = make_kf([(0, [97, 97]), (90, [104, 104]), (180, [97, 97])])
        p = make_kf([(0, [256, 260]), (90, [256, 252]), (180, [256, 260])])
    elif eff_id == "deep_breathe":
        s = make_kf([(0, [90, 90]), (90, [110, 110]), (180, [90, 90])])
        p = make_kf([(0, [256, 264]), (90, [256, 246]), (180, [256, 264])])
    elif eff_id == "zoom_in":
        s = make_kf([(0, [82, 82]), (90, [110, 110]), (180, [82, 82])])
    elif eff_id == "zoom_out":
        s = make_kf([(0, [110, 110]), (90, [82, 82]), (180, [110, 110])])
    elif eff_id == "pop_in":
        s = make_kf([
            (0, [75, 75]), (35, [112, 112]), (60, [96, 96]),
            (85, [102, 102]), (145, [100, 100]), (180, [75, 75])
        ])
    elif eff_id == "elastic_pop":
        s = make_kf([
            (0, [85, 85]), (30, [116, 116]), (55, [92, 92]),
            (80, [106, 106]), (105, [98, 98]), (140, [100, 100]), (180, [85, 85])
        ])
    elif eff_id == "throb":
        s = make_kf([
            (0, [92, 92]), (45, [113, 113]), (90, [92, 92]),
            (135, [113, 113]), (180, [92, 92])
        ])

    # --- 11..20 ---
    elif eff_id == "float":
        p = make_kf([(0, [256, 268]), (90, [256, 240]), (180, [256, 268])])
    elif eff_id == "hover_soft":
        p = make_kf([
            (0, [252, 262]), (45, [256, 248]), (90, [260, 262]),
            (135, [256, 248]), (180, [252, 262])
        ])
        r = make_kf([(0, -3), (90, 3), (180, -3)])
    elif eff_id == "bounce":
        p = make_kf([
            (0, [256, 272]), (45, [256, 232]), (90, [256, 272]),
            (135, [256, 244]), (180, [256, 272])
        ])
        s = make_kf([
            (0, [106, 94]), (45, [96, 105]), (90, [106, 94]),
            (135, [98, 103]), (180, [106, 94])
        ])
    elif eff_id == "high_jump":
        p = make_kf([
            (0, [256, 278]), (25, [256, 282]), (70, [256, 218]),
            (115, [256, 278]), (180, [256, 278])
        ])
        s = make_kf([
            (0, [100, 100]), (25, [114, 86]), (70, [90, 112]),
            (115, [108, 92]), (145, [100, 100]), (180, [100, 100])
        ])
    elif eff_id == "double_hop":
        p = make_kf([
            (0, [256, 270]), (30, [256, 236]), (60, [256, 270]),
            (90, [256, 236]), (120, [256, 270]), (180, [256, 270])
        ])
    elif eff_id == "drop_bounce":
        p = make_kf([
            (0, [256, 224]), (45, [256, 276]), (70, [256, 248]),
            (95, [256, 276]), (115, [256, 262]), (135, [256, 276]), (180, [256, 224])
        ])
    elif eff_id == "jelly":
        s = make_kf([
            (0, [100, 100]), (36, [114, 86]), (72, [88, 112]),
            (108, [107, 93]), (144, [96, 104]), (180, [100, 100])
        ])
    elif eff_id == "squish":
        s = make_kf([(0, [100, 100]), (45, [116, 82]), (90, [100, 100]), (135, [84, 114]), (180, [100, 100])])
    elif eff_id == "rubber":
        s = make_kf([
            (0, [100, 100]), (30, [122, 78]), (55, [82, 118]),
            (80, [110, 90]), (105, [95, 105]), (135, [100, 100]), (180, [100, 100])
        ])
    elif eff_id == "trampoline":
        p = make_kf([
            (0, [256, 274]), (45, [256, 226]), (90, [256, 274]),
            (135, [256, 226]), (180, [256, 274])
        ])
        s = make_kf([
            (0, [112, 88]), (45, [92, 108]), (90, [112, 88]),
            (135, [92, 108]), (180, [112, 88])
        ])

    # --- 21..30 ---
    elif eff_id == "wobble":
        r = make_kf([(0, 0), (45, -10), (90, 0), (135, 10), (180, 0)])
        p = make_kf([(0, [256, 256]), (45, [242, 256]), (90, [256, 256]), (135, [270, 256]), (180, [256, 256])])
    elif eff_id == "swing":
        a = {"a": 0, "k": [256, 80]}
        p = {"a": 0, "k": [256, 80]}
        r = make_kf([(0, -12), (90, 12), (180, -12)])
    elif eff_id == "pendulum_wide":
        a = {"a": 0, "k": [256, 80]}
        p = {"a": 0, "k": [256, 80]}
        r = make_kf([(0, -20), (90, 20), (180, -20)])
    elif eff_id == "metronome":
        a = {"a": 0, "k": [256, 440]}
        p = {"a": 0, "k": [256, 440]}
        r = make_kf([(0, -14), (90, 14), (180, -14)])
    elif eff_id == "nod":
        p = make_kf([
            (0, [256, 250]), (30, [256, 268]), (60, [256, 250]),
            (90, [256, 268]), (120, [256, 250]), (180, [256, 250])
        ])
        s = make_kf([
            (0, [100, 100]), (30, [103, 96]), (60, [100, 100]),
            (90, [103, 96]), (120, [100, 100]), (180, [100, 100])
        ])
    elif eff_id == "shake":
        p = make_kf([
            (0, [256, 256]), (18, [242, 256]), (36, [270, 256]),
            (54, [244, 256]), (72, [268, 256]), (90, [256, 256]), (180, [256, 256])
        ])
    elif eff_id == "vibrate":
        pts = []
        for f in range(0, 180, 12):
            dx = 6 if (f // 12) % 2 == 0 else -6
            dy = -4 if (f // 12) % 3 == 0 else 4
            pts.append((f, [256 + dx, 256 + dy]))
        pts.append((180, [256, 256]))
        p = make_kf(pts)
    elif eff_id == "shiver":
        pts = []
        for f in range(0, 120, 10):
            dx = 5 if (f // 10) % 2 == 0 else -5
            pts.append((f, [256 + dx, 256]))
        pts.append((120, [256, 256]))
        pts.append((180, [256, 256]))
        p = make_kf(pts)
    elif eff_id == "alarm_ring":
        r = make_kf([
            (0, 0), (15, -14), (30, 14), (45, -14), (60, 14),
            (75, -10), (90, 10), (105, 0), (180, 0)
        ])
        p = make_kf([
            (0, [256, 256]), (30, [256, 244]), (60, [256, 256]),
            (90, [256, 246]), (110, [256, 256]), (180, [256, 256])
        ])
    elif eff_id == "tada":
        s = make_kf([
            (0, [100, 100]), (25, [88, 88]), (55, [112, 112]),
            (85, [112, 112]), (125, [100, 100]), (180, [100, 100])
        ])
        r = make_kf([
            (0, 0), (25, -6), (45, 6), (65, -6), (85, 6), (105, -3), (125, 0), (180, 0)
        ])

    # --- 31..40 ---
    elif eff_id == "spin_cw":
        r = make_kf([(0, 0), (180, 360)], linear=True)
    elif eff_id == "spin_ccw":
        r = make_kf([(0, 360), (180, 0)], linear=True)
    elif eff_id == "spin_fast2":
        r = make_kf([(0, 0), (180, 720)], linear=True)
    elif eff_id == "spin_pulse":
        r = make_kf([(0, 0), (180, 360)], linear=True)
        s = make_kf([(0, [92, 92]), (90, [108, 108]), (180, [92, 92])])
    elif eff_id == "rock_roll":
        r = make_kf([(0, -14), (45, 14), (90, -14), (135, 14), (180, -14)])
        s = make_kf([(0, [96, 96]), (45, [105, 105]), (90, [96, 96]), (135, [105, 105]), (180, [96, 96])])
    elif eff_id == "flip_h":
        s = make_kf([(0, [100, 100]), (45, [0, 100]), (90, [-100, 100]), (135, [0, 100]), (180, [100, 100])])
    elif eff_id == "flip_v":
        s = make_kf([(0, [100, 100]), (45, [100, 0]), (90, [100, -100]), (135, [100, 0]), (180, [100, 100])])
    elif eff_id == "coin_flip":
        s = make_kf([(0, [100, 100]), (30, [0, 100]), (60, [-100, 100]), (90, [0, 100]), (120, [100, 100]), (180, [100, 100])])
        p = make_kf([(0, [256, 266]), (60, [256, 232]), (120, [256, 266]), (180, [256, 266])])
    elif eff_id == "orbit":
        pts = []
        for i in range(13):
            t = i * 15
            ang = (i / 12.0) * 2.0 * math.pi
            pts.append((t, [round(256 + 18 * math.cos(ang), 1), round(256 + 18 * math.sin(ang), 1)]))
        p = make_kf(pts)
    elif eff_id == "figure8":
        pts = []
        for i in range(13):
            t = i * 15
            ang = (i / 12.0) * 2.0 * math.pi
            pts.append((t, [round(256 + 24 * math.sin(ang), 1), round(256 + 12 * math.sin(2 * ang), 1)]))
        p = make_kf(pts)

    # --- 41..50 ---
    elif eff_id == "slide_lr":
        p = make_kf([(0, [232, 256]), (90, [280, 256]), (180, [232, 256])])
    elif eff_id == "slide_ud":
        p = make_kf([(0, [256, 232]), (90, [256, 280]), (180, [256, 232])])
    elif eff_id == "diag_sway":
        p = make_kf([(0, [236, 272]), (90, [276, 240]), (180, [236, 272])])
    elif eff_id == "square_walk":
        p = make_kf([
            (0, [238, 238]), (45, [274, 238]), (90, [274, 274]),
            (135, [238, 274]), (180, [238, 238])
        ])
    elif eff_id == "triangle_walk":
        p = make_kf([
            (0, [256, 234]), (60, [278, 272]), (120, [234, 272]), (180, [256, 234])
        ])
    elif eff_id == "blink":
        o = make_kf([
            (0, 100), (30, 35), (60, 100), (90, 35), (120, 100), (180, 100)
        ])
    elif eff_id == "fade_pulse":
        o = make_kf([(0, 100), (90, 45), (180, 100)])
        s = make_kf([(0, [96, 96]), (90, [105, 105]), (180, [96, 96])])
    elif eff_id == "strobe_soft":
        o = make_kf([
            (0, 100), (20, 40), (40, 100), (60, 40), (80, 100), (180, 100)
        ])
        s = make_kf([
            (0, [100, 100]), (40, [107, 107]), (80, [100, 100]), (180, [100, 100])
        ])
    elif eff_id == "spiral_zoom":
        s = make_kf([(0, [84, 84]), (90, [108, 108]), (180, [84, 84])])
        r = make_kf([(0, -15), (90, 15), (180, -15)])
    elif eff_id == "party":
        p = make_kf([
            (0, [256, 266]), (30, [242, 242]), (60, [256, 266]),
            (90, [270, 242]), (120, [256, 266]), (150, [246, 248]), (180, [256, 266])
        ])
        r = make_kf([
            (0, 0), (30, -10), (60, 0), (90, 10), (120, 0), (150, -6), (180, 0)
        ])
        s = make_kf([
            (0, [100, 100]), (30, [107, 94]), (60, [100, 100]),
            (90, [107, 94]), (120, [100, 100]), (180, [100, 100])
        ])

    return {
        "p": p,
        "a": a,
        "s": s,
        "r": r,
        "o": o,
    }


def get_cached_shapes(img_bytes, quality_mode):
    img_hash = hashlib.sha256(img_bytes).hexdigest()[:16]
    cache_key = (img_hash, quality_mode)
    if cache_key in VECTOR_CACHE:
        return VECTOR_CACHE[cache_key]

    if quality_mode == "sharp":
        tiers = [
            (18, 180, 0.55, 0),
            (14, 150, 0.65, 0),
            (10, 125, 0.80, 0),
            (8, 100, 1.00, 0),
        ]
    else:
        tiers = [
            (18, 180, 0.55, 1),
            (14, 150, 0.65, 1),
            (11, 125, 0.80, 1),
            (8, 100, 0.95, 1),
            (6, 80, 1.15, 0),
        ]

    chosen_shapes = None
    for n_colors, grid_size, eps, smooth_iters in tiers:
        shapes = vectorize_image_to_lottie_shapes(
            img_bytes,
            n_colors=n_colors,
            grid_size=grid_size,
            epsilon=eps,
            smooth_iters=smooth_iters,
        )
        chosen_shapes = shapes
        test_json = json.dumps({"shapes": shapes}, separators=(",", ":")).encode("utf-8")
        if len(gzip.compress(test_json, compresslevel=9)) <= MAX_TGS_BYTES - 2048:
            break

    if len(VECTOR_CACHE) > 40:
        VECTOR_CACHE.clear()
    VECTOR_CACHE[cache_key] = chosen_shapes
    return chosen_shapes


def generate_tgs_sticker(img_bytes, eff_id, quality_mode="ultra"):
    ks = get_transform_for_effect(eff_id)
    shapes = get_cached_shapes(img_bytes, quality_mode)

    lottie = {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 180,
        "w": 512,
        "h": 512,
        "nm": f"vec_{eff_id}",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "vector_artwork",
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
    raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


# ---------------------------------------------------------
# 5. INLINE KEYBOARD & BOT HANDLERS
# ---------------------------------------------------------
def build_keyboard(page=0, quality_mode="ultra"):
    per_page = 10
    total_pages = (len(EFFECTS) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    chunk = EFFECTS[start : start + per_page]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff_id, eff_label in chunk[i : i + 2]:
            row.append({"text": eff_label, "callback_data": f"eff:{eff_id}"})
        rows.append(row)

    nav_row = []
    if page > 0:
        nav_row.append({"text": "⬅️ Назад", "callback_data": f"page:{page - 1}"})
    nav_row.append({"text": f"📄 {page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav_row.append({"text": "Вперёд ➡️", "callback_data": f"page:{page + 1}"})
    rows.append(nav_row)

    rows.append([{"text": "🎲 Случайная анимация из 50", "callback_data": "eff:random"}])

    q_label = "✨ Качество: Сглаженный вектор" if quality_mode == "ultra" else "📐 Качество: Чёткий контур"
    rows.append([{"text": q_label, "callback_data": "toggle_q"}])

    return {"inline_keyboard": rows}


def get_effect_name(eff_id):
    for eid, name in EFFECTS:
        if eid == eff_id:
            return name
    return eff_id


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")

    # Строгая проверка белого списка
    if not is_authorized(user_id):
        tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "⛔ Доступ запрещён. Это приватный бот.",
            },
        )
        return

    text = msg.get("text", "")

    if text.startswith("/start") or text.startswith("/help"):
        svg_note = "PNG, WEBP, JPG, <b>SVG</b>" if HAS_CAIROSVG else "PNG, WEBP, JPG"
        tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "parse_mode": "HTML",
                "text": (
                    "🔒 <b>Приватный векторный TGS-генератор стикеров (Lottie 60 FPS)</b>

"
                    f"Отправьте <b>картинку</b> ({svg_note} или стикер) — бот "
                    "трассирует её в гладкие векторные кривые Безье (<code>ty: 4</code>) "
                    "и создаст нативный стикер <code>.tgs</code> (512×512, 60 FPS, ≤ 60 КБ).

"
                    "Доступно <b>50 плавных эффектов</b> (5 страниц) и 2 режима векторизации."
                ),
            },
        )
        return

    file_id = None
    filename = ""
    mime_type = ""

    if "photo" in msg and msg["photo"]:
        file_id = msg["photo"][-1]["file_id"]
    elif "document" in msg and msg["document"]:
        doc = msg["document"]
        mime_type = doc.get("mime_type", "")
        filename = doc.get("file_name", "")
        fname_low = filename.lower()
        if (
            mime_type.startswith("image/")
            or "svg" in mime_type.lower()
            or fname_low.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg"))
        ):
            file_id = doc["file_id"]
    elif "sticker" in msg and msg["sticker"]:
        st = msg["sticker"]
        if not st.get("is_animated") and not st.get("is_video"):
            file_id = st["file_id"]

    if file_id:
        wait_msg = tg_request(
            "sendMessage",
            {"chat_id": chat_id, "text": "⏳ Загружаю и подготавливаю изображение..."},
        )
        msg_id = wait_msg["result"]["message_id"]
        try:
            raw_bytes = tg_download_file(file_id)
            img_bytes = normalize_input_image(raw_bytes, filename=filename, mime_type=mime_type)

            test_im = Image.open(io.BytesIO(img_bytes))
            test_im.verify()

            USER_IMAGES[user_id] = img_bytes
            USER_PAGE[user_id] = 0
            q_mode = USER_MODES.setdefault(user_id, "ultra")

            tg_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "parse_mode": "HTML",
                    "text": "✅ <b>Картинка готова!</b>
Выберите любой из <b>50 эффектов</b> (60 FPS):",
                    "reply_markup": build_keyboard(0, q_mode),
                },
            )
        except Exception as e:
            tg_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": f"❌ Не удалось обработать изображение: {e}",
                },
            )
    else:
        tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "parse_mode": "HTML",
                "text": "📎 Пришлите <b>изображение</b> (PNG, WEBP, JPG или SVG файлом), чтобы превратить его в векторный <code>.tgs</code> стикер.",
            },
        )


def handle_callback(cb):
    cb_id = cb["id"]
    user_id = cb.get("from", {}).get("id")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    data = cb.get("data", "")

    # Строгая проверка белого списка на нажатие кнопок
    if not is_authorized(user_id):
        safe_answer_callback(cb_id, text="⛔ Доступ запрещён.", show_alert=True)
        return

    if not chat_id:
        safe_answer_callback(cb_id)
        return

    if data == "noop":
        safe_answer_callback(cb_id)
        return

    if data.startswith("page:"):
        page = int(data.split(":", 1)[1])
        USER_PAGE[user_id] = page
        q_mode = USER_MODES.get(user_id, "ultra")
        safe_answer_callback(cb_id)
        try:
            tg_request(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": build_keyboard(page, q_mode),
                },
            )
        except Exception:
            pass
        return

    if data == "toggle_q":
        cur = USER_MODES.get(user_id, "ultra")
        nxt = "sharp" if cur == "ultra" else "ultra"
        USER_MODES[user_id] = nxt
        page = USER_PAGE.get(user_id, 0)
        label = "Сглаженный вектор" if nxt == "ultra" else "Чёткий контур"
        safe_answer_callback(cb_id, text=f"Режим: {label}")
        try:
            tg_request(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": build_keyboard(page, nxt),
                },
            )
        except Exception:
            pass
        return

    if data.startswith("eff:"):
        eff_id = data.split(":", 1)[1]
        if eff_id == "random":
            eff_id = random.choice(EFFECTS)[0]

        img_bytes = USER_IMAGES.get(user_id)
        if not img_bytes:
            safe_answer_callback(
                cb_id,
                text="Бот перезагрузился — отправьте картинку заново!",
                show_alert=True,
            )
            return

        eff_name = get_effect_name(eff_id)
        q_mode = USER_MODES.get(user_id, "ultra")
        safe_answer_callback(cb_id, text=f"Создаю: {eff_name}...")

        try:
            tgs_bytes = generate_tgs_sticker(img_bytes, eff_id, quality_mode=q_mode)
            size_kb = round(len(tgs_bytes) / 1024.0, 1)

            try:
                tg_request(
                    "sendSticker",
                    data={"chat_id": chat_id},
                    files={"sticker": (f"sticker_{eff_id}.tgs", tgs_bytes, "application/x-tgsticker")},
                )
            except Exception:
                pass

            tg_request(
                "sendDocument",
                data={
                    "chat_id": chat_id,
                    "parse_mode": "HTML",
                    "caption": (
                        f"✨ <b>Векторный TGS готов!</b>\n"
                        f"🎬 Эффект: <b>{eff_name}</b> (60 FPS)\n"
                        f"📦 Размер: <b>{size_kb} КБ</b> (нативный вектор Lottie)"
                    ),
                },
                files={
                    "document": (f"sticker_{eff_id}.tgs", tgs_bytes, "application/x-tgsticker")
                },
            )
        except Exception as e:
            tg_request(
                "sendMessage",
                {"chat_id": chat_id, "text": f"❌ Ошибка генерации TGS: {e}"},
            )


def main():
    start_health_server()
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN is not set in environment variables.")
        while True:
            time.sleep(60)

    try:
        tg_request("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        print(f"Webhook clear note: {e}")

    offset = 0
    print(f"Private bot started polling. Allowed users: {sorted(ALLOWED_USERS)}")
    while True:
        try:
            res = tg_request("getUpdates", {"offset": offset, "timeout": 25}, retries=1)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as inner_err:
                    print(f"Update handler error: {inner_err}")
        except Exception as e:
            print(f"Polling error: {e}")
            time.sleep(3)


if __name__ == "__main__":
    main()
