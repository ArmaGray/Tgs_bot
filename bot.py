import os
import io
import gzip
import json
import asyncio
import logging
from typing import List, Tuple, Dict, Any

import numpy as np
import cv2
from PIL import Image, ImageSequence, ImageEnhance
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramConflictError

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

USER_MODE: Dict[int, str] = {}
USER_CONTRAST: Dict[int, str] = {}
LAST_FILE_CACHE: Dict[int, bytes] = {}


def get_keyboard(user_id: int) -> InlineKeyboardMarkup:
    mode = USER_MODE.get(user_id, "pixel")
    contrast = USER_CONTRAST.get(user_id, "high")

    p_text = "✅ Пиксель-арт" if mode == "pixel" else "Пиксель-арт"
    v_text = "✅ Плавный" if mode == "vector" else "Плавный"

    c_norm = "✅ Обычный контр." if contrast == "normal" else "Обычный контр."
    c_high = "✅ Высокий контр." if contrast == "high" else "Высокий контр."

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=p_text, callback_data="mode:pixel"),
            InlineKeyboardButton(text=v_text, callback_data="mode:vector"),
        ],
        [
            InlineKeyboardButton(text=c_norm, callback_data="contrast:normal"),
            InlineKeyboardButton(text=c_high, callback_data="contrast:high"),
        ]
    ])


def remove_outer_black_background(rgba: np.ndarray, threshold: int = 38) -> np.ndarray:
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]
    if np.any(alpha < 240):
        return rgba

    rgb = rgba[:, :, :3]
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    dark_mask = (gray <= threshold).astype(np.uint8) * 255

    ff_mask = np.zeros((h + 2, w + 2), np.uint8)
    visited = np.zeros((h, w), dtype=bool)

    border_points = []
    for x in range(w):
        if dark_mask[0, x] == 255:
            border_points.append((x, 0))
        if dark_mask[h - 1, x] == 255:
            border_points.append((x, h - 1))
    for y in range(h):
        if dark_mask[y, 0] == 255:
            border_points.append((0, y))
        if dark_mask[y, w - 1] == 255:
            border_points.append((w - 1, y))

    work = dark_mask.copy()
    for bx, by in border_points:
        if work[by, bx] == 255 and not visited[by, bx]:
            cv2.floodFill(work, ff_mask, (bx, by), 128)
            visited = (work == 128)

    outer_bg = (work == 128)
    if not np.any(outer_bg):
        return rgba

    out = rgba.copy()
    out[outer_bg, 3] = 0

    kernel = np.ones((3, 3), np.uint8)
    dilated_bg = cv2.dilate(outer_bg.astype(np.uint8), kernel, iterations=1).astype(bool)
    edge_ring = dilated_bg & (~outer_bg)

    edge_darkness = gray[edge_ring].astype(np.float32)
    edge_alpha = np.clip((edge_darkness - 15.0) / 55.0 * 255.0, 0, 255).astype(np.uint8)
    out[edge_ring, 3] = np.minimum(out[edge_ring, 3], edge_alpha)

    return out


def enhance_contrast_and_colors(rgba: np.ndarray, level: str = "high") -> np.ndarray:
    if level == "normal":
        return rgba

    pil_img = Image.fromarray(rgba, mode="RGBA")
    r, g, b, a = pil_img.split()
    rgb_img = Image.merge("RGB", (r, g, b))

    rgb_img = ImageEnhance.Contrast(rgb_img).enhance(1.45)
    rgb_img = ImageEnhance.Color(rgb_img).enhance(1.30)
    rgb_img = ImageEnhance.Sharpness(rgb_img).enhance(1.35)

    r2, g2, b2 = rgb_img.split()
    out = np.array(Image.merge("RGBA", (r2, g2, b2, a)))

    alpha_mask = out[:, :, 3] > 60
    if np.any(alpha_mask):
        pixels = out[alpha_mask, :3].astype(np.float32)
        lum = 0.299 * pixels[:, 0] + 0.587 * pixels[:, 1] + 0.114 * pixels[:, 2]

        dark_idx = lum < 85.0
        pixels[dark_idx] = np.clip(pixels[dark_idx] * 0.45, 0, 255)

        bright_idx = lum > 195.0
        pixels[bright_idx] = np.clip(255.0 - (255.0 - pixels[bright_idx]) * 0.45, 0, 255)

        out[alpha_mask, :3] = pixels.astype(np.uint8)

    return out


