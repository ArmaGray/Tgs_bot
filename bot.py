import os
import io
import json
import gzip
import math
import time
import uuid
import threading
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image, ImageChops

# ==========================================
# 0. МГНОВЕННЫЙ ЗАПУСК ПОРТА ДЛЯ RENDER
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

threading.Thread(target=start_health_server, daemon=True).start()

# ==========================================
# 1. НАСТРОЙКИ И КОНСТАНТЫ
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DEFAULT_USERS = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "")
for uid in env_users.replace(";", ",").split(","):
    uid = uid.strip()
    if uid.isdigit():
        DEFAULT_USERS.add(int(uid))

try:
    import cairosvg
    HAS_CAIROSVG = True
except Exception:
    HAS_CAIROSVG = False

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

USER_IMAGES = {}
USER_PAGE = {}

# ==========================================
# 2. HTTP-УТИЛИТЫ TELEGRAM API
# ==========================================
def tg_request(method, data=None, files=None, timeout=30):
    url = f"{API_BASE}/{method}"
    if not files:
        payload = json.dumps(data or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"}
        )
    else:
        boundary = "----WebKitFormBoundary" + uuid.uuid4().hex
        body = bytearray()
        if data:
            for k, v in data.items():
                if v is None:
                    continue
                val_str = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                body.extend(f"--{boundary}\r\n".encode("utf-8"))
                body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
                body.extend(val_str.encode("utf-8"))
                body.extend(b"\r\n")
        for field_name, (filename, file_bytes, content_type) in files.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
            )
            body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
            body.extend(file_bytes)
            body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))
        req = urllib.request.Request(
            url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
        )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        try:
            return json.loads(err_body)
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}: {err_body}"}
    except Exception as e:
        return {"ok": False, "description": str(e)}

def download_tg_file(file_path):
    url = f"{FILE_BASE}/{file_path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read()

# ==========================================
# 3. ПОДГОТОВКА И ВЕКТОРИЗАЦИЯ КАРТИНКИ В ЧИСТЫЕ LOTTIE-ФИГУРЫ
# ==========================================
def prepare_sticker_image(raw_bytes):
    if b"<svg" in raw_bytes[:500].lower() and HAS_CAIROSVG:
        raw_bytes = cairosvg.svg2png(bytestring=raw_bytes, output_width=512, output_height=512)

    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")

    # Если нет альфа-канала, удаляем однотонный фон по краям
    alpha = img.getchannel("A")
    if alpha.getextrema() == (255, 255):
        w, h = img.size
        corners = [
            img.getpixel((0, 0)),
            img.getpixel((w - 1, 0)),
            img.getpixel((0, h - 1)),
            img.getpixel((w - 1, h - 1)),
        ]
        bg = corners[0]
        matches = sum(
            1 for c in corners
            if abs(c[0] - bg[0]) < 25 and abs(c[1] - bg[1]) < 25 and abs(c[2] - bg[2]) < 25
        )
        if matches >= 3:
            bg_img = Image.new("RGBA", img.size, bg)
            diff = ImageChops.difference(img.convert("RGB"), bg_img.convert("RGB")).convert("L")
            mask = diff.point(lambda p: 0 if p < 24 else 255)
            img.putalpha(mask)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    # Размещаем по центру холста 512x512 с запасом для движения/вращения
    target_inner = 380
    w, h = img.size
    scale = min(target_inner / max(w, 1), target_inner / max(h, 1))
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))
    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    offset_x = (512 - new_w) // 2
    offset_y = (512 - new_h) // 2
    canvas.paste(img, (offset_x, offset_y), img)
    return canvas

