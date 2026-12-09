import os
import sys
import json
import gzip
import math
import time
import threading
import urllib.request
import urllib.error
from io import BytesIO
from http.server import BaseHTTPRequestHandler, HTTPServer
from PIL import Image, ImageChops

# 1. МГНОВЕННЫЙ ЗАПУСК HTTP-СЕРВЕРА ДЛЯ RENDER (ДО ВСЕХ ТЯЖЕЛЫХ ОПЕРАЦИЙ)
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
    print(f"[HEALTH] HTTP server bound to 0.0.0.0:{port}", flush=True)
    server.serve_forever()

threading.Thread(target=start_health_server, daemon=True).start()

# 2. КОНФИГУРАЦИЯ И БЕЗОПАСНЫЙ ИМПОРТ CAIROSVG
try:
    import cairosvg
    HAS_CAIRO = True
except Exception:
    HAS_CAIRO = False

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DEFAULT_ALLOWED = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "")
for uid in env_users.split(","):
    uid = uid.strip()
    if uid.isdigit():
        DEFAULT_ALLOWED.add(int(uid))

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_URL = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

# Кэш векторных контуров (user_id -> dict)
USER_CACHE = {}

# 50 АНИМАЦИЙ (5 страниц по 10 эффектов)
ANIMATIONS = [
    # Страница 1
    ("pulse", "💓 Пульс"),
    ("float", "🎈 Парение"),
    ("wobble", "🍮 Желе"),
    ("spin_cw", "🔄 Вращение"),
    ("spin_ccw", "🔃 Обратное вращ."),
    ("heartbeat", "❤️ Сердцебиение"),
    ("shake_h", "↔️ Тряска X"),
    ("shake_v", "↕️ Тряска Y"),
    ("swing", "🔔 Маятник"),
    ("bounce", "🏀 Прыжок"),
    # Страница 2
    ("rubber", "🪀 Резинка"),
    ("tada", "🎉 Та-дам!"),
    ("jello", "🍧 Дрожание"),
    ("flash", "⚡ Вспышка"),
    ("fade_pulse", "👻 Призрак"),
    ("zoom_in_out", "🔍 Зум"),
    ("flip_x", "🪙 Монетка X"),
    ("flip_y", "🪞 Зеркало Y"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾️ Восьмерка"),
    # Страница 3
    ("vibrate", "📳 Вибрация"),
    ("nod", "🙇 Кивок"),
    ("headshake", "🙅 Нет-нет"),
    ("wave", "🌊 Волна"),
    ("spiral", "🌀 Спираль"),
    ("pendulum_top", "🎐 Подвес"),
    ("squash", "🥞 Сплющивание"),
    ("stretch", "🦒 Вытягивание"),
    ("blink", "👁️ Моргание"),
    ("glitch", "📺 Глитч"),
    # Страница 4
    ("sway_slow", "🌿 На ветру"),
    ("rocking", "⛵ Качка"),
    ("hop_left", "🐇 Прыжок влево"),
    ("hop_right", "🦘 Прыжок вправо"),
    ("boing", "弹簧 Пружина"),
    ("pop", "🫧 Поп!"),
    ("shrink", "🤏 Сжатие"),
    ("grow", "膨 Расширение"),
    ("tilt_l", "📐 Наклон влево"),
    ("tilt_r", "📏 Наклон вправо"),
    # Страница 5
    ("breathe", "🧘 Дыхание"),
    ("jitter", "⚡ Нервный тик"),
    ("gallop", "🐎 Галоп"),
    ("swirl", "🌪️ Вихрь"),
    ("levitate", "🛸 Левитация"),
    ("tick_tock", "⏰ Тик-так"),
    ("earthquake", "🌋 Землетрясение"),
    ("radar", "📡 Радар"),
    ("strobe", "🚨 Стробоскоп"),
    ("zen", "☯️ Дзен"),
]

# 3. СЕТЕВЫЕ УТИЛИТЫ TELEGRAM API (БЕЗ ВНЕШНИХ ЗАВИСИМОСТЕЙ)
def tg_request(method, payload=None, files=None):
    url = f"{API_URL}/{method}"
    if files is None:
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
    else:
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        body = bytearray()
        if payload:
            for k, v in payload.items():
                body.extend(f"--{boundary}\r\n".encode("utf-8"))
                body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
                body.extend(f"{v}\r\n".encode("utf-8"))
        for field_name, (filename, file_bytes, mime_type) in files.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
            )
            body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
            body.extend(file_bytes)
            body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))
        req = urllib.request.Request(
            url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST"
        )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def download_tg_file(file_id):
    res = tg_request("getFile", {"file_id": file_id})
    file_path = res["result"]["file_path"]
    url = f"{FILE_URL}/{file_path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read(), file_path

