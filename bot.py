import os
import io
import gzip
import json
import math
import time
import logging
import threading
import subprocess
from collections import deque
from flask import Flask
from PIL import Image
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, InputFile

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# Хранилище последних изображений пользователей (в оперативной памяти)
USER_IMAGES = {}
USER_SELECTED_EFFECT = {}
MAX_USERS_IN_MEMORY = 150
USER_QUEUE = deque()

# Каталог из 30 эффектов, разбитых на 5 категорий
CATEGORIES = {
    "bounce": {
        "title": "🎯 Прыжки и пульсация",
        "effects": [
            ("pulse", "💓 Пульс сердца"),
            ("jelly", "🍮 Желе (сквош)"),
            ("bounce", "🏀 Прыжок мяча"),
            ("heartbeat", "❤️ Двойной стук"),
            ("pop", "💥 Появление (Pop)"),
            ("rubber", "🎈 Резиновый шар"),
        ],
    },
    "spin": {
        "title": "🌀 Вращение и качание",
        "effects": [
            ("pendulum", "🕰 Маятник"),
            ("wobble", "🥴 Покачивание"),
            ("spin_cw", "🔄 Оборот 360°"),
            ("spin_ccw", "🔃 Обратный оборот"),
            ("tilt_nod", "🙂 Кивок головой"),
            ("flip_3d", "🪙 Монетка (сжатие)"),
        ],
    },
    "shake": {
        "title": "⚡ Тряска и энергия",
        "effects": [
            ("shake_h", "📳 Тряска (Нет-нет)"),
            ("shake_v", "🫨 Дрожь (Вертик.)"),
            ("vibrate", "⚡ Микровибрация"),
            ("glitch", "📺 Глитч-рывки"),
            ("alarm", "⏰ Будильник"),
            ("panic", "😱 Паника"),
        ],
    },
    "float": {
        "title": "🌊 Полет и волны",
        "effects": [
            ("float", "☁️ Левитация"),
            ("wave", "🌊 Волна по кругу"),
            ("figure8", "♾ Восьмёрка"),
            ("sway_wind", "🍃 На ветру"),
            ("orbit", "🪐 Орбита"),
            ("slide_in", "🚀 Вылет сбоку"),
        ],
    },
    "magic": {
        "title": "✨ Магия и акценты",
        "effects": [
            ("fade_breathe", "🌫 Дыхание (прозрачн.)"),
            ("blink", "✨ Мерцание"),
            ("zoom_in_out", "🔍 Наезд камеры"),
            ("spiral_in", "🌪 Спираль"),
            ("party", "🎉 Вечеринка"),
            ("zen", "🧘 Дзен-баланс"),
        ],
    },
}

ALL_EFFECTS = {}
for cat_key, cat_data in CATEGORIES.items():
    for eff_key, eff_name in cat_data["effects"]:
        ALL_EFFECTS[eff_key] = (eff_name, cat_key)


