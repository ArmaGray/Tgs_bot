import os
import io
import json
import gzip
import math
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
    logger.info("Health server listening on port %s", port)
    server.serve_forever()


EFFECTS = [
    {"id": "bounce", "label": "🦘 Прыжок"},
    {"id": "pulse", "label": "💗 Пульс"},
    {"id": "jelly", "label": "🍮 Желе"},
    {"id": "pendulum", "label": "🕰 Маятник"},
    {"id": "shake", "label": "📳 Дрожь"},
    {"id": "spin", "label": "🌀 Вращение"},
    {"id": "float", "label": "🎈 Парение"},
    {"id": "heartbeat", "label": "💓 Сердцебиение"},
    {"id": "swing", "label": "🎐 Качели"},
    {"id": "wobble", "label": "〰️ Волна"},
    {"id": "zoom_in", "label": "🔍 Наезд"},
    {"id": "zoom_out", "label": "🔎 Отдаление"},
    {"id": "flip_h", "label": "🔄 Разворот"},
    {"id": "tilt", "label": "📐 Наклон"},
    {"id": "jump_spin", "label": "🤸 Сальто"},
    {"id": "squash", "label": "🧽 Сжатие"},
    {"id": "stretch", "label": "📏 Растяжение"},
    {"id": "sway", "label": "🌿 Покачивание"},
    {"id": "vibrate", "label": "⚡ Вибрация"},
    {"id": "orbit", "label": "🪐 Орбита"},
    {"id": "figure8", "label": "♾ Восьмёрка"},
    {"id": "nod", "label": "🙂 Кивок"},
    {"id": "blink", "label": "✨ Мерцание"},
    {"id": "fade_pulse", "label": "👻 Призрак"},
    {"id": "drop", "label": "⬇️ Падение"},
    {"id": "pop", "label": "💥 Поп"},
    {"id": "tada", "label": "🎉 Та-дам"},
    {"id": "jello_v", "label": "🪼 Медуза"},
    {"id": "pendulum_fast", "label": "⏱ Тик-так"},
    {"id": "float_spin", "label": "🛸 НЛО"},
]

PAGE_SIZE = 6