# 4. ВЕКТОРИЗАЦИЯ И ТРАССИРОВКА ИЗОБРАЖЕНИЯ В LOTTIE (TGS)
def rgb_to_lottie(r, g, b):
    return [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1]

def extract_vector_layers(raw_bytes, is_svg=False, max_colors=12, grid_size=64):
    if is_svg and HAS_CAIRO:
        png_bytes = cairosvg.svg2png(bytestring=raw_bytes, output_width=512, output_height=512)
        img = Image.open(BytesIO(png_bytes)).convert("RGBA")
    else:
        img = Image.open(BytesIO(raw_bytes)).convert("RGBA")

    # Обрезка прозрачных полей и центрирование на холсте 512x512
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    w, h = img.size
    scale = min(440.0 / max(w, 1), 440.0 / max(h, 1))
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    img = img.resize((nw, nh), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    canvas.paste(img, ((512 - nw) // 2, (512 - nh) // 2))

    # Уменьшаем до рабочей сетки для компактного TGS (< 60 КБ)
    small = canvas.resize((grid_size, grid_size), Image.Resampling.NEAREST)
    alpha = small.split()[3]

    # Квантование цветов RGB
    rgb_img = small.convert("RGB").quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT).convert("RGB")

    # Группировка пикселей по цветам в горизонтальные прямоугольники (RLE-оптимизация)
    color_rects = {}
    px_rgb = rgb_img.load()
    px_a = alpha.load()

    for y in range(grid_size):
        x = 0
        while x < grid_size:
            if px_a[x, y] < 128:
                x += 1
                continue
            col = px_rgb[x, y]
            x_start = x
            while x < grid_size and px_a[x, y] >= 128 and px_rgb[x, y] == col:
                x += 1
            width = x - x_start
            color_rects.setdefault(col, []).append((x_start, y, width, 1))

    # Вертикальное объединение смежных прямоугольников одного цвета
    merged_by_color = {}
    for col, rects in color_rects.items():
        rects.sort(key=lambda r: (r[0], r[2], r[1]))
        merged = []
        for r in rects:
            if merged and merged[-1][0] == r[0] and merged[-1][2] == r[2] and merged[-1][1] + merged[-1][3] == r[1]:
                prev = merged[-1]
                merged[-1] = (prev[0], prev[1], prev[2], prev[3] + r[3])
            else:
                merged.append(r)
        merged_by_color[col] = merged

    cell = 512.0 / grid_size
    shapes = []
    # Сортируем цвета от самых частых к редким, чтобы при сжатии сохранить основу
    sorted_colors = sorted(merged_by_color.items(), key=lambda item: len(item[1]), reverse=True)

    for idx, (col, rects) in enumerate(sorted_colors):
        items = []
        for (rx, ry, rw, rh) in rects:
            w_px = round(rw * cell + 0.4, 2)
            h_px = round(rh * cell + 0.4, 2)
            cx = round((rx + rw / 2.0) * cell, 2)
            cy = round((ry + rh / 2.0) * cell, 2)
            items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [w_px, h_px]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0}
            })
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": rgb_to_lottie(*col)},
            "o": {"a": 0, "k": 100},
            "r": 1
        })
        items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100}
        })
        shapes.append({
            "ty": "gr",
            "it": items,
            "nm": f"c{idx}"
        })
    return shapes