def detect_pixel_grid(rgba: np.ndarray) -> int:
    h, w = rgba.shape[:2]
    size = min(h, w)
    if size <= 48:
        return size

    alpha = rgba[:, :, 3]
    ys, xs = np.where(alpha > 64)
    if len(xs) == 0:
        return 32

    rgb = rgba[:, :, :3].astype(np.float32)
    best_grid = 32
    best_score = -1.0

    for g in [24, 28, 32, 36, 40, 48, 64]:
        if g > size:
            continue
        small = cv2.resize(rgb, (g, g), interpolation=cv2.INTER_AREA)
        up = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)
        mask = alpha > 64
        diff = np.mean(np.abs(rgb[mask] - up[mask]))
        score = 100.0 / (diff + 1.0)
        if score > best_score:
            best_score = score
            best_grid = g

    return best_grid


def extract_frames(data: bytes) -> List[Tuple[np.ndarray, int]]:
    frames_out: List[Tuple[np.ndarray, int]] = []
    try:
        im = Image.open(io.BytesIO(data))
        for frame in ImageSequence.Iterator(im):
            dur = int(frame.info.get("duration", 80))
            if dur <= 0:
                dur = 80
            rgba = np.array(frame.convert("RGBA"))
            rgba = remove_outer_black_background(rgba)
            frames_out.append((rgba, dur))
        if frames_out:
            return frames_out
    except Exception:
        pass

    tmp_path = "/tmp/input_anim.mp4"
    with open(tmp_path, "wb") as f:
        f.write(data)

    cap = cv2.VideoCapture(tmp_path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps <= 1 or fps > 120:
        fps = 24.0
    frame_dur = max(20, int(round(1000.0 / fps)))

    while True:
        ret, bgr = cap.read()
        if not ret:
            break
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        alpha = np.full((rgb.shape[0], rgb.shape[1], 1), 255, dtype=np.uint8)
        rgba = np.concatenate([rgb, alpha], axis=2)
        rgba = remove_outer_black_background(rgba)
        frames_out.append((rgba, frame_dur))
    cap.release()
    return frames_out


def square_pad(rgba: np.ndarray) -> np.ndarray:
    h, w = rgba.shape[:2]
    if h == w:
        return rgba
    s = max(h, w)
    canvas = np.zeros((s, s, 4), dtype=np.uint8)
    y0 = (s - h) // 2
    x0 = (s - w) // 2
    canvas[y0:y0 + h, x0:x0 + w] = rgba
    return canvas


def quantize_rgba(rgba: np.ndarray, max_colors: int = 16) -> Tuple[np.ndarray, List[Tuple[int, int, int]]]:
    alpha = rgba[:, :, 3]
    valid = alpha >= 110
    if not np.any(valid):
        return np.full(alpha.shape, -1, dtype=np.int32), []

    rgb_valid = rgba[valid, :3]
    pil_small = Image.fromarray(rgb_valid.reshape(1, -1, 3), mode="RGB")
    quant = pil_small.quantize(colors=max_colors, method=Image.Quantize.MEDIANCUT)
    palette_raw = quant.getpalette()[:max_colors * 3]
    palette: List[Tuple[int, int, int]] = []
    for i in range(0, len(palette_raw), 3):
        palette.append((int(palette_raw[i]), int(palette_raw[i + 1]), int(palette_raw[i + 2])))

    idx_flat = np.array(quant).reshape(-1)
    idx_map = np.full(alpha.shape, -1, dtype=np.int32)
    idx_map[valid] = idx_flat
    return idx_map, palette


def greedy_merge_rects(idx_map: np.ndarray, color_idx: int) -> List[Tuple[int, int, int, int]]:
    h, w = idx_map.shape
    mask = (idx_map == color_idx)
    visited = np.zeros((h, w), dtype=bool)
    rects: List[Tuple[int, int, int, int]] = []

    for y in range(h):
        for x in range(w):
            if mask[y, x] and not visited[y, x]:
                rw = 1
                while x + rw < w and mask[y, x + rw] and not visited[y, x + rw]:
                    rw += 1
                rh = 1
                while y + rh < h:
                    if np.all(mask[y + rh, x:x + rw]) and not np.any(visited[y + rh, x:x + rw]):
                        rh += 1
                    else:
                        break
                visited[y:y + rh, x:x + rw] = True
                rects.append((x, y, rw, rh))
    return rects


def make_rect_shape(x: float, y: float, w: float, h: float, rgb: Tuple[int, int, int]) -> Dict[str, Any]:
    r, g, b = [round(c / 255.0, 4) for c in rgb]
    cx = round(x + w / 2.0, 2)
    cy = round(y + h / 2.0, 2)
    return {
        "ty": "gr",
        "it": [
            {
                "ty": "rc",
                "d": 1,
                "s": {"a": 0, "k": [round(w, 2), round(h, 2)]},
                "p": {"a": 0, "k": [cx, cy]},
                "r": {"a": 0, "k": 0}
            },
            {
                "ty": "fl",
                "c": {"a": 0, "k": [r, g, b, 1]},
                "o": {"a": 0, "k": 100},
                "r": 1
            },
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            }
        ]
    }


