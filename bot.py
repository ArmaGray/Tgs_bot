import os
import re
import io
import json
import time
import random
import string
import zipfile
import threading
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler

from pixel_engine import convert_any_to_pixel_tgs
from crop_engine import crop_media_to_512


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()


def self_ping_worker():
    time.sleep(25)
    while True:
        external_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip() or os.environ.get("SELF_URL", "").strip()
        if external_url:
            try:
                req = urllib.request.Request(external_url, headers={"User-Agent": "RenderKeepAlive/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp.read()
            except Exception as e:
                print(f"[KeepAlive] Ping warning: {e}", flush=True)
        time.sleep(480)


start_health_server()
threading.Thread(target=self_ping_worker, daemon=True).start()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DEFAULT_ALLOWED = {473133388, 6829293240}
env_users = os.environ.get("ALLOWED_USERS", "").strip()
if env_users:
    for uid in env_users.split(","):
        uid = uid.strip()
        if uid.isdigit():
            DEFAULT_ALLOWED.add(int(uid))

ALLOWED_USERS = DEFAULT_ALLOWED
USER_STATE = {}
LAST_SEND_TS = {}
SEND_LOCK = threading.Lock()
WORKER_SEMAPHORE = threading.Semaphore(2)
BOT_USERNAME_CACHE = None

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


def get_user_state(uid):
    if uid not in USER_STATE:
        USER_STATE[uid] = {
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


def safe_tg_request(method, data=None, files=None, max_retries=6):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    chat_id = (data or {}).get("chat_id")

    for attempt in range(max_retries):
        if chat_id and method in ("sendSticker", "sendDocument", "sendPhoto"):
            with SEND_LOCK:
                now = time.time()
                last_t = LAST_SEND_TS.get(chat_id, 0.0)
                wait_gap = 1.4 - (now - last_t)
                if wait_gap > 0:
                    time.sleep(wait_gap)
                LAST_SEND_TS[chat_id] = time.time()

        try:
            if files:
                boundary = f"----WebKitFormBoundary{int(time.time() * 1000000)}"
                body = bytearray()
                if data:
                    for k, v in data.items():
                        val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                        body.extend(f"--{boundary}\r\n".encode("utf-8"))
                        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{val_str}\r\n'.encode("utf-8"))
                for field_name, (filename, content, mime) in files.items():
                    body.extend(f"--{boundary}\r\n".encode("utf-8"))
                    body.extend(f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8"))
                    body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
                    body.extend(content)
                    body.extend(b"\r\n")
                body.extend(f"--{boundary}--\r\n".encode("utf-8"))
                req = urllib.request.Request(
                    url,
                    data=bytes(body),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                )
            else:
                payload = json.dumps(data or {}).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                )

            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode("utf-8"))

        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                retry_after = 5
                try:
                    err_json = json.loads(err_body)
                    retry_after = int(err_json.get("parameters", {}).get("retry_after", 5))
                except Exception:
                    pass
                sleep_sec = retry_after + 1.5
                print(f"[FloodControl] {method}: ждём {sleep_sec} сек...", flush=True)
                time.sleep(sleep_sec)
                continue
            if e.code == 409:
                raise RuntimeError("HTTP 409 Conflict: запущен второй экземпляр бота")
            raise RuntimeError(f"Telegram HTTP {e.code}: {err_body}")
        except Exception:
            if attempt == max_retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))

    raise RuntimeError(f"Не удалось выполнить {method} после {max_retries} попыток")


def get_bot_username():
    global BOT_USERNAME_CACHE
    if BOT_USERNAME_CACHE:
        return BOT_USERNAME_CACHE
    me = safe_tg_request("getMe")
    BOT_USERNAME_CACHE = me["result"]["username"]
    return BOT_USERNAME_CACHE


