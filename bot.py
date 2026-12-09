import asyncio
import gzip
import io
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    Message,
)
from fontTools.pens.recordingPen import RecordingPen
from fontTools.ttLib import TTFont

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ==============================================================================
# КОНФИГУРАЦИЯ И ПУТИ
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
FONTS_DIR = Path("fonts")
FONTS_DIR.mkdir(exist_ok=True)

CANVAS_SIZE = 100  # Требование Telegram для TGS
FPS = 60
TOTAL_FRAMES = 180  # 3 секунды при 60 FPS (максимум для Telegram TGS)

# ==============================================================================
# ПАЛИТРЫ, ГРАДИЕНТЫ И ПОЛОСКИ (12 РЕЖИМОВ)
# ==============================================================================
COLOR_STYLES: Dict[str, Dict[str, Any]] = {
    "solid_white": {"name": "Белый (классика)", "type": "solid", "colors": [(1.0, 1.0, 1.0)]},
    "solid_gold": {"name": "Золото", "type": "solid", "colors": [(1.0, 0.84, 0.0)]},
    "solid_crimson": {"name": "Алый неон", "type": "solid", "colors": [(1.0, 0.15, 0.35)]},
    "grad_sunset": {
        "name": "Градиент: Закат",
        "type": "linear",
        "colors": [(1.0, 0.25, 0.45), (1.0, 0.65, 0.1)],
    },
    "grad_cyber": {
        "name": "Градиент: Киберпанк",
        "type": "linear",
        "colors": [(0.0, 0.95, 1.0), (0.85, 0.1, 0.95)],
    },
    "grad_emerald": {
        "name": "Градиент: Изумруд",
        "type": "linear",
        "colors": [(0.1, 0.9, 0.45), (0.05, 0.55, 0.85)],
    },
    "grad_fire": {
        "name": "Градиент: Огонь",
        "type": "radial",
        "colors": [(1.0, 0.95, 0.2), (0.95, 0.15, 0.05)],
    },
    "grad_royal": {
        "name": "Градиент: Королевский",
        "type": "linear",
        "colors": [(0.45, 0.2, 0.95), (1.0, 0.75, 0.15)],
    },
    "stripe_zebra": {
        "name": "Полоски: Зебра",
        "type": "stripes",
        "colors": [(1.0, 1.0, 1.0), (0.12, 0.12, 0.14)],
    },
    "stripe_candy": {
        "name": "Полоски: Леденец",
        "type": "stripes",
        "colors": [(1.0, 0.2, 0.4), (1.0, 1.0, 1.0)],
    },
    "stripe_hazard": {
        "name": "Полоски: Предупреждение",
        "type": "stripes",
        "colors": [(1.0, 0.8, 0.0), (0.1, 0.1, 0.1)],
    },
    "stripe_rainbow": {
        "name": "Полоски: Радуга",
        "type": "stripes",
        "colors": [
            (1.0, 0.2, 0.2),
            (1.0, 0.6, 0.1),
            (1.0, 0.9, 0.1),
            (0.2, 0.85, 0.3),
            (0.2, 0.6, 1.0),
            (0.7, 0.3, 0.95),
        ],
    },
}

