import asyncio
import gzip
import io
import json
import logging
import math
import os
import traceback

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import web
from groq import AsyncGroq
from PIL import Image, ImageFilter

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PORT = int(os.getenv("PORT", 10000))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

USER_IMAGES: dict[int, bytes] = {}

PRESETS = {
    "coin": ("🪙 Монетка", "Крутится как монетка", False),
    "flip": ("🤸 Сальто 360°", "Сальто 360", True),
    "giggle": ("😂 Хихикает", "Хихикает", True),
    "jump": ("🥳 Прыжки (желе)", "Прыгает от радости", True),
    "angry": ("😡 Злится (дрожь)", "Злится и дрожит", False),
    "sad": ("😢 Грустный вздох", "Грустный вздох", False),
    "scared": ("😱 Испуг", "Испугался", True),
    "heart": ("💓 Сердцебиение", "Сердцебиение", False),
    "wave": ("🌊 Волна", "Плавная волна", False),
    "fade": ("✨ Появление", "Появление из прозрачности", False),
    "neon": ("💡 Неон", "Неон", False),
    "pendulum": ("⚖️ Маятник", "Маятник", True),
}


def get_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for key, (label, _, _) in PRESETS.items():
        row.append(InlineKeyboardButton(text=label, callback_data=f"anim:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        InlineKeyboardButton(
            text="✍️ Свой текст (просто напиши в чат)",
            callback_data="anim:custom_hint",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def remove_solid_bg(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    w, h = rgba.size
    pixels = rgba.load()

    alpha_extrema = rgba.getchannel("A").getextrema()
    if alpha_extrema and alpha_extrema[0] < 240:
        return rgba

    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    def is_bg(px):
        return abs(px[0] - bg_r) + abs(px[1] - bg_g) + abs(px[2] - bg_b) < 48

    visited = bytearray(w * h)
    stack = []

    for x in range(w):
        for y in (0, h - 1):
            if is_bg(pixels[x, y]):
                stack.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if is_bg(pixels[x, y]):
                stack.append((x, y))

    while stack:
        cx, cy = stack.pop()
        idx = cy * w + cx
        if visited[idx]:
            continue
        visited[idx] = 1
        if is_bg(pixels[cx, cy]):
            pixels[cx, cy] = (0, 0, 0, 0)
            if cx > 0:
                stack.append((cx - 1, cy))
            if cx < w - 1:
                stack.append((cx + 1, cy))
            if cy > 0:
                stack.append((cx, cy - 1))
            if cy < h - 1:
                stack.append((cx, cy + 1))

    return rgba


def _rdp(points: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    if len(points) < 4:
        return points
    dmax = 0.0
    idx = 0
    x1, y1 = points[0]
    x2, y2 = points[-1]
    dx = x2 - x1
    dy = y2 - y1
    norm = math.hypot(dx, dy)
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if norm == 0:
            d = math.hypot(px - x1, py - y1)
        else:
            d = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / norm
        if d > dmax:
            dmax = d
            idx = i
    if dmax > eps:
        left = _rdp(points[: idx + 1], eps)
        right = _rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


def _extract_subpixel_contours(
    mask_img: Image.Image, level: float, scale: float, ox: float, oy: float, rdp_eps: float
) -> list[list[tuple[float, float]]]:
    w, h = mask_img.size
    pw = w + 2
    ph = h + 2
    padded = Image.new("L", (pw, ph), 0)
    padded.paste(mask_img, (1, 1))
    px = padded.load()

    vals = [[px[x, y] / 255.0 for x in range(pw)] for y in range(ph)]

    adj: dict[int, list[int]] = {}
    edge_pos: dict[int, tuple[float, float]] = {}

    def get_h_edge(x: int, y: int) -> int:
        eid = 2 * (y * pw + x)
        if eid not in edge_pos:
            v0 = vals[y][x]
            v1 = vals[y][x + 1]
            t = (level - v0) / (v1 - v0) if abs(v1 - v0) > 1e-6 else 0.5
            t = max(0.05, min(0.95, t))
            edge_pos[eid] = (x + t - 1.0, y - 1.0)
        return eid

    def get_v_edge(x: int, y: int) -> int:
        eid = 2 * (y * pw + x) + 1
        if eid not in edge_pos:
            v0 = vals[y][x]
            v1 = vals[y + 1][x]
            t = (level - v0) / (v1 - v0) if abs(v1 - v0) > 1e-6 else 0.5
            t = max(0.05, min(0.95, t))
            edge_pos[eid] = (x - 1.0, y + t - 1.0)
        return eid

    def add_seg(e1: int, e2: int):
        if e1 == e2:
            return
        adj.setdefault(e1, []).append(e2)
        adj.setdefault(e2, []).append(e1)

    for y in range(ph - 1):
        row0 = vals[y]
        row1 = vals[y + 1]
        for x in range(pw - 1):
            c0 = 1 if row0[x] >= level else 0
            c1 = 2 if row0[x + 1] >= level else 0
            c2 = 4 if row1[x + 1] >= level else 0
            c3 = 8 if row1[x] >= level else 0
            code = c0 | c1 | c2 | c3
            if code == 0 or code == 15:
                continue
            if code in (1, 14):
                add_seg(get_v_edge(x, y), get_h_edge(x, y))
            elif code in (2, 13):
                add_seg(get_h_edge(x, y), get_v_edge(x + 1, y))
            elif code in (4, 11):
                add_seg(get_v_edge(x + 1, y), get_h_edge(x, y + 1))
            elif code in (8, 7):
                add_seg(get_h_edge(x, y + 1), get_v_edge(x, y))
            elif code in (3, 12):
                add_seg(get_v_edge(x, y), get_v_edge(x + 1, y))
            elif code in (6, 9):
                add_seg(get_h_edge(x, y), get_h_edge(x, y + 1))
            elif code == 5:
                center = 0.25 * (row0[x] + row0[x + 1] + row1[x + 1] + row1[x])
                if center >= level:
                    add_seg(get_v_edge(x, y), get_h_edge(x, y + 1))
                    add_seg(get_h_edge(x, y), get_v_edge(x + 1, y))
                else:
                    add_seg(get_v_edge(x, y), get_h_edge(x, y))
                    add_seg(get_v_edge(x + 1, y), get_h_edge(x, y + 1))
            elif code == 10:
                center = 0.25 * (row0[x] + row0[x + 1] + row1[x + 1] + row1[x])
                if center >= level:
                    add_seg(get_v_edge(x, y), get_h_edge(x, y))
                    add_seg(get_v_edge(x + 1, y), get_h_edge(x, y + 1))
                else:
                    add_seg(get_v_edge(x, y), get_h_edge(x, y + 1))
                    add_seg(get_h_edge(x, y), get_v_edge(x + 1, y))

    visited_edges: set[int] = set()
    contours: list[list[tuple[float, float]]] = []

    for start_edge in list(adj.keys()):
        if start_edge in visited_edges:
            continue
        loop_ids = []
        curr = start_edge
        prev = None
        while curr is not None and curr not in visited_edges:
            visited_edges.add(curr)
            loop_ids.append(curr)
            nbrs = adj.get(curr, [])
            nxt = None
            for nb in nbrs:
                if nb != prev and nb not in visited_edges:
                    nxt = nb
                    break
            prev = curr
            curr = nxt

        if len(loop_ids) < 6:
            continue

        pts = [
            (ox + edge_pos[eid][0] * scale, oy + edge_pos[eid][1] * scale)
            for eid in loop_ids
        ]
        simplified = _rdp(pts + [pts[0]], rdp_eps)[:-1]
        if len(simplified) >= 3:
            contours.append(simplified)

    return contours


def _points_to_bezier_shape(pts: list[tuple[float, float]], idx: int) -> dict:
    n = len(pts)
    v = []
    in_t = []
    out_t = []

    for k in range(n):
        p_prev = pts[(k - 1) % n]
        p_curr = pts[k]
        p_next = pts[(k + 1) % n]

        v.append([round(p_curr[0], 2), round(p_curr[1], 2)])

        v1x = p_prev[0] - p_curr[0]
        v1y = p_prev[1] - p_curr[1]
        v2x = p_next[0] - p_curr[0]
        v2y = p_next[1] - p_curr[1]

        d1 = math.hypot(v1x, v1y)
        d2 = math.hypot(v2x, v2y)

        if d1 < 1e-4 or d2 < 1e-4:
            in_t.append([0.0, 0.0])
            out_t.append([0.0, 0.0])
            continue

        cos_ang = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (d1 * d2)))
        angle_deg = math.degrees(math.acos(cos_ang))

        if angle_deg < 122.0:
            in_t.append([0.0, 0.0])
            out_t.append([0.0, 0.0])
        else:
            tx = p_next[0] - p_prev[0]
            ty = p_next[1] - p_prev[1]
            tlen = math.hypot(tx, ty)
            if tlen < 1e-4:
                in_t.append([0.0, 0.0])
                out_t.append([0.0, 0.0])
            else:
                ux = tx / tlen
                uy = ty / tlen
                handle_in = min(d1 * 0.28, 12.0)
                handle_out = min(d2 * 0.28, 12.0)
                in_t.append([round(-ux * handle_in, 2), round(-uy * handle_in, 2)])
                out_t.append([round(ux * handle_out, 2), round(uy * handle_out, 2)])

    return {
        "ty": "sh",
        "d": 1,
        "ks": {
            "a": 0,
            "k": {
                "i": in_t,
                "o": out_t,
                "v": v,
                "c": True,
            },
        },
        "nm": f"Path_{idx}",
    }


def trace_contours_to_shapes(
    img: Image.Image, grid_size: int, max_colors: int, canvas_target: int
) -> list:
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    work = Image.new("RGBA", (grid_size, grid_size), (0, 0, 0, 0))
    scale_in = (grid_size * 0.94) / max(img.width, img.height)
    nw = max(4, int(round(img.width * scale_in)))
    nh = max(4, int(round(img.height * scale_in)))
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    ox_in = (grid_size - nw) // 2
    oy_in = (grid_size - nh) // 2
    work.paste(resized, (ox_in, oy_in))

    alpha_raw = work.getchannel("A")
    alpha_smooth = alpha_raw.filter(ImageFilter.GaussianBlur(radius=1.0))

    rgb_quant = work.convert("RGB").quantize(
        colors=max_colors, method=Image.Quantize.MEDIANCUT
    )
    palette = rgb_quant.getpalette()
    q_px = rgb_quant.load()
    a_px = alpha_raw.load()

    counts: dict[int, int] = {}
    for y in range(grid_size):
        for x in range(grid_size):
            if a_px[x, y] >= 96:
                c = q_px[x, y]
                counts[c] = counts.get(c, 0) + 1

    if not counts:
        return []

    sorted_colors = sorted(counts.keys(), key=lambda c: counts[c], reverse=True)
    scale = canvas_target / float(grid_size)
    offset_canvas = (512.0 - canvas_target) / 2.0
    rdp_eps = max(0.85, scale * 0.42)

    shapes = []

    dom_c = sorted_colors[0]
    base_contours = _extract_subpixel_contours(
        alpha_smooth, 0.45, scale, offset_canvas, rdp_eps
    )
    if base_contours:
        r = palette[dom_c * 3] / 255.0
        g = palette[dom_c * 3 + 1] / 255.0
        b = palette[dom_c * 3 + 2] / 255.0
        group_items = [
            _points_to_bezier_shape(cnt, i) for i, cnt in enumerate(base_contours)
        ]
        group_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "nm": "Fill",
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
            "nm": "Transform",
        })
        shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": "BaseLayer",
            "np": len(group_items),
            "cix": 2,
            "bm": 0,
            "ix": 1,
        })

    for idx, c_idx in enumerate(sorted_colors[1:], start=2):
        if counts[c_idx] < 6:
            continue
        cmask = Image.new("L", (grid_size, grid_size), 0)
        cm_px = cmask.load()
        for y in range(grid_size):
            for x in range(grid_size):
                if a_px[x, y] >= 96 and q_px[x, y] == c_idx:
                    cm_px[x, y] = 255

        cmask_smooth = cmask.filter(ImageFilter.GaussianBlur(radius=0.85))
        c_contours = _extract_subpixel_contours(
            cmask_smooth, 0.46, scale, offset_canvas, rdp_eps * 1.15
        )
        if not c_contours:
            continue

        r = palette[c_idx * 3] / 255.0
        g = palette[c_idx * 3 + 1] / 255.0
        b = palette[c_idx * 3 + 2] / 255.0

        group_items = [
            _points_to_bezier_shape(cnt, i) for i, cnt in enumerate(c_contours)
        ]
        group_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 1,
            "nm": "Fill",
        })
        group_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
            "nm": "Transform",
        })
        shapes.append({
            "ty": "gr",
            "it": group_items,
            "nm": f"DetailLayer_{idx}",
            "np": len(group_items),
            "cix": 2,
            "bm": 0,
            "ix": idx,
        })

    return shapes


