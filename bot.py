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
from aiohttp import web, ClientSession
from groq import AsyncGroq
from PIL import Image
import vtracer

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


def remove_solid_bg(img: Image.Image) -> Image.Image:
    """Удаляет однотонный фон, соприкасающийся с краями (включая замкнутые области по краям)."""
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    # Определяем цвет фона по углам
    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    bg_color = max(set(corners), key=corners.count)

    # Если фон уже прозрачный, оставляем как есть
    if bg_color[3] < 20:
        return img

    tol = 45
    visited = set()
    stack = []

    for x in range(w):
        stack.append((x, 0))
        stack.append((x, h - 1))
    for y in range(h):
        stack.append((0, y))
        stack.append((w - 1, y))

    while stack:
        x, y = stack.pop()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        r, g, b, a = pixels[x, y]
        if a < 20 or (
            abs(r - bg_color[0]) <= tol
            and abs(g - bg_color[1]) <= tol
            and abs(b - bg_color[2]) <= tol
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


def parse_svg_path_to_lottie(d_attr: str, tx: float = 0.0, ty: float = 0.0) -> list:
    """Парсит SVG path (M, L, H, V, C, Q, Z) с учётом смещения transform=translate(tx, ty) в шейпы Lottie."""
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []
    closed = False

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    i = 0
    cmd = ""

    def flush_subpath():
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

    def add_pt(x, y, ix=0.0, iy=0.0, ox=0.0, oy=0.0):
        vertices.append([round(x + tx, 1), round(y + ty, 1)])
        in_tangents.append([round(ix, 1), round(iy, 1)])
        out_tangents.append([round(ox, 1), round(oy, 1)])

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                closed = True
                cx, cy = sx, sy
                flush_subpath()
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath()
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            add_pt(cx, cy)
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            add_pt(cx, cy)

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            if cmd == "h":
                x += cx
            cx = x
            add_pt(cx, cy)

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            if cmd == "v":
                y += cy
            cy = y
            add_pt(cx, cy)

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
            if out_tangents:
                out_tangents[-1] = [round(x1 - cx, 1), round(y1 - cy, 1)]
            add_pt(x, y, ix=x2 - x, iy=y2 - y)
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
            if out_tangents:
                out_tangents[-1] = [round(c1x - cx, 1), round(c1y - cy, 1)]
            add_pt(x, y, ix=c2x - x, iy=c2y - y)
            cx, cy = x, y

        elif cmd in ("S", "s"):
            x2, y2 = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            i += 4
            if cmd == "s":
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            add_pt(x, y, ix=x2 - x, iy=y2 - y)
            cx, cy = x, y

        elif cmd in ("T", "t"):
            x, y = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if cmd == "t":
                x += cx
                y += cy
            add_pt(x, y)
            cx, cy = x, y

        elif cmd in ("A", "a"):
            x, y = float(tokens[i + 5]), float(tokens[i + 6])
            i += 7
            if cmd == "a":
                x += cx
                y += cy
            add_pt(x, y)
            cx, cy = x, y
        else:
            i += 1

    flush_subpath()
    return shapes


def parse_color(fill_str: str) -> list:
    fill_str = fill_str.strip()
    if fill_str.startswith("#"):
        hex_val = fill_str.lstrip("#")
        if len(hex_val) == 3:
            hex_val = "".join(c * 2 for c in hex_val)
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 3), round(g, 3), round(b, 3), 1]
    elif fill_str.startswith("rgb"):
        nums = re.findall(r"\d+", fill_str)
        if len(nums) >= 3:
            return [
                round(int(nums[0]) / 255.0, 3),
                round(int(nums[1]) / 255.0, 3),
                round(int(nums[2]) / 255.0, 3),
                1,
            ]
    return [0, 0, 0, 1]


def parse_translate(transform_str: str) -> tuple[float, float]:
    if not transform_str:
        return 0.0, 0.0
    m = re.search(r"translate\(\s*([-+]?\d*\.?\d+)(?:[,\s]+([-+]?\d*\.?\d+))?\s*\)", transform_str)
    if m:
        tx = float(m.group(1))
        ty = float(m.group(2)) if m.group(2) is not None else 0.0
        return tx, ty
    return 0.0, 0.0


