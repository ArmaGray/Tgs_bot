import asyncio
import base64
import gzip
import io
import json
import logging
import os
from collections import deque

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
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None


def remove_bg_floodfill(img: Image.Image, tolerance: int = 35) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    transparent_corners = sum(1 for c in corners if c[3] < 20)
    if transparent_corners >= 3:
        return img

    bg_color = corners[0]
    visited = set()
    queue = deque([(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)])

    def is_similar(c1, c2):
        return (
            abs(c1[0] - c2[0]) <= tolerance
            and abs(c1[1] - c2[1]) <= tolerance
            and abs(c1[2] - c2[2]) <= tolerance
        )

    while queue:
        x, y = queue.popleft()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        curr = pixels[x, y]
        if is_similar(curr, bg_color):
            pixels[x, y] = (0, 0, 0, 0)
            for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in visited:
                    queue.append((nx, ny))

    return img


def prepare_canvas_512(image_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_bg_floodfill(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


def get_fallback_ks(prompt: str, render_size: int) -> dict:
    s = round((512 / render_size) * 100, 2)
    h = render_size / 2
    p_low = prompt.lower()

    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [h, h, 0]},
        "s": {"a": 0, "k": [s, s]},
    }

    if any(w in p_low for w in ["монет", "coin", "3d", "вокруг", "горизонт"]):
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
    elif any(w in p_low for w in ["крут", "оборот", "волчок", "spin", "вращ"]):
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 120, "s": [360]},
            ],
        }
    elif any(w in p_low for w in ["прыг", "скач", "jump", "желе"]):
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 30, "s": [256, 210, 0]},
                {"t": 60, "s": [256, 256, 0]},
                {"t": 90, "s": [256, 225, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s * 1.05, s * 0.92]},
                {"t": 30, "s": [s * 0.95, s * 1.05]},
                {"t": 60, "s": [s * 1.08, s * 0.9]},
                {"t": 90, "s": [s * 0.96, s * 1.04]},
                {"t": 120, "s": [s * 1.05, s * 0.92]},
            ],
        }
    elif any(w in p_low for w in ["дрож", "тряс", "вибр", "зл", "shake"]):
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 15, "s": [244, 252, 0]},
                {"t": 30, "s": [268, 260, 0]},
                {"t": 45, "s": [246, 258, 0]},
                {"t": 60, "s": [266, 250, 0]},
                {"t": 75, "s": [248, 254, 0]},
                {"t": 90, "s": [264, 258, 0]},
                {"t": 105, "s": [250, 252, 0]},
                {"t": 120, "s": [256, 256, 0]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 20, "s": [-7]},
                {"t": 40, "s": [7]},
                {"t": 60, "s": [-7]},
                {"t": 80, "s": [7]},
                {"t": 100, "s": [-5]},
                {"t": 120, "s": [0]},
            ],
        }
    else:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [s * 0.92, s * 0.92]},
                {"t": 60, "s": [s * 1.06, s * 1.06]},
                {"t": 120, "s": [s * 0.92, s * 0.92]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-6]},
                {"t": 90, "s": [6]},
                {"t": 120, "s": [0]},
            ],
        }

    return base


async def generate_lottie_ks(user_prompt: str, render_size: int) -> dict:
    if not groq_client:
        return get_fallback_ks(user_prompt, render_size)

    scale_base = round((512 / render_size) * 100, 2)
    half_size = render_size / 2

    instructions = [
        "Ты эксперт по 2D-анимации Lottie JSON (Telegram TGS, 60 FPS, 120 кадров от t=0 до t=120).",
        "Сгенерируй ТОЛЬКО валидный JSON-объект для свойства ks слоя Lottie по запросу пользователя.",
        "Правила:",
        "1. Анимация зациклена (значения в t=0 и t=120 совпадают).",
        f"2. Центр: p=[256, 256, 0], якорь a=[{half_size}, {half_size}, 0].",
        f"3. Базовый масштаб: [{scale_base}, {scale_base}]. Максимум не более {round(scale_base * 1.12, 2)}.",
        "4. Для эффекта монетки используй изменение масштаба по X от положительного к отрицательному и обратно.",
        "5. Верни ТОЛЬКО чистый JSON с ключами o, r, p, a, s. Без markdown и лишнего текста.",
    ]
    system_prompt = " ".join(instructions)

    try:
        completion = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Анимация: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.4,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(completion.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            return data
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")

    return get_fallback_ks(user_prompt, render_size)


async def build_tgs(canvas: Image.Image, prompt: str) -> bytes | None:
    sizes = [256, 200, 160, 128, 96]
    ks_template = await generate_lottie_ks(prompt, 256)

    for render_size in sizes:
        resized = canvas.resize((render_size, render_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="WEBP", quality=75, method=6)
        b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")

        ratio = 256 / render_size
        ks_data = json.loads(json.dumps(ks_template))
        ks_data["a"] = {"a": 0, "k": [render_size / 2, render_size / 2, 0]}

        scale_prop = ks_data.get("s", {})
        if scale_prop.get("a") == 0 and isinstance(scale_prop.get("k"), list):
            ks_data["s"]["k"] = [round(v * ratio, 2) for v in scale_prop["k"]]
        elif scale_prop.get("a") == 1 and isinstance(scale_prop.get("k"), list):
            for kf in scale_prop["k"]:
                if isinstance(kf.get("s"), list):
                    kf["s"] = [round(v * ratio, 2) for v in kf["s"]]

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
                    "nm": "Layer0",
                    "refId": "img_0",
                    "sr": 1,
                    "ks": ks_data,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                }
            ],
        }

        raw_json = json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        tgs_bytes = gzip.compress(raw_json)
        if len(tgs_bytes) < 63000:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    welcome_text = (
        "Привет! Отправь мне картинку, а в подписи напиши, как её анимировать.\n\n"
        "Примеры:\n"
        "- Крутится как монетка\n"
        "- Прыгает как желе\n"
        "- Быстро дрожит от злости\n"
        "- Плавная пульсация"
    )
    await message.answer(welcome_text)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация"
    status_msg = await message.answer(f"Делаю анимацию: {prompt}...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif (
            message.document
            and message.document.mime_type
            and message.document.mime_type.startswith("image/")
        ):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Пожалуйста, отправь именно картинку.")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        canvas = await asyncio.to_thread(prepare_canvas_512, img_io.getvalue())
        tgs_data = await build_tgs(canvas, prompt)

        if not tgs_data:
            await status_msg.edit_text("Не удалось сжать картинку до 64 КБ. Попробуй изображение попроще.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt} (512x512, прозрачный фон).",
        )
        await status_msg.delete()

    except Exception as e:
        logging.exception("Processing error")
        await status_msg.edit_text(f"Ошибка при обработке: {type(e).__name__}: {e}")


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
