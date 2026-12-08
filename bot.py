import os
import io
import re
import json
import gzip
import logging
import numpy as np
import cv2
from PIL import Image
from svgpathtools import svgstr2paths, CubicBezier, QuadraticBezier, Line, Arc
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

ANIMATION_PRESETS = {
    "pulse": "Пульсация",
    "bounce": "Прыжок",
    "wobble": "Покачивание",
    "float": "Парение",
    "spin": "Вращение",
}

user_settings = {}


def get_user_config(user_id: int) -> dict:
    if user_id not in user_settings:
        user_settings[user_id] = {
            "anim": "pulse",
            "colors": 10,
            "is_emoji": False,
        }
    return user_settings[user_id]


def parse_svg_color(color_str: str):
    """Преобразует HEX или rgb() цвет из SVG в нормализованный [r, g, b, 1]."""
    if not color_str:
        return [0.0, 0.0, 0.0, 1]
    c = color_str.strip().lower()
    if c in ("none", "transparent"):
        return None
    if c.startswith("#"):
        hex_val = c.lstrip("#")
        if len(hex_val) == 3:
            hex_val = "".join(ch * 2 for ch in hex_val)
        if len(hex_val) >= 6:
            r = int(hex_val[0:2], 16) / 255.0
            g = int(hex_val[2:4], 16) / 255.0
            b = int(hex_val[4:6], 16) / 255.0
            return [round(r, 4), round(g, 4), round(b, 4), 1]
    rgb_match = re.match(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", c)
    if rgb_match:
        r, g, b = [int(x) / 255.0 for x in rgb_match.groups()]
        return [round(r, 4), round(g, 4), round(b, 4), 1]
    named = {
        "black": [0.0, 0.0, 0.0, 1],
        "white": [1.0, 1.0, 1.0, 1],
        "red": [1.0, 0.0, 0.0, 1],
        "green": [0.0, 0.5, 0.0, 1],
        "blue": [0.0, 0.0, 1.0, 1],
        "yellow": [1.0, 1.0, 0.0, 1],
    }
    return named.get(c, [0.1, 0.1, 0.1, 1])


def extract_attr_from_svg_dict(attr: dict, key: str):
    """Извлекает атрибут напрямую или из inline style='...'."""
    if key in attr and attr[key]:
        return attr[key]
    style = attr.get("style", "")
    for part in style.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            if k.strip() == key:
                return v.strip()
    return None


def svg_to_lottie_shapes(svg_text: str, canvas_size: int = 512) -> list:
    """Напрямую конвертирует векторные пути SVG в фигуры Lottie без растеризации."""
    paths, attributes = svgstr2paths(svg_text)
    if not paths:
        return []

    min_x, max_x, min_y, max_y = float("inf"), float("-inf"), float("inf"), float("-inf")
    valid_items = []

    for path, attr in zip(paths, attributes):
        if len(path) == 0:
            continue
        fill_raw = extract_attr_from_svg_dict(attr, "fill")
        stroke_raw = extract_attr_from_svg_dict(attr, "stroke")
        fill_rgba = parse_svg_color(fill_raw) if fill_raw is not None else [0.0, 0.0, 0.0, 1]
        stroke_rgba = parse_svg_color(stroke_raw) if stroke_raw else None

        if fill_rgba is None and stroke_rgba is None:
            continue

        try:
            xmin, xmax, ymin, ymax = path.bbox()
            min_x = min(min_x, xmin)
            max_x = max(max_x, xmax)
            min_y = min(min_y, ymin)
            max_y = max(max_y, ymax)
            valid_items.append((path, attr, fill_rgba, stroke_rgba))
        except Exception:
            continue

    if not valid_items or min_x == float("inf"):
        return []

    src_w = max(1e-3, max_x - min_x)
    src_h = max(1e-3, max_y - min_y)
    padding = canvas_size * 0.08
    target_max = canvas_size - padding * 2
    scale = min(target_max / src_w, target_max / src_h)

    offset_x = (canvas_size - src_w * scale) / 2.0 - min_x * scale
    offset_y = (canvas_size - src_h * scale) / 2.0 - min_y * scale

    def tr_pt(z: complex):
        return [
            round(z.real * scale + offset_x, 2),
            round(z.imag * scale + offset_y, 2),
        ]

    lottie_shapes = []

    for path, attr, fill_rgba, stroke_rgba in valid_items:
        subpaths = path.continuous_subpaths()
        group_items = []

        for sp in subpaths:
            if len(sp) == 0:
                continue
            v_list = []
            i_list = []
            o_list = []

            is_closed = sp.isclosed()

            for seg in sp:
                if isinstance(seg, CubicBezier):
                    p0, c1, c2, p1 = seg.start, seg.control1, seg.control2, seg.end
                elif isinstance(seg, QuadraticBezier):
                    p0, q1, p1 = seg.start, seg.control, seg.end
                    c1 = p0 + (2.0 / 3.0) * (q1 - p0)
                    c2 = p1 + (2.0 / 3.0) * (q1 - p1)
                elif isinstance(seg, Line):
                    p0, p1 = seg.start, seg.end
                    c1, c2 = p0, p1
                elif isinstance(seg, Arc):
                    cubics = seg.as_cubic_curves()
                    for c_seg in cubics:
                        cp0, cc1, cc2, cp1 = c_seg.start, c_seg.control1, c_seg.control2, c_seg.end
                        vp0 = tr_pt(cp0)
                        vc1 = tr_pt(cc1)
                        vc2 = tr_pt(cc2)
                        vp1 = tr_pt(cp1)
                        if not v_list:
                            v_list.append(vp0)
                            i_list.append([0, 0])
                            o_list.append([round(vc1[0] - vp0[0], 2), round(vc1[1] - vp0[1], 2)])
                        else:
                            o_list[-1] = [round(vc1[0] - v_list[-1][0], 2), round(vc1[1] - v_list[-1][1], 2)]
                        v_list.append(vp1)
                        i_list.append([round(vc2[0] - vp1[0], 2), round(vc2[1] - vp1[1], 2)])
                        o_list.append([0, 0])
                    continue
                else:
                    continue

                vp0 = tr_pt(p0)
                vc1 = tr_pt(c1)
                vc2 = tr_pt(c2)
                vp1 = tr_pt(p1)

                if not v_list:
                    v_list.append(vp0)
                    i_list.append([0, 0])
                    o_list.append([round(vc1[0] - vp0[0], 2), round(vc1[1] - vp0[1], 2)])
                else:
                    o_list[-1] = [round(vc1[0] - v_list[-1][0], 2), round(vc1[1] - v_list[-1][1], 2)]

                v_list.append(vp1)
                i_list.append([round(vc2[0] - vp1[0], 2), round(vc2[1] - vp1[1], 2)])
                o_list.append([0, 0])

            if is_closed and len(v_list) > 1:
                i_list[0] = i_list[-1]
                v_list.pop()
                i_list.pop()
                o_list.pop()

            if len(v_list) < 2:
                continue

            group_items.append(
                {
                    "ty": "sh",
                    "ks": {
                        "a": 0,
                        "k": {
                            "c": is_closed,
                            "v": v_list,
                            "i": i_list,
                            "o": o_list,
                        },
                    },
                    "nm": "SVGPath",
                }
            )

        if not group_items:
            continue

        if len(group_items) > 1:
            group_items.append({"ty": "mm", "mm": 1, "nm": "MergePaths"})

        if stroke_rgba is not None:
            sw_raw = extract_attr_from_svg_dict(attr, "stroke-width")
            try:
                sw = float(re.sub(r"[^\d.]", "", sw_raw)) * scale if sw_raw else max(1.5, 2.0 * scale)
            except ValueError:
                sw = 2.0
            group_items.append(
                {
                    "ty": "st",
                    "c": {"a": 0, "k": stroke_rgba},
                    "o": {"a": 0, "k": 100},
                    "w": {"a": 0, "k": round(sw, 2)},
                    "lc": 2,
                    "lj": 2,
                    "nm": "Stroke",
                }
            )

        if fill_rgba is not None:
            group_items.append(
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": fill_rgba},
                    "o": {"a": 0, "k": 100},
                    "r": 2,
                    "nm": "Fill",
                }
            )

        group_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )

        lottie_shapes.append({"ty": "gr", "it": group_items, "nm": "SVGGroup"})

    return lottie_shapes


