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


def _subpixel_marching_squares(grid: list[list[float]], level: float = 0.5) -> list[list[tuple[float, float]]]:
    h = len(grid)
    w = len(grid[0]) if h > 0 else 0
    if w < 2 or h < 2:
        return []

    def interp(v1: float, v2: float) -> float:
        dv = v2 - v1
        if abs(dv) < 1e-6:
            return 0.5
        t = (level - v1) / dv
        return max(0.0, min(1.0, t))

    segments = []
    for y in range(h - 1):
        row0 = grid[y]
        row1 = grid[y + 1]
        for x in range(w - 1):
            tl = row0[x]
            tr = row0[x + 1]
            br = row1[x + 1]
            bl = row1[x]

            idx = 0
            if tl >= level:
                idx |= 1
            if tr >= level:
                idx |= 2
            if br >= level:
                idx |= 4
            if bl >= level:
                idx |= 8

            if idx == 0 or idx == 15:
                continue

            def edge_pt(edge: int) -> tuple[float, float]:
                if edge == 0:
                    return (round(x + interp(tl, tr), 3), float(y))
                if edge == 1:
                    return (float(x + 1), round(y + interp(tr, br), 3))
                if edge == 2:
                    return (round(x + interp(bl, br), 3), float(y + 1))
                return (float(x), round(y + interp(tl, bl), 3))

            if idx in (1, 14):
                segments.append((edge_pt(3), edge_pt(0)))
            elif idx in (2, 13):
                segments.append((edge_pt(0), edge_pt(1)))
            elif idx in (3, 12):
                segments.append((edge_pt(3), edge_pt(1)))
            elif idx in (4, 11):
                segments.append((edge_pt(1), edge_pt(2)))
            elif idx == 5:
                segments.append((edge_pt(3), edge_pt(0)))
                segments.append((edge_pt(1), edge_pt(2)))
            elif idx in (6, 9):
                segments.append((edge_pt(0), edge_pt(2)))
            elif idx in (7, 8):
                segments.append((edge_pt(3), edge_pt(2)))
            elif idx == 10:
                segments.append((edge_pt(0), edge_pt(1)))
                segments.append((edge_pt(3), edge_pt(2)))

    if not segments:
        return []

    adj: dict[tuple[float, float], list[tuple[float, float]]] = {}
    for p1, p2 in segments:
        if p1 == p2:
            continue
        adj.setdefault(p1, []).append(p2)
        adj.setdefault(p2, []).append(p1)

    visited_edges = set()
    loops = []

    for start_pt in adj:
        for nxt in adj[start_pt]:
            edge_key = (start_pt, nxt) if start_pt < nxt else (nxt, start_pt)
            if edge_key in visited_edges:
                continue
            loop = [start_pt]
            curr = nxt
            prev = start_pt
            visited_edges.add(edge_key)

            while curr != start_pt:
                loop.append(curr)
                neighbors = adj.get(curr, [])
                next_pt = None
                for cand in neighbors:
                    if cand == prev:
                        continue
                    ek = (curr, cand) if curr < cand else (cand, curr)
                    if ek not in visited_edges:
                        next_pt = cand
                        visited_edges.add(ek)
                        break
                if next_pt is None:
                    break
                prev, curr = curr, next_pt

            if len(loop) >= 4:
                loops.append(loop)

    return loops


