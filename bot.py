import os
import re
import gc
import io
import time
import hmac
import hashlib
import shutil
import random
import string
import asyncio
import zipfile
import logging
import tempfile
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    FSInputFile,
    InputSticker,
)
from aiogram.exceptions import TelegramRetryAfter, TelegramConflictError, TelegramBadRequest

from crop_engine import crop_media_to_512

try:
    from pixel_engine import convert_any_to_pixel_tgs
except Exception:
    convert_any_to_pixel_tgs = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))

DEFAULT_ALLOWED = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "").strip()
if env_users:
    for uid in env_users.split(","):
        uid = uid.strip()
        if uid.isdigit():
            DEFAULT_ALLOWED.add(int(uid))
ALLOWED_USERS = DEFAULT_ALLOWED

SUPPORTED_EXTS = (".tgs", ".json", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".webm", ".mp4", ".mov")
PACK_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

PROCESS_SEMAPHORE = asyncio.Semaphore(1)
USER_STATE = {}
PENDING_JOBS = {}
BOT_USERNAME_CACHE = None

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)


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
        }
    return USER_STATE[uid]


def make_upload_token(uid: int) -> str:
    secret = (BOT_TOKEN or "fallback_secret").encode("utf-8")
    return hmac.new(secret, str(uid).encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def get_upload_url(uid: int) -> str:
    base = RENDER_EXTERNAL_URL or f"http://localhost:{PORT}"
    token = make_upload_token(uid)
    return f"{base}/upload?uid={uid}&token={token}"


async def get_bot_username() -> str:
    global BOT_USERNAME_CACHE
    if BOT_USERNAME_CACHE:
        return BOT_USERNAME_CACHE
    me = await bot.get_me()
    BOT_USERNAME_CACHE = me.username
    return BOT_USERNAME_CACHE


async def safe_call(coro_factory, max_retries=5):
    for attempt in range(max_retries):
        try:
            return await coro_factory()
        except TelegramRetryAfter as e:
            wait_sec = float(e.retry_after) + 1.5
            logging.warning(f"FloodWait: sleeping {wait_sec}s")
            await asyncio.sleep(wait_sec)
        except Exception:
            if attempt == max_retries - 1:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


def build_main_keyboard(state: dict, uid: int) -> InlineKeyboardMarkup:
    mode = state.get("mode", "crop")
    rows = [
        [
            InlineKeyboardButton(
                text=f"{'✅ ' if mode == 'crop' else ''}✂️ Кроп 512×512 (Наборы / ZIP)",
                callback_data="mode:crop",
            ),
            InlineKeyboardButton(
                text=f"{'✅ ' if mode == 'pixel' else ''}👾 Пиксель (.TGS)",
                callback_data="mode:pixel",
            ),
        ]
    ]
    if RENDER_EXTERNAL_URL:
        rows.append([
            InlineKeyboardButton(
                text="📤 Загрузить большой ZIP (>20 МБ)",
                url=get_upload_url(uid),
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_job_choice_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="😀 Создать эмодзи-пак(и) 512×512",
                    callback_data=f"job:{job_id}:emoji",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Создать стикерпак(и) 512×512",
                    callback_data=f"job:{job_id}:sticker",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📦 Скачать ZIP 512×512",
                    callback_data=f"job:{job_id}:zip",
                )
            ],
        ]
    )


def cleanup_old_jobs(max_age_sec: int = 3600):
    now = time.time()
    expired = [jid for jid, job in PENDING_JOBS.items() if now - job.get("created_at", 0) > max_age_sec]
    for jid in expired:
        job = PENDING_JOBS.pop(jid, None)
        if job and job.get("work_dir"):
            shutil.rmtree(job["work_dir"], ignore_errors=True)


