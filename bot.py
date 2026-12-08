import asyncio
import gzip
import io
import json
import logging
import os
import re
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


def remove_solid_bg(img: Image.Image, tolerance: int = 35) -> Image.Image:
    """Удаляет однотонный фон по краям изображения (flood-fill от углов)."""
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    bg_color = max(set(corners), key=corners.count)

    if bg_color[3] < 20:
        return img

    visited = set()
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]

    def is_similar(c1, c2):
        return (
            abs(c1[0] - c2[0]) <= tolerance
            and abs(c1[1] - c2[1]) <= tolerance
            and abs(c1[2] - c2[2]) <= tolerance
        )

    while stack:
        x, y = stack.pop()
        if (x, y) in visited:
            continue
        visited.add((x, y))
        curr = pixels[x, y]
        if is_similar(curr, bg_color):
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


def hex_to_lottie_rgb(hex_str: str) -> list:
    hex_str = hex_str.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(c * 2 for c in hex_str)
    if len(hex_str) < 6:
        return [0.0, 0.0, 0.0, 1.0]
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return [round(r, 3), round(g, 3), round(b, 3), 1.0]


def parse_svg_path_to_lottie(d_attr: str, tx: float = 0.0, ty: float = 0.0) -> list:
    """Конвертирует SVG path 'd' (M, L, C, Z и относительные) в список контуров Lottie."""
    tokens = re.findall(r"[MmLlHhVvCcZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d_attr)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def finish_subpath(closed: bool):
        nonlocal vertices, in_tangents, out_tangents
        if len(vertices) >= 2:
            shapes.append({
                "i": in_tangents,
                "o": out_tangents,
                "v": vertices,
                "c": closed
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
                cx, cy = sx, sy
                finish_subpath(True)
            continue

        if cmd in ("M", "m"):
            if vertices:
                finish_subpath(False)
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "m":
                cx += x
                cy += y
            else:
                cx, cy = x, y
            sx, sy = cx, cy
            vertices.append([round(cx + tx, 2), round(cy + ty, 2)])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            cmd = "l" if cmd == "m" else "L"

        elif cmd in ("L", "l"):
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "l":
                cx += x
                cy += y
            else:
                cx, cy = x, y
            vertices.append([round(cx + tx, 2), round(cy + ty, 2)])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            cx = cx + x if cmd == "h" else x
            vertices.append([round(cx + tx, 2), round(cy + ty, 2)])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            cy = cy + y if cmd == "v" else y
            vertices.append([round(cx + tx, 2), round(cy + ty, 2)])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("C", "c"):
            x1 = float(tokens[i])
            y1 = float(tokens[i + 1])
            x2 = float(tokens[i + 2])
            y2 = float(tokens[i + 3])
            x = float(tokens[i + 4])
            y = float(tokens[i + 5])
            i += 6

            if cmd == "c":
                ax1, ay1 = cx + x1, cy + y1
                ax2, ay2 = cx + x2, cy + y2
                nx, ny = cx + x, cy + y
            else:
                ax1, ay1 = x1, y1
                ax2, ay2 = x2, y2
                nx, ny = x, y

            if vertices:
                out_tangents[-1] = [round(ax1 - cx, 2), round(ay1 - cy, 2)]

            vertices.append([round(nx + tx, 2), round(ny + ty, 2)])
            in_tangents.append([round(ax2 - nx, 2), round(ay2 - ny, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = nx, ny
        else:
            i += 1

    if vertices:
        finish_subpath(False)

    return shapes


def svg_to_lottie_shapes(svg_str: str) -> list:
    """Превращает результат vtracer SVG в векторные группы Lottie."""
    root = ET.fromstring(svg_str)
    lottie_groups = []
    idx = 1

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "path":
            continue

        d_attr = elem.attrib.get("d", "")
        if not d_attr:
            continue

        fill = elem.attrib.get("fill", "#000000")
        if fill == "none":
            continue

        transform = elem.attrib.get("transform", "")
        tx, ty = 0.0, 0.0
        m = re.search(r"translate\(\s*([-+\d.]+)[,\s]+([-+\d.]+)\s*\)", transform)
        if m:
            tx, ty = float(m.group(1)), float(m.group(2))

        subpaths = parse_svg_path_to_lottie(d_attr, tx, ty)
        if not subpaths:
            continue

        items = []
        for sp in subpaths:
            items.append({
                "ind": idx,
                "ty": "sh",
                "ix": idx,
                "ks": {"a": 0, "k": sp, "ix": 2},
                "nm": f"Path {idx}",
                "mn": "ADBE Vector Shape - Group",
                "hd": False
            })
            idx += 1

        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": hex_to_lottie_rgb(fill), "ix": 4},
            "o": {"a": 0, "k": 100, "ix": 5},
            "r": 1,
            "bm": 0,
            "nm": "Fill",
            "mn": "ADBE Vector Graphic - Fill",
            "hd": False
        })

        items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0], "ix": 2},
            "a": {"a": 0, "k": [0, 0], "ix": 1},
            "s": {"a": 0, "k": [100, 100], "ix": 3},
            "r": {"a": 0, "k": 0, "ix": 6},
            "o": {"a": 0, "k": 100, "ix": 7},
            "sk": {"a": 0, "k": 0, "ix": 4},
            "sa": {"a": 0, "k": 0, "ix": 5},
            "nm": "Transform"
        })

        lottie_groups.append({
            "ty": "gr",
            "it": items,
            "nm": f"Group {idx}",
            "np": len(items),
            "cix": 2,
            "bm": 0,
            "ix": idx,
            "mn": "ADBE Vector Group",
            "hd": False
        })

    return lottie_groups


