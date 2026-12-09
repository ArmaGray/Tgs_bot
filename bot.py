import os
import io
import gzip
import json
import asyncio
import logging
from typing import List, Tuple, Dict, Any

import numpy as np
import cv2
from PIL import Image, ImageEnhance, ImageOps
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message,
    CallbackQuery,
    BufferedInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.filters import CommandStart

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

user_settings: Dict[int, Dict[str, Any]] = {}
user_last_media: Dict[int, Tuple[bytes, str]] = {}


def get_settings(user_id: int) -> Dict[str, Any]:
    if user_id not in user_settings:
        user_settings[user_id] = {
            "mode": "pixel",
            "contrast": "high",
            "grid": 28,
        }
    return user_settings[user_id]


def build_keyboard(user_id: int) -> InlineKeyboardMarkup:
    cfg = get_settings(user_id)
    mode = cfg["mode"]
    contrast = cfg["contrast"]
    grid = cfg["grid"]

    row1 = [
        InlineKeyboardButton(
            text=("✅ Пиксель-арт" if mode == "pixel" else "Пиксель-арт"),
            callback_data="set_mode:pixel",
        ),
        InlineKeyboardButton(
            text=("✅ Плавный" if mode == "smooth" else "Плавный"),
            callback_data="set_mode:smooth",
        ),
    ]
    row2 = [
        InlineKeyboardButton(
            text=("✅ Обычный контр." if contrast == "normal" else "Обычный контр."),
            callback_data="set_contrast:normal",
        ),
        InlineKeyboardButton(
            text=("✅ Высокий контр." if contrast == "high" else "Высокий контр."),
            callback_data="set_contrast:high",
        ),
    ]
    rows = [row1, row2]
    if mode == "pixel":
        row3 = [
            InlineKeyboardButton(
                text=(f"✅ {g}x{g}" if grid == g else f"{g}x{g}"),
                callback_data=f"set_grid:{g}",
            )
            for g in (16, 24, 28, 36)
        ]
        rows.append(row3)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def remove_outer_black_background(rgba: np.ndarray) -> np.ndarray:
    alpha = rgba[:, :, 3]
    if np.any(alpha < 250):
        return rgba

    h, w = rgba.shape[:2]
    rgb = rgba[:, :, :3].copy()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    # Проверяем, темные ли углы кадра
    corners = [gray[0, 0], gray[0, w - 1], gray[h - 1, 0], gray[h - 1, w - 1]]
    if np.mean(corners) > 55:
        return rgba

    # Заливка строго от внешних границ (внутренние черные глаза/контуры не трогаем)
    mask = np.zeros((h + 2, w + 2), np.uint8)
    ff_img = gray.copy()
    lo_diff = 35
    up_diff = 35

    seeds = []
    for x in range(w):
        if gray[0, x] < 55:
            seeds.append((x, 0))
        if gray[h - 1, x] < 55:
            seeds.append((x, h - 1))
    for y in range(h):
        if gray[y, 0] < 55:
            seeds.append((0, y))
        if gray[y, w - 1] < 55:
            seeds.append((w - 1, y))

    for sx, sy in seeds:
        if mask[sy + 1, sx + 1] == 0:
            cv2.floodFill(
                ff_img,
                mask,
                (sx, sy),
                255,
                loDiff=(lo_diff,),
                upDiff=(up_diff,),
                flags=cv2.FLOODFILL_MASK_ONLY | (255 << 8),
            )

    bg_mask = mask[1:-1, 1:-1] > 0
    # Мягкое расширение границы фона на 1 пиксель против темного ореола
    kernel = np.ones((2, 2), np.uint8)
    bg_mask = cv2.dilate(bg_mask.astype(np.uint8), kernel, iterations=1) > 0

    out = rgba.copy()
    out[bg_mask, 3] = 0
    return out