def download_tg_file(file_id):
    info = safe_tg_request("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(dl_url, timeout=60) as resp:
        return resp.read(), file_path


def build_zip_volumes(items, base_zip_name, max_bytes=47 * 1024 * 1024):
    volumes = []
    cur_buf = io.BytesIO()
    cur_zf = zipfile.ZipFile(cur_buf, "w", compression=zipfile.ZIP_DEFLATED)
    cur_size = 0
    part_num = 1

    for fname, fbytes in items:
        if cur_size > 0 and (cur_size + len(fbytes)) > max_bytes:
            cur_zf.close()
            volumes.append((f"{base_zip_name}_part{part_num}.zip", cur_buf.getvalue()))
            part_num += 1
            cur_buf = io.BytesIO()
            cur_zf = zipfile.ZipFile(cur_buf, "w", compression=zipfile.ZIP_DEFLATED)
            cur_size = 0

        cur_zf.writestr(fname, fbytes)
        cur_size += len(fbytes)

    cur_zf.close()
    final_name = f"{base_zip_name}.zip" if part_num == 1 else f"{base_zip_name}_part{part_num}.zip"
    volumes.append((final_name, cur_buf.getvalue()))
    return volumes


def process_sticker_pack_link(chat_id, pack_name):
    with WORKER_SEMAPHORE:
        st_msg = safe_tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"🔍 Загружаю информацию о наборе <b>{pack_name}</b>...",
                "parse_mode": "HTML",
            },
        )
        status_mid = st_msg["result"]["message_id"]

        try:
            res = safe_tg_request("getStickerSet", {"name": pack_name})
            sticker_set = res["result"]
            stickers = sticker_set.get("stickers", [])
            title = sticker_set.get("title") or pack_name

            if not stickers:
                safe_tg_request(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": status_mid,
                        "text": "⚠️ В этом наборе нет стикеров.",
                    },
                )
                return

            total = len(stickers)
            cropped_items = []
            errors = 0

            for idx, stk in enumerate(stickers, 1):
                if stk.get("is_animated"):
                    src_ext = ".tgs"
                elif stk.get("is_video"):
                    src_ext = ".webm"
                else:
                    src_ext = ".webp"

                src_name = f"{idx:03d}_{pack_name}{src_ext}"
                try:
                    raw_bytes, _ = download_tg_file(stk["file_id"])
                    out_name, out_bytes = crop_media_to_512(raw_bytes, src_name)
                    cropped_items.append((out_name, out_bytes))
                except Exception as e:
                    errors += 1
                    print(f"[PackCropError] {src_name}: {e}", flush=True)

                if idx % 10 == 0 or idx == total:
                    try:
                        safe_tg_request(
                            "editMessageText",
                            {
                                "chat_id": chat_id,
                                "message_id": status_mid,
                                "text": (
                                    f"✂️ Обрезаю до краёв 512×512 с учётом движения:\n"
                                    f"<b>{title}</b> — {idx} из {total}..."
                                ),
                                "parse_mode": "HTML",
                            },
                        )
                    except Exception:
                        pass

            if not cropped_items:
                safe_tg_request(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": status_mid,
                        "text": "❌ Не удалось обработать ни один стикер из набора.",
                    },
                )
                return

            try:
                safe_tg_request(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": status_mid,
                        "text": f"📦 Упаковываю {len(cropped_items)} файлов в ZIP-архив...",
                    },
                )
            except Exception:
                pass

            safe_base = re.sub(r"[^A-Za-z0-9_-]+", "_", pack_name).strip("_") or "stickers_512"
            zip_volumes = build_zip_volumes(cropped_items, f"{safe_base}_512x512")

            for vol_idx, (zip_name, zip_bytes) in enumerate(zip_volumes, 1):
                caption = (
                    f"✂️ <b>{title}</b> — 512×512 (кроп по амплитуде движения)\n"
                    f"📁 Файлов: <b>{len(cropped_items)}</b> из {total}"
                )
                if len(zip_volumes) > 1:
                    caption += f" | Том {vol_idx}/{len(zip_volumes)}"
                if errors and vol_idx == 1:
                    caption += f"\n⚠️ Пропущено с ошибкой: {errors}"

                safe_tg_request(
                    "sendDocument",
                    data={
                        "chat_id": chat_id,
                        "caption": caption,
                        "parse_mode": "HTML",
                    },
                    files={"document": (zip_name, zip_bytes, "application/zip")},
                )

            try:
                safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
            except Exception:
                pass

        except Exception as e:
            safe_tg_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_mid,
                    "text": f"❌ Ошибка при загрузке набора <b>{pack_name}</b>: {e}",
                    "parse_mode": "HTML",
                },
            )


