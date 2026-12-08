import asyncio
import gzip
import io
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections import deque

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


def remove_solid_background(img: Image.Image, tolerance: int = 35) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    opaque_corners = [c for c in corners if c[3] > 200]
    if not opaque_corners:
        return img

    bg = opaque_corners[0]
    visited = set()
    queue = deque()

    for x in range(w):
        for y in (0, h - 1):
            if (x, y) not in visited:
                visited.add((x, y))
                queue.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if (x, y) not in visited:
                visited.add((x, y))
                queue.append((x, y))

    while queue:
        cx, cy = queue.popleft()
        r, g, b, a = pixels[cx, cy]
        if a == 0 or (abs(r - bg[0]) <= tolerance and abs(g - bg[1]) <= tolerance and abs(b - bg[2]) <= tolerance):
            pixels[cx, cy] = (0, 0, 0, 0)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in visited:
                    visited.add((nx, ny))
                    queue.append((nx, ny))

    return img


def parse_hex_color(hex_str: str):
    if not hex_str:
        return [0.0, 0.0, 0.0, 1.0]
    hex_str = hex_str.strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join([c * 2 for c in hex_str])
    if len(hex_str) >= 6:
        r = int(hex_str[0:2], 16) / 255.0
        g = int(hex_str[2:4], 16) / 255.0
        b = int(hex_str[4:6], 16) / 255.0
        return [round(r, 4), round(g, 4), round(b, 4), 1.0]
    return [0.0, 0.0, 0.0, 1.0]


def svg_path_to_lottie_shapes(d_attr: str):
    tokens = re.findall(r"[MmLlHhVvCcZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d_attr)
    subpaths = []
    curr_v = []
    curr_i = []
    curr_o = []

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = None
    idx = 0

    def is_num(tok):
        try:
            float(tok)
            return True
        except Exception:
            return False

    def close_subpath():
        nonlocal curr_v, curr_i, curr_o
        if len(curr_v) >= 2:
            subpaths.append({"v": curr_v, "i": curr_i, "o": curr_o, "c": True})
        curr_v, curr_i, curr_o = [], [], []

    while idx < len(tokens):
        tok = tokens[idx]
        if not is_num(tok):
            cmd = tok
            idx += 1
            if cmd in ("Z", "z"):
                close_subpath()
            continue

        if cmd in ("M", "m"):
            close_subpath()
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
            idx += 2
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            curr_v.append([round(cx, 2), round(cy, 2)])
            curr_i.append([0.0, 0.0])
            curr_o.append([0.0, 0.0])
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x = float(tokens[idx])
            y = float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            curr_v.append([round(cx, 2), round(cy, 2)])
            curr_i.append([0.0, 0.0])
            curr_o.append([0.0, 0.0])

        elif cmd in ("H", "h"):
            x = float(tokens[idx])
            idx += 1
            if cmd == "h":
                x += cx
            cx = x
            curr_v.append([round(cx, 2), round(cy, 2)])
            curr_i.append([0.0, 0.0])
            curr_o.append([0.0, 0.0])

        elif cmd in ("V", "v"):
            y = float(tokens[idx])
            idx += 1
            if cmd == "v":
                y += cy
            cy = y
            curr_v.append([round(cx, 2), round(cy, 2)])
            curr_i.append([0.0, 0.0])
            curr_o.append([0.0, 0.0])

        elif cmd in ("C", "c"):
            x1 = float(tokens[idx])
            y1 = float(tokens[idx + 1])
            x2 = float(tokens[idx + 2])
            y2 = float(tokens[idx + 3])
            x = float(tokens[idx + 4])
            y = float(tokens[idx + 5])
            idx += 6
            if cmd == "c":
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x += cx
                y += cy
            if curr_o:
                curr_o[-1] = [round(x1 - cx, 2), round(y1 - cy, 2)]
            curr_v.append([round(x, 2), round(y, 2)])
            curr_i.append([round(x2 - x, 2), round(y2 - y, 2)])
            curr_o.append([0.0, 0.0])
            cx, cy = x, y
        else:
            idx += 1

    close_subpath()
    return subpaths


def vectorize_to_lottie_shapes(img: Image.Image, precision: int = 2, filter_speckle: int = 6):
    with tempfile.TemporaryDirectory() as tmpdir:
        in_png = os.path.join(tmpdir, "in.png")
        out_svg = os.path.join(tmpdir, "out.svg")
        img.save(in_png, format="PNG")

        vtracer.convert_image_to_svg_py(
            in_png,
            out_svg,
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

        tree = ET.parse(out_svg)
        root = tree.getroot()

        shapes_list = []
        for elem in root.iter():
            tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if tag != "path":
                continue
            d_attr = elem.attrib.get("d", "")
            fill_attr = elem.attrib.get("fill", "")
            if not d_attr or not fill_attr or fill_attr.lower() == "none":
                continue

            subpaths = svg_path_to_lottie_shapes(d_attr)
            if not subpaths:
                continue

            items = []
            for sp in subpaths:
                items.append({
                    "ty": "sh",
                    "ks": {"a": 0, "k": sp},
                    "closed": True,
                })

            items.append({
                "ty": "fl",
                "c": {"a": 0, "k": parse_hex_color(fill_attr)},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "bm": 0,
            })

            items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            })

            shapes_list.append({
                "ty": "gr",
                "it": items,
                "nm": "ShapeGroup",
                "bm": 0,
            })

        return shapes_list


