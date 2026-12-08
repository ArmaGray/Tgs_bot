import os
import io
import json
import gzip
import math
import base64
import logging
import asyncio
from aiohttp import web
from PIL import Image, ImageOps
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
)
from telegram.constants import ParseMode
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

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "10000"))

EFFECTS = [
    {"id": "bounce", "label": "🦘 Прыжок"},
    {"id": "pulse", "label": "💓 Пульс"},
    {"id": "jelly", "label": "🍮 Желе"},
    {"id": "pendulum", "label": "🕰 Маятник"},
    {"id": "spin", "label": "🔄 Вращение"},
    {"id": "shake", "label": "📳 Дрожь"},
    {"id": "float", "label": "🎈 Парение"},
    {"id": "swing", "label": "🌿 Покачивание"},
    {"id": "heartbeat", "label": "❤️ Сердцебиение"},
    {"id": "rubber", "label": "🪢 Резинка"},
    {"id": "wobble", "label": "〰️ Виляние"},
    {"id": "tada", "label": "🎉 Та-дам"},
    {"id": "flip_x", "label": "↔️ Отражение X"},
    {"id": "flip_y", "label": "↕️ Отражение Y"},
    {"id": "zoom_in", "label": "🔍 Наезд"},
    {"id": "zoom_out", "label": "🔭 Отъезд"},
    {"id": "pop", "label": "💥 Появление"},
    {"id": "nod", "label": "🙇 Кивок"},
    {"id": "headshake", "label": "🙅 Нет-нет"},
    {"id": "orbit", "label": "🪐 Орбита"},
    {"id": "wave", "label": "🌊 Волна"},
    {"id": "spring", "label": "🌀 Пружина"},
    {"id": "sway_fast", "label": "⚡ Быстрый кач"},
    {"id": "blink", "label": "✨ Мерцание"},
    {"id": "fade_pulse", "label": "🌫 Дыхание"},
    {"id": "glitch", "label": "📺 Глитч"},
    {"id": "dance", "label": "💃 Танец"},
    {"id": "hop", "label": "🐇 Подскок"},
    {"id": "tilt", "label": "📐 Наклон"},
    {"id": "crazy", "label": "🌪 Вихрь"},
]

EFFECT_BY_ID = {e["id"]: e for e in EFFECTS}
PAGE_SIZE = 6
TOTAL_PAGES = math.ceil(len(EFFECTS) / PAGE_SIZE)


def find_effect_by_text(text: str):
    q = text.strip().lower()
    if not q:
        return None
    for eff in EFFECTS:
        clean_label = eff["label"].split(" ", 1)[-1].lower()
        if q == eff["id"] or q == clean_label or q in clean_label or clean_label in q:
            return eff
    return None


