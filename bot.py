import asyncio
import base64
import gzip
import io
import json
import logging
import os

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageOps

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

USER_CANVASES = {}

PRESET_LABELS = {
    "coin": "🪙 Монетка",
    "flip": "🤸 Сальто 360°",
    "giggle": "😂 Хихикает",
    "jump": "🥳 Прыжки (желе)",
    "angry": "😡 Злится (дрожь)",
    "sad": "😢 Грустный вздох",
    "scared": "😱 Испуг",
    "heart": "💓 Сердцебиение",
    "wave": "🌊 Волна",
    "fade": "✨ Появление",
    "neon": "💡 Неон",
    "pendulum": "⚖️ Маятник",
}

def get_animations_keyboard():
    buttons = [
        [
            InlineKeyboardButton(text="🪙 Монетка", callback_data="anim:coin"),
            InlineKeyboardButton(text="🤸 Сальто 360°", callback_data="anim:flip"),
        ],
        [
            InlineKeyboardButton(text="😂 Хихикает", callback_data="anim:giggle"),
            InlineKeyboardButton(text="🥳 Прыжки (желе)", callback_data="anim:jump"),
        ],
        [
            InlineKeyboardButton(text="😡 Злится (дрожь)", callback_data="anim:angry"),
            InlineKeyboardButton(text="😢 Грустный вздох", callback_data="anim:sad"),
        ],
        [
            InlineKeyboardButton(text="😱 Испуг", callback_data="anim:scared"),
            InlineKeyboardButton(text="💓 Сердцебиение", callback_data="anim:heart"),
        ],
        [
            InlineKeyboardButton(text="🌊 Волна", callback_data="anim:wave"),
            InlineKeyboardButton(text="✨ Появление", callback_data="anim:fade"),
        ],
        [
            InlineKeyboardButton(text="💡 Неон", callback_data="anim:neon"),
            InlineKeyboardButton(text="⚖️ Маятник", callback_data="anim:pendulum"),
        ],
        [
            InlineKeyboardButton(text="✍️ Свой текст (ИИ)", callback_data="anim:custom_hint"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def remove_solid_bg_and_prepare(image_bytes):
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img).convert("RGBA")
    w, h = img.size
    pixels = img.load()
    alpha_extrema = img.getchannel("A").getextrema()
    has_transparency = alpha_extrema is not None and alpha_extrema[0] < 250
    if not has_transparency and w > 2 and h > 2:
        corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
        bg = corners[0]
        tolerance = 38
        def is_bg(px):
            return (
                abs(px[0] - bg[0]) <= tolerance
                and abs(px[1] - bg[1]) <= tolerance
                and abs(px[2] - bg[2]) <= tolerance
            )
        if sum(1 for c in corners if is_bg(c)) >= 2:
            visited = set()
            stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
            for x, y in stack:
                visited.add((x, y))
            while stack:
                cx, cy = stack.pop()
                if is_bg(pixels[cx, cy]):
                    pixels[cx, cy] = (0, 0, 0, 0)
                    for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                        if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in visited:
                            visited.add((nx, ny))
                            stack.append((nx, ny))
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((450, 450), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas

def get_preset_ks(preset_key, render_size):
    s = round((512 / render_size) * 100, 2)
    half = render_size / 2
    base_o = {"a": 0, "k": 100}
    base_r = {"a": 0, "k": 0}
    base_p = {"a": 0, "k": [256, 256, 0]}
    base_a = {"a": 0, "k": [half, half, 0]}
    base_s = {"a": 0, "k": [s, s]}
    if preset_key == "coin":
        return {
            "o": base_o, "r": base_r, "p": base_p, "a": base_a,
            "s": {"a": 1, "k": [
                {"t": 0, "s": [s, s]}, {"t": 30, "s": [0, s]},
                {"t": 60, "s": [-s, s]}, {"t": 90, "s": [0, s]}, {"t": 120, "s": [s, s]}
            ]},
        }
    if preset_key == "flip":
        return {
            "o": base_o, "a": base_a,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 20, "s": [0]}, {"t": 80, "s": [360]}, {"t": 120, "s": [360]}]},
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 256, 0]}, {"t": 50, "s": [256, 195, 0]}, {"t": 90, "s": [256, 256, 0]}, {"t": 120, "s": [256, 256, 0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.9, s * 0.9]}, {"t": 50, "s": [s * 0.85, s * 0.85]}, {"t": 90, "s": [s * 0.9, s * 0.9]}, {"t": 120, "s": [s * 0.9, s * 0.9]}]},
        }
    if preset_key == "giggle":
        return {
            "o": base_o, "a": base_a, "s": base_s,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 15, "s": [-8]}, {"t": 30, "s": [8]}, {"t": 45, "s": [-8]}, {"t": 60, "s": [8]}, {"t": 75, "s": [-6]}, {"t": 90, "s": [6]}, {"t": 120, "s": [0]}]},
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 256, 0]}, {"t": 15, "s": [256, 238, 0]}, {"t": 30, "s": [256, 256, 0]}, {"t": 45, "s": [256, 238, 0]}, {"t": 60, "s": [256, 256, 0]}, {"t": 75, "s": [256, 242, 0]}, {"t": 90, "s": [256, 256, 0]}, {"t": 120, "s": [256, 256, 0]}]},
        }
    if preset_key == "jump":
        return {
            "o": base_o, "r": base_r, "a": base_a,
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 265, 0]}, {"t": 15, "s": [256, 275, 0]}, {"t": 45, "s": [256, 200, 0]}, {"t": 75, "s": [256, 275, 0]}, {"t": 95, "s": [256, 265, 0]}, {"t": 120, "s": [256, 265, 0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.9, s * 0.9]}, {"t": 15, "s": [s * 1.05, s * 0.78]}, {"t": 45, "s": [s * 0.82, s * 1.05]}, {"t": 75, "s": [s * 1.05, s * 0.78]}, {"t": 95, "s": [s * 0.9, s * 0.9]}, {"t": 120, "s": [s * 0.9, s * 0.9]}]},
        }
    if preset_key == "angry":
        return {
            "o": base_o, "a": base_a,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 10, "s": [-5]}, {"t": 20, "s": [5]}, {"t": 30, "s": [-5]}, {"t": 40, "s": [5]}, {"t": 50, "s": [-5]}, {"t": 60, "s": [5]}, {"t": 70, "s": [-4]}, {"t": 80, "s": [4]}, {"t": 120, "s": [0]}]},
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 256, 0]}, {"t": 10, "s": [248, 254, 0]}, {"t": 20, "s": [264, 258, 0]}, {"t": 30, "s": [248, 258, 0]}, {"t": 40, "s": [264, 254, 0]}, {"t": 50, "s": [248, 256, 0]}, {"t": 60, "s": [264, 256, 0]}, {"t": 120, "s": [256, 256, 0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s, s]}, {"t": 30, "s": [s * 1.08, s * 1.08]}, {"t": 60, "s": [s * 1.08, s * 1.08]}, {"t": 120, "s": [s, s]}]},
        }
    if preset_key == "sad":
        return {
            "o": base_o, "a": base_a,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 50, "s": [-6]}, {"t": 80, "s": [-6]}, {"t": 120, "s": [0]}]},
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 250, 0]}, {"t": 50, "s": [256, 274, 0]}, {"t": 80, "s": [256, 274, 0]}, {"t": 120, "s": [256, 250, 0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s, s]}, {"t": 50, "s": [s * 1.04, s * 0.88]}, {"t": 80, "s": [s * 1.04, s * 0.88]}, {"t": 120, "s": [s, s]}]},
        }
    if preset_key == "scared":
        return {
            "o": base_o, "a": base_a,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 12, "s": [-10]}, {"t": 22, "s": [-6]}, {"t": 32, "s": [-11]}, {"t": 42, "s": [-7]}, {"t": 120, "s": [0]}]},
            "p": {"a": 1, "k": [{"t": 0, "s": [256, 260, 0]}, {"t": 12, "s": [256, 215, 0]}, {"t": 50, "s": [256, 218, 0]}, {"t": 120, "s": [256, 260, 0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.9, s * 0.9]}, {"t": 12, "s": [s * 0.85, s * 1.05]}, {"t": 50, "s": [s * 0.92, s * 0.92]}, {"t": 120, "s": [s * 0.9, s * 0.9]}]},
        }
    if preset_key == "heart":
        return {
            "o": base_o, "r": base_r, "p": base_p, "a": base_a,
            "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.92, s * 0.92]}, {"t": 15, "s": [s * 1.08, s * 1.08]}, {"t": 30, "s": [s * 0.94, s * 0.94]}, {"t": 45, "s": [s * 1.12, s * 1.12]}, {"t": 65, "s": [s * 0.92, s * 0.92]}, {"t": 120, "s": [s * 0.92, s * 0.92]}]},
        }
    if preset_key == "fade":
        return {
            "r": base_r, "p": base_p, "a": base_a,
            "o": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 40, "s": [100]}, {"t": 85, "s": [100]}, {"t": 120, "s": [0]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.8, s * 0.8]}, {"t": 40, "s": [s, s]}, {"t": 85, "s": [s, s]}, {"t": 120, "s": [s * 0.8, s * 0.8]}]},
        }
    if preset_key == "neon":
        return {
            "r": base_r, "p": base_p, "a": base_a,
            "o": {"a": 1, "k": [{"t": 0, "s": [100]}, {"t": 15, "s": [30]}, {"t": 30, "s": [100]}, {"t": 60, "s": [100]}, {"t": 75, "s": [25]}, {"t": 90, "s": [100]}, {"t": 120, "s": [100]}]},
            "s": {"a": 1, "k": [{"t": 0, "s": [s, s]}, {"t": 30, "s": [s * 1.05, s * 1.05]}, {"t": 90, "s": [s * 1.05, s * 1.05]}, {"t": 120, "s": [s, s]}]},
        }
    if preset_key == "pendulum":
        return {
            "o": base_o,
            "r": {"a": 1, "k": [{"t": 0, "s": [0]}, {"t": 30, "s": [-16]}, {"t": 90, "s": [16]}, {"t": 120, "s": [0]}]},
            "p": {"a": 0, "k": [256, 360, 0]},
            "a": {"a": 0, "k": [half, render_size * 0.85, 0]},
            "s": {"a": 0, "k": [s * 0.9, s * 0.9]},
        }
    return {
        "o": base_o, "a": base_a,
        "r": {"a": 1, "k": [{"t": 0, "s": [-4]}, {"t": 60, "s": [4]}, {"t": 120, "s": [-4]}]},
        "p": {"a": 1, "k": [{"t": 0, "s": [256, 266, 0]}, {"t": 60, "s": [256, 242, 0]}, {"t": 120, "s": [256, 266, 0]}]},
        "s": {"a": 1, "k": [{"t": 0, "s": [s * 0.96, s * 0.96]}, {"t": 60, "s": [s * 1.02, s * 1.02]}, {"t": 120, "s": [s * 0.96, s * 0.96]}]},
    }