def smooth_mask(mask: np.ndarray, scale: int = 3, blur_ksize: int = 7) -> np.ndarray:
    """Апскейл + размытие + пороговая бинаризация для устранения пиксельной лесенки."""
    h, w = mask.shape
    up = cv2.resize(mask, (w * scale, h * scale), interpolation=cv2.INTER_CUBIC)
    k = blur_ksize if blur_ksize % 2 == 1 else blur_ksize + 1
    blurred = cv2.GaussianBlur(up, (k, k), 0)
    _, clean = cv2.threshold(blurred, 127, 255, cv2.THRESH_BINARY)
    return clean


def points_to_smooth_bezier(pts: np.ndarray, smoothness: float = 0.25):
    """Преобразует замкнутый полигон в плавные кривые Безье (v, i, o) для Lottie."""
    n = len(pts)
    if n < 3:
        return None

    v_list = []
    i_list = []
    o_list = []

    for idx in range(n):
        p_prev = pts[(idx - 1) % n]
        p_curr = pts[idx]
        p_next = pts[(idx + 1) % n]

        tangent = (p_next - p_prev) * smoothness
        v_list.append([round(float(p_curr[0]), 2), round(float(p_curr[1]), 2)])
        i_list.append([round(float(-tangent[0]), 2), round(float(-tangent[1]), 2)])
        o_list.append([round(float(tangent[0]), 2), round(float(tangent[1]), 2)])

    return {
        "c": True,
        "v": v_list,
        "i": i_list,
        "o": o_list,
    }