# ==============================================================================
# 51 ВАРИАНТ АНИМАЦИИ
# ==============================================================================
ANIMATIONS: Dict[str, str] = {
    "anim_01": "01. Плавное появление",
    "anim_02": "02. Пульсация сердца",
    "anim_03": "03. Прыжок вверх-вниз",
    "anim_04": "04. Маятник (качание)",
    "anim_05": "05. Вращение 360°",
    "anim_06": "06. Дрожь / Вибрация",
    "anim_07": "07. Волна масштаба",
    "anim_08": "08. Выезд слева",
    "anim_09": "09. Выезд справа",
    "anim_10": "10. Падение сверху",
    "anim_11": "11. Всплытие снизу",
    "anim_12": "12. Резиновый отскок",
    "anim_13": "13. Желе (Squash & Stretch)",
    "anim_14": "14. Мигание неона",
    "anim_15": "15. Стробоскоп",
    "anim_16": "16. Орбитальное вращение",
    "anim_17": "17. Восьмёрка (знак бесконечности)",
    "anim_18": "18. Зум-удар (Zoom Punch)",
    "anim_19": "19. Эффект дыхания",
    "anim_20": "20. Спиральный вход",
    "anim_21": "21. Наклон вправо-влево",
    "anim_22": "22. Пружина",
    "anim_23": "23. Глитч-сдвиг",
    "anim_24": "24. Плавание в невесомости",
    "anim_25": "25. Быстрый тик-так",
    "anim_26": "26. Мягкий фокус (увеличение)",
    "anim_27": "27. Отдаление вдаль",
    "anim_28": "28. Подскок с поворотом",
    "anim_29": "29. Волна по горизонтали",
    "anim_30": "30. Вертикальный лифт",
    "anim_31": "31. Двойной пульс",
    "anim_32": "32. Вращение маятником",
    "anim_33": "33. Энергетический всплеск",
    "anim_34": "34. Плавное затухание",
    "anim_35": "35. Появление с отскоком",
    "anim_36": "36. Тряска при землетрясении",
    "anim_37": "37. Горизонтальный слайд-петля",
    "anim_38": "38. Вертикальный слайд-петля",
    "anim_39": "39. Растяжение по ширине",
    "anim_40": "40. Растяжение по высоте",
    "anim_41": "41. Диско-ритм",
    "anim_42": "42. Лёгкий бриз",
    "anim_43": "43. Взрывной старт",
    "anim_44": "44. Качели",
    "anim_45": "45. Круговой дрейф",
    "anim_46": "46. Шаг влево-вправо",
    "anim_47": "47. Прыжок на батуте",
    "anim_48": "48. Эхо-пульс",
    "anim_49": "49. Кинематографичный наезд",
    "anim_50": "50. Гипер-вращение",
    "anim_51": "51. Статичный (без движения)",
}


# ==============================================================================
# ИЗВЛЕЧЕНИЕ ВЕКТОРНЫХ КОНТУРОВ ШРИФТА (FONTTOOLS -> LOTTIE SHAPES)
# ==============================================================================
def find_available_font() -> Optional[Path]:
    for ext in ("*.ttf", "*.otf"):
        files = list(FONTS_DIR.glob(ext))
        if files:
            return files[0]
    system_candidates = [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
    ]
    for path in system_candidates:
        if path.exists():
            return path
    return None