def match_preset_from_text(text):
    t = text.lower()
    if any(w in t for w in ("монет", "coin", "разворот")): return "coin"
    if any(w in t for w in ("сальто", "кувырок", "360", "волчк", "оборот")): return "flip"
    if any(w in t for w in ("хихик", "сме", "рж", "весел")): return "giggle"
    if any(w in t for w in ("прыг", "раду", "желе", "лику", "скач")): return "jump"
    if any(w in t for w in ("зл", "дрож", "вибр", "тряс", "бешен")): return "angry"
    if any(w in t for w in ("груст", "вздох", "устал", "осед")): return "sad"
    if any(w in t for w in ("испуг", "шок", "отскок", "страх")): return "scared"
    if any(w in t for w in ("сердц", "пульс", "тук")): return "heart"
    if any(w in t for w in ("появл", "исчез", "прозрач", "fade")): return "fade"
    if any(w in t for w in ("неон", "мига", "мерца", "вспыш")): return "neon"
    if any(w in t for w in ("маятник", "неваляш", "кача", "кива")): return "pendulum"
    if any(w in t for w in ("волн", "парит", "левит")): return "wave"
    return None

async def generate_ai_ks(user_prompt, render_size):
    matched = match_preset_from_text(user_prompt)
    if matched:
        return get_preset_ks(matched, render_size)
    if not GROQ_API_KEY:
        return get_preset_ks("wave", render_size)
    s = round((512 / render_size) * 100, 2)
    half = render_size / 2
    prompt_parts = [
        "Ты эксперт по 2D Lottie JSON для Telegram TGS (60 FPS, 120 кадров t=0..120).",
        "Верни ТОЛЬКО валидный 2D JSON-объект для свойства ks (ключи: o, r, p, a, s).",
        "Запрещено использовать 3D-свойства или массивы из 3 чисел в s и r.",
        f"Центр позиции p: [256, 256, 0]. Якорь a: [{half}, {half}, 0].",
        f"Базовый масштаб s: [{s}, {s}] (максимум {round(s * 1.12, 1)}).",
        "Анимация обязана быть зацикленной: значения в t=0 и t=120 должны совпадать.",
    ]
    system_prompt = " ".join(prompt_parts)
    try:
        completion = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Создай 2D анимацию: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=12.0,
        )
        raw = json.loads(completion.choices[0].message.content)
        if all(k in raw for k in ("o", "r", "p", "a", "s")):
            return raw
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
    return get_preset_ks("wave", render_size)