def mask_to_lottie_shapes(
    mask: np.ndarray,
    color_rgb: tuple,
    scale: int,
    min_area: float = 12.0,
    epsilon_factor: float = 0.0022,
    smoothness: float = 0.24,
) -> list:
    """Трассирует маску в векторные фигуры Lottie с поддержкой отверстий (Even-Odd)."""
    contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return []

    path_items = []
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < min_area * (scale * scale):
            continue

        peri = cv2.arcLength(cnt, True)
        eps = max(1.2, epsilon_factor * peri)
        approx = cv2.approxPolyDP(cnt, eps, True)

        if len(approx) < 3:
            continue

        pts = approx.reshape(-1, 2).astype(np.float32) / float(scale)
        bezier = points_to_smooth_bezier(pts, smoothness=smoothness)
        if bezier is None:
            continue

        path_items.append(
            {
                "ty": "sh",
                "ks": {"a": 0, "k": bezier},
                "nm": "Path",
            }
        )

    if not path_items:
        return []

    r, g, b = [round(c / 255.0, 4) for c in color_rgb]

    group_items = list(path_items)
    if len(path_items) > 1:
        group_items.append({"ty": "mm", "mm": 1, "nm": "MergePaths"})

    group_items.append(
        {
            "ty": "fl",
            "c": {"a": 0, "k": [r, g, b, 1]},
            "o": {"a": 0, "k": 100},
            "r": 2,
            "nm": "Fill",
        }
    )
    group_items.append(
        {
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
        }
    )

    return [{"ty": "gr", "it": group_items, "nm": "ColorGroup"}]