def vectorize_image_to_lottie_groups(img: Image.Image, precision: int = 2, filter_speckle: int = 4) -> list:
    """Трассирует изображение через vtracer 1.0.0 в стек слоев Lottie с сохранением порядка перекрытия."""
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "input.png")
        svg_path = os.path.join(tmpdir, "output.svg")
        img.save(png_path, format="PNG")

        if hasattr(vtracer, "Config"):
            cfg = vtracer.Config(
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
                path_precision=precision,
            )
            cfg.convert_file(png_path, svg_path)
        else:
            vtracer.convert_image_to_svg_py(
                png_path,
                svg_path,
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
                path_precision=precision,
            )

        tree = ET.parse(svg_path)
        root = tree.getroot()

        groups = []

        def walk_elements(elem, acc_tx=0.0, acc_ty=0.0):
            tx, ty = parse_translate(elem.attrib.get("transform", ""))
            cur_tx = acc_tx + tx
            cur_ty = acc_ty + ty

            tag = elem.tag.split("}")[-1]
            if tag == "path":
                d = elem.attrib.get("d", "")
                fill = elem.attrib.get("fill", "")
                if not fill and "style" in elem.attrib:
                    m = re.search(r"fill:\s*([^;]+)", elem.attrib["style"])
                    if m:
                        fill = m.group(1)

                if d and fill and fill.strip().lower() not in ("none", "transparent"):
                    color = parse_color(fill)
                    # Отбрасываем случайный чистый чёрный прямоугольник на весь холст, если он остался
                    sh_list = parse_svg_path_to_lottie(d, cur_tx, cur_ty)
                    if sh_list:
                        items = sh_list + [
                            {
                                "ty": "fl",
                                "c": {"a": 0, "k": color},
                                "o": {"a": 0, "k": 100},
                                "r": 1,
                            },
                            {
                                "ty": "tr",
                                "p": {"a": 0, "k": [0, 0]},
                                "a": {"a": 0, "k": [0, 0]},
                                "s": {"a": 0, "k": [100, 100]},
                                "r": {"a": 0, "k": 0},
                                "o": {"a": 0, "k": 100},
                            },
                        ]
                        groups.append({"ty": "gr", "it": items})

            for child in elem:
                walk_elements(child, cur_tx, cur_ty)

        walk_elements(root)
        # В Lottie верхний элемент списка отрисовывается ПОВЕРХ нижних,
        # а в SVG первый элемент находится на заднем плане, поэтому разворачиваем порядок!
        groups.reverse()
        return groups


def get_fallback_ks(prompt: str) -> dict:
    p = prompt.lower()
    ease_in = {"x": [0.42], "y": [0]}
    ease_out = {"x": [0.58], "y": [1]}
    linear_i = {"x": [0.5], "y": [0.5]}
    linear_o = {"x": [0.5], "y": [0.5]}

    if any(w in p for w in ("монет", "3d", "оси", "переворот", "верт")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [100, 100, 100], "i": linear_i, "o": linear_o},
                    {"t": 30, "s": [4, 100, 100], "i": linear_i, "o": linear_o},
                    {"t": 60, "s": [-100, 100, 100], "i": linear_i, "o": linear_o},
                    {"t": 90, "s": [-4, 100, 100], "i": linear_i, "o": linear_o},
                    {"t": 120, "s": [100, 100, 100]},
                ],
            },
        }
    elif any(w in p for w in ("прыг", "желе", "подпрыг", "скач")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {"a": 0, "k": 0},
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 275, 0], "i": ease_out, "o": ease_in},
                    {"t": 45, "s": [256, 200, 0], "i": ease_in, "o": ease_out},
                    {"t": 90, "s": [256, 275, 0], "i": ease_out, "o": ease_in},
                    {"t": 120, "s": [256, 275, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [110, 88, 100], "i": ease_out, "o": ease_in},
                    {"t": 45, "s": [94, 108, 100], "i": ease_in, "o": ease_out},
                    {"t": 90, "s": [112, 86, 100], "i": ease_out, "o": ease_in},
                    {"t": 120, "s": [110, 88, 100]},
                ],
            },
        }
    elif any(w in p for w in ("дрож", "вибр", "зл", "тряс")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0], "i": linear_i, "o": linear_o},
                    {"t": 15, "s": [-7], "i": linear_i, "o": linear_o},
                    {"t": 30, "s": [7], "i": linear_i, "o": linear_o},
                    {"t": 45, "s": [-7], "i": linear_i, "o": linear_o},
                    {"t": 60, "s": [7], "i": linear_i, "o": linear_o},
                    {"t": 75, "s": [-7], "i": linear_i, "o": linear_o},
                    {"t": 90, "s": [7], "i": linear_i, "o": linear_o},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [256, 256, 0], "i": linear_i, "o": linear_o},
                    {"t": 20, "s": [244, 252, 0], "i": linear_i, "o": linear_o},
                    {"t": 40, "s": [268, 260, 0], "i": linear_i, "o": linear_o},
                    {"t": 60, "s": [246, 260, 0], "i": linear_i, "o": linear_o},
                    {"t": 80, "s": [266, 250, 0], "i": linear_i, "o": linear_o},
                    {"t": 120, "s": [256, 256, 0]},
                ],
            },
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100, 100]},
        }
    elif any(w in p for w in ("волч", "круг", "360", "оборот")):
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0], "i": linear_i, "o": linear_o},
                    {"t": 120, "s": [360]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 0, "k": [100, 100, 100]},
        }
    else:
        return {
            "o": {"a": 0, "k": 100},
            "r": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [0], "i": ease_out, "o": ease_in},
                    {"t": 30, "s": [-8], "i": ease_in, "o": ease_out},
                    {"t": 90, "s": [8], "i": ease_out, "o": ease_in},
                    {"t": 120, "s": [0]},
                ],
            },
            "p": {"a": 0, "k": [256, 256, 0]},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {
                "a": 1,
                "k": [
                    {"t": 0, "s": [95, 95, 100], "i": ease_out, "o": ease_in},
                    {"t": 60, "s": [106, 106, 100], "i": ease_in, "o": ease_out},
                    {"t": 120, "s": [95, 95, 100]},
                ],
            },
        }