def vectorize_image_to_shapes(image_bytes: bytes, path_precision: int = 2) -> list:
    """Вырезает фон, вписывает в 512x512 и трассирует в векторные кривые Bezier."""
    img = Image.open(io.BytesIO(image_bytes))
    img = remove_solid_bg(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset, img)

    png_buf = io.BytesIO()
    canvas.save(png_buf, format="PNG")

    svg_str = vtracer.convert_raw_image_to_svg(
        png_buf.getvalue(),
        img_format="png",
        colormode="color",
        hierarchical="stacked",
        mode="spline",
        filter_speckle=4,
        color_precision=6,
        layer_difference=16,
        corner_threshold=60,
        length_threshold=4.0,
        max_iterations=10,
        splice_threshold=45,
        path_precision=path_precision
    )

    return svg_to_lottie_shapes(svg_str)


def make_keyframe(t: int, start_val: list, end_val: list = None) -> dict:
    if end_val is None:
        return {"t": t, "s": start_val}
    return {
        "i": {"x": [0.42] * len(start_val), "y": [1.0] * len(start_val)},
        "o": {"x": [0.58] * len(start_val), "y": [0.0] * len(start_val)},
        "t": t,
        "s": start_val,
        "e": end_val
    }


def build_fallback_ks(prompt: str) -> dict:
    p = prompt.lower()
    base_ks = {
        "o": {"a": 0, "k": 100, "ix": 11},
        "r": {"a": 0, "k": 0, "ix": 10},
        "p": {"a": 0, "k": [256, 256, 0], "ix": 2},
        "a": {"a": 0, "k": [256, 256, 0], "ix": 1},
        "s": {"a": 0, "k": [100, 100, 100], "ix": 6}
    }

    if any(w in p for w in ["монет", "coin", "flip", "поворот", "оси"]):
        base_ks["s"] = {
            "a": 1,
            "ix": 6,
            "k": [
                make_keyframe(0, [100, 100, 100], [5, 100, 100]),
                make_keyframe(30, [5, 100, 100], [-100, 100, 100]),
                make_keyframe(60, [-100, 100, 100], [5, 100, 100]),
                make_keyframe(90, [5, 100, 100], [100, 100, 100]),
                make_keyframe(120, [100, 100, 100])
            ]
        }
    elif any(w in p for w in ["волч", "крут", "вращ", "spin", "оборот"]):
        base_ks["r"] = {
            "a": 1,
            "ix": 10,
            "k": [
                make_keyframe(0, [0], [360]),
                make_keyframe(120, [360])
            ]
        }
    elif any(w in p for w in ["прыг", "скач", "jump", "желе", "bounce"]):
        base_ks["p"] = {
            "a": 1,
            "ix": 2,
            "k": [
                make_keyframe(0, [256, 270, 0], [256, 210, 0]),
                make_keyframe(45, [256, 210, 0], [256, 275, 0]),
                make_keyframe(75, [256, 275, 0], [256, 256, 0]),
                make_keyframe(120, [256, 256, 0])
            ]
        }
        base_ks["s"] = {
            "a": 1,
            "ix": 6,
            "k": [
                make_keyframe(0, [108, 92, 100], [94, 108, 100]),
                make_keyframe(45, [94, 108, 100], [112, 88, 100]),
                make_keyframe(75, [112, 88, 100], [100, 100, 100]),
                make_keyframe(120, [100, 100, 100])
            ]
        }
    elif any(w in p for w in ["дрож", "тряс", "зл", "shake", "вибр"]):
        base_ks["p"] = {
            "a": 1,
            "ix": 2,
            "k": [
                make_keyframe(0, [256, 256, 0], [244, 252, 0]),
                make_keyframe(20, [244, 252, 0], [268, 260, 0]),
                make_keyframe(40, [268, 260, 0], [246, 260, 0]),
                make_keyframe(60, [246, 260, 0], [266, 252, 0]),
                make_keyframe(80, [266, 252, 0], [248, 256, 0]),
                make_keyframe(120, [256, 256, 0])
            ]
        }
        base_ks["r"] = {
            "a": 1,
            "ix": 10,
            "k": [
                make_keyframe(0, [0], [-6]),
                make_keyframe(30, [-6], [6]),
                make_keyframe(60, [6], [-6]),
                make_keyframe(90, [-6], [6]),
                make_keyframe(120, [0])
            ]
        }
    else:
        base_ks["s"] = {
            "a": 1,
            "ix": 6,
            "k": [
                make_keyframe(0, [94, 94, 100], [106, 106, 100]),
                make_keyframe(60, [106, 106, 100], [94, 94, 100]),
                make_keyframe(120, [94, 94, 100])
            ]
        }
        base_ks["r"] = {
            "a": 1,
            "ix": 10,
            "k": [
                make_keyframe(0, [-5], [5]),
                make_keyframe(60, [5], [-5]),
                make_keyframe(120, [-5])
            ]
        }

    return base_ks