async def build_tgs_from_canvas(canvas, preset_key=None, custom_prompt=None):
    for render_size in [220, 180, 150, 128, 100]:
        resized = canvas.resize((render_size, render_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="WEBP", quality=75, method=6)
        b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")
        if preset_key:
            ks_data = get_preset_ks(preset_key, render_size)
        else:
            ks_data = await generate_ai_ks(custom_prompt or "волна", render_size)
        lottie_json = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji512",
            "ddd": 0,
            "assets": [{
                "id": "img_0",
                "w": render_size,
                "h": render_size,
                "u": "",
                "p": f"data:image/webp;base64,{b64_img}",
                "e": 1,
            }],
            "layers": [{
                "ddd": 0,
                "ind": 1,
                "ty": 2,
                "nm": "EmojiLayer",
                "refId": "img_0",
                "sr": 1,
                "ks": ks_data,
                "ip": 0,
                "op": 120,
                "st": 0,
            }],
        }
        tgs_bytes = gzip.compress(
            json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        )
        if len(tgs_bytes) < 63000:
            return tgs_bytes
    return None

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    welcome_text = (
        "Привет! Отправь мне любую картинку (фото или файлом).\n\n"
        "• Если отправишь без текста — я открою меню с 12 готовыми 2D-анимациями.\n"
        "• Если напишешь описание в подписи (или просто в чат после фото) — нейросеть создаст анимацию по твоим словам!"
    )
    await message.answer(welcome_text)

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
        await message.answer("Пожалуйста, отправь именно изображение (фото или файл).")
        return
    status_msg = await message.answer("⏳ Подготавливаю картинку (512×512)...")
    try:
        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)
        canvas = await asyncio.to_thread(remove_solid_bg_and_prepare, img_io.getvalue())
        USER_CANVASES[message.from_user.id] = canvas
        if message.caption and message.caption.strip():
            prompt = message.caption.strip()
            await status_msg.edit_text(f"✨ Создаю анимацию: «{prompt}»...")
            tgs_data = await build_tgs_from_canvas(canvas, custom_prompt=prompt)
            if tgs_data:
                result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
                await message.answer_document(
                    result_file,
                    caption=f"✅ Готово! Анимация: {prompt} (512×512)",
                )
            else:
                await status_msg.edit_text("❌ Картинка слишком сложная для лимита 64 КБ.")
        await status_msg.edit_text(
            "Выбери готовую 2D-анимацию кнопкой ниже или просто напиши своё описание в чат:",
            reply_markup=get_animations_keyboard(),
        )
    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"❌ Ошибка обработки картинки: {type(e).__name__}: {e}")

