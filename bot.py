import asyncio
import gzip
import io
import json
import logging
import os
import traceback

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


def get_fallback_ks(prompt: str) -> dict:
    p = prompt.lower()
    if any(w in p for w in ["монет", "3d", "оси", "переворот", "coin", "flip"]):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100], "i": {"x": [0.42, 0.42], "y": [0, 0]}, "o": {"x": [0.58, 0.58], "y": [1, 1]}},
                    {"t": 30, "s": [5, 100], "i": {"x": [0.42, 0.42], "y": [0, 0]}, "o": {"x": [0.58, 0.58], "y": [1, 1]}},
                    {"t": 60, "s": [-100, 100], "i": {"x": [0.42, 0.42], "y": [0, 0]}, "o": {"x": [0.58, 0.58], "y": [1, 1]}},
                    {"t": 90, "s": [-5, 100], "i": {"x": [0.42, 0.42], "y": [0, 0]}, "o": {"x": [0.58, 0.58], "y": [1, 1]}},
                    {"t": 120, "s": [100, 100]},
                ],
            },
        }
    if any(w in p for w in ["крут", "вращ", "оборот", "волч", "spin", "rotate"]):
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
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100]},
        }
    if any(w in p for w in ["дрож", "вибр", "тряс", "зл", "shake"]):
        return {
            "o": {"a": 0, "k": 100},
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
                    {"t": 105, "s": [-7]},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0]},
                    {"t": 20, "s": [244, 252, 0]},
                    {"t": 40, "s": [268, 260, 0]},
                    {"t": 60, "s": [246, 260, 0]},
                    {"t": 80, "s": [266, 250, 0]},
                    {"t": 100, "s": [248, 256, 0]},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100]},
        }
    if any(w in p for w in ["прыг", "желе", "подпрыг", "jump", "bounce"]):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 276, 0]},
                    {"t": 30, "s": [256, 210, 0]},
                    {"t": 60, "s": [256, 276, 0]},
                    {"t": 90, "s": [256, 225, 0]},
                    {"t": 120, "s": [256, 276, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [108, 90]},
                    {"t": 30, "s": [94, 106]},
                    {"t": 60, "s": [108, 90]},
                    {"t": 90, "s": [96, 104]},
                    {"t": 120, "s": [108, 90]},
                ],
            },
        }
    # Default pulse + gentle sway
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
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {
            "a": 1,
            "k": [
                {"t": 0, "s": [92, 92]},
                {"t": 60, "s": [106, 106]},
                {"t": 120, "s": [92, 92]},
            ],
        },
    }


async def generate_lottie_ks(user_prompt: str) -> dict:
    if not groq_client:
        return get_fallback_ks(user_prompt)

    instructions = [
        "You are a Lottie JSON animation expert for Telegram TGS (60 FPS, 120 frames, t=0 to t=120, 512x512 canvas).",
        "Return ONLY valid JSON for the layer 'ks' transform object based on the user's animation request.",
        "Rules:",
        "1. Loop seamlessly: keyframe t=0 and t=120 MUST have identical values.",
        "2. Anchor 'a' must be {'a': 0, 'k': [256, 256, 0]}.",
        "3. Base position 'p' center is [256, 256, 0]. Keep within [210..300] so it does not clip.",
        "4. Base scale 's' is [100, 100]. For coin flip / 3D spin effect, animate scale X between 100, 5, -100, -5, 100.",
        "5. Keys required: 'o' (opacity 0-100), 'r' (rotation deg), 'p' (position [x,y,0]), 'a' (anchor), 's' (scale [sx,sy]).",
        "6. Output strictly raw JSON without markdown."
    ]
    system_prompt = " ".join(instructions)

    try:
        completion = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Animation request: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=12.0,
        )
        content = completion.choices[0].message.content
        if not content:
            return get_fallback_ks(user_prompt)
        data = json.loads(content)
        if not all(k in data for k in ("o", "r", "p", "a", "s")):
            return get_fallback_ks(user_prompt)
        data["a"] = {"a": 0, "k": [256, 256, 0]}
        return data
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return get_fallback_ks(user_prompt)