# 5. ГЕНЕРАЦИЯ КЛЮЧЕВЫХ КАДРОВ (60 FPS, 180 КАДРОВ = 3 СЕКУНДЫ)
def build_transform(anim_key):
    total_frames = 180
    pos_kf = []
    scale_kf = []
    rot_kf = []
    op_kf = []

    step = 6  # каждые 0.1 сек (плавная интерполяция Lottie)
    for f in range(0, total_frames + 1, step):
        t = (f / total_frames) * 2.0 * math.pi
        px, py = 256.0, 256.0
        sx, sy = 100.0, 100.0
        rot = 0.0
        op = 100.0

        if anim_key == "pulse":
            s = 100.0 + 12.0 * math.sin(t * 2)
            sx, sy = s, s
        elif anim_key == "float":
            py = 256.0 - 18.0 * math.sin(t)
        elif anim_key == "wobble":
            sx = 100.0 + 14.0 * math.sin(t * 2)
            sy = 100.0 - 14.0 * math.sin(t * 2)
        elif anim_key == "spin_cw":
            rot = (f / total_frames) * 360.0
        elif anim_key == "spin_ccw":
            rot = -(f / total_frames) * 360.0
        elif anim_key == "heartbeat":
            beat = max(0.0, math.sin(t * 2)) ** 4
            s = 100.0 + 22.0 * beat
            sx, sy = s, s
        elif anim_key == "shake_h":
            px = 256.0 + 18.0 * math.sin(t * 6)
        elif anim_key == "shake_v":
            py = 256.0 + 18.0 * math.sin(t * 6)
        elif anim_key == "swing":
            rot = 18.0 * math.sin(t * 2)
        elif anim_key == "bounce":
            py = 256.0 - abs(36.0 * math.sin(t * 2))
            sy = 100.0 - 10.0 * (1.0 - abs(math.sin(t * 2)))
        elif anim_key == "rubber":
            sx = 100.0 + 20.0 * math.sin(t * 3)
            sy = 100.0 - 16.0 * math.sin(t * 3)
        elif anim_key == "tada":
            s = 100.0 + 15.0 * math.sin(t * 2)
            sx, sy = s, s
            rot = 12.0 * math.sin(t * 6)
        elif anim_key == "jello":
            sx = 100.0 + 10.0 * math.sin(t * 4)
            sy = 100.0 + 10.0 * math.cos(t * 4)
            rot = 6.0 * math.sin(t * 4)
        elif anim_key == "flash":
            op = 65.0 + 35.0 * math.cos(t * 4)
        elif anim_key == "fade_pulse":
            op = 55.0 + 45.0 * math.cos(t)
        elif anim_key == "zoom_in_out":
            s = 88.0 + 24.0 * (0.5 - 0.5 * math.cos(t))
            sx, sy = s, s
        elif anim_key == "flip_x":
            sx = 100.0 * math.cos(t)
        elif anim_key == "flip_y":
            sy = 100.0 * math.cos(t)
        elif anim_key == "orbit":
            px = 256.0 + 22.0 * math.cos(t)
            py = 256.0 + 22.0 * math.sin(t)
        elif anim_key == "figure8":
            px = 256.0 + 26.0 * math.sin(t)
            py = 256.0 + 14.0 * math.sin(t * 2)
        elif anim_key == "vibrate":
            px = 256.0 + 6.0 * math.sin(t * 15)
            py = 256.0 + 6.0 * math.cos(t * 15)
        elif anim_key == "nod":
            py = 256.0 + 14.0 * math.sin(t * 3)
            rot = 5.0 * math.sin(t * 3)
        elif anim_key == "headshake":
            px = 256.0 + 16.0 * math.sin(t * 4)
            rot = -8.0 * math.sin(t * 4)
        elif anim_key == "wave":
            px = 256.0 + 15.0 * math.sin(t * 2)
            py = 256.0 + 12.0 * math.cos(t * 4)
            rot = 10.0 * math.sin(t * 2)
        elif anim_key == "spiral":
            r = 24.0 * (0.5 - 0.5 * math.cos(t))
            px = 256.0 + r * math.cos(t * 3)
            py = 256.0 + r * math.sin(t * 3)
        elif anim_key == "pendulum_top":
            rot = 22.0 * math.sin(t)
            px = 256.0 - 20.0 * math.sin(t)
        elif anim_key == "squash":
            sx = 100.0 + 22.0 * (0.5 - 0.5 * math.cos(t * 2))
            sy = 100.0 - 22.0 * (0.5 - 0.5 * math.cos(t * 2))
        elif anim_key == "stretch":
            sx = 100.0 - 18.0 * (0.5 - 0.5 * math.cos(t * 2))
            sy = 100.0 + 22.0 * (0.5 - 0.5 * math.cos(t * 2))
        elif anim_key == "blink":
            sy = 15.0 if abs(math.sin(t * 2)) > 0.96 else 100.0
        elif anim_key == "glitch":
            px = 256.0 + (18.0 if math.sin(t * 11) > 0.85 else 0.0)
            sx = 112.0 if math.cos(t * 13) > 0.88 else 100.0
        elif anim_key == "sway_slow":
            rot = 10.0 * math.sin(t)
            px = 256.0 + 10.0 * math.sin(t)
        elif anim_key == "rocking":
            rot = 14.0 * math.sin(t * 2)
            py = 256.0 + 6.0 * math.cos(t * 4)
        elif anim_key == "hop_left":
            px = 256.0 - 20.0 * abs(math.sin(t * 2))
            py = 256.0 - 24.0 * abs(math.sin(t * 2))
        elif anim_key == "hop_right":
            px = 256.0 + 20.0 * abs(math.sin(t * 2))
            py = 256.0 - 24.0 * abs(math.sin(t * 2))
        elif anim_key == "boing":
            s = 100.0 + 18.0 * math.sin(t * 4) * math.cos(t)
            sx, sy = s, 200.0 - s
        elif anim_key == "pop":
            s = 100.0 + 20.0 * max(0.0, math.sin(t * 2))
            sx, sy = s, s
        elif anim_key == "shrink":
            s = 100.0 - 20.0 * (0.5 - 0.5 * math.cos(t))
            sx, sy = s, s
        elif anim_key == "grow":
            s = 100.0 + 18.0 * (0.5 - 0.5 * math.cos(t))
            sx, sy = s, s
        elif anim_key == "tilt_l":
            rot = -15.0 * (0.5 - 0.5 * math.cos(t * 2))
        elif anim_key == "tilt_r":
            rot = 15.0 * (0.5 - 0.5 * math.cos(t * 2))
        elif anim_key == "breathe":
            s = 100.0 + 9.0 * (0.5 - 0.5 * math.cos(t))
            sx, sy = s, s
            py = 256.0 - 6.0 * (0.5 - 0.5 * math.cos(t))
        elif anim_key == "jitter":
            px = 256.0 + 8.0 * math.sin(t * 14)
            rot = 4.0 * math.cos(t * 14)
        elif anim_key == "gallop":
            px = 256.0 + 16.0 * math.sin(t * 2)
            py = 256.0 - 20.0 * abs(math.sin(t * 4))
            rot = 8.0 * math.cos(t * 4)
        elif anim_key == "swirl":
            rot = (f / total_frames) * 360.0
            s = 85.0 + 15.0 * math.cos(t)
            sx, sy = s, s
        elif anim_key == "levitate":
            py = 256.0 - 22.0 * math.sin(t)
            rot = 4.0 * math.cos(t)
        elif anim_key == "tick_tock":
            rot = 16.0 if math.sin(t * 2) >= 0 else -16.0
        elif anim_key == "earthquake":
            px = 256.0 + 14.0 * math.sin(t * 16)
            py = 256.0 + 10.0 * math.cos(t * 19)
        elif anim_key == "radar":
            rot = (f / total_frames) * 360.0
            op = 75.0 + 25.0 * math.sin(t * 3)
        elif anim_key == "strobe":
            op = 100.0 if math.sin(t * 8) >= 0 else 35.0
        elif anim_key == "zen":
            py = 256.0 - 10.0 * math.sin(t)
            s = 100.0 + 4.0 * math.cos(t)
            sx, sy = s, s

        pos_kf.append({"t": f, "s": [round(px, 2), round(py, 2), 0]})
        scale_kf.append({"t": f, "s": [round(sx, 2), round(sy, 2), 100]})
        rot_kf.append({"t": f, "s": [round(rot, 2)]})
        op_kf.append({"t": f, "s": [round(op, 2)]})

    return {
        "o": {"a": 1, "k": op_kf},
        "r": {"a": 1, "k": rot_kf},
        "p": {"a": 1, "k": pos_kf},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 1, "k": scale_kf}
    }