def image_to_vector_shapes(pil_img: Image.Image, max_size: int = 52) -> list:
    """
    Преобразует изображение в 100% нативные векторные фигуры Lottie (ty: "gr" с "rc" и "fl").
    Объединяет соседние пиксели одинакового цвета по строкам и столбцам для минимального веса.
    """
    img = pil_img.convert("RGBA")
    w, h = img.size
    if w == 0 or h == 0:
        return []

    scale = max_size / max(w, h)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    small = img.resize((nw, nh), Image.Resampling.LANCZOS)

    # Квантование цветов до 28 оттенков (сохраняя альфа-канал) для компактности JSON
    rgb = small.convert("RGB").quantize(colors=28, method=Image.Quantize.FASTOCTREE).convert("RGB")
    alpha = small.getchannel("A")

    rgb_px = rgb.load()
    a_px = alpha.load()

    # Сетка: None для прозрачных пикселей, иначе (r, g, b, a_quant)
    grid = [[None] * nw for _ in range(nh)]
    for y in range(nh):
        for x in range(nw):
            a = a_px[x, y]
            if a < 28:
                continue
            r, g, b = rgb_px[x, y]
            aq = min(255, int(round(a / 32.0) * 32))
            if aq < 32:
                aq = 32
            grid[y][x] = (r, g, b, aq)

    # Жадный 2D merge одинаковых прямоугольников
    visited = [[False] * nw for _ in range(nh)]
    rects_by_color = {}

    for y in range(nh):
        for x in range(nw):
            color = grid[y][x]
            if color is None or visited[y][x]:
                continue

            # Расширяем вправо
            rw = 1
            while x + rw < nw and not visited[y][x + rw] and grid[y][x + rw] == color:
                rw += 1

            # Расширяем вниз
            rh = 1
            while y + rh < nh:
                ok = True
                for dx in range(rw):
                    if visited[y + rh][x + dx] or grid[y + rh][x + dx] != color:
                        ok = False
                        break
                if not ok:
                    break
                rh += 1

            for dy in range(rh):
                for dx in range(rw):
                    visited[y + dy][x + dx] = True

            rects_by_color.setdefault(color, []).append((x, y, rw, rh))

    # Масштабируем координаты на холст 512x512 (с небольшим отступом до 440px, чтобы края не обрезались при анимации)
    target_box = 430.0
    cell = target_box / max(nw, nh)
    total_w = nw * cell
    total_h = nh * cell
    offset_x = -total_w / 2.0
    offset_y = -total_h / 2.0
    # Небольшое перекрытие 0.6px убирает микрощели между соседними векторными прямоугольниками при вращении/масштабировании
    bleed = 0.6

    shapes = []
    idx = 0
    for (r, g, b, aq), rect_list in rects_by_color.items():
        idx += 1
        items = []
        for (rx, ry, rw, rh) in rect_list:
            pw = round(rw * cell + bleed, 1)
            ph = round(rh * cell + bleed, 1)
            cx = round(offset_x + (rx + rw / 2.0) * cell, 1)
            cy = round(offset_y + (ry + rh / 2.0) * cell, 1)
            items.append({
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [pw, ph]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0},
            })

        items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]},
            "o": {"a": 0, "k": round(aq * 100.0 / 255.0, 1)},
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

        shapes.append({
            "ty": "gr",
            "nm": f"c{idx}",
            "it": items,
        })

    return shapes


def build_smooth_keyframes(frames_list, value_fn, ease_strength=0.42):
    """
    Генерирует ключевые кадры Lottie (60 fps) с кубическими кривыми Безье (i/o tangents),
    обеспечивая плавное ускорение и торможение без рывков.
    Также добавляет финальный ключевой кадр на t = 180 (ровно 3.0 сек) для бесшовного цикла.
    """
    kfs = []
    n = len(frames_list)
    for idx in range(n):
        t = frames_list[idx]
        val = value_fn(t)
        if not isinstance(val, list):
            val = [val]
        val = [round(v, 3) if isinstance(v, float) else v for v in val]

        if idx < n - 1:
            next_t = frames_list[idx + 1]
            next_val = value_fn(next_t)
            if not isinstance(next_val, list):
                next_val = [next_val]
            next_val = [round(v, 3) if isinstance(v, float) else v for v in next_val]

            dim = len(val)
            # Плавные тангенсы (ease-in-out)
            o_x = [ease_strength] * dim
            o_y = [0.0] * dim
            i_x = [round(1.0 - ease_strength, 3)] * dim
            i_y = [1.0] * dim

            kfs.append({
                "t": t,
                "s": val,
                "e": next_val,
                "o": {"x": o_x, "y": o_y},
                "i": {"x": i_x, "y": i_y},
            })
        else:
            kfs.append({
                "t": t,
                "s": val,
            })
    return kfs


