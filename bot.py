import asyncio
import base64
import gzip
import io
import json
import logging
import os

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiohttp import web
from groq import AsyncGroq
from PIL import Image

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def get_fallback_ks(prompt: str, scale_base: float, half_size: float) -> dict:
    """Резервная 2D-анимация на случай сбоя нейросети."""
    p_low = prompt.lower()
    if "монет" in p_low or "переворот" in p_low or "3d" in p_low or "3д" in p_low:
        # Псевдо-3D вращение монеткой через сжатие по оси X
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [half_size, half_size, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [scale_base, scale_base]},
                    {"t": 30, "s": [0, scale_base]},
                    {"t": 60, "s": [-scale_base, scale_base]},
                    {"t": 90, "s": [0, scale_base]},
                    {"t": 120, "s": [scale_base, scale_base]},
                ],
            },
        }
    elif "крут" in p_low or "оборот" in p_low or "вращ" in p_low:
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 120, "s": [360]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [half_size, half_size, 0]},
            "s": {"a": 0, "k": [scale_base, scale_base]},
        }
    elif "дрож" in p_low or "тряс" in p_low or "зл" in p_low:
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 15, "s": [-10]},
                    {"t": 30, "s": [10]},
                    {"t": 45, "s": [-10]},
                    {"t": 60, "s": [10]},
                    {"t": 75, "s": [-10]},
                    {"t": 90, "s": [10]},
                    {"t": 105, "s": [-5]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [half_size, half_size, 0]},
            "s": {"a": 0, "k": [scale_base, scale_base]},
        }
    else:
        # Плавная пульсация + покачивание по умолчанию
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 30, "s": [-8]},
                    {"t": 90, "s": [8]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [half_size, half_size, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [scale_base * 0.92, scale_base * 0.92]},
                    {"t": 60, "s": [scale_base * 1.06, scale_base * 1.06]},
                    {"t": 120, "s": [scale_base * 0.92, scale_base * 0.92]},
                ],
            },
        }


async def generate_lottie_keyframes(user_prompt: str, render_size: int) -> dict:
    """Генерирует разнообразные 2D и псевдо-3D эффекты в формате Lottie JSON."""
    scale_base = round((512 / render_size) * 100, 2)
    half_size = render_size / 2

    prompt_rules = [
        "Ты — мастер 2D-анимации в Lottie JSON для Telegram TGS (60 FPS, 120 кадров: t=0..120).",
        "Сгенерируй ТОЛЬКО чистый JSON-объект для свойства 'ks' (Transform) 2D-слоя.",
        "Используй ТОЛЬКО 2D-свойства: 'o' (прозрачность 0..100), 'r' (2D-поворот в градусах), 'p' (позиция [x, y, 0]), 'a' (якорь), 's' (масштаб [sx, sy]).",
        "ЗАПРЕЩЕНО использовать 3D-поля (rx, ry, rz, or, 3D-позиции).",
        f"Базовые константы: центр p = [256, 256, 0], якорь a = [{half_size}, {half_size}, 0], базовый масштаб s = [{scale_base}, {scale_base}].",
        "Приемы для разных запросов:",
        f"1. Вращение как монетка / переворот: меняй scale X от {scale_base} до 0 (на t=30), до -{scale_base} (на t=60), до 0 (на t=90) и обратно в {scale_base} (на t=120).",
        "2. Прыжки / желе / сквош: при приземлении слегка сплющивай по Y и растягивай по X, в прыжке поднимай Y до 190 и возвращай в 256.",
        "3. Дрожь / вибрация: быстрые ключевые кадры каждые 10-15 кадров со смещением p по X на +-12 пикселей и поворотом r на +-8 градусов.",
        "4. Левитация / парение: плавное изменение Y от 256 до 225 и обратно с легким наклоном r от -6 до +6.",
        "5. Мигание / пульс / сердечко: резкие двойные скачки масштаба s до 1.12x или изменение прозрачности o от 100 до 30 и обратно.",
        "6. Спираль / волчок: полный оборот r от 0 до 360 (или 720) за 120 кадров.",
        "Обязательно зацикли анимацию: значения на t=0 и t=120 должны совпадать!",
        "Формат каждого ключа: {'a': 1, 'k': [{'t': 0, 's': [...]}, {'t': 120, 's': [...]}]} или статичный {'a': 0, 'k': ...}.",
    ]
    system_prompt = " ".join(prompt_rules)

    try:
        chat_completion = await groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Сделай 2D-анимацию: {user_prompt}"},
            ],
            model="llama-3.3-70b-versatile",
            temperature=0.5,
            response_format={"type": "json_object"},
        )
        raw_content = chat_completion.choices[0].message.content
        ks_data = json.loads(raw_content)

        # Проверяем наличие обязательных полей 2D Transform
        required_keys = {"o", "r", "p", "a", "s"}
        if not required_keys.issubset(ks_data.keys()):
            raise ValueError("Неполный JSON от нейросети")

        # Принудительно фиксируем правильный якорь, чтобы картинка не улетала за экран
        ks_data["a"] = {"a": 0, "k": [half_size, half_size, 0]}
        return ks_data

    except Exception as e:
        logging.warning(f"Fallback animation used due to error: {e}")
        return get_fallback_ks(user_prompt, scale_base, half_size)