def enhance_contrast_and_colors(img: Image.Image, contrast_mode: str) -> Image.Image:
    r, g, b, a = img.split()
    rgb = Image.merge("RGB", (r, g, b))

    if contrast_mode == "high":
        rgb = ImageOps.autocontrast(rgb, cutoff=2)
        rgb = ImageEnhance.Contrast(rgb).enhance(1.55)
        rgb = ImageEnhance.Color(rgb).enhance(1.35)
        rgb = ImageEnhance.Sharpness(rgb).enhance(1.4)

        arr = np.array(rgb, dtype=np.float32)
        # Углубляем темные контуры и глаза, осветляем светлые участки
        lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        dark_mask = lum < 95
        arr[dark_mask] *= 0.45
        light_mask = lum > 195
        arr[light_mask] = np.clip(arr[light_mask] * 1.12 + 12, 0, 255)
        rgb = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    else:
        rgb = ImageEnhance.Contrast(rgb).enhance(1.15)
        rgb = ImageEnhance.Color(rgb).enhance(1.15)

    r2, g2, b2 = rgb.split()
    return Image.merge("RGBA", (r2, g2, b2, a))


def extract_frames(data: bytes, filename: str) -> Tuple[List[Image.Image], List[int]]:
    frames: List[Image.Image] = []
    durations: List[int] = []

    is_video = filename.lower().endswith((".mp4", ".webm", ".mov"))
    if not is_video:
        try:
            im = Image.open(io.BytesIO(data))
            n_frames = getattr(im, "n_frames", 1)
            for idx in range(n_frames):
                im.seek(idx)
                dur = int(im.info.get("duration", 90))
                if dur < 20:
                    dur = 90
                rgba = im.convert("RGBA")
                arr = remove_outer_black_background(np.array(rgba))
                frames.append(Image.fromarray(arr))
                durations.append(dur)
            if frames:
                return frames, durations
        except Exception:
            pass

    # Fallback для MP4/WebM (когда GIF отправлен из галереи)
    tmp_path = f"/tmp/in_{os.getpid()}_{id(data)}.mp4"
    with open(tmp_path, "wb") as f:
        f.write(data)
    try:
        cap = cv2.VideoCapture(tmp_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 1 or fps > 120:
            fps = 15.0
        frame_dur = max(30, int(round(1000.0 / fps)))
        while True:
            ret, bgr = cap.read()
            if not ret:
                break
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            alpha = np.full((rgb.shape[0], rgb.shape[1], 1), 255, dtype=np.uint8)
            rgba = np.concatenate([rgb, alpha], axis=2)
            rgba = remove_outer_black_background(rgba)
            frames.append(Image.fromarray(rgba))
            durations.append(frame_dur)
        cap.release()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return frames, durations


def crop_to_content(frames: List[Image.Image]) -> List[Image.Image]:
    min_x, min_y = 10**9, 10**9
    max_x, max_y = 0, 0
    found = False
    for fr in frames:
        arr = np.array(fr)
        ys, xs = np.where(arr[:, :, 3] > 20)
        if len(xs) > 0:
            found = True
            min_x = min(min_x, int(xs.min()))
            min_y = min(min_y, int(ys.min()))
            max_x = max(max_x, int(xs.max()))
            max_y = max(max_y, int(ys.max()))
    if not found:
        return frames

    pad = 2
    w, h = frames[0].size
    min_x = max(0, min_x - pad)
    min_y = max(0, min_y - pad)
    max_x = min(w - 1, max_x + pad)
    max_y = min(h - 1, max_y + pad)

    cw = max_x - min_x + 1
    ch = max_y - min_y + 1
    side = max(cw, ch)

    out = []
    for fr in frames:
        cropped = fr.crop((min_x, min_y, max_x + 1, max_y + 1))
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        ox = (side - cw) // 2
        oy = (side - ch) // 2
        square.paste(cropped, (ox, oy))
        out.append(square)
    return out


def quantize_frame_rgba(img: Image.Image, num_colors: int) -> np.ndarray:
    arr = np.array(img)
    alpha = arr[:, :, 3]
    visible = alpha > 110
    result = np.zeros_like(arr)
    if not np.any(visible):
        return result

    rgb_vis = arr[visible][:, :3]
    pil_strip = Image.fromarray(rgb_vis.reshape(-1, 1, 3), mode="RGB")
    q_strip = pil_strip.quantize(colors=num_colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    q_rgb = np.array(q_strip.convert("RGB")).reshape(-1, 3)

    result[visible, :3] = q_rgb
    result[visible, 3] = 255
    return result


def build_pixel_shapes_for_frame(q_arr: np.ndarray, scale: float) -> List[Dict[str, Any]]:
    h, w = q_arr.shape[:2]
    visited = np.zeros((h, w), dtype=bool)
    alpha = q_arr[:, :, 3] > 0

    # Группируем прямоугольники по цвету, чтобы минимизировать размер JSON/TGS
    color_rects: Dict[Tuple[int, int, int], List[Tuple[int, int, int, int]]] = {}

    for y in range(h):
        for x in range(w):
            if not alpha[y, x] or visited[y, x]:
                continue
            r, g, b = int(q_arr[y, x, 0]), int(q_arr[y, x, 1]), int(q_arr[y, x, 2])
            color = (r, g, b)

            # Расширяем вправо
            rw = 1
            while (
                x + rw < w
                and alpha[y, x + rw]
                and not visited[y, x + rw]
                and tuple(q_arr[y, x + rw, :3]) == color
            ):
                rw += 1

            # Расширяем вниз
            rh = 1
            while y + rh < h:
                ok = True
                for dx in range(rw):
                    if (
                        not alpha[y + rh, x + dx]
                        or visited[y + rh, x + dx]
                        or tuple(q_arr[y + rh, x + dx, :3]) != color
                    ):
                        ok = False
                        break
                if not ok:
                    break
                rh += 1

            visited[y : y + rh, x : x + rw] = True
            color_rects.setdefault(color, []).append((x, y, rw, rh))

    shapes: List[Dict[str, Any]] = []
    # Небольшое перекрытие (0.35 px) убирает микрощели между векторными квадратами в рендерере Telegram
    bleed = 0.35

    for (r, g, b), rects in color_rects.items():
        items = []
        for x, y, rw, rh in rects:
            px = round((x + rw / 2.0) * scale, 2)
            py = round((y + rh / 2.0) * scale, 2)
            sw = round(rw * scale + bleed, 2)
            sh = round(rh * scale + bleed, 2)
            items.append(
                {
                    "ty": "rc",
                    "d": 1,
                    "s": {"a": 0, "k": [sw, sh]},
                    "p": {"a": 0, "k": [px, py]},
                    "r": {"a": 0, "k": 0},
                }
            )
        items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1]},
                "o": {"a": 0, "k": 100},
                "r": 1,
            }
        )
        items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shapes.append({"ty": "gr", "it": items})

    return shapes


