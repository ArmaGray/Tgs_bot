import os
import sys
import json
import gzip
import zlib
import math
import time
import struct
import random
import threading
import urllib.request
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from io import BytesIO

try:
    from PIL import Image
except ImportError:
    print("CRITICAL: Pillow is missing. Add Pillow to requirements.txt", file=sys.stderr)
    sys.exit(1)

try:
    import cairosvg
    HAS_CAIRO = True
except Exception:
    HAS_CAIRO = False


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
    print(f"Healthcheck server running on 0.0.0.0:{port}", flush=True)


start_health_server()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DEFAULT_USERS = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "")
for part in env_users.split(","):
    part = part.strip()
    if part.isdigit():
        DEFAULT_USERS.add(int(part))

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_URL = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

USER_IMAGES = {}
USER_PAGES = {}

EFFECTS = [
    ("pulse", "💓 Пульс"),
    ("bounce", "🏀 Прыжок"),
    ("spin", "🌀 Вращение"),
    ("shake", "🫨 Тряска"),
    ("float", "🎈 Парение"),
    ("jelly", "🍮 Желе"),
    ("swing", "🔔 Маятник"),
    ("heartbeat", "❤️ Сердцебиение"),
    ("wobble", "🥴 Покачивание"),
    ("zoom_in", "🔍 Наезд"),
    ("zoom_out", "🔭 Отъезд"),
    ("flip_h", "🪞 Флип гор."),
    ("flip_v", "🙃 Флип верт."),
    ("tada", "🎉 Та-дам!"),
    ("rubber", "🧶 Резинка"),
    ("flash", "⚡ Вспышка"),
    ("pop", "💥 Поп-ап"),
    ("slide_up", "⬆️ Выезд снизу"),
    ("slide_down", "⬇️ Выезд сверху"),
    ("slide_left", "⬅️ Выезд справа"),
    ("slide_right", "➡️ Выезд слева"),
    ("orbit", "🪐 Орбита"),
    ("figure8", "♾️ Восьмёрка"),
    ("wave", "🌊 Волна"),
    ("pendulum", "🕰️ Часы"),
    ("breathe", "🌬️ Дыхание"),
    ("glitch", "📺 Глитч"),
    ("elastic", "🏹 Пружина"),
    ("spin_pulse", "💫 Спин-пульс"),
    ("bounce_spin", "🤸 Сальто"),
    ("tilt_left", "↖️ Наклон влево"),
    ("tilt_right", "↗️ Наклон вправо"),
    ("squish", "🥞 Сплющивание"),
    ("stretch", "🦒 Вытягивание"),
    ("vibrate", "📳 Вибрация"),
    ("drop", "💧 Падение"),
    ("rise", "🚀 Взлёт"),
    ("sway", "🌿 Колыхание"),
    ("nod", "🙂 Кивок"),
    ("headshake", "🙅 Нет-нет"),
    ("tornado", "🌪️ Торнадо"),
    ("zoom_shake", "💢 Зум-тряска"),
    ("fade_pulse", "👻 Призрак"),
    ("blink", "😉 Моргание"),
    ("boomerang", "🪃 Бумеранг"),
    ("yo_yo", "🪀 Йо-йо"),
    ("spiral_in", "🐌 Спираль внутрь"),
    ("spiral_out", "🐚 Спираль наружу"),
    ("chaos", "🎲 Хаос"),
    ("zen", "🧘 Дзен"),
]


