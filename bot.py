import os
import io
import json
import gzip
import asyncio
import logging
from typing import List, Tuple, Dict, Any

import cv2
import numpy as np
from PIL import Image, ImageFilter, ImageEnhance
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from aiogram.filters import CommandStart
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
PORT = int(os.getenv("PORT", "8080"))

USER_CACHE: Dict[int, Dict[str, Any]] = {}


def get_default_settings() -> Dict[str, Any]:
    return {
        "grid": 24,
        "detail": "normal",
        "outline": True,
        "bg_thresh": 65,
    }


def build_keyboard(settings: Dict[str, Any]) -> Any:
    kb = InlineKeyboardBuilder()
    g = settings["grid"]
    d = settings["detail"]
    out = settings["outline"]

    for size in [20, 24, 28, 32]:
        mark = "✅ " if g == size else ""
        kb.button(text=f"{mark}{size}x{size}", callback_data=f"grid:{size}")
    kb.adjust(4)

    details = [
        ("soft", "Мягче"),
        ("normal", "Эталон детали"),
        ("bold", "Чётче лицо"),
    ]
    for key, label in details:
        mark = "✅ " if d == key else ""
        kb.button(text=f"{mark}{label}", callback_data=f"detail:{key}")

    out_text = "✅ Обводка" if out else "Без обводки"
    kb.button(text=out_text, callback_data="outline:toggle")
    kb.adjust(4, 3, 1)
    return kb.as_markup()


def extract_frames_from_bytes(data: bytes, filename: str = "") -> Tuple[List[np.ndarray], List[int]]:
    frames: List[np.ndarray] = []
    durations: List[int] = []

    try:
        im = Image.open(io.BytesIO(data))
        n_frames = getattr(im, "n_frames", 1)
        if n_frames > 1:
            for idx in range(n_frames):
                im.seek(idx)
                rgba = np.array(im.convert("RGBA"))
                dur = im.info.get("duration", 100)
                if dur <= 10:
                    dur = 100
                frames.append(rgba)
                durations.append(int(dur))
            return frames, durations
    except Exception:
        pass

    tmp_path = "/tmp/input_anim.mp4"
    with open(tmp_path, "wb") as f:
        f.write(data)

    cap = cv2.VideoCapture(tmp_path)
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps <= 0 or fps > 120:
        fps = 15.0
    frame_dur = max(30, int(round(1000.0 / fps)))

    while True:
        ret, bgr = cap.read()
        if not ret:
            break
        rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
        frames.append(rgba)
        durations.append(frame_dur)
    cap.release()

    if len(frames) > 36:
        step = len(frames) / 30.0
        new_frames = []
        new_durs = []
        for i in range(30):
            idx = int(i * step)
            new_frames.append(frames[idx])
            new_durs.append(int(durations[idx] * step))
        frames, durations = new_frames, new_durs

    return frames, durations


def remove_outer_black_background(rgba: np.ndarray, thresh: int = 65) -> np.ndarray:
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]
    if np.min(alpha) < 50:
        out = rgba.copy()
        out[alpha < 128, 3] = 0
        return out

    rgb = rgba[:, :, :3].astype(np.float32)
    lum = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]

    dark = (lum < thresh).astype(np.uint8) * 255
    mask = np.zeros((h + 2, w + 2), np.uint8)
    visited = dark.copy()

    seeds = []
    for x in range(w):
        if visited[0, x] == 255:
            seeds.append((x, 0))
        if visited[h - 1, x] == 255:
            seeds.append((x, h - 1))
    for y in range(h):
        if visited[y, 0] == 255:
            seeds.append((0, y))
        if visited[y, w - 1] == 255:
            seeds.append((w - 1, y))

    bg_mask = np.zeros((h, w), np.uint8)
    for sx, sy in seeds:
        if bg_mask[sy, sx] == 0 and dark[sy, sx] == 255:
            ff_mask = np.zeros((h + 2, w + 2), np.uint8)
            cv2.floodFill(dark, ff_mask, (sx, sy), 128)
            bg_mask[ff_mask[1:-1, 1:-1] == 1] = 255

    kernel = np.ones((3, 3), np.uint8)
    bg_dilated = cv2.dilate(bg_mask, kernel, iterations=1)
    halo = (bg_dilated == 255) & (bg_mask == 0) & (lum < thresh + 35)
    bg_mask[halo] = 255

    out = rgba.copy()
    out[bg_mask == 255, 3] = 0
    out[bg_mask == 0, 3] = 255
    return out