def build_keyboard(current_effect_id: str, page: int = 0) -> InlineKeyboardMarkup:
    page = max(0, min(page, TOTAL_PAGES - 1))
    start = page * PAGE_SIZE
    chunk = EFFECTS[start : start + PAGE_SIZE]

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

    prev_page = (page - 1) % TOTAL_PAGES
    next_page = (page + 1) % TOTAL_PAGES
    rows.append(
        [
            InlineKeyboardButton("◀️ Назад", callback_data=f"page:{current_effect_id}:{prev_page}"),
            InlineKeyboardButton(f"{page + 1}/{TOTAL_PAGES}", callback_data="noop"),
            InlineKeyboardButton("Вперёд ▶️", callback_data=f"page:{current_effect_id}:{next_page}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def prepare_png_data_url(image_bytes: bytes, max_size: int = 440) -> tuple[str, int, int]:
    with Image.open(io.BytesIO(image_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGBA")
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        w, h = img.size
        scale = min(max_size / max(w, 1), max_size / max(h, 1), 1.0)
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        if (new_w, new_h) != (w, h):
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}", new_w, new_h


def kf(t: float, s: list, e: list = None, linear: bool = False) -> dict:
    d = {"t": round(t, 2), "s": s}
    if e is not None:
        d["e"] = e
        if linear:
            d["i"] = {"x": [1] * len(s), "y": [1] * len(s)}
            d["o"] = {"x": [0] * len(s), "y": [0] * len(s)}
        else:
            d["i"] = {"x": [0.42] * len(s), "y": [1] * len(s)}
            d["o"] = {"x": [0.58] * len(s), "y": [0] * len(s)}
    return d


def build_keyframed_prop(samples: list[tuple[float, list]], linear: bool = False) -> dict:
    kfs = []
    for idx in range(len(samples)):
        t, val = samples[idx]
        if idx < len(samples) - 1:
            next_val = samples[idx + 1][1]
            kfs.append(kf(t, val, next_val, linear=linear))
        else:
            kfs.append(kf(t, val))
    return {"a": 1, "k": kfs}


def generate_transform(effect_id: str, total_frames: int = 120) -> dict:
    cx, cy = 256.0, 256.0
    pos = {"a": 0, "k": [cx, cy, 0]}
    scale = {"a": 0, "k": [100, 100, 100]}
    rot = {"a": 0, "k": 0}
    opa = {"a": 0, "k": 100}

    steps = 24
    ts = [i * (total_frames / steps) for i in range(steps + 1)]

    if effect_id == "bounce":
        pos_s, sc_s = [], []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            dy = -abs(math.sin(p)) * 52
            sq = math.cos(p * 2) * 8
            pos_s.append((t, [cx, cy + dy + 16, 0]))
            sc_s.append((t, [100 - sq, 100 + sq, 100]))
        pos = build_keyframed_prop(pos_s)
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "pulse":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            s = 100 + math.sin(p) * 12
            sc_s.append((t, [s, s, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "jelly":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            sx = 100 + math.sin(p) * 16
            sy = 100 - math.sin(p) * 16
            sc_s.append((t, [sx, sy, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "pendulum":
        rot_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            rot_s.append((t, [math.sin(p) * 22]))
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "spin":
        rot = build_keyframed_prop([(0, [0]), (total_frames, [360])], linear=True)

    elif effect_id == "shake":
        pos_s = []
        for idx, t in enumerate(ts):
            if idx == len(ts) - 1:
                dx = 0
            else:
                dx = 14 if idx % 2 == 0 else -14
            pos_s.append((t, [cx + dx, cy, 0]))
        pos = build_keyframed_prop(pos_s, linear=True)

    elif effect_id == "float":
        pos_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            pos_s.append((t, [cx + math.sin(p) * 10, cy + math.cos(p) * 22, 0]))
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "swing":
        rot_s, pos_s = [], []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            ang = math.sin(p) * 14
            rot_s.append((t, [ang]))
            pos_s.append((t, [cx + math.sin(p) * 18, cy, 0]))
        rot = build_keyframed_prop(rot_s)
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "heartbeat":
        sc_s = []
        for t in ts:
            u = (t / total_frames) % 0.5
            if u < 0.08:
                s = 118
            elif u < 0.16:
                s = 96
            elif u < 0.24:
                s = 114
            else:
                s = 100
            sc_s.append((t, [s, s, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "rubber":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            sx = 100 + math.sin(p) * 24
            sy = 100 - math.sin(p) * 18
            sc_s.append((t, [sx, sy, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "wobble":
        rot_s, pos_s = [], []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            rot_s.append((t, [math.sin(p) * 12]))
            pos_s.append((t, [cx + math.sin(p) * 20, cy, 0]))
        rot = build_keyframed_prop(rot_s)
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "tada":
        rot_s, sc_s = [], []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            s = 100 + abs(math.sin(p / 2)) * 15
            r = math.sin(p * 2) * 10
            sc_s.append((t, [s, s, 100]))
            rot_s.append((t, [r]))
        scale = build_keyframed_prop(sc_s)
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "flip_x":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            sx = math.cos(p) * 100
            sc_s.append((t, [sx, 100, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "flip_y":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            sy = math.cos(p) * 100
            sc_s.append((t, [100, sy, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "zoom_in":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            s = 92 + (1 - math.cos(p)) * 12
            sc_s.append((t, [s, s, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "zoom_out":
        sc_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            s = 108 - (1 - math.cos(p)) * 12
            sc_s.append((t, [s, s, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "pop":
        sc_s = []
        for t in ts:
            u = (t / total_frames)
            if u < 0.15:
                s = 75 + (u / 0.15) * 38
            elif u < 0.30:
                s = 113 - ((u - 0.15) / 0.15) * 13
            else:
                s = 100
            sc_s.append((t, [s, s, 100]))
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "nod":
        pos_s, rot_s = [], []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            pos_s.append((t, [cx, cy + math.sin(p) * 24, 0]))
            rot_s.append((t, [math.sin(p) * 6]))
        pos = build_keyframed_prop(pos_s)
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "headshake":
        pos_s = []
        for t in ts:
            p = (t / total_frames) * 6 * math.pi
            pos_s.append((t, [cx + math.sin(p) * 22, cy, 0]))
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "orbit":
        pos_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            pos_s.append((t, [cx + math.cos(p) * 26, cy + math.sin(p) * 26, 0]))
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "wave":
        pos_s, rot_s = [], []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            pos_s.append((t, [cx + math.sin(p) * 18, cy + math.sin(p * 2) * 14, 0]))
            rot_s.append((t, [math.cos(p) * 10]))
        pos = build_keyframed_prop(pos_s)
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "spring":
        pos_s, sc_s = [], []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            dy = math.sin(p) * 26
            sy = 100 - math.sin(p) * 14
            pos_s.append((t, [cx, cy + dy, 0]))
            sc_s.append((t, [100 + math.sin(p) * 8, sy, 100]))
        pos = build_keyframed_prop(pos_s)
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "sway_fast":
        rot_s = []
        for t in ts:
            p = (t / total_frames) * 6 * math.pi
            rot_s.append((t, [math.sin(p) * 16]))
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "blink":
        opa_s = []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            o = 65 + (math.cos(p) + 1) * 17.5
            opa_s.append((t, [o]))
        opa = build_keyframed_prop(opa_s)

    elif effect_id == "fade_pulse":
        opa_s, sc_s = [], []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            o = 75 + (math.cos(p) + 1) * 12.5
            s = 96 + (math.cos(p) + 1) * 4
            opa_s.append((t, [o]))
            sc_s.append((t, [s, s, 100]))
        opa = build_keyframed_prop(opa_s)
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "glitch":
        pos_s, sc_s = [], []
        offsets = [(0, 0), (16, -8), (-18, 6), (10, 10), (-12, -10), (0, 0)]
        for idx, t in enumerate(ts):
            ox, oy = offsets[idx % len(offsets)]
            if idx == len(ts) - 1:
                ox, oy = 0, 0
            pos_s.append((t, [cx + ox, cy + oy, 0]))
            sc_s.append((t, [100 + ox * 0.5, 100 - oy * 0.5, 100]))
        pos = build_keyframed_prop(pos_s, linear=True)
        scale = build_keyframed_prop(sc_s, linear=True)

    elif effect_id == "dance":
        pos_s, rot_s, sc_s = [], [], []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            pos_s.append((t, [cx + math.sin(p) * 22, cy - abs(math.cos(p)) * 18, 0]))
            rot_s.append((t, [math.sin(p) * 14]))
            sc_s.append((t, [100 + math.cos(p * 2) * 6, 100 - math.cos(p * 2) * 6, 100]))
        pos = build_keyframed_prop(pos_s)
        rot = build_keyframed_prop(rot_s)
        scale = build_keyframed_prop(sc_s)

    elif effect_id == "hop":
        pos_s = []
        for t in ts:
            p = (t / total_frames) * 4 * math.pi
            dy = -abs(math.sin(p)) * 38
            pos_s.append((t, [cx, cy + dy + 12, 0]))
        pos = build_keyframed_prop(pos_s)

    elif effect_id == "tilt":
        rot_s = []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            rot_s.append((t, [math.sin(p) * 10]))
        rot = build_keyframed_prop(rot_s)

    elif effect_id == "crazy":
        pos_s, rot_s, sc_s = [], [], []
        for t in ts:
            p = (t / total_frames) * 2 * math.pi
            pos_s.append((t, [cx + math.cos(p * 2) * 24, cy + math.sin(p * 2) * 24, 0]))
            rot_s.append((t, [t * 3]))
            s = 92 + math.sin(p * 3) * 14
            sc_s.append((t, [s, s, 100]))
        pos = build_keyframed_prop(pos_s)
        rot = build_keyframed_prop(rot_s)
        scale = build_keyframed_prop(sc_s)

    return {
        "o": opa,
        "r": rot,
        "p": pos,
        "a": {"a": 0, "k": [cx, cy, 0]},
        "s": scale,
    }


def make_tgs_bytes(image_bytes: bytes, effect_id: str) -> bytes:
    max_dim = 440
    tgs_data = b""
    for _ in range(4):
        data_url, w, h = prepare_png_data_url(image_bytes, max_size=max_dim)
        total_frames = 120
        lottie_obj = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": total_frames,
            "w": 512,
            "h": 512,
            "nm": f"sticker_{effect_id}",
            "ddd": 0,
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
                    "nm": "StickerLayer",
                    "cl": "png",
                    "refId": "image_0",
                    "sr": 1,
                    "ks": generate_transform(effect_id, total_frames),
                    "ao": 0,
                    "ip": 0,
                    "op": total_frames,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }
        raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
        tgs_data = gzip.compress(raw_json, compresslevel=9)
        if len(tgs_data) <= 63 * 1024:
            break
        max_dim = int(max_dim * 0.78)
    return tgs_data


async def send_animated_sticker(
    chat_id: int,
    image_bytes: bytes,
    effect_id: str,
    page: int,
    context: ContextTypes.DEFAULT_TYPE,
):
    eff = EFFECT_BY_ID.get(effect_id, EFFECTS[0])
    tgs_bytes = await asyncio.to_thread(make_tgs_bytes, image_bytes, eff["id"])
    size_kb = len(tgs_bytes) / 1024.0

    sticker_file = InputFile(io.BytesIO(tgs_bytes), filename=f"sticker_{eff['id']}.tgs")
    await context.bot.send_sticker(
        chat_id=chat_id,
        sticker=sticker_file,
    )

    caption_text = "\n".join(
        [
            f"✨ Эффект: <b>{eff['label']}</b>",
            f"📦 Размер файла: <b>{size_kb:.1f} КБ</b> (512×512, 60 FPS)",
            "Выбери другой эффект кнопками или напиши название в чат:",
        ]
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=caption_text,
        parse_mode=ParseMode.HTML,
        reply_markup=build_keyboard(eff["id"], page),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 Привет! Отправь мне любую картинку (<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>) — "
        "я превращу её в живой анимированный стикер <b>TGS</b> (512×512, 60 FPS).\n\n"
        "Доступно <b>30 эффектов</b> анимации."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    if msg.sticker:
        if msg.sticker.is_animated or msg.sticker.is_video:
            await msg.reply_text(
                "ℹ️ Это уже готовый анимированный стикер. Пришли обычную картинку "
                "(PNG, JPG или WEBP), чтобы наложить эффект."
            )
            return
        tg_file = await msg.sticker.get_file()
        bio = io.BytesIO()
        await tg_file.download_to_memory(bio)
        image_bytes = bio.getvalue()
    elif msg.photo:
        photo = msg.photo[-1]
        tg_file = await photo.get_file()
        bio = io.BytesIO()
        await tg_file.download_to_memory(bio)
        image_bytes = bio.getvalue()
    elif msg.document:
        doc = msg.document
        mime = (doc.mime_type or "").lower()
        fname = (doc.file_name or "").lower()
        if fname.endswith(".tgs") or "tgsticker" in mime:
            await msg.reply_text(
                "ℹ️ Это готовый файл <b>.tgs</b>. Чтобы сделать анимацию, пришли исходную картинку "
                "(<b>PNG</b>, <b>JPG</b> или <b>WEBP</b>).",
                parse_mode=ParseMode.HTML,
            )
            return
        if not (mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))):
            await msg.reply_text(
                "❌ Неподдерживаемый формат. Отправьте картинку в формате <b>PNG</b>, <b>JPG</b> или <b>WEBP</b>.",
                parse_mode=ParseMode.HTML,
            )
            return
        tg_file = await doc.get_file()
        bio = io.BytesIO()
        await tg_file.download_to_memory(bio)
        image_bytes = bio.getvalue()
    else:
        return

    context.user_data["last_image"] = image_bytes
    context.user_data["last_effect"] = "bounce"
    context.user_data["last_page"] = 0

    await send_animated_sticker(
        chat_id=msg.chat_id,
        image_bytes=image_bytes,
        effect_id="bounce",
        page=0,
        context=context,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if data == "noop":
        return

    parts = data.split(":")
    if len(parts) != 3:
        return

    action, eff_id, page_str = parts
    page = int(page_str) if page_str.isdigit() else 0

    if action == "page":
        await query.edit_message_reply_markup(reply_markup=build_keyboard(eff_id, page))
        context.user_data["last_page"] = page
        return

    if action == "eff":
        image_bytes = context.user_data.get("last_image")
        if not image_bytes:
            await query.message.reply_text("📤 Сначала отправьте картинку, чтобы применить эффект.")
            return
        context.user_data["last_effect"] = eff_id
        context.user_data["last_page"] = page
        await send_animated_sticker(
            chat_id=query.message.chat_id,
            image_bytes=image_bytes,
            effect_id=eff_id,
            page=page,
            context=context,
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return

    eff = find_effect_by_text(msg.text)
    if not eff:
        await msg.reply_text(
            "Напиши название одного из 30 эффектов (например: <b>Прыжок</b>, <b>Пульс</b>, <b>Желе</b>) "
            "или отправь картинку.",
            parse_mode=ParseMode.HTML,
        )
        return

    image_bytes = context.user_data.get("last_image")
    if not image_bytes:
        await msg.reply_text("📤 Сначала отправьте картинку, чтобы применить этот эффект.")
        return

    idx = next((i for i, item in enumerate(EFFECTS) if item["id"] == eff["id"]), 0)
    page = idx // PAGE_SIZE
    context.user_data["last_effect"] = eff["id"]
    context.user_data["last_page"] = page

    await send_animated_sticker(
        chat_id=msg.chat_id,
        image_bytes=image_bytes,
        effect_id=eff["id"],
        page=page,
        context=context,
    )


async def health_check(request):
    return web.Response(text="OK")


async def run_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not set")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL, handle_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    web_app = web.Application()
    web_app.router.add_get("/", health_check)
    web_app.router.add_get("/health", health_check)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Health server running on port {PORT}")

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("Telegram bot polling started")

    stop_event = asyncio.Event()
    await stop_event.wait()


if __name__ == "__main__":
    asyncio.run(run_bot())
