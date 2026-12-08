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
  if len(points) < 3:
    return points
  start = points[0]
  end = points[-1]
  dx = end[0] - start[0]
  dy = end[1] - start[1]
  norm = math.hypot(dx, dy)

  max_dist = -1.0
  idx = 0
  for i in range(1, len(points) - 1):
    px, py = points[i]
    if norm == 0.0:
      d = math.hypot(px - start[0], py - start[1])
    else:
      d = abs(dy * px - dx * py + end[0] * start[1] - end[1] * start[0]) / norm
    if d > max_dist:
      max_dist = d
      idx = i

  if max_dist > eps:
    left = _rdp(points[: idx + 1], eps)
    right = _rdp(points[idx:], eps)
    return left[:-1] + right
  return [start, end]


def _simplify_closed_polygon(
    pts: list[tuple[float, float]], eps: float
) -> list[tuple[float, float]]:
  if len(pts) < 4:
    return pts
  cx = sum(p[0] for p in pts) / len(pts)
  cy = sum(p[1] for p in pts) / len(pts)
  start_idx = max(
      range(len(pts)), key=lambda i: (pts[i][0] - cx) ** 2 + (pts[i][1] - cy) ** 2
  )
  rotated = pts[start_idx:] + pts[:start_idx]
  closed = rotated + [rotated[0]]
  simplified = _rdp(closed, eps)
  if len(simplified) > 1 and simplified[0] == simplified[-1]:
    simplified = simplified[:-1]
  return simplified


def _extract_grid_loops(mask: list[list[int]], size: int) -> list[list[tuple[float, float]]]:
  adj: dict[tuple[int, int], list[tuple[int, int]]] = {}

  def add_edge(p1: tuple[int, int], p2: tuple[int, int]):
    adj.setdefault(p1, []).append(p2)

  for y in range(size):
    row = mask[y]
    for x in range(size):
      if not row[x]:
        continue
      if y == 0 or not mask[y - 1][x]:
        add_edge((x, y), (x + 1, y))
      if x == size - 1 or not mask[y][x + 1]:
        add_edge((x + 1, y), (x + 1, y + 1))
      if y == size - 1 or not mask[y + 1][x]:
        add_edge((x + 1, y + 1), (x, y + 1))
      if x == 0 or not mask[y][x - 1]:
        add_edge((x, y + 1), (x, y))

  loops: list[list[tuple[float, float]]] = []
  while adj:
    start = next(iter(adj))
    curr = start
    prev_dir = None
    loop: list[tuple[float, float]] = []
    guard = 0
    max_guard = size * size * 4 + 16

    while guard < max_guard:
      guard += 1
      neighbors = adj.get(curr)
      if not neighbors:
        break
      if len(neighbors) == 1 or prev_dir is None:
        nxt = neighbors.pop(0)
      else:
        best_i = 0
        best_score = -999
        vx, vy = prev_dir
        for i, cand in enumerate(neighbors):
          nx, ny = cand[0] - curr[0], cand[1] - curr[1]
          cross = vx * ny - vy * nx
          dot = vx * nx + vy * ny
          score = 3 if cross > 0 else (2 if dot > 0 else (1 if cross < 0 else 0))
          if score > best_score:
            best_score = score
            best_i = i
        nxt = neighbors.pop(best_i)

      if not neighbors:
        adj.pop(curr, None)

      dx = nxt[0] - curr[0]
      dy = nxt[1] - curr[1]
      if loop and prev_dir == (dx, dy):
        loop[-1] = (float(nxt[0]), float(nxt[1]))
      else:
        if not loop:
          loop.append((float(curr[0]), float(curr[1])))
        loop.append((float(nxt[0]), float(nxt[1])))

      prev_dir = (dx, dy)
      curr = nxt
      if curr == start:
        break

    if len(loop) > 1 and loop[0] == loop[-1]:
      loop.pop()
    if len(loop) >= 3:
      loops.append(loop)

  return loops


def _smooth_diagonals_only(
    pts: list[tuple[float, float]]
) -> list[tuple[float, float]]:
  n = len(pts)
  if n < 4:
    return pts

  out: list[tuple[float, float]] = []
  for i in range(n):
    p_prev = pts[(i - 1) % n]
    p_curr = pts[i]
    p_next = pts[(i + 1) % n]

    len1 = math.hypot(p_curr[0] - p_prev[0], p_curr[1] - p_prev[1])
    len2 = math.hypot(p_next[0] - p_curr[0], p_next[1] - p_curr[1])

    if len1 <= 2.2 and len2 <= 2.2:
      out.append((
          0.25 * p_prev[0] + 0.5 * p_curr[0] + 0.25 * p_next[0],
          0.25 * p_prev[1] + 0.5 * p_curr[1] + 0.25 * p_next[1],
      ))
    else:
      out.append(p_curr)
  return out