def upload_and_create_emoji_packs(uid, tgs_items, base_title="Pixel Pack", progress_cb=None):
    bot_username = get_bot_username()
    chunk_size = 200
    chunks = [tgs_items[i:i + chunk_size] for i in range(0, len(tgs_items), chunk_size)]
    created_links = []
    emoji_list = ["🫩", "🫪"]

    for part_idx, chunk in enumerate(chunks, 1):
        rand_suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        pack_name = f"px_{rand_suffix}_p{part_idx}_by_{bot_username}"
        pack_title = f"{base_title}" if len(chunks) == 1 else f"{base_title} #{part_idx}"
        pack_title = f"{pack_title} (@{bot_username})"[:64]

        first_fname, first_bytes = chunk[0]
        first_input = {
            "sticker": "attach://sticker_file",
            "format": "animated",
            "emoji_list": emoji_list,
        }

        try:
            safe_tg_request(
                "createNewStickerSet",
                data={
                    "user_id": uid,
                    "name": pack_name,
                    "title": pack_title,
                    "stickers": [first_input],
                    "sticker_type": "custom_emoji",
                },
                files={"sticker_file": ("sticker.tgs", first_bytes, "application/x-tgsticker")},
            )
        except RuntimeError as e:
            if "STICKER_EMOJI_INVALID" in str(e):
                emoji_list = ["👾"]
                first_input["emoji_list"] = emoji_list
                safe_tg_request(
                    "createNewStickerSet",
                    data={
                        "user_id": uid,
                        "name": pack_name,
                        "title": pack_title,
                        "stickers": [first_input],
                        "sticker_type": "custom_emoji",
                    },
                    files={"sticker_file": ("sticker.tgs", first_bytes, "application/x-tgsticker")},
                )
            else:
                raise

        for item_idx, (fname, fbytes) in enumerate(chunk[1:], 2):
            sticker_input = {
                "sticker": "attach://sticker_file",
                "format": "animated",
                "emoji_list": emoji_list,
            }
            safe_tg_request(
                "addStickerToSet",
                data={
                    "user_id": uid,
                    "name": pack_name,
                    "sticker": sticker_input,
                },
                files={"sticker_file": ("sticker.tgs", fbytes, "application/x-tgsticker")},
            )
            if progress_cb and (item_idx % 15 == 0 or item_idx == len(chunk)):
                progress_cb(part_idx, len(chunks), item_idx, len(chunk))
            time.sleep(0.18)

        created_links.append((pack_title, f"https://t.me/addemoji/{pack_name}", len(chunk)))

    return created_links


def build_settings_keyboard(state):
    g = state["grid"]
    pal = state["palette"]
    dith = state["dither"]
    out = state["outline"]
    spd = state["speed"]
    bg = state["bg"]

    row_grid_1 = [
        {"text": f"{'✅ ' if g == 12 else ''}12×12", "callback_data": "cfg:grid:12"},
        {"text": f"{'✅ ' if g == 16 else ''}16×16", "callback_data": "cfg:grid:16"},
        {"text": f"{'✅ ' if g == 24 else ''}24×24", "callback_data": "cfg:grid:24"},
    ]
    row_grid_2 = [
        {"text": f"{'✅ ' if g == 32 else ''}32×32", "callback_data": "cfg:grid:32"},
        {"text": f"{'✅ ' if g == 48 else ''}48×48", "callback_data": "cfg:grid:48"},
        {"text": f"{'✅ ' if g == 64 else ''}64×64", "callback_data": "cfg:grid:64"},
    ]
    row_pal_dith = [
        {"text": f"🎨 {PALETTE_LABELS.get(pal, 'Оригинал')}", "callback_data": "cfg:pal:next"},
        {"text": f"{'✅' if dith else '⬜'} Дизеринг", "callback_data": f"cfg:dither:{0 if dith else 1}"},
    ]
    row_out_bg = [
        {"text": f"{'✅' if out else '⬜'} Контур 1px", "callback_data": f"cfg:outline:{0 if out else 1}"},
        {"text": f"🧹 {BG_LABELS.get(bg, 'Фон: Авто')}", "callback_data": "cfg:bg:next"},
    ]
    row_speed = [
        {"text": f"{'✅ ' if spd == 0.5 else ''}0.5x", "callback_data": "cfg:speed:0.5"},
        {"text": f"{'✅ ' if spd == 1.0 else ''}1x", "callback_data": "cfg:speed:1.0"},
        {"text": f"{'✅ ' if spd == 1.5 else ''}1.5x", "callback_data": "cfg:speed:1.5"},
        {"text": f"{'✅ ' if spd == 2.0 else ''}2x", "callback_data": "cfg:speed:2.0"},
    ]

    return {"inline_keyboard": [row_grid_1, row_grid_2, row_pal_dith, row_out_bg, row_speed]}


