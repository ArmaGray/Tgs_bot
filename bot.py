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
from PIL import Image, ImageChops

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

# Хранилище последних картинок пользователей в оперативной памяти
user_images: dict[int, bytes] = {}

PRESETS = {
    "coin": ("🪙 Монетка", False),
    "flip": ("🤸 Сальто 360°", True),
    "giggle": ("😂 Хихикает", True),
    "jump": ("🥳 Прыжки (желе)", True),
    "angry": ("😡 Злится (дрожь)", False),
    "sad": ("😢 Грустный вздох", False),
    "scared": ("😱 Испуг", True),
    "heart": ("💓 Сердцебиение", False),
    "wave": ("🌊 Волна", False),
    "fade": ("✨ Появление", False),
    "neon": ("💡 Неон", False),
    "pendulum": ("⚖️ Маятник", True),
}


def get_menu_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    items = list(PRESETS.items())
    for i in range(0, len(items), 2):
        row = [
            InlineKeyboardButton(text=items[i][1][0], callback_data=f"anim:{items[i][0]}")
        ]
        if i + 1 < len(items):
            row.append(
                InlineKeyboardButton(text=items[i + 1][1][0], callback_data=f"anim:{items[i + 1][0]}")
            )
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="✍️ Свой текст (ИИ)", callback_data="anim:custom")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def remove_bg_and_prepare(image_bytes: bytes, wide_motion: bool = False) -> Image.Image:
    """Мягко удаляет однотонный фон с краёв и вписывает в холст 512x512."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")

    # Проверяем, есть ли уже прозрачность
    alpha = img.getchannel("A")
    if alpha.getextrema()[0] == 255:
        # Берём цвет верхнего левого пикселя как фон и делаем близкие цвета прозрачными
        bg_color = img.getpixel((0, 0))[:3]
        rgb_img = img.convert("RGB")
        bg_img = Image.new("RGB", img.size, bg_color)
        diff = ImageChops.difference(rgb_img, bg_img).convert("L")
        # Порог чувствительности фона
        mask = diff.point(lambda p: 255 if p > 28 else 0)
        img.putalpha(mask)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    target_box = 444 if wide_motion else 496
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((target_box, target_box), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


def get_preset_ks(preset_key: str, render_size: int) -> dict:
    """Возвращает выверенные 2D keyframes для готовых пресетов (60 FPS, 120 кадров)."""
    s = round((512 / render_size) * 100, 2)
    h = render_size / 2
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [h, h, 0]},
        "s": {"a": 0, "k": [s, s]},
    }

    if preset_key == "coin":
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s, s]},
                {"t": 30, "s": [0, s]},
                {"t": 60, "s": [-s, s]},
                {"t": 90, "s": [0, s]},
                {"t": 120, "s": [s, s]},
            ],
        }
    elif preset_key == "flip":
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 20, "s": [0]},
                {"t": 90, "s": [360]},
                {"t": 120, "s": [360]},
            ],
        }
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 55, "s": [256, 210, 0]},
                {"t": 100, "s": [256, 256, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
    elif preset_key == "giggle":
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 15, "s": [256, 238, 0]},
                {"t": 30, "s": [256, 256, 0]},
                {"t": 45, "s": [256, 238, 0]},
                {"t": 60, "s": [256, 256, 0]},
                {"t": 75, "s": [256, 242, 0]},
                {"t": 90, "s": [256, 256, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 15, "s": [-8]},
                {"t": 30, "s": [8]},
                {"t": 45, "s": [-8]},
                {"t": 60, "s": [8]},
                {"t": 75, "s": [-4]},
                {"t": 90, "s": [0]},
                {"t": 120, "s": [0]},
            ],
        }
    elif preset_key == "jump":
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 265, 0]},
                {"t": 20, "s": [256, 272, 0]},
                {"t": 55, "s": [256, 212, 0]},
                {"t": 90, "s": [256, 270, 0]},
                {"t": 120, "s": [256, 265, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s, s]},
                {"t": 20, "s": [s * 1.08, s * 0.88]},
                {"t": 55, "s": [s * 0.92, s * 1.08]},
                {"t": 90, "s": [s * 1.06, s * 0.9]},
                {"t": 120, "s": [s, s]},
            ],
        }
    elif preset_key == "angry":
        keys_p = []
        for t in range(0, 121, 6):
            dx = 6 if (t // 6) % 2 == 0 else -6
            if t in (0, 120):
                dx = 0
            keys_p.append({"t": t, "s": [256 + dx, 256, 0]})
        base["p"] = {"a": 1, "k": keys_p}
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s, s]},
                {"t": 60, "s": [s * 1.05, s * 1.05]},
                {"t": 120, "s": [s, s]},
            ],
        }
    elif preset_key == "sad":
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 252, 0]},
                {"t": 50, "s": [256, 272, 0]},
                {"t": 85, "s": [256, 272, 0]},
                {"t": 120, "s": [256, 252, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s, s]},
                {"t": 50, "s": [s * 1.04, s * 0.92]},
                {"t": 85, "s": [s * 1.04, s * 0.92]},
                {"t": 120, "s": [s, s]},
            ],
        }
    elif preset_key == "scared":
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 12, "s": [256, 224, 0]},
                {"t": 24, "s": [251, 226, 0]},
                {"t": 36, "s": [261, 226, 0]},
                {"t": 48, "s": [251, 226, 0]},
                {"t": 60, "s": [256, 226, 0]},
                {"t": 95, "s": [256, 256, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s, s]},
                {"t": 12, "s": [s * 0.9, s * 1.08]},
                {"t": 60, "s": [s * 0.92, s * 1.05]},
                {"t": 95, "s": [s, s]},
                {"t": 120, "s": [s, s]},
            ],
        }
    elif preset_key == "heart":
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s * 0.94, s * 0.94]},
                {"t": 12, "s": [s * 1.05, s * 1.05]},
                {"t": 24, "s": [s * 0.96, s * 0.96]},
                {"t": 36, "s": [s * 1.04, s * 1.04]},
                {"t": 55, "s": [s * 0.94, s * 0.94]},
                {"t": 120, "s": [s * 0.94, s * 0.94]},
            ],
        }
    elif preset_key == "wave":
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 30, "s": [256, 242, 0]},
                {"t": 90, "s": [256, 270, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-5]},
                {"t": 90, "s": [5]},
                {"t": 120, "s": [0]},
            ],
        }
    elif preset_key == "fade":
        base["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 35, "s": [100]},
                {"t": 85, "s": [100]},
                {"t": 120, "s": [0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s * 0.85, s * 0.85]},
                {"t": 35, "s": [s, s]},
                {"t": 85, "s": [s, s]},
                {"t": 120, "s": [s * 0.85, s * 0.85]},
            ],
        }
    elif preset_key == "neon":
        base["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100]},
                {"t": 15, "s": [30]},
                {"t": 30, "s": [100]},
                {"t": 60, "s": [100]},
                {"t": 75, "s": [25]},
                {"t": 90, "s": [100]},
                {"t": 120, "s": [100]},
            ],
        }
    elif preset_key == "pendulum":
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-16]},
                {"t": 90, "s": [16]},
                {"t": 120, "s": [0]},
            ],
        }

    return base


def match_preset_from_text(text: str) -> str | None:
    t = text.lower()
    if any(w in t for w in ["монет", "coin", "разворот"]):
        return "coin"
    if any(w in t for w in ["сальто", "кувырок", "волч", "360", "оборот"]):
        return "flip"
    if any(w in t for w in ["хихик", "смех", "смеёт", "смеет", "ржёт", "ржет"]):
        return "giggle"
    if any(w in t for w in ["прыг", "раду", "желе", "скач", "лику"]):
        return "jump"
    if any(w in t for w in ["зл", "дрож", "вибр", "тряс", "бешен"]):
        return "angry"
    if any(w in t for w in ["груст", "вздох", "устал", "оседа"]):
        return "sad"
    if any(w in t for w in ["испуг", "шок", "отскок", "страх"]):
        return "scared"
    if any(w in t for w in ["сердц", "пульс", "тук"]):
        return "heart"
    if any(w in t for w in ["волн", "пар", "левит"]):
        return "wave"
    if any(w in t for w in ["появл", "исчез", "прозрач", "fade"]):
        return "fade"
    if any(w in t for w in ["неон", "мига", "мерца", "вспыш"]):
        return "neon"
    if any(w in t for w in ["маятник", "неваляш", "кача"]):
        return "pendulum"
    return None


async def generate_ai_ks(user_prompt: str, render_size: int) -> dict:
    """Запрашивает у Groq кастомную 2D Lottie-анимацию."""
    s = round((512 / render_size) * 100, 2)
    h = render_size / 2

    rules = [
        "Ты эксперт по 2D Lottie JSON для Telegram TGS (60 FPS, кадры от t=0 до t=120).",
        "Верни ТОЛЬКО валидный JSON-объект для свойства 'ks' слоя.",
        "Правила: 1) Кадры t=0 и t=120 должны совпадать для плавного цикла.",
        f"2) Центр холста p=[256, 256, 0], якорь a=[{h}, {h}, 0].",
        f"3) Базовый масштаб s=[{s}, {s}]. Не превышай масштаб более чем на 10%.",
        "4) Обязательные ключи JSON: 'o', 'r', 'p', 'a', 's'. Только 2D-значения.",
    ]
    system_prompt = " ".join(rules)

    try:
        completion = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Создай 2D анимацию: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.4,
                response_format={"type": "json_object"},
            ),
            timeout=12.0,
        )
        data = json.loads(completion.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            return data
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")

    return get_preset_ks("wave", render_size)


async def build_tgs_file(
    raw_bytes: bytes,
    preset_key: str | None = None,
    custom_prompt: str | None = None,
) -> bytes | None:
    wide = False
    if preset_key and preset_key in PRESETS:
        wide = PRESETS[preset_key][1]
    elif custom_prompt:
        matched = match_preset_from_text(custom_prompt)
        if matched:
            preset_key = matched
            wide = PRESETS[matched][1]
        else:
            wide = True

    canvas = await asyncio.to_thread(remove_bg_and_prepare, raw_bytes, wide)

    for render_size in [240, 192, 160, 132, 110]:
        resized = canvas.resize((render_size, render_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="WEBP", quality=76, method=6)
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
            "assets": [
                {
                    "id": "img_0",
                    "w": render_size,
                    "h": render_size,
                    "u": "",
                    "p": f"data:image/webp;base64,{b64_img}",
                    "e": 1,
                }
            ],
            "layers": [
                {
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
                }
            ],
        }

        tgs_bytes = gzip.compress(json.dumps(lottie_json, separators=(",", ":")).encode("utf-8"))
        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Отправь мне любую картинку (фото или файлом).
"
        "После этого ты сможешь выбрать готовую анимацию по кнопке или просто написать свой вариант текстом!"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        await message.answer("Пожалуйста, отправь именно картинку.")
        return

    file = await bot.get_file(file_id)
    img_io = io.BytesIO()
    await bot.download_file(file.file_path, img_io)
    raw_bytes = img_io.getvalue()
    user_images[message.from_user.id] = raw_bytes

    if message.caption:
        status_msg = await message.answer(f"⏳ Создаю анимацию: «{message.caption}»...")
        tgs_data = await build_tgs_file(raw_bytes, custom_prompt=message.caption)
        await status_msg.delete()
        if tgs_data:
            await message.answer_document(
                types.BufferedInputFile(tgs_data, filename="emoji_512.tgs"),
                caption=f"✅ Готово! Эффект: {message.caption} (512×512)",
            )
        else:
            await message.answer("❌ Не удалось уложиться в 64 КБ. Попробуй картинку попроще.")

    await message.answer(
        "Выбери анимацию из списка ниже или просто напиши своё описание в чат:",
        reply_markup=get_menu_keyboard(),
    )


@dp.callback_query(F.data.startswith("anim:"))
async def handle_preset_callback(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    raw_bytes = user_images.get(user_id)

    if not raw_bytes:
        await callback.answer("Картинка не найдена в памяти. Отправь её заново!", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    if action == "custom":
        await callback.answer()
        await callback.message.answer("✍️ Напиши текстом в чат, как должна двигаться картинка!")
        return

    preset_title = PRESETS.get(action, ("Анимация", False))[0]
    await callback.answer(f"Собираю: {preset_title}...")
    status_msg = await callback.message.answer(f"⏳ Делаю «{preset_title}»...")

    tgs_data = await build_tgs_file(raw_bytes, preset_key=action)
    await status_msg.delete()

    if not tgs_data:
        await callback.message.answer("❌ Картинка слишком сложная для лимита 64 КБ.")
        return

    await callback.message.answer_document(
        types.BufferedInputFile(tgs_data, filename=f"emoji_{action}_512.tgs"),
        caption=f"✅ {preset_title} (512×512, прозрачный фон)",
    )


@dp.message(F.text)
async def handle_custom_text(message: types.Message):
    if message.text.startswith("/"):
        return

    user_id = message.from_user.id
    raw_bytes = user_images.get(user_id)

    if not raw_bytes:
        await message.answer("Сначала отправь картинку, а потом напиши для неё анимацию!")
        return

    prompt = message.text.strip()
    status_msg = await message.answer(f"⏳ Генерирую анимацию: «{prompt}»...")
    tgs_data = await build_tgs_file(raw_bytes, custom_prompt=prompt)
    await status_msg.delete()

    if not tgs_data:
        await message.answer("❌ Не удалось собрать файл до 64 КБ. Попробуй другую картинку.")
        return

    await message.answer_document(
        types.BufferedInputFile(tgs_data, filename="emoji_custom_512.tgs"),
        caption=f"✅ Готово! Эффект: {prompt} (512×512)",
    )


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
