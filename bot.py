import asyncio
import gzip
import io
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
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
from fontTools.pens.basePen import BasePen
from fontTools.ttLib import TTFont

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
DATA_DIR = Path("bot_data")
FONTS_DIR = DATA_DIR / "fonts"
DB_PATH = DATA_DIR / "users.db"

DATA_DIR.mkdir(parents=True, exist_ok=True)
FONTS_DIR.mkdir(parents=True, exist_ok=True)


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                font_name TEXT DEFAULT 'system',
                fill_mode TEXT DEFAULT 'solid_white',
                anim_id INTEGER DEFAULT 1,
                pack_name TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_fonts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                font_name TEXT,
                file_path TEXT
            )
            """
        )
        conn.commit()


def get_user_settings(user_id: int) -> Dict:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO user_settings (user_id) VALUES (?)", (user_id,)
            )
            conn.commit()
            return {
                "user_id": user_id,
                "font_name": "system",
                "fill_mode": "solid_white",
                "anim_id": 1,
                "pack_name": "",
            }
        return dict(row)


def update_user_setting(user_id: int, key: str, value) -> None:
    get_user_settings(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"UPDATE user_settings SET {key} = ? WHERE user_id = ?",
            (value, user_id),
        )
        conn.commit()


def add_user_font(user_id: int, font_name: str, file_path: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO user_fonts (user_id, font_name, file_path) VALUES (?, ?, ?)",
            (user_id, font_name, file_path),
        )
        conn.commit()


def get_user_fonts(user_id: int) -> List[Dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM user_fonts WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def find_default_font() -> Optional[str]:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "C:\Windows\Fonts\arialbd.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    for root, _, files in os.walk("/usr/share/fonts"):
        for f in files:
            if f.lower().endswith((".ttf", ".otf")):
                return os.path.join(root, f)
    return None


class LottieGlyphPen(BasePen):
    def __init__(self, glyphSet, scale: float, offset_x: float, offset_y: float):
        super().__init__(glyphSet)
        self.scale = scale
        self.offset_x = offset_x
        self.offset_y = offset_y
        self.contours: List[Dict] = []
        self._vertices: List[List[float]] = []
        self._in_tangents: List[List[float]] = []
        self._out_tangents: List[List[float]] = []
        self._current_pt: Tuple[float, float] = (0.0, 0.0)

    def _transform(self, pt: Tuple[float, float]) -> List[float]:
        x = pt[0] * self.scale + self.offset_x
        y = -pt[1] * self.scale + self.offset_y
        return [round(x, 3), round(y, 3)]

    def _moveTo(self, pt: Tuple[float, float]) -> None:
        self._flush()
        t_pt = self._transform(pt)
        self._vertices = [t_pt]
        self._in_tangents = [[0.0, 0.0]]
        self._out_tangents = [[0.0, 0.0]]
        self._current_pt = pt

    def _lineTo(self, pt: Tuple[float, float]) -> None:
        t_pt = self._transform(pt)
        self._vertices.append(t_pt)
        self._in_tangents.append([0.0, 0.0])
        self._out_tangents.append([0.0, 0.0])
        self._current_pt = pt

    def _curveToOne(
        self,
        pt1: Tuple[float, float],
        pt2: Tuple[float, float],
        pt3: Tuple[float, float],
    ) -> None:
        p0 = self._transform(self._current_pt)
        p1 = self._transform(pt1)
        p2 = self._transform(pt2)
        p3 = self._transform(pt3)
        self._out_tangents[-1] = [round(p1[0] - p0[0], 3), round(p1[1] - p0[1], 3)]
        self._vertices.append(p3)
        self._in_tangents.append([round(p2[0] - p3[0], 3), round(p2[1] - p3[1], 3)])
        self._out_tangents.append([0.0, 0.0])
        self._current_pt = pt3

    def _qCurveToOne(
        self, pt1: Tuple[float, float], pt2: Tuple[float, float]
    ) -> None:
        p0 = self._current_pt
        c1 = (p0[0] + (2.0 / 3.0) * (pt1[0] - p0[0]), p0[1] + (2.0 / 3.0) * (pt1[1] - p0[1]))
        c2 = (pt2[0] + (2.0 / 3.0) * (pt1[0] - pt2[0]), pt2[1] + (2.0 / 3.0) * (pt1[1] - pt2[1]))
        self._curveToOne(c1, c2, pt2)

    def _closePath(self) -> None:
        self._flush(closed=True)

    def _endPath(self) -> None:
        self._flush(closed=False)

    def _flush(self, closed: bool = True) -> None:
        if len(self._vertices) > 1:
            if (
                closed
                and abs(self._vertices[0][0] - self._vertices[-1][0]) < 0.01
                and abs(self._vertices[0][1] - self._vertices[-1][1]) < 0.01
            ):
                self._in_tangents[0] = self._in_tangents[-1]
                self._vertices.pop()
                self._in_tangents.pop()
                self._out_tangents.pop()
            self.contours.append(
                {
                    "c": closed,
                    "v": self._vertices,
                    "i": self._in_tangents,
                    "o": self._out_tangents,
                }
            )
        self._vertices = []
        self._in_tangents = []
        self._out_tangents = []


FILL_MODES: Dict[str, Dict] = {
    "solid_white": {"name": "Белый", "type": "solid", "color": [1.0, 1.0, 1.0, 1.0]},
    "solid_gold": {"name": "Золотой", "type": "solid", "color": [1.0, 0.84, 0.0, 1.0]},
    "solid_crimson": {"name": "Алый", "type": "solid", "color": [0.95, 0.15, 0.25, 1.0]},
    "solid_cyan": {"name": "Неон Циан", "type": "solid", "color": [0.0, 0.95, 1.0, 1.0]},
    "grad_sunset": {
        "name": "Градиент Закат",
        "type": "gradient",
        "stops": [0.0, 1.0, 0.35, 0.1, 1.0, 0.85, 0.1, 0.5],
    },
    "grad_ocean": {
        "name": "Градиент Океан",
        "type": "gradient",
        "stops": [0.0, 0.0, 0.8, 1.0, 1.0, 0.05, 0.2, 0.85],
    },
    "grad_neon": {
        "name": "Градиент Киберпанк",
        "type": "gradient",
        "stops": [0.0, 1.0, 0.0, 0.8, 1.0, 0.0, 0.95, 1.0],
    },
    "grad_emerald": {
        "name": "Градиент Изумруд",
        "type": "gradient",
        "stops": [0.0, 0.1, 0.95, 0.5, 1.0, 0.0, 0.45, 0.35],
    },
    "stroke_white": {"name": "Контур Белый", "type": "stroke", "color": [1.0, 1.0, 1.0, 1.0]},
    "stroke_neon": {"name": "Контур Неон", "type": "stroke", "color": [0.2, 1.0, 0.4, 1.0]},
    "dual_gold": {
        "name": "Золото + Контур",
        "type": "dual",
        "fill": [1.0, 0.82, 0.1, 1.0],
        "stroke": [0.6, 0.25, 0.0, 1.0],
    },
    "dual_cyber": {
        "name": "Фиолет + Циан",
        "type": "dual",
        "fill": [0.55, 0.1, 0.95, 1.0],
        "stroke": [0.0, 0.95, 1.0, 1.0],
    },
}

ANIMATIONS: Dict[int, str] = {
    1: "Пульсация (Scale)",
    2: "Плавное появление (Fade)",
    3: "Вращение 360°",
    4: "Маятник (Swing)",
    5: "Прыжок (Bounce)",
    6: "Дрожь (Shake)",
    7: "Волна по буквам",
    8: "Увеличение из точки",
    9: "Сжатие и растяжение",
    10: "Полет сверху",
    11: "Полет снизу",
    12: "Полет слева",
    13: "Полет справа",
    14: "Сердцебиение",
    15: "Мерцание неона",
    16: "Вращение + Пульс",
    17: "Левитация",
    18: "Желе (Wobble)",
    19: "Пишущая машинка",
    20: "Взрыв масштаба",
    21: "Карусель букв",
    22: "Наклон влево-вправо",
    23: "Орбитальное покачивание",
    24: "Резкий старт",
    25: "Плавный зум",
    26: "Двойной импульс",
    27: "Пружина вверх",
    28: "Пружина вбок",
    29: "Стробоскоп",
    30: "Спиральный вход",
    31: "Волна масштаба",
    32: "Волна вращения",
    33: "Дыхание",
    34: "Удар по центру",
    35: "Сдвиг по X",
    36: "Сдвиг по Y",
    37: "Ритм 120 BPM",
    38: "Плавное затухание",
    39: "Быстрый спин",
    40: "Маятник с затуханием",
    41: "Каскад сверху",
    42: "Каскад снизу",
    43: "Пульс-эхо",
    44: "Тряска горизонтальная",
    45: "Тряска вертикальная",
    46: "Переворот",
    47: "Эластик",
    48: "Пошаговый зум",
    49: "Волна прозрачности",
    50: "Супер-импульс",
    51: "Статичный (без анимации)",
}


def build_paint_items(fill_mode_key: str) -> List[Dict]:
    mode = FILL_MODES.get(fill_mode_key, FILL_MODES["solid_white"])
    mtype = mode["type"]
    if mtype == "solid":
        return [
            {
                "ty": "fl",
                "c": {"a": 0, "k": mode["color"]},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "nm": "Fill",
            }
        ]
    if mtype == "gradient":
        return [
            {
                "ty": "gf",
                "o": {"a": 0, "k": 100},
                "r": 1,
                "t": 1,
                "s": {"a": 0, "k": [-40, -40]},
                "e": {"a": 0, "k": [40, 40]},
                "g": {"p": 2, "k": {"a": 0, "k": mode["stops"]}},
                "nm": "Gradient",
            }
        ]
    if mtype == "stroke":
        return [
            {
                "ty": "st",
                "c": {"a": 0, "k": mode["color"]},
                "o": {"a": 0, "k": 100},
                "w": {"a": 0, "k": 2.5},
                "lc": 2,
                "lj": 2,
                "nm": "Stroke",
            }
        ]
    if mtype == "dual":
        return [
            {
                "ty": "fl",
                "c": {"a": 0, "k": mode["fill"]},
                "o": {"a": 0, "k": 100},
                "r": 1,
                "nm": "Fill",
            },
            {
                "ty": "st",
                "c": {"a": 0, "k": mode["stroke"]},
                "o": {"a": 0, "k": 100},
                "w": {"a": 0, "k": 2.0},
                "lc": 2,
                "lj": 2,
                "nm": "Stroke",
            },
        ]
    return []


def build_transform(anim_id: int, idx: int, total: int, center_x: float, center_y: float) -> Dict:
    delay = int((idx / max(total, 1)) * 20)
    base = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [center_x, center_y, 0]},
        "a": {"a": 0, "k": [center_x, center_y, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if anim_id == 51:
        return base

    mod = anim_id % 15

    if mod == 1:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 90, "s": [116, 116, 100]},
                {"t": 180, "s": [100, 100, 100]},
            ],
        }
    elif mod == 2:
        base["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [25]},
                {"t": 90, "s": [100]},
                {"t": 180, "s": [25]},
            ],
        }
    elif mod == 3:
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [0]},
                {"t": 180, "s": [360]},
            ],
        }
    elif mod == 4:
        base["r"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [-12]},
                {"t": 90, "s": [12]},
                {"t": 180, "s": [-12]},
            ],
        }
    elif mod == 5:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x, center_y, 0]},
                {"t": 45, "s": [center_x, center_y - 10, 0]},
                {"t": 90, "s": [center_x, center_y, 0]},
                {"t": 135, "s": [center_x, center_y - 6, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 6:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x - 3, center_y, 0]},
                {"t": 30, "s": [center_x + 3, center_y, 0]},
                {"t": 60, "s": [center_x - 3, center_y, 0]},
                {"t": 90, "s": [center_x + 3, center_y, 0]},
                {"t": 120, "s": [center_x - 2, center_y, 0]},
                {"t": 180, "s": [center_x - 3, center_y, 0]},
            ],
        }
    elif mod == 7:
        t1 = min(20 + delay, 60)
        t2 = min(65 + delay, 110)
        t3 = min(115 + delay, 160)
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x, center_y, 0]},
                {"t": t1, "s": [center_x, center_y - 9, 0]},
                {"t": t2, "s": [center_x, center_y + 4, 0]},
                {"t": t3, "s": [center_x, center_y, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 8:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [10, 10, 100]},
                {"t": 45, "s": [110, 110, 100]},
                {"t": 70, "s": [100, 100, 100]},
                {"t": 180, "s": [100, 100, 100]},
            ],
        }
    elif mod == 9:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 45, "s": [120, 82, 100]},
                {"t": 90, "s": [85, 118, 100]},
                {"t": 135, "s": [108, 94, 100]},
                {"t": 180, "s": [100, 100, 100]},
            ],
        }
    elif mod == 10:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x, center_y - 60, 0]},
                {"t": 40, "s": [center_x, center_y, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 11:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x, center_y + 60, 0]},
                {"t": 40, "s": [center_x, center_y, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 12:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x - 70, center_y, 0]},
                {"t": 40, "s": [center_x, center_y, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 13:
        base["p"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [center_x + 70, center_y, 0]},
                {"t": 40, "s": [center_x, center_y, 0]},
                {"t": 180, "s": [center_x, center_y, 0]},
            ],
        }
    elif mod == 14:
        base["s"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100, 100, 100]},
                {"t": 20, "s": [122, 122, 100]},
                {"t": 40, "s": [96, 96, 100]},
                {"t": 60, "s": [116, 116, 100]},
                {"t": 90, "s": [100, 100, 100]},
                {"t": 180, "s": [100, 100, 100]},
            ],
        }
    else:
        base["o"] = {
            "a": 1,
            "k": [
                {"t": 0, "s": [100]},
                {"t": 30, "s": [30]},
                {"t": 60, "s": [100]},
                {"t": 90, "s": [40]},
                {"t": 120, "s": [100]},
                {"t": 180, "s": [100]},
            ],
        }
    return base


def generate_tgs_bytes(
    text: str,
    font_path: str,
    fill_mode: str = "solid_white",
    anim_id: int = 1,
) -> bytes:
    ttfont = TTFont(font_path)
    cmap = ttfont.getBestCmap()
    glyph_set = ttfont.getGlyphSet()
    hmtx = ttfont["hmtx"].metrics
    units_per_em = ttfont["head"].unitsPerEm

    lines = [line for line in text.strip().splitlines() if line.strip()]
    if not lines:
        lines = ["A"]
    lines = lines[:3]

    raw_lines: List[List[Tuple[str, float]]] = []
    max_line_width = 0.0

    for line in lines:
        line_glyphs = []
        width = 0.0
        for ch in line:
            code = ord(ch)
            gname = cmap.get(code)
            if not gname or gname not in glyph_set:
                gname = ".notdef"
            adv = hmtx[gname][0] if gname in hmtx else units_per_em * 0.5
            line_glyphs.append((gname, adv))
            width += adv
        raw_lines.append(line_glyphs)
        max_line_width = max(max_line_width, width)

    line_height_em = units_per_em * 1.15
    total_height_em = len(raw_lines) * line_height_em

    scale_x = 84.0 / max(max_line_width, 1.0)
    scale_y = 84.0 / max(total_height_em, 1.0)
    scale = min(scale_x, scale_y)

    layers = []
    paint_items = build_paint_items(fill_mode)

    total_chars = sum(len(l) for l in raw_lines)
    char_idx = 0

    total_px_h = len(raw_lines) * line_height_em * scale
    start_y = (100.0 - total_px_h) / 2.0 + (units_per_em * 0.8 * scale)

    for line_idx, line_glyphs in enumerate(raw_lines):
        line_px_w = sum(adv for _, adv in line_glyphs) * scale
        cursor_x = (100.0 - line_px_w) / 2.0
        baseline_y = start_y + line_idx * line_height_em * scale

        for gname, adv in line_glyphs:
            pen = LottieGlyphPen(glyph_set, scale, cursor_x, baseline_y)
            glyph_set[gname].draw(pen)

            if pen.contours:
                shape_items = []
                for c_idx, contour in enumerate(pen.contours):
                    shape_items.append(
                        {
                            "ty": "sh",
                            "d": 1,
                            "ks": {"a": 0, "k": contour},
                            "nm": f"Path {c_idx}",
                        }
                    )
                shape_items.extend(paint_items)
                shape_items.append(
                    {
                        "ty": "tr",
                        "p": {"a": 0, "k": [0, 0]},
                        "a": {"a": 0, "k": [0, 0]},
                        "s": {"a": 0, "k": [100, 100]},
                        "r": {"a": 0, "k": 0},
                        "o": {"a": 0, "k": 100},
                    }
                )

                cx = cursor_x + (adv * scale) / 2.0
                cy = baseline_y - (units_per_em * 0.35 * scale)
                ks = build_transform(anim_id, char_idx, total_chars, cx, cy)

                layers.append(
                    {
                        "ddd": 0,
                        "ind": char_idx + 1,
                        "ty": 4,
                        "nm": f"Char_{char_idx}",
                        "sr": 1,
                        "ks": ks,
                        "ao": 0,
                        "shapes": [
                            {
                                "ty": "gr",
                                "it": shape_items,
                                "nm": "GlyphGroup",
                            }
                        ],
                        "ip": 0,
                        "op": 180,
                        "st": 0,
                        "bm": 0,
                    }
                )

            cursor_x += adv * scale
            char_idx += 1

    lottie_obj = {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 180,
        "w": 100,
        "h": 100,
        "nm": "EmojiText",
        "ddd": 0,
        "assets": [],
        "layers": layers,
        "tgs": 1,
    }

    raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
        gz.write(raw_json)
    return buf.getvalue()


class BotStates(StatesGroup):
    waiting_font = State()


router = Router()


def main_menu_kb(settings: Dict) -> InlineKeyboardMarkup:
    anim_title = ANIMATIONS.get(settings["anim_id"], "Пульсация")
    fill_title = FILL_MODES.get(settings["fill_mode"], {}).get("name", "Белый")
    font_title = settings["font_name"]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎨 Заливка: {fill_title}", callback_data="menu_fill"
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"✨ Анимация: {anim_title}", callback_data="menu_anim:0"
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔤 Шрифт: {font_title}", callback_data="menu_fonts"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📦 Мой эмодзи-пак", callback_data="menu_pack"
                )
            ],
        ]
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    settings = get_user_settings(message.from_user.id)
    text = (
        "👋 <b>Генератор векторных анимированных эмодзи (.TGS)</b>\n\n"
        "Просто отправь мне любой текст (1–3 строки), и я превращу его в анимированный "
        "векторный эмодзи-стикер 100×100 (60 FPS) и добавлю в твой личный эмодзи-пак!\n\n"
        "Настрой стиль кнопками ниже:"
    )
    await message.answer(text, reply_markup=main_menu_kb(settings), parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "back_main")
async def cb_back_main(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    settings = get_user_settings(callback.from_user.id)
    await callback.message.edit_text(
        "⚙️ <b>Главное меню настроек</b>\nОтправь текст для генерации эмодзи:",
        reply_markup=main_menu_kb(settings),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "menu_fill")
async def cb_menu_fill(callback: CallbackQuery) -> None:
    buttons = []
    row = []
    for key, val in FILL_MODES.items():
        row.append(InlineKeyboardButton(text=val["name"], callback_data=f"set_fill:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")])
    await callback.message.edit_text(
        "🎨 <b>Выберите стиль заливки или градиента:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("set_fill:"))
async def cb_set_fill(callback: CallbackQuery) -> None:
    fill_key = callback.data.split(":", 1)[1]
    if fill_key in FILL_MODES:
        update_user_setting(callback.from_user.id, "fill_mode", fill_key)
    settings = get_user_settings(callback.from_user.id)
    await callback.message.edit_text(
        "✅ Заливка обновлена! Отправь текст для генерации:",
        reply_markup=main_menu_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("menu_anim:"))
async def cb_menu_anim(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":")[1])
    per_page = 10
    all_items = list(ANIMATIONS.items())
    total_pages = math.ceil(len(all_items) / per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = all_items[page * per_page : (page + 1) * per_page]

    buttons = []
    for aid, name in chunk:
        buttons.append(
            [InlineKeyboardButton(text=f"{aid}. {name}", callback_data=f"set_anim:{aid}")]
        )

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"menu_anim:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"menu_anim:{page + 1}"))
    buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")])

    await callback.message.edit_text(
        "✨ <b>Выберите анимацию (51 вариант):</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("set_anim:"))
async def cb_set_anim(callback: CallbackQuery) -> None:
    aid = int(callback.data.split(":")[1])
    if aid in ANIMATIONS:
        update_user_setting(callback.from_user.id, "anim_id", aid)
    settings = get_user_settings(callback.from_user.id)
    await callback.message.edit_text(
        "✅ Анимация обновлена! Отправь текст для генерации:",
        reply_markup=main_menu_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data == "menu_fonts")
async def cb_menu_fonts(callback: CallbackQuery) -> None:
    fonts = get_user_fonts(callback.from_user.id)
    buttons = [
        [InlineKeyboardButton(text="🖥 Системный (По умолчанию)", callback_data="set_font:system")]
    ]
    for f in fonts:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"🔤 {f['font_name']}", callback_data=f"set_font:{f['id']}"
                )
            ]
        )
    buttons.append(
        [InlineKeyboardButton(text="➕ Загрузить .TTF / .OTF", callback_data="upload_font")]
    )
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")])

    await callback.message.edit_text(
        "🔤 <b>Управление шрифтами:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("set_font:"))
async def cb_set_font(callback: CallbackQuery) -> None:
    val = callback.data.split(":", 1)[1]
    if val == "system":
        update_user_setting(callback.from_user.id, "font_name", "system")
    else:
        fonts = get_user_fonts(callback.from_user.id)
        for f in fonts:
            if str(f["id"]) == val:
                update_user_setting(callback.from_user.id, "font_name", f["font_name"])
                break
    settings = get_user_settings(callback.from_user.id)
    await callback.message.edit_text(
        "✅ Шрифт выбран! Отправь текст для генерации:",
        reply_markup=main_menu_kb(settings),
    )
    await callback.answer()


@router.callback_query(F.data == "upload_font")
async def cb_upload_font(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BotStates.waiting_font)
    await callback.message.edit_text(
        "📤 Отправь файл шрифта в формате <b>.ttf</b> или <b>.otf</b> документом.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="back_main")]]
        ),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.message(BotStates.waiting_font, F.document)
async def handle_font_upload(message: Message, state: FSMContext, bot: Bot) -> None:
    doc = message.document
    if not doc.file_name or not doc.file_name.lower().endswith((".ttf", ".otf")):
        await message.answer("⚠️ Пожалуйста, отправь файл с расширением .ttf или .otf")
        return

    safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", doc.file_name)
    save_path = FONTS_DIR / f"{message.from_user.id}_{safe_name}"
    file_info = await bot.get_file(doc.file_id)
    await bot.download_file(file_info.file_path, destination=save_path)

    try:
        TTFont(str(save_path))
    except Exception:
        save_path.unlink(missing_ok=True)
        await message.answer("❌ Не удалось прочитать файл шрифта. Проверь корректность файла.")
        return

    clean_title = Path(doc.file_name).stem[:24]
    add_user_font(message.from_user.id, clean_title, str(save_path))
    update_user_setting(message.from_user.id, "font_name", clean_title)
    await state.clear()

    settings = get_user_settings(message.from_user.id)
    await message.answer(
        f"✅ Шрифт <b>{clean_title}</b> успешно загружен и активирован!",
        reply_markup=main_menu_kb(settings),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "menu_pack")
async def cb_menu_pack(callback: CallbackQuery, bot: Bot) -> None:
    settings = get_user_settings(callback.from_user.id)
    me = await bot.get_me()
    pack_name = settings.get("pack_name") or f"emoji_{callback.from_user.id}_by_{me.username}"
    link = f"https://t.me/addemoji/{pack_name}"
    await callback.message.edit_text(
        f"📦 <b>Твой персональный эмодзи-пак:</b>\n{link}\n\n"
        "Все новые текстовые эмодзи автоматически добавляются в этот набор.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")]]
        ),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text_to_emoji(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    settings = get_user_settings(user_id)
    text = message.text.strip()
    if len(text) > 45:
        await message.answer("⚠️ Слишком длинный текст. Максимум 45 символов (до 3 строк).")
        return

    font_path = find_default_font()
    if settings["font_name"] != "system":
        for f in get_user_fonts(user_id):
            if f["font_name"] == settings["font_name"] and os.path.exists(f["file_path"]):
                font_path = f["file_path"]
                break

    if not font_path:
        await message.answer("❌ Системный шрифт не найден на сервере. Загрузите свой .ttf шрифт.")
        return

    status_msg = await message.answer("⏳ Генерирую векторный .TGS эмодзи...")

    try:
        tgs_data = generate_tgs_bytes(
            text=text,
            font_path=font_path,
            fill_mode=settings["fill_mode"],
            anim_id=settings["anim_id"],
        )
    except Exception as e:
        logger.exception("TGS generation error")
        await status_msg.edit_text(f"❌ Ошибка генерации: {e}")
        return

    me = await bot.get_me()
    pack_name = settings.get("pack_name") or f"emoji_{user_id}_by_{me.username}"
    pack_title = f"Text Emoji by @{me.username}"

    sticker_file = BufferedInputFile(tgs_data, filename="emoji.tgs")
    input_sticker = InputSticker(
        sticker=sticker_file,
        emoji_list=["✨"],
        format="animated",
    )

    pack_url = f"https://t.me/addemoji/{pack_name}"
    pack_ok = False

    try:
        await bot.add_sticker_to_set(
            user_id=user_id,
            name=pack_name,
            sticker=input_sticker,
        )
        pack_ok = True
    except Exception:
        try:
            sticker_file_retry = BufferedInputFile(tgs_data, filename="emoji.tgs")
            input_sticker_retry = InputSticker(
                sticker=sticker_file_retry,
                emoji_list=["✨"],
                format="animated",
            )
            await bot.create_new_sticker_set(
                user_id=user_id,
                name=pack_name,
                title=pack_title,
                stickers=[input_sticker_retry],
                sticker_type="custom_emoji",
            )
            update_user_setting(user_id, "pack_name", pack_name)
            pack_ok = True
        except Exception as e:
            logger.warning(f"Sticker set error: {e}")

    await status_msg.delete()

    doc_file = BufferedInputFile(tgs_data, filename="custom_emoji.tgs")
    caption = (
        f"✅ <b>Готово!</b>\n"
        f"📦 Добавлено в пак: {pack_url}"
        if pack_ok
        else "✅ <b>Файл .TGS сгенерирован!</b> (Проверьте права бота на создание эмодзи-паков)"
    )
    await message.answer_document(
        document=doc_file,
        caption=caption,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_kb(settings),
    )


async def main() -> None:
    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