@router.message(Command("start", "help"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    if uid not in ALLOWED_USERS:
        return
    state = get_user_state(uid)
    text = (
        "✂️ <b>Бот обрезки 512×512 (TGS, JSON, PNG, JPEG, GIF, WEBM)</b>\n\n"
        "• Отправьте <b>.ZIP-архив</b> (до 20 МБ) или <b>ссылку на стикерпак/эмодзи-пак</b> "
        "(<code>t.me/addstickers/...</code> или <code>t.me/addemoji/...</code>) — обрежу все файлы до краёв "
        "<b>512×512</b> с учётом полной амплитуды движения, скоростью <b>≤ 3 сек (30/60 FPS)</b> и весом <b>≤ 64 КБ</b>, "
        "после чего предложу создать <b>эмодзи-пак</b>, <b>стикерпак</b> или скачать <b>ZIP</b>.\n"
        "• Для архивов <b>больше 20 МБ</b> используйте команду /upload или кнопку ниже."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=build_main_keyboard(state, uid))


@router.message(Command("upload"))
async def cmd_upload(message: Message):
    uid = message.from_user.id
    if uid not in ALLOWED_USERS:
        return
    url = get_upload_url(uid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📤 Открыть загрузчик ZIP (>20 МБ)", url=url)]]
    )
    await message.answer(
        "📤 <b>Загрузка больших ZIP-архивов (без лимита 20 МБ):</b>\n\n"
        "Откройте страницу по кнопке ниже в Safari/браузере, выберите большой <code>.zip</code> из «Файлов» "
        "и нажмите «Отправить». После загрузки бот сразу пришлёт меню создания паков сюда в чат.",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("mode:"))
async def cb_switch_mode(cq: CallbackQuery):
    uid = cq.from_user.id
    if uid not in ALLOWED_USERS:
        await cq.answer("Нет доступа", show_alert=True)
        return
    mode = cq.data.split(":", 1)[1]
    state = get_user_state(uid)
    state["mode"] = mode
    try:
        await cq.message.edit_reply_markup(reply_markup=build_main_keyboard(state, uid))
    except Exception:
        pass
    await cq.answer("Режим переключён")


async def _run_crop_in_thread(raw_bytes: bytes, orig_name: str):
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(
        loop.run_in_executor(None, crop_media_to_512, raw_bytes, orig_name),
        timeout=55.0,
    )


def register_zip_job(uid: int, chat_id: int, zip_path: str, work_dir: str, title: str):
    cleanup_old_jobs()
    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = [
            info.filename
            for info in zf.infolist()
            if not info.is_dir()
            and not os.path.basename(info.filename).startswith(".")
            and "__MACOSX" not in info.filename
            and info.filename.lower().endswith(SUPPORTED_EXTS)
        ]
    entries.sort()
    if not entries:
        shutil.rmtree(work_dir, ignore_errors=True)
        return None, 0

    job_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    PENDING_JOBS[job_id] = {
        "uid": uid,
        "chat_id": chat_id,
        "kind": "zip",
        "zip_path": zip_path,
        "work_dir": work_dir,
        "entries": entries,
        "title": title,
        "created_at": time.time(),
    }
    return job_id, len(entries)


@router.message(F.text)
async def handle_text(message: Message):
    uid = message.from_user.id
    if uid not in ALLOWED_USERS:
        return
    text = message.text or ""
    match = PACK_URL_RE.search(text)
    if not match:
        return

    pack_name = match.group(1)
    try:
        sticker_set = await safe_call(lambda: bot.get_sticker_set(name=pack_name))
    except Exception as e:
        await message.answer(f"❌ Не удалось загрузить набор <b>{pack_name}</b>: {e}", parse_mode="HTML")
        return

    stickers = sticker_set.stickers or []
    if not stickers:
        await message.answer("⚠️ В этом наборе нет стикеров.")
        return

    cleanup_old_jobs()
    job_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    PENDING_JOBS[job_id] = {
        "uid": uid,
        "chat_id": message.chat.id,
        "kind": "pack",
        "pack_name": pack_name,
        "title": sticker_set.title or pack_name,
        "stickers": stickers,
        "created_at": time.time(),
    }

    await message.answer(
        f"📦 Набор <b>{sticker_set.title or pack_name}</b> ({len(stickers)} шт.) готов к обработке 512×512.\n"
        f"Выберите действие:",
        parse_mode="HTML",
        reply_markup=build_job_choice_keyboard(job_id),
    )


async def _iter_job_cropped_items(job: dict, status_msg: Message):
    """
    Потоковый генератор: читает и обрезает строго по 1 файлу за раз,
    не накапливая все файлы в оперативной памяти.
    """
    if job["kind"] == "zip":
        zip_path = job["zip_path"]
        entries = job["entries"]
        total = len(entries)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for idx, entry_name in enumerate(entries, 1):
                orig_base = os.path.basename(entry_name)
                numbered_name = f"{idx:03d}_{orig_base}"
                try:
                    raw_bytes = zf.read(entry_name)
                    out_name, out_bytes, fmt = await _run_crop_in_thread(raw_bytes, numbered_name)
                    del raw_bytes
                    gc.collect()
                    yield idx, total, out_name, out_bytes, fmt, None
                except Exception as e:
                    gc.collect()
                    yield idx, total, orig_base, None, None, str(e)

                if idx % 8 == 0 or idx == total:
                    try:
                        await status_msg.edit_text(
                            f"✂️ Обработка 512×512 (≤3с, ≤64КБ): <b>{idx} из {total}</b>...",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
    else:
        stickers = job["stickers"]
        pack_name = job["pack_name"]
        total = len(stickers)
        for idx, stk in enumerate(stickers, 1):
            if stk.is_animated:
                ext = ".tgs"
            elif stk.is_video:
                ext = ".webm"
            else:
                ext = ".webp"
            src_name = f"{idx:03d}_{pack_name}{ext}"
            try:
                tg_file = await safe_call(lambda: bot.get_file(stk.file_id))
                buf = io.BytesIO()
                await safe_call(lambda: bot.download_file(tg_file.file_path, destination=buf))
                raw_bytes = buf.getvalue()
                buf.close()
                out_name, out_bytes, fmt = await _run_crop_in_thread(raw_bytes, src_name)
                del raw_bytes
                gc.collect()
                yield idx, total, out_name, out_bytes, fmt, None
            except Exception as e:
                gc.collect()
                yield idx, total, src_name, None, None, str(e)

            if idx % 8 == 0 or idx == total:
                try:
                    await status_msg.edit_text(
                        f"✂️ Обработка набора 512×512: <b>{idx} из {total}</b>...",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass


async def execute_job(job: dict, action: str, status_msg: Message):
    uid = job["uid"]
    chat_id = job["chat_id"]
    base_title = job.get("title") or "Pack 512"

    async with PROCESS_SEMAPHORE:
        if action == "zip":
            work_dir = job.get("work_dir") or tempfile.mkdtemp(prefix="crop_out_")
            safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", base_title).strip("_") or "cropped_512"
            vol_idx = 1
            cur_zip_path = os.path.join(work_dir, f"{safe_stem}_512x512_p{vol_idx}.zip")
            cur_zf = zipfile.ZipFile(cur_zip_path, "w", compression=zipfile.ZIP_STORED)
            cur_size = 0
            ok_count = 0
            err_count = 0
            max_vol_bytes = 46 * 1024 * 1024

            try:
                async for idx, total, out_name, out_bytes, fmt, err in _iter_job_cropped_items(job, status_msg):
                    if err or not out_bytes:
                        err_count += 1
                        continue
                    if cur_size > 0 and (cur_size + len(out_bytes)) > max_vol_bytes:
                        cur_zf.close()
                        await safe_call(
                            lambda p=cur_zip_path, v=vol_idx: bot.send_document(
                                chat_id=chat_id,
                                document=FSInputFile(p),
                                caption=f"📦 <b>{base_title}</b> — 512×512 (Часть {v})",
                                parse_mode="HTML",
                            )
                        )
                        try:
                            os.remove(cur_zip_path)
                        except Exception:
                            pass
                        vol_idx += 1
                        cur_zip_path = os.path.join(work_dir, f"{safe_stem}_512x512_p{vol_idx}.zip")
                        cur_zf = zipfile.ZipFile(cur_zip_path, "w", compression=zipfile.ZIP_STORED)
                        cur_size = 0

                    cur_zf.writestr(out_name, out_bytes)
                    cur_size += len(out_bytes)
                    ok_count += 1
                    del out_bytes
                    gc.collect()

                cur_zf.close()
                if ok_count == 0:
                    await status_msg.edit_text("❌ Не удалось обработать ни один файл из источника.")
                    return

                await safe_call(
                    lambda p=cur_zip_path: bot.send_document(
                        chat_id=chat_id,
                        document=FSInputFile(p),
                        caption=(
                            f"📦 <b>{base_title}</b> — 512×512 (≤3с, ≤64КБ)\n"
                            f"✅ Готово файлов: <b>{ok_count}</b>"
                            + (f" | ⚠️ Ошибок: {err_count}" if err_count else "")
                        ),
                        parse_mode="HTML",
                    )
                )
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            finally:
                try:
                    cur_zf.close()
                except Exception:
                    pass
                shutil.rmtree(work_dir, ignore_errors=True)
                gc.collect()
            return

        # Создание наборов стикеров (до 120) или эмодзи (до 200) потоково по мере обрезки
        is_emoji = (action == "emoji")
        sticker_type = "custom_emoji" if is_emoji else "regular"
        pack_limit = 200 if is_emoji else 120
        bot_username = await get_bot_username()

        created_packs = []
        current_pack_name = None
        current_pack_title = None
        current_pack_count = 0
        part_num = 1
        ok_total = 0
        err_total = 0

        try:
            async for idx, total, out_name, out_bytes, fmt, err in _iter_job_cropped_items(job, status_msg):
                if err or not out_bytes:
                    err_total += 1
                    continue

                input_stk = InputSticker(
                    sticker=BufferedInputFile(out_bytes, filename=out_name),
                    emoji_list=["✨"],
                    format=fmt,
                )

                if current_pack_name is None or current_pack_count >= pack_limit:
                    if current_pack_name is not None:
                        link_prefix = "https://t.me/addemoji/" if is_emoji else "https://t.me/addstickers/"
                        created_packs.append((current_pack_title, f"{link_prefix}{current_pack_name}", current_pack_count))
                        part_num += 1

                    rand_suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
                    prefix = "em" if is_emoji else "st"
                    current_pack_name = f"{prefix}_{rand_suffix}_p{part_num}_by_{bot_username}"
                    raw_title = f"{base_title}" if part_num == 1 else f"{base_title} #{part_num}"
                    current_pack_title = f"{raw_title} (@{bot_username})"[:64]

                    await safe_call(
                        lambda s=input_stk, pn=current_pack_name, pt=current_pack_title: bot.create_new_sticker_set(
                            user_id=uid,
                            name=pn,
                            title=pt,
                            stickers=[s],
                            sticker_type=sticker_type,
                        )
                    )
                    current_pack_count = 1
                else:
                    await safe_call(
                        lambda s=input_stk, pn=current_pack_name: bot.add_sticker_to_set(
                            user_id=uid,
                            name=pn,
                            sticker=s,
                        )
                    )
                    current_pack_count += 1
                    await asyncio.sleep(0.15)

                ok_total += 1
                del out_bytes, input_stk
                gc.collect()

            if current_pack_name is not None and current_pack_count > 0:
                link_prefix = "https://t.me/addemoji/" if is_emoji else "https://t.me/addstickers/"
                created_packs.append((current_pack_title, f"{link_prefix}{current_pack_name}", current_pack_count))

            if not created_packs:
                await status_msg.edit_text("❌ Не удалось добавить ни один элемент в набор.")
                return

            kind_label = "эмодзи-паки" if is_emoji else "стикерпаки"
            lines = [
                f"✅ <b>Готово! Созданы {kind_label} 512×512:</b>",
                f"📊 Обработано: <b>{ok_total}</b> шт." + (f" (ошибок: {err_total})" if err_total else "") + "\n",
            ]
            for pt, link, cnt in created_packs:
                lines.append(f'• <a href="{link}">{pt}</a> — <b>{cnt} шт.</b>')

            await bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            logging.exception("Pack creation error")
            partial_info = ""
            if created_packs:
                partial_info = "\nУже созданные части:\n" + "\n".join(f"• {link}" for _, link, _ in created_packs)
            await status_msg.edit_text(f"❌ Ошибка при создании набора: {e}{partial_info}", disable_web_page_preview=True)
        finally:
            if job.get("work_dir"):
                shutil.rmtree(job["work_dir"], ignore_errors=True)
            gc.collect()


@router.callback_query(F.data.startswith("job:"))
async def cb_run_job(cq: CallbackQuery):
    uid = cq.from_user.id
    if uid not in ALLOWED_USERS:
        await cq.answer("Нет доступа", show_alert=True)
        return
    parts = cq.data.split(":")
    if len(parts) != 3:
        return
    _, job_id, action = parts
    job = PENDING_JOBS.pop(job_id, None)
    if not job:
        await cq.answer("Задача устарела или уже запущена", show_alert=True)
        return

    await cq.answer("Запускаю обработку...")
    try:
        await cq.message.edit_text("⏳ Запускаю потоковую обработку 512×512...")
    except Exception:
        pass
    asyncio.create_task(execute_job(job, action, cq.message))


@router.message(F.document | F.sticker | F.animation | F.photo | F.video)
async def handle_media(message: Message):
    uid = message.from_user.id
    if uid not in ALLOWED_USERS:
        return

    file_id = None
    file_name = "item.png"
    file_size = 0
    is_zip = False

    if message.document:
        doc = message.document
        file_id = doc.file_id
        file_name = doc.file_name or "file"
        file_size = doc.file_size or 0
        mime = (doc.mime_type or "").lower()
        if file_name.lower().endswith(".zip") or "zip" in mime:
            is_zip = True
        elif not file_name.lower().endswith(SUPPORTED_EXTS):
            await message.answer("⚠️ Поддерживаются форматы: TGS, JSON, PNG, JPG/JPEG, WEBP, GIF, WEBM и ZIP.")
            return
    elif message.sticker:
        stk = message.sticker
        file_id = stk.file_id
        file_size = stk.file_size or 0
        if stk.is_animated:
            file_name = "sticker.tgs"
        elif stk.is_video:
            file_name = "sticker.webm"
        else:
            file_name = "sticker.webp"
    elif message.animation:
        anim = message.animation
        file_id = anim.file_id
        file_name = anim.file_name or "anim.mp4"
        file_size = anim.file_size or 0
    elif message.video:
        vid = message.video
        file_id = vid.file_id
        file_name = vid.file_name or "video.mp4"
        file_size = vid.file_size or 0
    elif message.photo:
        ph = message.photo[-1]
        file_id = ph.file_id
        file_name = "photo.png"
        file_size = ph.file_size or 0

    if not file_id:
        return

    if file_size > 20 * 1024 * 1024:
        kb = None
        if RENDER_EXTERNAL_URL:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="📤 Загрузить через браузер (>20 МБ)", url=get_upload_url(uid))]]
            )
        await message.answer(
            "⚠️ Telegram не отдаёт боту файлы больше <b>20 МБ</b>.\n"
            "Загрузите этот архив через встроенный веб-загрузчик (/upload) — бот сразу примет его в работу:",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    if is_zip:
        st = await message.answer("📦 Скачиваю ZIP-архив...")
        work_dir = tempfile.mkdtemp(prefix="tg_zip_")
        zip_path = os.path.join(work_dir, "input.zip")
        try:
            tg_file = await safe_call(lambda: bot.get_file(file_id))
            await safe_call(lambda: bot.download_file(tg_file.file_path, destination=zip_path))
            title = (message.caption or "").strip() or os.path.splitext(file_name)[0] or "Archive 512"
            job_id, count = register_zip_job(uid, message.chat.id, zip_path, work_dir, title)
            if not job_id:
                await st.edit_text("⚠️ В архиве не найдено поддерживаемых файлов (TGS, JSON, PNG, JPG, WEBP, GIF, WEBM).")
                return
            await st.edit_text(
                f"📦 Архив <b>{title}</b> загружен ({count} файлов).\n"
                f"Выберите, что создать из обрезанных файлов 512×512:",
                parse_mode="HTML",
                reply_markup=build_job_choice_keyboard(job_id),
            )
        except Exception as e:
            shutil.rmtree(work_dir, ignore_errors=True)
            await st.edit_text(f"❌ Ошибка при загрузке архива: {e}")
        return

    # Одиночный файл
    async with PROCESS_SEMAPHORE:
        state = get_user_state(uid)
        try:
            tg_file = await safe_call(lambda: bot.get_file(file_id))
            buf = io.BytesIO()
            await safe_call(lambda: bot.download_file(tg_file.file_path, destination=buf))
            raw_bytes = buf.getvalue()
            buf.close()

            if state.get("mode") == "pixel" and convert_any_to_pixel_tgs is not None:
                loop = asyncio.get_running_loop()
                tgs_bytes, meta = await loop.run_in_executor(
                    None,
                    lambda: convert_any_to_pixel_tgs(
                        file_bytes=raw_bytes,
                        grid_size=state["grid"],
                        palette_id=state["palette"],
                        dither=state["dither"],
                        outline=state["outline"],
                        speed=state["speed"],
                        bg_mode=state["bg"],
                        orig_name=file_name,
                    ),
                )
                await message.answer_sticker(BufferedInputFile(tgs_bytes, filename="sticker.tgs"))
                del raw_bytes, tgs_bytes
                gc.collect()
                return

            out_name, out_bytes, fmt = await _run_crop_in_thread(raw_bytes, file_name)
            del raw_bytes
            kb_size = round(len(out_bytes) / 1024.0, 1)
            await message.answer_document(
                document=BufferedInputFile(out_bytes, filename=out_name),
                caption=f"✂️ <b>{out_name}</b> — 512×512 ({kb_size} КБ)",
                parse_mode="HTML",
            )
            del out_bytes
            gc.collect()
        except Exception as e:
            gc.collect()
            await message.answer(f"❌ Ошибка обработки ({file_name}): {e}")


# --- Встроенный веб-сервер (Healthcheck + Потоковая загрузка ZIP > 20 МБ + Webhook) ---

async def handle_health(request: web.Request):
    return web.Response(text="OK", status=200)


async def handle_upload_page(request: web.Request):
    uid_str = request.query.get("uid", "")
    token = request.query.get("token", "")
    if not uid_str.isdigit() or int(uid_str) not in ALLOWED_USERS or token != make_upload_token(int(uid_str)):
        return web.Response(text="403 Forbidden: откройте ссылку через команду /upload в боте.", status=403)

    html = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Загрузка большого ZIP для бота 512×512</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #111827; color: #f9fafb; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; padding: 16px; }}
    .card {{ background: #1f2937; border-radius: 16px; padding: 24px; max-width: 420px; width: 100%; box-shadow: 0 10px 25px rgba(0,0,0,0.4); }}
    h2 {{ margin-top: 0; font-size: 20px; }}
    p {{ color: #9ca3af; font-size: 14px; line-height: 1.4; }}
    input[type=file] {{ width: 100%; margin: 16px 0; padding: 12px; background: #374151; border-radius: 10px; color: #fff; box-sizing: border-box; }}
    button {{ width: 100%; padding: 14px; background: #2563eb; color: #fff; border: none; border-radius: 10px; font-size: 16px; font-weight: 600; cursor: pointer; }}
    button:disabled {{ background: #4b5563; }}
    #status {{ margin-top: 14px; font-size: 14px; color: #34d399; word-break: break-word; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>✂️ Загрузка ZIP-архива (>20 МБ)</h2>
    <p>Выберите большой <b>.zip</b> из «Файлов». Архив загрузится напрямую на сервер, а меню сборки паков появится в Telegram.</p>
    <input type="file" id="zipFile" accept=".zip,application/zip" />
    <button id="sendBtn" onclick="uploadZip()">Отправить в бота</button>
    <div id="status"></div>
  </div>
  <script>
    function uploadZip() {{
      const inp = document.getElementById('zipFile');
      const status = document.getElementById('status');
      const btn = document.getElementById('sendBtn');
      if (!inp.files.length) {{ status.style.color = '#fbbf24'; status.innerText = 'Выберите .zip файл'; return; }}
      const file = inp.files[0];
      btn.disabled = true;
      status.style.color = '#60a5fa';
      status.innerText = 'Загрузка... 0%';

      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/upload_stream?uid={uid_str}&token={token}&name=' + encodeURIComponent(file.name), true);
      xhr.upload.onprogress = function(e) {{
        if (e.lengthComputable) {{
          const pct = Math.round((e.loaded / e.total) * 100);
          status.innerText = 'Загрузка: ' + pct + '% (' + (e.loaded / 1048576).toFixed(1) + ' МБ)';
        }}
      }};
      xhr.onload = function() {{
        btn.disabled = false;
        if (xhr.status === 200) {{
          status.style.color = '#34d399';
          status.innerText = '✅ Готово! Возвращайтесь в Telegram — бот уже прислал кнопки выбора.';
        }} else {{
          status.style.color = '#f87171';
          status.innerText = '❌ Ошибка: ' + xhr.responseText;
        }}
      }};
      xhr.onerror = function() {{
        btn.disabled = false;
        status.style.color = '#f87171';
        status.innerText = '❌ Сбой сети при загрузке.';
      }};
      xhr.send(file);
    }}
  </script>
</body>
</html>"""
    return web.Response(text=html, content_type="text/html")


async def handle_upload_stream(request: web.Request):
    uid_str = request.query.get("uid", "")
    token = request.query.get("token", "")
    orig_name = request.query.get("name", "archive.zip")
    if not uid_str.isdigit() or int(uid_str) not in ALLOWED_USERS or token != make_upload_token(int(uid_str)):
        return web.Response(text="Forbidden", status=403)

    uid = int(uid_str)
    work_dir = tempfile.mkdtemp(prefix="web_zip_")
    zip_path = os.path.join(work_dir, "upload.zip")

    try:
        total_written = 0
        with open(zip_path, "wb") as f:
            async for chunk in request.content.iter_chunked(65536):
                f.write(chunk)
                total_written += len(chunk)

        if total_written == 0:
            shutil.rmtree(work_dir, ignore_errors=True)
            return web.Response(text="Пустой файл", status=400)

        title = os.path.splitext(os.path.basename(orig_name))[0] or "Archive 512"
        job_id, count = register_zip_job(uid, uid, zip_path, work_dir, title)
        if not job_id:
            return web.Response(text="В ZIP не найдено поддерживаемых файлов", status=400)

        mb_size = round(total_written / (1024 * 1024), 1)
        await bot.send_message(
            chat_id=uid,
            text=(
                f"📤 Архив <b>{title}</b> ({mb_size} МБ, <b>{count} файлов</b>) загружен через веб-форму.\n"
                f"Выберите действие для файлов 512×512:"
            ),
            parse_mode="HTML",
            reply_markup=build_job_choice_keyboard(job_id),
        )
        return web.Response(text="OK", status=200)
    except zipfile.BadZipFile:
        shutil.rmtree(work_dir, ignore_errors=True)
        return web.Response(text="Файл не является корректным ZIP-архивом", status=400)
    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        return web.Response(text=str(e), status=500)


async def keep_alive_loop():
    await asyncio.sleep(25)
    while True:
        if RENDER_EXTERNAL_URL:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{RENDER_EXTERNAL_URL}/health",
                        headers={"User-Agent": "RenderKeepAlive/1.0"},
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp:
                        await resp.read()
            except Exception as e:
                logging.warning(f"KeepAlive ping warning: {e}")
        await asyncio.sleep(480)


async def main():
    if not BOT_TOKEN:
        logging.error("BOT_TOKEN is not set!")
        while True:
            await asyncio.sleep(60)

    app = web.Application(client_max_size=250 * 1024 * 1024)
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/upload", handle_upload_page)
    app.router.add_post("/upload_stream", handle_upload_stream)

    if RENDER_EXTERNAL_URL:
        webhook_path = f"/webhook/{BOT_TOKEN.split(':')[0]}"
        webhook_url = f"{RENDER_EXTERNAL_URL}{webhook_path}"

        async def handle_webhook(request: web.Request):
            data = await request.json()
            await dp.feed_raw_update(bot, data)
            return web.Response(text="OK", status=200)

        app.router.add_post(webhook_path, handle_webhook)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()

        await asyncio.sleep(2)
        await bot.set_webhook(webhook_url, drop_pending_updates=False)
        logging.info(f"Running in WEBHOOK mode: {webhook_url}")
        asyncio.create_task(keep_alive_loop())
        await asyncio.Event().wait()
    else:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()

        await bot.delete_webhook(drop_pending_updates=False)
        delay = 3
        while True:
            try:
                await dp.start_polling(bot)
                break
            except TelegramConflictError:
                logging.warning(f"Conflict detected, retrying in {delay}s...")
                await asyncio.sleep(delay)
                delay = min(25, delay + 4)


if __name__ == "__main__":
    asyncio.run(main())