def extract_layers_from_image(
    pil_img: Image.Image,
    canvas_size: int = 512,
    num_colors: int = 10,
    dark_threshold: int = 62,
):
    """Разделяет растровое изображение на цветные слои и верхний чёрный контур."""
    img = pil_img.convert("RGBA")
    padding = int(canvas_size * 0.08)
    target_max = canvas_size - padding * 2

    w, h = img.size
    ratio = min(target_max / w, target_max / h)
    new_w = max(1, int(round(w * ratio)))
    new_h = max(1, int(round(h * ratio)))

    rgb_img = img.convert("RGB").resize((new_w, new_h), Image.Resampling.LANCZOS)
    alpha_img = img.getchannel("A").resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas_rgb = Image.new("RGB", (canvas_size, canvas_size), (255, 255, 255))
    canvas_alpha = Image.new("L", (canvas_size, canvas_size), 0)

    offset_x = (canvas_size - new_w) // 2
    offset_y = (canvas_size - new_h) // 2
    canvas_rgb.paste(rgb_img, (offset_x, offset_y))
    canvas_alpha.paste(alpha_img, (offset_x, offset_y))

    rgb_arr = np.array(canvas_rgb, dtype=np.uint8)
    alpha_arr = np.array(canvas_alpha, dtype=np.uint8)

    fg_mask = (alpha_arr > 128).astype(np.uint8) * 255
    if np.count_nonzero(fg_mask) == 0:
        return []

    hsv_arr = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2HSV)
    v_channel = hsv_arr[:, :, 2]
    max_rgb = np.max(rgb_arr, axis=2)

    black_raw = np.where(
        (fg_mask > 0) & ((v_channel < dark_threshold) | (max_rgb < dark_threshold)),
        255,
        0,
    ).astype(np.uint8)

    kernel_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2, 2))
    black_raw = cv2.morphologyEx(black_raw, cv2.MORPH_CLOSE, kernel_close)
    black_raw = cv2.bitwise_and(black_raw, fg_mask)

    color_region = cv2.bitwise_and(fg_mask, cv2.bitwise_not(black_raw))

    scale = 3
    fg_smooth = smooth_mask(fg_mask, scale=scale, blur_ksize=9)

    layers_data = []

    color_pixels = rgb_arr[color_region > 0]
    if len(color_pixels) > 0:
        k = max(2, min(num_colors, len(np.unique(color_pixels, axis=0))))
        samples = np.float32(color_pixels)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 25, 1.0)
        _, labels, centers = cv2.kmeans(
            samples, k, None, criteria, 4, cv2.KMEANS_PP_CENTERS
        )
        centers = np.uint8(centers)

        label_map = np.full(fg_mask.shape, -1, dtype=np.int32)
        label_map[color_region > 0] = labels.flatten()

        color_counts = [(i, int(np.sum(label_map == i))) for i in range(k)]
        color_counts.sort(key=lambda x: x[1], reverse=True)

        dilate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

        dominant_idx = color_counts[0][0]
        dominant_rgb = tuple(int(c) for c in centers[dominant_idx])
        layers_data.append((dominant_rgb, fg_smooth, True))

        for idx, count in color_counts:
            if count < 8:
                continue
            c_mask = (label_map == idx).astype(np.uint8) * 255
            c_mask_dilated = cv2.dilate(c_mask, dilate_kernel, iterations=1)
            c_smooth = smooth_mask(c_mask_dilated, scale=scale, blur_ksize=7)
            c_smooth = cv2.bitwise_and(c_smooth, fg_smooth)

            rgb_tuple = tuple(int(c) for c in centers[idx])
            layers_data.append((rgb_tuple, c_smooth, False))

    if np.count_nonzero(black_raw) > 4:
        black_pixels = rgb_arr[black_raw > 0]
        mean_black = np.mean(black_pixels, axis=0)
        black_rgb = tuple(int(min(35, max(0, c))) for c in mean_black)

        black_smooth = smooth_mask(black_raw, scale=scale, blur_ksize=5)
        black_smooth = cv2.bitwise_and(black_smooth, fg_smooth)
        layers_data.append((black_rgb, black_smooth, False))

    lottie_shapes = []
    for rgb_tuple, mask_up, is_base in reversed(layers_data):
        shapes = mask_to_lottie_shapes(
            mask_up,
            rgb_tuple,
            scale=scale,
            min_area=6.0 if not is_base else 20.0,
            epsilon_factor=0.0020,
            smoothness=0.25,
        )
        lottie_shapes.extend(shapes)

    return lottie_shapes


