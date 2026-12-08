import asyncio
import gzip
import io
import json
import logging
import os
import traceback

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from groq import AsyncGroq
from PIL import Image

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

USER_IMAGES: dict[int, bytes] = {}

PRESETS = {
    "coin": ("🪙 Монетка", "Крутится как монетка", False),
    "flip": ("🤸 Сальто 360°", "Сальто 360", True),
    "giggle": ("😂 Хихикает", "Хихикает", True),
    "jump": ("🥳 Прыжки (желе)", "Прыгает от радости", True),
    "angry": ("😡 Злится (дрожь)", "Злится и дрожит", False),
    "sad": ("😢 Грустный вздох", "Грустный вздох", False),
    "scared": ("😱 Испуг", "Испугался", True),
    "heart": ("💓 Сердцебиение", "Сердцебиение", False),
    "wave": ("🌊 Волна", "Плавная волна", False),
    "fade": ("✨ Появление", "Появление из прозрачности", False),
    "neon": ("💡 Неон", "Неон", False),
    "pendulum": ("⚖️ Маятник", "Маятник", True),
}


def get_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for key, (label, _, _) in PRESETS.items():
        row.append(InlineKeyboardButton(text=label, callback_data=f"anim:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        InlineKeyboardButton(
            text="✍️ Свой текст (просто напиши в чат)",
            callback_data="anim:custom_hint",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def remove_solid_bg(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    w, h = rgba.size
    pixels = rgba.load()

    alpha_extrema = rgba.getchannel("A").getextrema()
    if alpha_extrema and alpha_extrema[0] < 240:
        return rgba

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    def is_bg(px):
        return abs(px[0] - bg_r) + abs(px[1] - bg_g) + abs(px[2] - bg_b) < 48

    visited = bytearray(w * h)
    stack = []

    for x in range(w):
        for y in (0, h - 1):
            if is_bg(pixels[x, y]):
                stack.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if is_bg(pixels[x, y]):
                stack.append((x, y))

    while stack:
        cx, cy = stack.pop()
        idx = cy * w + cx
        if visited[idx]:
            continue
        visited[idx] = 1
        if is_bg(pixels[cx, cy]):
            pixels[cx, cy] = (0, 0, 0, 0)
            if cx > 0:
                stack.append((cx - 1, cy))
            if cx < w - 1:
                stack.append((cx + 1, cy))
            if cy > 0:
                stack.append((cx, cy - 1))
            if cy < h - 1:
                stack.append((cx, cy + 1))

    return rgba


def trace_contours_to_shapes(
    img: Image.Image, grid_size: int, max_colors: int, canvas_target: int
) -> list:
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    small = Image.new("RGBA", (grid_size, grid_size), (0, 0, 0, 0))
    scale_in = (grid_size * 0.96) / max(img.width, img.height)
    nw = max(1, int(img.width * scale_in))
    nh = max(1, int(img.height * scale_in))
    resized = img.resize((nw, nh), Image.Resampling.NEAREST)
    ox = (grid_size - nw) // 2
    oy = (grid_size - nh) // 2
    small.paste(resized, (ox, oy))

    rgb_quant = small.convert("RGB").quantize(
        colors=max_colors, method=Image.Quantize.MEDIANCUT
    )
    palette = rgb_quant.getpalette()
    q_pixels = rgb_quant.load()
    a_pixels = small.getchannel("A").load()

    color_rects: dict[int, list] = {}
    for y in range(grid_size):
        x = 0
        while x < grid_size:
            if a_pixels[x, y] < 128:
                x += 1
                continue
            c_idx = q_pixels[x, y]
            x_start = x
            while x < grid_size and a_pixels[x, y] >= 128 and q_pixels[x, y] == c_idx:
                x += 1
            color_rects.setdefault(c_idx, []).append((x_start, y, x - x_start, 1))

    merged_by_color: dict[int, list] = {}
    for c_idx, rects in color_rects.items():
        rects.sort(key=lambda r: (r[0], r[2], r[1]))
        merged = []
        for r in rects:
            if (
                merged
                and merged[-1][0] == r[0]
                and merged[-1][2] == r[2]
                and merged[-1][1] + merged[-1][3] == r[1]
            ):
                prev = merged[-1]
                merged[-1] = (prev[0], prev[1], prev[2], prev[3] + 1)
            else:
                merged.append(r)
        merged_by_color[c_idx] = merged

    pixel_step = canvas_target / grid_size
    offset_canvas = (512 - canvas_target) / 2.0
    shapes = []

    for idx, (c_idx, rects) in enumerate(merged_by_color.items()):
        r = palette[c_idx * 3] / 255.0
        g = palette[c_idx * 3 + 1] / 255.0
        b = palette[c_idx * 3 + 2] / 255.0

        group_items = []
        for rx, ry, rw, rh in rects:
            w_px = round(rw * pixel_step + 0.35, 2)
            h_px = round(rh * pixel_step + 0.35, 2)
            cx = round(offset_canvas + (rx + rw / 2.0) * pixel_step, 2)
            cy = round(offset_canvas + (ry + rh / 2.0) * pixel_step, 2)
            group_items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [w_px, h_px]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0},
                "nm": "Rect",
            })

        group_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "bm": 0,
            "nm": "Fill",
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
            "sk": {"a": 0, "k": 0},
            "sa": {"a": 0, "k": 0},
            "nm": "Transform",
        })

        shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": f"ColorGroup_{idx}",
            "np": len(group_items),
            "cix": 2,
            "bm": 0,
            "ix": idx + 1,
        })

    return shapes


