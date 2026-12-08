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
from aiohttp import web, ClientSession
from groq import AsyncGroq
from PIL import Image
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


def is_authorized(user: types.User | None) -> bool:
    return bool(user and user.id in ALLOWED_USERS)


def remove_bg_from_edges(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    if all(c[3] < 20 for c in corners):
        return img

    bg_color = max(set(corners), key=corners.count)
    if bg_color[3] < 20:
        return img

    visited = [[False] * h for _ in range(w)]
    queue = deque()

    def color_match(c1, c2, tol=42):
        if c1[3] < 20:
            return True
        return (abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])) <= tol

    for x in range(w):
        for y in (0, h - 1):
            if not visited[x][y] and color_match(pixels[x, y], bg_color):
                visited[x][y] = True
                queue.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not visited[x][y] and color_match(pixels[x, y], bg_color):
                visited[x][y] = True
                queue.append((x, y))

    while queue:
        cx, cy = queue.popleft()
        pixels[cx, cy] = (0, 0, 0, 0)
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < w and 0 <= ny < h and not visited[nx][ny]:
                if color_match(pixels[nx, ny], bg_color):
                    visited[nx][ny] = True
                    queue.append((nx, ny))

    return img


def hex_to_lottie_rgb(color_str: str) -> list[float]:
    color_str = color_str.strip()
    if color_str.startswith("rgb"):
        nums = [int(n) for n in re.findall(r"\d+", color_str)]
        if len(nums) >= 3:
            return [round(nums[0] / 255.0, 4), round(nums[1] / 255.0, 4), round(nums[2] / 255.0, 4), 1.0]
    if color_str.startswith("#"):
        h = color_str.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) >= 6:
            r = int(h[0:2], 16) / 255.0
            g = int(h[2:4], 16) / 255.0
            b = int(h[4:6], 16) / 255.0
            return [round(r, 4), round(g, 4), round(b, 4), 1.0]
    return [0.0, 0.0, 0.0, 1.0]