def build_animation_transform(preset: str, canvas_size: int, total_frames: int = 60) -> dict:
    """Создаёт плавные зацикленные ключевые кадры с корректными кривыми скорости."""
    center = canvas_size / 2.0
    half = total_frames // 2

    p_prop = {"a": 0, "k": [center, center, 0]}
    s_prop = {"a": 0, "k": [100, 100, 100]}
    r_prop = {"a": 0, "k": 0}

    ease_out = {"x": [0.42], "y": [0]}
    ease_in = {"x": [0.58], "y": [1]}

    if preset == "pulse":
        s_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [96, 96, 100], "o": ease_out, "i": ease_in},
                {"t": half, "s": [104, 104, 100], "o": ease_out, "i": ease_in},
                {"t": total_frames, "s": [96, 96, 100]},
            ],
        }
    elif preset == "bounce":
        dy = round(canvas_size * 0.045, 2)
        p_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center, center + dy, 0], "o": ease_out, "i": ease_in},
                {"t": half, "s": [center, center - dy, 0], "o": ease_out, "i": ease_in},
                {"t": total_frames, "s": [center, center + dy, 0]},
            ],
        }
        s_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [104, 95, 100], "o": ease_out, "i": ease_in},
                {"t": half, "s": [97, 103, 100], "o": ease_out, "i": ease_in},
                {"t": total_frames, "s": [104, 95, 100]},
            ],
        }
    elif preset == "wobble":
        q1 = total_frames // 4
        q3 = (total_frames * 3) // 4
        r_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0], "o": ease_out, "i": ease_in},
                {"t": q1, "s": [-7], "o": ease_out, "i": ease_in},
                {"t": q3, "s": [7], "o": ease_out, "i": ease_in},
                {"t": total_frames, "s": [0]},
            ],
        }
    elif preset == "float":
        dy = round(canvas_size * 0.03, 2)
        p_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center, center - dy, 0], "o": ease_out, "i": ease_in},
                {"t": half, "s": [center, center + dy, 0], "o": ease_out, "i": ease_in},
                {"t": total_frames, "s": [center, center - dy, 0]},
            ],
        }
    elif preset == "spin":
        r_prop = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0], "o": {"x": [0], "y": [0]}, "i": {"x": [1], "y": [1]}},
                {"t": total_frames, "s": [360]},
            ],
        }

    return {
        "o": {"a": 0, "k": 100},
        "r": r_prop,
        "p": p_prop,
        "a": {"a": 0, "k": [center, center, 0]},
        "s": s_prop,
    }


def pack_shapes_to_tgs(shapes: list, canvas_size: int, preset: str) -> bytes:
    """Упаковывает готовые фигуры Lottie в сжатый .tgs."""
    fps = 30
    total_frames = 60

    lottie_doc = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": total_frames,
        "w": canvas_size,
        "h": canvas_size,
        "nm": "Sticker",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "VectorSticker",
                "sr": 1,
                "ks": build_animation_transform(preset, canvas_size, total_frames),
                "ao": 0,
                "shapes": shapes,
                "ip": 0,
                "op": total_frames,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=9)


def generate_tgs_from_raster(pil_img: Image.Image, preset: str = "pulse", num_colors: int = 10, is_emoji: bool = False) -> bytes:
    canvas_size = 100 if is_emoji else 512
    shapes = extract_layers_from_image(
        pil_img,
        canvas_size=canvas_size,
        num_colors=num_colors,
        dark_threshold=62,
    )
    tgs_data = pack_shapes_to_tgs(shapes, canvas_size, preset)
    if len(tgs_data) > 63000 and num_colors > 4:
        return generate_tgs_from_raster(pil_img, preset=preset, num_colors=max(4, num_colors - 3), is_emoji=is_emoji)
    return tgs_data