def find_global_bbox(frames: List[np.ndarray], pad: int = 2) -> Tuple[int, int, int, int]:
    h, w = frames[0].shape[:2]
    x_min, y_min, x_max, y_max = w, h, 0, 0
    found = False
    for fr in frames:
        ys, xs = np.where(fr[:, :, 3] > 128)
        if len(xs) > 0:
            found = True
            x_min = min(x_min, int(xs.min()))
            y_min = min(y_min, int(ys.min()))
            x_max = max(x_max, int(xs.max()))
            y_max = max(y_max, int(ys.max()))
    if not found:
        return 0, 0, w, h

    bw = x_max - x_min + 1
    bh = y_max - y_min + 1
    side = max(bw, bh) + pad * 2
    cx = (x_min + x_max) // 2
    cy = (y_min + y_max) // 2
    nx1 = max(0, cx - side // 2)
    ny1 = max(0, cy - side // 2)
    nx2 = min(w, nx1 + side)
    ny2 = min(h, ny1 + side)
    return nx1, ny1, nx2, ny2


def find_best_grid_phase(gray: np.ndarray, alpha: np.ndarray, grid: int) -> Tuple[float, float]:
    h, w = gray.shape
    cell_w = w / float(grid)
    cell_h = h / float(grid)
    if cell_w < 2.0 or cell_h < 2.0:
        return 0.0, 0.0

    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)) * (alpha > 128)
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)) * (alpha > 128)

    best_ox = 0.0
    best_score_x = -1.0
    steps = max(4, int(round(cell_w)))
    for s in range(steps):
        ox = (s / float(steps)) * cell_w
        xs = np.round(ox + np.arange(grid) * cell_w).astype(int)
        xs = xs[(xs >= 0) & (xs < w)]
        score = float(np.sum(gx[:, xs]))
        if score > best_score_x:
            best_score_x = score
            best_ox = ox

    best_oy = 0.0
    best_score_y = -1.0
    steps_y = max(4, int(round(cell_h)))
    for s in range(steps_y):
        oy = (s / float(steps_y)) * cell_h
        ys = np.round(oy + np.arange(grid) * cell_h).astype(int)
        ys = ys[(ys >= 0) & (ys < h)]
        score = float(np.sum(gy[ys, :]))
        if score > best_score_y:
            best_score_y = score
            best_oy = oy

    return best_ox, best_oy


def feature_preserving_downsample(
    rgba: np.ndarray,
    grid: int,
    ox: float,
    oy: float,
    detail_mode: str = "normal",
) -> np.ndarray:
    h, w = rgba.shape[:2]
    pil = Image.fromarray(rgba)
    rgb_pil = pil.crop((0, 0, w, h)).convert("RGB")
    sharp_rgb = np.array(rgb_pil.filter(ImageFilter.UnsharpMask(radius=1.5, percent=160, threshold=2)))
    rgba_sharp = np.dstack([sharp_rgb, rgba[:, :, 3]])

    cell_w = w / float(grid)
    cell_h = h / float(grid)

    if detail_mode == "soft":
        dark_ratio_req = 0.30
        sat_ratio_req = 0.25
        dark_percentile = 25
    elif detail_mode == "bold":
        dark_ratio_req = 0.14
        sat_ratio_req = 0.14
        dark_percentile = 10
    else:
        dark_ratio_req = 0.20
        sat_ratio_req = 0.18
        dark_percentile = 15

    out = np.zeros((grid, grid, 4), dtype=np.uint8)

    for gy_i in range(grid):
        y1 = int(round(oy + gy_i * cell_h))
        y2 = int(round(oy + (gy_i + 1) * cell_h))
        y1 = max(0, min(h - 1, y1))
        y2 = max(y1 + 1, min(h, y2))

        for gx_i in range(grid):
            x1 = int(round(ox + gx_i * cell_w))
            x2 = int(round(ox + (gx_i + 1) * cell_w))
            x1 = max(0, min(w - 1, x1))
            x2 = max(x1 + 1, min(w, x2))

            patch = rgba_sharp[y1:y2, x1:x2]
            a_patch = patch[:, :, 3]
            fg_mask = a_patch > 128
            fg_ratio = float(np.mean(fg_mask))

            if fg_ratio < 0.35:
                continue

            fg_rgb = patch[fg_mask][:, :3].astype(np.float32)
            lum = 0.299 * fg_rgb[:, 0] + 0.587 * fg_rgb[:, 1] + 0.114 * fg_rgb[:, 2]
            max_c = np.max(fg_rgb, axis=1)
            min_c = np.min(fg_rgb, axis=1)
            sat = max_c - min_c

            med_lum = float(np.median(lum))
            dark_pixels = fg_rgb[lum < min(155.0, med_lum - 28.0)]
            sat_pixels = fg_rgb[sat > 32.0]

            if len(dark_pixels) >= max(1, int(len(fg_rgb) * dark_ratio_req)):
                d_lum = 0.299 * dark_pixels[:, 0] + 0.587 * dark_pixels[:, 1] + 0.114 * dark_pixels[:, 2]
                idx = int(np.argsort(d_lum)[min(len(d_lum) - 1, int(len(d_lum) * (dark_percentile / 100.0)))])
                chosen = dark_pixels[idx]
            elif len(sat_pixels) >= max(1, int(len(fg_rgb) * sat_ratio_req)):
                s_val = np.max(sat_pixels, axis=1) - np.min(sat_pixels, axis=1)
                idx = int(np.argmax(s_val))
                chosen = sat_pixels[idx]
            else:
                cy_p = patch.shape[0] // 2
                cx_p = patch.shape[1] // 2
                if a_patch[cy_p, cx_p] > 128:
                    chosen = patch[cy_p, cx_p, :3].astype(np.float32)
                else:
                    chosen = np.median(fg_rgb, axis=0)

            out[gy_i, gx_i, :3] = np.clip(chosen, 0, 255).astype(np.uint8)
            out[gy_i, gx_i, 3] = 255

    return out


