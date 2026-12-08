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
from PIL import Image, ImageDraw

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


async def generate_lottie_keyframes(user_prompt: str, render_size: int) -> dict:
    scale_base = round((512 / render_size) * 100, 2)
    half_size = render_size / 2

    prompt_parts = [
        "Ты — эксперт по формату анимации Lottie JSON (Telegram TGS, 60 FPS, длительность 120 кадров, от t=0 до t=120).",
        "Сгенерируй ТОЛЬКО валидный JSON-объект для свойства 'ks' (Transform) слоя в Lottie по пожеланию пользователя.",
        "Правила:",
        "1) Анимация зациклена (кадр t=0 и t=120 совпадают по значениям).",
        f"2) Центр холста: позиция p = [256, 256, 0], якорная точка a = [{half_size}, {half_size}, 0].",
        f"3) Базовый масштаб (100% размера): [{scale_base}, {scale_base}]. Не превышай его больше чем в 1.15 раза.",
        "4) Ответ СТРОГО чистый JSON без markdown-оберток с ключами: 'o' (прозрачность 0-100), 'r' (поворот в градусах), 'p' (позиция [x, y, 0]), 'a' (якорь), 's' (масштаб [sx, sy]).",
        f"Пример: {{"o": {{"a": 0, "k": 100}}, "r": {{"a": 1, "k": [{{"t": 0, "s": [0]}}, {{"t": 60, "s": [15]}}, {{"t": 120, "s": [0]}}]}}, "p": {{"a": 0, "k": [256, 256, 0]}}, "a": {{"a": 0, "k": [{half_size}, {half_size}, 0]}}, "s": {{"a": 0, "k": [{scale_base}, {scale_base}]}}}}."
    ]
    system_prompt = " ".join(prompt_parts)

    chat_completion = await groq_client.chat.completions.create(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Сделай анимацию: {user_prompt}"},
        ],
        model="llama-3.3-70b-versatile",
        temperature=0.4,
        response_format={"type": "json_object"},
    )

    return json.loads(chat_completion.choices[0].message.content)


def remove_bg_light(img: Image.Image) -> Image.Image:
    """Лёгкое удаление однотонного фона по краям, если у картинки нет прозрачности."""
    img = img.convert("RGBA")
    alpha = img.getchannel("A")
    # Если картинка уже с прозрачным фоном (есть пиксели с альфой < 250)
    if alpha.getextrema()[0] < 250:
        return img

    # Берем цвет верхнего левого пикселя и заливаем прозрачностью похожие цвета от всех 4 углов
    w, h = img.size
    rgb_img = img.convert("RGB")
    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    
    # Создаем маску для заливки
    temp = img.copy()
    for cx, cy in corners:
        try:
            ImageDraw.floodfill(temp, (cx, cy), (0, 0, 0, 0), thresh=35)
        except Exception:
            pass
    return temp


def prepare_canvas(image_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes))
    img = remove_bg_light(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


async def build_tgs(canvas: Image.Image, prompt: str) -> bytes | None:
    for render_size in [256, 200, 160, 128, 100]:
        resized = canvas.resize((render_size, render_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="WEBP", quality=75, method=6)
        b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")

        try:
            ks_data = await generate_lottie_keyframes(prompt, render_size)
        except Exception as e:
            logging.error(f"Groq error: {e}")
            return None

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

        tgs_bytes = gzip.compress(
            json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        )
        if len(tgs_bytes) < 63000:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Отправь мне картинку (лучше файлом PNG без фона или на однотонном фоне) и в подписи напиши, как её анимировать.\n"
        "Например: быстро дрожит и пульсирует"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и легкое покачивание"
    status_msg = await message.answer(f"Создаю анимацию: «{prompt}»...")

    if message.photo:
        file_id = message.photo[-1].file_id
    elif (
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("image/")
    ):
        file_id = message.document.file_id
    else:
        await status_msg.edit_text("Отправь изображение (фото или файл).")
        return

    file = await bot.get_file(file_id)
    img_io = io.BytesIO()
    await bot.download_file(file.file_path, img_io)

    canvas = await asyncio.to_thread(prepare_canvas, img_io.getvalue())
    tgs_data = await build_tgs(canvas, prompt)

    if not tgs_data:
        await status_msg.edit_text(
            "Не удалось собрать файл (ошибка ИИ или превышен лимит 64 КБ). Попробуй ещё раз."
        )
        return

    result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
    await message.answer_document(
        result_file, caption=f"Готово! Анимация: {prompt} (512x512)"
    )
    await status_msg.delete()


async def health_check(request):
    return web.Response(text="Bot is running!")


async def main():
    # Сразу открываем порт, чтобы Render видел живой сервер
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Web server started on port {PORT}")

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