def vectorize_image_to_lottie_shapes(pil_img, grid_size=64, max_colors=24):
    # ВАЖНО: Движок Telegram rlottie (который рендерит .tgs стикеры)
    # ПОЛНОСТЬЮ ИГНОРИРУЕТ растровые assets (ty: 2 / data:image/webp;base64) из соображений безопасности!
    # Именно поэтому стикер с base64-картинкой отображался в Telegram пустым прозрачным квадратом!
    # Чтобы стикер гарантированно отображался в Telegram на iOS/Android/Desktop,
    # изображение преобразуется в настоящие векторные Lottie-слои (ty: 4, rect + fill) с RLE-объединением!

    small = pil_img.resize((grid_size, grid_size), Image.Resampling.BILINEAR)
    # Квантование цветов для компактного и чистого вектора
    rgb_quant = small.convert("RGB").quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT).convert("RGB")
    alpha_band = small.getchannel("A")

    cell = 512.0 / grid_size
    color_groups = {}  # (r, g, b) -> list of (x, y, w, h)

    for row in range(grid_size):
        col = 0
        while col < grid_size:
            a = alpha_band.getpixel((col, row))
            if a < 110:
                col += 1
                continue
            rgb = rgb_quant.getpixel((col, row))
            # Объединяем подряд идущие пиксели одинакового цвета по горизонтали (RLE)
            run = 1
            while col + run < grid_size:
                a2 = alpha_band.getpixel((col + run, row))
                if a2 < 110:
                    break
                if rgb_quant.getpixel((col + run, row)) != rgb:
                    break
                run += 1

            rx = round(col * cell + (run * cell) / 2.0 - 256.0, 2)
            ry = round(row * cell + cell / 2.0 - 256.0, 2)
            rw = round(run * cell + 0.35, 2)  # Небольшое перекрытие 0.35px убирает микрощели
            rh = round(cell + 0.35, 2)
            color_groups.setdefault(rgb, []).append((rx, ry, rw, rh))
            col += run

    shapes = []
    for (r, g, b), rects in color_groups.items():
        group_items = []
        for rx, ry, rw, rh in rects:
            group_items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [rw, rh]},
                "p": {"a": 0, "k": [rx, ry]},
                "r": {"a": 0, "k": 0},
                "nm": "R"
            })
        group_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "nm": "F"
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
            "nm": "T"
        })
        shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": "G"
        })

    return shapes

# ==========================================
# 4. 50 АНИМАЦИЙ В ФОРМАТЕ TGS (LOTTIE 512x512, 60 FPS)
# ==========================================
EFFECTS = [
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
    ("flip_x", "🪞 Флип X"),
    ("flip_y", "🔄 Флип Y"),
    ("orbit", "🪐 Орбита"),
    ("pop_in", "💥 Появление"),
    ("blink", "✨ Мигание"),
    ("swing", "🪢 Качели"),
    ("tada", "🎉 Та-дам"),
    ("rubber", "🧲 Резинка"),
    ("slide_lr", "↔️ Влево-вправо"),

    ("slide_ud", "↕️ Вверх-вниз"),
    ("spiral", "🌪️ Спираль"),
    ("glitch", "📺 Глитч"),
    ("wave", "🌊 Волна"),
    ("squash", "🥞 Сплющивание"),
    ("stretch", "🦒 Вытягивание"),
    ("tilt_l", "↖️ Наклон влево"),
    ("tilt_r", "↗️ Наклон вправо"),
    ("bounce_fast", "⚡ Быстрый прыжок"),
    ("spin_ccw", "🔃 Вращение влево"),

    ("tremble", "❄️ Дрожь"),
    ("breathe", "🧘 Дыхание"),
    ("nod", "🙂 Кивок"),
    ("headshake", "🙅 Нет-нет"),
    ("hop", "🐇 Подскок"),
    ("sway", "🌿 Колыхание"),
    ("rock", "🎸 Рок-кач"),
    ("twirl", "💃 Пируэт"),
    ("flash", "📸 Вспышка"),
    ("fade_wave", "👻 Призрак"),

    ("zoom_pulse", "🎯 Зум-пульс"),
    ("diagonal", "📐 Диагональ"),
    ("figure8", "♾️ Восьмёрка"),
    ("spring", "🌀 Пружина"),
    ("drop", "💧 Падение"),
    ("levitate", "🛸 Левитация"),
    ("vibrate", "📳 Вибрация"),
    ("pendulum_fast", "⏱️ Тик-так"),
    ("elastic", "🪀 Йо-йо"),
    ("party", "🥳 Вечеринка"),
]