def trace_contours_to_shapes(
    img: Image.Image,
    grid_size: int,
    max_colors: int,
    canvas_target: int,
    rdp_eps: float,
) -> list:
  bbox = img.getbbox()
  if bbox:
    img = img.crop(bbox)

  small = Image.new("RGBA", (grid_size, grid_size), (0, 0, 0, 0))
  scale_in = (grid_size * 0.96) / max(img.width, img.height)
  nw = max(1, int(round(img.width * scale_in)))
  nh = max(1, int(round(img.height * scale_in)))
  resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
  ox = (grid_size - nw) // 2
  oy = (grid_size - nh) // 2
  small.paste(resized, (ox, oy))

  alpha_smooth = small.getchannel("A").filter(ImageFilter.GaussianBlur(radius=0.5))
  a_px = alpha_smooth.load()

  rgb_quant = small.convert("RGB").quantize(
      colors=max_colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE
  )
  palette = rgb_quant.getpalette()
  q_px = rgb_quant.load()

  c_map = [[-1] * grid_size for _ in range(grid_size)]
  active_colors: set[int] = set()
  for y in range(grid_size):
    for x in range(grid_size):
      if a_px[x, y] >= 115:
        c_idx = q_px[x, y]
        c_map[y][x] = c_idx
        active_colors.add(c_idx)

  cleaned_map = [row[:] for row in c_map]
  for y in range(1, grid_size - 1):
    for x in range(1, grid_size - 1):
      c = c_map[y][x]
      if c == -1:
        continue
      same = 0
      neighbor_counts: dict[int, int] = {}
      for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
          if dx == 0 and dy == 0:
            continue
          nc = c_map[y + dy][x + dx]
          if nc == c:
            same += 1
          elif nc != -1:
            neighbor_counts[nc] = neighbor_counts.get(nc, 0) + 1
      if same <= 1 and neighbor_counts:
        cleaned_map[y][x] = max(neighbor_counts, key=neighbor_counts.get)
  c_map = cleaned_map

  pixel_step = canvas_target / grid_size
  offset_canvas = (512.0 - canvas_target) / 2.0
  shapes = []

  for idx, c_idx in enumerate(sorted(active_colors)):
    mask = [[0] * grid_size for _ in range(grid_size)]
    for y in range(grid_size):
      for x in range(grid_size):
        if c_map[y][x] == -1:
          continue
        if c_map[y][x] == c_idx:
          mask[y][x] = 1
        elif (
            (x > 0 and c_map[y][x - 1] == c_idx)
            or (y > 0 and c_map[y - 1][x] == c_idx)
        ):
          mask[y][x] = 1

    loops = _extract_grid_loops(mask, grid_size)
    if not loops:
      continue

    group_items = []
    for loop in loops:
      pts = _smooth_diagonals_only(loop)
      pts = _smooth_diagonals_only(pts)
      pts = _simplify_closed_polygon(pts, rdp_eps)
      if len(pts) < 3:
        continue

      vertices = [
          [
              round(offset_canvas + px * pixel_step, 2),
              round(offset_canvas + py * pixel_step, 2),
          ]
          for px, py in pts
      ]
      zeros = [[0, 0]] * len(vertices)

      group_items.append({
          "ty": "sh",
          "d": 1,
          "ks": {
              "a": 0,
              "k": {
                  "i": zeros,
                  "o": zeros,
                  "v": vertices,
                  "c": True,
              },
          },
          "nm": "Path",
      })

    if not group_items:
      continue

    r = palette[c_idx * 3] / 255.0
    g = palette[c_idx * 3 + 1] / 255.0
    b = palette[c_idx * 3 + 2] / 255.0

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
        "nm": f"ColorGroup_{idx}",
        "np": len(group_items),
        "cix": 2,
        "ix": idx + 1,
    })

  return shapes