def process_zip_archive(chat_id, uid, zip_bytes, zip_filename, custom_caption=""):
    state = get_user_state(uid)
    grid_locked = state["grid"]
    pal_locked = state["palette"]
    dith_locked = state["dither"]
    out_locked = state["outline"]
    spd_locked = state["speed"]
    bg_locked = state["bg"]

    status_msg = safe_tg_request(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"📦 Распаковываю ZIP-архив...\n"
                f"📐 Сетка для всего пака: <b>{grid_locked}×{grid_locked}</b> | "
                f"Палитра: <b>{PALETTE_LABELS.get(pal_locked)}</b>"
            ),
            "parse_mode": "HTML",
        },
    )
    status_mid = status_msg["result"]["message_id"]

    supported_ext = (".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm", ".mov", ".svg", ".json", ".tgs")
    converted_files, errors = [], []

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin:
        entries = [
            info for info in zin.infolist()
            if not info.is_dir()
            and not os.path.basename(info.filename).startswith(".")
            and "__MACOSX" not in info.filename
            and info.filename.lower().endswith(supported_ext)
        ]
        entries.sort(key=lambda x: x.filename)

        if not entries:
            safe_tg_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_mid,
                    "text": "⚠️ В архиве не найдено поддерживаемых файлов (PNG, GIF, WEBP, JPG, MP4, SVG, JSON, TGS).",
                },
            )
            return

        total = len(entries)
        for idx, info in enumerate(entries, 1):
            base_name = os.path.splitext(os.path.basename(info.filename))[0]
            try:
                tgs_data, _ = convert_any_to_pixel_tgs(
                    zin.read(info.filename),
                    grid_size=grid_locked,
                    palette_id=pal_locked,
                    dither=dith_locked,
                    outline=out_locked,
                    speed=spd_locked,
                    bg_mode=bg_locked,
                    orig_name=info.filename,
                )
                converted_files.append((f"{base_name}.tgs", tgs_data))
            except Exception as e:
                errors.append(f"{os.path.basename(info.filename)}: {e}")

            if idx % 10 == 0 or idx == total:
                try:
                    safe_tg_request(
                        "editMessageText",
                        {
                            "chat_id": chat_id,
                            "message_id": status_mid,
                            "text": f"⚙️ Конвертация в пиксель-арт ({grid_locked}×{grid_locked}): {idx} из {total}...",
                        },
                    )
                except Exception:
                    pass

    if not converted_files:
        safe_tg_request(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": status_mid,
                "text": f"❌ Не удалось конвертировать ни один файл.\nОшибки: {'; '.join(errors[:5])}",
            },
        )
        return

    try:
        safe_tg_request(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": status_mid,
                "text": f"🚀 Загружаю {len(converted_files)} стикеров в эмодзи-пак(и) 512×512...",
            },
        )
    except Exception:
        pass

    base_title = custom_caption.strip() or os.path.splitext(zip_filename)[0] or "Pixel Emoji"

    def on_pack_progress(part_idx, total_parts, item_idx, part_total):
        try:
            safe_tg_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_mid,
                    "text": f"📥 Загрузка в эмодзи-пак {part_idx}/{total_parts}: {item_idx} из {part_total}...",
                },
            )
        except Exception:
            pass

    try:
        created_packs = upload_and_create_emoji_packs(
            uid=uid,
            tgs_items=converted_files,
            base_title=base_title,
            progress_cb=on_pack_progress,
        )

        lines = [
            f"✅ <b>Готово!</b> Сконвертировано: <b>{len(converted_files)}</b> из {len(entries)} файлов.",
            f"📐 Сетка: <b>{grid_locked}×{grid_locked}</b> | Палитра: <b>{PALETTE_LABELS.get(pal_locked)}</b>\n",
            "🎭 <b>Созданные эмодзи-паки:</b>",
        ]
        for title, link, cnt in created_packs:
            lines.append(f'• <a href="{link}">{title}</a> ({cnt} шт.)')

        if errors:
            lines.append(f"\n⚠️ Пропущено с ошибкой: {len(errors)}")

        safe_tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "\n".join(lines),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        try:
            safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
        except Exception:
            pass

    except Exception as e:
        safe_tg_request(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": status_mid,
                "text": f"❌ Ошибка при создании эмодзи-пака: {e}",
            },
        )