def build_keyframes(effect_id, total_frames=120):
    steps = 24
    pos_kf = []
    scale_kf = []
    rot_kf = []
    op_kf = []

    for i in range(steps + 1):
        t = int(round(i * total_frames / steps))
        u = i / steps
        ang = 2.0 * math.pi * u

        cx, cy = 256.0, 256.0
        sx, sy = 100.0, 100.0
        rot = 0.0
        op = 100.0

        if effect_id == "pulse":
            k = 100.0 + 14.0 * math.sin(ang)
            sx, sy = k, k
        elif effect_id == "bounce":
            cy = 256.0 - 55.0 * abs(math.sin(ang))
            squash = 10.0 * math.cos(2.0 * ang)
            sx, sy = 100.0 + squash, 100.0 - squash
        elif effect_id == "spin":
            rot = 360.0 * u
        elif effect_id == "spin_ccw":
            rot = -360.0 * u
        elif effect_id == "shake":
            cx = 256.0 + 22.0 * math.sin(6.0 * ang)
        elif effect_id == "tremble":
            cx = 256.0 + 10.0 * math.sin(10.0 * ang)
            cy = 256.0 + 6.0 * math.cos(10.0 * ang)
        elif effect_id == "vibrate":
            cx = 256.0 + 14.0 * math.sin(12.0 * ang)
            rot = 4.0 * math.cos(12.0 * ang)
        elif effect_id == "float":
            cy = 256.0 + 28.0 * math.sin(ang)
            rot = 4.0 * math.cos(ang)
        elif effect_id == "levitate":
            cy = 256.0 - 20.0 + 24.0 * math.sin(ang)
            sx = 100.0 + 5.0 * math.sin(ang)
            sy = 100.0 + 5.0 * math.sin(ang)
        elif effect_id == "jelly":
            sx = 100.0 + 18.0 * math.sin(2.0 * ang)
            sy = 100.0 - 18.0 * math.sin(2.0 * ang)
        elif effect_id == "rubber":
            sx = 100.0 + 24.0 * math.sin(ang) * math.cos(ang)
            sy = 100.0 - 20.0 * math.sin(ang) * math.cos(ang)
        elif effect_id == "pendulum":
            rot = 22.0 * math.sin(ang)
        elif effect_id == "pendulum_fast":
            rot = 18.0 * math.sin(3.0 * ang)
        elif effect_id == "heartbeat":
            beat = math.exp(-((u - 0.2) ** 2) / 0.005) + 0.7 * math.exp(-((u - 0.42) ** 2) / 0.005)
            k = 100.0 + 22.0 * beat
            sx, sy = k, k
        elif effect_id == "wobble":
            cx = 256.0 + 24.0 * math.sin(ang)
            rot = 14.0 * math.sin(ang)
        elif effect_id == "zoom_in":
            k = 85.0 + 30.0 * (0.5 - 0.5 * math.cos(ang))
            sx, sy = k, k
        elif effect_id == "zoom_out":
            k = 115.0 - 30.0 * (0.5 - 0.5 * math.cos(ang))
            sx, sy = k, k
        elif effect_id == "flip_x":
            sx = 100.0 * math.cos(ang)
            if abs(sx) < 5.0:
                sx = 5.0 if sx >= 0 else -5.0
        elif effect_id == "flip_y":
            sy = 100.0 * math.cos(ang)
            if abs(sy) < 5.0:
                sy = 5.0 if sy >= 0 else -5.0
        elif effect_id == "orbit":
            cx = 256.0 + 36.0 * math.cos(ang)
            cy = 256.0 + 36.0 * math.sin(ang)
        elif effect_id == "pop_in":
            k = 100.0 * (0.3 + 0.7 * abs(math.sin(ang * 0.5))) + 15.0 * math.sin(2.0 * ang)
            sx, sy = k, k
        elif effect_id == "blink":
            op = 65.0 + 35.0 * math.cos(2.0 * ang)
        elif effect_id == "fade_wave":
            op = 55.0 + 45.0 * math.cos(ang)
            cy = 256.0 + 18.0 * math.sin(ang)
        elif effect_id == "flash":
            op = 35.0 + 65.0 * abs(math.cos(3.0 * ang))
        elif effect_id == "swing":
            rot = 18.0 * math.sin(ang)
            cx = 256.0 + 18.0 * math.sin(ang)
        elif effect_id == "tada":
            k = 100.0 + 14.0 * math.sin(ang)
            sx, sy = k, k
            rot = 14.0 * math.sin(4.0 * ang)
        elif effect_id == "slide_lr":
            cx = 256.0 + 45.0 * math.sin(ang)
        elif effect_id == "slide_ud":
            cy = 256.0 + 45.0 * math.sin(ang)
        elif effect_id == "spiral":
            r = 35.0 * math.sin(ang)
            cx = 256.0 + r * math.cos(2.0 * ang)
            cy = 256.0 + r * math.sin(2.0 * ang)
            rot = 360.0 * u
        elif effect_id == "glitch":
            cx = 256.0 + (22.0 if i % 4 == 1 else (-18.0 if i % 5 == 2 else 0.0))
            sx = 100.0 + (12.0 if i % 3 == 0 else -6.0)
        elif effect_id == "wave":
            cx = 256.0 + 25.0 * math.sin(ang)
            cy = 256.0 + 18.0 * math.sin(2.0 * ang)
            rot = 8.0 * math.cos(ang)
        elif effect_id == "squash":
            cy = 256.0 + 22.0 * (0.5 - 0.5 * math.cos(ang))
            sx = 100.0 + 22.0 * (0.5 - 0.5 * math.cos(ang))
            sy = 100.0 - 22.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "stretch":
            cy = 256.0 - 22.0 * (0.5 - 0.5 * math.cos(ang))
            sx = 100.0 - 16.0 * (0.5 - 0.5 * math.cos(ang))
            sy = 100.0 + 24.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "tilt_l":
            rot = -15.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "tilt_r":
            rot = 15.0 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "bounce_fast":
            cy = 256.0 - 45.0 * abs(math.sin(2.0 * ang))
        elif effect_id == "breathe":
            k = 100.0 + 10.0 * math.sin(ang)
            sx, sy = k, k
            cy = 256.0 - 8.0 * math.sin(ang)
        elif effect_id == "nod":
            cy = 256.0 + 24.0 * abs(math.sin(2.0 * ang))
            sy = 100.0 - 8.0 * abs(math.sin(2.0 * ang))
        elif effect_id == "headshake":
            cx = 256.0 + 28.0 * math.sin(2.0 * ang)
            rot = 8.0 * math.sin(2.0 * ang)
        elif effect_id == "hop":
            cy = 256.0 - 40.0 * abs(math.sin(ang))
            cx = 256.0 + 24.0 * math.sin(ang)
        elif effect_id == "sway":
            rot = 10.0 * math.sin(ang)
            cx = 256.0 + 12.0 * math.sin(ang)
        elif effect_id == "rock":
            rot = 16.0 * math.sin(2.0 * ang)
            k = 100.0 + 8.0 * abs(math.sin(2.0 * ang))
            sx, sy = k, k
        elif effect_id == "twirl":
            rot = 360.0 * u
            k = 100.0 - 20.0 * math.sin(ang)
            sx, sy = k, k
        elif effect_id == "zoom_pulse":
            k = 100.0 + 18.0 * math.sin(2.0 * ang)
            sx, sy = k, k
        elif effect_id == "diagonal":
            cx = 256.0 + 34.0 * math.sin(ang)
            cy = 256.0 + 34.0 * math.sin(ang)
        elif effect_id == "figure8":
            cx = 256.0 + 44.0 * math.sin(ang)
            cy = 256.0 + 24.0 * math.sin(2.0 * ang)
        elif effect_id == "spring":
            cy = 256.0 - 38.0 * math.sin(2.0 * ang) * (1.0 - 0.3 * u)
        elif effect_id == "drop":
            cy = 256.0 - 45.0 * math.cos(ang)
        elif effect_id == "elastic":
            sx = 100.0 + 20.0 * math.sin(2.0 * ang)
            sy = 100.0 + 20.0 * math.cos(2.0 * ang)
        elif effect_id == "party":
            rot = 20.0 * math.sin(2.0 * ang)
            cy = 256.0 - 30.0 * abs(math.sin(2.0 * ang))
            k = 100.0 + 12.0 * math.cos(2.0 * ang)
            sx, sy = k, k

        def make_kf(val_list):
            if i == steps:
                return {"t": t, "s": val_list}
            return {
                "t": t,
                "s": val_list,
                "i": {"x": [0.667] * len(val_list), "y": [1.0] * len(val_list)},
                "o": {"x": [0.333] * len(val_list), "y": [0.0] * len(val_list)},
            }

        pos_kf.append(make_kf([round(cx, 2), round(cy, 2), 0]))
        scale_kf.append(make_kf([round(sx, 2), round(sy, 2), 100]))
        rot_kf.append(make_kf([round(rot, 2)]))
        op_kf.append(make_kf([round(op, 2)]))

    return pos_kf, scale_kf, rot_kf, op_kf