def parse_svg_path_to_lottie_shapes(d: str, tx: float = 0.0, ty: float = 0.0) -> list[dict]:
    tokens = re.findall(r"[MmLlHhVvCcZz]|[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []
    cur_x, cur_y = 0.0, 0.0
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
                        "c": closed,
                        "v": [[round(x + tx, 2), round(y + ty, 2)] for x, y in vertices],
                        "i": [[round(ix, 2), round(iy, 2)] for ix, iy in in_tangents],
                        "o": [[round(ox, 2), round(oy, 2)] for ox, oy in out_tangents],
                    }
                }
            })
        vertices = []
        in_tangents = []
        out_tangents = []

    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[MmLlHhVvCcZz]$", t):
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                flush_subpath(True)
                cur_x, cur_y = start_x, start_y
            continue

        if cmd in ("M", "m"):
            if vertices:
                flush_subpath(False)
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "m":
                x += cur_x
                y += cur_y
            cur_x, cur_y = x, y
            start_x, start_y = x, y
            vertices.append([cur_x, cur_y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            cmd = "L" if cmd == "M" else "l"

        elif cmd in ("L", "l"):
            x = float(tokens[i])
            y = float(tokens[i + 1])
            i += 2
            if cmd == "l":
                x += cur_x
                y += cur_y
            cur_x, cur_y = x, y
            vertices.append([cur_x, cur_y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("H", "h"):
            x = float(tokens[i])
            i += 1
            if cmd == "h":
                x += cur_x
            cur_x = x
            vertices.append([cur_x, cur_y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("V", "v"):
            y = float(tokens[i])
            i += 1
            if cmd == "v":
                y += cur_y
            cur_y = y
            vertices.append([cur_x, cur_y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])

        elif cmd in ("C", "c"):
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
            x, y = float(tokens[i + 4]), float(tokens[i + 5])
            i += 6
            if cmd == "c":
                x1 += cur_x
                y1 += cur_y
                x2 += cur_x
                y2 += cur_y
                x += cur_x
                y += cur_y
            if not vertices:
                vertices.append([cur_x, cur_y])
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            out_tangents[-1] = [x1 - cur_x, y1 - cur_y]
            vertices.append([x, y])
            in_tangents.append([x2 - x, y2 - y])
            out_tangents.append([0.0, 0.0])
            cur_x, cur_y = x, y
        else:
            i += 1

    if vertices:
        flush_subpath(False)

    return shapes


def run_vtracer_on_png(png_path: str, svg_path: str, path_precision: int, filter_speckle: int):
    if hasattr(vtracer, "convert_file"):
        vtracer.convert_file(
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
            path_precision=path_precision,
        )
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
            path_precision=path_precision,
        )


def vectorize_image_to_lottie_groups(image_bytes: bytes, path_precision: int = 2, filter_speckle: int = 6) -> list[dict]:
    img = Image.open(io.BytesIO(image_bytes))
    img = remove_bg_from_edges(img)

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)

    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "input.png")
        svg_path = os.path.join(tmpdir, "output.svg")
        canvas.save(png_path, format="PNG")
        run_vtracer_on_png(png_path, svg_path, path_precision, filter_speckle)

        tree = ET.parse(svg_path)
        root = tree.getroot()

    groups = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "path":
            continue
        d = elem.attrib.get("d", "")
        fill = elem.attrib.get("fill", "#000000")
        opacity_attr = elem.attrib.get("opacity", elem.attrib.get("fill-opacity", "1"))
        try:
            op_val = float(opacity_attr)
        except ValueError:
            op_val = 1.0

        if not d or fill.lower() == "none" or op_val <= 0.02:
            continue

        tx, ty = 0.0, 0.0
        transform = elem.attrib.get("transform", "")
        m_trans = re.search(r"translate\(\s*([-+\d.eE]+)(?:[\s,]+([-+\d.eE]+))?\s*\)", transform)
        if m_trans:
            tx = float(m_trans.group(1))
            if m_trans.group(2):
                ty = float(m_trans.group(2))

        lottie_shapes = parse_svg_path_to_lottie_shapes(d, tx, ty)
        if not lottie_shapes:
            continue

        rgba = hex_to_lottie_rgb(fill)
        items = list(lottie_shapes)
        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": rgba},
            "o": {"a": 0, "k": round(op_val * 100, 1)},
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


def make_kf(t: int, s: list, e: list | None = None, linear: bool = False) -> dict:
    kf = {"t": t, "s": s}
    if e is not None:
        kf["e"] = e
        if linear:
            kf["i"] = {"x": [1.0] * len(s), "y": [1.0] * len(s)}
            kf["o"] = {"x": [0.0] * len(s), "y": [0.0] * len(s)}
        else:
            kf["i"] = {"x": [0.42] * len(s), "y": [1.0] * len(s)}
            kf["o"] = {"x": [0.58] * len(s), "y": [0.0] * len(s)}
    return kf


def build_preset_ks(prompt: str) -> dict:
    p = prompt.lower()
    base_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if any(w in p for w in ("монет", "верт", "разворот", "перевор", "coin")):
        base_ks["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [100, 100, 100], [5, 100, 100]),
                make_kf(30, [5, 100, 100], [-100, 100, 100]),
                make_kf(60, [-100, 100, 100], [5, 100, 100]),
                make_kf(90, [5, 100, 100], [100, 100, 100]),
                make_kf(120, [100, 100, 100]),
            ],
        }
    elif any(w in p for w in ("волч", "360", "круж", "оборо")):
        base_ks["r"] = {
            "a": 1,
            "k": [
                make_kf(0, [0], [360], linear=True),
                make_kf(120, [360]),
            ],
        }
    elif any(w in p for w in ("прыг", "желе", "скач", "jump")):
        base_ks["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 270, 0], [256, 210, 0]),
                make_kf(50, [256, 210, 0], [256, 275, 0]),
                make_kf(95, [256, 275, 0], [256, 270, 0]),
                make_kf(120, [256, 270, 0]),
            ],
        }
        base_ks["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [106, 92, 100], [92, 108, 100]),
                make_kf(50, [92, 108, 100], [110, 88, 100]),
                make_kf(95, [110, 88, 100], [106, 92, 100]),
                make_kf(120, [106, 92, 100]),
            ],
        }
    elif any(w in p for w in ("дрож", "тряс", "зл", "вибр", "shake")):
        base_ks["p"] = {
            "a": 1,
            "k": [
                make_kf(0, [256, 256, 0], [244, 252, 0]),
                make_kf(20, [244, 252, 0], [268, 260, 0]),
                make_kf(40, [268, 260, 0], [244, 260, 0]),
                make_kf(60, [244, 260, 0], [268, 252, 0]),
                make_kf(80, [268, 252, 0], [248, 256, 0]),
                make_kf(100, [248, 256, 0], [256, 256, 0]),
                make_kf(120, [256, 256, 0]),
            ],
        }
        base_ks["r"] = {
            "a": 1,
            "k": [
                make_kf(0, [0], [-6]),
                make_kf(30, [-6], [6]),
                make_kf(60, [6], [-6]),
                make_kf(90, [-6], [0]),
                make_kf(120, [0]),
            ],
        }
    else:
        base_ks["s"] = {
            "a": 1,
            "k": [
                make_kf(0, [94, 94, 100], [106, 106, 100]),
                make_kf(60, [106, 106, 100], [94, 94, 100]),
                make_kf(120, [94, 94, 100]),
            ],
        }
        base_ks["r"] = {
            "a": 1,
            "k": [
                make_kf(0, [0], [-6]),
                make_kf(30, [-6], [6]),
                make_kf(90, [6], [0]),
                make_kf(120, [0]),
            ],
        }

    return base_ks