def send_single_tgs_result(chat_id, uid, file_bytes, orig_name="sticker.gif"):
    try:
        state = get_user_state(uid)
        if len(file_bytes) <= 6 * 1024 * 1024:
            state["last_file"] = file_bytes
            state["last_name"] = orig_name

        tgs_bytes, meta = convert_any_to_pixel_tgs(
            file_bytes=file_bytes,
            grid_size=state["grid"],
            palette_id=state["palette"],
            dither=state["dither"],
            outline=state["outline"],
            speed=state["speed"],
            bg_mode=state["bg"],
            orig_name=orig_name,
        )
        safe_tg_request(
            "sendSticker",
            data={"chat_id": chat_id},
            files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
        )
        safe_tg_request(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"👾 Сетка: <b>{meta['grid']}</b> | Цветов: <b>{meta['colors']}</b> | "
                    f"{meta['frames']} кадр. ({meta['sec']} сек) | {meta['kb']} КБ"
                ),
                "parse_mode": "HTML",
                "reply_markup": build_settings_keyboard(state),
            },
        )
    except Exception as e:
        print(f"[ConvertError] {orig_name}: {e}", flush=True)
        try:
            safe_tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка обработки ({orig_name}): {e}"})
        except Exception:
            pass


def handle_incoming_file(chat_id, uid, file_id, file_name, is_zip, file_size=0, caption=""):
    with WORKER_SEMAPHORE:
        status_mid = None
        try:
            if file_size and file_size > 20 * 1024 * 1024:
                safe_tg_request(
                    "sendMessage",
                    {"chat_id": chat_id, "text": "⚠️ Файл больше 20 МБ — Telegram Bot API не даёт скачивать такие крупные файлы."},
                )
                return

            if not is_zip and file_size and file_size > 350 * 1024:
                st = safe_tg_request("sendMessage", {"chat_id": chat_id, "text": "⏳ Обрабатываю крупный файл, секунду..."})
                status_mid = st["result"]["message_id"]

            raw_bytes, _ = download_tg_file(file_id)
            if is_zip:
                process_zip_archive(chat_id, uid, raw_bytes, file_name, custom_caption=caption)
            else:
                send_single_tgs_result(chat_id, uid, raw_bytes, file_name)
        except Exception as e:
            print(f"[DownloadError] {file_name}: {e}", flush=True)
            try:
                safe_tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка загрузки ({file_name}): {e}"})
            except Exception:
                pass
        finally:
            if status_mid:
                try:
                    safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
                except Exception:
                    pass


def extract_media_from_message(msg):
    file_id, file_name, file_size, is_zip = None, "sticker.gif", 0, False
    if "animation" in msg:
        anim = msg["animation"]
        file_id, file_name, file_size = anim["file_id"], anim.get("file_name") or "anim.mp4", anim.get("file_size", 0)
    elif "document" in msg:
        doc = msg["document"]
        mime = (doc.get("mime_type") or "").lower()
        fname = doc.get("file_name") or "file"
        file_size = doc.get("file_size", 0)
        if fname.lower().endswith(".zip") or "zip" in mime:
            file_id, file_name, is_zip = doc["file_id"], fname, True
        elif (
            mime.startswith(("image/", "video/"))
            or "json" in mime
            or "svg" in mime
            or fname.lower().endswith((".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm", ".mov", ".svg", ".json", ".tgs"))
        ):
            file_id, file_name = doc["file_id"], fname
    elif "video" in msg:
        vid = msg["video"]
        file_id, file_name, file_size = vid["file_id"], vid.get("file_name") or "video.mp4", vid.get("file_size", 0)
    elif "video_note" in msg:
        vn = msg["video_note"]
        file_id, file_name, file_size = vn["file_id"], "videonote.mp4", vn.get("file_size", 0)
    elif "photo" in msg:
        ph = msg["photo"][-1]
        file_id, file_name, file_size = ph["file_id"], "photo.png", ph.get("file_size", 0)
    elif "sticker" in msg:
        stk = msg["sticker"]
        file_size = stk.get("file_size", 0)
        if stk.get("is_animated"):
            file_id, file_name = stk["file_id"], "sticker.tgs"
        elif stk.get("is_video"):
            file_id, file_name = stk["file_id"], "sticker.webm"
        else:
            file_id, file_name = stk["file_id"], "sticker.webp"
    return file_id, file_name, file_size, is_zip


