import asyncio
import gzip
import io
import json
import logging
import os
import random
import re
import string
import urllib.request
import zipfile
from typing import Dict, List, Optional, Tuple

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramConflictError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    Message,
)
from PIL import Image

from crop_engine import (
    crop_gif_bytes,
    crop_static_image_bytes,
    crop_tgs_or_json_bytes,
    gif_to_tgs_512,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_HOST = (
    os.getenv("RENDER_EXTERNAL_URL", "").strip()
    or os.getenv("WEBHOOK_HOST", "").strip()
    or os.getenv("SELF_URL", "").strip()
)
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook").strip()
PORT = int(os.getenv("PORT", "10000"))

ALLOWED_IDS_RAW = (
    os.getenv("ALLOWED_USER_IDS", "").strip()
    or os.getenv("ALLOWED_USERS", "473133388,6829293240").strip()
)
ALLOWED_USER_IDS = {
    int(uid.strip()) for uid in ALLOWED_IDS_RAW.split(",") if uid.strip().isdigit()
}

PACK_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

MAX_EMOJI_PER_SET = 200
MAX_STICKERS_PER_SET = 120
DEFAULT_EMOJIS = ["✨"]

router = Router()
PENDING_BATCHES: Dict[int, dict] = {}


class BotStates(StatesGroup):
    waiting_crop_input = State()
    waiting_pack_title = State()


def is_allowed(user_id: Optional[int]) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    return user_id in ALLOWED_USER_IDS


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✂️ Обрезка 512×512 (TGS / JSON / PNG / JPEG / GIF / ZIP / Пак)",
                    callback_data="mode_crop",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎨 Пиксель-арт конвертер в TGS (512×512)",
                    callback_data="mode_pixel",
                )
            ],
        ]
    )


def batch_action_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="😀 Создать эмодзи-пак(и) 512×512",
                    callback_data="batch_make:custom_emoji",
                ),
                InlineKeyboardButton(
                    text="🖼 Создать стикерпак(и) 512×512",
                    callback_data="batch_make:regular",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📦 Просто скачать ZIP-архив 512×512",
                    callback_data="batch_make:zip",
                )
            ],
        ]
    )


def _natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _random_suffix(length: int = 6) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