def clean_pixel_palette(grid_rgba: np.ndarray, detail_mode: str = "normal") -> np.ndarray:
    out = grid_rgba.copy()
    fg = out[:, :, 3] > 128
    if not np.any(fg):
        return out

    rgb = out[fg][:, :3].astype(np.float32)
    lum = 0.299 * rgb[:, 0] + 0.587 * rgb[:, 1] + 0.114 * rgb[:, 2]
    sat = np.max(rgb, axis=1) - np.min(rgb, axis=1)

    if detail_mode == "soft":
        black_cut = 95.0
        dark_gray_cut = 135.0
    elif detail_mode == "bold":
        black_cut = 135.0
        dark_gray_cut = 175.0
    else:
        black_cut = 118.0
        dark_gray_cut = 158.0

    new_rgb = rgb.copy()
    for i in range(len(rgb)):
        r, g, b = rgb[i]
        l_val = lum[i]
        s_val = sat[i]

        if s_val > 28.0:
            pil_px = Image.fromarray(np.uint8([[[int(r), int(g), int(b)]]]))
            pil_px = ImageEnhance.Color(pil_px).enhance(1.35)
            nr, ng, nb = np.array(pil_px)[0, 0]
            new_rgb[i] = [nr, ng, nb]
        else:
            if l_val < black_cut:
                new_rgb[i] = [28, 28, 28]
            elif l_val < dark_gray_cut:
                new_rgb[i] = [78, 78, 78]
            elif l_val < 205.0:
                new_rgb[i] = [178, 178, 178]
            elif l_val < 238.0:
                new_rgb[i] = [235, 235, 235]
            else:
                new_rgb[i] = [255, 255, 255]

    out[fg, :3] = np.clip(new_rgb, 0, 255).astype(np.uint8)
    return out


def add_pixel_outline(grid_rgba: np.ndarray) -> np.ndarray:
    h, w = grid_rgba.shape[:2]
    alpha = (grid_rgba[:, :, 3] > 128).astype(np.uint8)
    kernel = np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]], dtype=np.uint8)
    dilated = cv2.dilate(alpha, kernel, iterations=1)
    border = (dilated == 1) & (alpha == 0)

    out = grid_rgba.copy()
    out[border] = [48, 48, 48, 255]
    return out


