import asyncio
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

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramConflictError, TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    Message,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from crop_engine import (
    crop_gif_bytes,
    crop_static_image_bytes,
    crop_tgs_or_json_bytes,
    crop_webm_bytes,
    gif_to_tgs_512,
)
from pixel_engine import convert_any_to_pixel_tgs

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

DEFAULT_ALLOWED = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "").strip()
if env_users:
    for uid in env_users.split(","):
        uid = uid.strip()
        if uid.isdigit():
            DEFAULT_ALLOWED.add(int(uid))
ALLOWED_USERS = DEFAULT_ALLOWED

RENDER_EXTERNAL_URL = (
    os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    or os.environ.get("SELF_URL", "").strip()
).rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN.split(':')[0]}"

PACK_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

PALETTE_LABELS = {
    "orig": "Оригинал",
    "retro_red": "Ретро-постер",
    "sepia": "Сепия",
    "newsprint": "Газета",
    "gb": "GameBoy",
    "pico8": "PICO-8",
    "nes": "NES",
    "1bit": "1-Bit Ч/Б",
}

BG_LABELS = {
    "auto": "Фон: Авто",
    "strong": "Фон: Сильно",
    "off": "Фон: Выкл",
}

USER_STATE: Dict[int, dict] = {}
PENDING_BATCHES: Dict[int, dict] = {}
BOT_USERNAME_CACHE: Optional[str] = None
PROCESS_SEMAPHORE = asyncio.Semaphore(2)


def get_user_state(uid: int) -> dict:
    if uid not in USER_STATE:
        USER_STATE[uid] = {
            "mode": "crop",  # "crop" | "pixel"
            "grid": 24,
            "palette": "orig",
            "dither": False,
            "outline": False,
            "speed": 1.0,
            "bg": "auto",
            "last_file": None,
            "last_name": "sticker.gif",
        }
    return USER_STATE[uid]


def build_main_keyboard(state: dict) -> InlineKeyboardMarkup:
    mode = state.get("mode", "crop")
    rows = [
        [
            InlineKeyboardButton(
                text=f"{'✅ ' if mode == 'crop' else ''}✂️ Обрезка 512×512 (TGS / JSON / PNG / JPEG / GIF / WEBM)",
                callback_data="cfg:mode:crop",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"{'✅ ' if mode == 'pixel' else ''}🎨 Пиксель-арт конвертер в TGS (512×512)",
                callback_data="cfg:mode:pixel",
            )
        ],
    ]

    if mode == "pixel":
        g = state["grid"]
        pal = state["palette"]
        dith = state["dither"]
        out = state["outline"]
        spd = state["speed"]
        bg = state["bg"]

        rows.extend([
            [
                InlineKeyboardButton(text=f"{'✅ ' if g == 12 else ''}12×12", callback_data="cfg:grid:12"),
                InlineKeyboardButton(text=f"{'✅ ' if g == 16 else ''}16×16", callback_data="cfg:grid:16"),
                InlineKeyboardButton(text=f"{'✅ ' if g == 24 else ''}24×24", callback_data="cfg:grid:24"),
            ],
            [
                InlineKeyboardButton(text=f"{'✅ ' if g == 32 else ''}32×32", callback_data="cfg:grid:32"),
                InlineKeyboardButton(text=f"{'✅ ' if g == 48 else ''}48×48", callback_data="cfg:grid:48"),
                InlineKeyboardButton(text=f"{'✅ ' if g == 64 else ''}64×64", callback_data="cfg:grid:64"),
            ],
            [
                InlineKeyboardButton(text=f"🎨 {PALETTE_LABELS.get(pal, 'Оригинал')}", callback_data="cfg:pal:next"),
                InlineKeyboardButton(text=f"{'✅' if dith else '⬜'} Дизеринг", callback_data=f"cfg:dither:{0 if dith else 1}"),
            ],
            [
                InlineKeyboardButton(text=f"{'✅' if out else '⬜'} Контур 1px", callback_data=f"cfg:outline:{0 if out else 1}"),
                InlineKeyboardButton(text=f"🧹 {BG_LABELS.get(bg, 'Фон: Авто')}", callback_data="cfg:bg:next"),
            ],
            [
                InlineKeyboardButton(text=f"{'✅ ' if spd == 0.5 else ''}0.5x", callback_data="cfg:speed:0.5"),
                InlineKeyboardButton(text=f"{'✅ ' if spd == 1.0 else ''}1x", callback_data="cfg:speed:1.0"),
                InlineKeyboardButton(text=f"{'✅ ' if spd == 1.5 else ''}1.5x", callback_data="cfg:speed:1.5"),
                InlineKeyboardButton(text=f"{'✅ ' if spd == 2.0 else ''}2x", callback_data="cfg:speed:2.0"),
            ],
        ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_batch_action_keyboard(total_items: int) -> InlineKeyboardMarkup:
    emoji_packs = (total_items + 199) // 200
    sticker_packs = (total_items + 119) // 120
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"😀 Создать эмодзи-пак 512×512 ({emoji_packs} шт.)",
                    callback_data="batch:make:custom_emoji",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🖼 Создать стикерпак 512×512 ({sticker_packs} шт.)",
                    callback_data="batch:make:regular",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📦 Скачать ZIP-архив 512×512",
                    callback_data="batch:zip",
                )
            ],
        ]
    )


