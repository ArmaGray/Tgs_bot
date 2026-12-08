import os
import io
import json
import gzip
import base64
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

from PIL import Image
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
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

# --- Dummy HTTP Server for Render Web Service ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    logger.info(f"Health server started on port {port}")
    server.serve_forever()


# --- 30 Animation Effects ---
EFFECTS = [
    {"id": "bounce", "label": "🦘 Прыжок"},
    {"id": "pulse", "label": "💓 Пульс"},
    {"id": "jelly", "label": "🍮 Желе"},
    {"id": "pendulum", "label": "🕰 Маятник"},
    {"id": "shake", "label": "📳 Дрожь"},
    {"id": "spin", "label": "🌀 Вращение"},
    {"id": "float", "label": "🎈 Парение"},
    {"id": "sway", "label": "🌿 Покачивание"},
    {"id": "heartbeat", "label": "❤️ Сердцебиение"},
    {"id": "wobble", "label": "🥴 Болтанка"},
    {"id": "rubber", "label": " резина"},
    {"id": "swing", "label": "🔔 Звон"},
    {"id": "tada", "label": "🎉 Та-дам!"},
    {"id": "jello_h", "label": "〰️ Волна X"},
    {"id": "jello_v", "label": "↕️ Волна Y"},
    {"id": "pop", "label": "💥 Поп"},
    {"id": "zoom_pulse", "label": "🔍 Зум"},
    {"id": "tilt_left", "label": "↙️ Наклон влево"},
    {"id": "tilt_right", "label": "↘️ Наклон вправо"},
    {"id": "nod", "label": "🙇 Кивок"},
    {"id": "headshake", "label": "🙅 Нет-нет"},
    {"id": "flip_x", "label": "🔄 Отражение X"},
    {"id": "flip_y", "label": "🔃 Отражение Y"},
    {"id": "orbit", "label": "🪐 Орбита"},
    {"id": "figure8", "label": "♾ Восьмёрка"},
    {"id": "zigzag", "label": "⚡ Зигзаг"},
    {"id": "hop", "label": "🐇 Подскок"},
    {"id": "squash", "label": "🥞 Сплющивание"},
    {"id": "stretch", "label": "🦒 Вытягивание"},
    {"id": "vibrate", "label": "🐝 Вибрация"},
]
EFFECTS[10]["label"] = "🪀 Резина"

PER_PAGE = 6


def build_keyboard(current_effect_id: str, page: int = 0) -> InlineKeyboardMarkup:
    total_pages = (len(EFFECTS) + PER_PAGE - 1) // PER_PAGE
    page = max(0, min(page, total_pages - 1))
    start = page * PER_PAGE
    chunk = EFFECTS[start : start + PER_PAGE]

    rows = []
    for i in range(0, len(chunk), 2):
        row = []
        for eff in chunk[i : i + 2]:
            prefix = "✅ " if eff["id"] == current_effect_id else ""
            row.append(
                InlineKeyboardButton(
                    text=f"{prefix}{eff['label']}",
                    callback_data=f"eff:{eff['id']}:{page}",
                )
            )
        rows.append(row)

    nav_row = [
        InlineKeyboardButton("◀️ Назад", callback_data=f"page:{(page - 1) % total_pages}:{current_effect_id}"),
        InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"),
        InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{(page + 1) % total_pages}:{current_effect_id}"),
    ]
    rows.append(nav_row)
    return InlineKeyboardMarkup(rows)