def build_smooth_shapes_for_frame(q_arr: np.ndarray, scale: float, eps_factor: float = 0.012) -> List[Dict[str, Any]]:
    h, w = q_arr.shape[:2]
    alpha = q_arr[:, :, 3] > 0
    rgb = q_arr[:, :, :3]

    unique_colors = np.unique(rgb[alpha], axis=0) if np.any(alpha) else []
    color_areas = []
    for col in unique_colors:
        mask = alpha & np.all(rgb == col, axis=2)
        color_areas.append((int(mask.sum()), tuple(int(c) for c in col), mask))

    # Рисуем от крупных пятен к мелким деталям (глаза/контуры поверх)
    color_areas.sort(key=lambda item: item[0], reverse=True)

    shapes: List[Dict[str, Any]] = []
    for _, (r, g, b), mask in color_areas:
        mask_u8 = (mask.astype(np.uint8)) * 255
        contours, _ = cv2.findContours(mask_u8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        path_items = []
        for cnt in contours:
            if cv2.contourArea(cnt) < 1.5:
                continue
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, eps_factor * peri, True)
            if len(approx) < 3:
                continue
            pts = approx.reshape(-1, 2).astype(np.float32)
            n = len(pts)
            verts = []
            in_t = []
            out_t = []
            for i in range(n):
                p_prev = pts[(i - 1) % n]
                p_curr = pts[i]
                p_next = pts[(i + 1) % n]
                tangent = (p_next - p_prev) * 0.18
                verts.append([round(float(p_curr[0]) * scale, 2), round(float(p_curr[1]) * scale, 2)])
                in_t.append([round(float(-tangent[0]) * scale, 2), round(float(-tangent[1]) * scale, 2)])
                out_t.append([round(float(tangent[0]) * scale, 2), round(float(tangent[1]) * scale, 2)])

            path_items.append(
                {
                    "ty": "sh",
                    "d": 1,
                    "ks": {
                        "a": 0,
                        "k": {
                            "i": in_t,
                            "o": out_t,
                            "v": verts,
                            "c": True,
                        },
                    },
                }
            )

        if not path_items:
            continue

        path_items.append(
            {
                "ty": "fl",
                "c": {"a": 0, "k": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1]},
                "o": {"a": 0, "k": 100},
                "r": 2,
            }
        )
        path_items.append(
            {
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100},
            }
        )
        shapes.append({"ty": "gr", "it": path_items})

    return shapes


