import asyncio
import gzip
import io
import json
import logging
import os
import re
import xml.etree.ElementTree as ET

import vtracer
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
    """Быстро удаляет однотонный фон по краям картинки."""
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    if any(c[3] < 200 for c in corners):
        return img

    bg = corners[0]
    visited = set()
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]

    while stack:
        x, y = stack.pop()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        r, g, b, a = pixels[x, y]
        if abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2]) <= tolerance * 3:
            pixels[x, y] = (0, 0, 0, 0)
            if x > 0:
                stack.append((x - 1, y))
            if x < w - 1:
                stack.append((x + 1, y))
            if y > 0:
                stack.append((x, y - 1))
            if y < h - 1:
                stack.append((x, y + 1))

    return img


def hex_to_rgb_norm(hex_str: str) -> list[float]:
    hex_str = hex_str.lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) < 6:
        return [0.0, 0.0, 0.0, 1.0]
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return [round(r, 3), round(g, 3), round(b, 3), 1.0]


def parse_svg_path_to_lottie(d_attr: str) -> list[dict]:
    """Парсит SVG path (M, L, H, V, C, Q, Z) в замкнутые контуры Lottie."""
    tokens = re.findall(r"[MmLlHhVvCcQqZz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []
    closed = False

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def finish_subpath():
        nonlocal vertices, in_tangents, out_tangents, closed
        if len(vertices) >= 2:
            shapes.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "i": in_tangents,
                        "o": out_tangents,
                        "v": vertices,
                        "c": closed,
                    },
                },
            })
        vertices = []
        in_tangents = []
        out_tangents = []
        closed = False

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                closed = True
                cx, cy = sx, sy
                finish_subpath()
            continue

        if cmd in ("M", "m"):
            if vertices:
                finish_subpath()
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            vertices.append([round(cx, 2), round(cy, 2)])
            in_tangents.append([0, 0])
            out_tangents.append([0, 0])
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            vertices.append([round(cx, 2), round(cy, 2)])
            in_tangents.append([0, 0])
            out_tangents.append([0, 0])

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            if cmd == "h":
                x += cx
            cx = x
            vertices.append([round(cx, 2), round(cy, 2)])
            in_tangents.append([0, 0])
            out_tangents.append([0, 0])

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            if cmd == "v":
                y += cy
            cy = y
            vertices.append([round(cx, 2), round(cy, 2)])
            in_tangents.append([0, 0])
            out_tangents.append([0, 0])

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
            x, y = float(tokens[i + 4]), float(tokens[i + 5])
            i += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if not vertices:
                vertices.append([round(cx, 2), round(cy, 2)])
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
            out_tangents[-1] = [round(x1 - cx, 2), round(y1 - cy, 2)]
            vertices.append([round(x, 2), round(y, 2)])
            in_tangents.append([round(x2 - x, 2), round(y2 - y, 2)])
            out_tangents.append([0, 0])
            cx, cy = x, y

        elif cmd in ("Q", "q"):
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            i += 4
            if cmd == "q":
                x1 += cx
                y1 += cy
                x += cx
                y += cy
            c1x = cx + (2.0 / 3.0) * (x1 - cx)
            c1y = cy + (2.0 / 3.0) * (y1 - cy)
            c2x = x + (2.0 / 3.0) * (x1 - x)
            c2y = y + (2.0 / 3.0) * (y1 - y)
            if not vertices:
                vertices.append([round(cx, 2), round(cy, 2)])
                in_tangents.append([0, 0])
                out_tangents.append([0, 0])
            out_tangents[-1] = [round(c1x - cx, 2), round(c1y - cy, 2)]
            vertices.append([round(x, 2), round(y, 2)])
            in_tangents.append([round(c2x - x, 2), round(c2y - y, 2)])
            out_tangents.append([0, 0])
            cx, cy = x, y
        else:
            i += 1

    if vertices:
        finish_subpath()
    return shapes


def svg_to_lottie_shapes(svg_str: str) -> list[dict]:
    """Превращает SVG в список векторных групп Lottie."""
    root = ET.fromstring(svg_str)
    groups = []

    for elem in root.iter():
        if elem.tag.endswith("path"):
            d = elem.attrib.get("d", "")
            fill = elem.attrib.get("fill", "#000000")
            style = elem.attrib.get("style", "")
            if "fill:" in style:
                m = re.search(r"fill:\s*(#[0-9a-fA-F]{3,6})", style)
                if m:
                    fill = m.group(1)

            if not d or fill == "none":
                continue

            subpaths = parse_svg_path_to_lottie(d)
            if not subpaths:
                continue

            items = list(subpaths)
            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": hex_to_rgb_norm(fill)},
                "o": {"a": 0, "k": 100},
                "r": 1,
            })
            items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            })
            groups.append({"ty": "gr", "it": items})

    return groups


