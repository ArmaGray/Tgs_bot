import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiohttp import web
from groq import AsyncGroq
from PIL import Image
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def remove_flat_background(img: Image.Image) -> Image.Image:
    """Аккуратно удаляет однотонный фон по краям картинки."""
    img = img.convert("RGBA")
    pixels = img.load()
    w, h = img.size

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    if all(c[3] < 50 for c in corners):
        return img

    bg = corners[0]
    visited = set()
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    tolerance = 45

    while stack:
        x, y = stack.pop()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        r, g, b, a = pixels[x, y]
        if (
            abs(r - bg[0]) < tolerance
            and abs(g - bg[1]) < tolerance
            and abs(b - bg[2]) < tolerance
        ):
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


def hex_to_lottie_rgba(color_str: str) -> list:
    color_str = color_str.strip()
    if color_str.startswith("#"):
        hex_val = color_str.lstrip("#")
        if len(hex_val) == 3:
            hex_val = "".join([c * 2 for c in hex_val])
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 4), round(g, 4), round(b, 4), 1]
    if color_str.startswith("rgb"):
        nums = [int(n) for n in re.findall(r"\d+", color_str)]
        if len(nums) >= 3:
            return [round(nums[0] / 255.0, 4), round(nums[1] / 255.0, 4), round(nums[2] / 255.0, 4), 1]
    return [0, 0, 0, 1]


def parse_svg_path_to_lottie_shapes(d: str) -> list:
    """Конвертирует SVG path 'd' в список контуров Lottie 'sh'."""
    tokens = re.findall(r"[MmLlHhVvCcZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def flush_subpath(closed: bool):
        nonlocal vertices, in_tangents, out_tangents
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

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in ("Z", "z"):
                flush_subpath(True)
                cx, cy = sx, sy
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath(False)
            x = float(tokens[i])
            y = float(tokens[i + 1])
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
            x = float(tokens[i])
            y = float(tokens[i + 1])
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
        else:
            i += 1

    if vertices:
        flush_subpath(False)
    return shapes


def vectorize_image_to_lottie_shapes(image_bytes: bytes, filter_speckle: int = 8) -> list:
    """Векторизует PNG в настоящие векторные фигуры Lottie (100% видно в Telegram)."""
    img = Image.open(io.BytesIO(image_bytes))
    img = remove_flat_background(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_in:
        canvas.save(tmp_in, format="PNG")
        in_path = tmp_in.name

    out_path = in_path + ".svg"
    try:
        vtracer.convert_image_to_svg_py(
            in_path,
            out_path,
            colormode="color",
            hierarchical="stacked",
            mode="spline",
            filter_speckle=filter_speckle,
            color_precision=6,
            layer_difference=16,
            corner_threshold=60,
            length_threshold=4.0,
            max_iterations=10,
            splice_threshold=45,
            path_precision=2,
        )
        with open(out_path, "r", encoding="utf-8") as f:
            svg_content = f.read()
    finally:
        if os.path.exists(in_path):
            os.remove(in_path)
        if os.path.exists(out_path):
            os.remove(out_path)

    root = ET.fromstring(svg_content)
    lottie_groups = []

    for elem in root.iter():
        if elem.tag.endswith("path"):
            d = elem.attrib.get("d", "")
            if not d:
                continue

            fill = elem.attrib.get("fill", "")
            style = elem.attrib.get("style", "")
            if not fill and "fill:" in style:
                match = re.search(r"fill:\s*([^;]+)", style)
                if match:
                    fill = match.group(1)

            if not fill or fill.lower() == "none":
                continue

            tx, ty = 0.0, 0.0
            transform = elem.attrib.get("transform", "")
            t_match = re.search(r"translate\(([-+]?[\d.]+)[,\s]+([-+]?[\d.]+)\)", transform)
            if t_match:
                tx, ty = float(t_match.group(1)), float(t_match.group(2))

            shapes = parse_svg_path_to_lottie_shapes(d)
            if not shapes:
                continue

            rgba = hex_to_lottie_rgba(fill)
            items = shapes + [
                {"ty": "fl", "c": {"a": 0, "k": rgba}, "o": {"a": 0, "k": 100}, "r": 1},
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [tx, ty]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                },
            ]
            lottie_groups.append({"ty": "gr", "it": items, "nm": "VectorPart"})

    return lottie_groups


def fallback_2d_animation(prompt: str) -> dict:
    """Надежный генератор 2D-анимаций на случай сбоя нейросети."""
    p = prompt.lower()
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100]},
    }

    if "монет" in p or "оси" in p or "разворот" in p:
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
    elif "прыг" in p or "подпрыг" in p or "желе" in p:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 270, 0]},
                {"t": 30, "s": [256, 210, 0]},
                {"t": 60, "s": [256, 270, 0]},
                {"t": 90, "s": [256, 210, 0]},
                {"t": 120, "s": [256, 270, 0]},
            ],
        }
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [108, 90]},
                {"t": 30, "s": [95, 105]},
                {"t": 60, "s": [108, 90]},
                {"t": 90, "s": [95, 105]},
                {"t": 120, "s": [108, 90]},
            ],
        }
    elif "дрож" in p or "тряс" in p or "вибр" in p or "зл" in p:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 256, 0]},
                {"t": 15, "s": [244, 252, 0]},
                {"t": 30, "s": [268, 260, 0]},
                {"t": 45, "s": [246, 258, 0]},
                {"t": 60, "s": [266, 250, 0]},
                {"t": 75, "s": [244, 256, 0]},
                {"t": 90, "s": [268, 252, 0]},
                {"t": 105, "s": [248, 260, 0]},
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
    elif "крут" in p or "оборот" in p or "волч" in p:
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
                {"t": 0, "s": [92, 92]},
                {"t": 60, "s": [106, 106]},
                {"t": 120, "s": [92, 92]},
            ],
        }
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 30, "s": [-8]},
                {"t": 90, "s": [8]},
                {"t": 120, "s": [0]},
            ],
        }
    return base