def build_tgs_bytes(pil_img, effect_id):
    # Подбор детализации вектора, чтобы файл .tgs гарантированно укладывался в <= 60 КБ
    profiles = [
        (72, 28),
        (60, 22),
        (48, 16),
        (36, 12),
    ]

    pos_kf, scale_kf, rot_kf, op_kf = build_keyframes(effect_id, total_frames=120)
    last_gz = b""

    for grid_sz, colors_cnt in profiles:
        shapes = vectorize_image_to_lottie_shapes(pil_img, grid_size=grid_sz, max_colors=colors_cnt)
        lottie_json = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Sticker",
            "ddd": 0,
            "tgs": 1,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorLayer",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 1, "k": op_kf},
                        "r": {"a": 1, "k": rot_kf},
                        "p": {"a": 1, "k": pos_kf},
                        "a": {"a": 0, "k": [0, 0, 0]},
                        "s": {"a": 1, "k": scale_kf},
                    },
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }
        raw_json = json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        last_gz = gz_bytes
        if len(gz_bytes) <= 60 * 1024:
            return gz_bytes

    return last_gz

# ==========================================
# 5. ОТПРАВКА НАСТОЯЩЕГО АНИМИРОВАННОГО СТИКЕРА БЕЗ СОЗДАНИЯ НАБОРА
# ==========================================
def send_real_animated_sticker(chat_id, tgs_bytes, caption_text):
    # Отправляем .tgs напрямую через sendSticker без создания каких-либо стикерпаков
    res = tg_request(
        "sendSticker",
        data={
            "chat_id": chat_id,
            "emoji": "✨"
        },
        files={
            "sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")
        }
    )
    if res.get("ok"):
        tg_request("sendMessage", {"chat_id": chat_id, "text": caption_text})
        return True, ""
    return False, res.get("description", "Неизвестная ошибка Telegram API")

