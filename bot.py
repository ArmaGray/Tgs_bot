import asyncio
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
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def remove_solid_bg(img: Image.Image, tolerance: int = 35) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    if all(c[3] < 20 for c in corners):
        return img

    bg_color = max(set(corners), key=corners.count)
    if bg_color[3] < 20:
        return img

    def is_similar(c1, c2):
        if c1[3] < 20:
            return True
        return (
            abs(c1[0] - c2[0]) <= tolerance
            and abs(c1[1] - c2[1]) <= tolerance
            and abs(c1[2] - c2[2]) <= tolerance
        )

    visited = [[False] * h for _ in range(w)]
    queue = deque()

    for x in range(w):
        for y in (0, h - 1):
            if is_similar(pixels[x, y], bg_color):
                queue.append((x, y))
                visited[x][y] = True

    for y in range(h):
        for x in (0, w - 1):
            if not visited[x][y] and is_similar(pixels[x, y], bg_color):
                queue.append((x, y))
                visited[x][y] = True

    while queue:
        cx, cy = queue.popleft()
        pixels[cx, cy] = (0, 0, 0, 0)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny]:
                if is_similar(pixels[nx, ny], bg_color):
                    visited[nx][ny] = True
                    queue.append((nx, ny))

    return img


def vectorize_image_to_shapes(image_bytes: bytes, grid_size: int = 44) -> list:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_solid_bg(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    small = canvas.resize((grid_size, grid_size), Image.Resampling.BILINEAR)
    px = small.load()
    cell = 512.0 / grid_size
    pad = cell * 1.08

    color_groups = {}
    for y in range(grid_size):
        x = 0
        while x < grid_size:
            r, g, b, a = px[x, y]
            if a < 90:
                x += 1
                continue

            qr = (r // 24) * 24 + 12
            qg = (g // 24) * 24 + 12
            qb = (b // 24) * 24 + 12
            color_key = (min(qr, 255), min(qg, 255), min(qb, 255))

            run_len = 1
            while x + run_len < grid_size:
                nr, ng, nb, na = px[x + run_len, y]
                if na < 90:
                    break
                nkey = (
                    min((nr // 24) * 24 + 12, 255),
                    min((ng // 24) * 24 + 12, 255),
                    min((nb // 24) * 24 + 12, 255),
                )
                if nkey != color_key:
                    break
                run_len += 1

            cx = (x + run_len / 2.0) * cell
            cy = (y + 0.5) * cell
            rw = run_len * cell + (pad - cell)
            rh = pad

            color_groups.setdefault(color_key, []).append((round(cx, 1), round(cy, 1), round(rw, 1), round(rh, 1)))
            x += run_len

    shapes = []
    idx = 0
    for (r, g, b), rects in color_groups.items():
        idx += 1
        items = []
        for cx, cy, rw, rh in rects:
            items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [rw, rh]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": round(cell * 0.25, 1)},
                "nm": "Rect",
                "hd": False,
            })
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "bm": 0,
            "nm": "Fill",
            "hd": False,
        })
        items.append({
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
            "it": items,
            "nm": f"Group_{idx}",
            "np": len(items),
            "cix": 2,
            "bm": 0,
            "ix": idx,
            "hd": False,
        })

    return shapes


def make_kf(keyframes: list) -> dict:
    formatted = []
    for i in range(len(keyframes)):
        curr = keyframes[i]
        if i < len(keyframes) - 1:
            nxt = keyframes[i + 1]
            dim = len(curr["s"])
            formatted.append({
                "i": {"x": [0.42] * dim, "y": [1.0] * dim},
                "o": {"x": [0.58] * dim, "y": [0.0] * dim},
                "t": curr["t"],
                "s": curr["s"],
                "e": nxt["s"],
            })
        else:
            formatted.append({
                "t": curr["t"],
                "s": curr["s"],
            })
    return {"a": 1, "k": formatted}


def fallback_ks(prompt: str) -> dict:
    p = prompt.lower()
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "3d" in p or "развор" in p:
        base["s"] = make_kf([
            {"t": 0, "s": [100, 100, 100]},
            {"t": 30, "s": [4, 100, 100]},
            {"t": 60, "s": [-100, 100, 100]},
            {"t": 90, "s": [4, 100, 100]},
            {"t": 120, "s": [100, 100, 100]},
        ])
    elif "прыг" in p or "желе" in p or "скач" in p:
        base["p"] = make_kf([
            {"t": 0, "s": [256, 276, 0]},
            {"t": 20, "s": [256, 276, 0]},
            {"t": 60, "s": [256, 196, 0]},
            {"t": 100, "s": [256, 276, 0]},
            {"t": 120, "s": [256, 276, 0]},
        ])
        base["s"] = make_kf([
            {"t": 0, "s": [100, 100, 100]},
            {"t": 20, "s": [112, 85, 100]},
            {"t": 60, "s": [92, 108, 100]},
            {"t": 100, "s": [112, 85, 100]},
            {"t": 120, "s": [100, 100, 100]},
        ])
    elif "дрож" in p or "вибр" in p or "зл" in p or "тряс" in p:
        base["p"] = make_kf([
            {"t": 0, "s": [256, 256, 0]},
            {"t": 15, "s": [244, 252, 0]},
            {"t": 30, "s": [268, 260, 0]},
            {"t": 45, "s": [246, 260, 0]},
            {"t": 60, "s": [266, 250, 0]},
            {"t": 75, "s": [246, 254, 0]},
            {"t": 90, "s": [266, 258, 0]},
            {"t": 105, "s": [248, 252, 0]},
            {"t": 120, "s": [256, 256, 0]},
        ])
        base["r"] = make_kf([
            {"t": 0, "s": [0]},
            {"t": 30, "s": [-7]},
            {"t": 60, "s": [7]},
            {"t": 90, "s": [-7]},
            {"t": 120, "s": [0]},
        ])
    elif "крут" in p or "вращ" in p or "оборот" in p or "волч" in p:
        base["r"] = make_kf([
            {"t": 0, "s": [0]},
            {"t": 120, "s": [360]},
        ])
    elif "пари" in p or "левит" in p or "плав" in p:
        base["p"] = make_kf([
            {"t": 0, "s": [256, 268, 0]},
            {"t": 60, "s": [256, 236, 0]},
            {"t": 120, "s": [256, 268, 0]},
        ])
        base["r"] = make_kf([
            {"t": 0, "s": [-4]},
            {"t": 60, "s": [4]},
            {"t": 120, "s": [-4]},
        ])
    else:
        base["s"] = make_kf([
            {"t": 0, "s": [92, 92, 100]},
            {"t": 60, "s": [108, 108, 100]},
            {"t": 120, "s": [92, 92, 100]},
        ])
        base["r"] = make_kf([
            {"t": 0, "s": [0]},
            {"t": 30, "s": [-8]},
            {"t": 90, "s": [8]},
            {"t": 120, "s": [0]},
        ])

    return base


async def generate_ks_with_groq(prompt: str) -> dict:
    if not GROQ_API_KEY:
        return fallback_ks(prompt)

    sys_msg = (
        "Ты аниматор Telegram TGS (512x512, 60 FPS, 120 кадров t=0..120). "
        "По запросу пользователя верни ТОЛЬКО JSON с ключами для зацикленной 2D-анимации: "
        "pos (массив из 3-5 точек [[t, x, y], ...], центр [256, 256], t от 0 до 120, первая и последняя совпадают), "
        "scale (массив [[t, sx, sy], ...], база [100, 100], для монетки sx идет 100 -> 4 -> -100 -> 4 -> 100), "
        "rot (массив [[t, deg], ...], база 0), "
        "op (массив [[t, alpha], ...], 0..100, база 100). "
        "Без markdown, только чистый JSON."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)

        ks = {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100, 100]},
        }

        if isinstance(data.get("pos"), list) and len(data["pos"]) >= 2:
            kfs = [{"t": int(item[0]), "s": [float(item[1]), float(item[2]), 0]} for item in data["pos"]]
            kfs[0]["t"] = 0
            kfs[-1]["t"] = 120
            kfs[-1]["s"] = list(kfs[0]["s"])
            ks["p"] = make_kf(kfs)

        if isinstance(data.get("scale"), list) and len(data["scale"]) >= 2:
            kfs = [{"t": int(item[0]), "s": [float(item[1]), float(item[2]), 100]} for item in data["scale"]]
            kfs[0]["t"] = 0
            kfs[-1]["t"] = 120
            kfs[-1]["s"] = list(kfs[0]["s"])
            ks["s"] = make_kf(kfs)

        if isinstance(data.get("rot"), list) and len(data["rot"]) >= 2:
            kfs = [{"t": int(item[0]), "s": [float(item[1])]} for item in data["rot"]]
            kfs[0]["t"] = 0
            kfs[-1]["t"] = 120
            ks["r"] = make_kf(kfs)

        if isinstance(data.get("op"), list) and len(data["op"]) >= 2:
            kfs = [{"t": int(item[0]), "s": [max(0.0, min(100.0, float(item[1])))]} for item in data["op"]]
            kfs[0]["t"] = 0
            kfs[-1]["t"] = 120
            kfs[-1]["s"] = list(kfs[0]["s"])
            ks["o"] = make_kf(kfs)

        return ks
    except Exception as e:
        logging.warning(f"Groq fallback used due to: {e}")
        return fallback_ks(prompt)


async def build_valid_tgs(image_bytes: bytes, prompt: str) -> bytes | None:
    ks_data = await generate_ks_with_groq(prompt)

    for grid in (46, 38, 32, 26, 20):
        shapes = await asyncio.to_thread(vectorize_image_to_shapes, image_bytes, grid)
        if not shapes:
            return None

        tgs_dict = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "EmojiTGS",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorShapeLayer",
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
            "markers": [],
        }

        raw_json = json.dumps(tgs_dict, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw_json, compresslevel=9)
        if len(compressed) < 62000:
            return compressed

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    parts = [
        "Привет! Отправь мне картинку (на однотонном или прозрачном фоне)",
        "и в подписи напиши, как её анимировать.",
        "",
        "Примеры подписей:",
        "- крутится как монетка",
        "- прыгает как желе",
        "- быстро дрожит от злости",
        "- крутится вокруг своей оси",
        "- плавно парит",
    ]
    await message.answer(chr(10).join(parts))


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и легкое покачивание"
    status_msg = await message.answer(f"Перевожу в вектор и создаю анимацию: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Отправь, пожалуйста, именно картинку (фото или файл).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        tgs_bytes = await build_valid_tgs(img_io.getvalue(), prompt)
        if not tgs_bytes:
            await status_msg.edit_text("Не удалось уместить вектор в лимит Telegram (64 КБ). Попробуй картинку попроще.")
            return

        doc = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(
            doc,
            caption=f"Готово! Анимация: {prompt} (512x512, чистый вектор .tgs).",
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"Произошла ошибка при обработке: {type(e).__name__}. Попробуй ещё раз.")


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
