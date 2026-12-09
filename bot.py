import os
import io
import json
import gzip
import math
import time
import threading
import urllib.request
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image

try:
    import cairosvg
except Exception:
    cairosvg = None

# ==========================================
# 1. МГНОВЕННЫЙ ЗАПУСК HTTP-ПОРТА ДЛЯ RENDER
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

start_health_server()

# ==========================================
# 2. КОНФИГУРАЦИЯ И ДОСТУП
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DEFAULT_ALLOWED = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "").strip()
if env_users:
    for uid in env_users.split(","):
        uid = uid.strip()
        if uid.isdigit():
            DEFAULT_ALLOWED.add(int(uid))

ALLOWED_USERS = DEFAULT_ALLOWED
USER_IMAGES = {}

STANDARD_EFFECTS = [
    ("pulse", "💓 Пульс"),
    ("bounce", "🏀 Прыжок"),
    ("spin", "🌀 Вращение"),
    ("shake", "🫨 Тряска"),
    ("float", "🎈 Парение"),
    ("jelly", "🍮 Желе"),
    ("pendulum", "🔔 Маятник"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("wobble", "🥴 Покачивание"),
    ("zoom_in", "🔍 Наезд"),
    ("zoom_out", "🔭 Отдаление"),
    ("swing", "🪢 Качели"),
    ("tada", "🎉 Та-дам!"),
    ("rubber", "🧶 Резинка"),
    ("jello_h", "🌊 Волна по X"),
    ("jello_v", "🌋 Волна по Y"),
    ("flip_h", "🪞 Отражение X"),
    ("flip_v", "🙃 Отражение Y"),
    ("pop", "💥 Всплытие"),
    ("drop", "⬇️ Падение"),
    ("rise", "⬆️ Взлёт"),
    ("slide_l", "⬅️ Выезд слева"),
    ("slide_r", "➡️ Выезд справа"),
    ("spin_pulse", "💫 Вихрь-пульс"),
    ("twist", "🌪 Скручивание"),
    ("dance", "💃 Танец"),
    ("vibrate", "📳 Вибрация"),
    ("glitch", "👾 Глитч"),
    ("blink", "✨ Мерцание"),
    ("fade_pulse", "👻 Призрак"),
    ("breathe", "🧘 Дыхание"),
    ("nod", "🙂 Кивок"),
    ("headshake", "🙅 Нет-нет"),
    ("hop", "🐇 Подскок"),
    ("roll", "🛞 Перекат"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾ Восьмёрка"),
    ("zigzag", "⚡ Зигзаг"),
    ("spiral", "🐚 Спираль"),
    ("spring", "🌀 Пружина"),
    ("squash", "🥞 Сплющивание"),
    ("stretch", "🦒 Вытягивание"),
    ("tilt_l", "↖️ Наклон влево"),
    ("tilt_r", "↗️ Наклон вправо"),
    ("drunk", "🍻 Шатание"),
    ("alarm", "⏰ Будильник"),
    ("rocket", "🚀 Ракета"),
    ("ufo", "🛸 НЛО"),
    ("phantom", "🌫 Растворение"),
    ("party", "🥳 Вечеринка"),
]

EMOTION_EFFECTS = [
    ("emo_anger", "💢 Злость (тряска)"),
    ("emo_excitement", "😰 Волнение (дрожь)"),
    ("emo_fear", "😱 Страх (замирание)"),
    ("emo_joy", "😄 Радость (подпрыгивание)"),
    ("emo_sadness", "😢 Грусть (поникание)"),
    ("emo_surprise", "😲 Удивление (вздрагивание)"),
    ("emo_fatigue", "😩 Усталость (волочение)"),
    ("emo_impatience", "😤 Нетерпение (постукивание)"),
    ("emo_shyness", "😳 Смущение (сжатие)"),
    ("emo_pride", "🦚 Гордость (выпрямление)"),
    ("emo_disgust", "🤢 Отвращение (отшатывание)"),
    ("emo_boredom", "🥱 Скука (раскачивание)"),
    ("emo_panic", "🤯 Паника (метание)"),
    ("emo_relief", "😮‍💨 Облегчение (опадание)"),
    ("emo_curiosity", "🧐 Любопытство (наклон)"),
    ("emo_suspicion", "🤨 Подозрительность (прищур)"),
    ("emo_resolve", "😠 Решимость (рывок)"),
    ("emo_offense", "😒 Обида (отворачивание)"),
    ("emo_confusion", "😕 Растерянность (озирание)"),
    ("emo_delight", "🤩 Восторг (всплеск)"),
]

ALL_EFFECTS_MAP = {}
for eid, lbl in STANDARD_EFFECTS:
    ALL_EFFECTS_MAP[eid] = ("std", lbl)
for eid, lbl in EMOTION_EFFECTS:
    ALL_EFFECTS_MAP[eid] = ("emo", lbl)

# ==========================================
# 3. ВЕКТОРИЗАТОР С ГЛАДКИМИ КОНТУРАМИ (MARCHING SQUARES + RDP + CHAIKIN)
# ==========================================
def quantize_color(r, g, b, step=24):
    qr = min(255, int(round(r / step) * step))
    qg = min(255, int(round(g / step) * step))
    qb = min(255, int(round(b / step) * step))
    return (qr, qg, qb)

def rdp_simplify(points, epsilon):
    if len(points) < 3:
        return points
    start = points[0]
    end = points[-1]
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    norm = math.hypot(dx, dy)
    max_dist = -1.0
    index = -1
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if norm == 0:
            dist = math.hypot(px - start[0], py - start[1])
        else:
            dist = abs(dy * px - dx * py + end[0] * start[1] - end[1] * start[0]) / norm
        if dist > max_dist:
            max_dist = dist
            index = i
    if max_dist > epsilon:
        left = rdp_simplify(points[:index + 1], epsilon)
        right = rdp_simplify(points[index:], epsilon)
        return left[:-1] + right
    return [start, end]

def simplify_closed_polygon(poly, epsilon):
    if len(poly) < 4:
        return poly
    max_d = -1.0
    split_idx = 0
    p0 = poly[0]
    for i in range(1, len(poly)):
        d = math.hypot(poly[i][0] - p0[0], poly[i][1] - p0[1])
        if d > max_d:
            max_d = d
            split_idx = i
    if split_idx == 0:
        return poly
    part1 = rdp_simplify(poly[:split_idx + 1], epsilon)
    part2 = rdp_simplify(poly[split_idx:] + [poly[0]], epsilon)
    res = part1[:-1] + part2[:-1]
    return res if len(res) >= 3 else poly

def chaikin_smooth(poly, iterations=1):
    pts = list(poly)
    for _ in range(iterations):
        if len(pts) < 3:
            break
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
    return pts

def extract_smooth_contours(mask, w, h, scale_x, scale_y, off_x, off_y, epsilon=0.65, smooth_iters=1):
    segments = {}
    def add_seg(p1, p2):
        if p1 == p2:
            return
        segments.setdefault(p1, []).append(p2)

    for y in range(h + 1):
        for x in range(w + 1):
            tl = 1 if (x > 0 and y > 0 and mask[y - 1][x - 1]) else 0
            tr = 1 if (x < w and y > 0 and mask[y - 1][x]) else 0
            br = 1 if (x < w and y < h and mask[y][x]) else 0
            bl = 1 if (x > 0 and y < h and mask[y][x - 1]) else 0
            idx = (tl << 3) | (tr << 2) | (br << 1) | bl
            if idx == 0 or idx == 15:
                continue

            top = (2 * x + 1, 2 * y)
            right = (2 * x + 2, 2 * y + 1)
            bottom = (2 * x + 1, 2 * y + 2)
            left = (2 * x, 2 * y + 1)

            if idx == 1:
                add_seg(left, bottom)
            elif idx == 2:
                add_seg(bottom, right)
            elif idx == 3:
                add_seg(left, right)
            elif idx == 4:
                add_seg(right, top)
            elif idx == 5:
                add_seg(left, top)
                add_seg(right, bottom)
            elif idx == 6:
                add_seg(bottom, top)
            elif idx == 7:
                add_seg(left, top)
            elif idx == 8:
                add_seg(top, left)
            elif idx == 9:
                add_seg(top, bottom)
            elif idx == 10:
                add_seg(top, right)
                add_seg(bottom, left)
            elif idx == 11:
                add_seg(top, right)
            elif idx == 12:
                add_seg(right, left)
            elif idx == 13:
                add_seg(right, bottom)
            elif idx == 14:
                add_seg(bottom, left)

    polygons = []
    while segments:
        start = next(iter(segments))
        chain = [start]
        curr = start
        while True:
            nxt_list = segments.get(curr)
            if not nxt_list:
                break
            nxt = nxt_list.pop()
            if not nxt_list:
                del segments[curr]
            if nxt == start:
                break
            chain.append(nxt)
            curr = nxt
            if len(chain) > 20000:
                break

        if len(chain) >= 3:
            pts = [((p[0] - 1) * 0.5, (p[1] - 1) * 0.5) for p in chain]
            pts = simplify_closed_polygon(pts, epsilon)
            if smooth_iters > 0:
                pts = chaikin_smooth(pts, smooth_iters)
                pts = simplify_closed_polygon(pts, epsilon * 0.45)
            if len(pts) >= 3:
                scaled = [
                    [round(off_x + px * scale_x, 1), round(off_y + py * scale_y, 1)]
                    for px, py in pts
                ]
                polygons.append(scaled)
    return polygons

def vectorize_image_smooth(img_bytes, grid_size=180, max_colors=8, epsilon=0.65, smooth_iters=1):
    im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)

    orig_w, orig_h = im.size
    if orig_w == 0 or orig_h == 0:
        return []

    target_max = 460.0
    fit_scale = min(target_max / orig_w, target_max / orig_h)
    final_w = orig_w * fit_scale
    final_h = orig_h * fit_scale
    off_x = (512.0 - final_w) / 2.0
    off_y = (512.0 - final_h) / 2.0

    g_scale = min(grid_size / orig_w, grid_size / orig_h)
    gw = max(12, int(round(orig_w * g_scale)))
    gh = max(12, int(round(orig_h * g_scale)))

    small = im.resize((gw, gh), Image.Resampling.LANCZOS)
    pixels = list(small.getdata())

    color_counts = {}
    quant_grid = [[None] * gw for _ in range(gh)]

    for y in range(gh):
        for x in range(gw):
            r, g, b, a = pixels[y * gw + x]
            if a < 110:
                continue
            qc = quantize_color(r, g, b, step=28)
            quant_grid[y][x] = qc
            color_counts[qc] = color_counts.get(qc, 0) + 1

    if not color_counts:
        return []

    top_colors = sorted(color_counts.items(), key=lambda item: item[1], reverse=True)[:max_colors]
    palette = [c for c, _ in top_colors]

    def nearest_color(c):
        best = palette[0]
        best_d = 999999
        for p in palette:
            d = (c[0] - p[0]) ** 2 + (c[1] - p[1]) ** 2 + (c[2] - p[2]) ** 2
            if d < best_d:
                best_d = d
                best = p
        return best

    mapped_grid = [[None] * gw for _ in range(gh)]
    for y in range(gh):
        for x in range(gw):
            c = quant_grid[y][x]
            if c is not None:
                mapped_grid[y][x] = nearest_color(c)

    scale_x = final_w / gw
    scale_y = final_h / gh

    shapes_items = []
    for color in palette:
        mask = [[1 if mapped_grid[y][x] == color else 0 for x in range(gw)] for y in range(gh)]
        polys = extract_smooth_contours(
            mask, gw, gh, scale_x, scale_y, off_x, off_y,
            epsilon=epsilon, smooth_iters=smooth_iters
        )
        if not polys:
            continue

        group_items = []
        for poly in polys:
            if len(poly) < 3:
                continue
            n = len(poly)
            group_items.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "c": True,
                        "v": poly,
                        "i": [[0, 0]] * n,
                        "o": [[0, 0]] * n
                    }
                }
            })

        if group_items:
            r, g, b = color
            group_items.append({
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1
            })
            group_items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            })
            shapes_items.append({
                "ty": "gr",
                "it": group_items
            })

    return shapes_items