async def generate_ai_ks(user_prompt: str) -> dict:
    """Запрашивает у Groq параметры 2D-анимации и валидирует их под стандарт Telegram TGS."""
    p_low = user_prompt.lower()
    if any(w in p_low for w in ["монет", "coin", "flip"]):
        return build_fallback_ks(user_prompt)

    sys_msg = (
        "Ты генератор 2D-анимации для Telegram TGS (Lottie 5.5.2, 60 FPS, 120 кадров от t=0 до t=120, холст 512x512). "
        "Верни ТОЛЬКО JSON с ключами для анимации: "
        "'scale' (список точек [t, sx, sy], базовый масштаб [100, 100], диапазон 70..112), "
        "'pos' (список точек [t, x, y], центр [256, 256], диапазон 200..310), "
        "'rot' (список точек [t, deg], базовый 0), "
        "'opacity' (список точек [t, op], диапазон 20..100). "
        "Первая точка должна быть t=0, последняя t=120 с теми же значениями для бесшовного цикла."
    )

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Создай 2D-анимацию: {user_prompt}"}
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.4,
                response_format={"type": "json_object"}
            ),
            timeout=10.0
        )
        data = json.loads(resp.choices[0].message.content)
        ks = {
            "o": {"a": 0, "k": 100, "ix": 11},
            "r": {"a": 0, "k": 0, "ix": 10},
            "p": {"a": 0, "k": [256, 256, 0], "ix": 2},
            "a": {"a": 0, "k": [256, 256, 0], "ix": 1},
            "s": {"a": 0, "k": [100, 100, 100], "ix": 6}
        }

        if isinstance(data.get("scale"), list) and len(data["scale"]) >= 2:
            pts = data["scale"]
            frames = []
            for idx, pt in enumerate(pts):
                t = int(pt[0])
                s_val = [float(pt[1]), float(pt[2]), 100.0]
                if idx < len(pts) - 1:
                    nxt = pts[idx + 1]
                    frames.append(make_keyframe(t, s_val, [float(nxt[1]), float(nxt[2]), 100.0]))
                else:
                    frames.append(make_keyframe(t, s_val))
            ks["s"] = {"a": 1, "ix": 6, "k": frames}

        if isinstance(data.get("pos"), list) and len(data["pos"]) >= 2:
            pts = data["pos"]
            frames = []
            for idx, pt in enumerate(pts):
                t = int(pt[0])
                p_val = [float(pt[1]), float(pt[2]), 0.0]
                if idx < len(pts) - 1:
                    nxt = pts[idx + 1]
                    frames.append(make_keyframe(t, p_val, [float(nxt[1]), float(nxt[2]), 0.0]))
                else:
                    frames.append(make_keyframe(t, p_val))
            ks["p"] = {"a": 1, "ix": 2, "k": frames}

        if isinstance(data.get("rot"), list) and len(data["rot"]) >= 2:
            pts = data["rot"]
            frames = []
            for idx, pt in enumerate(pts):
                t = int(pt[0])
                r_val = [float(pt[1])]
                if idx < len(pts) - 1:
                    nxt = pts[idx + 1]
                    frames.append(make_keyframe(t, r_val, [float(nxt[1])]))
                else:
                    frames.append(make_keyframe(t, r_val))
            ks["r"] = {"a": 1, "ix": 10, "k": frames}

        if isinstance(data.get("opacity"), list) and len(data["opacity"]) >= 2:
            pts = data["opacity"]
            frames = []
            for idx, pt in enumerate(pts):
                t = int(pt[0])
                o_val = [float(pt[1])]
                if idx < len(pts) - 1:
                    nxt = pts[idx + 1]
                    frames.append(make_keyframe(t, o_val, [float(nxt[1])]))
                else:
                    frames.append(make_keyframe(t, o_val))
            ks["o"] = {"a": 1, "ix": 11, "k": frames}

        return ks
    except Exception as e:
        logging.warning(f"Fallback animation used due to: {e}")
        return build_fallback_ks(user_prompt)