def build_tgs_bytes(raw_bytes, is_svg, anim_key, cached_shapes=None):
    # Автоматический подбор детализации для строгого лимита Telegram <= 60 КБ
    presets = [(64, 12), (52, 10), (40, 8), (32, 6)]
    shapes = cached_shapes

    for idx, (grid, colors) in enumerate(presets):
        if shapes is None or idx > 0:
            shapes = extract_vector_layers(raw_bytes, is_svg=is_svg, max_colors=colors, grid_size=grid)
        lottie_doc = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 180,
            "w": 512,
            "h": 512,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "Art",
                    "sr": 1,
                    "ks": build_transform(anim_key),
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": 180,
                    "st": 0,
                    "bm": 0
                }
            ]
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        tgs_data = gzip.compress(raw_json, compresslevel=9)
        if len(tgs_data) <= 60 * 1024:
            return tgs_data, shapes
    return tgs_data, shapes

# 6. КЛАВИАТУРА ВЫБОРА ИЗ 50 АНИМАЦИЙ
def make_keyboard(page=0):
    per_page = 10
    total_pages = (len(ANIMATIONS) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    subset = ANIMATIONS[start:start + per_page]

    rows = []
    for i in range(0, len(subset), 2):
        row = []
        for key, label in subset[i:i + 2]:
            row.append({"text": label, "callback_data": f"anim:{key}:{page}"})
        rows.append(row)

    nav_row = []
    if page > 0:
        nav_row.append({"text": "⬅️ Назад", "callback_data": f"page:{page - 1}"})
    nav_row.append({"text": f"📄 {page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav_row.append({"text": "Вперед ➡️", "callback_data": f"page:{page + 1}"})
    rows.append(nav_row)

    return {"inline_keyboard": rows}

# 7. ОБРАБОТКА СООБЩЕНИЙ И CALLBACK-ЗАПРОСОВ
def handle_update(upd):
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        user_id = msg.get("from", {}).get("id")

        if user_id not in DEFAULT_ALLOWED:
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": "⛔ Доступ запрещен. Этот бот является приватным."
            })
            return

        text = msg.get("text", "")
        if text.startswith("/start"):
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": (
                    "👋 Отправьте мне картинку (PNG, WEBP, JPG или SVG файлом), "
                    "и я превращу её в плавный анимированный векторный стикер (.tgs, 60 FPS) "
                    "с выбором из 50 эффектов!"
                )
            })
            return

        file_id = None
        is_svg = False

        if "photo" in msg and msg["photo"]:
            file_id = msg["photo"][-1]["file_id"]
        elif "document" in msg:
            doc = msg["document"]
            mime = doc.get("mime_type", "")
            fname = doc.get("file_name", "").lower()
            if mime in ("image/png", "image/webp", "image/jpeg") or fname.endswith((".png", ".webp", ".jpg", ".jpeg")):
                file_id = doc["file_id"]
            elif mime == "image/svg+xml" or fname.endswith(".svg"):
                file_id = doc["file_id"]
                is_svg = True
        elif "sticker" in msg:
            st = msg["sticker"]
            if not st.get("is_animated") and not st.get("is_video"):
                file_id = st["file_id"]

        if not file_id:
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": "🖼️ Пожалуйста, отправьте изображение (PNG, WEBP, JPG или SVG)."
            })
            return

        if is_svg and not HAS_CAIRO:
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": "⚠️ На сервере не установлена библиотека libcairo2 для SVG. Отправьте файл в PNG или WEBP."
            })
            return

        wait_msg = tg_request("sendMessage", {
            "chat_id": chat_id,
            "text": "⏳ Векторизую изображение и собираю первый стикер..."
        })
        wait_id = wait_msg.get("result", {}).get("message_id")

        try:
            raw_bytes, _ = download_tg_file(file_id)
            tgs_bytes, cached_shapes = build_tgs_bytes(raw_bytes, is_svg, "pulse", None)
            USER_CACHE[user_id] = {
                "raw_bytes": raw_bytes,
                "is_svg": is_svg,
                "shapes": cached_shapes
            }
            tg_request(
                "sendSticker",
                payload={
                    "chat_id": chat_id,
                    "reply_markup": json.dumps(make_keyboard(0))
                },
                files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")}
            )
            if wait_id:
                tg_request("deleteMessage", {"chat_id": chat_id, "message_id": wait_id})
        except Exception as exc:
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": f"❌ Ошибка обработки изображения: {exc}"
            })

    elif "callback_query" in upd:
        cb = upd["callback_query"]
        cb_id = cb["id"]
        user_id = cb.get("from", {}).get("id")
        data = cb.get("data", "")
        msg = cb.get("message", {})
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")

        if user_id not in DEFAULT_ALLOWED:
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "⛔ Нет доступа", "show_alert": True})
            return

        if data == "noop":
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data.startswith("page:"):
            page = int(data.split(":")[1])
            tg_request("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": make_keyboard(page)
            })
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data.startswith("anim:"):
            _, anim_key, page_str = data.split(":")
            page = int(page_str)
            cache = USER_CACHE.get(user_id)
            if not cache:
                tg_request("answerCallbackQuery", {
                    "callback_query_id": cb_id,
                    "text": "⚠️ Отправьте картинку заново, кэш сервера обновился.",
                    "show_alert": True
                })
                return

            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "✨ Генерирую эффект..."})
            try:
                tgs_bytes, updated_shapes = build_tgs_bytes(
                    cache["raw_bytes"],
                    cache["is_svg"],
                    anim_key,
                    cache["shapes"]
                )
                cache["shapes"] = updated_shapes
                tg_request(
                    "sendSticker",
                    payload={
                        "chat_id": chat_id,
                        "reply_markup": json.dumps(make_keyboard(page))
                    },
                    files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")}
                )
            except Exception as exc:
                tg_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"❌ Ошибка генерации стикера: {exc}"
                })

# 8. ГЛАВНЫЙ ЦИКЛ POLLING С АВТО-СБРОСОМ ВЕБХУКА
def main():
    if not BOT_TOKEN:
        print("[ERROR] BOT_TOKEN environment variable is missing!", flush=True)
        while True:
            time.sleep(60)

    try:
        tg_request("deleteWebhook", {"drop_pending_updates": False})
        print("[BOT] Webhook cleared, starting long polling...", flush=True)
    except Exception as e:
        print(f"[WARN] Failed to clear webhook: {e}", flush=True)

    offset = 0
    while True:
        try:
            res = tg_request("getUpdates", {"offset": offset, "timeout": 25})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                threading.Thread(target=handle_update, args=(upd,), daemon=True).start()
        except Exception as e:
            print(f"[POLLING ERROR] {e}", flush=True)
            time.sleep(3)

if __name__ == "__main__":
    main()