def get_builtin_ks(prompt: str) -> tuple[dict, bool]:
    p = prompt.lower()

    base_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "разворот" in p:
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 30, "s": [6, 100, 100]},
                {"t": 60, "s": [-100, 100, 100]},
                {"t": 90, "s": [-6, 100, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base_ks, False

    if "сальто" in p or "кувырок" in p or "оборот" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 270, 0]},
                {"t": 60, "s": [256, 210, 0]},
                {"t": 120, "s": [256, 270, 0]},
            ],
        }
        base_ks["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 120, "s": [360]},
            ],
        }
        return base_ks, True

    if "хихик" in p or "сме" in p or "весел" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 20, "s": [256, 236, 0]},
                {"t": 40, "s": [256, 256, 0]},
                {"t": 60, "s": [256, 236, 0]},
                {"t": 80, "s": [256, 256, 0]},
                {"t": 100, "s": [256, 236, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base_ks["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-10]},
                {"t": 90, "s": [10]},
                {"t": 120, "s": [0]},
            ],
        }
        return base_ks, True

    if "прыг" in p or "раду" in p or "желе" in p or "мяч" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 276, 0]},
                {"t": 30, "s": [256, 210, 0]},
                {"t": 60, "s": [256, 276, 0]},
                {"t": 90, "s": [256, 210, 0]},
                {"t": 120, "s": [256, 276, 0]},
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [112, 86, 100]},
                {"t": 30, "s": [90, 112, 100]},
                {"t": 60, "s": [112, 86, 100]},
                {"t": 90, "s": [90, 112, 100]},
                {"t": 120, "s": [112, 86, 100]},
            ],
        }
        return base_ks, True

    if "зл" in p or "дрож" in p or "вибр" in p or "тряс" in p:
        frames_p = []
        for t in range(0, 121, 10):
            dx = 0 if t in (0, 120) else (10 if (t // 10) % 2 == 1 else -10)
            frames_p.append({"t": t, "s": [256 + dx, 256, 0]})
        base_ks["p"] = {"a": 1, "k": frames_p}
        base_ks["s"] = {"a": 0, "k": [104, 104, 100]}
        return base_ks, False

    if "груст" in p or "вздох" in p or "устал" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 250, 0]},
                {"t": 65, "s": [256, 278, 0]},
                {"t": 120, "s": [256, 250, 0]},
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 65, "s": [106, 92, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base_ks, False

    if "испуг" in p or "шок" in p or "отскок" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 15, "s": [256, 215, 0]},
                {"t": 80, "s": [256, 262, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 15, "s": [86, 118, 100]},
                {"t": 80, "s": [104, 96, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base_ks, True

    if "сердц" in p or "пульс" in p:
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 15, "s": [116, 116, 100]},
                {"t": 30, "s": [96, 96, 100]},
                {"t": 45, "s": [112, 112, 100]},
                {"t": 70, "s": [100, 100, 100]},
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
        return base_ks, False

    if "появл" in p or "исчез" in p or "fade" in p:
        base_ks["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 50, "s": [100]},
                {"t": 90, "s": [100]},
                {"t": 120, "s": [0]},
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [85, 85, 100]},
                {"t": 50, "s": [100, 100, 100]},
                {"t": 120, "s": [85, 85, 100]},
            ],
        }
        return base_ks, False

    if "неон" in p or "мига" in p or "мерц" in p:
        base_ks["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100]},
                {"t": 20, "s": [25]},
                {"t": 40, "s": [100]},
                {"t": 60, "s": [25]},
                {"t": 80, "s": [100]},
                {"t": 120, "s": [100]},
            ],
        }
        return base_ks, False

    if "маятник" in p or "неваляш" in p or "кача" in p:
        base_ks["a"] = {"a": 0, "k": [256, 480, 0]}
        base_ks["p"] = {"a": 0, "k": [256, 480, 0]}
        base_ks["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-16]},
                {"t": 90, "s": [16]},
                {"t": 120, "s": [0]},
            ],
        }
        return base_ks, True

    base_ks["p"] = {
        "a": 1,
        "k": [
            {"t": 0, "s": [256, 246, 0]},
            {"t": 60, "s": [256, 266, 0]},
            {"t": 120, "s": [256, 246, 0]},
        ],
    }
    base_ks["r"] = {
        "a": 1,
        "k": [
            {"t": 0, "s": [-4]},
            {"t": 60, "s": [4]},
            {"t": 120, "s": [-4]},
        ],
    }
    return base_ks, False