def format_welcome_text(state: dict) -> str:
    mode = state.get("mode", "crop")
    if mode == "crop":
        return (
            "✂️ <b>Режим: Обрезка до краёв 512×512</b>\n\n"
            "Обрезаю до краёв <b>512×512</b> с учётом всей амплитуды движения и сразу собираю из них наборы "
            "стикеров или эмодзи (512×512).\n\n"
            "Отправь мне:\n"
            "• Архив <code>.zip</code> с файлами (<code>.tgs</code>, <code>.json</code>, <code>.png</code>, <code>.jpg</code>/<code>.jpeg</code>, <code>.gif</code>, <code>.webm</code>)\n"
            "• Ссылку на существующий стикерпак или эмодзи-пак (<code>t.me/addstickers/...</code> или <code>t.me/addemoji/...</code>)\n"
            "• Или одиночный файл / стикер (<code>.tgs</code>, <code>.json</code>, <code>.png</code>, <code>.jpeg</code>, <code>.gif</code>, <code>.webm</code>)"
        )
    return (
        "🎨 <b>Режим: Пиксель-арт конвертер в TGS (512×512)</b>\n\n"
        "• Отправь файл или стикер (PNG, GIF, WEBP, JPG, MP4, WEBM, SVG, JSON, TGS) — сделаю пиксельный <b>.TGS</b>.\n"
        "• Отправь <code>.zip</code> — соберу пиксельный эмодзи-пак 512×512."
    )


def _crop_one_for_batch(raw_bytes: bytes, filename: str) -> Tuple[str, bytes, str, bytes]:
    """
    Crop a single file to 512x512 with motion amplitude.
    Returns (zip_entry_name, zip_entry_bytes, tg_sticker_format, tg_upload_bytes).
    tg_sticker_format is one of: 'animated' (.tgs), 'video' (.webm), 'static' (.png).
    """
    ext = os.path.splitext(filename)[1].lower()
    stem = os.path.splitext(os.path.basename(filename))[0] or "item"

    if ext == ".tgs" or raw_bytes[:2] == b"\x1f\x8b":
        tgs_bytes, _ = crop_tgs_or_json_bytes(raw_bytes, is_tgs=True)
        return f"{stem}.tgs", tgs_bytes, "animated", tgs_bytes

    if ext == ".json" or raw_bytes.lstrip()[:1] == b"{":
        tgs_bytes, json_bytes = crop_tgs_or_json_bytes(raw_bytes, is_tgs=False)
        return f"{stem}.json", json_bytes, "animated", tgs_bytes

    if ext == ".webm":
        webm_bytes = crop_webm_bytes(raw_bytes)
        return f"{stem}.webm", webm_bytes, "video", webm_bytes

    if ext == ".gif":
        gif_bytes = crop_gif_bytes(raw_bytes)
        tgs_bytes = gif_to_tgs_512(raw_bytes)
        return f"{stem}.gif", gif_bytes, "animated", tgs_bytes

    png_bytes = crop_static_image_bytes(raw_bytes, out_format="PNG")
    return f"{stem}.png", png_bytes, "static", png_bytes