def run_bot():
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN is not set", flush=True)
        while True:
            time.sleep(60)
    try:
        safe_tg_request("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        print("deleteWebhook warning:", e, flush=True)

    print("Pixel TGS Bot started successfully!", flush=True)
    offset = 0
    pal_order = ["orig", "retro_red", "sepia", "newsprint", "gb", "pico8", "nes", "1bit"]
    bg_order = ["auto", "strong", "off"]

    while True:
        try:
            updates = safe_tg_request("getUpdates", {"offset": offset, "timeout": 25})
            for upd in updates.get("result", []):
                offset = upd["update_id"] + 1
                if "message" in upd:
                    msg = upd["message"]
                    uid = msg.get("from", {}).get("id")
                    chat_id = msg["chat"]["id"]
                    if uid not in ALLOWED_USERS:
                        continue
                    state = get_user_state(uid)

                    text = msg.get("text") or ""
                    if text.startswith("/start"):
                        start_text = (
                            "👾 <b>Pixel TGS Studio</b>\n\n"
                            "1️⃣ Отправьте <b>PNG, GIF, WEBP, JPG, MP4, SVG, JSON (Lottie)</b>, любой <b>стикер</b> "
                            "или <b>.ZIP-архив</b> — я превращу их в чёткие пиксельные <b>.TGS (512×512)</b>.\n\n"
                            "2️⃣ Отправьте <b>ссылку на стикерпак</b> (t.me/addstickers/... или t.me/addemoji/...) — "
                            "я обрежу все стикеры до краёв <b>512×512</b> с учётом амплитуды движения и верну <b>.ZIP-архив</b> (GIF и PNG).\n\n"
                            "Выберите сетку и параметры для пиксель-арта:"
                        )
                        safe_tg_request(
                            "sendMessage",
                            {
                                "chat_id": chat_id,
                                "text": start_text,
                                "parse_mode": "HTML",
                                "reply_markup": build_settings_keyboard(state),
                            },
                        )
                        continue

                    pack_match = PACK_URL_RE.search(text)
                    if pack_match:
                        pack_name = pack_match.group(1)
                        threading.Thread(
                            target=process_sticker_pack_link,
                            args=(chat_id, pack_name),
                            daemon=True,
                        ).start()
                        continue

                    file_id, file_name, file_size, is_zip = extract_media_from_message(msg)
                    caption = msg.get("caption") or ""
                    if file_id:
                        threading.Thread(
                            target=handle_incoming_file,
                            args=(chat_id, uid, file_id, file_name, is_zip, file_size, caption),
                            daemon=True,
                        ).start()

                elif "callback_query" in upd:
                    cq = upd["callback_query"]
                    uid = cq["from"]["id"]
                    cq_id = cq["id"]
                    data = cq.get("data", "")
                    msg = cq.get("message", {})
                    chat_id = msg.get("chat", {}).get("id")
                    msg_id = msg.get("message_id")

                    if uid not in ALLOWED_USERS:
                        safe_tg_request(
                            "answerCallbackQuery",
                            {"callback_query_id": cq_id, "text": "⛔ Нет доступа", "show_alert": True},
                        )
                        continue

                    if data.startswith("cfg:"):
                        _, param, val = data.split(":", 2)
                        state = get_user_state(uid)

                        if param == "grid":
                            state["grid"] = int(val)
                        elif param == "pal":
                            cur_idx = pal_order.index(state["palette"]) if state["palette"] in pal_order else 0
                            state["palette"] = pal_order[(cur_idx + 1) % len(pal_order)]
                        elif param == "dither":
                            state["dither"] = (val == "1")
                        elif param == "outline":
                            state["outline"] = (val == "1")
                        elif param == "bg":
                            cur_idx = bg_order.index(state["bg"]) if state["bg"] in bg_order else 0
                            state["bg"] = bg_order[(cur_idx + 1) % len(bg_order)]
                        elif param == "speed":
                            state["speed"] = float(val)

                        try:
                            safe_tg_request(
                                "editMessageReplyMarkup",
                                {
                                    "chat_id": chat_id,
                                    "message_id": msg_id,
                                    "reply_markup": build_settings_keyboard(state),
                                },
                            )
                        except Exception:
                            pass

                        if state.get("last_file"):
                            safe_tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "🔄 Пересобираю..."})
                            threading.Thread(
                                target=send_single_tgs_result,
                                args=(chat_id, uid, state["last_file"], state["last_name"]),
                                daemon=True,
                            ).start()
                        else:
                            safe_tg_request(
                                "answerCallbackQuery",
                                {
                                    "callback_query_id": cq_id,
                                    "text": "✅ Настройка сохранена! Отправьте файл или стикер заново.",
                                    "show_alert": True,
                                },
                            )

        except Exception as e:
            print("Loop error:", e, flush=True)
            time.sleep(10 if "409" in str(e) else 2)


if __name__ == "__main__":
    run_bot()