async def generate_lottie_keyframes(user_prompt: str) -> dict:
    """Генерирует 2D-трансформацию через Groq с авто-проверкой."""
    prompt_lines = [
        "Ты создаешь 2D анимацию для Telegram Lottie JSON (60 FPS, 120 кадров: t=0..120).",
        "Верни ТОЛЬКО валидный JSON для блока 'ks' слоя.",
        "Правила:",
        "1. Зацикленность: значения в t=0 и t=120 должны совпадать.",
        "2. Центр холста 512x512: p = [256, 256, 0], якорь a = [256, 256, 0].",
        "3. Базовый масштаб s = [100, 100]. Для вращения монеткой меняй s по X: [100, 100] -> [5, 100] -> [-100, 100] -> [5, 100] -> [100, 100].",
        "4. Ключи строго: 'o' (0..100), 'r' (угол в градусах [deg]), 'p' ([x, y, 0]), 'a' ([256, 256, 0]), 's' ([sx, sy]).",
        "5. Только 2D, никаких 3D осей!",
    ]
    system_prompt = " ".join(prompt_lines)

    try:
        chat_completion = await groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Анимация: {user_prompt}"},
            ],
            model="llama-3.3-70b-versatile",
            temperature=0.35,
            response_format={"type": "json_object"},
        )
        data = json.loads(chat_completion.choices[0].message.content)
        required_keys = {"o", "r", "p", "a", "s"}
        if not required_keys.issubset(data.keys()):
            return fallback_2d_animation(user_prompt)
        data["a"] = {"a": 0, "k": [256, 256, 0]}
        return data
    except Exception as e:
        logging.error(f"Groq fallback triggered: {e}")
        return fallback_2d_animation(user_prompt)


async def build_vector_tgs(image_bytes: bytes, prompt: str) -> bytes | None:
    ks_data = await generate_lottie_keyframes(prompt)

    # Пробуем несколько уровней детализации вектора, чтобы уложиться в лимит 64 КБ
    for speckle in [6, 14, 28, 50]:
        shapes = await asyncio.to_thread(vectorize_image_to_lottie_shapes, image_bytes, speckle)
        if not shapes:
            continue

        lottie_json = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "VectorEmojiAI",
            "ddd": 0,
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorLayer",
                    "sr": 1,
                    "ks": ks_data,
                    "shapes": shapes,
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
    text = (
        "Привет! Отправь мне картинку (лучше логотип, иконку или рисунок на однотонном фоне) "
        "и в подписи напиши желаемую 2D-анимацию.\n"
        "Например: крутится как монетка, прыгает как желе, быстро дрожит или плавно парит."
    )
    await message.answer(text)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и покачивание"
    status_msg = await message.answer(f"Перевожу картинку в вектор и создаю анимацию: «{prompt}»...")

    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        file_id = message.document.file_id
    else:
        await status_msg.edit_text("Отправь, пожалуйста, изображение.")
        return

    file = await bot.get_file(file_id)
    img_io = io.BytesIO()
    await bot.download_file(file.file_path, img_io)

    tgs_data = await build_vector_tgs(img_io.getvalue(), prompt)

    if not tgs_data:
        await status_msg.edit_text(
            "Картинка оказалась слишком сложной для вектора (превышен лимит 64 КБ). "
            "Попробуй картинку с более крупными деталями."
        )
        return

    result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
    await message.answer_document(
        result_file,
        caption=f"Готово! Векторный эмодзи 512x512. Анимация: {prompt}",
    )
    await status_msg.delete()


async def health_check(request):
    return web.Response(text="Vector TGS Bot is running!")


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