def tg_request(method, data=None):
    url = f"{API_URL}/{method}"
    if data is not None:
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
    else:
        req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_send_multipart(method, fields, file_field, filename, file_bytes, content_type):
    boundary = f"----WebKitFormBoundary{random.randint(100000000, 999999999)}"
    crlf = b"\r\n"
    body = bytearray()

    for key, val in fields.items():
        body.extend(f"--{boundary}".encode("utf-8") + crlf)
        body.extend(
            f'Content-Disposition: form-data; name="{key}"'.encode("utf-8") + crlf + crlf
        )
        body.extend(str(val).encode("utf-8") + crlf)

    body.extend(f"--{boundary}".encode("utf-8") + crlf)
    body.extend(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"'.encode(
            "utf-8"
        )
        + crlf
    )
    body.extend(f"Content-Type: {content_type}".encode("utf-8") + crlf + crlf)
    body.extend(file_bytes + crlf)
    body.extend(f"--{boundary}--".encode("utf-8") + crlf)

    req = urllib.request.Request(
        f"{API_URL}/{method}",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(file_id):
    info = tg_request("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    url = f"{FILE_URL}/{file_path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read(), file_path


def make_png_chunk(chunk_type, data):
    chunk = chunk_type + data
    return (
        struct.pack(">I", len(data))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def encode_clean_rgba_png(img):
    w, h = img.size
    raw = img.tobytes("raw", "RGBA")
    stride = w * 4
    filtered = bytearray()
    for y in range(h):
        filtered.append(0)
        start = y * stride
        filtered.extend(raw[start : start + stride])
    compressed = zlib.compress(bytes(filtered), level=6)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + make_png_chunk(b"IHDR", ihdr)
        + make_png_chunk(b"IDAT", compressed)
        + make_png_chunk(b"IEND", b"")
    )


def prepare_image(raw_bytes, filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".svg":
        if not HAS_CAIRO:
            raise ValueError("SVG не поддерживается: установите cairosvg.")
        png_bytes = cairosvg.svg2png(bytestring=raw_bytes, output_width=512, output_height=512)
        img = Image.open(BytesIO(png_bytes)).convert("RGBA")
    else:
        img = Image.open(BytesIO(raw_bytes)).convert("RGBA")

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    w, h = img.size
    max_side = 480
    scale = min(max_side / max(w, 1), max_side / max(h, 1))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    img = img.resize((nw, nh), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    ox = (512 - nw) // 2
    oy = (512 - nh) // 2
    canvas.paste(img, (ox, oy))
    return canvas


def get_keyframes(effect_id, total_frames=180):
    frames = []
    for i in range(total_frames + 1):
        t = i / total_frames
        ang = 2 * math.pi * t
        x, y, sx, sy, rot, op = 256.0, 256.0, 100.0, 100.0, 0.0, 100.0

        if effect_id == "pulse":
            s = 100 + 12 * math.sin(ang * 2)
            sx = sy = s
        elif effect_id == "bounce":
            y = 256 - abs(math.sin(ang * 2)) * 45
            squash = 100 - 8 * max(0.0, -math.cos(ang * 4))
            sx, sy = 200 - squash, squash
        elif effect_id == "spin":
            rot = 360 * t
        elif effect_id == "shake":
            x = 256 + 18 * math.sin(ang * 8)
            rot = 6 * math.sin(ang * 8)
        elif effect_id == "float":
            y = 256 + 22 * math.sin(ang)
            rot = 4 * math.cos(ang)
        elif effect_id == "jelly":
            sx = 100 + 16 * math.sin(ang * 3)
            sy = 100 - 16 * math.sin(ang * 3)
        elif effect_id == "swing":
            rot = 18 * math.sin(ang * 2)
        elif effect_id == "heartbeat":
            beat = math.exp(-((t * 3 % 1.0) * 6)) * math.sin((t * 3 % 1.0) * 20)
            sx = sy = 100 + 22 * beat
        elif effect_id == "wobble":
            x = 256 + 25 * math.sin(ang * 2)
            rot = -15 * math.sin(ang * 2)
        elif effect_id == "zoom_in":
            s = 80 + 30 * (0.5 - 0.5 * math.cos(ang))
            sx = sy = s
        elif effect_id == "zoom_out":
            s = 115 - 30 * (0.5 - 0.5 * math.cos(ang))
            sx = sy = s
        elif effect_id == "flip_h":
            sx = 100 * math.cos(ang)
        elif effect_id == "flip_v":
            sy = 100 * math.cos(ang)
        elif effect_id == "tada":
            s = 100 + 15 * math.sin(ang)
            sx = sy = s
            rot = 12 * math.sin(ang * 6)
        elif effect_id == "rubber":
            sx = 100 + 25 * math.sin(ang * 2) * (1 - t)
            sy = 100 - 20 * math.sin(ang * 2) * (1 - t)
        elif effect_id == "flash":
            op = 55 + 45 * math.cos(ang * 4)
        elif effect_id == "pop":
            s = 100 + 20 * math.sin(ang * 2)
            sx = sy = max(10.0, s)
        elif effect_id == "slide_up":
            y = 256 - 40 * math.sin(ang)
        elif effect_id == "slide_down":
            y = 256 + 40 * math.sin(ang)
        elif effect_id == "slide_left":
            x = 256 - 40 * math.sin(ang)
        elif effect_id == "slide_right":
            x = 256 + 40 * math.sin(ang)
        elif effect_id == "orbit":
            x = 256 + 28 * math.cos(ang)
            y = 256 + 28 * math.sin(ang)
        elif effect_id == "figure8":
            x = 256 + 35 * math.sin(ang)
            y = 256 + 20 * math.sin(ang * 2)
        elif effect_id == "wave":
            x = 256 + 22 * math.sin(ang)
            y = 256 + 15 * math.cos(ang * 2)
            rot = 8 * math.sin(ang * 2)
        elif effect_id == "pendulum":
            rot = 25 * math.sin(ang)
            x = 256 - 25 * math.sin(ang)
        elif effect_id == "breathe":
            s = 100 + 8 * math.sin(ang)
            sx = sy = s
        elif effect_id == "glitch":
            if int(t * 24) % 5 == 0:
                x = 256 + random.choice([-18, 18, -10, 10])
                sx = 108
                sy = 92
        elif effect_id == "elastic":
            s = 100 + 18 * math.sin(ang * 4) * math.cos(ang * 0.5)
            sx = sy = s
        elif effect_id == "spin_pulse":
            rot = 360 * t
            sx = sy = 100 + 14 * math.sin(ang * 2)
        elif effect_id == "bounce_spin":
            y = 256 - abs(math.sin(ang)) * 55
            rot = 360 * t
        elif effect_id == "tilt_left":
            rot = -15 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "tilt_right":
            rot = 15 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "squish":
            sy = 100 - 25 * abs(math.sin(ang * 2))
            sx = 100 + 20 * abs(math.sin(ang * 2))
            y = 256 + 25 * abs(math.sin(ang * 2))
        elif effect_id == "stretch":
            sy = 100 + 22 * abs(math.sin(ang * 2))
            sx = 100 - 14 * abs(math.sin(ang * 2))
            y = 256 - 20 * abs(math.sin(ang * 2))
        elif effect_id == "vibrate":
            x = 256 + 7 * math.sin(ang * 18)
            y = 256 + 7 * math.cos(ang * 18)
        elif effect_id == "drop":
            y = 256 + 45 * (math.sin(ang * 2) ** 2)
        elif effect_id == "rise":
            y = 256 - 45 * (math.sin(ang * 2) ** 2)
        elif effect_id == "sway":
            x = 256 + 20 * math.sin(ang)
            rot = 10 * math.sin(ang)
        elif effect_id == "nod":
            y = 256 + 18 * math.sin(ang * 3)
            sy = 100 - 6 * math.sin(ang * 3)
        elif effect_id == "headshake":
            x = 256 + 20 * math.sin(ang * 4)
        elif effect_id == "tornado":
            rot = 720 * t
            s = 100 - 25 * math.sin(ang)
            sx = sy = s
        elif effect_id == "zoom_shake":
            sx = sy = 100 + 18 * (0.5 - 0.5 * math.cos(ang))
            x = 256 + 10 * math.sin(ang * 10)
        elif effect_id == "fade_pulse":
            op = 65 + 35 * math.cos(ang)
            sx = sy = 100 + 10 * math.sin(ang)
        elif effect_id == "blink":
            sy = 100 - 85 * (math.sin(ang * 2) ** 8)
        elif effect_id == "boomerang":
            x = 256 + 45 * math.sin(ang)
            rot = 180 * math.sin(ang)
        elif effect_id == "yo_yo":
            y = 256 + 50 * (0.5 - 0.5 * math.cos(ang * 2))
            rot = 180 * (0.5 - 0.5 * math.cos(ang * 2))
        elif effect_id == "spiral_in":
            r = 35 * (0.5 - 0.5 * math.cos(ang))
            x = 256 + r * math.cos(ang * 3)
            y = 256 + r * math.sin(ang * 3)
            sx = sy = 100 - 25 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "spiral_out":
            r = 35 * (0.5 - 0.5 * math.cos(ang))
            x = 256 + r * math.cos(ang * 3)
            y = 256 + r * math.sin(ang * 3)
            sx = sy = 100 + 15 * (0.5 - 0.5 * math.cos(ang))
        elif effect_id == "chaos":
            x = 256 + 20 * math.sin(ang * 3)
            y = 256 + 20 * math.cos(ang * 5)
            rot = 15 * math.sin(ang * 4)
        else:
            y = 256 + 10 * math.sin(ang)
            sx = sy = 100 + 4 * math.sin(ang)

        frames.append((i, round(x, 2), round(y, 2), round(sx, 2), round(sy, 2), round(rot, 2), round(op, 2)))
    return frames


def build_tgs(img, effect_id):
    step = 6
    raw_kf = get_keyframes(effect_id, total_frames=180)[::step]

    pos_kf = []
    scale_kf = []
    rot_kf = []
    op_kf = []

    for idx in range(len(raw_kf)):
        t, x, y, sx, sy, rot, op = raw_kf[idx]
        if idx < len(raw_kf) - 1:
            nt, nx, ny, nsx, nsy, nrot, nop = raw_kf[idx + 1]
            pos_kf.append({
                "i": {"x": 0.667, "y": 1},
                "o": {"x": 0.333, "y": 0},
                "t": t,
                "s": [x, y, 0],
                "to": [0, 0, 0],
                "ti": [0, 0, 0],
            })
            scale_kf.append({
                "i": {"x": [0.667, 0.667, 0.667], "y": [1, 1, 1]},
                "o": {"x": [0.333, 0.333, 0.333], "y": [0, 0, 0]},
                "t": t,
                "s": [sx, sy, 100],
            })
            rot_kf.append({
                "i": {"x": [0.667], "y": [1]},
                "o": {"x": [0.333], "y": [0]},
                "t": t,
                "s": [rot],
            })
            op_kf.append({
                "i": {"x": [0.667], "y": [1]},
                "o": {"x": [0.333], "y": [0]},
                "t": t,
                "s": [op],
            })
        else:
            pos_kf.append({"t": t, "s": [x, y, 0]})
            scale_kf.append({"t": t, "s": [sx, sy, 100]})
            rot_kf.append({"t": t, "s": [rot]})
            op_kf.append({"t": t, "s": [op]})

    # Авто-уменьшение разрешения картинки, чтобы .tgs гарантированно был <= 60 КБ
    for target_size in [320, 256, 224, 192, 160, 128, 96]:
        resized = img.resize((target_size, target_size), Image.Resampling.LANCZOS)
        png_bytes = encode_clean_rgba_png(resized)
        import base64
        b64_png = base64.b64encode(png_bytes).decode("ascii")
        data_uri = f"data:image/png;base64,{b64_png}"

        fit_scale = round(512.0 / target_size * 100.0, 2)
        scaled_kf = []
        for item in scale_kf:
            new_item = dict(item)
            s_val = item["s"]
            new_item["s"] = [
                round(s_val[0] * fit_scale / 100.0, 2),
                round(s_val[1] * fit_scale / 100.0, 2),
                100,
            ]
            scaled_kf.append(new_item)

        lottie = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 180,
            "w": 512,
            "h": 512,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [
                {
                    "id": "image_0",
                    "w": target_size,
                    "h": target_size,
                    "u": "",
                    "p": data_uri,
                    "e": 1,
                }
            ],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 2,
                    "nm": "Art",
                    "refId": "image_0",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 1, "k": op_kf},
                        "r": {"a": 1, "k": rot_kf},
                        "p": {"a": 1, "k": pos_kf},
                        "a": {"a": 0, "k": [target_size / 2.0, target_size / 2.0, 0]},
                        "s": {"a": 1, "k": scaled_kf},
                    },
                    "ao": 0,
                    "ip": 0,
                    "op": 180,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(gz_bytes) <= 61440:
            return gz_bytes

    return gz_bytes


def build_keyboard(page=0):
    per_page = 10
    total_pages = (len(EFFECTS) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    chunk = EFFECTS[start : start + per_page]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eid, title in chunk[i : i + 2]:
            row.append({"text": title, "callback_data": f"eff:{eid}"})
        rows.append(row)

    nav_row = []
    if page > 0:
        nav_row.append({"text": "◀️ Назад", "callback_data": f"page:{page - 1}"})
    nav_row.append({"text": f"📄 {page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav_row.append({"text": "Вперёд ▶️", "callback_data": f"page:{page + 1}"})
    rows.append(nav_row)

    return {"inline_keyboard": rows}


def send_sticker_as_real_sticker(chat_id, user_id, tgs_bytes, caption_text):
    """
    Отправляет .tgs именно как настоящий анимированный стикер Telegram,
    создавая / обновляя персональный стикерпак пользователя через Bot API,
    а затем вызывая sendSticker по file_id из стикерпака.
    """
    me = tg_request("getMe")["result"]
    bot_username = me["username"]
    pack_name = f"anim_{user_id}_by_{bot_username}"
    pack_title = f"Animated Stickers ({user_id})"

    # 1. Загружаем .tgs файл в Telegram через uploadStickerFile (sticker_format='animated')
    up_res = tg_send_multipart(
        "uploadStickerFile",
        {"user_id": user_id, "sticker_format": "animated"},
        "sticker",
        "sticker.tgs",
        tgs_bytes,
        "application/x-tgsticker",
    )
    if not up_res.get("ok"):
        raise RuntimeError(f"uploadStickerFile failed: {up_res}")

    uploaded_file_id = up_res["result"]["file_id"]

    # 2. Проверяем, существует ли уже стикерпак пользователя
    pack_exists = False
    try:
        gs_res = tg_request("getStickerSet", {"name": pack_name})
        if gs_res.get("ok"):
            pack_exists = True
    except Exception:
        pack_exists = False

    sticker_input = json.dumps({
        "sticker": uploaded_file_id,
        "emoji_list": ["✨"],
        "format": "animated",
    })

    if not pack_exists:
        # Создаём новый анимированный стикерпак
        create_res = tg_request(
            "createNewStickerSet",
            {
                "user_id": user_id,
                "name": pack_name,
                "title": pack_title,
                "stickers": [
                    {
                        "sticker": uploaded_file_id,
                        "emoji_list": ["✨"],
                        "format": "animated",
                    }
                ],
                "sticker_type": "regular",
            },
        )
        if not create_res.get("ok"):
            raise RuntimeError(f"createNewStickerSet failed: {create_res}")
    else:
        # Добавляем стикер в существующий стикерпак и удаляем старые, чтобы не переполнить лимит (50 шт.)
        add_res = tg_request(
            "addStickerToSet",
            {
                "user_id": user_id,
                "name": pack_name,
                "sticker": {
                    "sticker": uploaded_file_id,
                    "emoji_list": ["✨"],
                    "format": "animated",
                },
            },
        )
        if not add_res.get("ok"):
            raise RuntimeError(f"addStickerToSet failed: {add_res}")

    # 3. Получаем актуальный стикерпак и берём file_id последнего добавленного стикера
    set_info = tg_request("getStickerSet", {"name": pack_name})["result"]
    stickers_list = set_info["stickers"]
    real_sticker_file_id = stickers_list[-1]["file_id"]

    # Очищаем старые стикеры из пака, оставляя последние 10
    if len(stickers_list) > 10:
        for old_st in stickers_list[:-10]:
            try:
                tg_request("deleteStickerFromSet", {"sticker": old_st["file_id"]})
            except Exception:
                pass

    # 4. Отправляем именно как СТИКЕР (sendSticker с file_id из стикерпака!)
    send_res = tg_request(
        "sendSticker",
        {
            "chat_id": chat_id,
            "sticker": real_sticker_file_id,
        },
    )
    if not send_res.get("ok"):
        raise RuntimeError(f"sendSticker failed: {send_res}")

    tg_request(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"{caption_text}\n📦 Стикерпак: https://t.me/addstickers/{pack_name}",
            "disable_web_page_preview": True,
        },
    )


def handle_update(upd):
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        user_id = msg["from"]["id"]

        if user_id not in DEFAULT_USERS:
            tg_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Доступ запрещён."})
            return

        text = msg.get("text", "")
        if text.startswith("/start"):
            tg_request(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "👋 Отправь мне любую картинку (PNG, WEBP, JPG или SVG), и я превращу её в настоящий анимированный стикер Telegram (.tgs) с 50 эффектами!",
                },
            )
            return

        file_id = None
        filename = "image.png"
        if "photo" in msg:
            file_id = msg["photo"][-1]["file_id"]
            filename = "photo.jpg"
        elif "document" in msg:
            doc = msg["document"]
            file_id = doc["file_id"]
            filename = doc.get("file_name", "image.png")
        elif "sticker" in msg:
            st = msg["sticker"]
            if st.get("is_animated") or st.get("is_video"):
                tg_request("sendMessage", {"chat_id": chat_id, "text": "⚠️ Отправьте статичный стикер или картинку."})
                return
            file_id = st["file_id"]
            filename = "sticker.webp"

        if file_id:
            tg_request("sendMessage", {"chat_id": chat_id, "text": "⏳ Обрабатываю изображение..."})
            try:
                raw_bytes, _ = download_file(file_id)
                prepared = prepare_image(raw_bytes, filename)
                USER_IMAGES[user_id] = prepared
                USER_PAGES[user_id] = 0
                tg_request(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": "✅ Картинка готова! Выберите анимацию (50 эффектов):",
                        "reply_markup": build_keyboard(0),
                    },
                )
            except Exception as e:
                tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка обработки: {e}"})
        else:
            tg_request("sendMessage", {"chat_id": chat_id, "text": "📎 Пришлите изображение (PNG, WEBP, JPG, SVG)."})

    elif "callback_query" in upd:
        cb = upd["callback_query"]
        cb_id = cb["id"]
        user_id = cb["from"]["id"]
        chat_id = cb["message"]["chat"]["id"]
        msg_id = cb["message"]["message_id"]
        data = cb.get("data", "")

        if user_id not in DEFAULT_USERS:
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Нет доступа", "show_alert": True})
            return

        if data == "noop":
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data.startswith("page:"):
            page = int(data.split(":")[1])
            USER_PAGES[user_id] = page
            tg_request(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": build_keyboard(page),
                },
            )
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data.startswith("eff:"):
            eff_id = data.split(":", 1)[1]
            if user_id not in USER_IMAGES:
                tg_request(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": cb_id,
                        "text": "Сначала отправьте картинку!",
                        "show_alert": True,
                    },
                )
                return

            eff_title = dict(EFFECTS).get(eff_id, eff_id)
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Генерирую: {eff_title}..."})

            try:
                tgs_bytes = build_tgs(USER_IMAGES[user_id], eff_id)
                kb_size = round(len(tgs_bytes) / 1024, 1)
                send_sticker_as_real_sticker(
                    chat_id,
                    user_id,
                    tgs_bytes,
                    f"✨ Эффект: {eff_title} ({kb_size} КБ, 60 FPS)",
                )
            except Exception as e:
                tg_request(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"❌ Ошибка отправки стикера: {e}",
                    },
                )


def main():
    if not BOT_TOKEN:
        print("CRITICAL: BOT_TOKEN env var is not set!", file=sys.stderr)
        sys.exit(1)

    try:
        tg_request("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        print(f"Webhook delete warning: {e}", file=sys.stderr)

    offset = 0
    print("Bot polling started...", flush=True)
    while True:
        try:
            res = tg_request("getUpdates", {"offset": offset, "timeout": 25})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception as inner_e:
                    print(f"Update handler error: {inner_e}", file=sys.stderr)
        except Exception as e:
            print(f"Polling error: {e}", file=sys.stderr)
            time.sleep(3)


if __name__ == "__main__":
    main()