def remove_solid_bg_and_prepare(image_bytes: bytes) -> Image.Image:
    """Удаляет однотонный фон по краям (если нет прозрачности) и вписывает в 512x512."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    pixels = img.load()
    w, h = img.size

    # Проверяем, есть ли уже прозрачные пиксели по углам
    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    has_transparency = any(c[3] < 200 for c in corners)

    if not has_transparency:
        # Берем цвет левого верхнего угла как цвет фона и делаем похожие пиксели прозрачными
        bg_r, bg_g, bg_b, _ = pixels[0, 0]
        tolerance = 35
        for y in range(h):
            for x in range(w):
                r, g, b, a = pixels[x, y]
                if (
                    abs(r - bg_r) <= tolerance
                    and abs(g - bg_g) <= tolerance
                    and abs(b - bg_b) <= tolerance
                ):
                    pixels[x, y] = (r, g, b, 0)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((430, 430), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


async def build_tgs(canvas: Image.Image, prompt: str) -> bytes | None:
    """Подбирает сжатие под лимит 64 КБ и собирает финальный .tgs."""
    sizes = [256, 200, 160, 128, 100, 80]
    for render_size in sizes:
        resized = canvas.resize((render_size, render_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="WEBP", quality=75, method=6)
        b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")

        ks_data = await generate_lottie_keyframes(prompt, render_size)

        lottie_json = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "CustomEmoji2D",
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

        tgs_bytes = gzip.compress(
            json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        )
        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Отправь мне картинку (на однотонном или прозрачном фоне) и в подписи напиши любую 2D-анимацию.

"
        "Идеи для подписи:
"
        "• Крутится как монетка
"
        "• Прыгает как желе
"
        "• Быстро дрожит от злости
"
        "• Плавно парит вверх-вниз
"
        "• Бьется как сердечко
"
        "• Крутится волчком"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и легкое покачивание"
    status_msg = await message.answer(f"Делаю 2D-анимацию: «{prompt}»...")

    if message.photo:
        file_id = message.photo[-1].file_id
    elif (
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("image/")
    ):
        file_id = message.document.file_id
    else:
        await status_msg.edit_text("Пожалуйста, отправь картинку (фото или файлом).")
        return

    file = await bot.get_file(file_id)
    img_io = io.BytesIO()
    await bot.download_file(file.file_path, img_io)

    canvas = await asyncio.to_thread(remove_solid_bg_and_prepare, img_io.getvalue())
    tgs_data = await build_tgs(canvas, prompt)

    if not tgs_data:
        await status_msg.edit_text(
            "Картинка оказалась слишком сложной для лимита Telegram (64 КБ). Попробуй картинку с меньшим числом деталей."
        )
        return

    result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
    await message.answer_document(
        result_file,
        caption=f"Готово! 2D-анимация: «{prompt}» (512x512, прозрачный фон)",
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