@dp.callback_query(F.data.startswith("anim:"))
async def handle_animation_button(callback: types.CallbackQuery):
    action = callback.data.split(":", 1)[1]
    if action == "custom_hint":
        await callback.answer("Просто напиши движение текстом в чат!", show_alert=True)
        return
    user_id = callback.from_user.id
    canvas = USER_CANVASES.get(user_id)
    if canvas is None:
        await callback.answer("Картинка не найдена в памяти. Отправь её заново!", show_alert=True)
        return
    label = PRESET_LABELS.get(action, action)
    await callback.answer(f"Собираю: {label}...")
    tgs_data = await build_tgs_from_canvas(canvas, preset_key=action)
    if not tgs_data:
        await callback.message.answer("❌ Не удалось уложить картинку в лимит 64 КБ.")
        return
    result_file = types.BufferedInputFile(tgs_data, filename=f"emoji_{action}_512.tgs")
    await callback.message.answer_document(
        result_file,
        caption=f"✅ Готово! Эффект: {label} (512×512)",
    )

@dp.message(F.text & ~F.text.startswith("/"))
async def handle_custom_text(message: types.Message):
    user_id = message.from_user.id
    canvas = USER_CANVASES.get(user_id)
    if canvas is None:
        await message.answer("Сначала отправь мне картинку, а затем напиши, как её анимировать!")
        return
    prompt = message.text.strip()
    status_msg = await message.answer(f"✨ Генерирую анимацию по запросу: «{prompt}»...")
    tgs_data = await build_tgs_from_canvas(canvas, custom_prompt=prompt)
    if not tgs_data:
        await status_msg.edit_text("❌ Не удалось собрать .tgs в пределах 64 КБ.")
        return
    result_file = types.BufferedInputFile(tgs_data, filename="emoji_custom_512.tgs")
    await message.answer_document(
        result_file,
        caption=f"✅ Готово! Анимация: {prompt} (512×512)",
    )
    await status_msg.delete()

async def health_check(request):
    return web.Response(text="Bot is running!")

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
