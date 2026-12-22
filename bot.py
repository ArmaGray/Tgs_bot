import asyncio
import logging
import os
import re
from typing import List, Tuple, Optional

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)

from crop_engine import (
    crop_static_png_to_512,
    crop_animated_to_512_gif,
    build_zip_chunks,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBHOOK_HOST = os.getenv("RENDER_EXTERNAL_URL", os.getenv("WEBHOOK_HOST", ""))
WEBHOOK_PATH = "/webhook"
PORT = int(os.getenv("PORT", "8000"))

ALLOWED_IDS = {473133388, 6829293240}

PACK_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

USER_PIXEL_MODE: dict[int, bool] = {}

router = Router()


def is_allowed(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in ALLOWED_IDS


def main_keyboard(user_id: int) -> InlineKeyboardMarkup:
    px = USER_PIXEL_MODE.get(user_id, False)
    mode_text = "Режим: Пиксель-арт (NEAREST)" if px else "Режим: Сглаживание (LANCZOS)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=mode_text, callback_data="toggle_resample")],
            [InlineKeyboardButton(text="ℹ️ Как пользоваться", callback_data="help_crop")],
        ]
    )


@router.message(CommandStart())
async def cmd_start(message: Message):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    uid = message.from_user.id
    await message.answer(
        "✂️ **Обрезка стикеров до краёв 512×512 (PNG / GIF)**

"
        "• Отправьте ссылку на стикерпак (`https://t.me/addstickers/...` или `addemoji/...`) — верну ZIP-архив.
"
        "• Статичные стикеры сохраняются в **PNG 512×512**.
"
        "• Видео/анимированные стикеры (WEBM/GIF/WEBP) обрезаются по общей амплитуде движения всех кадров и сохраняются в **GIF 512×512**.
"
        "• Также можно отправить одиночный стикер, PNG или GIF.",
        parse_mode="Markdown",
        reply_markup=main_keyboard(uid),
    )


