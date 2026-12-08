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


def _extract_contours(
    mask_grid: list[list[bool]], w: int, h: int
) -> list[list[tuple[float, float]]]:
  """Marching squares contour extraction with 0.5 subpixel midpoints for smooth diagonals."""
  edges: dict[tuple[int, int], list[tuple[int, int]]] = {}

  def add_edge(p1: tuple[int, int], p2: tuple[int, int]):
    edges.setdefault(p1, []).append(p2)

  for y in range(h):
    for x in range(w):
      if not mask_grid[y][x]:
        continue
      top = y > 0 and mask_grid[y - 1][x]
      bottom = y + 1 < h and mask_grid[y + 1][x]
      left = x > 0 and mask_grid[y][x - 1]
      right = x + 1 < w and mask_grid[y][x + 1]

      tl = (2 * x, 2 * y)
      tr = (2 * x + 2, 2 * y)
      br = (2 * x + 2, 2 * y + 2)
      bl = (2 * x, 2 * y + 2)

      tm = (2 * x + 1, 2 * y)
      rm = (2 * x + 2, 2 * y + 1)
      bm = (2 * x + 1, 2 * y + 2)
      lm = (2 * x, 2 * y + 1)

      if not top and not left:
        if x > 0 and y > 0 and mask_grid[y - 1][x - 1]:
          add_edge(lm, tl)
          add_edge(tl, tm)
        else:
          add_edge(lm, tm)
      elif not top:
        add_edge(tl, tm)
      elif not left:
        add_edge(lm, tl)

      if not top and not right:
        if x + 1 < w and y > 0 and mask_grid[y - 1][x + 1]:
          add_edge(tm, tr)
          add_edge(tr, rm)
        else:
          add_edge(tm, rm)
      elif not top:
        add_edge(tm, tr)
      elif not right:
        add_edge(tr, rm)

      if not bottom and not right:
        if x + 1 < w and y + 1 < h and mask_grid[y + 1][x + 1]:
          add_edge(rm, br)
          add_edge(br, bm)
        else:
          add_edge(rm, bm)
      elif not bottom:
        add_edge(br, bm)
      elif not right:
        add_edge(rm, br)

      if not bottom and not left:
        if x > 0 and y + 1 < h and mask_grid[y + 1][x - 1]:
          add_edge(bm, bl)
          add_edge(bl, lm)
        else:
          add_edge(bm, lm)
      elif not bottom:
        add_edge(bm, bl)
      elif not left:
        add_edge(bl, lm)

  contours = []
  while edges:
    start = next(iter(edges))
    poly = [start]
    curr = edges[start].pop()
    if not edges[start]:
      del edges[start]

    while curr != start and curr in edges:
      poly.append(curr)
      nxt = edges[curr].pop()
      if not edges[curr]:
        del edges[curr]
      curr = nxt

    if len(poly) >= 3:
      contours.append([(px / 2.0, py / 2.0) for px, py in poly])

  return contours


def _simplify_rdp(
    points: list[tuple[float, float]], eps: float
) -> list[tuple[float, float]]:
  if len(points) < 3:
    return points

  def perp_dist(pt, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx == 0 and dy == 0:
      return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    proj_x = a[0] + t * dx
    proj_y = a[1] + t * dy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)

  max_d = 0.0
  idx = 0
  for i in range(1, len(points) - 1):
    d = perp_dist(points[i], points[0], points[-1])
    if d > max_d:
      max_d = d
      idx = i

  if max_d > eps:
    left = _simplify_rdp(points[: idx + 1], eps)
    right = _simplify_rdp(points[idx:], eps)
    return left[:-1] + right
  return [points[0], points[-1]]


def _simplify_closed_polygon(
    poly: list[tuple[float, float]], eps: float
) -> list[tuple[float, float]]:
  if len(poly) <= 4:
    return poly
  far_idx = max(
      range(1, len(poly)),
      key=lambda i: (poly[i][0] - poly[0][0]) ** 2
      + (poly[i][1] - poly[0][1]) ** 2,
  )
  part1 = _simplify_rdp(poly[: far_idx + 1], eps)
  part2 = _simplify_rdp(poly[far_idx:] + [poly[0]], eps)
  res = part1[:-1] + part2[:-1]
  return res if len(res) >= 3 else poly