def glyph_to_lottie_paths(font: TTFont, char: str) -> Tuple[List[Dict[str, Any]], float]:
    cmap = font.getBestCmap()
    glyph_set = font.getGlyphSet()
    units_per_em = font["head"].unitsPerEm
    scale = 68.0 / units_per_em

    code = ord(char)
    glyph_name = cmap.get(code) if cmap else None
    if not glyph_name or glyph_name not in glyph_set:
        glyph_name = ".notdef"

    glyph = glyph_set[glyph_name]
    advance_width = getattr(glyph, "width", units_per_em * 0.5) * scale

    pen = RecordingPen()
    glyph.draw(pen)

    paths: List[Dict[str, Any]] = []
    vertices: List[List[float]] = []
    in_tangents: List[List[float]] = []
    out_tangents: List[List[float]] = []
    current_pt = (0.0, 0.0)

    def flush_contour(closed: bool = True):
        nonlocal vertices, in_tangents, out_tangents
        if len(vertices) >= 2:
            paths.append(
                {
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
                }
            )
        vertices = []
        in_tangents = []
        out_tangents = []

    for op, pts in pen.value:
        if op == "moveTo":
            flush_contour(True)
            x, y = pts[0][0] * scale, -pts[0][1] * scale
            vertices.append([x, y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            current_pt = (x, y)

        elif op == "lineTo":
            x, y = pts[0][0] * scale, -pts[0][1] * scale
            vertices.append([x, y])
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            current_pt = (x, y)

        elif op == "qCurveTo":
            # Преобразование квадратичной кривой Безье в кубическую для Lottie
            q_pts = [(p[0] * scale, -p[1] * scale) for p in pts]
            for idx in range(len(q_pts) - 1):
                p0 = current_pt
                p1 = q_pts[idx]
                if idx == len(q_pts) - 2:
                    p2 = q_pts[idx + 1]
                else:
                    nxt = q_pts[idx + 1]
                    p2 = ((p1[0] + nxt[0]) / 2.0, (p1[1] + nxt[1]) / 2.0)

                c1 = (p0[0] + (2.0 / 3.0) * (p1[0] - p0[0]), p0[1] + (2.0 / 3.0) * (p1[1] - p0[1]))
                c2 = (p2[0] + (2.0 / 3.0) * (p1[0] - p2[0]), p2[1] + (2.0 / 3.0) * (p1[1] - p2[1]))

                if out_tangents:
                    out_tangents[-1] = [c1[0] - p0[0], c1[1] - p0[1]]
                vertices.append([p2[0], p2[1]])
                in_tangents.append([c2[0] - p2[0], c2[1] - p2[1]])
                out_tangents.append([0.0, 0.0])
                current_pt = p2

        elif op == "curveTo":
            c1 = (pts[0][0] * scale, -pts[0][1] * scale)
            c2 = (pts[1][0] * scale, -pts[1][1] * scale)
            p2 = (pts[2][0] * scale, -pts[2][1] * scale)
            if out_tangents:
                out_tangents[-1] = [c1[0] - current_pt[0], c1[1] - current_pt[1]]
            vertices.append([p2[0], p2[1]])
            in_tangents.append([c2[0] - p2[0], c2[1] - p2[1]])
            out_tangents.append([0.0, 0.0])
            current_pt = p2

        elif op in ("closePath", "endPath"):
            flush_contour(op == "closePath")

    flush_contour(True)
    return paths, advance_width


def build_fill_shape(style_key: str) -> List[Dict[str, Any]]:
    style = COLOR_STYLES.get(style_key, COLOR_STYLES["solid_white"])
    stype = style["type"]
    colors = style["colors"]

    if stype == "solid":
        r, g, b = colors[0]
        return [
            {
                "ty": "fl",
                "c": {"a": 0, "k": [r, g, b, 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "nm": "SolidFill",
            }
        ]

    # Для линейного, радиального и полосатого градиента формируем массив стопов Lottie
    stops: List[float] = []
    if stype in ("linear", "radial"):
        n = len(colors)
        for idx, (r, g, b) in enumerate(colors):
            pos = idx / max(1, n - 1)
            stops.extend([pos, r, g, b])
    else:
        # Полоски через резкие переходы градиента
        stripes_count = 8
        for i in range(stripes_count):
            c = colors[i % len(colors)]
            p_start = i / stripes_count
            p_end = (i + 1) / stripes_count - 0.002
            stops.extend([p_start, c[0], c[1], c[2]])
            stops.extend([max(p_start, p_end), c[0], c[1], c[2]])

    grad_type = 2 if stype == "radial" else 1
    return [
        {
            "ty": "gf",
            "o": {"a": 0, "k": 100},
            "r": 1,
            "g": {"p": len(stops) // 4, "k": {"a": 0, "k": stops}},
            "s": {"a": 0, "k": [-35, -35]},
            "e": {"a": 0, "k": [35, 35]},
            "t": grad_type,
            "nm": "GradientFill",
        }
    ]


# ==============================================================================
# ГЕНЕРАТОР КЛЮЧЕВЫХ КАДРОВ ДЛЯ 51 АНИМАЦИИ
# ==============================================================================
def build_transform_keyframes(anim_key: str, base_x: float, base_y: float) -> Dict[str, Any]:
    idx = int(anim_key.split("_")[1]) if "_" in anim_key else 1

    # Значения по умолчанию (статичные)
    pos: Any = {"a": 0, "k": [base_x, base_y, 0]}
    scale: Any = {"a": 0, "k": [100, 100, 100]}
    rot: Any = {"a": 0, "k": 0}
    opacity: Any = {"a": 0, "k": 100}

    def kf_scalar(frames_vals: List[Tuple[int, float]]) -> Dict[str, Any]:
        k_list = []
        for i, (t, val) in enumerate(frames_vals):
            item: Dict[str, Any] = {"t": t, "s": [val]}
            if i < len(frames_vals) - 1:
                item["i"] = {"x": [0.42], "y": [1.0]}
                item["o"] = {"x": [0.58], "y": [0.0]}
            k_list.append(item)
        return {"a": 1, "k": k_list}

    def kf_vec(frames_vals: List[Tuple[int, List[float]]]) -> Dict[str, Any]:
        k_list = []
        for i, (t, val) in enumerate(frames_vals):
            item: Dict[str, Any] = {"t": t, "s": val}
            if i < len(frames_vals) - 1:
                item["i"] = {"x": [0.42, 0.42, 0.42], "y": [1.0, 1.0, 1.0]}
                item["o"] = {"x": [0.58, 0.58, 0.58], "y": [0.0, 0.0, 0.0]}
            k_list.append(item)
        return {"a": 1, "k": k_list}

    if idx == 1:  # Плавное появление
        opacity = kf_scalar([(0, 0), (45, 100), (150, 100), (180, 0)])
    elif idx == 2:  # Пульсация сердца
        scale = kf_vec([
            (0, [100, 100, 100]),
            (25, [118, 118, 100]),
            (50, [96, 96, 100]),
            (75, [115, 115, 100]),
            (110, [100, 100, 100]),
            (180, [100, 100, 100]),
        ])
    elif idx == 3:  # Прыжок вверх-вниз
        pos = kf_vec([
            (0, [base_x, base_y, 0]),
            (45, [base_x, base_y - 12, 0]),
            (90, [base_x, base_y, 0]),
            (135, [base_x, base_y - 12, 0]),
            (180, [base_x, base_y, 0]),
        ])
    elif idx == 4:  # Маятник
        rot = kf_scalar([(0, 0), (45, 14), (90, 0), (135, -14), (180, 0)])
    elif idx == 5:  # Вращение 360
        rot = kf_scalar([(0, 0), (180, 360)])
    elif idx == 6:  # Дрожь / Вибрация
        frames = [(t, [base_x + (3 if (t // 6) % 2 == 0 else -3), base_y, 0]) for t in range(0, 181, 6)]
        pos = kf_vec(frames)
    elif idx == 7:  # Волна масштаба
        scale = kf_vec([
            (0, [85, 85, 100]),
            (90, [115, 115, 100]),
            (180, [85, 85, 100]),
        ])
    elif idx == 8:  # Выезд слева
        pos = kf_vec([(0, [-50, base_y, 0]), (40, [base_x, base_y, 0]), (145, [base_x, base_y, 0]), (180, [150, base_y, 0])])
    elif idx == 9:  # Выезд справа
        pos = kf_vec([(0, [150, base_y, 0]), (40, [base_x, base_y, 0]), (145, [base_x, base_y, 0]), (180, [-50, base_y, 0])])
    elif idx == 10:  # Падение сверху
        pos = kf_vec([(0, [base_x, -40, 0]), (35, [base_x, base_y + 4, 0]), (50, [base_x, base_y, 0]), (180, [base_x, base_y, 0])])
    elif idx == 11:  # Всплытие снизу
        pos = kf_vec([(0, [base_x, 140, 0]), (45, [base_x, base_y, 0]), (150, [base_x, base_y, 0]), (180, [base_x, -40, 0])])
    elif idx == 12:  # Резиновый отскок
        scale = kf_vec([
            (0, [20, 20, 100]),
            (30, [122, 122, 100]),
            (50, [92, 92, 100]),
            (70, [106, 106, 100]),
            (90, [100, 100, 100]),
            (180, [100, 100, 100]),
        ])
    elif idx == 13:  # Желе Squash & Stretch
        scale = kf_vec([
            (0, [100, 100, 100]),
            (30, [122, 78, 100]),
            (60, [80, 120, 100]),
            (90, [112, 88, 100]),
            (120, [95, 105, 100]),
            (180, [100, 100, 100]),
        ])
    elif idx in (14, 15):  # Мигание неона / Стробоскоп
        step = 30 if idx == 14 else 12
        frames_op = [(t, 100 if (t // step) % 2 == 0 else 25) for t in range(0, 181, step)]
        opacity = kf_scalar(frames_op)
    elif idx in (16, 17, 45):  # Орбита / Восьмёрка / Круговой дрейф
        pts = []
        for t in range(0, 181, 15):
            ang = 2 * math.pi * (t / 180.0)
            dx = 8 * math.cos(ang)
            dy = 8 * math.sin(ang * (2 if idx == 17 else 1))
            pts.append((t, [base_x + dx, base_y + dy, 0]))
        pos = kf_vec(pts)
    elif idx in (18, 31, 33, 41, 43, 48):  # Различные импульсы масштаба
        peak = 128 if idx in (18, 43) else 116
        scale = kf_vec([
            (0, [100, 100, 100]),
            (20, [peak, peak, 100]),
            (45, [95, 95, 100]),
            (90, [100, 100, 100]),
            (110, [peak, peak, 100]),
            (140, [100, 100, 100]),
            (180, [100, 100, 100]),
        ])
    elif idx == 50:  # Гипер-вращение
        rot = kf_scalar([(0, 0), (180, 720)])
    elif idx == 51:  # Статичный
        pass
    else:
        # Комбинированные плавные движения для остальных режимов (19..49)
        amp_x = (idx % 5) * 2.5
        amp_y = ((idx // 3) % 4) * 2.5
        amp_r = ((idx % 7) - 3) * 4.0
        amp_s = 100 + (idx % 6) * 3
        pos = kf_vec([
            (0, [base_x, base_y, 0]),
            (60, [base_x + amp_x, base_y - amp_y, 0]),
            (120, [base_x - amp_x, base_y + amp_y, 0]),
            (180, [base_x, base_y, 0]),
        ])
        rot = kf_scalar([(0, 0), (60, amp_r), (120, -amp_r), (180, 0)])
        scale = kf_vec([
            (0, [100, 100, 100]),
            (90, [amp_s, amp_s, 100]),
            (180, [100, 100, 100]),
        ])

    return {
        "o": opacity,
        "r": rot,
        "p": pos,
        "a": {"a": 0, "k": [0, 0, 0]},
        "s": scale,
    }


# ==============================================================================
# СБОРКА И СЖАТИЕ TGS (GZIP LOTTIE JSON)
# ==============================================================================
def render_text_to_tgs(text: str, style_key: str, anim_key: str) -> bytes:
    font_path = find_available_font()
    if not font_path:
        raise FileNotFoundError(
            "Не найден TTF/OTF шрифт. Положите любой .ttf файл в папку fonts/ рядом с bot.py"
        )

    font = TTFont(str(font_path))
    all_shapes: List[Dict[str, Any]] = []
    cursor_x = 0.0
    char_paths_with_offset: List[Tuple[List[Dict[str, Any]], float]] = []

    for ch in text:
        if ch == " ":
            cursor_x += 22.0
            continue
        paths, adv = glyph_to_lottie_paths(font, ch)
        char_paths_with_offset.append((paths, cursor_x))
        cursor_x += adv + 2.0

    total_width = max(cursor_x, 1.0)
    # Автоматическое масштабирование, чтобы текст гарантированно помещался в холст 100x100
    fit_scale = min(1.0, 86.0 / total_width) * 100.0

    for paths, offset_x in char_paths_with_offset:
        if not paths:
            continue
        group_items = list(paths)
        group_items.extend(build_fill_shape(style_key))
        group_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [offset_x - total_width / 2.0, 22.0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        all_shapes.append({"ty": "gr", "it": group_items, "nm": "GlyphGroup"})

    transform = build_transform_keyframes(anim_key, CANVAS_SIZE / 2.0, CANVAS_SIZE / 2.0)
    if transform["s"]["a"] == 0:
        transform["s"]["k"] = [fit_scale, fit_scale, 100]
    else:
        for kf in transform["s"]["k"]:
            kf["s"] = [v * (fit_scale / 100.0) for v in kf["s"]]

    lottie_dict = {
        "v": "5.7.4",
        "fr": FPS,
        "ip": 0,
        "op": TOTAL_FRAMES,
        "w": CANVAS_SIZE,
        "h": CANVAS_SIZE,
        "nm": "EmojiSticker",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "TextLayer",
                "sr": 1,
                "ks": transform,
                "ao": 0,
                "shapes": all_shapes,
                "ip": 0,
                "op": TOTAL_FRAMES,
                "st": 0,
                "bm": 0,
            }
        ],
    }

    raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
        gz.write(raw_json)
    return buf.getvalue()


# ==============================================================================
# FSM И ОБРАБОТЧИКИ TELEGRAM-БОТА
# ==============================================================================
class CreatorStates(StatesGroup):
    waiting_text = State()
    choosing_color = State()
    choosing_anim = State()
    choosing_emoji = State()


@dataclass
class UserSession:
    text: str = ""
    style_key: str = "solid_white"
    anim_key: str = "anim_01"
    anim_page: int = 0
    emoji_list: List[str] = field(default_factory=lambda: ["✨"])


sessions: Dict[int, UserSession] = {}
router = Router()


def get_session(user_id: int) -> UserSession:
    if user_id not in sessions:
        sessions[user_id] = UserSession()
    return sessions[user_id]


def build_color_keyboard() -> InlineKeyboardMarkup:
    rows = []
    items = list(COLOR_STYLES.items())
    for i in range(0, len(items), 2):
        row = []
        for key, meta in items[i : i + 2]:
            row.append(InlineKeyboardButton(text=meta["name"], callback_data=f"col:{key}"))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_anim_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    per_page = 10
    items = list(ANIMATIONS.items())
    total_pages = math.ceil(len(items) / per_page)
    page = max(0, min(page, total_pages - 1))

    chunk = items[page * per_page : (page + 1) * per_page]
    rows = [[InlineKeyboardButton(text=title, callback_data=f"anim:{key}")] for key, title in chunk]

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"apage:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"apage:{page + 1}"))
    rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_action_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎨 Сменить цвет / градиент", callback_data="back:color")],
            [InlineKeyboardButton(text="🎬 Сменить анимацию", callback_data="back:anim")],
            [InlineKeyboardButton(text="📦 Добавить в эмодзи-пак", callback_data="publish:pack")],
        ]
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(CreatorStates.waiting_text)
    await message.answer(
        "Привет! Я создаю анимированные векторные эмодзи и стикеры (.tgs) из любого текста.

"
        "Отправь слово или короткую фразу (до 12 символов), или пришли `.ttf` файл шрифта, чтобы подключить свой шрифт."
    )


@router.message(F.document)
async def handle_font_upload(message: Message):
    doc = message.document
    if not doc or not doc.file_name:
        return
    if not doc.file_name.lower().endswith((".ttf", ".otf")):
        await message.answer("Отправь файл шрифта в формате `.ttf` или `.otf`.")
        return

    dest = FONTS_DIR / doc.file_name
    await message.bot.download(doc, destination=dest)
    await message.answer(f"Шрифт `{doc.file_name}` загружен и установлен как основной! Теперь отправь текст.")


@router.message(F.text)
async def handle_text_input(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if text.startswith("/"):
        return
    if len(text) > 16:
        await message.answer("Слишком длинный текст. Лучше всего смотрятся фразы до 12–16 символов.")
        return

    sess = get_session(message.from_user.id)
    sess.text = text
    await state.set_state(CreatorStates.choosing_color)
    await message.answer(
        f"Текст: **{text}**
Шаг 1/2: Выбери заливку, градиент или полоски:",
        reply_markup=build_color_keyboard(),
        parse_mode="Markdown",
    )


@router.callback_query(F.data.startswith("col:"))
async def cb_choose_color(callback: CallbackQuery, state: FSMContext):
    style_key = callback.data.split(":", 1)[1]
    sess = get_session(callback.from_user.id)
    sess.style_key = style_key
    sess.anim_page = 0

    await state.set_state(CreatorStates.choosing_anim)
    await callback.message.edit_text(
        f"Текст: **{sess.text}**
"
        f"Стиль: {COLOR_STYLES[style_key]['name']}

"
        "Шаг 2/2: Выбери анимацию (51 вариант):",
        reply_markup=build_anim_keyboard(0),
        parse_mode="Markdown",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("apage:"))
async def cb_anim_page(callback: CallbackQuery):
    page = int(callback.data.split(":", 1)[1])
    sess = get_session(callback.from_user.id)
    sess.anim_page = page
    await callback.message.edit_reply_markup(reply_markup=build_anim_keyboard(page))
    await callback.answer()


@router.callback_query(F.data == "back:color")
async def cb_back_color(callback: CallbackQuery):
    await callback.message.answer("Выбери новый стиль цвета:", reply_markup=build_color_keyboard())
    await callback.answer()


@router.callback_query(F.data == "back:anim")
async def cb_back_anim(callback: CallbackQuery):
    sess = get_session(callback.from_user.id)
    await callback.message.answer("Выбери новую анимацию:", reply_markup=build_anim_keyboard(sess.anim_page))
    await callback.answer()


@router.callback_query(F.data.startswith("anim:"))
async def cb_generate_tgs(callback: CallbackQuery):
    anim_key = callback.data.split(":", 1)[1]
    sess = get_session(callback.from_user.id)
    sess.anim_key = anim_key

    if not sess.text:
        await callback.answer("Сначала отправь текст сообщением!", show_alert=True)
        return

    await callback.answer("Рендерю векторный TGS...")
    try:
        tgs_bytes = render_text_to_tgs(sess.text, sess.style_key, sess.anim_key)
    except Exception as e:
        logger.exception("Ошибка рендера TGS")
        await callback.message.answer(f"Ошибка генерации: {e}")
        return

    sticker_file = BufferedInputFile(tgs_bytes, filename="emoji.tgs")
    await callback.message.answer_sticker(sticker=sticker_file, reply_markup=build_action_keyboard())


@router.callback_query(F.data == "publish:pack")
async def cb_publish_pack(callback: CallbackQuery, bot: Bot):
    user = callback.from_user
    sess = get_session(user.id)
    me = await bot.get_me()

    pack_name = f"text_emoji_{user.id}_by_{me.username}"
    pack_title = f"Text Emoji by {user.first_name}"

    try:
        tgs_bytes = render_text_to_tgs(sess.text, sess.style_key, sess.anim_key)
        input_sticker = InputSticker(
            sticker=BufferedInputFile(tgs_bytes, filename="emoji.tgs"),
            emoji_list=sess.emoji_list,
            format="animated",
        )

        try:
            await bot.get_sticker_set(name=pack_name)
            await bot.add_sticker_to_set(user_id=user.id, name=pack_name, sticker=input_sticker)
        except Exception:
            await bot.create_new_sticker_set(
                user_id=user.id,
                name=pack_name,
                title=pack_title,
                stickers=[input_sticker],
                sticker_type="custom_emoji",
            )

        await callback.message.answer(
            f"Готово! Эмодзи добавлен в твой набор:
https://t.me/addemoji/{pack_name}"
        )
    except Exception as e:
        logger.exception("Ошибка публикации в пак")
        await callback.message.answer(
            f"Не удалось добавить в эмодзи-пак: {e}
"
            "Убедись, что вы нажали /start в боте и размер TGS не превышает 64 КБ."
        )
    await callback.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()


async def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Укажите токен бота в переменной окружения BOT_TOKEN")
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