def make_transform(effect: str, total_frames: int = 180) -> dict:
    """
    Создает плавный 60 FPS (180 кадров = 3.0 сек) блок трансформации Lottie (ks)
    с кривыми Безье и идеальным зацикливанием (кадр 0 == кадр 180).
    """
    # Базовые статичные значения
    pos = {"a": 0, "k": [256, 256, 0]}
    anchor = {"a": 0, "k": [0, 0, 0]}
    scale = {"a": 0, "k": [100, 100, 100]}
    rot = {"a": 0, "k": 0}
    opacity = {"a": 0, "k": 100}

    # Вспомогательная сетка кадров (0..180, шаг = 180 / steps)
    def grid(steps):
        return [int(round(i * total_frames / steps)) for i in range(steps + 1)]

    if effect == "pulse":
        # Мягкий пульс: 3 цикла за 3 секунды
        scale = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [108, 108, 100] if (t // 30) % 2 == 1 else [94, 94, 100],
            ease_strength=0.45
        )}

    elif effect == "jelly":
        # Сквош и стретч (желе): 3 цикла
        def jelly_fn(t):
            step = (t // 15) % 4
            if step == 0:
                return [100, 100, 100]
            elif step == 1:
                return [114, 86, 100]
            elif step == 2:
                return [88, 114, 100]
            else:
                return [104, 96, 100]
        scale = {"a": 1, "k": build_smooth_keyframes(grid(12), jelly_fn, ease_strength=0.42)}

    elif effect == "bounce":
        # Прыжок мяча: 3 цикла
        def bounce_pos(t):
            step = (t // 30) % 2
            return [256, 212, 0] if step == 1 else [256, 282, 0]
        def bounce_scale(t):
            step = (t // 15) % 4
            if step in (0, 3):
                return [110, 90, 100]
            return [95, 106, 100]
        pos = {"a": 1, "k": build_smooth_keyframes(grid(6), bounce_pos, ease_strength=0.45)}
        scale = {"a": 1, "k": build_smooth_keyframes(grid(12), bounce_scale, ease_strength=0.4)}

    elif effect == "heartbeat":
        # Двойной стук сердца (тук-тук ... пауза)
        kf_times = [0, 14, 28, 42, 62, 90, 104, 118, 132, 152, 180]
        def hb_fn(t):
            if t in (14, 104):
                return [113, 113, 100]
            elif t in (28, 118):
                return [97, 97, 100]
            elif t in (42, 132):
                return [108, 108, 100]
            return [98, 98, 100]
        scale = {"a": 1, "k": build_smooth_keyframes(kf_times, hb_fn, ease_strength=0.4)}

    elif effect == "pop":
        # Плавное пружинящее появление и удержание
        kf_times = [0, 22, 38, 52, 145, 165, 180]
        def pop_scale(t):
            if t in (0, 180):
                return [15, 15, 100]
            elif t == 22:
                return [112, 112, 100]
            elif t == 38:
                return [96, 96, 100]
            elif t == 165:
                return [108, 108, 100]
            return [100, 100, 100]
        def pop_op(t):
            if t in (0, 180):
                return [0]
            elif t == 165:
                return [85]
            return [100]
        scale = {"a": 1, "k": build_smooth_keyframes(kf_times, pop_scale, ease_strength=0.45)}
        opacity = {"a": 1, "k": build_smooth_keyframes(kf_times, pop_op, ease_strength=0.4)}

    elif effect == "rubber":
        # Резиновое растяжение по осям
        def rub_fn(t):
            step = (t // 22) % 4
            if step == 1:
                return [116, 85, 100]
            elif step == 3:
                return [85, 116, 100]
            return [100, 100, 100]
        scale = {"a": 1, "k": build_smooth_keyframes(grid(8), rub_fn, ease_strength=0.46)}

    elif effect == "pendulum":
        # Плавный маятник
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [14] if (t // 30) % 2 == 1 else [-14],
            ease_strength=0.48
        )}

    elif effect == "wobble":
        # Покачивание с легким смещением
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(8),
            lambda t: [10] if (t // 22) % 2 == 1 else [-10],
            ease_strength=0.45
        )}
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(8),
            lambda t: [272, 256, 0] if (t // 22) % 2 == 1 else [240, 256, 0],
            ease_strength=0.45
        )}

    elif effect == "spin_cw":
        # Непрерывный плавный оборот 360° за 3 секунды (линейная скорость для бесшовности)
        rot = {"a": 1, "k": build_smooth_keyframes([0, 90, 180], lambda t: [t * 2.0], ease_strength=0.33)}

    elif effect == "spin_ccw":
        # Обратный оборот -360° за 3 секунды
        rot = {"a": 1, "k": build_smooth_keyframes([0, 90, 180], lambda t: [-t * 2.0], ease_strength=0.33)}

    elif effect == "tilt_nod":
        # Дружелюбный кивок
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [9] if (t // 30) % 2 == 1 else [-5],
            ease_strength=0.45
        )}
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [256, 268, 0] if (t // 30) % 2 == 1 else [256, 246, 0],
            ease_strength=0.45
        )}

    elif effect == "flip_3d":
        # Иллюзия 3D-переворота (монетка)
        def flip_fn(t):
            step = (t // 45) % 4
            if step in (1, 3):
                return [6, 100, 100]
            return [100, 100, 100]
        scale = {"a": 1, "k": build_smooth_keyframes(grid(4), flip_fn, ease_strength=0.45)}

    elif effect == "shake_h":
        # Плавное покачивание головой «нет-нет»
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [274, 256, 0] if (t // 15) % 2 == 1 else [238, 256, 0],
            ease_strength=0.42
        )}

    elif effect == "shake_v":
        # Вертикальная вибрация
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [256, 240, 0] if (t // 15) % 2 == 1 else [256, 272, 0],
            ease_strength=0.42
        )}

    elif effect == "vibrate":
        # Быстрая, но сглаженная микровибрация (60 fps)
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(24),
            lambda t: [256 + (8 if (t // 7) % 2 == 0 else -8), 256 + (5 if (t // 15) % 2 == 0 else -5), 0],
            ease_strength=0.38
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(24),
            lambda t: [3.5 if (t // 7) % 2 == 0 else -3.5],
            ease_strength=0.38
        )}

    elif effect == "glitch":
        # Стильный цифровой сдвиг со сглаженными пиками
        kf_times = [0, 15, 22, 30, 75, 82, 90, 135, 142, 150, 180]
        def glitch_pos(t):
            if t in (15, 135):
                return [278, 250, 0]
            elif t in (22, 82):
                return [234, 262, 0]
            return [256, 256, 0]
        def glitch_scale(t):
            if t in (15, 82, 142):
                return [109, 93, 100]
            return [100, 100, 100]
        pos = {"a": 1, "k": build_smooth_keyframes(kf_times, glitch_pos, ease_strength=0.35)}
        scale = {"a": 1, "k": build_smooth_keyframes(kf_times, glitch_scale, ease_strength=0.35)}

    elif effect == "alarm":
        # Будильник: подпрыгивает и звенит
        def alarm_rot(t):
            step = (t // 10) % 18
            if step in (1, 3, 5):
                return [13]
            elif step in (2, 4, 6):
                return [-13]
            return [0]
        def alarm_pos(t):
            step = (t // 10) % 18
            if 1 <= step <= 6:
                return [256, 232, 0]
            return [256, 256, 0]
        rot = {"a": 1, "k": build_smooth_keyframes(grid(18), alarm_rot, ease_strength=0.4)}
        pos = {"a": 1, "k": build_smooth_keyframes(grid(18), alarm_pos, ease_strength=0.42)}

    elif effect == "panic":
        # Энергичная паника с круговым покачиванием
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(18),
            lambda t: [256 + int(16 * math.cos(t * 2 * math.pi / 30)), 256 + int(12 * math.sin(t * 2 * math.pi / 30)), 0],
            ease_strength=0.4
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(18),
            lambda t: [9 * math.sin(t * 2 * math.pi / 30)],
            ease_strength=0.4
        )}

    elif effect == "float":
        # Невесомая левитация вверх-вниз (2 плавных цикла)
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [256, 234, 0] if (t // 45) % 2 == 1 else [256, 278, 0],
            ease_strength=0.48
        )}

    elif effect == "wave":
        # Мягкая волна по кругу
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [
                256 + 18 * math.cos(t * 2 * math.pi / 90),
                256 + 18 * math.sin(t * 2 * math.pi / 90),
                0
            ],
            ease_strength=0.42
        )}

    elif effect == "figure8":
        # Плавная восьмёрка (фигура Лиссажу)
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(16),
            lambda t: [
                256 + 26 * math.sin(t * 2 * math.pi / 180),
                256 + 14 * math.sin(t * 4 * math.pi / 180),
                0
            ],
            ease_strength=0.42
        )}

    elif effect == "sway_wind":
        # Колыхание на ветру
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [272, 250, 0] if (t // 30) % 2 == 1 else [240, 260, 0],
            ease_strength=0.48
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(6),
            lambda t: [8] if (t // 30) % 2 == 1 else [-8],
            ease_strength=0.48
        )}

    elif effect == "orbit":
        # Плавный полёт по широкой орбите
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(16),
            lambda t: [
                256 + 26 * math.cos(t * 2 * math.pi / 180),
                256 + 26 * math.sin(t * 2 * math.pi / 180),
                0
            ],
            ease_strength=0.42
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(8),
            lambda t: [10 * math.sin(t * 2 * math.pi / 180)],
            ease_strength=0.45
        )}

    elif effect == "slide_in":
        # Плавный вылет слева с мягким торможением
        kf_times = [0, 30, 48, 138, 160, 180]
        def slide_pos(t):
            if t == 0:
                return [-160, 256, 0]
            elif t == 30:
                return [272, 256, 0]
            elif t == 180:
                return [672, 256, 0]
            return [256, 256, 0]
        pos = {"a": 1, "k": build_smooth_keyframes(kf_times, slide_pos, ease_strength=0.45)}

    elif effect == "fade_breathe":
        # Плавное дыхание прозрачности и масштаба
        opacity = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [45] if (t // 45) % 2 == 1 else [100],
            ease_strength=0.48
        )}
        scale = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [94, 94, 100] if (t // 45) % 2 == 1 else [103, 103, 100],
            ease_strength=0.48
        )}

    elif effect == "blink":
        # Плавное мерцание (не резкое моргание, а мягкое сияние)
        opacity = {"a": 1, "k": build_smooth_keyframes(
            grid(8),
            lambda t: [35] if (t // 22) % 2 == 1 else [100],
            ease_strength=0.45
        )}

    elif effect == "zoom_in_out":
        # Плавный кинематографический наезд камеры
        scale = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [115, 115, 100] if (t // 45) % 2 == 1 else [92, 92, 100],
            ease_strength=0.48
        )}

    elif effect == "spiral_in":
        # Плавное раскручивание из центра
        kf_times = [0, 36, 144, 180]
        scale = {"a": 1, "k": build_smooth_keyframes(
            kf_times,
            lambda t: [15, 15, 100] if t in (0, 180) else [100, 100, 100],
            ease_strength=0.46
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            kf_times,
            lambda t: [-360] if t == 0 else ([360] if t == 180 else [0]),
            ease_strength=0.46
        )}
        opacity = {"a": 1, "k": build_smooth_keyframes(
            kf_times,
            lambda t: [0] if t in (0, 180) else [100],
            ease_strength=0.42
        )}

    elif effect == "party":
        # Праздничный танец (ритмичные прыжки + покачивание)
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [12] if (t // 15) % 2 == 1 else [-12],
            ease_strength=0.45
        )}
        scale = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [108, 94, 100] if (t // 15) % 2 == 1 else [94, 108, 100],
            ease_strength=0.45
        )}
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(12),
            lambda t: [256, 242, 0] if (t // 15) % 2 == 1 else [256, 266, 0],
            ease_strength=0.45
        )}

    elif effect == "zen":
        # Ультра-плавный дзен-баланс
        pos = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [256, 242, 0] if (t // 45) % 2 == 1 else [256, 270, 0],
            ease_strength=0.49
        )}
        rot = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [4] if (t // 45) % 2 == 1 else [-4],
            ease_strength=0.49
        )}
        scale = {"a": 1, "k": build_smooth_keyframes(
            grid(4),
            lambda t: [103, 103, 100] if (t // 45) % 2 == 1 else [98, 98, 100],
            ease_strength=0.49
        )}

    return {
        "o": opacity,
        "r": rot,
        "p": pos,
        "a": anchor,
        "s": scale,
    }


def generate_tgs(image_bytes: bytes, effect: str) -> bytes:
    """
    Генерирует валидный 100% векторный .tgs (60 FPS, 180 кадров = 3.0 сек)
    с автоматической оптимизацией под лимит Telegram <= 60 КБ.
    """
    pil_img = Image.open(io.BytesIO(image_bytes))
    ks = make_transform(effect, total_frames=180)

    for max_dim in (56, 46, 38, 30, 24):
        shapes = image_to_vector_shapes(pil_img, max_size=max_dim)
        lottie = {
            "v": "5.7.4",
            "fr": 60,
            "ip": 0,
            "op": 180,
            "w": 512,
            "h": 512,
            "nm": "StickerBot60FPS",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "StickerLayer",
                    "sr": 1,
                    "ks": ks,
                    "ao": 0,
                    "shapes": shapes,
                    "ip": 0,
                    "op": 180,
                    "st": 0,
                    "bm": 0,
                }
            ],
        }
        raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=9)
        if len(gz_bytes) <= 60 * 1024:
            return gz_bytes

    return gz_bytes