def fallback_animation(prompt: str) -> dict:
    p = prompt.lower()
    base_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "переворот" in p or "оси" in p:
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 30, "s": [2, 100, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 60, "s": [-100, 100, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 90, "s": [-2, 100, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 120, "s": [100, 100, 100]},
            ],
        }
    elif "прыг" in p or "желе" in p or "подпрыг" in p:
        base_ks["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [256, 280, 0], "i": {"x": 0.4, "y": 1}, "o": {"x": 0.6, "y": 0}},
                {"t": 60, "s": [256, 200, 0], "i": {"x": 0.4, "y": 1}, "o": {"x": 0.6, "y": 0}},
                {"t": 120, "s": [256, 280, 0]},
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [108, 92, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 60, "s": [94, 106, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 120, "s": [108, 92, 100]},
            ],
        }
    elif "дрож" in p or "вибр" in p or "зл" in p:
        frames = []
        for idx, t in enumerate(range(0, 121, 10)):
            dx = 0 if t in (0, 120) else (10 if idx % 2 == 1 else -10)
            rot = 0 if t in (0, 120) else (4 if idx % 2 == 1 else -4)
            kf_p = {"t": t, "s": [256 + dx, 256, 0]}
            if t < 120:
                kf_p["i"] = {"x": 0.5, "y": 1}
                kf_p["o"] = {"x": 0.5, "y": 0}
            frames.append(kf_p)
        base_ks["p"] = {"a": 1, "k": frames}
    elif "оборот" in p or "волч" in p or "360" in p:
        base_ks["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}},
                {"t": 120, "s": [360]},
            ],
        }
    else:
        base_ks["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [95, 95, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 60, "s": [106, 106, 100], "i": {"x": [0.4, 0.4, 0.4], "y": [1, 1, 1]}, "o": {"x": [0.6, 0.6, 0.6], "y": [0, 0, 0]}},
                {"t": 120, "s": [95, 95, 100]},
            ],
        }
        base_ks["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [-5], "i": {"x": [0.4], "y": [1]}, "o": {"x": [0.6], "y": [0]}},
                {"t": 60, "s": [5], "i": {"x": [0.4], "y": [1]}, "o": {"x": [0.6], "y": [0]}},
                {"t": 120, "s": [-5]},
            ],
        }

    return base_ks


def sanitize_keyframes(ks: dict, prompt: str) -> dict:
    if not isinstance(ks, dict):
        return fallback_animation(prompt)

    required = ("o", "r", "p", "a", "s")
    for key in required:
        if key not in ks or not isinstance(ks[key], dict):
            return fallback_animation(prompt)

    ks["a"] = {"a": 0, "k": [256, 256, 0]}

    for key in required:
        prop = ks[key]
        if prop.get("a") == 1 and isinstance(prop.get("k"), list):
            klist = prop["k"]
            for i in range(len(klist) - 1):
                kf = klist[i]
                if not isinstance(kf, dict) or "s" not in kf:
                    return fallback_animation(prompt)
                s_val = kf["s"]
                if isinstance(s_val, list):
                    dim = len(s_val)
                    kf.setdefault("i", {"x": [0.4] * dim, "y": [1] * dim})
                    kf.setdefault("o", {"x": [0.6] * dim, "y": [0] * dim})
                else:
                    kf.setdefault("i", {"x": 0.4, "y": 1})
                    kf.setdefault("o", {"x": 0.6, "y": 0})
            if klist and "i" in klist[-1]:
                klist[-1].pop("i", None)
                klist[-1].pop("o", None)

    return ks


async def get_ai_animation(prompt: str) -> dict:
    p_low = prompt.lower()
    if "монет" in p_low:
        return fallback_animation(prompt)

    sys_parts = [
        "Ты эксперт по Lottie JSON 5.5.2 (Telegram TGS, 60 FPS, кадры от t=0 до t=120).",
        "Верни ТОЛЬКО валидный JSON-объект для свойства ks (Transform) слоя 512x512.",
        "Правила: 1) Цикл (t=0 и t=120 совпадают).",
        "2) Центр p = [256, 256, 0], якорь a = [256, 256, 0], базовый масштаб s = [100, 100, 100].",
        "3) Для монетки меняй X у s от 100 до 2, -100, -2 и обратно до 100.",
        "4) Только ключи o, r, p, a, s без markdown.",
    ]
    system_prompt = " ".join(sys_parts)

    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        raw_content = resp.choices[0].message.content
        parsed = json.loads(raw_content)
        return sanitize_keyframes(parsed, prompt)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return fallback_animation(prompt)


def prepare_and_build_tgs(image_bytes: bytes, ks_data: dict) -> bytes | None:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    img = remove_solid_background(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    for precision, speckle in ((2, 6), (1, 10), (1, 20), (0, 35)):
        shapes = vectorize_to_lottie_shapes(canvas, precision=precision, filter_speckle=speckle)
        if not shapes:
            continue

        lottie_json = {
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

        tgs_bytes = gzip.compress(json.dumps(lottie_json, separators=(",", ":")).encode("utf-8"))
        if len(tgs_bytes) < 63000:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    text = (
        "Привет! Отправь мне картинку (лучше на однотонном фоне или PNG без фона) "
        "и в подписи напиши, как её анимировать.\n"
        "Например: крутится как монетка, прыгает как желе, быстро дрожит"
    )
    await message.answer(text)


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    prompt = message.caption or "плавная пульсация и легкое покачивание"
    status_msg = await message.answer(f"Перевожу в гладкий вектор и создаю анимацию: «{prompt}»...")

    try:
        file_id = None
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

        ks_data = await get_ai_animation(prompt)
        tgs_data = await asyncio.to_thread(prepare_and_build_tgs, img_io.getvalue(), ks_data)

        if not tgs_data:
            await status_msg.edit_text("Не удалось уложить вектор в лимит 64 КБ. Попробуй картинку с более крупными деталями.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt} (вектор 512x512, прозрачный фон)."
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}). Попробуй ещё раз.")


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