def trace_contours_to_shapes(idx_map: np.ndarray, palette: List[Tuple[int, int, int]], scale: float, epsilon_ratio: float) -> List[Dict[str, Any]]:
    shapes: List[Dict[str, Any]] = []
    for c_idx, rgb in enumerate(palette):
        mask = (idx_map == c_idx).astype(np.uint8) * 255
        if np.count_nonzero(mask) < 3:
            continue
        contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue

        r, g, b = [round(c / 255.0, 4) for c in rgb]
        group_items: List[Dict[str, Any]] = []

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 2.0:
                continue
            peri = cv2.arcLength(cnt, True)
            eps = max(0.45, epsilon_ratio * peri)
            approx = cv2.approxPolyDP(cnt, eps, True)
            pts = approx.reshape(-1, 2)
            if len(pts) < 3:
                continue

            v = [[round(float(px) * scale, 2), round(float(py) * scale, 2)] for px, py in pts]
            n = len(v)
            in_t = []
            out_t = []
            for i in range(n):
                p_prev = np.array(v[(i - 1) % n], dtype=np.float32)
                p_curr = np.array(v[i], dtype=np.float32)
                p_next = np.array(v[(i + 1) % n], dtype=np.float32)
                tangent = (p_next - p_prev) * 0.16
                in_t.append([round(float(-tangent[0]), 2), round(float(-tangent[1]), 2)])
                out_t.append([round(float(tangent[0]), 2), round(float(tangent[1]), 2)])

            group_items.append({
                "ty": "sh",
                "ks": {
                    "a": 0,
                    "k": {
                        "i": in_t,
                        "o": out_t,
                        "v": v,
                        "c": True
                    }
                }
            })

        if group_items:
            group_items.append({
                "ty": "fl",
                "c": {"a": 0, "k": [r, g, b, 1]},
                "o": {"a": 0, "k": 100},
                "r": 2
            })
            group_items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            })
            shapes.append({"ty": "gr", "it": group_items})

    return shapes