def _build_zip_volumes(items: List[Tuple[str, bytes]], base_name: str, max_bytes: int = 47 * 1024 * 1024) -> List[Tuple[str, bytes]]:
    volumes: List[Tuple[str, bytes]] = []
    cur_buf = io.BytesIO()
    cur_zf = zipfile.ZipFile(cur_buf, "w", compression=zipfile.ZIP_DEFLATED)
    cur_size = 0
    part = 1

    for fname, fbytes in items:
        if cur_size > 0 and cur_size + len(fbytes) > max_bytes:
            cur_zf.close()
            volumes.append((f"{base_name}_part{part}.zip", cur_buf.getvalue()))
            part += 1
            cur_buf = io.BytesIO()
            cur_zf = zipfile.ZipFile(cur_buf, "w", compression=zipfile.ZIP_DEFLATED)
            cur_size = 0

        cur_zf.writestr(fname, fbytes)
        cur_size += len(fbytes)

    cur_zf.close()
    final_name = f"{base_name}.zip" if part == 1 else f"{base_name}_part{part}.zip"
    volumes.append((final_name, cur_buf.getvalue()))
    return volumes


async def get_bot_username(bot: Bot) -> str:
    global BOT_USERNAME_CACHE
    if BOT_USERNAME_CACHE:
        return BOT_USERNAME_CACHE
    me = await bot.get_me()
    BOT_USERNAME_CACHE = me.username
    return BOT_USERNAME_CACHE


async def download_file_bytes(bot: Bot, file_id: str) -> bytes:
    tg_file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buf)
    return buf.getvalue()


async def safe_tg_call(coro_factory, max_retries: int = 6):
    for attempt in range(max_retries):
        try:
            return await coro_factory()
        except TelegramRetryAfter as e:
            wait_sec = float(e.retry_after) + 1.5
            logger.warning(f"Flood control: sleeping {wait_sec}s...")
            await asyncio.sleep(wait_sec)
        except Exception:
            if attempt == max_retries - 1:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


async def create_telegram_packs_from_batch(
    bot: Bot,
    uid: int,
    batch_items: List[Tuple[str, bytes, str, bytes]],
    base_title: str,
    sticker_type: str,  # "custom_emoji" | "regular"
    status_msg: Message,
) -> List[Tuple[str, str, int]]:
    bot_username = await get_bot_username(bot)
    chunk_size = 200 if sticker_type == "custom_emoji" else 120
    chunks = [batch_items[i : i + chunk_size] for i in range(0, len(batch_items), chunk_size)]
    created: List[Tuple[str, str, int]] = []
    emoji_list = ["✨"]

    for part_idx, chunk in enumerate(chunks, start=1):
        rand_suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        prefix = "em" if sticker_type == "custom_emoji" else "st"
        pack_name = f"{prefix}_{rand_suffix}_p{part_idx}_by_{bot_username}"
        raw_title = base_title if len(chunks) == 1 else f"{base_title} #{part_idx}/{len(chunks)}"
        pack_title = f"{raw_title} (@{bot_username})"[:64]

        first_zip_name, _, first_fmt, first_bytes = chunk[0]
        ext_map = {"animated": "sticker.tgs", "video": "sticker.webm", "static": "sticker.png"}
        first_input = InputSticker(
            sticker=BufferedInputFile(first_bytes, filename=ext_map.get(first_fmt, first_zip_name)),
            format=first_fmt,
            emoji_list=emoji_list,
        )

        await safe_tg_call(
            lambda: bot.create_new_sticker_set(
                user_id=uid,
                name=pack_name,
                title=pack_title,
                stickers=[first_input],
                sticker_type=sticker_type,
            )
        )

        for idx, (zname, _, fmt, up_bytes) in enumerate(chunk[1:], start=2):
            stk_input = InputSticker(
                sticker=BufferedInputFile(up_bytes, filename=ext_map.get(fmt, zname)),
                format=fmt,
                emoji_list=emoji_list,
            )
            await safe_tg_call(
                lambda: bot.add_sticker_to_set(
                    user_id=uid,
                    name=pack_name,
                    sticker=stk_input,
                )
            )
            if idx % 15 == 0 or idx == len(chunk):
                try:
                    await status_msg.edit_text(
                        f"📥 Создаю набор <b>{part_idx}/{len(chunks)}</b>: добавлено <b>{idx}</b> из {len(chunk)}...",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.22)

        url_prefix = "https://t.me/addemoji/" if sticker_type == "custom_emoji" else "https://t.me/addstickers/"
        created.append((pack_title, f"{url_prefix}{pack_name}", len(chunk)))

    return created