# ==========================================
# 4. ГЕНЕРАТОР АНИМАЦИИ LOTTIE (.TGS, 60 FPS)
# ==========================================
def build_keyframes(effect_id, total_frames=120):
    steps = 48 if effect_id.startswith("emo_") else 24
    pos_kf = []
    scale_kf = []
    rot_kf = []
    op_kf = []

    for i in range(steps + 1):
        t = int(round(i * total_frames / steps))
        p = i / steps
        ang = 2.0 * math.pi * p

        px, py = 256.0, 256.0
        sx, sy = 100.0, 100.0
        rot = 0.0
        op = 100.0

        # --- ОБЫЧНЫЕ ЭФФЕКТЫ (50) ---
        if effect_id == "pulse":
            s = 100.0 + 12.0 * math.sin(ang * 2)
            sx, sy = s, s
        elif effect_id == "bounce":
            py = 256.0 - 45.0 * abs(math.sin(ang * 2))
            squash = math.cos(ang * 4)
            sx = 100.0 + 6.0 * squash
            sy = 100.0 - 6.0 * squash
        elif effect_id == "spin":
            rot = 360.0 * p
        elif effect_id == "shake":
            px = 256.0 + 18.0 * math.sin(ang * 8)
            rot = 4.0 * math.sin(ang * 8)
        elif effect_id == "float":
            py = 256.0 + 22.0 * math.sin(ang)
            rot = 3.0 * math.cos(ang)
        elif effect_id == "jelly":
            sx = 100.0 + 15.0 * math.sin(ang * 3)
            sy = 100.0 - 15.0 * math.sin(ang * 3)
        elif effect_id == "pendulum":
            rot = 22.0 * math.sin(ang * 2)
        elif effect_id == "heartbeat":
            beat = math.exp(-((p * 2 % 1 - 0.25) ** 2) / 0.01) + 0.6 * math.exp(-((p * 2 % 1 - 0.45) ** 2) / 0.01)
            s = 100.0 + 18.0 * beat
            sx, sy = s, s
        elif effect_id == "wobble":
            px = 256.0 + 25.0 * math.sin(ang * 2)
            rot = 14.0 * math.sin(ang * 2)
        elif effect_id == "zoom_in":
            s = 82.0 + 26.0 * (0.5 - 0.5 * math.cos(ang))
            sx, sy = s, s
        elif effect_id == "zoom_out":
            s = 114.0 - 24.0 * (0.5 - 0.5 * math.cos(ang))
            sx, sy = s, s
        elif effect_id == "swing":
            rot = 18.0 * math.sin(ang)
            px = 256.0 + 20.0 * math.sin(ang)
        elif effect_id == "tada":
            s = 100.0 + 14.0 * math.sin(ang * 2)
            sx, sy = s, s
            rot = 12.0 * math.sin(ang * 6)
        elif effect_id == "rubber":
            sx = 100.0 + 22.0 * math.sin(ang * 2)
            sy = 100.0 - 18.0 * math.sin(ang * 2)
        elif effect_id == "jello_h":
            px = 256.0 + 28.0 * math.sin(ang * 3)
            sx = 100.0 + 10.0 * math.cos(ang * 3)
        elif effect_id == "jello_v":
            py = 256.0 + 28.0 * math.sin(ang * 3)
            sy = 100.0 + 10.0 * math.cos(ang * 3)
        elif effect_id == "flip_h":
            sx = 100.0 * math.cos(ang)
            if abs(sx) < 5:
                sx = 5.0 if sx >= 0 else -5.0
        elif effect_id == "flip_v":
            sy = 100.0 * math.cos(ang)
            if abs(sy) < 5:
                sy = 5.0 if sy >= 0 else -5.0
        elif effect_id == "pop":
            s = 100.0 + 22.0 * math.sin(ang * 2) * math.exp(-p * 1.5)
            sx, sy = s, s
        elif effect_id == "drop":
            py = 256.0 - 60.0 * abs(math.cos(ang))
        elif effect_id == "rise":
            py = 256.0 + 50.0 * math.cos(ang)
        elif effect_id == "slide_l":
            px = 256.0 - 55.0 * math.sin(ang)
        elif effect_id == "slide_r":
            px = 256.0 + 55.0 * math.sin(ang)
        elif effect_id == "spin_pulse":
            rot = 360.0 * p
            s = 100.0 + 14.0 * math.sin(ang * 2)
            sx, sy = s, s
        elif effect_id == "twist":
            rot = 28.0 * math.sin(ang * 2)
            sx = 100.0 + 10.0 * math.cos(ang * 2)
        elif effect_id == "dance":
            px = 256.0 + 22.0 * math.sin(ang * 2)
            py = 256.0 - 16.0 * abs(math.cos(ang * 2))
            rot = 12.0 * math.sin(ang * 2)
        elif effect_id == "vibrate":
            px = 256.0 + 9.0 * math.sin(ang * 12)
            py = 256.0 + 9.0 * math.cos(ang * 12)
        elif effect_id == "glitch":
            px = 256.0 + (24.0 if (i % 4 == 1) else (-20.0 if i % 6 == 2 else 0.0))
            sx = 108.0 if (i % 5 == 0) else 100.0
        elif effect_id == "blink":
            op = 55.0 + 45.0 * math.cos(ang * 3)
        elif effect_id == "fade_pulse":
            op = 45.0 + 55.0 * (0.5 + 0.5 * math.cos(ang * 2))
            s = 95.0 + 10.0 * math.sin(ang * 2)
            sx, sy = s, s
        elif effect_id == "breathe":
            s = 96.0 + 10.0 * (0.5 - 0.5 * math.cos(ang))
            sx, sy = s, s
        elif effect_id == "nod":
            py = 256.0 + 24.0 * math.sin(ang * 3)
            sy = 100.0 - 8.0 * math.sin(ang * 3)
        elif effect_id == "headshake":
            px = 256.0 + 24.0 * math.sin(ang * 4)
        elif effect_id == "hop":
            py = 256.0 - 38.0 * abs(math.sin(ang * 3))
            px = 256.0 + 18.0 * math.sin(ang)
        elif effect_id == "roll":
            px = 256.0 + 42.0 * math.sin(ang)
            rot = 45.0 * math.sin(ang)
        elif effect_id == "orbit":
            px = 256.0 + 28.0 * math.cos(ang)
            py = 256.0 + 28.0 * math.sin(ang)
        elif effect_id == "figure8":
            px = 256.0 + 36.0 * math.sin(ang)
            py = 256.0 + 20.0 * math.sin(ang * 2)
        elif effect_id == "zigzag":
            px = 256.0 + 30.0 * math.sin(ang * 2)
            py = 256.0 + 24.0 * math.cos(ang * 4)
        elif effect_id == "spiral":
            r = 28.0 * math.sin(ang)
            px = 256.0 + r * math.cos(ang * 2)
            py = 256.0 + r * math.sin(ang * 2)
        elif effect_id == "spring":
            py = 256.0 + 35.0 * math.sin(ang * 3) * (1.0 - 0.4 * p)
            sy = 100.0 + 14.0 * math.cos(ang * 3)
        elif effect_id == "squash":
            sx = 100.0 + 24.0 * (0.5 - 0.5 * math.cos(ang * 2))
            sy = 100.0 - 20.0 * (0.5 - 0.5 * math.cos(ang * 2))
        elif effect_id == "stretch":
            sx = 100.0 - 18.0 * (0.5 - 0.5 * math.cos(ang * 2))
            sy = 100.0 + 24.0 * (0.5 - 0.5 * math.cos(ang * 2))
        elif effect_id == "tilt_l":
            rot = -18.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "tilt_r":
            rot = 18.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "drunk":
            px = 256.0 + 26.0 * math.sin(ang)
            py = 256.0 + 14.0 * math.cos(ang * 2)
            rot = 16.0 * math.sin(ang + 0.5)
        elif effect_id == "alarm":
            rot = 16.0 * math.sin(ang * 10)
            py = 256.0 - 12.0 * abs(math.sin(ang * 5))
        elif effect_id == "rocket":
            py = 256.0 - 45.0 * (0.5 - 0.5 * math.cos(ang))
            px = 256.0 + 6.0 * math.sin(ang * 10)
        elif effect_id == "ufo":
            px = 256.0 + 38.0 * math.sin(ang)
            py = 256.0 + 14.0 * math.sin(ang * 3)
            rot = 10.0 * math.cos(ang)
        elif effect_id == "phantom":
            op = 35.0 + 65.0 * (0.5 + 0.5 * math.cos(ang))
            py = 256.0 - 20.0 * math.sin(ang)
        elif effect_id == "party":
            s = 100.0 + 14.0 * math.sin(ang * 4)
            sx, sy = s, s
            rot = 15.0 * math.sin(ang * 2)
            py = 256.0 - 20.0 * abs(math.sin(ang * 2))

        # --- 20 ЭМОЦИОНАЛЬНЫХ АНИМАЦИЙ ПРЕДМЕТА ---
        elif effect_id == "emo_anger":
            boil = 0.5 - 0.5 * math.cos(ang)
            px = 256.0 + (7.0 + 6.0 * boil) * math.sin(ang * 24)
            py = 256.0 - 4.0 * boil + 3.0 * math.cos(ang * 24)
            sx = 100.0 + 14.0 * boil
            sy = 100.0 + 10.0 * boil
            rot = 4.0 * math.sin(ang * 24)

        elif effect_id == "emo_excitement":
            burst = max(0.0, math.sin(ang * 2)) ** 2
            px = 256.0 + 5.0 * burst * math.sin(ang * 28)
            py = 256.0 + 2.5 * burst * math.cos(ang * 28)
            sx = 100.0 - 4.0 * burst
            sy = 100.0 + 4.0 * burst
            rot = 3.0 * burst * math.sin(ang * 28)

        elif effect_id == "emo_fear":
            if p < 0.14:
                k = p / 0.14
                py = 256.0 - 18.0 * math.sin(k * math.pi)
                sx = 100.0 - 8.0 * math.sin(k * math.pi)
                sy = 100.0 + 10.0 * math.sin(k * math.pi)
            elif p < 0.85:
                k = min(1.0, (p - 0.14) / 0.12)
                sx = 100.0 - 18.0 * k
                sy = 100.0 - 22.0 * k
                py = 256.0 + 34.0 * k
                px = 256.0 + 1.8 * math.sin(ang * 36)
            else:
                k = 1.0 - (p - 0.85) / 0.15
                sx = 100.0 - 18.0 * k
                sy = 100.0 - 22.0 * k
                py = 256.0 + 34.0 * k

        elif effect_id == "emo_joy":
            hop = abs(math.sin(ang * 3))
            py = 256.0 - 38.0 * hop
            squash = math.cos(ang * 6)
            sx = 100.0 + 9.0 * squash
            sy = 100.0 - 9.0 * squash
            rot = 9.0 * math.sin(ang * 3)

        elif effect_id == "emo_sadness":
            droop = 0.5 - 0.5 * math.cos(ang)
            sx = 100.0 + 16.0 * droop
            sy = 100.0 - 20.0 * droop
            py = 256.0 + 30.0 * droop
            rot = -8.0 * droop

        elif effect_id == "emo_surprise":
            if p < 0.10:
                k = p / 0.10
                py = 256.0 + 14.0 * k
                sx = 100.0 + 14.0 * k
                sy = 100.0 - 14.0 * k
            elif p < 0.28:
                k = (p - 0.10) / 0.18
                py = 256.0 + 14.0 - 74.0 * math.sin(k * math.pi * 0.5)
                sx = 100.0 - 16.0 * math.sin(k * math.pi * 0.5)
                sy = 100.0 + 24.0 * math.sin(k * math.pi * 0.5)
            elif p < 0.55:
                py = 256.0 - 60.0
                sx = 88.0
                sy = 118.0
            elif p < 0.72:
                k = (p - 0.55) / 0.17
                py = 256.0 - 60.0 * (1.0 - k) + 12.0 * math.sin(k * math.pi)
                sx = 100.0 + 16.0 * math.sin(k * math.pi)
                sy = 100.0 - 14.0 * math.sin(k * math.pi)
            else:
                k = (p - 0.72) / 0.28
                py = 256.0 - 6.0 * math.sin(k * math.pi) * (1.0 - k)

        elif effect_id == "emo_fatigue":
            cycle = (p * 2.0) % 1.0
            drag = 0.5 - 0.5 * math.cos(cycle * 2.0 * math.pi)
            px = 256.0 + 22.0 * math.sin(ang)
            py = 256.0 + 24.0 + 8.0 * drag
            sx = 100.0 + 15.0 + 6.0 * drag
            sy = 100.0 - 16.0 - 6.0 * drag
            rot = -14.0 * math.cos(ang)

        elif effect_id == "emo_impatience":
            tap = abs(math.sin(ang * 6)) ** 3
            py = 256.0 - 14.0 * tap
            rot = 7.0 * tap * (1 if math.sin(ang * 6) >= 0 else -1)
            sx = 100.0 + 6.0 * (1.0 - tap)
            sy = 100.0 - 6.0 * (1.0 - tap)

        elif effect_id == "emo_shyness":
            shy = 0.5 - 0.5 * math.cos(ang)
            sx = 100.0 - 20.0 * shy
            sy = 100.0 - 18.0 * shy
            px = 256.0 - 16.0 * shy + 2.0 * math.sin(ang * 16) * shy
            py = 256.0 + 26.0 * shy
            rot = -12.0 * shy

        elif effect_id == "emo_pride":
            tall = 0.5 - 0.5 * math.cos(ang)
            sx = 100.0 - 10.0 * tall
            sy = 100.0 + 20.0 * tall
            py = 256.0 - 24.0 * tall
            rot = -10.0 * tall

        elif effect_id == "emo_disgust":
            if p < 0.20:
                k = p / 0.20
                px = 256.0 - 38.0 * k
                rot = -22.0 * k
                sx = 100.0 - 10.0 * k
                sy = 100.0 + 8.0 * k
            elif p < 0.75:
                shudder = 2.5 * math.sin(ang * 24) * max(0.0, 1.0 - (p - 0.20) / 0.55)
                px = 256.0 - 38.0 + shudder
                rot = -22.0 + shudder
                sx = 90.0
                sy = 108.0
            else:
                k = 1.0 - (p - 0.75) / 0.25
                px = 256.0 - 38.0 * k
                rot = -22.0 * k
                sx = 100.0 - 10.0 * k
                sy = 100.0 + 8.0 * k

        elif effect_id == "emo_boredom":
            sway = math.sin(ang)
            px = 256.0 + 18.0 * sway
            rot = 14.0 * sway
            py = 256.0 + 12.0
            sx = 105.0
            sy = 94.0

        elif effect_id == "emo_panic":
            dart = math.sin(ang * 4)
            px = 256.0 + 44.0 * dart + 4.0 * math.sin(ang * 20)
            py = 256.0 - 16.0 * abs(math.cos(ang * 4))
            rot = 22.0 * math.cos(ang * 4)
            sx = 100.0 + 10.0 * abs(math.cos(ang * 4))
            sy = 100.0 - 8.0 * abs(math.cos(ang * 4))

        elif effect_id == "emo_relief":
            if p < 0.30:
                k = p / 0.30
                py = 256.0 - 18.0 * k
                sx = 100.0 - 8.0 * k
                sy = 100.0 + 12.0 * k
            elif p < 0.65:
                k = (p - 0.30) / 0.35
                ease = 1.0 - (1.0 - k) ** 2
                py = 256.0 - 18.0 + 48.0 * ease
                sx = 100.0 - 8.0 + 28.0 * ease
                sy = 100.0 + 12.0 - 32.0 * ease
            else:
                k = 1.0 - (p - 0.65) / 0.35
                py = 256.0 + 30.0 * k
                sx = 100.0 + 20.0 * k
                sy = 100.0 - 20.0 * k

        elif effect_id == "emo_curiosity":
            lean = 0.5 - 0.5 * math.cos(ang)
            px = 256.0 + 22.0 * lean
            py = 256.0 - 10.0 * lean
            rot = 18.0 * lean
            sx = 100.0 - 6.0 * lean
            sy = 100.0 + 12.0 * lean

        elif effect_id == "emo_suspicion":
            squint = 0.5 - 0.5 * math.cos(ang)
            px = 256.0 + 16.0 * squint
            py = 256.0 - 16.0 * squint
            rot = 11.0 * squint
            sx = 100.0 - 14.0 * squint
            sy = 100.0 + 18.0 * squint

        elif effect_id == "emo_resolve":
            if p < 0.30:
                k = p / 0.30
                px = 256.0 - 26.0 * k
                rot = -14.0 * k
                sx = 100.0 + 10.0 * k
                sy = 100.0 - 8.0 * k
            elif p < 0.45:
                k = (p - 0.30) / 0.15
                px = 256.0 - 26.0 + 68.0 * k
                rot = -14.0 + 32.0 * k
                sx = 100.0 + 12.0 * math.sin(k * math.pi)
                sy = 100.0 - 10.0 * math.sin(k * math.pi)
            elif p < 0.80:
                recoil = math.sin((p - 0.45) / 0.35 * math.pi * 2) * math.exp(-(p - 0.45) * 6)
                px = 256.0 + 42.0 + 6.0 * recoil
                rot = 18.0 + 4.0 * recoil
            else:
                k = 1.0 - (p - 0.80) / 0.20
                px = 256.0 + 42.0 * k
                rot = 18.0 * k

        elif effect_id == "emo_offense":
            if p < 0.20:
                k = p / 0.20
                px = 256.0 - 24.0 * k
                py = 256.0 - 12.0 * math.sin(k * math.pi)
                rot = -16.0 * k
                sx = 100.0 * (1.0 - 2.0 * k)
                if abs(sx) < 12.0:
                    sx = 12.0 if sx >= 0 else -12.0
            elif p < 0.80:
                puff = 0.5 - 0.5 * math.cos((p - 0.20) / 0.60 * 2.0 * math.pi)
                px = 256.0 - 24.0
                rot = -16.0
                sx = -100.0 - 10.0 * puff
                sy = 100.0 + 8.0 * puff
            else:
                k = 1.0 - (p - 0.80) / 0.20
                px = 256.0 - 24.0 * k
                rot = -16.0 * k
                sx = 100.0 * (1.0 - 2.0 * k)
                if abs(sx) < 12.0:
                    sx = 12.0 if sx >= 0 else -12.0

        elif effect_id == "emo_confusion":
            if p < 0.25:
                k = min(1.0, p / 0.12)
                px = 256.0 - 18.0 * k
                rot = -14.0 * k
                py = 256.0 - 10.0 * math.sin(k * math.pi)
            elif p < 0.55:
                k = min(1.0, (p - 0.25) / 0.12)
                px = 256.0 - 18.0 + 38.0 * k
                rot = -14.0 + 28.0 * k
                py = 256.0 - 10.0 * math.sin(k * math.pi)
            elif p < 0.80:
                k = min(1.0, (p - 0.55) / 0.12)
                px = 256.0 + 20.0 - 28.0 * k
                rot = 14.0 - 22.0 * k
            else:
                k = 1.0 - (p - 0.80) / 0.20
                px = 256.0 - 8.0 * k
                rot = -8.0 * k

        elif effect_id == "emo_delight":
            jump = abs(math.sin(ang * 4))
            py = 256.0 - 52.0 * jump
            stretch = math.sin(ang * 4) ** 2
            sx = 100.0 - 14.0 * stretch + 12.0 * (1.0 - stretch)
            sy = 100.0 + 20.0 * stretch - 12.0 * (1.0 - stretch)
            rot = 12.0 * math.sin(ang * 4)

        pos_kf.append({"t": t, "s": [round(px, 1), round(py, 1)], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}})
        scale_kf.append({"t": t, "s": [round(sx, 1), round(sy, 1)], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}})
        rot_kf.append({"t": t, "s": [round(rot, 1)], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}})
        op_kf.append({"t": t, "s": [round(op, 1)], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}})

    pos_kf[-1] = {"t": total_frames, "s": pos_kf[0]["s"]}
    scale_kf[-1] = {"t": total_frames, "s": scale_kf[0]["s"]}
    rot_kf[-1] = {"t": total_frames, "s": rot_kf[0]["s"]}
    op_kf[-1] = {"t": total_frames, "s": op_kf[0]["s"]}
    return pos_kf, scale_kf, rot_kf, op_kf