def make_tgs_keyframes(frames: list[tuple[int, list[float]]]) -> dict:
    """Builds strict Telegram TGS compliant keyframes with explicit i, o, e tangents."""
    if len(frames) <= 1:
        return {"a": 0, "k": frames[0][1] if frames else [0]}

    k_list = []
    for idx in range(len(frames) - 1):
        t_curr, s_curr = frames[idx]
        t_next, s_next = frames[idx + 1]
        dim = len(s_curr)
        k_list.append({
            "t": int(t_curr),
            "s": [round(float(x), 3) for x in s_curr],
            "e": [round(float(x), 3) for x in s_next],
            "i": {"x": [0.42] * dim, "y": [1.0] * dim},
            "o": {"x": [0.58] * dim, "y": [0.0] * dim},
        })
    last_t, last_s = frames[-1]
    k_list.append({
        "t": int(last_t),
        "s": [round(float(x), 3) for x in last_s],
    })
    return {"a": 1, "k": k_list}


def normalize_ks_for_tgs(raw_ks: dict) -> dict:
    """Ensures any ks dictionary (including LLM output) satisfies Telegram TGS rules."""
    defaults = {
        "o": [100.0],
        "r": [0.0],
        "p": [256.0, 256.0, 0.0],
        "a": [256.0, 256.0, 0.0],
        "s": [100.0, 100.0, 100.0],
    }
    clean_ks = {}
    for prop, default_val in defaults.items():
        node = raw_ks.get(prop)
        if not isinstance(node, dict):
            clean_ks[prop] = {"a": 0, "k": default_val if len(default_val) > 1 else default_val[0]}
            continue

        if node.get("a") == 1 and isinstance(node.get("k"), list) and len(node["k"]) >= 2:
            parsed = []
            for kf in node["k"]:
                if not isinstance(kf, dict) or "t" not in kf or "s" not in kf:
                    continue
                s_val = kf["s"] if isinstance(kf["s"], list) else [kf["s"]]
                if prop in ("p", "a") and len(s_val) == 2:
                    s_val = [s_val[0], s_val[1], 0.0]
                elif prop == "s" and len(s_val) == 2:
                    s_val = [s_val[0], s_val[1], 100.0]
                elif prop in ("r", "o") and len(s_val) > 1:
                    s_val = [s_val[0]]
                parsed.append((int(kf["t"]), [float(v) for v in s_val]))
            if len(parsed) >= 2:
                parsed.sort(key=lambda item: item[0])
                clean_ks[prop] = make_tgs_keyframes(parsed)
                continue

        k_val = node.get("k", default_val)
        if prop in ("r", "o"):
            val = float(k_val[0]) if isinstance(k_val, list) else float(k_val)
            clean_ks[prop] = {"a": 0, "k": val}
        else:
            arr = list(k_val) if isinstance(k_val, list) else list(default_val)
            if len(arr) == 2:
                arr.append(100.0 if prop == "s" else 0.0)
            clean_ks[prop] = {"a": 0, "k": [float(v) for v in arr[:3]]}

    return clean_ks