# ==========================================
# PIXEL-ART TO TGS ENGINE (PRESERVED)
# ==========================================
def pixel_image_to_tgs(image_bytes: bytes) -> bytes:
    """Convert pixel-art PNG/JPEG/GIF into crisp 512x512 vector TGS."""
    with Image.open(io.BytesIO(image_bytes)) as im:
        frames_rgba: List[Image.Image] = []
        durations: List[int] = []
        try:
            while True:
                frames_rgba.append(im.convert("RGBA"))
                durations.append(int(im.info.get("duration", 100) or 100))
                im.seek(im.tell() + 1)
        except EOFError:
            pass

    if not frames_rgba:
        raise ValueError("No frames found")

    w, h = frames_rgba[0].size
    scale = min(512.0 / w, 512.0 / h)
    px_w = round(w * scale, 3)
    px_h = round(h * scale, 3)
    off_x = round((512.0 - px_w) / 2.0, 3)
    off_y = round((512.0 - px_h) / 2.0, 3)

    step_x = px_w / w
    step_y = px_h / h

    fps = 30
    layers = []
    cur_frame = 0

    for f_idx, frame in enumerate(frames_rgba):
        dur_ms = durations[f_idx] if f_idx < len(durations) else 100
        dur_frames = max(1, round((dur_ms / 1000.0) * fps))
        ip = cur_frame
        op = cur_frame + dur_frames
        cur_frame = op

        arr = frame.load()
        color_rects: Dict[Tuple[int, int, int, int], List[Tuple[int, int, int, int]]] = {}

        for y in range(h):
            x = 0
            while x < w:
                r, g, b, a = arr[x, y]
                if a < 16:
                    x += 1
                    continue
                run_start = x
                while x < w and arr[x, y] == (r, g, b, a):
                    x += 1
                color_rects.setdefault((r, g, b, a), []).append((run_start, y, x - run_start, 1))

        shapes = []
        for (r, g, b, a), rects in color_rects.items():
            group_items = []
            for rx, ry, rw, rh in rects:
                sw = round(rw * step_x, 2)
                sh = round(rh * step_y, 2)
                cx = round(off_x + (rx + rw / 2.0) * step_x, 2)
                cy = round(off_y + (ry + rh / 2.0) * step_y, 2)
                group_items.append(
                    {
                        "ty": "rc",
                        "d": 1,
                        "s": {"a": 0, "k": [sw, sh]},
                        "p": {"a": 0, "k": [cx, cy]},
                        "r": {"a": 0, "k": 0},
                    }
                )
            group_items.append(
                {
                    "ty": "fl",
                    "c": {"a": 0, "k": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4), 1]},
                    "o": {"a": 0, "k": round((a / 255.0) * 100.0, 2)},
                    "r": 1,
                }
            )
            group_items.append(
                {
                    "ty": "tr",
                    "p": {"a": 0, "k": [0, 0]},
                    "a": {"a": 0, "k": [0, 0]},
                    "s": {"a": 0, "k": [100, 100]},
                    "r": {"a": 0, "k": 0},
                    "o": {"a": 0, "k": 100},
                }
            )
            shapes.append({"ty": "gr", "it": group_items})

        layers.append(
            {
                "ddd": 0,
                "ind": f_idx + 1,
                "ty": 4,
                "nm": f"frame_{f_idx}",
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
                "ip": ip,
                "op": op,
                "st": ip,
                "bm": 0,
            }
        )

    if cur_frame == 0:
        cur_frame = 1

    lottie = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": cur_frame,
        "w": 512,
        "h": 512,
        "nm": "PixelTGS",
        "ddd": 0,
        "assets": [],
        "layers": layers,
        "tgs": 1,
    }
    raw = json.dumps(lottie, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return gzip.compress(raw, compresslevel=9)


# ==========================================
# CROP & PACK PREPARATION HELPERS
# ==========================================
PreparedItem = Tuple[str, bytes, str]


def prepare_single_item_for_pack(filename: str, data: bytes) -> PreparedItem:
    base, ext = os.path.splitext(filename)
    ext_low = ext.lower()

    if ext_low == ".tgs":
        tgs_bytes, _ = crop_tgs_or_json_bytes(data, is_tgs=True)
        return f"{base}_512.tgs", tgs_bytes, "animated"

    if ext_low == ".json":
        tgs_bytes, _ = crop_tgs_or_json_bytes(data, is_tgs=False)
        return f"{base}_512.tgs", tgs_bytes, "animated"

    if ext_low == ".gif":
        tgs_bytes = gif_to_tgs_512(data)
        return f"{base}_512.tgs", tgs_bytes, "animated"

    if ext_low in {".png", ".jpg", ".jpeg", ".webp"}:
        png_bytes = crop_static_image_bytes(data, out_format="PNG")
        return f"{base}_512.png", png_bytes, "static"

    raise ValueError(f"Unsupported format: {ext_low}")


def prepare_zip_items(zip_bytes: bytes) -> Tuple[List[PreparedItem], List[str]]:
    supported_exts = {".tgs", ".json", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
    items: List[PreparedItem] = []
    errors: List[str] = []

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin:
        entries = sorted(
            [
                info
                for info in zin.infolist()
                if not info.is_dir()
                and not os.path.basename(info.filename).startswith(".")
                and "__MACOSX" not in info.filename
            ],
            key=lambda i: _natural_key(i.filename),
        )

        for info in entries:
            fname = os.path.basename(info.filename)
            _, ext = os.path.splitext(fname)
            if ext.lower() not in supported_exts:
                continue

            raw = zin.read(info.filename)
            try:
                item = prepare_single_item_for_pack(fname, raw)
                items.append(item)
            except Exception as exc:
                logger.warning("Failed cropping %s in ZIP: %s", fname, exc)
                errors.append(f"{fname}: {exc}")

    return items, errors


def build_zip_from_items(items: List[PreparedItem]) -> bytes:
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        used_names = set()
        for out_name, out_data, _ in items:
            unique_name = out_name
            counter = 2
            while unique_name in used_names:
                b, e = os.path.splitext(out_name)
                unique_name = f"{b}_{counter}{e}"
                counter += 1
            used_names.add(unique_name)
            zout.writestr(unique_name, out_data)
    return out_buf.getvalue()


async def download_tg_file(bot: Bot, file_id: str) -> bytes:
    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buf)
    return buf.getvalue()


async def prepare_pack_link_items(
    bot: Bot, pack_name: str
) -> Tuple[List[PreparedItem], int, List[str]]:
    sticker_set = await bot.get_sticker_set(pack_name)
    stickers = sticker_set.stickers
    items: List[PreparedItem] = []
    skipped_video = 0
    errors: List[str] = []

    for idx, st in enumerate(stickers, start=1):
        if st.is_video:
            skipped_video += 1
            continue

        try:
            raw = await download_tg_file(bot, st.file_id)
            if st.is_animated:
                tgs_bytes, _ = await asyncio.to_thread(crop_tgs_or_json_bytes, raw, True)
                items.append((f"{idx:03d}_{pack_name}.tgs", tgs_bytes, "animated"))
            else:
                png_bytes = await asyncio.to_thread(crop_static_image_bytes, raw, "PNG")
                items.append((f"{idx:03d}_{pack_name}.png", png_bytes, "static"))
        except Exception as exc:
            logger.warning("Failed sticker #%d in %s: %s", idx, pack_name, exc)
            errors.append(f"#{idx}: {exc}")

    return items, skipped_video, errors


# ==========================================
# TELEGRAM SET CREATOR (WITH AUTO-SPLITTING)
# ==========================================
async def _tg_call_with_retry(coro_factory):
    for attempt in range(5):
        try:
            return await coro_factory()
        except TelegramRetryAfter as e:
            wait_sec = float(e.retry_after) + 1.0
            logger.warning("FloodWait %ss on attempt %d", wait_sec, attempt + 1)
            await asyncio.sleep(wait_sec)
    return await coro_factory()


async def create_telegram_sets_from_items(
    bot: Bot,
    user_id: int,
    items: List[PreparedItem],
    sticker_type: str,
    base_title: str,
    status_msg: Message,
) -> List[Tuple[str, str, int]]:
    me = await bot.get_me()
    bot_username = me.username

    per_set_limit = MAX_EMOJI_PER_SET if sticker_type == "custom_emoji" else MAX_STICKERS_PER_SET
    chunks = [items[i : i + per_set_limit] for i in range(0, len(items), per_set_limit)]
    total_parts = len(chunks)

    created_sets: List[Tuple[str, str, int]] = []
    prefix = "emj" if sticker_type == "custom_emoji" else "stk"

    for part_idx, chunk in enumerate(chunks, start=1):
        short_name = f"{prefix}_{_random_suffix(6)}_p{part_idx}_by_{bot_username}"
        if total_parts == 1:
            part_title = f"{base_title} (@{bot_username})"[:64]
        else:
            part_title = f"{base_title} #{part_idx}/{total_parts} (@{bot_username})"[:64]

        first_fname, first_bytes, first_fmt = chunk[0]
        first_sticker = InputSticker(
            sticker=BufferedInputFile(first_bytes, filename=first_fname),
            format=first_fmt,
            emoji_list=DEFAULT_EMOJIS,
        )

        await status_msg.edit_text(
            f"🚀 Создаю набор {part_idx}/{total_parts}: «{part_title}» (1/{len(chunk)})..."
        )

        await _tg_call_with_retry(
            lambda: bot.create_new_sticker_set(
                user_id=user_id,
                name=short_name,
                title=part_title,
                stickers=[first_sticker],
                sticker_type=sticker_type,
            )
        )

        for idx, (fname, fbytes, fmt) in enumerate(chunk[1:], start=2):
            inp_sticker = InputSticker(
                sticker=BufferedInputFile(fbytes, filename=fname),
                format=fmt,
                emoji_list=DEFAULT_EMOJIS,
            )
            await _tg_call_with_retry(
                lambda s=inp_sticker: bot.add_sticker_to_set(
                    user_id=user_id,
                    name=short_name,
                    sticker=s,
                )
            )
            if idx % 15 == 0 or idx == len(chunk):
                try:
                    await status_msg.edit_text(
                        f"📥 Набор {part_idx}/{total_parts} «{part_title}»: загружено {idx}/{len(chunk)}..."
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.15)

        url_kind = "addemoji" if sticker_type == "custom_emoji" else "addstickers"
        share_url = f"https://t.me/{url_kind}/{short_name}"
        created_sets.append((part_title, share_url, len(chunk)))

    return created_sets


# ==========================================
# HANDLERS
# ==========================================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    await state.set_state(BotStates.waiting_crop_input)
    await message.answer(
        "👋 Привет! Я обрезаю материалы под **512×512 с учётом амплитуды движения** "
        "и сразу собираю из них **наборы стикеров или эмодзи (512×512)**.\n\n"
        "Отправь мне:\n"
        "• Архив `.zip` с файлами (`.tgs`, `.json`, `.png`, `.jpg`/`.jpeg`, `.gif`)\n"
        "• Ссылку на существующий стикерпак или эмодзи-пак (`t.me/addstickers/...` или `t.me/addemoji/...`)\n"
        "• Или одиночный файл (`.tgs`, `.json`, `.png`, `.jpeg`, `.gif`)",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown",
    )


@router.message(Command("crop"))
async def cmd_crop(message: Message, state: FSMContext):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    await state.set_state(BotStates.waiting_crop_input)
    await message.answer(
        "✂️ Режим **обрезки 512×512** включён. Пришли `.zip` архив, ссылку на пак или отдельный файл.",
        parse_mode="Markdown",
    )


@router.callback_query(F.data == "mode_crop")
async def cb_mode_crop(callback: CallbackQuery, state: FSMContext):
    if not is_allowed(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(BotStates.waiting_crop_input)
    await callback.message.answer(
        "✂️ Режим **обрезки 512×512** включён.\n"
        "Пришли `.zip` архив, ссылку `t.me/addstickers/...` / `t.me/addemoji/...` или одиночный файл.",
        parse_mode="Markdown",
    )
    await callback.answer()


@router.callback_query(F.data == "mode_pixel")
async def cb_mode_pixel(callback: CallbackQuery, state: FSMContext):
    if not is_allowed(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await callback.message.answer(
        "🎨 Режим **пиксель-арт -> TGS** включён. Пришли пиксельное изображение (PNG/JPEG/GIF)."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("batch_make:"))
async def cb_batch_make(callback: CallbackQuery, bot: Bot, state: FSMContext):
    user_id = callback.from_user.id
    if not is_allowed(user_id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    batch = PENDING_BATCHES.get(user_id)
    if not batch or not batch.get("items"):
        await callback.answer("Нет подготовленных файлов. Отправь архив или ссылку заново.", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    await callback.answer()

    if action == "zip":
        items: List[PreparedItem] = batch["items"]
        base_name = batch.get("base_title", "cropped_512")
        zip_bytes = await asyncio.to_thread(build_zip_from_items, items)
        doc = BufferedInputFile(zip_bytes, filename=f"{base_name}_512x512.zip")
        await callback.message.answer_document(
            doc,
            caption=f"📦 Готовый архив 512×512 ({len(items)} файлов).",
        )
        return

    batch["sticker_type"] = action
    await state.set_state(BotStates.waiting_pack_title)
    kind_label = "эмодзи-пака" if action == "custom_emoji" else "стикерпака"
    default_title = batch.get("base_title", "Cropped Pack")

    await callback.message.answer(
        f"✏️ Напиши **название для {kind_label}** (или отправь `.` чтобы использовать `{default_title}`):",
        parse_mode="Markdown",
    )


@router.message(BotStates.waiting_pack_title, F.text)
async def handle_pack_title_input(message: Message, bot: Bot, state: FSMContext):
    user_id = message.from_user.id if message.from_user else 0
    if not is_allowed(user_id):
        return

    batch = PENDING_BATCHES.get(user_id)
    if not batch or not batch.get("items"):
        await state.set_state(BotStates.waiting_crop_input)
        await message.answer("⚠️ Сессия истекла. Отправь `.zip` архив или ссылку заново.", parse_mode="Markdown")
        return

    raw_title = (message.text or "").strip()
    if raw_title == "." or not raw_title:
        title = batch.get("base_title", "Cropped Pack")
    else:
        title = raw_title[:45]

    sticker_type = batch.get("sticker_type", "custom_emoji")
    items: List[PreparedItem] = batch["items"]

    await state.set_state(BotStates.waiting_crop_input)
    status_msg = await message.answer("⏳ Начинаю сборку набора 512×512 в Telegram...")

    try:
        created_sets = await create_telegram_sets_from_items(
            bot=bot,
            user_id=user_id,
            items=items,
            sticker_type=sticker_type,
            base_title=title,
            status_msg=status_msg,
        )

        kind_word = "Эмодзи-паки (512×512)" if sticker_type == "custom_emoji" else "Стикерпаки (512×512)"
        lines = [f"✅ **Готово! Созданы {kind_word}:**\n"]
        for set_title, share_url, cnt in created_sets:
            lines.append(f"• [{set_title}]({share_url}) — **{cnt} шт.**")

        await status_msg.edit_text(
            "\n".join(lines),
            parse_mode="Markdown",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.exception("Failed creating Telegram sticker/emoji set")
        await status_msg.edit_text(f"❌ Ошибка при создании набора: {exc}")


@router.message(F.text)
async def handle_text(message: Message, bot: Bot, state: FSMContext):
    user_id = message.from_user.id if message.from_user else 0
    if not is_allowed(user_id):
        return

    text = (message.text or "").strip()
    match = PACK_LINK_RE.search(text)
    if not match:
        await message.answer(
            "Пришли `.zip` архив, ссылку вида `https://t.me/addstickers/...` или `https://t.me/addemoji/...`, "
            "либо отдельный файл (`.tgs`, `.json`, `.png`, `.jpeg`, `.gif`).",
            parse_mode="Markdown",
        )
        return

    pack_name = match.group(1)
    status_msg = await message.answer(
        f"⏳ Скачиваю и обрезаю пак `{pack_name}` до краёв 512×512...",
        parse_mode="Markdown",
    )

    try:
        items, skipped_video, errors = await prepare_pack_link_items(bot, pack_name)
        if not items:
            await status_msg.edit_text(
                f"❌ Не удалось подготовить стикеры из пака `{pack_name}`."
                + (f"\nПропущено видео (.webm): {skipped_video}" if skipped_video else ""),
                parse_mode="Markdown",
            )
            return

        PENDING_BATCHES[user_id] = {
            "items": items,
            "base_title": pack_name,
        }

        info_lines = [
            f"✅ Пак `{pack_name}` обрезан под **512×512** (с учётом амплитуды).",
            f"📦 Готово файлов: **{len(items)}**",
        ]
        if skipped_video:
            info_lines.append(f"⚠️ Пропущено видео-стикеров (.webm): {skipped_video}")
        if errors:
            info_lines.append(f"⚠️ Ошибок: {len(errors)}")
        info_lines.append("\nЧто сделать с результатом?")

        await status_msg.edit_text(
            "\n".join(info_lines),
            reply_markup=batch_action_kb(),
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.exception("Error processing sticker pack %s", pack_name)
        await status_msg.edit_text(f"❌ Ошибка при обработке пака `{pack_name}`: {exc}", parse_mode="Markdown")


@router.message(F.sticker)
async def handle_sticker(message: Message, bot: Bot):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    st = message.sticker
    if st.is_video:
        await message.answer("⚠️ Видео-стикеры (.webm) не поддерживаются для обрезки.")
        return

    status_msg = await message.answer("⏳ Обрезаю стикер под 512×512...")
    try:
        raw = await download_tg_file(bot, st.file_id)
        if st.is_animated:
            tgs_bytes, _ = await asyncio.to_thread(crop_tgs_or_json_bytes, raw, True)
            doc = BufferedInputFile(tgs_bytes, filename="sticker_512.tgs")
        else:
            png_bytes = await asyncio.to_thread(crop_static_image_bytes, raw, "PNG")
            doc = BufferedInputFile(png_bytes, filename="sticker_512.png")

        await message.answer_document(doc, caption="✅ Обрезано под 512×512 с учётом амплитуды.")
        await status_msg.delete()
    except Exception as exc:
        logger.exception("Error cropping single sticker")
        await status_msg.edit_text(f"❌ Ошибка обрезки стикера: {exc}")


@router.message(F.photo)
async def handle_photo(message: Message, bot: Bot, state: FSMContext):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    current_state = await state.get_state()
    photo = message.photo[-1]
    raw = await download_tg_file(bot, photo.file_id)

    if current_state is None:
        tgs_bytes = await asyncio.to_thread(pixel_image_to_tgs, raw)
        doc = BufferedInputFile(tgs_bytes, filename="pixel_512.tgs")
        await message.answer_document(doc, caption="✅ Пиксель-арт сконвертирован в TGS 512×512.")
        return

    status_msg = await message.answer("⏳ Обрезаю изображение под 512×512...")
    try:
        png_bytes = await asyncio.to_thread(crop_static_image_bytes, raw, "PNG")
        doc = BufferedInputFile(png_bytes, filename="image_512.png")
        await message.answer_document(doc, caption="✅ Обрезано под 512×512.")
        await status_msg.delete()
    except Exception as exc:
        logger.exception("Error cropping photo")
        await status_msg.edit_text(f"❌ Ошибка: {exc}")


@router.message(F.animation)
async def handle_animation(message: Message, bot: Bot):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    anim = message.animation
    fname = anim.file_name or "animation.gif"
    status_msg = await message.answer("⏳ Обрезаю анимацию под 512×512 с учётом амплитуды...")
    try:
        raw = await download_tg_file(bot, anim.file_id)
        if fname.lower().endswith(".tgs"):
            tgs_bytes, _ = await asyncio.to_thread(crop_tgs_or_json_bytes, raw, True)
            doc = BufferedInputFile(tgs_bytes, filename="animation_512.tgs")
        else:
            gif_bytes = await asyncio.to_thread(crop_gif_bytes, raw)
            doc = BufferedInputFile(gif_bytes, filename="animation_512.gif")

        await message.answer_document(doc, caption="✅ Анимация обрезана под 512×512.")
        await status_msg.delete()
    except Exception as exc:
        logger.exception("Error cropping animation")
        await status_msg.edit_text(f"❌ Ошибка обрезки анимации: {exc}")


@router.message(F.document)
async def handle_document(message: Message, bot: Bot, state: FSMContext):
    user_id = message.from_user.id if message.from_user else 0
    if not is_allowed(user_id):
        return

    doc_in = message.document
    fname = doc_in.file_name or "file"
    base_name, ext = os.path.splitext(fname)
    ext_low = ext.lower()
    current_state = await state.get_state()

    if doc_in.file_size and doc_in.file_size > 20 * 1024 * 1024:
        await message.answer("⚠️ Файл превышает лимит Telegram Bot API (20 МБ).")
        return

    raw = await download_tg_file(bot, doc_in.file_id)

    if current_state is None and ext_low in {".png", ".jpg", ".jpeg", ".gif"}:
        status_msg = await message.answer("⏳ Конвертирую пиксель-арт в TGS...")
        try:
            tgs_bytes = await asyncio.to_thread(pixel_image_to_tgs, raw)
            out_doc = BufferedInputFile(tgs_bytes, filename=f"{base_name}_pixel.tgs")
            await message.answer_document(out_doc, caption="✅ Готово (TGS 512×512).")
            await status_msg.delete()
        except Exception as exc:
            await status_msg.edit_text(f"❌ Ошибка конвертации: {exc}")
        return

    if ext_low == ".zip":
        status_msg = await message.answer(
            f"⏳ Распаковываю `{fname}` и обрезаю файлы до краёв 512×512 с учётом амплитуды...",
            parse_mode="Markdown",
        )
        try:
            items, errors = await asyncio.to_thread(prepare_zip_items, raw)
            if not items:
                await status_msg.edit_text(
                    "❌ В архиве не найдено поддерживаемых файлов (`.tgs`, `.json`, `.png`, `.jpg`, `.jpeg`, `.gif`).",
                    parse_mode="Markdown",
                )
                return

            PENDING_BATCHES[user_id] = {
                "items": items,
                "base_title": base_name or "Cropped Pack",
            }

            info_lines = [
                f"✅ Архив `{fname}` обработан и обрезан под **512×512**.",
                f"📦 Подготовлено файлов: **{len(items)}**",
            ]
            if len(items) > MAX_STICKERS_PER_SET:
                info_lines.append(
                    f"ℹ️ При создании стикерпака будет автоматически разбито на несколько наборов (по {MAX_STICKERS_PER_SET} шт.)."
                )
            if len(items) > MAX_EMOJI_PER_SET:
                info_lines.append(
                    f"ℹ️ При создании эмодзи-пака будет автоматически разбито на несколько наборов (по {MAX_EMOJI_PER_SET} шт.)."
                )
            if errors:
                info_lines.append(f"⚠️ Пропущено с ошибками: {len(errors)}")
            info_lines.append("\nВыбери действие:")

            await status_msg.edit_text(
                "\n".join(info_lines),
                reply_markup=batch_action_kb(),
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.exception("Error processing ZIP archive")
            await status_msg.edit_text(f"❌ Ошибка обработки архива: {exc}")
        return

    if ext_low in {".tgs", ".json", ".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        status_msg = await message.answer(f"⏳ Обрезаю `{fname}` под 512×512...", parse_mode="Markdown")
        try:
            if ext_low == ".tgs":
                tgs_bytes, _ = await asyncio.to_thread(crop_tgs_or_json_bytes, raw, True)
                outputs = [(f"{base_name}_512.tgs", tgs_bytes)]
            elif ext_low == ".json":
                tgs_bytes, json_bytes = await asyncio.to_thread(crop_tgs_or_json_bytes, raw, False)
                outputs = [(f"{base_name}_512.tgs", tgs_bytes), (f"{base_name}_512.json", json_bytes)]
            elif ext_low == ".gif":
                gif_bytes = await asyncio.to_thread(crop_gif_bytes, raw)
                outputs = [(f"{base_name}_512.gif", gif_bytes)]
            else:
                png_bytes = await asyncio.to_thread(crop_static_image_bytes, raw, "PNG")
                outputs = [(f"{base_name}_512.png", png_bytes)]

            for out_name, out_data in outputs:
                out_doc = BufferedInputFile(out_data, filename=out_name)
                await message.answer_document(
                    out_doc,
                    caption=f"✅ `{out_name}` (512×512, с учётом амплитуды)",
                    parse_mode="Markdown",
                )
            await status_msg.delete()
        except Exception as exc:
            logger.exception("Error cropping document %s", fname)
            await status_msg.edit_text(f"❌ Ошибка обрезки `{fname}`: {exc}", parse_mode="Markdown")
        return

    await message.answer(
        "⚠️ Неподдерживаемый формат. Отправь `.tgs`, `.json`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.zip` "
        "или ссылку на стикерпак.",
        parse_mode="Markdown",
    )


# ==========================================
# WEBHOOK / POLLING & RENDER HEALTHCHECK SERVER
# ==========================================
async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


async def self_ping_task():
    await asyncio.sleep(25)
    while True:
        if WEBHOOK_HOST:
            try:
                def _ping():
                    req = urllib.request.Request(
                        WEBHOOK_HOST, headers={"User-Agent": "RenderKeepAlive/1.0"}
                    )
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        resp.read()

                await asyncio.to_thread(_ping)
            except Exception as exc:
                logger.debug("KeepAlive ping warning: %s", exc)
        await asyncio.sleep(480)


async def on_startup_webhook(bot: Bot):
    webhook_url = f"{WEBHOOK_HOST.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(webhook_url, drop_pending_updates=False)
    asyncio.create_task(self_ping_task())
    logger.info("Webhook mode enabled at %s", webhook_url)


async def run_polling_safe(bot: Bot, dp: Dispatcher):
    # Wait briefly on startup so an older Render deploy container shuts down cleanly
    await asyncio.sleep(4)
    await bot.delete_webhook(drop_pending_updates=False)

    backoff = 4.0
    while True:
        try:
            logger.info("Starting polling...")
            await dp.start_polling(bot, handle_signals=False)
            break
        except TelegramConflictError:
            logger.warning(
                "TelegramConflictError: another instance is active. Retrying in %.1fs...",
                backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(25.0, backoff * 1.5)
        except Exception as exc:
            logger.exception("Polling error: %s. Retrying in 5s...", exc)
            await asyncio.sleep(5.0)


async def run_polling_with_http(bot: Bot, dp: Dispatcher):
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    logger.info("Health server listening on port %s", PORT)

    try:
        await run_polling_safe(bot, dp)
    finally:
        await runner.cleanup()


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required")

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    if WEBHOOK_HOST:
        from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

        dp.startup.register(on_startup_webhook)
        app = web.Application()
        app.router.add_get("/", health_handler)
        app.router.add_get("/health", health_handler)

        SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)
        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(run_polling_with_http(bot, dp))


if __name__ == "__main__":
    main()