def make_tgs_keyframes(frames: list[dict], ease: bool = True) -> dict:
  if len(frames) < 2:
    val = frames[0]["s"] if frames else [0]
    return {"a": 0, "k": val}

  out = []
  for idx in range(len(frames) - 1):
    cur = frames[idx]
    nxt = frames[idx + 1]
    s_val = cur["s"] if isinstance(cur["s"], list) else [cur["s"]]
    e_val = nxt["s"] if isinstance(nxt["s"], list) else [nxt["s"]]
    dim = len(s_val)

    if ease:
      i_obj = {"x": [0.42] * dim, "y": [1.0] * dim}
      o_obj = {"x": [0.58] * dim, "y": [0.0] * dim}
    else:
      i_obj = {"x": [0.0] * dim, "y": [0.0] * dim}
      o_obj = {"x": [1.0] * dim, "y": [1.0] * dim}

    out.append({
        "t": int(cur["t"]),
        "s": s_val,
        "e": e_val,
        "i": i_obj,
        "o": o_obj,
    })

  last = frames[-1]
  last_s = last["s"] if isinstance(last["s"], list) else [last["s"]]
  out.append({"t": int(last["t"]), "s": last_s})
  return {"a": 1, "k": out}


def normalize_ks_for_tgs(ks: dict) -> dict:
  defaults = {
      "o": {"a": 0, "k": 100},
      "r": {"a": 0, "k": 0},
      "p": {"a": 0, "k": [256, 256, 0]},
      "a": {"a": 0, "k": [256, 256, 0]},
      "s": {"a": 0, "k": [100, 100, 100]},
  }
  result = {}
  for key, default_val in defaults.items():
    prop = ks.get(key)
    if not isinstance(prop, dict):
      result[key] = default_val
      continue
    if prop.get("a") == 1 and isinstance(prop.get("k"), list) and len(prop["k"]) >= 2:
      cleaned = []
      for kf in prop["k"]:
        if isinstance(kf, dict) and "t" in kf and "s" in kf:
          s_val = kf["s"] if isinstance(kf["s"], list) else [kf["s"]]
          if key in ("p", "a", "s") and len(s_val) == 2:
            s_val = s_val + ([100] if key == "s" else [0])
          cleaned.append({"t": int(kf["t"]), "s": s_val})
      if len(cleaned) >= 2:
        cleaned.sort(key=lambda item: item["t"])
        cleaned[0]["t"] = 0
        cleaned[-1]["t"] = 120
        cleaned[-1]["s"] = list(cleaned[0]["s"])
        result[key] = make_tgs_keyframes(cleaned, ease=True)
      else:
        result[key] = default_val
    else:
      val = prop.get("k", default_val["k"])
      if key in ("p", "a", "s") and isinstance(val, list) and len(val) == 2:
        val = val + ([100] if key == "s" else [0])
      elif key in ("o", "r") and isinstance(val, list):
        val = val[0] if val else 0
      result[key] = {"a": 0, "k": val}
  return result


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
        {"t": 0, "s": [100, 100, 100]},
        {"t": 30, "s": [6, 100, 100]},
        {"t": 60, "s": [-100, 100, 100]},
        {"t": 90, "s": [-6, 100, 100]},
        {"t": 120, "s": [100, 100, 100]},
    ])
    return base_ks, False

  if "сальто" in p or "кувырок" in p or "оборот" in p:
    base_ks["p"] = make_tgs_keyframes([
        {"t": 0, "s": [256, 270, 0]},
        {"t": 60, "s": [256, 210, 0]},
        {"t": 120, "s": [256, 270, 0]},
    ])
    base_ks["r"] = make_tgs_keyframes(
        [
            {"t": 0, "s": [0]},
            {"t": 120, "s": [360]},
        ],
        ease=False,
    )
    return base_ks, True

  if "хихик" in p or "сме" in p or "весел" in p:
    base_ks["p"] = make_tgs_keyframes([
        {"t": 0, "s": [256, 256, 0]},
        {"t": 20, "s": [256, 236, 0]},
        {"t": 40, "s": [256, 256, 0]},
        {"t": 60, "s": [256, 236, 0]},
        {"t": 80, "s": [256, 256, 0]},
        {"t": 100, "s": [256, 236, 0]},
        {"t": 120, "s": [256, 256, 0]},
    ])
    base_ks["r"] = make_tgs_keyframes([
        {"t": 0, "s": [0]},
        {"t": 30, "s": [-10]},
        {"t": 90, "s": [10]},
        {"t": 120, "s": [0]},
    ])
    return base_ks, True

  if "прыг" in p or "раду" in p or "желе" in p or "мяч" in p:
    base_ks["p"] = make_tgs_keyframes([
        {"t": 0, "s": [256, 276, 0]},
        {"t": 30, "s": [256, 210, 0]},
        {"t": 60, "s": [256, 276, 0]},
        {"t": 90, "s": [256, 210, 0]},
        {"t": 120, "s": [256, 276, 0]},
    ])
    base_ks["s"] = make_tgs_keyframes([
        {"t": 0, "s": [112, 86, 100]},
        {"t": 30, "s": [90, 112, 100]},
        {"t": 60, "s": [112, 86, 100]},
        {"t": 90, "s": [90, 112, 100]},
        {"t": 120, "s": [112, 86, 100]},
    ])
    return base_ks, True

  if "зл" in p or "дрож" in p or "вибр" in p or "тряс" in p:
    frames_p = []
    for t in range(0, 121, 10):
      dx = 0 if t in (0, 120) else (10 if (t // 10) % 2 == 1 else -10)
      frames_p.append({"t": t, "s": [256 + dx, 256, 0]})
    base_ks["p"] = make_tgs_keyframes(frames_p, ease=False)
    base_ks["s"] = {"a": 0, "k": [104, 104, 100]}
    return base_ks, False

  if "груст" in p or "вздох" in p or "устал" in p:
    base_ks["p"] = make_tgs_keyframes([
        {"t": 0, "s": [256, 250, 0]},
        {"t": 65, "s": [256, 278, 0]},
        {"t": 120, "s": [256, 250, 0]},
    ])
    base_ks["s"] = make_tgs_keyframes([
        {"t": 0, "s": [100, 100, 100]},
        {"t": 65, "s": [106, 90, 100]},
        {"t": 120, "s": [100, 100, 100]},
    ])
    return base_ks, False

  if "испуг" in p or "шок" in p or "отскок" in p:
    base_ks["p"] = make_tgs_keyframes([
        {"t": 0, "s": [256, 266, 0]},
        {"t": 15, "s": [256, 218, 0]},
        {"t": 80, "s": [256, 222, 0]},
        {"t": 120, "s": [256, 266, 0]},
    ])
    base_ks["s"] = make_tgs_keyframes([
        {"t": 0, "s": [100, 100, 100]},
        {"t": 15, "s": [88, 114, 100]},
        {"t": 80, "s": [92, 108, 100]},
        {"t": 120, "s": [100, 100, 100]},
    ])
    return base_ks, True

  if "сердц" in p or "пульс" in p:
    base_ks["s"] = make_tgs_keyframes([
        {"t": 0, "s": [94, 94, 100]},
        {"t": 15, "s": [108, 108, 100]},
        {"t": 30, "s": [96, 96, 100]},
        {"t": 45, "s": [106, 106, 100]},
        {"t": 70, "s": [94, 94, 100]},
        {"t": 120, "s": [94, 94, 100]},
    ])
    return base_ks, False

  if "появл" in p or "исчез" in p or "fade" in p:
    base_ks["o"] = make_tgs_keyframes([
        {"t": 0, "s": [10]},
        {"t": 50, "s": [100]},
        {"t": 90, "s": [100]},
        {"t": 120, "s": [10]},
    ])
    base_ks["s"] = make_tgs_keyframes([
        {"t": 0, "s": [85, 85, 100]},
        {"t": 50, "s": [100, 100, 100]},
        {"t": 120, "s": [85, 85, 100]},
    ])
    return base_ks, False

  if "неон" in p or "мига" in p or "мерц" in p:
    base_ks["o"] = make_tgs_keyframes(
        [
            {"t": 0, "s": [100]},
            {"t": 20, "s": [30]},
            {"t": 40, "s": [100]},
            {"t": 60, "s": [25]},
            {"t": 80, "s": [100]},
            {"t": 120, "s": [100]},
        ],
        ease=False,
    )
    return base_ks, False

  if "маятник" in p or "неваляш" in p or "кача" in p:
    base_ks["a"] = {"a": 0, "k": [256, 460, 0]}
    base_ks["p"] = {"a": 0, "k": [256, 460, 0]}
    base_ks["r"] = make_tgs_keyframes([
        {"t": 0, "s": [0]},
        {"t": 30, "s": [-16]},
        {"t": 90, "s": [16]},
        {"t": 120, "s": [0]},
    ])
    return base_ks, True

  base_ks["p"] = make_tgs_keyframes([
      {"t": 0, "s": [256, 266, 0]},
      {"t": 60, "s": [256, 244, 0]},
      {"t": 120, "s": [256, 266, 0]},
  ])
  base_ks["r"] = make_tgs_keyframes([
      {"t": 0, "s": [-4]},
      {"t": 60, "s": [4]},
      {"t": 120, "s": [-4]},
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
      (220, 18, 0.65),
      (190, 14, 0.75),
      (160, 12, 0.85),
      (130, 10, 0.95),
      (100, 8, 1.05),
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
      f"⏳ Собираю векторный .tgs 512×512: <b>{title}</b>...",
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
      "Я вырежу однотонный фон, переведу её в вектор 512×512 и покажу меню с 12 готовыми 2D-анимациями "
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