def get_builtin_ks(prompt: str) -> tuple[dict, bool]:
    p = prompt.lower()

    base_ks = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }

    if "монет" in p or "разворот" in p:
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (30, [6, 100, 100]),
            (60, [-100, 100, 100]),
            (90, [-6, 100, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, False

    if "сальто" in p or "кувырок" in p or "оборот" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 270, 0]),
            (60, [256, 210, 0]),
            (120, [256, 270, 0]),
        ])
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (120, [360]),
        ])
        return base_ks, True

    if "хихик" in p or "сме" in p or "весел" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 256, 0]),
            (20, [256, 236, 0]),
            (40, [256, 256, 0]),
            (60, [256, 236, 0]),
            (80, [256, 256, 0]),
            (100, [256, 236, 0]),
            (120, [256, 256, 0]),
        ])
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (30, [-10]),
            (90, [10]),
            (120, [0]),
        ])
        return base_ks, True

    if "прыг" in p or "раду" in p or "желе" in p or "мяч" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 276, 0]),
            (30, [256, 210, 0]),
            (60, [256, 276, 0]),
            (90, [256, 210, 0]),
            (120, [256, 276, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [112, 86, 100]),
            (30, [90, 112, 100]),
            (60, [112, 86, 100]),
            (90, [90, 112, 100]),
            (120, [112, 86, 100]),
        ])
        return base_ks, True

    if "зл" in p or "дрож" in p or "вибр" in p or "тряс" in p:
        frames_p = []
        for t in range(0, 121, 10):
            dx = 0 if t in (0, 120) else (10 if (t // 10) % 2 == 1 else -10)
            frames_p.append((t, [256 + dx, 256, 0]))
        base_ks["p"] = make_tgs_keyframes(frames_p)
        base_ks["s"] = {"a": 0, "k": [104, 104, 100]}
        return base_ks, False

    if "груст" in p or "вздох" in p or "устал" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 250, 0]),
            (65, [256, 278, 0]),
            (120, [256, 250, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (65, [106, 90, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, False

    if "испуг" in p or "шок" in p or "отскок" in p:
        base_ks["p"] = make_tgs_keyframes([
            (0, [256, 266, 0]),
            (15, [256, 218, 0]),
            (80, [256, 222, 0]),
            (120, [256, 266, 0]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [100, 100, 100]),
            (15, [88, 114, 100]),
            (80, [92, 108, 100]),
            (120, [100, 100, 100]),
        ])
        return base_ks, True

    if "сердц" in p or "пульс" in p:
        base_ks["s"] = make_tgs_keyframes([
            (0, [94, 94, 100]),
            (15, [108, 108, 100]),
            (30, [96, 96, 100]),
            (45, [106, 106, 100]),
            (70, [94, 94, 100]),
            (120, [94, 94, 100]),
        ])
        return base_ks, False

    if "появл" in p or "исчез" in p or "fade" in p:
        base_ks["o"] = make_tgs_keyframes([
            (0, [10]),
            (50, [100]),
            (90, [100]),
            (120, [10]),
        ])
        base_ks["s"] = make_tgs_keyframes([
            (0, [85, 85, 100]),
            (50, [100, 100, 100]),
            (120, [85, 85, 100]),
        ])
        return base_ks, False

    if "неон" in p or "мига" in p or "мерц" in p:
        base_ks["o"] = make_tgs_keyframes([
            (0, [100]),
            (20, [30]),
            (40, [100]),
            (60, [25]),
            (80, [100]),
            (120, [100]),
        ])
        return base_ks, False

    if "маятник" in p or "неваляш" in p or "кача" in p:
        base_ks["a"] = {"a": 0, "k": [256, 460, 0]}
        base_ks["p"] = {"a": 0, "k": [256, 460, 0]}
        base_ks["r"] = make_tgs_keyframes([
            (0, [0]),
            (30, [-16]),
            (90, [16]),
            (120, [0]),
        ])
        return base_ks, True

    base_ks["p"] = make_tgs_keyframes([
        (0, [256, 266, 0]),
        (60, [256, 244, 0]),
        (120, [256, 266, 0]),
    ])
    base_ks["r"] = make_tgs_keyframes([
        (0, [-4]),
        (60, [4]),
        (120, [-4]),
    ])
    return base_ks, False


async def ask_groq_ks(prompt: str) -> dict | None:
    if not groq_client:
        return None
    sys_msg = (
        "Ты эксперт по Telegram Lottie TGS (60 FPS, 120 кадров t=0..120, холст 512x512). "
        "Верни ТОЛЬКО валидный JSON объекта 'ks' с ключами 'o', 'r', 'p', 'a', 's'. "
        "Центр: p=[256,256,0], a=[256,256,0], масштаб s=[100,100,100]. "
        "Кадр t=0 и t=120 обязаны совпадать. Без 3D и без markdown."
    )
    try:
        resp = await asyncio.wait_for(
            groq_client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": f"Анимация: {prompt}"},
                ],
                temperature=0.3,
                response_format={"type": "json_object"},
            ),
            timeout=10.0,
        )
        data = json.loads(resp.choices[0].message.content)
        if all(k in data for k in ("o", "r", "p", "a", "s")):
            return normalize_ks_for_tgs(data)
    except Exception as e:
        logging.warning(f"Groq fallback triggered: {e}")
    return None


def build_valid_tgs_bytes(
    image_bytes: bytes, ks_data: dict, wide_motion: bool
) -> bytes:
    raw_img = Image.open(io.BytesIO(image_bytes))
    clean_img = remove_solid_bg(raw_img)
    canvas_target = 440 if wide_motion else 492

    configs = [
        (220, 14),
        (180, 10),
        (140, 8),
        (110, 6),
    ]

    last_tgs = b""
    for grid_size, max_colors in configs:
        shapes = trace_contours_to_shapes(
            clean_img, grid_size, max_colors, canvas_target
        )
        if not shapes:
            shapes = [{
                "ty": "gr",
                "it": [
                    {
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [200, 200]},
                        "p": {"a": 0, "k": [256, 256]},
                        "r": {"a": 0, "k": 24},
                        "nm": "FallbackRect",
                    },
                    {
                        "ty": "fl",
                        "c": {"a": 0, "k": [0.2, 0.7, 1.0, 1]},
                        "o": {"a": 0, "k": 100},
                        "r": 1,
                        "nm": "Fill",
                    },
                    {
                        "ty": "tr",
                        "p": {"a": 0, "k": [0, 0]},
                        "a": {"a": 0, "k": [0, 0]},
                        "s": {"a": 0, "k": [100, 100]},
                        "r": {"a": 0, "k": 0},
                        "o": {"a": 0, "k": 100},
                        "nm": "Transform",
                    },
                ],
                "nm": "FallbackGroup",
                "np": 3,
                "cix": 2,
                "bm": 0,
                "ix": 1,
            }]

        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Emoji512",
            "ddd": 0,
            "tgs": 1,
            "assets": [],
            "layers": [{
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
            }],
        }
        raw_json = json.dumps(lottie_doc, separators=(",", ":")).encode("utf-8")
        last_tgs = gzip.compress(raw_json, compresslevel=9)
        if len(last_tgs) < 62000:
            return last_tgs

    return last_tgs