def generate_tgs(img_bytes, effect_id):
    total_frames = 120
    pos_kf, scale_kf, rot_kf, op_kf = build_keyframes(effect_id, total_frames)

    presets = [
        (220, 10, 0.55, 1),
        (180, 8, 0.70, 1),
        (140, 6, 0.85, 1),
        (110, 5, 1.05, 1),
        (85, 4, 1.30, 0),
    ]

    best_tgs = None
    for grid_sz, max_c, eps, sm_it in presets:
        shapes = vectorize_image_smooth(
            img_bytes,
            grid_size=grid_sz,
            max_colors=max_c,
            epsilon=eps,
            smooth_iters=sm_it
        )
        lottie = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": total_frames,
            "w": 512,
            "h": 512,
            "nm": "tgs_sticker",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "vector_layer",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 1, "k": op_kf},
                        "r": {"a": 1, "k": rot_kf},
                        "p": {"a": 1, "k": pos_kf},
                        "a": {"a": 0, "k": [256, 256]},
                        "s": {"a": 1, "k": scale_kf}
                    },
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": total_frames,
                    "st": 0,
                    "bm": 0
                }
            ]
        }
        raw = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=9)
        best_tgs = gz
        if len(gz) <= 58 * 1024:
            break

    return best_tgs

# ==========================================
# 5. TELEGRAM BOT API HELPERS
# ==========================================
def tg_request(method, data=None, files=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    if files:
        boundary = f"----WebKitFormBoundary{int(time.time() * 1000)}"
        body = bytearray()
        if data:
            for k, v in data.items():
                body.extend(f"--{boundary}\r\n".encode("utf-8"))
                body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
        for field_name, (filename, content, mime) in files.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8"))
            body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
            body.extend(content)
            body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))
        req = urllib.request.Request(
            url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
        )
    else:
        payload = json.dumps(data or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"}
        )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def download_tg_file(file_id):
    info = tg_request("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(dl_url, timeout=30) as resp:
        return resp.read(), file_path

def build_menu_text(cat="std"):
    if cat == "emo":
        return (
            "✅ Картинка готова! Выберите анимацию:\n\n"
            "🩷 <b>Категория: ЭМОЦИИ (20 шт.)</b>\n"
            "<i>Живые реакции предмета: злость, страх, радость, смущение, восторг и др.</i>"
        )
    return (
        "✅ Картинка готова! Выберите анимацию:\n\n"
        "🔵 <b>Категория: ОБЫЧНЫЕ (50 шт.)</b>\n"
        "<i>Базовые движения: пульс, прыжок, вращение, желе, маятник и др.</i>"
    )

def build_keyboard(cat="std", page=0):
    items = EMOTION_EFFECTS if cat == "emo" else STANDARD_EFFECTS
    badge = "🩷" if cat == "emo" else "🔵"

    per_page = 10
    total_pages = (len(items) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    chunk = items[start:start + per_page]

    rows = []
    # Верхняя панель переключения категорий с цветовой индикацией
    tab_std = "🔵 [ Обычные · 50 ]" if cat == "std" else "🔵 Обычные (50)"
    tab_emo = "🩷 [ Эмоции · 20 ]" if cat == "emo" else "🩷 Эмоции (20)"
    rows.append([
        {"text": tab_std, "callback_data": "cat:std"},
        {"text": tab_emo, "callback_data": "cat:emo"},
    ])

    for i in range(0, len(chunk), 2):
        row = []
        for eff_id, label in chunk[i:i + 2]:
            row.append({"text": f"{badge} {label}", "callback_data": f"eff:{eff_id}"})
        rows.append(row)

    nav = []
    if page > 0:
        nav.append({"text": "◀️ Назад", "callback_data": f"page:{cat}:{page - 1}"})
    nav.append({"text": f"{badge} {page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav.append({"text": "Вперёд ▶️", "callback_data": f"page:{cat}:{page + 1}"})
    rows.append(nav)
    return {"inline_keyboard": rows}

# ==========================================
# 6. ОСНОВНОЙ ЦИКЛ ПОЛЛИНГА
# ==========================================
def run_bot():
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN is not set")
        while True:
            time.sleep(60)

    try:
        tg_request("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        print("deleteWebhook warning:", e)

    offset = 0
    while True:
        try:
            updates = tg_request("getUpdates", {"offset": offset, "timeout": 25})
            for upd in updates.get("result", []):
                offset = upd["update_id"] + 1

                if "message" in upd:
                    msg = upd["message"]
                    user = msg.get("from", {})
                    uid = user.get("id")
                    chat_id = msg["chat"]["id"]

                    if uid not in ALLOWED_USERS:
                        continue

                    text = msg.get("text", "")
                    if text.startswith("/start"):
                        tg_request("sendMessage", {
                            "chat_id": chat_id,
                            "text": "👋 Отправьте мне картинку (PNG, WEBP, JPG или SVG), и я превращу её в плавный анимированный .TGS стикер (60 FPS) с выбором из 70 эффектов (50 обычных и 20 эмоций)!"
                        })
                        continue

                    file_id = None
                    is_svg = False
                    if "photo" in msg:
                        file_id = msg["photo"][-1]["file_id"]
                    elif "document" in msg:
                        doc = msg["document"]
                        mime = doc.get("mime_type", "")
                        fname = doc.get("file_name", "").lower()
                        if mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg")):
                            file_id = doc["file_id"]
                            if "svg" in mime or fname.endswith(".svg"):
                                is_svg = True
                    elif "sticker" in msg:
                        stk = msg["sticker"]
                        if not stk.get("is_animated") and not stk.get("is_video"):
                            file_id = stk["file_id"]

                    if file_id:
                        wait_msg = tg_request("sendMessage", {
                            "chat_id": chat_id,
                            "text": "⏳ Обрабатываю изображение..."
                        })
                        raw_bytes, fpath = download_tg_file(file_id)
                        if is_svg or fpath.lower().endswith(".svg"):
                            if cairosvg is None:
                                tg_request("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": wait_msg["result"]["message_id"],
                                    "text": "❌ SVG не поддерживается на сервере (не установлен cairosvg). Отправьте PNG или WEBP."
                                })
                                continue
                            raw_bytes = cairosvg.svg2png(bytestring=raw_bytes, output_width=512, output_height=512)

                        USER_IMAGES[uid] = raw_bytes
                        tg_request("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": wait_msg["result"]["message_id"],
                            "text": build_menu_text("std"),
                            "parse_mode": "HTML",
                            "reply_markup": build_keyboard("std", 0)
                        })

                elif "callback_query" in upd:
                    cq = upd["callback_query"]
                    uid = cq["from"]["id"]
                    cq_id = cq["id"]
                    data = cq.get("data", "")
                    msg = cq.get("message", {})
                    chat_id = msg.get("chat", {}).get("id")
                    msg_id = msg.get("message_id")

                    if uid not in ALLOWED_USERS:
                        tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "⛔ Нет доступа", "show_alert": True})
                        continue

                    if data == "noop":
                        tg_request("answerCallbackQuery", {"callback_query_id": cq_id})
                        continue

                    if data.startswith("cat:"):
                        cat = data.split(":", 1)[1]
                        tg_request("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "text": build_menu_text(cat),
                            "parse_mode": "HTML",
                            "reply_markup": build_keyboard(cat, 0)
                        })
                        tg_request("answerCallbackQuery", {"callback_query_id": cq_id})
                        continue

                    if data.startswith("page:"):
                        parts = data.split(":")
                        if len(parts) == 3:
                            cat, page = parts[1], int(parts[2])
                        else:
                            cat, page = "std", int(parts[1])
                        tg_request("editMessageReplyMarkup", {
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "reply_markup": build_keyboard(cat, page)
                        })
                        tg_request("answerCallbackQuery", {"callback_query_id": cq_id})
                        continue

                    if data.startswith("eff:"):
                        eff_id = data.split(":", 1)[1]
                        if uid not in USER_IMAGES:
                            tg_request("answerCallbackQuery", {
                                "callback_query_id": cq_id,
                                "text": "⚠️ Сначала отправьте картинку!",
                                "show_alert": True
                            })
                            continue

                        tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "🎬 Создаю гладкий .TGS стикер..."})
                        tgs_bytes = generate_tgs(USER_IMAGES[uid], eff_id)
                        kb_size = len(tgs_bytes) / 1024.0
                        cat_code, eff_label = ALL_EFFECTS_MAP.get(eff_id, ("std", eff_id))
                        cat_badge = "🩷 Эмоция" if cat_code == "emo" else "🔵 Обычный"

                        tg_request(
                            "sendSticker",
                            data={"chat_id": chat_id},
                            files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")}
                        )
                        tg_request("sendMessage", {
                            "chat_id": chat_id,
                            "text": f"✨ {cat_badge}: {eff_label} ({kb_size:.1f} КБ, 60 FPS)"
                        })

        except Exception as e:
            print("Loop error:", e)
            time.sleep(2)

if __name__ == "__main__":
    run_bot()