def prepare_png_data_url(image_bytes: bytes, size: int = 512) -> str:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img.thumbnail((size, size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    offset = ((size - img.width) // 2, (size - img.height) // 2)
    canvas.paste(img, offset)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()

    if len(png_bytes) > 42000:
        img_small = canvas.resize((384, 384), Image.Resampling.LANCZOS)
        canvas_small = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        canvas_small.paste(img_small, ((size - 384) // 2, (size - 384) // 2))
        buf = io.BytesIO()
        canvas_small.save(buf, format="PNG", optimize=True)
        png_bytes = buf.getvalue()

    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"


def kf_static(val):
    return {"a": 0, "k": val}


def kf_anim(keyframes):
    k_list = []
    for idx, (t, s_val) in enumerate(keyframes):
        item = {"t": t, "s": s_val}
        if idx < len(keyframes) - 1:
            item["i"] = {"x": [0.42] * len(s_val), "y": [1.0] * len(s_val)}
            item["o"] = {"x": [0.58] * len(s_val), "y": [0.0] * len(s_val)}
        k_list.append(item)
    return {"a": 1, "k": k_list}


def generate_tgs(data_url: str, effect_id: str, size: int = 512, fps: int = 60, total_frames: int = 120) -> bytes:
    cx, cy = size / 2.0, size / 2.0
    p = kf_static([cx, cy, 0])
    a = kf_static([cx, cy, 0])
    s = kf_static([100, 100, 100])
    r = kf_static(0)
    o = kf_static(100)

    if effect_id == "bounce":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (25, [cx, cy - 48, 0]),
            (50, [cx, cy + 8, 0]),
            (75, [cx, cy - 32, 0]),
            (100, [cx, cy + 4, 0]),
            (120, [cx, cy, 0]),
        ])
        s = kf_anim([
            (0, [100, 100, 100]),
            (25, [94, 108, 100]),
            (50, [110, 88, 100]),
            (75, [96, 105, 100]),
            (100, [105, 94, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "pulse":
        s = kf_anim([
            (0, [100, 100, 100]),
            (30, [114, 114, 100]),
            (60, [96, 96, 100]),
            (90, [112, 112, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "jelly":
        s = kf_anim([
            (0, [100, 100, 100]),
            (20, [118, 82, 100]),
            (40, [84, 116, 100]),
            (60, [112, 88, 100]),
            (80, [92, 108, 100]),
            (100, [104, 96, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "pendulum":
        a = kf_static([cx, size * 0.1, 0])
        p = kf_static([cx, size * 0.1, 0])
        r = kf_anim([
            (0, [0]),
            (30, [14]),
            (60, [0]),
            (90, [-14]),
            (120, [0]),
        ])
    elif effect_id == "shake":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (15, [cx - 18, cy, 0]),
            (30, [cx + 18, cy, 0]),
            (45, [cx - 16, cy, 0]),
            (60, [cx + 16, cy, 0]),
            (75, [cx - 12, cy, 0]),
            (90, [cx + 12, cy, 0]),
            (105, [cx - 6, cy, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "spin":
        r = kf_anim([
            (0, [0]),
            (120, [360]),
        ])
    elif effect_id == "float":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (60, [cx, cy - 30, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "sway":
        r = kf_anim([
            (0, [0]),
            (30, [10]),
            (90, [-10]),
            (120, [0]),
        ])
    elif effect_id == "heartbeat":
        s = kf_anim([
            (0, [100, 100, 100]),
            (15, [118, 118, 100]),
            (30, [100, 100, 100]),
            (45, [114, 114, 100]),
            (65, [100, 100, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "wobble":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (30, [cx - 24, cy, 0]),
            (60, [cx + 20, cy, 0]),
            (90, [cx - 12, cy, 0]),
            (120, [cx, cy, 0]),
        ])
        r = kf_anim([
            (0, [0]),
            (30, [-10]),
            (60, [8]),
            (90, [-5]),
            (120, [0]),
        ])
    elif effect_id == "rubber":
        s = kf_anim([
            (0, [100, 100, 100]),
            (30, [122, 78, 100]),
            (55, [80, 120, 100]),
            (80, [110, 90, 100]),
            (100, [96, 104, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "swing":
        r = kf_anim([
            (0, [0]),
            (20, [15]),
            (40, [-12]),
            (60, [9]),
            (80, [-6]),
            (100, [3]),
            (120, [0]),
        ])
    elif effect_id == "tada":
        s = kf_anim([
            (0, [100, 100, 100]),
            (20, [90, 90, 100]),
            (40, [112, 112, 100]),
            (80, [112, 112, 100]),
            (120, [100, 100, 100]),
        ])
        r = kf_anim([
            (0, [0]),
            (20, [-6]),
            (35, [6]),
            (50, [-6]),
            (65, [6]),
            (80, [-4]),
            (120, [0]),
        ])
    elif effect_id == "jello_h":
        s = kf_anim([
            (0, [100, 100, 100]),
            (30, [116, 100, 100]),
            (60, [86, 100, 100]),
            (90, [108, 100, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "jello_v":
        s = kf_anim([
            (0, [100, 100, 100]),
            (30, [100, 116, 100]),
            (60, [100, 86, 100]),
            (90, [100, 108, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "pop":
        s = kf_anim([
            (0, [85, 85, 100]),
            (25, [115, 115, 100]),
            (50, [96, 96, 100]),
            (75, [104, 104, 100]),
            (120, [85, 85, 100]),
        ])
    elif effect_id == "zoom_pulse":
        s = kf_anim([
            (0, [92, 92, 100]),
            (60, [112, 112, 100]),
            (120, [92, 92, 100]),
        ])
    elif effect_id == "tilt_left":
        r = kf_anim([
            (0, [0]),
            (60, [-16]),
            (120, [0]),
        ])
    elif effect_id == "tilt_right":
        r = kf_anim([
            (0, [0]),
            (60, [16]),
            (120, [0]),
        ])
    elif effect_id == "nod":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (30, [cx, cy + 25, 0]),
            (60, [cx, cy, 0]),
            (90, [cx, cy + 25, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "headshake":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (25, [cx - 22, cy, 0]),
            (50, [cx + 22, cy, 0]),
            (75, [cx - 18, cy, 0]),
            (100, [cx + 18, cy, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "flip_x":
        s = kf_anim([
            (0, [100, 100, 100]),
            (60, [-100, 100, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "flip_y":
        s = kf_anim([
            (0, [100, 100, 100]),
            (60, [100, -100, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "orbit":
        rad = 22
        p = kf_anim([
            (0, [cx + rad, cy, 0]),
            (30, [cx, cy - rad, 0]),
            (60, [cx - rad, cy, 0]),
            (90, [cx, cy + rad, 0]),
            (120, [cx + rad, cy, 0]),
        ])
    elif effect_id == "figure8":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (30, [cx + 26, cy - 16, 0]),
            (60, [cx, cy, 0]),
            (90, [cx - 26, cy + 16, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "zigzag":
        p = kf_anim([
            (0, [cx - 20, cy - 20, 0]),
            (30, [cx + 20, cy - 8, 0]),
            (60, [cx - 20, cy + 8, 0]),
            (90, [cx + 20, cy + 20, 0]),
            (120, [cx - 20, cy - 20, 0]),
        ])
    elif effect_id == "hop":
        p = kf_anim([
            (0, [cx, cy, 0]),
            (20, [cx, cy - 35, 0]),
            (40, [cx, cy, 0]),
            (60, [cx, cy, 0]),
            (80, [cx, cy - 35, 0]),
            (100, [cx, cy, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "squash":
        s = kf_anim([
            (0, [100, 100, 100]),
            (40, [120, 76, 100]),
            (80, [120, 76, 100]),
            (120, [100, 100, 100]),
        ])
        p = kf_anim([
            (0, [cx, cy, 0]),
            (40, [cx, cy + 36, 0]),
            (80, [cx, cy + 36, 0]),
            (120, [cx, cy, 0]),
        ])
    elif effect_id == "stretch":
        s = kf_anim([
            (0, [100, 100, 100]),
            (60, [84, 118, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "vibrate":
        pts = [(t, [cx + (-8 if (t // 6) % 2 == 0 else 8), cy, 0]) for t in range(0, 120, 6)]
        pts.append((120, [cx, cy, 0]))
        p = kf_anim(pts)

    lottie = {
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": total_frames,
        "w": size,
        "h": size,
        "nm": f"sticker_{effect_id}",
        "ddd": 0,
        "tgs": 1,
        "assets": [
            {
                "id": "img_0",
                "w": size,
                "h": size,
                "u": "",
                "p": data_url,
                "e": 1,
            }
        ],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 2,
                "nm": "StickerLayer",
                "refId": "img_0",
                "sr": 1,
                "ks": {
                    "o": o,
                    "r": r,
                    "p": p,
                    "a": a,
                    "s": s,
                },
                "ao": 0,
                "ip": 0,
                "op": total_frames,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


async def send_animated_sticker(chat_id: int, context: ContextTypes.DEFAULT_TYPE, effect_id: str, page: int = 0):
    data_url = context.user_data.get("png_data_url")
    if not data_url:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ Сначала отправьте картинку (PNG, JPG или WEBP), чтобы я создал стикер.",
        )
        return

    eff = next((e for e in EFFECTS if e["id"] == effect_id), EFFECTS[0])
    tgs_bytes = generate_tgs(data_url, eff["id"])
    size_kb = len(tgs_bytes) / 1024.0

    # 1. Отправляем сам анимированный стикер через send_sticker (проигрывается в чате!)
    sticker_file = InputFile(io.BytesIO(tgs_bytes), filename=f"sticker_{eff['id']}.tgs")
    await context.bot.send_sticker(chat_id=chat_id, sticker=sticker_file)

    # 2. Отправляем панель управления эффектами отдельным сообщением под стикером
    info_text = "\n".join([
        f"✨ Эффект: <b>{eff['label']}</b>",
        f"📦 Размер файла: <code>{size_kb:.1f} КБ</code> (512×512, 60 FPS)",
        "",
        "Выберите другой эффект кнопками или напишите название в чат:",
    ])
    await context.bot.send_message(
        chat_id=chat_id,
        text=info_text,
        parse_mode="HTML",
        reply_markup=build_keyboard(eff["id"], page),
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Отправьте мне картинку (<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>) — фото или файлом без сжатия.\n"
        "Я превращу её в живой анимированный стикер Telegram (<b>TGS</b>) с 30 эффектами на выбор!",
        parse_mode="HTML",
    )


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    # Защита от повторной пересылки готового .tgs стикера
    if msg.sticker:
        await msg.reply_text(
            "Это уже готовый стикер 😊 Пришлите исходную картинку (PNG, JPG или WEBP), чтобы сделать из неё новую анимацию."
        )
        return

    file_obj = None
    if msg.photo:
        file_obj = await msg.photo[-1].get_file()
    elif msg.document:
        mime = (msg.document.mime_type or "").lower()
        fname = (msg.document.file_name or "").lower()
        if fname.endswith(".tgs") or "tgsticker" in mime:
            await msg.reply_text(
                "Это уже готовый TGS-файл 😊 Пришлите исходное изображение в формате PNG, JPG или WEBP."
            )
            return
        if not (mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))):
            await msg.reply_text(
                "❌ Неподдерживаемый формат. Отправьте изображение в формате PNG, JPG или WEBP."
            )
            return
        file_obj = await msg.document.get_file()

    if not file_obj:
        return

    status_msg = await msg.reply_text("⏳ Создаю анимированный стикер...")
    try:
        raw_bytes = await file_obj.download_as_bytearray()
        data_url = prepare_png_data_url(bytes(raw_bytes))
        context.user_data["png_data_url"] = data_url
        await status_msg.delete()
        await send_animated_sticker(msg.chat_id, context, "bounce", page=0)
    except Exception as e:
        logger.exception("Ошибка при генерации TGS")
        await status_msg.edit_text(f"❌ Не удалось обработать изображение: {e}")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "noop":
        return

    if data.startswith("page:"):
        _, page_str, eff_id = data.split(":", 2)
        page = int(page_str)
        await query.edit_message_reply_markup(reply_markup=build_keyboard(eff_id, page))
        return

    if data.startswith("eff:"):
        _, eff_id, page_str = data.split(":", 2)
        page = int(page_str)
        await send_animated_sticker(query.message.chat_id, context, eff_id, page=page)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip().lower()
    if not text:
        return

    matched_idx = None
    for idx, eff in enumerate(EFFECTS):
        clean_label = eff["label"].split(" ", 1)[-1].lower()
        if text in clean_label or text == eff["id"]:
            matched_idx = idx
            break

    if matched_idx is not None:
        eff = EFFECTS[matched_idx]
        page = matched_idx // PER_PAGE
        await send_animated_sticker(update.message.chat_id, context, eff["id"], page=page)
    else:
        await update.message.reply_text(
            "Отправьте картинку (PNG/JPG/WEBP) или выберите эффект кнопками под стикером."
        )


def main():
    token = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN")
    if not token:
        logger.error("КРИТИЧЕСКАЯ ОШИБКА: Не задана переменная окружения BOT_TOKEN (или TELEGRAM_TOKEN)!")
        raise SystemExit(1)

    threading.Thread(target=run_health_server, daemon=True).start()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL, handle_image))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Bot polling started...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