def build_lottie_pixel_json(
    pixel_frames: List[np.ndarray],
    durations_ms: List[int],
) -> Dict[str, Any]:
    fps = 60
    grid = pixel_frames[0].shape[0]
    scale_pct = round((512.0 / grid) * 100.0, 2)

    frame_ticks: List[int] = []
    cur_t = 0
    for d_ms in durations_ms:
        ticks = max(2, int(round((d_ms / 1000.0) * fps)))
        frame_ticks.append(cur_t)
        cur_t += ticks
    total_op = max(6, cur_t)

    shapes: List[Dict[str, Any]] = []
    px_size = 1.058

    for y in range(grid):
        for x in range(grid):
            colors_seq = []
            opac_seq = []
            has_visible = False

            for f_idx, fr in enumerate(pixel_frames):
                r, g, b, a = fr[y, x]
                t = frame_ticks[f_idx]
                if a > 128:
                    has_visible = True
                    c_val = [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]
                    o_val = [100]
                else:
                    c_val = [0, 0, 0, 1]
                    o_val = [0]

                if not colors_seq or colors_seq[-1]["s"] != c_val:
                    if a > 128:
                        colors_seq.append({"t": t, "s": c_val, "h": 1})
                if not opac_seq or opac_seq[-1]["s"] != o_val:
                    opac_seq.append({"t": t, "s": o_val, "h": 1})

            if not has_visible:
                continue

            if len(colors_seq) == 1:
                c_prop: Dict[str, Any] = {"a": 0, "k": colors_seq[0]["s"]}
            else:
                c_prop = {"a": 1, "k": colors_seq}

            if len(opac_seq) == 1:
                o_prop: Dict[str, Any] = {"a": 0, "k": opac_seq[0]["s"][0]}
            else:
                o_prop = {"a": 1, "k": opac_seq}

            group = {
                "ty": "gr",
                "it": [
                    {
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [px_size, px_size]},
                        "p": {"a": 0, "k": [round(x + 0.5, 2), round(y + 0.5, 2)]},
                        "r": {"a": 0, "k": 0},
                    },
                    {
                        "ty": "fl",
                        "c": c_prop,
                        "o": o_prop,
                        "r": 1,
                    },
                    {
                        "ty": "tr",
                        "p": {"a": 0, "k": [0, 0]},
                        "a": {"a": 0, "k": [0, 0]},
                        "s": {"a": 0, "k": [100, 100]},
                        "r": {"a": 0, "k": 0},
                        "o": {"a": 0, "k": 100},
                    },
                ],
            }
            shapes.append(group)

    lottie = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": total_op,
        "w": 512,
        "h": 512,
        "nm": "PixelTGS",
        "ddd": 0,
        "assets": [
            {
                "id": "px_comp",
                "nm": "px_comp",
                "fr": fps,
                "layers": [
                    {
                        "ddd": 0,
                        "ind": 1,
                        "ty": 4,
                        "nm": "px",
                        "sr": 1,
                        "ks": {
                            "o": {"a": 0, "k": 100},
                            "r": {"a": 0, "k": 0},
                            "p": {"a": 0, "k": [0, 0, 0]},
                            "a": {"a": 0, "k": [0, 0, 0]},
                            "s": {"a": 0, "k": [100, 100, 100]},
                        },
                        "ao": 0,
                        "shapes": shapes,
                        "ip": 0,
                        "op": total_op,
                        "st": 0,
                        "bm": 0,
                    }
                ],
            }
        ],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 0,
                "nm": "px_comp",
                "refId": "px_comp",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [scale_pct, scale_pct, 100]},
                },
                "ao": 0,
                "w": grid,
                "h": grid,
                "ip": 0,
                "op": total_op,
                "st": 0,
                "bm": 0,
            }
        ],
        "markers": [],
    }
    return lottie


