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
    p = prompt.lower()
    anchor = {"a": 0, "k": [half_size, half_size, 0]}
    center = {"a": 0, "k": [256, 256, 0]}
    base_scale = {"a": 0, "k": [scale_base, scale_base]}
    base_rot = {"a": 0, "k": [0]}
    base_op = {"a": 0, "k": 100}

    if "монет" in p or "переворот" in p or "вокруг себя" in p:
        return {
            "o": base_op,
            "r": base_rot,
            "p": center,
            "a": anchor,
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [scale_base, scale_base]},
                    {"t": 30, "s": [0, scale_base]},
                    {"t": 60, "s": [scale_base, scale_base]},
                    {"t": 90, "s": [0, scale_base]},
                    {"t": 120, "s": [scale_base, scale_base]},
                ],
            },
        }
    if "дрож" in p or "тряс" in p or "вибр" in p or "зл" in p:
        return {
            "o": base_op,
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 15, "s": [-7]},
                    {"t": 30, "s": [7]},
                    {"t": 45, "s": [-7]},
                    {"t": 60, "s": [7]},
                    {"t": 75, "s": [-7]},
                    {"t": 90, "s": [7]},
                    {"t": 105, "s": [-5]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 20, "s": [244, 256, 0]},
                    {"t": 40, "s": [268, 256, 0]},
                    {"t": 60, "s": [244, 256, 0]},
                    {"t": 80, "s": [268, 256, 0]},
                    {"t": 100, "s": [248, 256, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": anchor,
            "s": base_scale,
        }
    if "прыг" in p or "желе" in p or "подпрыг" in p:
        return {
            "o": base_op,
            "r": base_rot,
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 280, 0]},
                    {"t": 20, "s": [256, 285, 0]},
                    {"t": 60, "s": [256, 210, 0]},
                    {"t": 100, "s": [256, 285, 0]},
                    {"t": 120, "s": [256, 280, 0]},
                ],
            },
            "a": anchor,
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [scale_base, scale_base]},
                    {"t": 20, "s": [round(scale_base * 1.12, 2), round(scale_base * 0.85, 2)]},
                    {"t": 60, "s": [round(scale_base * 0.92, 2), round(scale_base * 1.08, 2)]},
                    {"t": 100, "s": [round(scale_base * 1.12, 2), round(scale_base * 0.85, 2)]},
                    {"t": 120, "s": [scale_base, scale_base]},
                ],
            },
        }
    if "крут" in p or "оборот" in p or "волч" in p or "вращ" in p:
        return {
            "o": base_op,
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0]},
                    {"t": 120, "s": [360]},
                ],
            },
            "p": center,
            "a": anchor,
            "s": base_scale,
        }
    if "пар" in p or "левит" in p or "плав" in p or "кач" in p:
        return {
            "o": base_op,
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [-5]},
                    {"t": 60, "s": [5]},
                    {"t": 120, "s": [-5]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 270, 0]},
                    {"t": 60, "s": [256, 238, 0]},
                    {"t": 120, "s": [256, 270, 0]},
                ],
            },
            "a": anchor,
            "s": base_scale,
        }
    return {
        "o": base_op,
        "r": {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-6]},
                {"t": 90, "s": [6]},
                {"t": 120, "s": [0]},
            ],
        },
        "p": center,
        "a": anchor,
        "s": {
            "a": 1,
            "k": [
                {"t": 0, "s": [round(scale_base * 0.92, 2), round(scale_base * 0.92, 2)]},
                {"t": 60, "s": [round(scale_base * 1.06, 2), round(scale_base * 1.06, 2)]},
                {"t": 120, "s": [round(scale_base * 0.92, 2), round(scale_base * 0.92, 2)]},
            ],
        },
    }