async def process_and_send(
    chat_id: int, img_bytes: bytes, prompt: str, title: str, is_preset: bool
):
    status = await bot.send_message(
        chat_id,
        f"⏳ Собираю сглаженный векторный .tgs 512×512: <b>{title}</b>...",
        parse_mode="HTML",
    )
    try:
        if is_preset:
            ks_data, wide_motion = get_builtin_ks(prompt)
        else:
            known_words = (
                "монет", "сальто", "кувырок", "хихик", "сме", "прыг", "раду",
                "желе", "мяч", "зл", "дрож", "вибр", "груст", "вздох", "испуг",
                "шок", "сердц", "пульс", "появл", "неон", "мига", "маятник", "волна",
            )
            if any(w in prompt.lower() for w in known_words):
                ks_data, wide_motion = get_builtin_ks(prompt)
            else:
                ai_ks = await ask_groq_ks(prompt)
                if ai_ks:
                    ks_data, wide_motion = ai_ks, True
                else:
                    ks_data, wide_motion = get_builtin_ks(prompt)

        tgs_bytes = await asyncio.to_thread(
            build_valid_tgs_bytes, img_bytes, ks_data, wide_motion
        )
        size_kb = round(len(tgs_bytes) / 1024, 1)

        sticker_file = types.BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await bot.send_sticker(chat_id, sticker_file)
        await status.edit_text(
            f"✅ Готово! Эффект: <b>{title}</b> ({size_kb} КБ, 512×512)\n"
            f"Просто перешли этот стикер в @Stickers!",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(traceback.format_exc())
        await status.edit_text(
            f"❌ Ошибка сборки: <code>{e}</code>", parse_mode="HTML"
        )


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Отправь мне любую картинку (фото или файлом).\n\n"
        "Я вырежу однотонный фон, переведу её в сглаженный вектор 512×512 и покажу меню с 12 готовыми 2D-анимациями "
        "— или ты сможешь написать своё движение текстом!"
    )