def build_keyboard(selected_id: str, page: int = 0) -> InlineKeyboardMarkup:
    total_pages = math.ceil(len(EFFECTS) / PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = EFFECTS[start : start + PAGE_SIZE]

    rows = []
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
            InlineKeyboardButton("◀️ Назад", callback_data=f"page:{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{next_page}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def prepare_png_data_url(image_bytes: bytes, max_size: int = 380) -> tuple[str, int, int]:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    w, h = img.size
    scale = min(max_size / max(w, h), 1.0)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    if (new_w, new_h) != (w, h):
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", new_w, new_h


def kf_static(val):
    return {"a": 0, "k": val}


def kf_anim(keyframes):
    # Строгий формат ключевых кадров rlottie/TGS (без лишних полей)
    result = []
    n = len(keyframes)
    for idx, (t, s) in enumerate(keyframes):
        entry = {"t": t, "s": s}
        if idx < n - 1:
            entry["i"] = {"x": [0.42], "y": [1.0]}
            entry["o"] = {"x": [0.58], "y": [0.0]}
        result.append(entry)
    return {"a": 1, "k": result}


def generate_tgs_bytes(image_bytes: bytes, effect_id: str) -> bytes:
    # Строгий лимит Telegram на .tgs — 64 КБ (держим <= 60 КБ)
    raw_tgs = b""
    for max_dim in (380, 320, 260, 220, 180):
        data_url, w, h = prepare_png_data_url(image_bytes, max_size=max_dim)
        raw_tgs = _build_tgs_with_image(data_url, w, h, effect_id)
        if len(raw_tgs) <= 60 * 1024:
            return raw_tgs
    return raw_tgs


def _build_tgs_with_image(data_url: str, w: int, h: int, effect_id: str) -> bytes:
    fps = 60
    op = 120  # 2 секунды
    cx, cy = 256.0, 256.0

    pos = kf_static([cx, cy, 0])
    scale = kf_static([100, 100, 100])
    rot = kf_static(0)
    opacity = kf_static(100)

    if effect_id == "bounce":
        pos = kf_anim([
            (0, [cx, cy, 0]),
            (30, [cx, cy - 55, 0]),
            (60, [cx, cy, 0]),
            (90, [cx, cy - 28, 0]),
            (120, [cx, cy, 0]),
        ])
        scale = kf_anim([
            (0, [106, 94, 100]),
            (30, [96, 104, 100]),
            (60, [105, 95, 100]),
            (90, [98, 102, 100]),
            (120, [106, 94, 100]),
        ])
    elif effect_id == "pulse":
        scale = kf_anim([
            (0, [100, 100, 100]),
            (30, [114, 114, 100]),
            (60, [100, 100, 100]),
            (90, [114, 114, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "jelly":
        scale = kf_anim([
            (0, [100, 100, 100]),
            (20, [118, 84, 100]),
            (40, [86, 116, 100]),
            (60, [110, 92, 100]),
            (80, [94, 106, 100]),
            (100, [103, 97, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "pendulum":
        rot = kf_anim([(0, -14), (60, 14), (120, -14)])
    elif effect_id == "shake":
        pts = [(t, [cx + (14 if (t // 6) % 2 == 0 else -14), cy, 0]) for t in range(0, 120, 6)]
        pts.append((120, [cx, cy, 0]))
        pos = kf_anim(pts)
    elif effect_id == "spin":
        rot = kf_anim([(0, 0), (120, 360)])
    elif effect_id == "float":
        pos = kf_anim([(0, [cx, cy - 22, 0]), (60, [cx, cy + 22, 0]), (120, [cx, cy - 22, 0])])
    elif effect_id == "heartbeat":
        scale = kf_anim([
            (0, [100, 100, 100]),
            (15, [118, 118, 100]),
            (30, [102, 102, 100]),
            (45, [114, 114, 100]),
            (70, [100, 100, 100]),
            (120, [100, 100, 100]),
        ])
    elif effect_id == "swing":
        rot = kf_anim([(0, 0), (30, 16), (60, 0), (90, -16), (120, 0)])
        pos = kf_anim([(0, [cx, cy, 0]), (30, [cx + 22, cy - 8, 0]), (60, [cx, cy, 0]), (90, [cx - 22, cy - 8, 0]), (120, [cx, cy, 0])])
    elif effect_id == "wobble":
        rot = kf_anim([(0, 0), (24, -10), (48, 8), (72, -6), (96, 4), (120, 0)])
        pos = kf_anim([(0, [cx, cy, 0]), (24, [cx - 18, cy, 0]), (48, [cx + 15, cy, 0]), (72, [cx - 10, cy, 0]), (96, [cx + 6, cy, 0]), (120, [cx, cy, 0])])
    elif effect_id == "zoom_in":
        scale = kf_anim([(0, [82, 82, 100]), (60, [112, 112, 100]), (120, [82, 82, 100])])
    elif effect_id == "zoom_out":
        scale = kf_anim([(0, [114, 114, 100]), (60, [84, 84, 100]), (120, [114, 114, 100])])
    elif effect_id == "flip_h":
        scale = kf_anim([(0, [100, 100, 100]), (60, [-100, 100, 100]), (120, [100, 100, 100])])
    elif effect_id == "tilt":
        rot = kf_anim([(0, -8), (30, 8), (60, -8), (90, 8), (120, -8)])
    elif effect_id == "jump_spin":
        pos = kf_anim([(0, [cx, cy, 0]), (60, [cx, cy - 55, 0]), (120, [cx, cy, 0])])
        rot = kf_anim([(0, 0), (120, 360)])
    elif effect_id == "squash":
        scale = kf_anim([(0, [100, 100, 100]), (60, [120, 78, 100]), (120, [100, 100, 100])])
    elif effect_id == "stretch":
        scale = kf_anim([(0, [100, 100, 100]), (60, [82, 120, 100]), (120, [100, 100, 100])])
    elif effect_id == "sway":
        pos = kf_anim([(0, [cx - 26, cy, 0]), (60, [cx + 26, cy, 0]), (120, [cx - 26, cy, 0])])
    elif effect_id == "vibrate":
        pts = [(t, [cx + (8 if t % 4 == 0 else -8), cy + (6 if (t // 2) % 2 == 0 else -6), 0]) for t in range(0, 120, 4)]
        pts.append((120, [cx, cy, 0]))
        pos = kf_anim(pts)
    elif effect_id == "orbit":
        pts = []
        r = 26.0
        for step in range(13):
            t = step * 10
            ang = 2 * math.pi * (step / 12.0)
            pts.append((t, [round(cx + r * math.cos(ang), 2), round(cy + r * math.sin(ang), 2), 0]))
        pos = kf_anim(pts)
    elif effect_id == "figure8":
        pts = []
        for step in range(13):
            t = step * 10
            ang = 2 * math.pi * (step / 12.0)
            pts.append((t, [round(cx + 30 * math.sin(ang), 2), round(cy + 16 * math.sin(2 * ang), 2), 0]))
        pos = kf_anim(pts)
    elif effect_id == "nod":
        pos = kf_anim([(0, [cx, cy, 0]), (20, [cx, cy + 22, 0]), (40, [cx, cy, 0]), (60, [cx, cy + 22, 0]), (80, [cx, cy, 0]), (120, [cx, cy, 0])])
    elif effect_id == "blink":
        opacity = kf_anim([(0, 100), (30, 35), (60, 100), (90, 35), (120, 100)])
    elif effect_id == "fade_pulse":
        opacity = kf_anim([(0, 100), (60, 40), (120, 100)])
        scale = kf_anim([(0, [100, 100, 100]), (60, [108, 108, 100]), (120, [100, 100, 100])])
    elif effect_id == "drop":
        pos = kf_anim([(0, [cx, cy - 65, 0]), (45, [cx, cy, 0]), (65, [cx, cy - 18, 0]), (85, [cx, cy, 0]), (120, [cx, cy, 0])])
    elif effect_id == "pop":
        scale = kf_anim([(0, [75, 75, 100]), (30, [118, 118, 100]), (55, [96, 96, 100]), (75, [104, 104, 100]), (120, [100, 100, 100])])
    elif effect_id == "tada":
        scale = kf_anim([(0, [100, 100, 100]), (20, [90, 90, 100]), (40, [112, 112, 100]), (80, [112, 112, 100]), (120, [100, 100, 100])])
        rot = kf_anim([(0, 0), (20, -6), (40, 8), (55, -8), (70, 8), (85, -6), (120, 0)])
    elif effect_id == "jello_v":
        scale = kf_anim([(0, [100, 100, 100]), (30, [86, 116, 100]), (60, [114, 88, 100]), (90, [94, 106, 100]), (120, [100, 100, 100])])
    elif effect_id == "pendulum_fast":
        rot = kf_anim([(0, -12), (15, 12), (30, -12), (45, 12), (60, -12), (75, 12), (90, -12), (105, 12), (120, -12)])
    elif effect_id == "float_spin":
        pos = kf_anim([(0, [cx, cy - 20, 0]), (60, [cx, cy + 20, 0]), (120, [cx, cy - 20, 0])])
        rot = kf_anim([(0, -10), (60, 10), (120, -10)])

    lottie = {
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": op,
        "w": 512,
        "h": 512,
        "nm": "Sticker",
        "ddd": 0,
        "tgs": 1,
        "assets": [
            {
                "id": "image_0",
                "w": w,
                "h": h,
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
                "nm": "Layer 1",
                "refId": "image_0",
                "sr": 1,
                "ks": {
                    "o": opacity,
                    "r": rot,
                    "p": pos,
                    "a": kf_static([w / 2.0, h / 2.0, 0]),
                    "s": scale,
                },
                "ao": 0,
                "ip": 0,
                "op": op,
                "st": 0,
                "bm": 0,
            }
        ],
        "markers": [],
    }

    json_bytes = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
    return gzip.compress(json_bytes, compresslevel=9)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Привет! Отправь мне картинку (<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>), и я сделаю из неё анимированный стикер <b>.tgs</b> с выбором из 30 эффектов!",
        parse_mode="HTML",
    )


async def send_animated_sticker(chat_id: int, context: ContextTypes.DEFAULT_TYPE, effect_id: str, page: int):
    image_bytes = context.user_data.get("last_image")
    if not image_bytes:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ Сначала отправьте картинку (PNG, JPG или WEBP).",
        )
        return

    eff = next((e for e in EFFECTS if e["id"] == effect_id), EFFECTS[0])
    tgs_bytes = generate_tgs_bytes(image_bytes, eff["id"])
    size_kb = len(tgs_bytes) / 1024.0

    # Отправляем сам .tgs как настоящий анимированный стикер
    sticker_file = InputFile(io.BytesIO(tgs_bytes), filename=f"sticker_{eff['id']}.tgs")
    await context.bot.send_sticker(chat_id=chat_id, sticker=sticker_file)

    # Отдельным сообщением под стикером отправляем меню выбора эффектов
    caption_text = "\n".join(
        [
            f"✨ Эффект: <b>{eff['label']}</b>",
            f"📦 Размер файла: <code>{size_kb:.1f} КБ</code> (512×512, 60 FPS)",
            "",
            "Выберите другой эффект кнопками или напишите название в чат:",
        ]
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=caption_text,
        parse_mode="HTML",
        reply_markup=build_keyboard(eff["id"], page),
    )


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    file_obj = None
    if msg.photo:
        file_obj = await msg.photo[-1].get_file()
    elif msg.document:
        mime = (msg.document.mime_type or "").lower()
        fname = (msg.document.file_name or "").lower()
        if fname.endswith(".tgs") or "tgsticker" in mime:
            await msg.reply_text(
                "ℹ️ Это уже готовый файл <b>.tgs</b>. Чтобы применить другой эффект, отправьте исходную картинку (PNG, JPG или WEBP).",
                parse_mode="HTML",
            )
            return
        if mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
            file_obj = await msg.document.get_file()
        else:
            await msg.reply_text(
                f"❌ Неподдерживаемый тип файла: <code>{mime or fname}</code>.\nОтправьте картинку в формате <b>PNG</b>, <b>JPG</b> или <b>WEBP</b>.",
                parse_mode="HTML",
            )
            return
    elif msg.sticker:
        if msg.sticker.is_animated or msg.sticker.is_video:
            await msg.reply_text(
                "ℹ️ Это анимированный/видео-стикер. Отправьте статичную картинку или обычный стикер, чтобы создать анимацию.",
            )
            return
        file_obj = await msg.sticker.get_file()

    if not file_obj:
        return

    buf = io.BytesIO()
    await file_obj.download_to_memory(out=buf)
    context.user_data["last_image"] = buf.getvalue()
    context.user_data["last_effect"] = "bounce"
    context.user_data["last_page"] = 0

    await send_animated_sticker(msg.chat_id, context, "bounce", 0)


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
        current_eff = context.user_data.get("last_effect", "bounce")
        context.user_data["last_page"] = page
        await query.edit_message_reply_markup(reply_markup=build_keyboard(current_eff, page))
        return

    if data.startswith("eff:"):
        _, eff_id, page_str = data.split(":")
        page = int(page_str)
        context.user_data["last_effect"] = eff_id
        context.user_data["last_page"] = page
        await send_animated_sticker(query.message.chat_id, context, eff_id, page)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip().lower()
    matched = None
    for idx, eff in enumerate(EFFECTS):
        clean_name = eff["label"].split(" ", 1)[-1].lower()
        if text == clean_name or text in clean_name or text == eff["id"]:
            matched = (eff["id"], idx // PAGE_SIZE)
            break

    if matched:
        eff_id, page = matched
        context.user_data["last_effect"] = eff_id
        context.user_data["last_page"] = page
        await send_animated_sticker(update.message.chat_id, context, eff_id, page)
    else:
        await update.message.reply_text(
            "Отправьте картинку (PNG, JPG, WEBP) или выберите эффект кнопками под стикером."
        )


def main():
    token = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN")
    if not token:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN или TELEGRAM_TOKEN")

    threading.Thread(target=run_health_server, daemon=True).start()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL, handle_image))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Bot started polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