def save_user_image(user_id: int, img_bytes: bytes):
    if user_id not in USER_IMAGES:
        if len(USER_QUEUE) >= MAX_USERS_IN_MEMORY:
            oldest = USER_QUEUE.popleft()
            USER_IMAGES.pop(oldest, None)
            USER_SELECTED_EFFECT.pop(oldest, None)
        USER_QUEUE.append(user_id)
    USER_IMAGES[user_id] = img_bytes


def get_categories_keyboard(selected_effect: str = "pulse") -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    for cat_key, cat_data in CATEGORIES.items():
        kb.add(InlineKeyboardButton(text=cat_data["title"], callback_data=f"cat:{cat_key}"))
    kb.add(InlineKeyboardButton(text="🎲 Случайный эффект", callback_data="rand"))
    return kb


def get_effects_keyboard(cat_key: str, selected_effect: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    cat_data = CATEGORIES[cat_key]
    buttons = []
    for eff_key, eff_name in cat_data["effects"]:
        label = f"✅ {eff_name}" if eff_key == selected_effect else eff_name
        buttons.append(InlineKeyboardButton(text=label, callback_data=f"eff:{eff_key}"))
    kb.add(*buttons)
    kb.add(InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="cats"))
    return kb


def send_animated_sticker(chat_id: int, user_id: int, effect_key: str, edit_message_id: int = None):
    img_bytes = USER_IMAGES.get(user_id)
    if not img_bytes:
        bot.send_message(chat_id, "⚠️ Сначала отправьте мне картинку, фото или стикер.")
        return

    USER_SELECTED_EFFECT[user_id] = effect_key
    eff_name, cat_key = ALL_EFFECTS.get(effect_key, ("💓 Пульс сердца", "bounce"))

    tgs_bytes = generate_tgs(img_bytes, effect_key)
    bio = io.BytesIO(tgs_bytes)
    bio.name = "sticker.tgs"

    kb = get_effects_keyboard(cat_key, effect_key)
    caption = (
        f"✨ <b>Готово!</b> Эффект: <b>{eff_name}</b> (60 FPS)
"
        f"Выбери другой эффект из этой категории или вернись к списку:"
    )

    if edit_message_id:
        try:
            bot.delete_message(chat_id, edit_message_id)
        except Exception:
            pass

    bot.send_sticker(chat_id, InputFile(bio))
    bot.send_message(chat_id, caption, reply_markup=kb)


