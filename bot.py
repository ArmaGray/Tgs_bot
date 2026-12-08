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
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

ALLOWED_USERS = {473133388, 6829293240}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


def is_allowed(user_id: int | None) -> bool:
    return user_id in ALLOWED_USERS


def remove_outer_background(img: Image.Image) -> Image.Image:
    """Универсально удаляет внешний однотонный или прозрачный фон с краев любой картинки (flood-fill)."""
    img = img.convert("RGBA")
    w, h = img.size
    pixels = img.load()

    # Проверяем, есть ли уже достаточная прозрачность
    transparent_border = 0
    border_total = 0
    for x in range(w):
        for y in (0, h - 1):
            border_total += 1
            if pixels[x, y][3] < 30:
                transparent_border += 1
    for y in range(h):
        for x in (0, w - 1):
            border_total += 1
            if pixels[x, y][3] < 30:
                transparent_border += 1

    # Если фон еще не прозрачный, определяем цвет по углам и делаем заливку снаружи внутрь
    if transparent_border < border_total * 0.4:
        corners = [
            pixels[0, 0],
            pixels[w - 1, 0],
            pixels[0, h - 1],
            pixels[w - 1, h - 1],
        ]
        # Выбираем самый частый цвет среди углов
        bg_color = max(set(corners), key=corners.count)

        def color_dist(c1, c2):
            return abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])

        visited = bytearray(w * h)
        stack = []
        for x in range(w):
            stack.append((x, 0))
            stack.append((x, h - 1))
        for y in range(h):
            stack.append((0, y))
            stack.append((w - 1, y))

        tolerance = 55
        while stack:
            cx, cy = stack.pop()
            idx = cy * w + cx
            if visited[idx]:
                continue
            visited[idx] = 1
            curr = pixels[cx, cy]
            if curr[3] < 30 or color_dist(curr, bg_color) <= tolerance:
                pixels[cx, cy] = (0, 0, 0, 0)
                if cx > 0:
                    stack.append((cx - 1, cy))
                if cx < w - 1:
                    stack.append((cx + 1, cy))
                if cy > 0:
                    stack.append((cx, cy - 1))
                if cy < h - 1:
                    stack.append((cx, cy + 1))

    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.thumbnail((440, 440), Image.Resampling.LANCZOS)
    offset = ((512 - img.width) // 2, (512 - img.height) // 2)
    canvas.paste(img, offset)
    return canvas


def parse_svg_path_to_lottie(d: str, tx: float = 0.0, ty: float = 0.0) -> list[dict]:
    """Конвертирует SVG path (M, L, H, V, C, Q, Z в абсолютных и относительных координатах) в контуры Lottie."""
    tokens = re.findall(r"[MmLlHhVvCcQqZz]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    shapes = []
    vertices = []
    in_tangents = []
    out_tangents = []

    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0
    cmd = ""
    i = 0

    def finalize_subpath(closed: bool):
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
        vertices.append([round(x + tx, 2), round(y + ty, 2)])
        in_tangents.append([0.0, 0.0])
        out_tangents.append([0.0, 0.0])

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                finalize_subpath(True)
                cx, cy = sx, sy
            continue

        if cmd == "M":
            finalize_subpath(False)
            cx, cy = float(tokens[i]), float(tokens[i + 1])
            sx, sy = cx, cy
            add_point(cx, cy)
            i += 2
            cmd = "L"
        elif cmd == "m":
            finalize_subpath(False)
            cx += float(tokens[i])
            cy += float(tokens[i + 1])
            sx, sy = cx, cy
            add_point(cx, cy)
            i += 2
            cmd = "l"
        elif cmd == "L":
            cx, cy = float(tokens[i]), float(tokens[i + 1])
            add_point(cx, cy)
            i += 2
        elif cmd == "l":
            cx += float(tokens[i])
            cy += float(tokens[i + 1])
            add_point(cx, cy)
            i += 2
        elif cmd == "H":
            cx = float(tokens[i])
            add_point(cx, cy)
            i += 1
        elif cmd == "h":
            cx += float(tokens[i])
            add_point(cx, cy)
            i += 1
        elif cmd == "V":
            cy = float(tokens[i])
            add_point(cx, cy)
            i += 1
        elif cmd == "v":
            cy += float(tokens[i])
            add_point(cx, cy)
            i += 1
        elif cmd == "C":
            x1, y1 = float(tokens[i]), float(tokens[i + 1])
            x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
            x, y = float(tokens[i + 4]), float(tokens[i + 5])
            if not vertices:
                add_point(cx, cy)
            out_tangents[-1] = [round(x1 - cx, 2), round(y1 - cy, 2)]
            vertices.append([round(x + tx, 2), round(y + ty, 2)])
            in_tangents.append([round(x2 - x, 2), round(y2 - y, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            i += 6
        elif cmd == "c":
            x1, y1 = cx + float(tokens[i]), cy + float(tokens[i + 1])
            x2, y2 = cx + float(tokens[i + 2]), cy + float(tokens[i + 3])
            x, y = cx + float(tokens[i + 4]), cy + float(tokens[i + 5])
            if not vertices:
                add_point(cx, cy)
            out_tangents[-1] = [round(x1 - cx, 2), round(y1 - cy, 2)]
            vertices.append([round(x + tx, 2), round(y + ty, 2)])
            in_tangents.append([round(x2 - x, 2), round(y2 - y, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            i += 6
        elif cmd == "Q":
            qx, qy = float(tokens[i]), float(tokens[i + 1])
            x, y = float(tokens[i + 2]), float(tokens[i + 3])
            c1x = cx + (2.0 / 3.0) * (qx - cx)
            c1y = cy + (2.0 / 3.0) * (qy - cy)
            c2x = x + (2.0 / 3.0) * (qx - x)
            c2y = y + (2.0 / 3.0) * (qy - y)
            if not vertices:
                add_point(cx, cy)
            out_tangents[-1] = [round(c1x - cx, 2), round(c1y - cy, 2)]
            vertices.append([round(x + tx, 2), round(y + ty, 2)])
            in_tangents.append([round(c2x - x, 2), round(c2y - y, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            i += 4
        elif cmd == "q":
            qx, qy = cx + float(tokens[i]), cy + float(tokens[i + 1])
            x, y = cx + float(tokens[i + 2]), cy + float(tokens[i + 3])
            c1x = cx + (2.0 / 3.0) * (qx - cx)
            c1y = cy + (2.0 / 3.0) * (qy - cy)
            c2x = x + (2.0 / 3.0) * (qx - x)
            c2y = y + (2.0 / 3.0) * (qy - y)
            if not vertices:
                add_point(cx, cy)
            out_tangents[-1] = [round(c1x - cx, 2), round(c1y - cy, 2)]
            vertices.append([round(x + tx, 2), round(y + ty, 2)])
            in_tangents.append([round(c2x - x, 2), round(c2y - y, 2)])
            out_tangents.append([0.0, 0.0])
            cx, cy = x, y
            i += 4
        else:
            i += 1

    finalize_subpath(False)
    return shapes


def parse_color(fill_str: str) -> list[float] | None:
    if not fill_str or fill_str == "none":
        return None
    fill_str = fill_str.strip()
    if fill_str.startswith("#"):
        hex_val = fill_str.lstrip("#")
        if len(hex_val) == 3:
            hex_val = "".join(c * 2 for c in hex_val)
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 3), round(g, 3), round(b, 3), 1.0]
    if fill_str.startswith("rgb"):
        nums = [float(n) for n in re.findall(r"[\d.]+", fill_str)]
        if len(nums) >= 3:
            return [round(nums[0] / 255.0, 3), round(nums[1] / 255.0, 3), round(nums[2] / 255.0, 3), 1.0]
    return None


def extract_translate(transform_str: str | None) -> tuple[float, float]:
    if not transform_str:
        return 0.0, 0.0
    m = re.search(r"translate\(([^)]+)\)", transform_str)
    if not m:
        return 0.0, 0.0
    parts = [float(x) for x in re.findall(r"[-+]?(?:\d*\.\d+|\d+)", m.group(1))]
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return parts[0], 0.0
    return 0.0, 0.0


def run_vtracer_universal(png_path: str, svg_path: str, precision: int):
    """Универсальный вызов vtracer без жесткой привязки к аргументам Config."""
    if hasattr(vtracer, "Config"):
        cfg = vtracer.Config()
        # Безопасно устанавливаем только те атрибуты, которые реально существуют в текущей версии
        attrs = {
            "color_mode": "color",
            "colormode": "color",
            "hierarchical": "stacked",
            "mode": "spline",
            "filter_speckle": 4,
            "color_precision": 6,
            "layer_difference": 16,
            "corner_threshold": 60,
            "length_threshold": 4.0,
            "max_iterations": 10,
            "splice_threshold": 45,
            "path_precision": precision,
        }
        for k, v in attrs.items():
            if hasattr(cfg, k):
                try:
                    setattr(cfg, k, v)
                except Exception:
                    pass
        cfg.convert_file(png_path, svg_path)
    elif hasattr(vtracer, "convert_image_to_svg_py"):
        vtracer.convert_image_to_svg_py(
            png_path,
            svg_path,
            colormode="color",
            hierarchical="stacked",
            mode="spline",
            path_precision=precision,
        )
    else:
        vtracer.convert_file(png_path, svg_path)


def vectorize_to_lottie_groups(canvas: Image.Image, precision: int = 3) -> list[dict]:
    """Трассирует PNG в гладкие кривые Безье и сохраняет правильный порядок слоев (задний фон снизу, детали сверху)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        png_path = os.path.join(tmpdir, "input.png")
        svg_path = os.path.join(tmpdir, "output.svg")
        canvas.save(png_path, format="PNG")

        run_vtracer_universal(png_path, svg_path, precision)

        tree = ET.parse(svg_path)
        root = tree.getroot()

        groups = []

        def walk_elements(elem, parent_tx: float = 0.0, parent_ty: float = 0.0):
            tx, ty = extract_translate(elem.attrib.get("transform"))
            cur_tx = parent_tx + tx
            cur_ty = parent_ty + ty

            tag = elem.tag.split("}")[-1]
            if tag == "path":
                d = elem.attrib.get("d", "")
                fill_attr = elem.attrib.get("fill")
                if not fill_attr and "style" in elem.attrib:
                    m = re.search(r"fill:\s*([^;]+)", elem.attrib["style"])
                    if m:
                        fill_attr = m.group(1)

                rgba = parse_color(fill_attr)
                if d and rgba:
                    shapes = parse_svg_path_to_lottie(d, cur_tx, cur_ty)
                    if shapes:
                        items = list(shapes)
                        items.append({
                            "ty": "fl",
                            "c": {"a": 0, "k": rgba},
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

            for child in elem:
                walk_elements(child, cur_tx, cur_ty)

        walk_elements(root)

        # В Lottie первый элемент массива рисуется поверх последующих.
        # Разворачиваем массив, чтобы нижние слои SVG оставались на заднем плане, а текст и детали — поверх них!
        groups.reverse()
        return groups


def make_smooth_keyframe(t: int, start_val: list, end_val: list | None = None, hold: bool = False) -> dict:
    """Создает ключевой кадр с плавной кубической интерполяцией Безье (ease-in-out) для 60 FPS."""
    if hold or end_val is None:
        return {"t": t, "s": start_val}
    dim = len(start_val)
    return {
        "t": t,
        "s": start_val,
        "e": end_val,
        "i": {"x": [0.42] * dim, "y": [1.0] * dim},
        "o": {"x": [0.58] * dim, "y": [0.0] * dim},
    }


def build_smooth_keyframes_from_sequence(points: list[tuple[int, list]]) -> list[dict]:
    """Собирает плавную зацикленную цепочку ключевых кадров с кривыми Безье."""
    result = []
    for idx in range(len(points) - 1):
        t_curr, val_curr = points[idx]
        _, val_next = points[idx + 1]
        result.append(make_smooth_keyframe(t_curr, val_curr, val_next))
    t_last, val_last = points[-1]
    result.append(make_smooth_keyframe(t_last, val_last, hold=True))
    return result


def get_builtin_animation(prompt: str) -> dict:
    """Набор сверхплавных 60 FPS зацикленных 2D-анимаций на любой запрос."""
    p = prompt.lower()

    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    # 1. Вращение как монетка (псевдо-3D вокруг вертикальной оси, плавно на 60 FPS)
    if any(w in p for w in ("монет", "coin", "оси", "переворот", "flip")):
        base["s"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [100, 100, 100]),
                (30, [4, 100, 100]),
                (60, [-100, 100, 100]),
                (90, [-4, 100, 100]),
                (120, [100, 100, 100]),
            ]),
        }
        return base

    # 2. Прыжки с мягким эффектом желе (squash & stretch)
    if any(w in p for w in ("прыг", "скач", "jump", "желе", "bounce")):
        base["p"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [256, 276, 0]),
                (20, [256, 282, 0]),
                (60, [256, 212, 0]),
                (100, [256, 282, 0]),
                (120, [256, 276, 0]),
            ]),
        }
        base["s"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [100, 100, 100]),
                (20, [110, 88, 100]),
                (60, [93, 108, 100]),
                (100, [110, 88, 100]),
                (120, [100, 100, 100]),
            ]),
        }
        return base

    # 3. Дрожь / вибрация / злость
    if any(w in p for w in ("дрож", "тряс", "зл", "вибр", "shake")):
        base["p"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [256, 256, 0]),
                (15, [246, 254, 0]),
                (30, [266, 258, 0]),
                (45, [246, 258, 0]),
                (60, [266, 254, 0]),
                (75, [248, 256, 0]),
                (90, [264, 256, 0]),
                (105, [250, 256, 0]),
                (120, [256, 256, 0]),
            ]),
        }
        base["r"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [0]),
                (30, [-5]),
                (60, [5]),
                (90, [-4]),
                (120, [0]),
            ]),
        }
        return base

    # 4. Вращение волчком на 360 градусов
    if any(w in p for w in ("крут", "вращ", "оборот", "spin", "волч")):
        base["r"] = {
            "a": 1,
            "k": build_smooth_keyframes_from_sequence([
                (0, [0]),
                (120, [360]),
            ]),
        }
        return base

    # 5. Плавное парение и качание (по умолчанию)
    base["p"] = {
        "a": 1,
        "k": build_smooth_keyframes_from_sequence([
            (0, [256, 264, 0]),
            (60, [256, 244, 0]),
            (120, [256, 264, 0]),
        ]),
    }
    base["r"] = {
        "a": 1,
        "k": build_smooth_keyframes_from_sequence([
            (0, [-4]),
            (60, [4]),
            (120, [-4]),
        ]),
    }
    base["s"] = {
        "a": 1,
        "k": build_smooth_keyframes_from_sequence([
            (0, [96, 96, 100]),
            (60, [103, 103, 100]),
            (120, [96, 96, 100]),
        ]),
    }
    return base


async def generate_smooth_ks(prompt: str) -> dict:
    """Запрашивает у Groq ключевые точки и превращает их в плавную 60 FPS анимацию с кривыми Безье."""
    if not GROQ_API_KEY:
        return get_builtin_animation(prompt)

    sys_msg = (
        "Ты генератор 2D-анимаций для Telegram Lottie (512x512, 60 FPS, 120 кадров от 0 до 120). "
        "Верни ТОЛЬКО чистый JSON с ключами keyframes (список из 3-6 кадров, первый t=0, последний t=120, значения t=0 и t=120 обязаны совпадать). "
        "Каждый кадр: {'t': int, 'p': [x, y], 's': [sx, sy], 'r': deg, 'o': opacity}. "
        "Центр p=[256, 256], базовый масштаб s=[100, 100], угол r=0, прозрачность o=100. "
        "Для эффекта монетки меняй sx от 100 до 4, затем до -100, затем -4 и 100. "
        "Не выводи ничего кроме JSON."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Сделай плавную анимацию: {prompt}"},
                ],
                model="llama-3.3-70b-versatile",
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)
        frames = data.get("keyframes", [])
        if len(frames) < 2:
            return get_builtin_animation(prompt)

        p_seq, s_seq, r_seq, o_seq = [], [], [], []
        for f in frames:
            t = int(max(0, min(120, f.get("t", 0))))
            p = f.get("p", [256, 256])
            s = f.get("s", [100, 100])
            r = float(f.get("r", 0))
            o = float(f.get("o", 100))
            p_seq.append((t, [float(p[0]), float(p[1]), 0.0]))
            s_seq.append((t, [float(s[0]), float(s[1]), 100.0]))
            r_seq.append((t, [r]))
            o_seq.append((t, [o]))

        # Гарантируем идеальное зацикливание на 120 кадре
        p_seq[-1] = (120, p_seq[0][1])
        s_seq[-1] = (120, s_seq[0][1])
        r_seq[-1] = (120, r_seq[0][1])
        o_seq[-1] = (120, o_seq[0][1])

        return {
            "o": {"a": 1, "k": build_smooth_keyframes_from_sequence(o_seq)},
            "r": {"a": 1, "k": build_smooth_keyframes_from_sequence(r_seq)},
            "p": {"a": 1, "k": build_smooth_keyframes_from_sequence(p_seq)},
            "a": {"a": 0, "k": [256, 256, 0]},
            "s": {"a": 1, "k": build_smooth_keyframes_from_sequence(s_seq)},
        }
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
        return get_builtin_animation(prompt)


def build_tgs_bytes(canvas: Image.Image, ks_data: dict) -> bytes | None:
    """Собирает валидный .tgs 512x512 60 FPS, автоматически подбирая точность вектора под лимит 64 КБ."""
    for precision in (3, 2, 1):
        groups = vectorize_to_lottie_groups(canvas, precision=precision)
        if not groups:
            continue

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "SmoothVectorEmoji",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "VectorContent",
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

        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw_json, compresslevel=9)
        if len(compressed) < 63000:
            return compressed

    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    await message.answer(
        "Привет! Отправь мне любую картинку (логотип, арт, иконку или стикер), а в подписи напиши, как её анимировать.\n\n"
        "Примеры подписи:\n"
        "• Крутится как монетка\n"
        "• Прыгает как желе\n"
        "• Дрожит от злости\n"
        "• Крутится волчком\n"
        "• Плавно парит и качается"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    prompt = (message.caption or "плавно парит и качается").strip()
    status_msg = await message.answer(f"⏳ Создаю плавный 60 FPS вектор: «{prompt}»...")

    try:
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
            file_id = message.document.file_id
        else:
            await status_msg.edit_text("Отправь, пожалуйста, картинку (фото или файлом).")
            return

        file = await bot.get_file(file_id)
        img_io = io.BytesIO()
        await bot.download_file(file.file_path, img_io)
        img = Image.open(img_io)

        canvas = await asyncio.to_thread(remove_outer_background, img)
        ks_data = await generate_smooth_ks(prompt)
        tgs_bytes = await asyncio.to_thread(build_tgs_bytes, canvas, ks_data)

        if not tgs_bytes:
            await status_msg.edit_text("Картинка слишком сложная для векторного лимита 64 КБ. Попробуй изображение с меньшим количеством мелких деталей.")
            return

        out_file = types.BufferedInputFile(tgs_bytes, filename="emoji_512_60fps.tgs")
        await message.answer_document(
            out_file,
            caption=f"✅ Готово! 512×512, 60 FPS, чистый вектор.\nАнимация: {prompt}"
        )
        await status_msg.delete()
    except Exception as e:
        logging.exception("Processing error")
        await status_msg.edit_text(f"Ошибка при обработке ({type(e).__name__}: {e}). Попробуй ещё раз.")


async def health_check(request):
    return web.Response(text="Bot is running 24/7!")


async def keep_alive_loop():
    """Фоновый само-пинг каждые 10 минут для стабильной работы 24/7."""
    import aiohttp
    while True:
        await asyncio.sleep(600)
        if RENDER_EXTERNAL_URL:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(RENDER_EXTERNAL_URL) as resp:
                        logging.info(f"Keep-alive ping: {resp.status}")
            except Exception as e:
                logging.warning(f"Keep-alive failed: {e}")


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
