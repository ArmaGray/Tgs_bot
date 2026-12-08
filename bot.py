import os
import io
import re
import json
import gzip
import asyncio
import logging
import tempfile
import xml.etree.ElementTree as ET
from collections import deque

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiohttp import web, ClientSession
from PIL import Image
from groq import AsyncGroq
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def is_authorized(message: types.Message) -> bool:
    return bool(message.from_user and message.from_user.id in ALLOWED_USERS)


def remove_bg_from_edges(img: Image.Image, tolerance: int = 38) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()
    if pixels is None:
        return img

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    visible_corners = [c for c in corners if c[3] > 200]
    if not visible_corners:
        return img

    bg_r = sum(c[0] for c in visible_corners) // len(visible_corners)
    bg_g = sum(c[1] for c in visible_corners) // len(visible_corners)
    bg_b = sum(c[2] for c in visible_corners) // len(visible_corners)

    visited = bytearray(w * h)
    queue = deque()

    def is_bg(x: int, y: int) -> bool:
        r, g, b, a = pixels[x, y]
        if a < 30:
            return True
        return (
            abs(r - bg_r) <= tolerance
            and abs(g - bg_g) <= tolerance
            and abs(b - bg_b) <= tolerance
        )

    for x in range(w):
        if is_bg(x, 0):
            visited[x] = 1
            queue.append((x, 0))
        if is_bg(x, h - 1):
            visited[(h - 1) * w + x] = 1
            queue.append((x, h - 1))
    for y in range(h):
        if is_bg(0, y):
            visited[y * w] = 1
            queue.append((0, y))
        if is_bg(w - 1, y):
            visited[y * w + (w - 1)] = 1
            queue.append((w - 1, y))

    while queue:
        cx, cy = queue.popleft()
        pixels[cx, cy] = (0, 0, 0, 0)
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < w and 0 <= ny < h:
                idx = ny * w + nx
                if not visited[idx] and is_bg(nx, ny):
                    visited[idx] = 1
                    queue.append((nx, ny))

    return img


def prepare_canvas(image_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_bg_from_edges(img)
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


def parse_hex_color(color_str: str) -> list:
    color_str = color_str.strip()
    if color_str.startswith("#"):
        hex_val = color_str[1:]
        if len(hex_val) == 3:
            hex_val = "".join(c * 2 for c in hex_val)
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 4), round(g, 4), round(b, 4), 1.0]
    m = re.match(r"rgb\((\d+),\s*(\d+),\s*(\d+)\)", color_str)
    if m:
        return [
            round(int(m.group(1)) / 255.0, 4),
            round(int(m.group(2)) / 255.0, 4),
            round(int(m.group(3)) / 255.0, 4),
            1.0,
        ]
    return [0.5, 0.5, 0.5, 1.0]


def svg_path_to_lottie_shapes(d: str) -> list:
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.\d+|\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []
    curr_x, curr_y = 0.0, 0.0
    start_x, start_y = 0.0, 0.0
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

    def add_point(x: float, y: float):
        vertices.append([round(x, 2), round(y, 2)])
        in_tangents.append([0.0, 0.0])
        out_tangents.append([0.0, 0.0])

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in ("Z", "z"):
                flush_subpath(True)
                curr_x, curr_y = start_x, start_y
                continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath(False)
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "m":
                curr_x += x
                curr_y += y
            else:
                curr_x, curr_y = x, y
            start_x, start_y = curr_x, curr_y
            add_point(curr_x, curr_y)
            cmd = "l" if cmd == "m" else "L"

        elif cmd in ("L", "l"):
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "l":
                curr_x += x
                curr_y += y
            else:
                curr_x, curr_y = x, y
            add_point(curr_x, curr_y)

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            curr_x = curr_x + x if cmd == "h" else x
            add_point(curr_x, curr_y)

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            curr_y = curr_y + y if cmd == "v" else y
            add_point(curr_x, curr_y)

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
            x, y = float(tokens[i + 4]), float(tokens[i + 5])
            i += 6
            if cmd == "c":
                x1 += curr_x
                y1 += curr_y
                x2 += curr_x
                y2 += curr_y
                x += curr_x
                y += curr_y
            if not vertices:
                add_point(curr_x, curr_y)
            out_tangents[-1] = [round(x1 - curr_x, 2), round(y1 - curr_y, 2)]
            vertices.append([round(x, 2), round(y, 2)])
            in_tangents.append([round(x2 - x, 2), round(y2 - y, 2)])
            out_tangents.append([0.0, 0.0])
            curr_x, curr_y = x, y

        elif cmd in ("Q", "q"):
            qx, qy = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            i += 4
            if cmd == "q":
                qx += curr_x
                qy += curr_y
                x += curr_x
                y += curr_y
            c1x = curr_x + (2.0 / 3.0) * (qx - curr_x)
            c1y = curr_y + (2.0 / 3.0) * (qy - curr_y)
            c2x = x + (2.0 / 3.0) * (qx - x)
            c2y = y + (2.0 / 3.0) * (qy - y)
            if not vertices:
                add_point(curr_x, curr_y)
            out_tangents[-1] = [round(c1x - curr_x, 2), round(c1y - curr_y, 2)]
            vertices.append([round(x, 2), round(y, 2)])
            in_tangents.append([round(c2x - x, 2), round(c2y - y, 2)])
            out_tangents.append([0.0, 0.0])
            curr_x, curr_y = x, y
        else:
            i += 1

    if vertices:
        flush_subpath(False)
    return shapes