router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message):
    uid = message.from_user.id if message.from_user else 0
    if uid not in ALLOWED_USERS:
        return
    state = get_user_state(uid)
    await message.answer(
        format_welcome_text(state),
        parse_mode=ParseMode.HTML,
        reply_markup=build_main_keyboard(state),
    )


@router.callback_query(F.data.startswith("cfg:"))
async def cb_config(callback: CallbackQuery):
    uid = callback.from_user.id if callback.from_user else 0
    if uid not in ALLOWED_USERS:
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    _, param, val = callback.data.split(":", 2)
    state = get_user_state(uid)
    pal_order = ["orig", "retro_red", "sepia", "newsprint", "gb", "pico8", "nes", "1bit"]
    bg_order = ["auto", "strong", "off"]

    if param == "mode":
        state["mode"] = val
        try:
            await callback.message.edit_text(
                format_welcome_text(state),
                parse_mode=ParseMode.HTML,
                reply_markup=build_main_keyboard(state),
            )
        except Exception:
            pass
        await callback.answer("Режим переключён")
        return

    if param == "grid":
        state["grid"] = int(val)
    elif param == "pal":
        cur_idx = pal_order.index(state["palette"]) if state["palette"] in pal_order else 0
        state["palette"] = pal_order[(cur_idx + 1) % len(pal_order)]
    elif param == "dither":
        state["dither"] = val == "1"
    elif param == "outline":
        state["outline"] = val == "1"
    elif param == "bg":
        cur_idx = bg_order.index(state["bg"]) if state["bg"] in bg_order else 0
        state["bg"] = bg_order[(cur_idx + 1) % len(bg_order)]
    elif param == "speed":
        state["speed"] = float(val)

    try:
        await callback.message.edit_reply_markup(reply_markup=build_main_keyboard(state))
    except Exception:
        pass
    await callback.answer("✅ Сохранено")