def sanitize_ks(ks: dict, fallback_prompt: str) -> dict:
    if not isinstance(ks, dict):
        return build_preset_ks(fallback_prompt)

    clean = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    for prop in ("o", "r", "p", "s"):
        val = ks.get(prop)
        if not isinstance(val, dict):
            continue
        if val.get("a") == 0 and "k" in val:
            k = val["k"]
            if prop in ("p", "s") and isinstance(k, list):
                if len(k) == 2:
                    k = [k[0], k[1], 0 if prop == "p" else 100]
                clean[prop] = {"a": 0, "k": k[:3]}
            elif prop in ("o", "r") and isinstance(k, (int, float)):
                clean[prop] = {"a": 0, "k": k}
        elif val.get("a") == 1 and isinstance(val.get("k"), list) and len(val["k"]) >= 2:
            raw_kfs = val["k"]
            fixed_kfs = []
            for item in raw_kfs:
                if not isinstance(item, dict) or "t" not in item or "s" not in item:
                    continue
                s_val = item["s"]
                if not isinstance(s_val, list):
                    s_val = [s_val]
                if prop in ("p", "s") and len(s_val) == 2:
                    s_val = [s_val[0], s_val[1], 0 if prop == "p" else 100]
                fixed_kfs.append({"t": int(item["t"]), "s": s_val})

            if len(fixed_kfs) >= 2:
                if fixed_kfs[0]["t"] != 0:
                    fixed_kfs[0]["t"] = 0
                if fixed_kfs[-1]["t"] != 120:
                    fixed_kfs.append({"t": 120, "s": list(fixed_kfs[0]["s"])})
                else:
                    fixed_kfs[-1]["s"] = list(fixed_kfs[0]["s"])

                final_kfs = []
                for idx in range(len(fixed_kfs)):
                    cur = fixed_kfs[idx]
                    if idx < len(fixed_kfs) - 1:
                        nxt = fixed_kfs[idx + 1]
                        final_kfs.append(make_kf(cur["t"], cur["s"], nxt["s"]))
                    else:
                        final_kfs.append(make_kf(cur["t"], cur["s"]))
                clean[prop] = {"a": 1, "k": final_kfs}

    return clean


async def generate_lottie_keyframes(user_prompt: str) -> dict:
    if not GROQ_API_KEY:
        return build_preset_ks(user_prompt)

    system_parts = [
        "Ты создаешь 2D-анимацию для Telegram TGS (Lottie 5.5.2, 60 FPS, кадры t от 0 до 120).",
        "Верни ТОЛЬКО чистый JSON-объект для блока ks с ключами o, r, p, a, s.",
        "Правила: 3D-слои запрещены. Анимация зациклена (t=0 и t=120 совпадают).",
        "Центр холста: p = [256, 256, 0], якорь a = [256, 256, 0], базовый масштаб s = [100, 100, 100].",
        "Если просят крутиться как монетка — меняй ширину s[0] от 100 до 5, затем до -100, обратно до 5 и 100.",
        "Если просят прыгать — меняй p[1] и слегка сжимай s по вертикали. Не выходи за пределы холста.",
    ]
    system_prompt = " ".join(system_parts)

    try:
        chat_completion = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Сделай 2D-анимацию: {user_prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        raw_ks = json.loads(chat_completion.choices[0].message.content)
        return sanitize_ks(raw_ks, user_prompt)
    except Exception as e:
        logging.warning(f"Groq fallback used: {e}")
        return build_preset_ks(user_prompt)


async def build_tgs_from_image(image_bytes: bytes, prompt: str) -> bytes | None:
    ks_data = await generate_lottie_keyframes(prompt)

    for precision, speckle in ((2, 6), (1, 10), (1, 18), (0, 28)):
        groups = await asyncio.to_thread(
            vectorize_image_to_lottie_groups, image_bytes, precision, speckle
        )
        if not groups:
            return None

        lottie_json = {
            "tgs": 1,
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji",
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
        if len(tgs_bytes) < 63000:
            return tgs_bytes

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_authorized(message.from_user):
        return
    await message.answer(
        "Привет! Бот работает в приватном режиме только для тебя. "
        "Отправь картинку (на однотонном фоне или PNG без фона) и в подписи напиши 2D-анимацию. "
        "Примеры: крутится как монетка, прыгает как желе, быстро дрожит, крутится волчком."
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if not is_authorized(message.from_user):
        return

    prompt = message.caption or "плавная пульсация и легкое покачивание"
    status_msg = await message.answer(f"Делаю вектор и анимацию: «{prompt}»...")

    try:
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

        tgs_data = await build_tgs_from_image(img_io.getvalue(), prompt)

        if not tgs_data:
            await status_msg.edit_text("Не удалось уместить вектор в лимит 64 КБ. Попробуй картинку с более крупными деталями.")
            return

        result_file = types.BufferedInputFile(tgs_data, filename="emoji_512.tgs")
        await message.answer_document(
            result_file,
            caption=f"Готово! Анимация: {prompt} (512x512, вектор TGS)."
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}). Попробуй ещё раз.")


@dp.message()
async def ignore_unauthorized(message: types.Message):
    if not is_authorized(message.from_user):
        return
    await message.answer("Отправь картинку с подписью (описанием анимации), чтобы создать .tgs эмодзи.")


async def health_check(request):
    return web.Response(text="Bot is running 24/7!")


async def keep_alive_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL, timeout=10) as resp:
                        logging.info(f"Self-ping status: {resp.status}")
            except Exception as e:
                logging.debug(f"Self-ping skipped: {e}")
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