def _chaikin_smooth(
    poly: list[tuple[float, float]], iterations: int = 1
) -> list[tuple[float, float]]:
  pts = poly
  for _ in range(iterations):
    if len(pts) < 3:
      break
    new_pts = []
    n = len(pts)
    for i in range(n):
      p0 = pts[i]
      p1 = pts[(i + 1) % n]
      dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
      if dist > 4.5:
        new_pts.append(
            (0.85 * p0[0] + 0.15 * p1[0], 0.85 * p0[1] + 0.15 * p1[1])
        )
        new_pts.append(
            (0.15 * p0[0] + 0.85 * p1[0], 0.15 * p0[1] + 0.85 * p1[1])
        )
      else:
        new_pts.append(
            (0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1])
        )
        new_pts.append(
            (0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1])
        )
    pts = new_pts
  return pts


def trace_contours_to_shapes(
    img: Image.Image,
    grid_size: int,
    max_colors: int,
    canvas_target: int,
    smooth_level: float = 0.65,
) -> list:
  bbox = img.getbbox()
  if bbox:
    img = img.crop(bbox)

  small = Image.new("RGBA", (grid_size, grid_size), (0, 0, 0, 0))
  scale_in = (grid_size * 0.94) / max(img.width, img.height)
  nw = max(1, int(img.width * scale_in))
  nh = max(1, int(img.height * scale_in))
  resized = img.resize((nw, nh), Image.Resampling.BICUBIC)
  ox = (grid_size - nw) // 2
  oy = (grid_size - nh) // 2
  small.paste(resized, (ox, oy))

  alpha_smooth = small.getchannel("A").filter(
      ImageFilter.GaussianBlur(radius=0.55)
  )
  a_pixels = alpha_smooth.load()

  rgb_quant = small.convert("RGB").quantize(
      colors=max_colors, method=Image.Quantize.MEDIANCUT
  )
  palette = rgb_quant.getpalette()
  q_pixels = rgb_quant.load()

  color_counts: dict[int, int] = {}
  for y in range(grid_size):
    for x in range(grid_size):
      if a_pixels[x, y] >= 120:
        c = q_pixels[x, y]
        color_counts[c] = color_counts.get(c, 0) + 1

  sorted_colors = sorted(
      color_counts.keys(), key=lambda c: color_counts[c], reverse=True
  )

  pixel_step = canvas_target / grid_size
  offset_canvas = (512.0 - canvas_target) / 2.0
  shapes = []

  for idx, c_idx in enumerate(sorted_colors):
    mask = [
        [
            a_pixels[x, y] >= 120 and q_pixels[x, y] == c_idx
            for x in range(grid_size)
        ]
        for y in range(grid_size)
    ]
    contours = _extract_contours(mask, grid_size, grid_size)
    if not contours:
      continue

    r = palette[c_idx * 3] / 255.0
    g = palette[c_idx * 3 + 1] / 255.0
    b = palette[c_idx * 3 + 2] / 255.0

    group_items = []
    for poly in contours:
      simp = _simplify_closed_polygon(poly, eps=smooth_level)
      smoothed = _chaikin_smooth(simp, iterations=1)
      if len(smoothed) < 3:
        continue

      vertices = [
          [
              round(offset_canvas + px * pixel_step, 1),
              round(offset_canvas + py * pixel_step, 1),
          ]
          for px, py in smoothed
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


def make_tgs_keyframes(
    points: list[tuple[int, list | float | int]], ease: bool = True
) -> list[dict]:
  """Builds Lottie keyframes compliant with Telegram TGS (rlottie) specification."""
  kfs = []
  in_tan = {"x": [0.42 if ease else 0.0], "y": [0.0]}
  out_tan = {"x": [0.58 if ease else 1.0], "y": [1.0]}

  for idx, (t, val) in enumerate(points):
    s_val = val if isinstance(val, list) else [val]
    if idx < len(points) - 1:
      nxt_val = points[idx + 1][1]
      e_val = nxt_val if isinstance(nxt_val, list) else [nxt_val]
      dim = len(s_val)
      kfs.append({
          "i": {"x": [in_tan["x"][0]] * dim, "y": [in_tan["y"][0]] * dim},
          "o": {"x": [out_tan["x"][0]] * dim, "y": [out_tan["y"][0]] * dim},
          "t": int(t),
          "s": s_val,
          "e": e_val,
      })
    else:
      kfs.append({
          "t": int(t),
          "s": s_val,
      })
  return kfs


def normalize_ks_for_tgs(ks_raw: dict) -> dict:
  """Ensures any Groq-generated ks object obeys strict Telegram TGS rules."""
  defaults = {
      "o": {"a": 0, "k": 100},
      "r": {"a": 0, "k": 0},
      "p": {"a": 0, "k": [256, 256, 0]},
      "a": {"a": 0, "k": [256, 256, 0]},
      "s": {"a": 0, "k": [100, 100, 100]},
  }
  clean_ks = {}
  for prop, default_val in defaults.items():
    item = ks_raw.get(prop)
    if not isinstance(item, dict) or "k" not in item:
      clean_ks[prop] = default_val
      continue
    if item.get("a") == 1 and isinstance(item["k"], list) and len(item["k"]) >= 2:
      pts = []
      for kf in item["k"]:
        if isinstance(kf, dict) and "t" in kf and "s" in kf:
          val = kf["s"]
          if prop in ("p", "a", "s") and isinstance(val, list):
            if len(val) == 2:
              val = [val[0], val[1], 0 if prop != "s" else 100]
          elif prop in ("r", "o") and isinstance(val, (int, float)):
            val = [val]
          pts.append((int(kf["t"]), val))
      if len(pts) >= 2:
        pts.sort(key=lambda x: x[0])
        if pts[0][0] != 0:
          pts.insert(0, (0, pts[0][1]))
        if pts[-1][0] != 120:
          pts.append((120, pts[0][1]))
        else:
          pts[-1] = (120, pts[0][1])
        clean_ks[prop] = {"a": 1, "k": make_tgs_keyframes(pts, ease=True)}
      else:
        clean_ks[prop] = default_val
    else:
      val = item["k"]
      if prop in ("p", "a", "s") and isinstance(val, list) and len(val) == 2:
        val = [val[0], val[1], 0 if prop != "s" else 100]
      elif prop in ("r", "o") and isinstance(val, list) and len(val) == 1:
        val = val[0]
      clean_ks[prop] = {"a": 0, "k": val}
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
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [100, 100, 100]),
            (30, [6, 100, 100]),
            (60, [-100, 100, 100]),
            (90, [-6, 100, 100]),
            (120, [100, 100, 100]),
        ]),
    }
    return base_ks, False

  if "сальто" in p or "кувырок" in p or "оборот" in p:
    base_ks["p"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [256, 270, 0]),
            (60, [256, 205, 0]),
            (120, [256, 270, 0]),
        ]),
    }
    base_ks["r"] = {
        "a": 1,
        "k": make_tgs_keyframes(
            [
                (0, [0]),
                (120, [360]),
            ],
            ease=False,
        ),
    }
    return base_ks, True

  if "хихик" in p or "сме" in p or "весел" in p:
    base_ks["p"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [256, 256, 0]),
            (20, [256, 234, 0]),
            (40, [256, 256, 0]),
            (60, [256, 234, 0]),
            (80, [256, 256, 0]),
            (100, [256, 234, 0]),
            (120, [256, 256, 0]),
        ]),
    }
    base_ks["r"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [0]),
            (30, [-10]),
            (90, [10]),
            (120, [0]),
        ]),
    }
    return base_ks, True

  if "прыг" in p or "раду" in p or "желе" in p or "мяч" in p:
    base_ks["p"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [256, 278, 0]),
            (30, [256, 206, 0]),
            (60, [256, 278, 0]),
            (90, [256, 206, 0]),
            (120, [256, 278, 0]),
        ]),
    }
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [114, 84, 100]),
            (30, [88, 114, 100]),
            (60, [114, 84, 100]),
            (90, [88, 114, 100]),
            (120, [114, 84, 100]),
        ]),
    }
    return base_ks, True

  if "зл" in p or "дрож" in p or "вибр" in p or "тряс" in p:
    frames_p = []
    for t in range(0, 121, 10):
      dx = 0 if t in (0, 120) else (12 if (t // 10) % 2 == 1 else -12)
      frames_p.append((t, [256 + dx, 256, 0]))
    base_ks["p"] = {"a": 1, "k": make_tgs_keyframes(frames_p, ease=False)}
    base_ks["s"] = {"a": 0, "k": [105, 105, 100]}
    return base_ks, False

  if "груст" in p or "вздох" in p or "устал" in p:
    base_ks["p"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [256, 248, 0]),
            (65, [256, 280, 0]),
            (120, [256, 248, 0]),
        ]),
    }
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [100, 100, 100]),
            (65, [108, 88, 100]),
            (120, [100, 100, 100]),
        ]),
    }
    return base_ks, False

  if "испуг" in p or "шок" in p or "отскок" in p:
    base_ks["p"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [256, 268, 0]),
            (15, [256, 214, 0]),
            (80, [256, 220, 0]),
            (120, [256, 268, 0]),
        ]),
    }
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [100, 100, 100]),
            (15, [86, 116, 100]),
            (80, [90, 110, 100]),
            (120, [100, 100, 100]),
        ]),
    }
    return base_ks, True

  if "сердц" in p or "пульс" in p:
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [92, 92, 100]),
            (15, [110, 110, 100]),
            (30, [95, 95, 100]),
            (45, [108, 108, 100]),
            (70, [92, 92, 100]),
            (120, [92, 92, 100]),
        ]),
    }
    return base_ks, False

  if "появл" in p or "исчез" in p or "fade" in p:
    base_ks["o"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [10]),
            (50, [100]),
            (90, [100]),
            (120, [10]),
        ]),
    }
    base_ks["s"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [84, 84, 100]),
            (50, [100, 100, 100]),
            (120, [84, 84, 100]),
        ]),
    }
    return base_ks, False

  if "неон" in p or "мига" in p or "мерц" in p:
    base_ks["o"] = {
        "a": 1,
        "k": make_tgs_keyframes(
            [
                (0, [100]),
                (20, [25]),
                (40, [100]),
                (60, [20]),
                (80, [100]),
                (120, [100]),
            ],
            ease=False,
        ),
    }
    return base_ks, False

  if "маятник" in p or "неваляш" in p or "кача" in p:
    base_ks["a"] = {"a": 0, "k": [256, 460, 0]}
    base_ks["p"] = {"a": 0, "k": [256, 460, 0]}
    base_ks["r"] = {
        "a": 1,
        "k": make_tgs_keyframes([
            (0, [0]),
            (30, [-16]),
            (90, [16]),
            (120, [0]),
        ]),
    }
    return base_ks, True

  base_ks["p"] = {
      "a": 1,
      "k": make_tgs_keyframes([
          (0, [256, 268, 0]),
          (60, [256, 240, 0]),
          (120, [256, 268, 0]),
      ]),
  }
  base_ks["r"] = {
      "a": 1,
      "k": make_tgs_keyframes([
          (0, [-5]),
          (60, [5]),
          (120, [-5]),
      ]),
  }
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
      (160, 24, 0.55),
      (136, 20, 0.65),
      (112, 16, 0.75),
      (92, 12, 0.85),
      (72, 8, 0.95),
  ]

  last_tgs = b""
  for grid_size, max_colors, smooth_lvl in configs:
    shapes = trace_contours_to_shapes(
        clean_img, grid_size, max_colors, canvas_target, smooth_level=smooth_lvl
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
      f"⏳ Собираю плавный векторный .tgs 512×512: <b>{title}</b>...",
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