async def ask_groq_ks(prompt: str) -> dict | None:
    if not groq_client:
        return None
    sys_msg = (
        "Ты эксперт по Telegram Lottie TGS (60 FPS, 120 кадров t=0..120, холст 512x512). "
        "Верни ТОЛЬКО валидный JSON объекта 'ks' с ключами 'o', 'r', 'p', 'a', 's'. "
        "Центр: p=[256,256,0], a=[256,256,0], масштаб s=[100,100,100]. "
        "Кадр t=0 и t=120 обязаны совпадать. Без 3D и без markdown."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            return data
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
    return None


def build_valid_tgs_bytes(
    image_bytes: bytes, ks_data: dict, wide_motion: bool
) -> bytes:
    raw_img = Image.open(io.BytesIO(image_bytes))
    clean_img = remove_solid_bg(raw_img)
    canvas_target = 440 if wide_motion else 492

    configs = [
        (64, 24),
        (56, 20),
        (48, 16),
        (40, 12),
        (32, 8),
    ]

    last_tgs = b""
    for grid_size, max_colors in configs:
        shapes = trace_contours_to_shapes(
            clean_img, grid_size, max_colors, canvas_target
        )
        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji512",
            "ddd": 0,
            "tgs": 1,
            "assets": [],
            "layers": [{
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "VectorLayer",
                "sr": 1,
                "ks": ks_data,
                "ao": 0,
                "shapes": shapes,
                "ip": 0,
                "op": 120,
                "st": 0,
                "bm": 0,
            }],
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        last_tgs = gzip.compress(raw_json, compresslevel=9)
        if len(last_tgs) < 62000:
            return last_tgs

    return last_tgs


async def process_and_send(
    chat_id: int, img_bytes: bytes, prompt: str, title: str, is_preset: bool
):
    status = await bot.send_message(
        chat_id, f"⏳ Собираю векторный стикер 512×512: <b>{title}</b>...", parse_mode="HTML"
    )
    try:
        if is_preset:
            ks_data, wide_motion = get_builtin_ks(prompt)
        else:
            known_words = (
                "монет", "сальто", "кувырок", "хихик", "сме", "прыг", "раду",
                "желе", "зл", "дрож", "вибр", "груст", "вздох", "испуг",
                "шок", "сердц", "пульс", "появл", "неон", "мига", "маятник", "волна", "мяч"
            )
            if any(w in prompt.lower() for w in known_words):
                ks_data, wide_motion = get_builtin_ks(prompt)
            else:
                ai_ks = await ask_groq_ks(prompt)
                if ai_ks:
                    ks_data, wide_motion = ai_ks, True
                else:
                    ks_data, wide_motion = get_builtin_ks(prompt)

        tgs_bytes = await asyncio.to_thread(
            build_valid_tgs_bytes, img_bytes, ks_data, wide_motion
        )
        size_kb = round(len(tgs_bytes) / 1024, 1)

        sticker_file = types.BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await bot.send_sticker(chat_id, sticker=sticker_file)

        await status.edit_text(
            f"✅ Готово! Эффект: <b>{title}</b>\n"
            f"📐 Холст: 512×512 | 📦 Вес: {size_kb} КБ\n\n"
            f"👉 <i>Просто перешли этот анимированный стикер выше в бот @Stickers!</i>",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(traceback.format_exc())
        await status.edit_text(f"❌ Ошибка сборки: {e}", parse_mode="HTML")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Отправь мне любую картинку (фото или файлом).\n\n"
        "Я вырежу однотонный фон, переведу её в вектор 512×512 и пришлю готовый анимированный стикер, который можно сразу переслать в @Stickers!"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if message.photo:
        file_id = message.photo[-1].file_id
    elif (
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("image/")
    ):
        file_id = message.document.file_id
    else:
        await message.answer("Отправь, пожалуйста, картинку (фото или файл).")
        return

    file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    img_bytes = buf.getvalue()

    USER_IMAGES[message.from_user.id] = img_bytes

    await message.answer(
        "🎨 Картинку запомнила! Выбери готовую 2D-анимацию кнопкой ниже или напиши своё описание в чат:",
        reply_markup=get_keyboard(),
    )

    if message.caption and message.caption.strip():
        cap = message.caption.strip()
        await process_and_send(message.chat.id, img_bytes, cap, cap, is_preset=False)


@dp.callback_query(F.data.startswith("anim:"))
async def handle_preset_callback(callback: types.CallbackQuery):
    key = callback.data.split(":", 1)[1]
    if key == "custom_hint":
        await callback.answer(
            "Просто напиши в чат текстом, как анимировать картинку!", show_alert=True
        )
        return

    img_bytes = USER_IMAGES.get(callback.from_user.id)
    if not img_bytes:
        await callback.answer(
            "Сервер перезапускался и забыл картинку — отправь её ещё раз!",
            show_alert=True,
        )
        return

    await callback.answer()
    label, prompt, _ = PRESETS[key]
    await process_and_send(
        callback.message.chat.id, img_bytes, prompt, label, is_preset=True
    )


@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_prompt(message: types.Message):
    img_bytes = USER_IMAGES.get(message.from_user.id)
    if not img_bytes:
        await message.answer(
            "Сначала отправь картинку, а потом выбери кнопку или напиши описание анимации!"
        )
        return

    prompt = message.text.strip()
    await process_and_send(
        message.chat.id, img_bytes, prompt, prompt, is_preset=False
    )


async def health_check(request):
    return web.Response(text="OK")


async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