# ==========================================
# 6. КЛАВИАТУРА (5 СТРАНИЦ ПО 10 ЭФФЕКТОВ)
# ==========================================
def build_effects_keyboard(page=0):
    total_pages = (len(EFFECTS) + 9) // 10
    page = max(0, min(page, total_pages - 1))
    start = page * 10
    chunk = EFFECTS[start:start + 10]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff_id, eff_title in chunk[i:i + 2]:
            row.append({"text": eff_title, "callback_data": f"eff:{eff_id}"})
        rows.append(row)

    prev_page = (page - 1) % total_pages
    next_page = (page + 1) % total_pages
    rows.append([
        {"text": "◀️ Назад", "callback_data": f"page:{prev_page}"},
        {"text": f"📄 {page + 1}/{total_pages}", "callback_data": "noop"},
        {"text": "Вперёд ▶️", "callback_data": f"page:{next_page}"},
    ])
    return {"inline_keyboard": rows}

# ==========================================
# 7. ОБРАБОТЧИК СООБЩЕНИЙ И КОЛЛБЭКОВ
# ==========================================
def handle_update(upd):
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        user_id = msg.get("from", {}).get("id", 0)

        if user_id not in DEFAULT_USERS:
            tg_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Доступ запрещён."})
            return

        text = msg.get("text", "")
        if text.startswith("/start"):
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": (
                    "👋 Пришлите картинку (фото, PNG с прозрачностью или файл).\n"
                    "Я превращу её в настоящий анимированный стикер (.tgs, 60 FPS) без создания наборов — "
                    "выберите любой из 50 эффектов!"
                )
            })
            return

        file_id = None
        if "photo" in msg and msg["photo"]:
            file_id = msg["photo"][-1]["file_id"]
        elif "document" in msg:
            mime = msg["document"].get("mime_type", "")
            fname = msg["document"].get("file_name", "").lower()
            if mime.startswith("image/") or fname.endswith((".png", ".webp", ".jpg", ".jpeg", ".svg")):
                file_id = msg["document"]["file_id"]
        elif "sticker" in msg and not msg["sticker"].get("is_animated") and not msg["sticker"].get("is_video"):
            file_id = msg["sticker"]["file_id"]

        if not file_id:
            tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": "🖼 Пожалуйста, отправьте изображение (фото или PNG/WEBP/JPG/SVG файл)."
            })
            return

        tg_request("sendMessage", {"chat_id": chat_id, "text": "⏳ Обрабатываю изображение..."})
        f_info = tg_request("getFile", {"file_id": file_id})
        if not f_info.get("ok"):
            tg_request("sendMessage", {"chat_id": chat_id, "text": "❌ Не удалось скачать изображение."})
            return

        raw_bytes = download_tg_file(f_info["result"]["file_path"])
        try:
            prepared_img = prepare_sticker_image(raw_bytes)
        except Exception as e:
            tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка обработки картинки: {e}"})
            return

        USER_IMAGES[user_id] = prepared_img
        USER_PAGE[user_id] = 0

        tg_request("sendMessage", {
            "chat_id": chat_id,
            "text": "✅ Картинка готова! Выберите анимацию (50 эффектов):",
            "reply_markup": build_effects_keyboard(0)
        })

    elif "callback_query" in upd:
        cq = upd["callback_query"]
        cq_id = cq["id"]
        user_id = cq.get("from", {}).get("id", 0)
        msg = cq.get("message", {})
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")
        data = cq.get("data", "")

        if user_id not in DEFAULT_USERS:
            tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "⛔ Нет доступа", "show_alert": True})
            return

        if data == "noop":
            tg_request("answerCallbackQuery", {"callback_query_id": cq_id})
            return

        if data.startswith("page:"):
            page = int(data.split(":", 1)[1])
            USER_PAGE[user_id] = page
            tg_request("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": build_effects_keyboard(page)
            })
            tg_request("answerCallbackQuery", {"callback_query_id": cq_id})
            return

        if data.startswith("eff:"):
            eff_id = data.split(":", 1)[1]
            if user_id not in USER_IMAGES:
                tg_request("answerCallbackQuery", {
                    "callback_query_id": cq_id,
                    "text": "Сначала отправьте картинку!",
                    "show_alert": True
                })
                return

            eff_name = dict(EFFECTS).get(eff_id, eff_id)
            tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": f"Генерирую: {eff_name}..."})

            tgs_bytes = build_tgs_bytes(USER_IMAGES[user_id], eff_id)
            kb_size = round(len(tgs_bytes) / 1024.0, 1)
            caption = f"✨ Эффект: {eff_name} ({kb_size} КБ, 60 FPS)"

            ok, err = send_real_animated_sticker(chat_id, tgs_bytes, caption)
            if not ok:
                tg_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"⚠️ Ошибка отправки стикера: {err}"
                })

# ==========================================
# 8. ОСНОВНОЙ ЦИКЛ POLLING
# ==========================================
def main():
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN is not set!")
        while True:
            time.sleep(60)

    me = tg_request("getMe")
    if me.get("ok"):
        print(f"Bot @{me['result'].get('username', '')} started successfully.")

    offset = 0
    while True:
        try:
            updates = tg_request("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            if updates.get("ok"):
                for upd in updates.get("result", []):
                    offset = upd["update_id"] + 1
                    threading.Thread(target=handle_update, args=(upd,), daemon=True).start()
            else:
                time.sleep(2)
        except Exception:
            time.sleep(3)

if __name__ == "__main__":
    main()