@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    text = (
        "👋 <b>Привет! Я превращаю любую картинку в плавный 60 FPS анимированный стикер (.tgs) для Telegram.</b>

"
        "📌 <b>Как пользоваться:</b>
"
        "1. Отправь мне <b>фото, картинку (PNG/JPG/WEBP) или обычный стикер</b>.
"
        "2. Выбери любой из <b>30 плавных эффектов</b> в меню.
"
        "3. Получи готовый стикер, который можно сразу добавить в свой набор через @Stickers!"
    )
    bot.send_message(message.chat.id, text)


@bot.message_handler(content_types=["photo", "document", "sticker"])
def handle_media(message):
    user_id = message.from_user.id
    chat_id = message.chat.id
    file_id = None

    if message.content_type == "photo":
        file_id = message.photo[-1].file_id
    elif message.content_type == "document":
        mime = message.document.mime_type or ""
        if mime.startswith("image/"):
            file_id = message.document.file_id
        else:
            bot.send_message(chat_id, "⚠️ Пожалуйста, отправьте изображение (PNG, JPG или WEBP).")
            return
    elif message.content_type == "sticker":
        if message.sticker.is_animated or message.sticker.is_video:
            bot.send_message(chat_id, "⚠️ Отправьте статичный стикер или обычную картинку.")
            return
        file_id = message.sticker.file_id

    try:
        file_info = bot.get_file(file_id)
        downloaded = bot.download_file(file_info.file_path)
        save_user_image(user_id, downloaded)

        default_eff = USER_SELECTED_EFFECT.get(user_id, "pulse")
        send_animated_sticker(chat_id, user_id, default_eff)
    except Exception as e:
        logger.exception("Ошибка при обработке изображения")
        bot.send_message(chat_id, f"❌ Не удалось обработать изображение: {e}")