def compile_tgs(
    frames: List[Image.Image],
    durations_ms: List[int],
    mode: str,
    contrast_mode: str,
    grid_size: int,
) -> Tuple[bytes, str]:
    fps = 60
    # Ограничиваем слишком длинные гифки до 3 сек (требование Telegram TGS)
    max_total_ms = 3000
    selected_frames: List[Image.Image] = []
    selected_ticks: List[int] = []
    acc_ms = 0

    for fr, dur in zip(frames, durations_ms):
        if acc_ms >= max_total_ms and len(selected_frames) > 0:
            break
        ticks = max(1, int(round((dur / 1000.0) * fps)))
        if acc_ms + dur > max_total_ms and len(selected_frames) > 0:
            rem_ms = max_total_ms - acc_ms
            ticks = max(1, int(round((rem_ms / 1000.0) * fps)))
        selected_frames.append(fr)
        selected_ticks.append(ticks)
        acc_ms += dur

    total_ticks = max(1, sum(selected_ticks))

    # Набор попыток: от выбранного качества к более компактному, чтобы строго уложиться в 62 КБ (и Telegram показал как стикер, а не файл!)
    if mode == "pixel":
        attempts = [
            (grid_size, 16),
            (grid_size, 12),
            (max(16, int(grid_size * 0.8)), 10),
            (18, 8),
            (14, 6),
        ]
    else:
        attempts = [
            (128, 16, 0.012),
            (96, 12, 0.016),
            (72, 10, 0.022),
            (56, 8, 0.028),
            (44, 6, 0.035),
        ]

    best_tgs = b""
    best_info = ""

    for attempt in attempts:
        if mode == "pixel":
            res, n_cols = attempt
            eps = 0.0
            resample = Image.Resampling.NEAREST
        else:
            res, n_cols, eps = attempt
            resample = Image.Resampling.LANCZOS

        scale = 512.0 / float(res)
        layers = []
        cur_tick = 0

        for idx, (fr, ticks) in enumerate(zip(selected_frames, selected_ticks)):
            resized = fr.resize((res, res), resample=resample)
            enhanced = enhance_contrast_and_colors(resized, contrast_mode)
            q_arr = quantize_frame_rgba(enhanced, n_cols)

            if mode == "pixel":
                shapes = build_pixel_shapes_for_frame(q_arr, scale)
            else:
                shapes = build_smooth_shapes_for_frame(q_arr, scale, eps)

            layers.append(
                {
                    "ddd": 0,
                    "ind": idx + 1,
                    "ty": 4,
                    "nm": f"f{idx}",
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
                    "ip": cur_tick,
                    "op": cur_tick + ticks,
                    "st": cur_tick,
                    "bm": 0,
                }
            )
            cur_tick += ticks

        lottie_obj = {
            "tgs": 1,
            "v": "5.7.4",
            "fr": fps,
            "ip": 0,
            "op": total_ticks,
            "w": 512,
            "h": 512,
            "nm": "Sticker",
            "ddd": 0,
            "assets": [],
            "layers": layers,
        }

        raw_json = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9) as gz:
            gz.write(raw_json)
        tgs_bytes = buf.getvalue()

        sec = round(total_ticks / fps, 1)
        kb = round(len(tgs_bytes) / 1024.0, 1)
        label_mode = f"Пиксель-арт {res}x{res}" if mode == "pixel" else f"Плавный {res}px"
        label_c = "Высокий контраст" if contrast_mode == "high" else "Обычный контраст"
        info = f"Готово! {label_mode}, {n_cols} цв. | {len(selected_frames)} кадр. ({sec} сек) | {kb} КБ | {label_c}"

        best_tgs = tgs_bytes
        best_info = info

        # Строгий лимит 61.5 КБ (63000 байт), чтобы Telegram гарантированно принял как анимированный стикер, а не документ
        if len(tgs_bytes) <= 63000:
            break

    return best_tgs, best_info