@router.callback_query(F.data.startswith("batch:"))
async def cb_batch_action(callback: CallbackQuery, bot: Bot):
    uid = callback.from_user.id if callback.from_user else 0
    if uid not in ALLOWED_USERS:
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    batch = PENDING_BATCHES.get(uid)
    if not batch or not batch.get("items"):
        await callback.answer("⚠️ Данные пакета устарели. Отправьте архив или ссылку заново.", show_alert=True)
        return

    action = callback.data
    await callback.answer("⏳ Запускаю...")

    async with PROCESS_SEMAPHORE:
        items: List[Tuple[str, bytes, str, bytes]] = batch["items"]
        base_title: str = batch["title"]

        if action == "batch:zip":
            status_msg = await callback.message.answer("📦 Упаковываю файлы 512×512 в ZIP...")
            zip_pairs = [(zname, zbytes) for zname, zbytes, _, _ in items]
            safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", base_title).strip("_") or "cropped_512"
            volumes = await asyncio.to_thread(_build_zip_volumes, zip_pairs, f"{safe_stem}_512x512")

            for idx, (vname, vbytes) in enumerate(volumes, start=1):
                cap = f"✂️ <b>{base_title}</b> — 512×512 (кроп по амплитуде движения)\n📁 Файлов: <b>{len(items)}</b>"
                if len(volumes) > 1:
                    cap += f" | Том {idx}/{len(volumes)}"
                await callback.message.answer_document(
                    BufferedInputFile(vbytes, filename=vname),
                    caption=cap,
                    parse_mode=ParseMode.HTML,
                )
            try:
                await status_msg.delete()
            except Exception:
                pass
            return

        if action.startswith("batch:make:"):
            sticker_type = action.split(":", 2)[2]
            label = "эмодзи-пак(и)" if sticker_type == "custom_emoji" else "стикерпак(и)"
            status_msg = await callback.message.answer(
                f"🚀 Создаю {label} 512×512 из <b>{len(items)}</b> файлов...",
                parse_mode=ParseMode.HTML,
            )
            try:
                created = await create_telegram_packs_from_batch(
                    bot=bot,
                    uid=uid,
                    batch_items=items,
                    base_title=base_title,
                    sticker_type=sticker_type,
                    status_msg=status_msg,
                )
                lines = [
                    f"✅ <b>Готово!</b> Создано наборов: <b>{len(created)}</b> (всего элементов: <b>{len(items)}</b>)\n"
                ]
                for ptitle, plink, cnt in created:
                    lines.append(f'• <a href="{plink}">{ptitle}</a> — {cnt} шт.')

                await callback.message.answer(
                    "\n".join(lines),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            except Exception as e:
                logger.exception("Failed to create pack")
                await status_msg.edit_text(f"❌ Ошибка при создании набора: {e}")


@router.message(F.text)
async def handle_text_message(message: Message, bot: Bot):
    uid = message.from_user.id if message.from_user else 0
    if uid not in ALLOWED_USERS:
        return

    text = (message.text or "").strip()
    match = PACK_URL_RE.search(text)
    if not match:
        return

    pack_name = match.group(1)
    async with PROCESS_SEMAPHORE:
        status_msg = await message.answer(
            f"🔍 Загружаю набор <b>{pack_name}</b>...",
            parse_mode=ParseMode.HTML,
        )
        try:
            sticker_set = await bot.get_sticker_set(pack_name)
            stickers = sticker_set.stickers
            title = sticker_set.title or pack_name
            if not stickers:
                await status_msg.edit_text("⚠️ В этом наборе нет стикеров.")
                return

            total = len(stickers)
            processed: List[Tuple[str, bytes, str, bytes]] = []
            errors = 0

            for idx, stk in enumerate(stickers, start=1):
                if stk.is_animated:
                    ext = ".tgs"
                elif stk.is_video:
                    ext = ".webm"
                else:
                    ext = ".webp"
                src_name = f"{idx:03d}_{pack_name}{ext}"

                try:
                    raw = await download_file_bytes(bot, stk.file_id)
                    zname, zbytes, fmt, up_bytes = await asyncio.to_thread(_crop_one_for_batch, raw, src_name)
                    processed.append((zname, zbytes, fmt, up_bytes))
                except Exception as e:
                    errors += 1
                    logger.warning(f"Pack item error ({src_name}): {e}")

                if idx % 10 == 0 or idx == total:
                    try:
                        await status_msg.edit_text(
                            f"✂️ Обрезаю до краёв 512×512 с учётом амплитуды движения:\n"
                            f"<b>{title}</b> — {idx} из {total}...",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass

            if not processed:
                await status_msg.edit_text("❌ Не удалось обработать ни один элемент из набора.")
                return

            PENDING_BATCHES[uid] = {
                "title": title,
                "items": processed,
            }

            summary = (
                f"✅ <b>{title}</b> — обработано <b>{len(processed)}</b> из {total} (512×512).\n"
                + (f"⚠️ Ошибок: {errors}\n" if errors else "")
                + "\nВыберите действие:"
            )
            await status_msg.edit_text(
                summary,
                parse_mode=ParseMode.HTML,
                reply_markup=build_batch_action_keyboard(len(processed)),
            )
        except Exception as e:
            logger.exception("Sticker set link processing failed")
            await status_msg.edit_text(f"❌ Ошибка при загрузке набора <b>{pack_name}</b>: {e}", parse_mode=ParseMode.HTML)


def _extract_incoming_file(message: Message) -> Tuple[Optional[str], str, int, bool]:
    if message.animation:
        a = message.animation
        return a.file_id, a.file_name or "anim.mp4", a.file_size or 0, False
    if message.document:
        d = message.document
        fname = d.file_name or "file"
        mime = (d.mime_type or "").lower()
        is_zip = fname.lower().endswith(".zip") or "zip" in mime
        return d.file_id, fname, d.file_size or 0, is_zip
    if message.video:
        v = message.video
        return v.file_id, v.file_name or "video.mp4", v.file_size or 0, False
    if message.video_note:
        vn = message.video_note
        return vn.file_id, "videonote.mp4", vn.file_size or 0, False
    if message.photo:
        p = message.photo[-1]
        return p.file_id, "photo.png", p.file_size or 0, False
    if message.sticker:
        s = message.sticker
        if s.is_animated:
            ext = ".tgs"
        elif s.is_video:
            ext = ".webm"
        else:
            ext = ".webp"
        return s.file_id, f"sticker{ext}", s.file_size or 0, False
    return None, "", 0, False


@router.message(F.document | F.sticker | F.animation | F.photo | F.video | F.video_note)
async def handle_media_message(message: Message, bot: Bot):
    uid = message.from_user.id if message.from_user else 0
    if uid not in ALLOWED_USERS:
        return

    file_id, file_name, file_size, is_zip = _extract_incoming_file(message)
    if not file_id:
        return

    if file_size and file_size > 20 * 1024 * 1024:
        await message.answer("⚠️ Файл больше 20 МБ — Telegram Bot API не позволяет скачивать такие файлы.")
        return

    state = get_user_state(uid)
    mode = state.get("mode", "crop")

    async with PROCESS_SEMAPHORE:
        raw_bytes = await download_file_bytes(bot, file_id)

        if mode == "pixel":
            if is_zip:
                status_msg = await message.answer("📦 Конвертирую архив в пиксель-арт .TGS и собираю эмодзи-пак...")
                supported = (".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm", ".mov", ".svg", ".json", ".tgs")
                items: List[Tuple[str, bytes, str, bytes]] = []
                with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin:
                    entries = [
                        i for i in zin.infolist()
                        if not i.is_dir()
                        and not os.path.basename(i.filename).startswith(".")
                        and "__MACOSX" not in i.filename
                        and i.filename.lower().endswith(supported)
                    ]
                    entries.sort(key=lambda x: x.filename)
                    for idx, info in enumerate(entries, start=1):
                        stem = os.path.splitext(os.path.basename(info.filename))[0]
                        tgs_b, _ = await asyncio.to_thread(
                            convert_any_to_pixel_tgs,
                            zin.read(info.filename),
                            grid_size=state["grid"],
                            palette_id=state["palette"],
                            dither=state["dither"],
                            outline=state["outline"],
                            speed=state["speed"],
                            bg_mode=state["bg"],
                            orig_name=info.filename,
                        )
                        items.append((f"{idx:03d}_{stem}.tgs", tgs_b, "animated", tgs_b))

                if not items:
                    await status_msg.edit_text("⚠️ В архиве не найдено подходящих файлов.")
                    return

                title = (message.caption or "").strip() or os.path.splitext(file_name)[0] or "Pixel Emoji"
                created = await create_telegram_packs_from_batch(
                    bot=bot,
                    uid=uid,
                    batch_items=items,
                    base_title=title,
                    sticker_type="custom_emoji",
                    status_msg=status_msg,
                )
                lines = [f"✅ Создано пиксельных эмодзи-паков: <b>{len(created)}</b>\n"]
                for ptitle, plink, cnt in created:
                    lines.append(f'• <a href="{plink}">{ptitle}</a> — {cnt} шт.')
                await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                return

            tgs_bytes, meta = await asyncio.to_thread(
                convert_any_to_pixel_tgs,
                file_bytes=raw_bytes,
                grid_size=state["grid"],
                palette_id=state["palette"],
                dither=state["dither"],
                outline=state["outline"],
                speed=state["speed"],
                bg_mode=state["bg"],
                orig_name=file_name,
            )
            await message.answer_sticker(BufferedInputFile(tgs_bytes, filename="sticker.tgs"))
            await message.answer(
                f"👾 Сетка: <b>{meta['grid']}</b> | Цветов: <b>{meta['colors']}</b> | {meta['kb']} КБ",
                parse_mode=ParseMode.HTML,
                reply_markup=build_main_keyboard(state),
            )
            return

        # CROP 512x512 MODE
        if is_zip:
            status_msg = await message.answer("📦 Распаковываю ZIP-архив и обрезаю файлы до краёв 512×512 с учётом амплитуды...")
            supported_ext = (".tgs", ".json", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".webm")
            processed: List[Tuple[str, bytes, str, bytes]] = []
            errors = 0

            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin:
                entries = [
                    info for info in zin.infolist()
                    if not info.is_dir()
                    and not os.path.basename(info.filename).startswith(".")
                    and "__MACOSX" not in info.filename
                    and info.filename.lower().endswith(supported_ext)
                ]
                entries.sort(key=lambda x: x.filename)

                if not entries:
                    await status_msg.edit_text(
                        "⚠️ В архиве не найдено поддерживаемых файлов (.tgs, .json, .png, .jpg, .jpeg, .gif, .webp, .webm)."
                    )
                    return

                total = len(entries)
                for idx, info in enumerate(entries, start=1):
                    orig_base = os.path.basename(info.filename)
                    numbered = f"{idx:03d}_{orig_base}"
                    try:
                        zname, zbytes, fmt, up_bytes = await asyncio.to_thread(
                            _crop_one_for_batch, zin.read(info.filename), numbered
                        )
                        processed.append((zname, zbytes, fmt, up_bytes))
                    except Exception as e:
                        errors += 1
                        logger.warning(f"ZIP item crop error ({orig_base}): {e}")

                    if idx % 10 == 0 or idx == total:
                        try:
                            await status_msg.edit_text(
                                f"✂️ Обрезаю до краёв 512×512 по амплитуде движения: <b>{idx}</b> из {total}...",
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass

            if not processed:
                await status_msg.edit_text("❌ Не удалось обрезать ни один файл из архива.")
                return

            title = (message.caption or "").strip() or os.path.splitext(file_name)[0] or "Cropped 512"
            PENDING_BATCHES[uid] = {
                "title": title,
                "items": processed,
            }

            summary = (
                f"✅ Архив <b>{title}</b> — обрезано <b>{len(processed)}</b> из {len(entries)} файлов (512×512).\n"
                + (f"⚠️ Пропущено с ошибкой: {errors}\n" if errors else "")
                + "\nВыберите, что сделать дальше:"
            )
            await status_msg.edit_text(
                summary,
                parse_mode=ParseMode.HTML,
                reply_markup=build_batch_action_keyboard(len(processed)),
            )
            return

        # SINGLE FILE / STICKER CROP
        status_msg = await message.answer("✂️ Обрезаю до краёв 512×512 с учётом амплитуды движения...")
        try:
            zname, zbytes, fmt, up_bytes = await asyncio.to_thread(_crop_one_for_batch, raw_bytes, file_name)
            if fmt == "video":
                await message.answer_sticker(BufferedInputFile(up_bytes, filename="sticker.webm"))
                await message.answer_document(
                    BufferedInputFile(zbytes, filename=zname),
                    caption=f"✂️ <b>{zname}</b> — 512×512 (кроп по амплитуде движения)",
                    parse_mode=ParseMode.HTML,
                )
            elif fmt == "animated":
                await message.answer_sticker(BufferedInputFile(up_bytes, filename="sticker.tgs"))
                await message.answer_document(
                    BufferedInputFile(zbytes, filename=zname),
                    caption=f"✂️ <b>{zname}</b> — 512×512 (кроп по амплитуде движения)",
                    parse_mode=ParseMode.HTML,
                )
            else:
                await message.answer_document(
                    BufferedInputFile(zbytes, filename=zname),
                    caption=f"✂️ <b>{zname}</b> — 512×512 (кроп до краёв)",
                    parse_mode=ParseMode.HTML,
                )
            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            logger.exception("Single file crop error")
            await status_msg.edit_text(f"❌ Ошибка при обрезке ({file_name}): {e}")


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


async def self_ping_loop():
    await asyncio.sleep(30)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                req = urllib.request.Request(
                    f"{RENDER_EXTERNAL_URL}/health",
                    headers={"User-Agent": "RenderKeepAlive/1.0"},
                )
                await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=15).read())
            except Exception as e:
                logger.warning(f"KeepAlive ping warning: {e}")
        await asyncio.sleep(480)


async def main():
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    if RENDER_EXTERNAL_URL:
        webhook_url = f"{RENDER_EXTERNAL_URL}{WEBHOOK_PATH}"
        await bot.set_webhook(webhook_url, drop_pending_updates=False)
        logger.info(f"Running in WEBHOOK mode: {webhook_url}")

        webhook_requests_handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
        webhook_requests_handler.register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
        await site.start()

        asyncio.create_task(self_ping_loop())
        await asyncio.Event().wait()
    else:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
        await site.start()

        logger.info("Running in POLLING mode (no RENDER_EXTERNAL_URL set)")
        await asyncio.sleep(4)
        await bot.delete_webhook(drop_pending_updates=False)

        backoff = 3
        while True:
            try:
                await dp.start_polling(bot, handle_signals=False)
                break
            except TelegramConflictError:
                logger.warning(f"Conflict detected (another instance running). Retrying in {backoff}s...")
                await asyncio.sleep(backoff)
                backoff = min(25, backoff + 4)


if __name__ == "__main__":
    asyncio.run(main())