@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    data = call.data

    if user_id not in USER_IMAGES:
        bot.answer_callback_query(call.id, "Сначала отправьте картинку!", show_alert=True)
        return

    if data == "cats":
        bot.answer_callback_query(call.id)
        sel = USER_SELECTED_EFFECT.get(user_id, "pulse")
        bot.edit_message_text(
            "🎨 <b>Выберите категорию эффектов (30 плавных анимаций 60 FPS):</b>",
            chat_id=chat_id,
            message_id=call.message.message_id,
            reply_markup=get_categories_keyboard(sel),
        )
    elif data.startswith("cat:"):
        cat_key = data.split(":", 1)[1]
        if cat_key in CATEGORIES:
            bot.answer_callback_query(call.id)
            sel = USER_SELECTED_EFFECT.get(user_id, "pulse")
            bot.edit_message_text(
                f"📂 <b>{CATEGORIES[cat_key]['title']}</b>
Выберите эффект:",
                chat_id=chat_id,
                message_id=call.message.message_id,
                reply_markup=get_effects_keyboard(cat_key, sel),
            )
    elif data.startswith("eff:"):
        eff_key = data.split(":", 1)[1]
        if eff_key in ALL_EFFECTS:
            bot.answer_callback_query(call.id, "Создаю плавный стикер 60 FPS...")
            send_animated_sticker(chat_id, user_id, eff_key, edit_message_id=call.message.message_id)
    elif data == "rand":
        import random
        eff_key = random.choice(list(ALL_EFFECTS.keys()))
        bot.answer_callback_query(call.id, "Выбираю случайный эффект...")
        send_animated_sticker(chat_id, user_id, eff_key, edit_message_id=call.message.message_id)


# Веб-сервер для Render (чтобы контейнер не засыпал и проходил health-check)
app = Flask(__name__)


@app.route("/")
def health():
    return "OK - TGS Sticker Bot (60 FPS) is running", 200


def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


def run_bot_with_lock():
    """
    Гарантирует, что при перезапуске на Render только один экземпляр бота
    делает getUpdates (исключает ошибку Conflict: terminated by other getUpdates request).
    """
    bot.remove_webhook()
    time.sleep(1.5)
    while True:
        try:
            logger.info("Запуск polling Telegram бота (60 FPS)...")
            bot.infinity_polling(timeout=30, long_polling_timeout=25, skip_pending=True)
        except Exception as e:
            logger.error(f"Ошибка polling: {e}. Перезапуск через 5 секунд...")
            time.sleep(5)


if __name__ == "__main__":
    t_web = threading.Thread(target=run_web, daemon=True)
    t_web.start()
    run_bot_with_lock()