async def process_and_send(chat_id: int, user_id: int, data: bytes, filename: str) -> None:
    cfg = get_settings(user_id)
    loop = asyncio.get_running_loop()

    def _work() -> Tuple[bytes, str]:
        frames, durations = extract_frames(data, filename)
        if not frames:
            raise ValueError("Не удалось извлечь кадры из файла.")
        frames = crop_to_content(frames)
        return compile_tgs(
            frames=frames,
            durations_ms=durations,
            mode=cfg["mode"],
            contrast_mode=cfg["contrast"],
            grid_size=cfg["grid"],
        )

    tgs_bytes, caption = await loop.run_in_executor(None, _work)

    await bot.send_message(
        chat_id=chat_id,
        text=caption,
        reply_markup=build_keyboard(user_id),
    )
    sticker_file = BufferedInputFile(tgs_bytes, filename="sticker.tgs")
    await bot.send_sticker(chat_id=chat_id, sticker=sticker_file)


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        "Привет! Отправь мне GIF или короткое видео (можно прямо из галереи), "
        "и я превращу его в анимированный стикер .TGS с прозрачным фоном."
    )
    await message.answer(text, reply_markup=build_keyboard(message.from_user.id))


@dp.message(F.animation | F.document | F.video)
async def handle_media(message: Message) -> None:
    user_id = message.from_user.id
    file_id = None
    filename = "anim.gif"

    if message.animation:
        file_id = message.animation.file_id
        filename = message.animation.file_name or "anim.mp4"
    elif message.video:
        file_id = message.video.file_id
        filename = message.video.file_name or "video.mp4"
    elif message.document:
        mime = message.document.mime_type or ""
        fname = (message.document.file_name or "").lower()
        if "gif" in mime or "video" in mime or fname.endswith((".gif", ".mp4", ".webm")):
            file_id = message.document.file_id
            filename = message.document.file_name or "doc.gif"

    if not file_id:
        await message.answer("Отправь, пожалуйста, GIF-анимацию или файл .gif / .mp4.")
        return

    wait_msg = await message.answer("Конвертирую в .TGS...")
    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, buf)
        raw_bytes = buf.getvalue()
        user_last_media[user_id] = (raw_bytes, filename)

        await process_and_send(message.chat.id, user_id, raw_bytes, filename)
    except Exception as exc:
        logger.exception("Ошибка конвертации")
        await message.answer(f"Ошибка при обработке: {exc}")
    finally:
        try:
            await wait_msg.delete()
        except Exception:
            pass


@dp.callback_query(F.data.startswith(("set_mode:", "set_contrast:", "set_grid:")))
async def handle_settings_cb(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    cfg = get_settings(user_id)
    action, val = callback.data.split(":", 1)

    if action == "set_mode":
        cfg["mode"] = val
    elif action == "set_contrast":
        cfg["contrast"] = val
    elif action == "set_grid":
        cfg["grid"] = int(val)

    await callback.answer("Обновляю стикер...")

    if user_id not in user_last_media:
        try:
            await callback.message.edit_reply_markup(reply_markup=build_keyboard(user_id))
        except Exception:
            pass
        return

    raw_bytes, filename = user_last_media[user_id]
    try:
        await process_and_send(callback.message.chat.id, user_id, raw_bytes, filename)
    except Exception as exc:
        logger.exception("Ошибка пересборки")
        await callback.message.answer(f"Не удалось пересобрать: {exc}")


async def health_check(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server() -> None:
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"HTTP server started on port {port}")


async def main() -> None:
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.sleep(2)
    while True:
        try:
            await dp.start_polling(bot)
        except Exception as e:
            logger.warning(f"Polling error, retrying in 5s: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