def build_tgs_bytes(
    frames: List[Tuple[np.ndarray, int]],
    mode: str,
    contrast_level: str
) -> Tuple[bytes, str]:
    fps = 60
    processed_frames: List[Tuple[np.ndarray, int]] = []
    for rgba, dur in frames:
        sq = square_pad(rgba)
        enh = enhance_contrast_and_colors(sq, contrast_level)
        processed_frames.append((enh, dur))

    total_ms = sum(d for _, d in processed_frames)
    if total_ms > 2950:
        ratio = 2950.0 / total_ms
        processed_frames = [(f, max(17, int(round(d * ratio)))) for f, d in processed_frames]

    frame_spans: List[Tuple[np.ndarray, int, int]] = []
    cursor = 0
    for rgba, dur in processed_frames:
        ticks = max(1, int(round((dur / 1000.0) * fps)))
        frame_spans.append((rgba, cursor, cursor + ticks))
        cursor += ticks

    op = max(1, cursor)
    duration_sec = round(op / float(fps), 1)

    if mode == "pixel":
        base_grid = detect_pixel_grid(processed_frames[0][0])
        grid_candidates = [max(base_grid, 32), 28, 24, 20, 16]
        color_candidates = [20, 16, 12, 8]

        for grid in grid_candidates:
            for max_colors in color_candidates:
                layers: List[Dict[str, Any]] = []
                for idx, (rgba, ip, out_p) in enumerate(frame_spans):
                    small = cv2.resize(rgba, (grid, grid), interpolation=cv2.INTER_AREA)
                    small = enhance_contrast_and_colors(small, contrast_level)
                    idx_map, palette = quantize_rgba(small, max_colors=max_colors)
                    cell_size = 512.0 / float(grid)

                    shapes: List[Dict[str, Any]] = []
                    for c_idx, rgb in enumerate(palette):
                        rects = greedy_merge_rects(idx_map, c_idx)
                        for rx, ry, rw, rh in rects:
                            shapes.append(make_rect_shape(
                                rx * cell_size,
                                ry * cell_size,
                                rw * cell_size + 0.35,
                                rh * cell_size + 0.35,
                                rgb
                            ))

                    layers.append({
                        "ddd": 0,
                        "ind": idx + 1,
                        "ty": 4,
                        "nm": f"f_{idx}",
                        "sr": 1,
                        "ks": {
                            "o": {"a": 0, "k": 100},
                            "r": {"a": 0, "k": 0},
                            "p": {"a": 0, "k": [0, 0, 0]},
                            "a": {"a": 0, "k": [0, 0, 0]},
                            "s": {"a": 0, "k": [100, 100, 100]}
                        },
                        "ao": 0,
                        "shapes": shapes,
                        "ip": ip,
                        "op": out_p,
                        "st": ip,
                        "bm": 0
                    })

                lottie = {
                    "v": "5.5.2",
                    "fr": fps,
                    "ip": 0,
                    "op": op,
                    "w": 512,
                    "h": 512,
                    "nm": "tgs_sticker",
                    "ddd": 0,
                    "assets": [],
                    "layers": layers
                }
                raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
                tgs_data = gzip.compress(raw_json, compresslevel=9)
                if len(tgs_data) <= 63500:
                    kb = round(len(tgs_data) / 1024.0, 1)
                    info = f"Пиксель-арт {grid}x{grid}, {max_colors} цв. | {len(frame_spans)} кадр. ({duration_sec} сек) | {kb} КБ"
                    return tgs_data, info

    res_candidates = [240, 180, 128, 96]
    vec_colors = [18, 12, 8]
    for res in res_candidates:
        for max_colors in vec_colors:
            layers = []
            scale = 512.0 / float(res)
            for idx, (rgba, ip, out_p) in enumerate(frame_spans):
                resized = cv2.resize(rgba, (res, res), interpolation=cv2.INTER_LANCZOS4)
                idx_map, palette = quantize_rgba(resized, max_colors=max_colors)
                shapes = trace_contours_to_shapes(idx_map, palette, scale, epsilon_ratio=0.012)
                layers.append({
                    "ddd": 0,
                    "ind": idx + 1,
                    "ty": 4,
                    "nm": f"v_{idx}",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 0, "k": 100},
                        "r": {"a": 0, "k": 0},
                        "p": {"a": 0, "k": [0, 0, 0]},
                        "a": {"a": 0, "k": [0, 0, 0]},
                        "s": {"a": 0, "k": [100, 100, 100]}
                    },
                    "ao": 0,
                    "shapes": shapes,
                    "ip": ip,
                    "op": out_p,
                    "st": ip,
                    "bm": 0
                })

            lottie = {
                "v": "5.5.2",
                "fr": fps,
                "ip": 0,
                "op": op,
                "w": 512,
                "h": 512,
                "nm": "tgs_vector",
                "ddd": 0,
                "assets": [],
                "layers": layers
            }
            raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
            tgs_data = gzip.compress(raw_json, compresslevel=9)
            if len(tgs_data) <= 63500:
                kb = round(len(tgs_data) / 1024.0, 1)
                info = f"Плавный вектор {res}px, {max_colors} цв. | {len(frame_spans)} кадр. ({duration_sec} сек) | {kb} КБ"
                return tgs_data, info

    raise ValueError("Не удалось уложить анимацию в 64 КБ. Попробуйте более короткий GIF.")