def run_vtracer(png_path: str, svg_path: str, precision: int):
    if hasattr(vtracer, "Config"):
        cfg = vtracer.Config(
            mode="spline",
            hierarchical="stacked",
            filter_speckle=4,
            color_precision=6,
            path_precision=precision,
        )
        cfg.convert_file(png_path, svg_path)
    elif hasattr(vtracer, "convert_file"):
        vtracer.convert_file(png_path, svg_path)
    else:
        raise RuntimeError("Unsupported vtracer version")


def vectorize_canvas_to_lottie_groups(canvas: Image.Image, precision: int = 2) -> list:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_in:
        in_path = tmp_in.name
    out_path = in_path + ".svg"

    try:
        canvas.save(in_path, format="PNG")
        run_vtracer(in_path, out_path, precision)
        with open(out_path, "r", encoding="utf-8") as f:
            svg_content = f.read()
    finally:
        if os.path.exists(in_path):
            os.remove(in_path)
        if os.path.exists(out_path):
            os.remove(out_path)

    root = ET.fromstring(svg_content)
    groups = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "path":
            continue
        d = elem.attrib.get("d", "")
        if not d:
            continue

        fill_color = elem.attrib.get("fill", "")
        style = elem.attrib.get("style", "")
        if not fill_color and "fill:" in style:
            m = re.search(r"fill:\s*([^;]+)", style)
            if m:
                fill_color = m.group(1)

        if not fill_color or fill_color.strip().lower() == "none":
            continue

        opacity_val = 100.0
        op_attr = elem.attrib.get("fill-opacity") or elem.attrib.get("opacity")
        if op_attr:
            try:
                opacity_val = round(float(op_attr) * 100.0, 1)
            except ValueError:
                pass

        if opacity_val <= 5.0:
            continue

        rgba = parse_hex_color(fill_color)
        shapes = svg_path_to_lottie_shapes(d)
        if not shapes:
            continue

        items = list(shapes)
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": rgba},
            "o": {"a": 0, "k": opacity_val},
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


def make_kf(t: int, s: list, ease: bool = True) -> dict:
    kf = {"t": t, "s": s}
    if ease:
        kf["i"] = {"x": [0.42], "y": [1.0]}
        kf["o"] = {"x": [0.58], "y": [0.0]}
    return kf