@router.callback_query(F.data == "toggle_resample")
async def cb_toggle_resample(callback: CallbackQuery):
    if not is_allowed(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    uid = callback.from_user.id
    USER_PIXEL_MODE[uid] = not USER_PIXEL_MODE.get(uid, False)
    await callback.message.edit_reply_markup(reply_markup=main_keyboard(uid))
    await callback.answer("Режим масштабирования обновлён")


@router.callback_query(F.data == "help_crop")
async def cb_help_crop(callback: CallbackQuery):
    if not is_allowed(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer(
        "Пришлите ссылку на набор стикеров или сам стикер/файл. "
        "TGS (векторные) в наборе пропускаются с пометкой, PNG и WEBM/GIF обрезаются в 512x512.",
        show_alert=True,
    )


async def download_tg_file(bot: Bot, file_id: str) -> bytes:
    tg_file = await bot.get_file(file_id)
    buf = await bot.download_file(tg_file.file_path)
    return buf.read()


@router.message(F.text.regexp(PACK_LINK_RE))
async def handle_sticker_pack_link(message: Message, bot: Bot):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    uid = message.from_user.id
    pixel_mode = USER_PIXEL_MODE.get(uid, False)

    match = PACK_LINK_RE.search(message.text or "")
    if not match:
        return

    pack_name = match.group(1)
    status_msg = await message.answer(f"⏳ Загружаю набор `{pack_name}`...", parse_mode="Markdown")

    try:
        sticker_set = await bot.get_sticker_set(pack_name)
    except Exception as e:
        await status_msg.edit_text(f"❌ Не удалось получить стикерпак `{pack_name}`: {e}", parse_mode="Markdown")
        return

    stickers = sticker_set.stickers
    total = len(stickers)
    if total == 0:
        await status_msg.edit_text("⚠️ Стикерпак пуст.")
        return

    await status_msg.edit_text(
        f"⚙️ Обрабатываю **{total}** стикеров из `{pack_name}` (обрезка до краёв 512×512 с учётом амплитуды)...",
        parse_mode="Markdown",
    )

    processed_files: List[Tuple[str, bytes]] = []
    skipped_tgs = 0
    failed = 0

    for idx, st in enumerate(stickers, start=1):
        if st.is_animated:
            skipped_tgs += 1
            continue

        try:
            raw_bytes = await download_tg_file(bot, st.file_id)
            if st.is_video:
                gif_bytes = await asyncio.to_thread(
                    crop_animated_to_512_gif, raw_bytes, "webm", pixel_mode
                )
                processed_files.append((f"{idx:03d}_{pack_name}.gif", gif_bytes))
            else:
                png_bytes = await asyncio.to_thread(
                    crop_static_png_to_512, raw_bytes, pixel_mode
                )
                processed_files.append((f"{idx:03d}_{pack_name}.png", png_bytes))
        except Exception as err:
            logger.exception("Error processing sticker %s: %s", idx, err)
            failed += 1

        if idx % 15 == 0 or idx == total:
            try:
                await status_msg.edit_text(
                    f"⚙️ Прогресс `{pack_name}`: **{idx}/{total}**...",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

    if not processed_files:
        await status_msg.edit_text(
            f"⚠️ Нет подходящих PNG/GIF/WEBM стикеров для экспорта.
"
            f"Пропущено векторных TGS: {skipped_tgs}, ошибок: {failed}."
        )
        return

    zip_chunks = await asyncio.to_thread(build_zip_chunks, processed_files, f"{pack_name}_512")

    summary = (
        f"✅ Готово: **{len(processed_files)}** файлов (512×512).
"
        f"• Пропущено TGS: {skipped_tgs}
"
        f"• Ошибок: {failed}"
    )
    await status_msg.edit_text(summary, parse_mode="Markdown")

    for zip_name, zip_bytes in zip_chunks:
        doc = BufferedInputFile(zip_bytes, filename=zip_name)
        await message.answer_document(doc, caption=f"📦 {zip_name}")


@router.message(F.sticker)
async def handle_single_sticker(message: Message, bot: Bot):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    uid = message.from_user.id
    pixel_mode = USER_PIXEL_MODE.get(uid, False)
    st = message.sticker

    if st.is_animated:
        await message.answer("⚠️ Это векторный TGS-стикер. Пришлите PNG/WEBP/WEBM стикер, GIF или ссылку на пак.")
        return

    raw_bytes = await download_tg_file(bot, st.file_id)
    if st.is_video:
        out_bytes = await asyncio.to_thread(crop_animated_to_512_gif, raw_bytes, "webm", pixel_mode)
        await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.gif"))
    else:
        out_bytes = await asyncio.to_thread(crop_static_png_to_512, raw_bytes, pixel_mode)
        await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.png"))


@router.message(F.animation | F.document | F.photo)
async def handle_media_file(message: Message, bot: Bot):
    if not is_allowed(message.from_user.id if message.from_user else None):
        return
    uid = message.from_user.id
    pixel_mode = USER_PIXEL_MODE.get(uid, False)

    if message.animation:
        raw_bytes = await download_tg_file(bot, message.animation.file_id)
        ext = "webm" if (message.animation.mime_type or "").endswith("webm") else "gif"
        out_bytes = await asyncio.to_thread(crop_animated_to_512_gif, raw_bytes, ext, pixel_mode)
        await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.gif"))
        return

    if message.photo:
        raw_bytes = await download_tg_file(bot, message.photo[-1].file_id)
        out_bytes = await asyncio.to_thread(crop_static_png_to_512, raw_bytes, pixel_mode)
        await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.png"))
        return

    if message.document:
        fname = (message.document.file_name or "").lower()
        raw_bytes = await download_tg_file(bot, message.document.file_id)
        if fname.endswith((".gif", ".webp", ".webm")):
            ext = fname.rsplit(".", 1)[-1]
            out_bytes = await asyncio.to_thread(crop_animated_to_512_gif, raw_bytes, ext, pixel_mode)
            await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.gif"))
        elif fname.endswith(".png"):
            out_bytes = await asyncio.to_thread(crop_static_png_to_512, raw_bytes, pixel_mode)
            await message.answer_document(BufferedInputFile(out_bytes, filename="cropped_512.png"))


async def healthcheck(request: web.Request):
    return web.Response(text="OK")


async def on_startup(bot: Bot):
    if WEBHOOK_HOST:
        webhook_url = f"{WEBHOOK_HOST.rstrip('/')}{WEBHOOK_PATH}"
        await bot.set_webhook(webhook_url, drop_pending_updates=True)
        logger.info("Webhook set to %s", webhook_url)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    if WEBHOOK_HOST:
        from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

        dp.startup.register(on_startup)
        app = web.Application()
        app.router.add_get("/", healthcheck)
        app.router.add_get("/health", healthcheck)

        handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
        handler.register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)

        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