def get_fallback_ks(prompt: str) -> dict:
    """Резервные 2D-анимации, если ИИ недоступен."""
    p = prompt.lower()
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100]},
    }
    if any(w in p for w in ("монет", "coin", "вокруг", "flip", "переворот")):
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100]},
                {"t": 30, "s": [5, 100]},
                {"t": 60, "s": [-100, 100]},
                {"t": 90, "s": [5, 100]},
                {"t": 120, "s": [100, 100]},
            ],
        }
    elif any(w in p for w in ("прыг", "jump", "подпрыг", "скач")):
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 276, 0]},
                {"t": 30, "s": [256, 200, 0]},
                {"t": 60, "s": [256, 276, 0]},
                {"t": 90, "s": [256, 215, 0]},
                {"t": 120, "s": [256, 276, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [108, 92]},
                {"t": 30, "s": [95, 106]},
                {"t": 60, "s": [108, 92]},
                {"t": 90, "s": [96, 104]},
                {"t": 120, "s": [108, 92]},
            ],
        }
    elif any(w in p for w in ("дрож", "тряс", "вибр", "shake")):
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 15, "s": [-10]},
                {"t": 30, "s": [10]},
                {"t": 45, "s": [-10]},
                {"t": 60, "s": [10]},
                {"t": 75, "s": [-8]},
                {"t": 90, "s": [8]},
                {"t": 105, "s": [-5]},
                {"t": 120, "s": [0]},
            ],
        }
    elif any(w in p for w in ("крут", "вращ", "оборот", "spin")):
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 120, "s": [360]},
            ],
        }
    else:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [94, 94]},
                {"t": 60, "s": [106, 106]},
                {"t": 120, "s": [94, 94]},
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


async def generate_lottie_ks(user_prompt: str) -> dict:
    """Генерирует 2D трансформации через Groq с коротким таймаутом и защитой от сбоев."""
    if not GROQ_API_KEY:
        return get_fallback_ks(user_prompt)

    instructions = [
        "You are a Telegram TGS 2D Lottie animation generator (60 FPS, 120 frames, t=0..120).",
        "Return ONLY valid JSON for the 'ks' property of a 2D shape layer.",
        "Canvas is 512x512. Center is p=[256, 256, 0], anchor a=[256, 256, 0].",
        "Base scale s=[100, 100]. For coin flip spin effect, animate scale X from 100 to 5 to -100 to 5 to 100.",
        "Keep scale within [-110, 110] and position within [210..300]. Loop t=0 and t=120 identically.",
        "Output ONLY JSON with keys 'o', 'r', 'p', 'a', 's'. No markdown.",
    ]
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": " ".join(instructions)},
                    {"role": "user", "content": f"Animate: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=12.0,
        )
        data = json.loads(resp.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            data["a"] = {"a": 0, "k": [256, 256, 0]}
            return data
    except Exception as e:
        logging.warning(f"Groq fallback used: {e}")

    return get_fallback_ks(user_prompt)


def vectorize_image_sync(image_bytes: bytes) -> list[dict]:
    """Синхронная векторизация в отдельном потоке, чтобы бот не зависал."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_solid_bg(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((430, 430), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    png_buf = io.BytesIO()
    canvas.save(png_buf, format="PNG")

    svg_str = vtracer.convert_raw_image_to_svg(
        png_buf.getvalue(),
        img_format="png",
        colormode="color",
        hierarchical="stacked",
        mode="spline",
        filter_speckle=8,
        color_precision=6,
        layer_difference=16,
        corner_threshold=60,
        length_threshold=4.0,
        max_iterations=10,
        splice_threshold=45,
        path_precision=2,
    )
    return svg_to_lottie_shapes(svg_str)


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    lines = [
        "Привет! Отправь мне картинку (на однотонном или прозрачном фоне),",
        "а в подписи напиши, как её анимировать в 2D.",
        "Примеры: крутится как монетка, прыгает, дрожит, вращается.",
    ]
    await message.answer(" ".join(lines))


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация"
    status_msg = await message.answer(f"Делаю вектор и анимацию: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Отправь, пожалуйста, картинку (фото или файл).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        shapes = await asyncio.to_thread(vectorize_image_sync, img_io.getvalue())
        if not shapes:
            await status_msg.edit_text("Не удалось распознать контуры картинки. Попробуй изображение с более контрастным фоном.")
            return

        ks_data = await generate_lottie_ks(prompt)

        # Если файл превышает 64 КБ, постепенно уменьшаем количество самых мелких деталей
        tgs_bytes = None
        step = max(1, len(shapes) // 6)
        for limit in range(len(shapes), 0, -step):
            lottie_json = {
                "v": "5.7.4",
                "fr": 60,
                "ip": 0,
                "op": 120,
                "w": 512,
                "h": 512,
                "nm": "VectorEmoji",
                "ddd": 0,
                "assets": [],
                "layers": [
                    {
                        "ddd": 0,
                        "ind": 1,
                        "ty": 4,
                        "nm": "ShapeLayer",
                        "sr": 1,
                        "ks": ks_data,
                        "ao": 0,
                        "shapes": shapes[:limit],
                        "ip": 0,
                        "op": 120,
                        "st": 0,
                    }
                ],
            }
            compressed = gzip.compress(json.dumps(lottie_json, separators=(",", ":")).encode("utf-8"))
            if len(compressed) < 63000:
                tgs_bytes = compressed
                break

        if not tgs_bytes:
            await status_msg.edit_text("Картинка слишком сложная для лимита Telegram (64 КБ). Попробуй картинку попроще.")
            return

        result_file = types.BufferedInputFile(tgs_bytes, filename="emoji_512.tgs")
        await message.answer_document(result_file, caption=f"Готово! 512x512, анимация: {prompt}")
        await status_msg.delete()

    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"Произошла ошибка при обработке: {type(e).__name__}. Попробуй ещё раз.")


async def health_check(request):
    return web.Response(text="Bot is alive!")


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