def convert_to_tgs(raw_bytes: bytes, filename: str, settings: Dict[str, Any]) -> Tuple[bytes, str]:
    frames, durations = extract_frames_from_bytes(raw_bytes, filename)
    if not frames:
        raise ValueError("Не удалось извлечь кадры из анимации.")

    cleaned_frames = [remove_outer_black_background(fr, settings["bg_thresh"]) for fr in frames]
    x1, y1, x2, y2 = find_global_bbox(cleaned_frames, pad=2)
    cropped_frames = [fr[y1:y2, x1:x2] for fr in cleaned_frames]

    grid = settings["grid"]
    detail = settings["detail"]
    use_outline = settings["outline"]

    target_grid = grid - 2 if use_outline else grid
    target_grid = max(14, target_grid)

    ref_gray = cv2.cvtColor(cropped_frames[0][:, :, :3], cv2.COLOR_RGB2GRAY)
    ox, oy = find_best_grid_phase(ref_gray, cropped_frames[0][:, :, 3], target_grid)

    pixel_frames: List[np.ndarray] = []
    for fr in cropped_frames:
        small = feature_preserving_downsample(fr, target_grid, ox, oy, detail_mode=detail)
        small = clean_pixel_palette(small, detail_mode=detail)
        if use_outline:
            padded = np.zeros((grid, grid, 4), dtype=np.uint8)
            padded[1 : 1 + target_grid, 1 : 1 + target_grid] = small
            small = add_pixel_outline(padded)
        pixel_frames.append(small)

    lottie_dict = build_lottie_pixel_json(pixel_frames, durations)
    raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
    tgs_bytes = gzip.compress(raw_json, compresslevel=9)

    if len(tgs_bytes) > 62 * 1024 and len(pixel_frames) > 12:
        step = 2
        reduced_frames = pixel_frames[::step]
        reduced_durs = [sum(durations[i : i + step]) for i in range(0, len(durations), step)]
        lottie_dict = build_lottie_pixel_json(reduced_frames, reduced_durs)
        raw_json = json.dumps(lottie_dict, separators=(",", ":")).encode("utf-8")
        tgs_bytes = gzip.compress(raw_json, compresslevel=9)

    sec = round(sum(durations) / 1000.0, 1)
    kb = round(len(tgs_bytes) / 1024.0, 1)
    info = f"Готово! Сетка {grid}x{grid} | {len(pixel_frames)} кадр. ({sec} сек) | {kb} КБ"
    return tgs_bytes, info


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Отправьте GIF или анимацию (из галереи или как файл) — я конвертирую её в пиксельный .TGS стикер с сохранением всех деталей лица и прозрачного фона."
    )


@dp.message(F.animation | F.document | F.video)
async def handle_animation(message: Message, bot: Bot):
    file_id = None
    filename = "anim.gif"

    if message.animation:
        file_id = message.animation.file_id
        filename = message.animation.file_name or "anim.mp4"
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or "video" in mime or fname.endswith((".gif", ".mp4", ".webm")):
            file_id = message.document.file_id
            filename = message.document.file_name or "anim.gif"
    elif message.video:
        file_id = message.video.file_id
        filename = message.video.file_name or "anim.mp4"

    if not file_id:
        await message.answer("Пожалуйста, отправьте файл в формате GIF или MP4.")
        return

    status = await message.answer("Обрабатываю кадры и восстанавливаю детали...")
    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, buf)
        raw_bytes = buf.getvalue()

        uid = message.from_user.id
        settings = get_default_settings()
        USER_CACHE[uid] = {
            "bytes": raw_bytes,
            "filename": filename,
            "settings": settings,
        }

        tgs_bytes, info = await asyncio.to_thread(convert_to_tgs, raw_bytes, filename, settings)
        await status.delete()
        await message.answer_sticker(
            sticker=BufferedInputFile(tgs_bytes, filename="sticker.tgs"),
        )
        await message.answer(info, reply_markup=build_keyboard(settings))
    except Exception as e:
        logger.exception("Conversion error")
        await status.edit_text(f"Ошибка при обработке: {e}")


@dp.callback_query()
async def handle_callback(callback: CallbackQuery):
    uid = callback.from_user.id
    cache = USER_CACHE.get(uid)
    if not cache:
        await callback.answer("Отправьте GIF заново для настройки.", show_alert=True)
        return

    data = callback.data or ""
    settings = cache["settings"]

    if data.startswith("grid:"):
        settings["grid"] = int(data.split(":")[1])
    elif data.startswith("detail:"):
        settings["detail"] = data.split(":")[1]
    elif data == "outline:toggle":
        settings["outline"] = not settings["outline"]

    await callback.answer("Пересобираю стикер...")
    try:
        tgs_bytes, info = await asyncio.to_thread(
            convert_to_tgs, cache["bytes"], cache["filename"], settings
        )
        await callback.message.answer_sticker(
            sticker=BufferedInputFile(tgs_bytes, filename="sticker.tgs"),
        )
        await callback.message.answer(info, reply_markup=build_keyboard(settings))
    except Exception as e:
        logger.exception("Callback rebuild error")
        await callback.message.answer(f"Ошибка пересборки: {e}")


async def health_check(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Web server listening on port {PORT}")


async def main():
    await start_web_server()
    bot = Bot(token=BOT_TOKEN)
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.sleep(2)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