def get_builtin_animation(prompt: str) -> dict:
    p = prompt.lower()
    if any(w in p for w in ("монет", "3d", "3д", "оси", "переворот", "верт")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    make_kf(0, [100, 100, 100]),
                    make_kf(30, [5, 100, 100]),
                    make_kf(60, [-100, 100, 100]),
                    make_kf(90, [-5, 100, 100]),
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        }
    if any(w in p for w in ("прыг", "желе", "подпрыг", "скач")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {
                "a": 1,
                "k": [
                    make_kf(0, [256, 275, 0]),
                    make_kf(25, [256, 285, 0]),
                    make_kf(60, [256, 200, 0]),
                    make_kf(95, [256, 285, 0]),
                    {"t": 120, "s": [256, 275, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    make_kf(0, [100, 100, 100]),
                    make_kf(25, [112, 85, 100]),
                    make_kf(60, [90, 112, 100]),
                    make_kf(95, [112, 85, 100]),
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        }
    if any(w in p for w in ("дрож", "зл", "тряс", "вибр")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    make_kf(0, [0]),
                    make_kf(15, [-6]),
                    make_kf(30, [6]),
                    make_kf(45, [-6]),
                    make_kf(60, [6]),
                    make_kf(75, [-6]),
                    make_kf(90, [6]),
                    make_kf(105, [-4]),
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    make_kf(0, [256, 256, 0]),
                    make_kf(20, [248, 252, 0]),
                    make_kf(40, [264, 260, 0]),
                    make_kf(60, [248, 260, 0]),
                    make_kf(80, [264, 252, 0]),
                    make_kf(100, [250, 256, 0]),
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100, 100]},
        }
    if any(w in p for w in ("крут", "оборот", "волч", "вращ")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    make_kf(0, [0]),
                    {"t": 120, "s": [360]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [95, 95, 100]},
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": {
            "a": 1,
            "k": [
                make_kf(0, [0]),
                make_kf(30, [-7]),
                make_kf(90, [7]),
                {"t": 120, "s": [0]},
            ],
        },
        "p": {
            "a": 1,
            "k": [
                make_kf(0, [256, 262, 0]),
                make_kf(60, [256, 246, 0]),
                {"t": 120, "s": [256, 262, 0]},
            ],
        },
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {
            "a": 1,
            "k": [
                make_kf(0, [94, 94, 100]),
                make_kf(60, [104, 104, 100]),
                {"t": 120, "s": [94, 94, 100]},
            ],
        },
    }


async def generate_ks_with_groq(prompt: str) -> dict:
    p = prompt.lower()
    if any(w in p for w in ("монет", "3d", "3д", "оси", "переворот", "верт")):
        return get_builtin_animation(prompt)

    rules = [
        "Ты создаешь блок анимации 'ks' для Lottie JSON (Telegram TGS, 60 FPS, 120 кадров t=0..120).",
        "Холст 512x512, центр p=[256, 256, 0], якорь a=[256, 256, 0], базовый масштаб s=[100, 100, 100].",
        "Вращение только плоское 2D в 'r' (градусы). Для псевдо-3D разворота меняй только s[0] от 100 до -100.",
        "Кадр t=0 и t=120 обязаны совпадать. Верни только JSON с ключами o, r, p, a, s.",
    ]
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": " ".join(rules)},
                    {"role": "user", "content": prompt},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            data["a"] = {"a": 0, "k": [256, 256, 0]}
            return data
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")

    return get_builtin_animation(prompt)


async def build_tgs_bytes(image_bytes: bytes, prompt: str) -> bytes | None:
    canvas = await asyncio.to_thread(prepare_canvas, image_bytes)
    ks_data = await generate_ks_with_groq(prompt)

    for precision in (2, 1):
        groups = await asyncio.to_thread(vectorize_canvas_to_lottie_groups, canvas, precision)
        if not groups:
            continue

        lottie_json = {
            "v": "5.5.2",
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
                    "shapes": groups,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        raw = json.dumps(lottie_json, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw, compresslevel=9)
        if len(compressed) < 63500:
            return compressed

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_authorized(message):
        return
    await message.answer(
        "Привет! Приватный векторный бот готов к работе 24/7. "
        "Отправь картинку и в подписи укажи анимацию (например: «крутится как монетка», «прыгает как желе», «дрожит от злости»)."
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if not is_authorized(message):
        return

    prompt = message.caption or "плавно парит и покачивается"
    status_msg = await message.answer(f"Векторизую и анимирую: «{prompt}»...")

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
            await status_msg.edit_text("Отправь изображение (фото или файл).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        tgs_data = await build_tgs_bytes(img_io.getvalue(), prompt)
        if not tgs_data:
            await status_msg.edit_text("Слишком сложный контур (превышен лимит 64 КБ). Попробуй картинку с меньшим числом деталей.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt} (вектор 512x512, прозрачный фон).",
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}).")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL, timeout=10) as resp:
                        logging.info(f"Keep-alive ping status: {resp.status}")
            except Exception as e:
                logging.warning(f"Keep-alive ping failed: {e}")
        await asyncio.sleep(600)


async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    asyncio.create_task(keep_alive_loop())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