async def process_and_send(chat_id: int, user_id: int, data: bytes, status_msg: types.Message):
    mode = USER_MODE.get(user_id, "pixel")
    contrast_level = USER_CONTRAST.get(user_id, "high")
    try:
        frames = await asyncio.to_thread(extract_frames, data)
        if not frames:
            await status_msg.edit_text("Не удалось прочитать кадры из файла.")
            return

        tgs_bytes, info = await asyncio.to_thread(build_tgs_bytes, frames, mode, contrast_level)
        c_label = "Высокий контраст" if contrast_level == "high" else "Обычный контраст"
        await status_msg.edit_text(
            f"Готово! {info} | {c_label}",
            reply_markup=get_keyboard(user_id)
        )
        doc = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
        await bot.send_sticker(chat_id=chat_id, sticker=doc)
    except Exception as e:
        logging.exception("Conversion error")
        await status_msg.edit_text(f"Ошибка конвертации: {e}")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    uid = message.from_user.id
    USER_MODE.setdefault(uid, "pixel")
    USER_CONTRAST.setdefault(uid, "high")
    text = (
        "Привет! Отправь мне GIF или анимацию — я превращу её в векторный стикер .TGS (до 64 КБ) "
        "с прозрачным фоном и оригинальной скоростью."
    )
    await message.answer(text, reply_markup=get_keyboard(uid))


@dp.callback_query(F.data.startswith("mode:") | F.data.startswith("contrast:"))
async def on_setting_change(callback: types.CallbackQuery):
    uid = callback.from_user.id
    action, val = callback.data.split(":", 1)
    if action == "mode":
        USER_MODE[uid] = val
    elif action == "contrast":
        USER_CONTRAST[uid] = val

    await callback.answer("Настройки обновлены, пересобираю...")

    cached = LAST_FILE_CACHE.get(uid)
    if cached:
        status_msg = await callback.message.answer("Пересобираю стикер с новыми параметрами...")
        await process_and_send(callback.message.chat.id, uid, cached, status_msg)
    else:
        await callback.message.edit_reply_markup(reply_markup=get_keyboard(uid))


@dp.message(F.animation | F.document | F.video)
async def handle_media(message: types.Message):
    uid = message.from_user.id
    USER_MODE.setdefault(uid, "pixel")
    USER_CONTRAST.setdefault(uid, "high")

    file_id = None
    if message.animation:
        file_id = message.animation.file_id
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or "video" in mime or fname.endswith((".gif", ".mp4", ".webm")):
            file_id = message.document.file_id
    elif message.video:
        file_id = message.video.file_id

    if not file_id:
        await message.answer("Отправь GIF или видеофайл (MP4/WebM).")
        return

    status_msg = await message.answer("Обрабатываю анимацию...")
    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, buf)
    data = buf.getvalue()
    LAST_FILE_CACHE[uid] = data

    await process_and_send(message.chat.id, uid, data, status_msg)


async def health_check(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info(f"HTTP server started on port {port}")


async def main():
    await start_web_server()
    await asyncio.sleep(2)
    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        except TelegramConflictError:
            logging.warning("Conflict detected, waiting 5s before retry...")
            await asyncio.sleep(5)
        except Exception as e:
            logging.error(f"Polling error: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