def remove_solid_bg(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    px = img.load()
    if px is None:
        return img

    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    transparent_corners = sum(1 for c in corners if c[3] < 30)
    if transparent_corners >= 2:
        return img

    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    visited = bytearray(w * h)
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    tol = 45

    while stack:
        x, y = stack.pop()
        if x < 0 or x >= w or y < 0 or y >= h:
            continue
        idx = y * w + x
        if visited[idx]:
            continue
        visited[idx] = 1

        r, g, b, a = px[x, y]
        if a < 30 or (abs(r - bg_r) <= tol and abs(g - bg_g) <= tol and abs(b - bg_b) <= tol):
            px[x, y] = (0, 0, 0, 0)
            stack.append((x + 1, y))
            stack.append((x - 1, y))
            stack.append((x, y + 1))
            stack.append((x, y - 1))

    return img


def vectorize_image_to_shapes(image_bytes: bytes, grid_size: int = 44, max_colors: int = 8) -> list:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_solid_bg(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    small = canvas.resize((grid_size, grid_size), Image.Resampling.NEAREST)
    alpha = small.split()[3]
    rgb_quant = small.convert("RGB").quantize(colors=max_colors, method=Image.Quantize.FASTOCTREE).convert("RGB")

    px_rgb = rgb_quant.load()
    px_alpha = alpha.load()
    if px_rgb is None or px_alpha is None:
        return []

    cell = 512.0 / grid_size
    color_groups: dict[tuple[int, int, int], list] = {}

    for y in range(grid_size):
        x = 0
        while x < grid_size:
            if px_alpha[x, y] < 128:
                x += 1
                continue
            color = px_rgb[x, y]
            run_len = 1
            while (x + run_len < grid_size) and (px_alpha[x + run_len, y] >= 128) and (px_rgb[x + run_len, y] == color):
                run_len += 1

            rw = round(run_len * cell + 0.6, 2)
            rh = round(cell + 0.6, 2)
            cx = round(x * cell + rw / 2.0, 2)
            cy = round(y * cell + rh / 2.0, 2)

            color_groups.setdefault(color, []).append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [rw, rh]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0},
                "nm": "R",
            })
            x += run_len

    shapes = []
    for idx, (color, rects) in enumerate(color_groups.items()):
        r_norm = round(color[0] / 255.0, 3)
        g_norm = round(color[1] / 255.0, 3)
        b_norm = round(color[2] / 255.0, 3)
        items = list(rects)
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [r_norm, g_norm, b_norm, 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "bm": 0,
            "nm": "F",
        })
        items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
        })
        shapes.append({
            "ty": "gr",
            "it": items,
            "nm": f"G{idx}",
            "bm": 0,
        })

    return shapes


def build_tgs_from_shapes(shapes: list, ks_data: dict) -> bytes:
    lottie_json = {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 120,
        "w": 512,
        "h": 512,
        "nm": "Emoji512",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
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
            }
        ],
    }
    raw = json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=9)


async def create_emoji_tgs(image_bytes: bytes, prompt: str) -> bytes | None:
    ks_data = await generate_lottie_ks(prompt)
    for grid, colors in [(52, 10), (42, 8), (34, 6), (26, 5)]:
        shapes = await asyncio.to_thread(vectorize_image_to_shapes, image_bytes, grid, colors)
        if not shapes:
            return None
        tgs_bytes = build_tgs_from_shapes(shapes, ks_data)
        if len(tgs_bytes) < 63000:
            return tgs_bytes
    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Отправь мне картинку (логотип, иконку или рисунок на однотонном/прозрачном фоне) "
        "и в подписи напиши, как её анимировать.

"
        "Примеры подписей:
"
        "• Крутится как монетка
"
        "• Прыгает как желе
"
        "• Быстро дрожит от злости
"
        "• Крутится волчком
"
        "• Плавно пульсирует"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и покачивание"
    status_msg = await message.answer(f"Перевожу картинку в вектор и создаю анимацию: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Пожалуйста, отправь именно картинку (фото или PNG/JPG файл).")
            return

        file = await bot.get_file(file_id)
        if not file.file_path:
            await status_msg.edit_text("Не удалось получить путь к файлу от Telegram.")
            return

        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        tgs_data = await create_emoji_tgs(img_io.getvalue(), prompt)
        if not tgs_data:
            await status_msg.edit_text("Не удалось уместить вектор в лимит Telegram (64 КБ) или картинка оказалась пустой.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt}
Формат: векторный .tgs (512×512, прозрачный фон).",
        )
        await status_msg.delete()
    except Exception as e:
        logging.error(traceback.format_exc())
        await status_msg.edit_text(f"Произошла ошибка: {type(e).__name__}: {e}")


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