def _rdp(points: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    if len(points) < 3:
        return points
    start = points[0]
    end = points[-1]
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    line_len = math.hypot(dx, dy)

    max_dist = -1.0
    max_idx = 0
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if line_len < 1e-6:
            dist = math.hypot(px - start[0], py - start[1])
        else:
            dist = abs(dy * px - dx * py + end[0] * start[1] - end[1] * start[0]) / line_len
        if dist > max_dist:
            max_dist = dist
            max_idx = i

    if max_dist > eps:
        left = _rdp(points[: max_idx + 1], eps)
        right = _rdp(points[max_idx:], eps)
        return left[:-1] + right
    return [start, end]


def _simplify_closed_loop(loop: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    if len(loop) < 5:
        return loop
    n = len(loop)
    idx1 = 0
    idx2 = n // 2
    part1 = loop[idx1 : idx2 + 1]
    part2 = loop[idx2:] + [loop[idx1]]
    s1 = _rdp(part1, eps)
    s2 = _rdp(part2, eps)
    res = s1[:-1] + s2[:-1]
    return res if len(res) >= 3 else loop


def _signed_area(pts: list[tuple[float, float]]) -> float:
    area = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return area * 0.5


def _point_in_poly(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1):
            inside = not inside
    return inside


def _orient_loops_for_holes(loops: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Orients outer contours clockwise and inner holes counter-clockwise so rlottie renders holes cleanly."""
    oriented = []
    for i, lp in enumerate(loops):
        sample_pt = lp[0]
        depth = 0
        for j, other in enumerate(loops):
            if i == j:
                continue
            if abs(_signed_area(other)) > abs(_signed_area(lp)) and _point_in_poly(sample_pt, other):
                depth += 1
        area = _signed_area(lp)
        if depth % 2 == 0:
            oriented.append(lp if area > 0 else list(reversed(lp)))
        else:
            oriented.append(lp if area < 0 else list(reversed(lp)))
    return oriented


def _points_to_bezier_shape(
    pts: list[tuple[float, float]],
    scale_x: float,
    scale_y: float,
    ox: float,
    oy: float,
) -> dict:
    n = len(pts)
    vertices = []
    in_tangents = []
    out_tangents = []

    scaled = [
        (round(ox + x * scale_x, 2), round(oy + y * scale_y, 2))
        for x, y in pts
    ]

    for i in range(n):
        p_prev = scaled[(i - 1) % n]
        p_curr = scaled[i]
        p_next = scaled[(i + 1) % n]

        v1x = p_prev[0] - p_curr[0]
        v1y = p_prev[1] - p_curr[1]
        v2x = p_next[0] - p_curr[0]
        v2y = p_next[1] - p_curr[1]

        len1 = math.hypot(v1x, v1y)
        len2 = math.hypot(v2x, v2y)

        vertices.append([p_curr[0], p_curr[1]])

        if len1 < 1e-4 or len2 < 1e-4:
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
            continue

        cos_angle = (v1x * v2x + v1y * v2y) / (len1 * len2)
        cos_angle = max(-1.0, min(1.0, cos_angle))
        angle_deg = math.degrees(math.acos(cos_angle))

        if angle_deg < 138.0:
            in_tangents.append([0.0, 0.0])
            out_tangents.append([0.0, 0.0])
        else:
            tx = p_next[0] - p_prev[0]
            ty = p_next[1] - p_prev[1]
            tlen = math.hypot(tx, ty)
            if tlen < 1e-4:
                in_tangents.append([0.0, 0.0])
                out_tangents.append([0.0, 0.0])
            else:
                ux, uy = tx / tlen, ty / tlen
                h_in = min(len1 * 0.25, 10.0)
                h_out = min(len2 * 0.25, 10.0)
                in_tangents.append([round(-ux * h_in, 2), round(-uy * h_in, 2)])
                out_tangents.append([round(ux * h_out, 2), round(uy * h_out, 2)])

    return {
        "ty": "sh",
        "d": 1,
        "ks": {
            "a": 0,
            "k": {
                "i": in_tangents,
                "o": out_tangents,
                "v": vertices,
                "c": True,
            },
        },
        "nm": "Path",
    }


def trace_contours_to_shapes(
    img: Image.Image, grid_size: int, max_colors: int, canvas_target: int, rdp_eps: float
) -> list:
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    pad = 4
    inner_size = grid_size - pad * 2
    scale_in = inner_size / max(img.width, img.height)
    nw = max(2, int(round(img.width * scale_in)))
    nh = max(2, int(round(img.height * scale_in)))

    ss_w, ss_h = nw * 2, nh * 2
    resized_ss = img.resize((ss_w, ss_h), Image.Resampling.LANCZOS)
    resized = resized_ss.resize((nw, nh), Image.Resampling.LANCZOS)

    work = Image.new("RGBA", (grid_size, grid_size), (0, 0, 0, 0))
    px_off = (grid_size - nw) // 2
    py_off = (grid_size - nh) // 2
    work.paste(resized, (px_off, py_off))

    alpha_img = work.getchannel("A").filter(ImageFilter.GaussianBlur(radius=0.35))
    a_px = alpha_img.load()

    rgb_img = work.convert("RGB")
    quant = rgb_img.quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT)
    palette = quant.getpalette()
    q_px = quant.load()

    color_counts: dict[int, int] = {}
    for y in range(grid_size):
        for x in range(grid_size):
            if a_px[x, y] >= 120:
                c = q_px[x, y]
                color_counts[c] = color_counts.get(c, 0) + 1

    if not color_counts:
        return []

    sorted_colors = sorted(color_counts.items(), key=lambda item: item[1], reverse=True)

    scale_out = canvas_target / grid_size
    offset_canvas = (512.0 - canvas_target) / 2.0

    shapes = []

    dom_idx = sorted_colors[0][0]
    alpha_grid = [
        [a_px[x, y] / 255.0 for x in range(grid_size)]
        for y in range(grid_size)
    ]
    raw_base_loops = _subpixel_marching_squares(alpha_grid, level=0.50)
    simp_base_loops = []
    for lp in raw_base_loops:
        simp = _simplify_closed_loop(lp, rdp_eps)
        if len(simp) >= 3 and abs(_signed_area(simp)) >= 0.35:
            simp_base_loops.append(simp)

    oriented_base = _orient_loops_for_holes(simp_base_loops)
    base_items = [
        _points_to_bezier_shape(lp, scale_out, scale_out, offset_canvas, offset_canvas)
        for lp in oriented_base
    ]

    if base_items:
        r = palette[dom_idx * 3] / 255.0
        g = palette[dom_idx * 3 + 1] / 255.0
        b = palette[dom_idx * 3 + 2] / 255.0
        base_items.append({
            "ty": "mm",
            "mm": 1,
            "nm": "MergePaths",
        })
        base_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 2,
            "nm": "Fill",
        })
        base_items.append({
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
            "it": base_items,
            "nm": "BaseSilhouette",
            "np": len(base_items),
            "cix": 2,
            "ix": 1,
        })

    total_solid = sum(color_counts.values())
    for idx, (c_idx, count) in enumerate(sorted_colors[1:], start=2):
        if count < max(8, int(total_solid * 0.015)):
            continue
        mask_img = Image.new("L", (grid_size, grid_size), 0)
        m_px = mask_img.load()
        for y in range(grid_size):
            for x in range(grid_size):
                if a_px[x, y] >= 120 and q_px[x, y] == c_idx:
                    m_px[x, y] = 255

        smooth_mask = mask_img.filter(ImageFilter.GaussianBlur(radius=0.35))
        sm_px = smooth_mask.load()
        c_grid = [
            [sm_px[x, y] / 255.0 for x in range(grid_size)]
            for y in range(grid_size)
        ]

        raw_c_loops = _subpixel_marching_squares(c_grid, level=0.50)
        simp_c_loops = []
        for lp in raw_c_loops:
            simp = _simplify_closed_loop(lp, rdp_eps * 1.1)
            if len(simp) >= 3 and abs(_signed_area(simp)) >= 0.45:
                simp_c_loops.append(simp)

        if not simp_c_loops:
            continue

        oriented_c = _orient_loops_for_holes(simp_c_loops)
        c_items = [
            _points_to_bezier_shape(lp, scale_out, scale_out, offset_canvas, offset_canvas)
            for lp in oriented_c
        ]

        r = palette[c_idx * 3] / 255.0
        g = palette[c_idx * 3 + 1] / 255.0
        b = palette[c_idx * 3 + 2] / 255.0

        c_items.append({
            "ty": "mm",
            "mm": 1,
            "nm": "MergePaths",
        })
        c_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": [round(r, 3), round(g, 3), round(b, 3), 1]},
            "o": {"a": 0, "k": 100},
            "r": 2,
            "nm": "Fill",
        })
        c_items.append({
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
            "it": c_items,
            "nm": f"ColorLayer_{idx}",
            "np": len(c_items),
            "cix": 2,
            "ix": idx,
        })

    return shapes


def make_tgs_keyframes(frames: list[tuple[int, list]], ease: bool = True) -> dict:
    """Builds strict Telegram TGS keyframes with mandatory 'i', 'o', and 'e' fields."""
    kfs = []
    for idx in range(len(frames) - 1):
        t_curr, s_curr = frames[idx]
        _, s_next = frames[idx + 1]
        dim = len(s_curr)
        if ease:
            i_val = {"x": [0.42] * dim, "y": [1.0] * dim}
            o_val = {"x": [0.58] * dim, "y": [0.0] * dim}
        else:
            i_val = {"x": [0.0] * dim, "y": [0.0] * dim}
            o_val = {"x": [1.0] * dim, "y": [1.0] * dim}
        kfs.append({
            "t": t_curr,
            "s": s_curr,
            "e": s_next,
            "i": i_val,
            "o": o_val,
        })
    last_t, last_s = frames[-1]
    kfs.append({"t": last_t, "s": last_s})
    return {"a": 1, "k": kfs}


def normalize_ks_for_tgs(raw_ks: dict) -> dict:
    """Ensures any Groq-generated ks object obeys Telegram's strict rlottie TGS schema."""
    defaults = {
        "o": {"a": 0, "k": 100},
        "r": {"a": 0, "k": 0},
        "p": {"a": 0, "k": [256, 256, 0]},
        "a": {"a": 0, "k": [256, 256, 0]},
        "s": {"a": 0, "k": [100, 100, 100]},
    }
    clean = {}
    for prop in ("o", "r", "p", "a", "s"):
        val = raw_ks.get(prop, defaults[prop])
        if not isinstance(val, dict) or "a" not in val or "k" not in val:
            clean[prop] = defaults[prop]
            continue
        if val["a"] == 0:
            clean[prop] = {"a": 0, "k": val["k"]}
        else:
            k_list = val["k"]
            if not isinstance(k_list, list) or len(k_list) < 2:
                clean[prop] = defaults[prop]
                continue
            parsed = []
            for item in k_list:
                if not isinstance(item, dict) or "t" not in item or "s" not in item:
                    continue
                s_val = item["s"]
                if not isinstance(s_val, list):
                    s_val = [s_val]
                parsed.append((int(item["t"]), s_val))
            if len(parsed) < 2:
                clean[prop] = defaults[prop]
            else:
                parsed.sort(key=lambda x: x[0])
                clean[prop] = make_tgs_keyframes(parsed, ease=True)
    return clean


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
        ], ease=False)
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
        ], ease=False)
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
        base_ks["p"] = make_tgs_keyframes(frames_p, ease=False)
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
        ], ease=False)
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
        (220, 10, 0.42),
        (190, 8, 0.50),
        (160, 8, 0.60),
        (135, 6, 0.72),
        (110, 5, 0.85),
    ]

    last_tgs = b""
    for grid_size, max_colors, rdp_eps in configs:
        shapes = trace_contours_to_shapes(
            clean_img, grid_size, max_colors, canvas_target, rdp_eps
        )
        lottie_doc = {
            "v": "5.5.2",
            "fr": 60,
            "ip": 0,
            "op": 120,
            "w": 512,
            "h": 512,
            "nm": "Sticker512",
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