def generate_tgs_from_svg(svg_text: str, preset: str = "pulse", is_emoji: bool = False) -> bytes:
    canvas_size = 100 if is_emoji else 512
    shapes = svg_to_lottie_shapes(svg_text, canvas_size=canvas_size)
    if not shapes:
        raise ValueError("В SVG не найдено подходящих векторных контуров (path/rect/circle).")
    return pack_shapes_to_tgs(shapes, canvas_size, preset)


def build_settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    cfg = get_user_config(user_id)
    buttons = []

    row = []
    for key, label in ANIMATION_PRESETS.items():
        prefix = "✅ " if cfg["anim"] == key else ""
        row.append(InlineKeyboardButton(f"{prefix}{label}", callback_data=f"anim:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    mode_label = "Режим: Эмодзи (100×100)" if cfg["is_emoji"] else "Режим: Стикер (512×512)"
    buttons.append([InlineKeyboardButton(mode_label, callback_data="toggle_mode")])

    return InlineKeyboardMarkup(buttons)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    get_user_config(user_id)
    text = (
        "Отправь **SVG** (прямой вектор без потери качества) или картинку (**PNG / WebP / JPG**), "
        "и я превращу её в анимированный стикер **.tgs**.

"
        "• SVG переносится напрямую в кривые Безье Lottie.
"
        "• Растровые картинки автоматически векторизуются со сглаживанием."
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=build_settings_keyboard(user_id))


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    cfg = get_user_config(user_id)

    if query.data.startswith("anim:"):
        cfg["anim"] = query.data.split(":", 1)[1]
    elif query.data == "toggle_mode":
        cfg["is_emoji"] = not cfg["is_emoji"]

    await query.edit_message_reply_markup(reply_markup=build_settings_keyboard(user_id))


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    cfg = get_user_config(user_id)

    is_svg = False
    doc = update.message.document

    if doc:
        fname = (doc.file_name or "").lower()
        mime = (doc.mime_type or "").lower()
        if fname.endswith(".svg") or "svg" in mime:
            is_svg = True
        elif not mime.startswith("image/"):
            await update.message.reply_text("Пришли файл SVG, PNG, WebP, JPG или статичный стикер.")
            return
        tg_file = await doc.get_file()
    elif update.message.photo:
        tg_file = await update.message.photo[-1].get_file()
    elif update.message.sticker and not update.message.sticker.is_animated:
        tg_file = await update.message.sticker.get_file()
    else:
        await update.message.reply_text("Пришли изображение (SVG, PNG, WebP, JPG) или статичный стикер.")
        return

    status_msg = await update.message.reply_text(
        "Конвертирую SVG в .tgs..." if is_svg else "Векторизую и собираю .tgs..."
    )

    try:
        bio = io.BytesIO()
        await tg_file.download_to_memory(bio)
        bio.seek(0)

        if is_svg:
            svg_text = bio.read().decode("utf-8", errors="ignore")
            tgs_bytes = generate_tgs_from_svg(
                svg_text,
                preset=cfg["anim"],
                is_emoji=cfg["is_emoji"],
            )
            source_tag = "SVG (чистый вектор)"
        else:
            pil_img = Image.open(bio)
            tgs_bytes = generate_tgs_from_raster(
                pil_img,
                preset=cfg["anim"],
                num_colors=cfg["colors"],
                is_emoji=cfg["is_emoji"],
            )
            source_tag = "Авто-векторизация"

        out_bio = io.BytesIO(tgs_bytes)
        out_bio.name = "sticker.tgs"

        size_kb = round(len(tgs_bytes) / 1024, 1)
        await update.message.reply_document(
            document=out_bio,
            filename="sticker.tgs",
            caption=f"Готово! ({source_tag})\nРазмер: {size_kb} КБ | Анимация: {ANIMATION_PRESETS[cfg['anim']]}",
            reply_markup=build_settings_keyboard(user_id),
        )
        await status_msg.delete()

    except Exception as e:
        logger.exception("Ошибка при генерации TGS")
        await status_msg.edit_text(f"Не удалось обработать файл: {e}")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL | filters.Sticker.STATIC,
            handle_image,
        )
    )
    app.run_polling()


if __name__ == "__main__":
    main()