async def generate_lottie_keyframes(user_prompt: str, render_size: int) -> dict:
    scale_base = round((512 / render_size) * 100, 2)
    half_size = render_size / 2
    max_scale = round(scale_base * 1.12, 2)

    rules = [
        "Ты эксперт по 2D-анимации Lottie JSON для Telegram TGS (60 FPS, кадры от t=0 до t=120).",
        "Сгенерируй ТОЛЬКО валидный JSON для объекта ks (Transform) слоя.",
        "Правила: 1) Цикл: кадр t=0 и t=120 должны плавно стыковаться.",
        f"2) Центр: p = [256, 256, 0], якорь a = [{half_size}, {half_size}, 0].",
        f"3) Базовый масштаб s = [{scale_base}, {scale_base}]. Максимум [{max_scale}, {max_scale}].",
        "4) Для вращения как монетка используй сжатие по X: масштаб s меняется от [scale_base, scale_base] до [0, scale_base] и обратно.",
        "5) Для прыжков с эффектом желе меняй позицию p по Y и слегка сплющивай масштаб s при приземлении.",
        "6) Строго 2D! Никаких Z-координат в масштабе и вращении. Значения r внутри ключевых кадров пиши списком из 1 числа, например [15].",
        "7) Верни строго чистый JSON с ключами o, r, p, a, s."
    ]
    system_prompt = " ".join(rules)

    try:
        chat_completion = await groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Создай 2D-анимацию: {user_prompt}"},
            ],
            model="llama-3.3-70b-versatile",
            temperature=0.35,
            response_format={"type": "json_object"},
        )
        raw_content = chat_completion.choices[0].message.content
        ks = json.loads(raw_content)
        for key in ("o", "r", "p", "a", "s"):
            if key not in ks:
                raise ValueError(f"Missing key {key}")
        ks["a"] = {"a": 0, "k": [half_size, half_size, 0]}
        return ks
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return get_fallback_ks(user_prompt, scale_base, half_size)


def remove_solid_bg_and_prepare(image_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    pixels = img.load()
    width, height = img.size

    corners = [
        pixels[0, 0],
        pixels[width - 1, 0],
        pixels[0, height - 1],
        pixels[width - 1, height - 1],
    ]
    transparent_corners = sum(1 for c in corners if c[3] < 20)

    if transparent_corners < 2:
        bg_r, bg_g, bg_b, _ = corners[0]
        tolerance = 38
        visited = set()
        stack = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]

        while stack:
            x, y = stack.pop()
            if (x, y) in visited:
                continue
            visited.add((x, y))
            r, g, b, a = pixels[x, y]
            if abs(r - bg_r) <= tolerance and abs(g - bg_g) <= tolerance and abs(b - bg_b) <= tolerance:
                pixels[x, y] = (r, g, b, 0)
                if x > 0:
                    stack.append((x - 1, y))
                if x < width - 1:
                    stack.append((x + 1, y))
                if y > 0:
                    stack.append((x, y - 1))
                if y < height - 1:
                    stack.append((x, y + 1))

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((430, 430), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


async def build_tgs(canvas: Image.Image, prompt: str) -> bytes | None:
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
            "nm": "CustomEmojiAI",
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
        if len(tgs_bytes) < 63000:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    greeting = "Привет! Отправь мне картинку (на однотонном или прозрачном фоне) и в подписи напиши любую 2D-анимацию. Примеры: крутится как монетка, прыгает как желе, быстро дрожит, плавно парит."
    await message.answer(greeting)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и покачивание"
    status_msg = await message.answer(f"Создаю 2D-анимацию: {prompt}...")

    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        await status_msg.edit_text("Отправь изображение (фото или файл).")
        return

    file = await bot.get_file(file_id)
    img_io = io.BytesIO()
    await bot.download_file(file.file_path, img_io)

    canvas = await asyncio.to_thread(remove_solid_bg_and_prepare, img_io.getvalue())
    tgs_data = await build_tgs(canvas, prompt)

    if not tgs_data:
        await status_msg.edit_text("Не удалось сжать картинку в лимит 64 КБ. Попробуй картинку попроще.")
        return

    result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
    await message.answer_document(result_file, caption=f"Готово! Анимация: {prompt} (512x512)")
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