async def build_tgs_file(image_bytes: bytes, prompt: str) -> bytes | None:
    ks_data = await generate_ai_ks(prompt)

    for precision in [2, 1]:
        shapes = await asyncio.to_thread(vectorize_image_to_shapes, image_bytes, precision)
        if not shapes:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "CustomEmojiTGS",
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
                    "bm": 0
                }
            ],
            "markers": []
        }

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        tgs_bytes = gzip.compress(raw_json)

        if len(tgs_bytes) < 63500:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    text = (
        "Привет! Отправь мне картинку (на однотонном или прозрачном фоне) "
        "и в подписи напиши, как её анимировать.\n\n"
        "Примеры анимаций:\n"
        "- Крутится как монетка\n"
        "- Прыгает как желе\n"
        "- Быстро дрожит от злости\n"
        "- Крутится волчком\n"
        "- Плавно пульсирует"
    )
    await message.answer(text)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация"
    status_msg = await message.answer(f"Перевожу в гладкий вектор и делаю анимацию: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Пожалуйста, отправь именно изображение (фото или файл).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)

        tgs_data = await build_tgs_file(img_io.getvalue(), prompt)

        if not tgs_data:
            await status_msg.edit_text(
                "Не удалось вписать вектор в лимит Telegram (64 КБ) — картинка слишком сложная. "
                "Попробуй логотип или рисунок с более простыми формами."
            )
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Гладкий вектор 512x512, анимация: {prompt}."
        )
        await status_msg.delete()

    except Exception as e:
        logging.exception("Error processing image")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}). Попробуй ещё раз.")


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