async def generate_lottie_ks(user_prompt: str) -> dict:
    p = user_prompt.lower()
    if any(w in p for w in ("монет", "3d", "оси", "переворот", "верт", "прыг", "желе", "дрож", "вибр", "волч", "360")):
        return get_fallback_ks(user_prompt)

    system_prompt = (
        "Ты создаешь 2D-анимацию Lottie JSON (Telegram TGS, 60 FPS, 120 кадров t=0..120, холст 512x512). "
        "Сгенерируй ТОЛЬКО JSON-объект для свойства 'ks' (Transform). "
        "Правила: 1) Зацикленность: кадр t=0 и t=120 совпадают. 2) Центр: p=[256, 256, 0], a=[256, 256, 0]. "
        "3) Масштаб s: базовый [100, 100, 100] (не больше 112). "
        "4) В каждом ключевом кадре (кроме последнего t=120) добавляй 'i': {'x': [0.42], 'y': [0]}, 'o': {'x': [0.58], 'y': [1]}. "
        "5) Ответ строго чистый JSON с ключами 'o', 'r', 'p', 'a', 's'."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Анимация: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.35,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        ks = json.loads(resp.choices[0].message.content)
        if all(k in ks for k in ("o", "r", "p", "a", "s")):
            return ks
    except Exception as e:
        logging.warning(f"Groq fallback used: {e}")

    return get_fallback_ks(user_prompt)


def prepare_and_build_tgs_sync(image_bytes: bytes, ks_data: dict) -> bytes | None:
    raw_img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    clean_img = remove_solid_bg(raw_img)

    bbox = clean_img.getbbox()
    if bbox:
        clean_img = clean_img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    clean_img.thumbnail((430, 430), Image.Resampling.LANCZOS)
    offset = ((512 - clean_img.width) // 2, (512 - clean_img.height) // 2)
    canvas.paste(clean_img, offset)

    for precision, speckle in [(2, 4), (1, 8), (1, 16), (0, 24)]:
        groups = vectorize_image_to_lottie_groups(canvas, precision=precision, filter_speckle=speckle)
        if not groups:
            continue

        lottie_json = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "TGSSticker",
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
                    "shapes": groups,
                    "ip": 0,
                    "op": 120,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }

        tgs_bytes = gzip.compress(json.dumps(lottie_json, separators=(",", ":")).encode("utf-8"))
        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    await message.answer(
        "Привет! Отправь мне картинку и в подписи укажи анимацию (например: «крутится как монетка», «прыгает как желе», «дрожит от злости» или «крутится волчком»)."
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if not is_allowed(message.from_user.id):
        return

    prompt = message.caption or "плавная пульсация и покачивание"
    status_msg = await message.answer(f"Векторизую и анимирую: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Отправь изображение (фото или файлом).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        ks_data = await generate_lottie_ks(prompt)
        tgs_data = await asyncio.to_thread(prepare_and_build_tgs_sync, img_io.getvalue(), ks_data)

        if not tgs_data:
            await status_msg.edit_text("Картинка слишком сложная для лимита 64 КБ. Попробуй изображение попроще.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(result_file, caption=f"Готово! Анимация: {prompt} (512x512)")
        await status_msg.delete()

    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}). Попробуй ещё раз.")


async def health_check(request):
    return web.Response(text="Bot is running!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL, timeout=10):
                        pass
            except Exception:
                pass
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