@dp.message(F.photo | F.document)
async def handle_image(message: types.Message):
    if message.photo:
        file_id = message.photo[-1].file_id
    elif (
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("image/")
    ):
        file_id = message.document.file_id
    else:
        await message.answer("Отправь, пожалуйста, картинку (фото или файл).")
        return

    file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    img_bytes = buf.getvalue()

    USER_IMAGES[message.from_user.id] = img_bytes

    await message.answer(
        "🎨 Картинку запомнила! Выбери готовую анимацию ниже или просто напиши своё описание в чат:",
        reply_markup=get_keyboard(),
    )

    if message.caption and message.caption.strip():
        cap = message.caption.strip()
        await process_and_send(message.chat.id, img_bytes, cap, cap, is_preset=False)


@dp.callback_query(F.data.startswith("anim:"))
async def handle_preset_callback(callback: types.CallbackQuery):
    key = callback.data.split(":", 1)[1]
    if key == "custom_hint":
        await callback.answer(
            "Просто напиши в чат текстом, как анимировать картинку!", show_alert=True
        )
        return

    img_bytes = USER_IMAGES.get(callback.from_user.id)
    if not img_bytes:
        await callback.answer(
            "Сервер перезапускался и забыл картинку — отправь её ещё раз!",
            show_alert=True,
        )
        return

    await callback.answer()
    label, prompt, _ = PRESETS[key]
    await process_and_send(
        callback.message.chat.id, img_bytes, prompt, label, is_preset=True
    )


@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_prompt(message: types.Message):
    img_bytes = USER_IMAGES.get(message.from_user.id)
    if not img_bytes:
        await message.answer(
            "Сначала отправь картинку, а потом выбери кнопку или напиши описание анимации!"
        )
        return

    prompt = message.text.strip()
    await process_and_send(
        message.chat.id, img_bytes, prompt, prompt, is_preset=False
    )


async def health_check(request):
    return web.Response(text="OK")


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
