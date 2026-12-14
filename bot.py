import os
import io
import json
import gzip
import math
import time
import zipfile
import tempfile
import threading
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image, ImageSequence, ImageFilter

try:
    import imageio.v3 as iio
    HAS_IMAGEIO = True
except Exception:
    HAS_IMAGEIO = False

# ==========================================
# 1. HTTP-СЕРВЕР И KEEP-ALIVE ДЛЯ RENDER
# ==========================================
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

# ==========================================
# 2. КОНФИГУРАЦИЯ И СОСТОЯНИЕ ПОЛЬЗОВАТЕЛЕЙ
# ==========================================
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

def get_user_state(uid):
    if uid not in USER_STATE:
        USER_STATE[uid] = {
            "grid": 24,
            "mode": "ref",
            "outline": False,
            "hd": True,
            "last_gif": None,
            "last_name": "sticker.gif"
        }
    return USER_STATE[uid]

# ==========================================
# 3. ЗАЩИТА ОТ СПАМА / FLOOD CONTROL TELEGRAM
# ==========================================
def safe_tg_request(method, data=None, files=None, max_retries=6):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    chat_id = (data or {}).get("chat_id")

    for attempt in range(max_retries):
        if chat_id and method in ("sendSticker", "sendDocument", "sendPhoto"):
            with SEND_LOCK:
                now = time.time()
                last_t = LAST_SEND_TS.get(chat_id, 0.0)
                wait_gap = 1.6 - (now - last_t)
                if wait_gap > 0:
                    time.sleep(wait_gap)
                LAST_SEND_TS[chat_id] = time.time()

        try:
            if files:
                boundary = f"----WebKitFormBoundary{int(time.time() * 1000000)}"
                body = bytearray()
                if data:
                    for k, v in data.items():
                        body.extend(f"--{boundary}\r\n".encode("utf-8"))
                        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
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
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
                )
            else:
                payload = json.dumps(data or {}).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"}
                )

            with urllib.request.urlopen(req, timeout=60) as resp:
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
        except Exception as e:
            if attempt == max_retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))

    raise RuntimeError(f"Не удалось выполнить {method} после {max_retries} попыток")

def download_tg_file(file_id):
    info = safe_tg_request("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(dl_url, timeout=60) as resp:
        return resp.read(), file_path

# ==========================================
# 4. ЧИСТАЯ ПАЛИТРА, ЖЁСТКИЕ ГРАНИЦЫ И ГЛАДКАЯ ВЕКТОРИЗАЦИЯ
# ==========================================
def rgb_to_hsv(r, g, b):
    rf, gf, bf = r / 255.0, g / 255.0, b / 255.0
    mx = max(rf, gf, bf)
    mn = min(rf, gf, bf)
    df = mx - mn
    if df == 0:
        h = 0.0
    elif mx == rf:
        h = (60.0 * ((gf - bf) / df) + 360.0) % 360.0
    elif mx == gf:
        h = (60.0 * ((bf - rf) / df) + 120.0) % 360.0
    else:
        h = (60.0 * ((rf - gf) / df) + 240.0) % 360.0
    s = 0.0 if mx == 0 else (df / mx)
    v = mx
    return h, s, v

def suppress_chromatic_aberration(rgba_grid, gw, gh, mode="ref"):
    cleaned = [[None] * gw for _ in range(gh)]
    desat_s_thresh = 0.26 if mode == "soft" else (0.18 if mode == "ref" else 0.14)
    dark_v_thresh = 0.20 if mode != "sharp" else 0.15

    for y in range(gh):
        for x in range(gw):
            cell = rgba_grid[y][x]
            if cell is None:
                continue
            r, g, b, a = cell
            h, s, v = rgb_to_hsv(r, g, b)

            if v < dark_v_thresh and s < 0.35:
                lum = int(round((r + g + b) / 3.0))
                if lum < 28:
                    cleaned[y][x] = (0, 0, 0, a)
                else:
                    cleaned[y][x] = (lum, lum, lum, a)
            elif s < desat_s_thresh:
                lum = int(round(0.299 * r + 0.587 * g + 0.114 * b))
                if lum > 238:
                    cleaned[y][x] = (255, 255, 255, a)
                elif lum < 22:
                    cleaned[y][x] = (0, 0, 0, a)
                else:
                    cleaned[y][x] = (lum, lum, lum, a)
            else:
                cleaned[y][x] = (r, g, b, a)

    return cleaned

def build_clean_palette(frames_grids, max_colors=12, min_dist_sq=2500):
    """
    Собирает только чистые основные цвета без промежуточных переходных оттенков,
    чтобы между цветами была резкая граница, а стикер не раздувался по весу.
    """
    color_counts = {}
    step = 2 if len(frames_grids) > 8 else 1
    for grid in frames_grids[::step]:
        for row in grid:
            for cell in row:
                if cell is None:
                    continue
                r, g, b, _ = cell
                qr = min(255, int(round(r / 16.0) * 16))
                qg = min(255, int(round(g / 16.0) * 16))
                qb = min(255, int(round(b / 16.0) * 16))
                key = (qr, qg, qb)
                color_counts[key] = color_counts.get(key, 0) + 1

    if not color_counts:
        return []

    def score_color(item):
        col, cnt = item
        mx = max(col)
        mn = min(col)
        sat = (mx - mn) / 255.0
        bonus = 1.0 + (sat * 16.0 if sat > 0.25 else 0.0)
        return cnt * bonus

    sorted_colors = sorted(color_counts.items(), key=score_color, reverse=True)

    palette = []
    for col, _ in sorted_colors:
        if len(palette) >= max_colors:
            break
        if any((col[0]-p[0])**2 + (col[1]-p[1])**2 + (col[2]-p[2])**2 < min_dist_sq for p in palette):
            continue
        palette.append(col)

    return palette

def map_grid_to_palette(grid, palette):
    gw = len(grid[0])
    gh = len(grid)
    mapped = [[None] * gw for _ in range(gh)]
    cache = {}
    for y in range(gh):
        row = grid[y]
        out_row = mapped[y]
        for x in range(gw):
            cell = row[x]
            if cell is None:
                continue
            rgb = (cell[0], cell[1], cell[2])
            res = cache.get(rgb)
            if res is None:
                r, g, b = rgb
                best = palette[0]
                best_d = 9999999
                for pr, pg, pb in palette:
                    d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
                    if d < best_d:
                        best_d = d
                        best = (pr, pg, pb)
                cache[rgb] = best
                res = best
            out_row[x] = res
    return mapped

def remove_outer_stray_islands(grid):
    """
    Удаляет оторванный пиксельный мусор и мелкие точки за краем основного предмета (оставляет только связные компоненты >= 5 пикселей).
    """
    gh = len(grid)
    gw = len(grid[0])
    visited = [[False] * gw for _ in range(gh)]
    cleaned = [row[:] for row in grid]

    for y in range(gh):
        for x in range(gw):
            if cleaned[y][x] is not None and not visited[y][x]:
                comp = []
                stack = [(x, y)]
                visited[y][x] = True
                while stack:
                    cx, cy = stack.pop()
                    comp.append((cx, cy))
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, 1), (1, -1), (-1, -1)):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < gw and 0 <= ny < gh and not visited[ny][nx] and cleaned[ny][nx] is not None:
                            visited[ny][nx] = True
                            stack.append((nx, ny))
                if len(comp) < 5:
                    for cx, cy in comp:
                        cleaned[cy][cx] = None
    return cleaned

def sharpen_and_smooth_boundaries(grid, passes=2):
    """
    Делает чёткую резкую границу между цветами и гладкий внешний контур без лесенок и зазубрин.
    """
    gh = len(grid)
    gw = len(grid[0])
    cur = remove_outer_stray_islands(grid)

    for _ in range(passes):
        nxt = [row[:] for row in cur]
        changed = False
        for y in range(gh):
            r_curr = cur[y]
            out_row = nxt[y]
            for x in range(gw):
                col = r_curr[x]

                c_up = cur[y - 1][x] if y > 0 else None
                c_dn = cur[y + 1][x] if y < gh - 1 else None
                c_lt = r_curr[x - 1] if x > 0 else None
                c_rt = r_curr[x + 1] if x < gw - 1 else None

                same_4 = (c_up == col) + (c_dn == col) + (c_lt == col) + (c_rt == col)
                if same_4 >= 3:
                    continue

                neighbor_counts = {}
                none_cnt = 0
                for dy in (-1, 0, 1):
                    ny = y + dy
                    if ny < 0 or ny >= gh:
                        none_cnt += 3
                        continue
                    nr = cur[ny]
                    for dx in (-1, 0, 1):
                        if dx == 0 and dy == 0:
                            continue
                        nx = x + dx
                        if nx < 0 or nx >= gw:
                            none_cnt += 1
                            continue
                        nc = nr[nx]
                        if nc is None:
                            none_cnt += 1
                        else:
                            neighbor_counts[nc] = neighbor_counts.get(nc, 0) + 1

                if col is None:
                    if neighbor_counts:
                        best_c, best_n = max(neighbor_counts.items(), key=lambda it: it[1])
                        if best_n >= 6:
                            out_row[x] = best_c
                            changed = True
                    continue

                # 1. Убираем любой одиночный пиксельный выступ на границе (same_4 == 0)
                if same_4 == 0:
                    if none_cnt >= 4:
                        out_row[x] = None
                        changed = True
                        continue
                    if neighbor_counts:
                        best_c, _ = max(neighbor_counts.items(), key=lambda it: it[1])
                        out_row[x] = best_c
                        changed = True
                        continue

                # 2. Убираем светлую кайму антиалиасинга на внешнем краю рядом с тёмным контуром
                if none_cnt >= 1 and (col[0] + col[1] + col[2]) > 520:
                    dark_neighbors = {
                        c: cnt for c, cnt in neighbor_counts.items()
                        if (c[0] + c[1] + c[2]) < 360
                    }
                    if dark_neighbors and same_4 <= 2:
                        best_dark = max(dark_neighbors.items(), key=lambda it: it[1])[0]
                        out_row[x] = best_dark
                        changed = True
                        continue

                # 3. Выравниваем ступеньку на границе двух цветов или на внешнем краю
                if same_4 == 1:
                    if none_cnt >= 5:
                        out_row[x] = None
                        changed = True
                    elif neighbor_counts:
                        best_c, best_n = max(neighbor_counts.items(), key=lambda it: it[1])
                        if best_c != col and best_n >= 5:
                            out_row[x] = best_c
                            changed = True

        cur = nxt
        if not changed:
            break

    return cur

def simplify_rdp(pts, eps):
    if len(pts) < 4:
        return pts

    def perp_dist(p, a, b):
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        if dx == 0 and dy == 0:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)
        t = max(0.0, min(1.0, t))
        proj_x = a[0] + t * dx
        proj_y = a[1] + t * dy
        return math.hypot(p[0] - proj_x, p[1] - proj_y)

    def rdp_open(seq):
        if len(seq) <= 2:
            return seq
        max_d = -1.0
        idx = 0
        a = seq[0]
        b = seq[-1]
        for i in range(1, len(seq) - 1):
            d = perp_dist(seq[i], a, b)
            if d > max_d:
                max_d = d
                idx = i
        if max_d > eps:
            left = rdp_open(seq[:idx + 1])
            right = rdp_open(seq[idx:])
            return left[:-1] + right
        return [a, b]

    n = len(pts)
    max_pair_d = -1.0
    split_i = 0
    p0 = pts[0]
    for i in range(1, n):
        d = math.hypot(pts[i][0] - p0[0], pts[i][1] - p0[1])
        if d > max_pair_d:
            max_pair_d = d
            split_i = i

    if split_i == 0:
        return pts

    part1 = rdp_open(pts[:split_i + 1])
    part2 = rdp_open(pts[split_i:] + [p0])
    res = part1[:-1] + part2[:-1]
    return res if len(res) >= 3 else pts

def chaikin_smooth(pts):
    if len(pts) < 3:
        return pts
    nxt = []
    m = len(pts)
    for i in range(m):
        p0 = pts[i]
        p1 = pts[(i + 1) % m]
        nxt.append((0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]))
        nxt.append((0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]))
    return nxt

def build_bezier_tangents(pts, tension=0.24):
    n = len(pts)
    in_t = []
    out_t = []
    for i in range(n):
        p_prev = pts[(i - 1) % n]
        p_curr = pts[i]
        p_next = pts[(i + 1) % n]

        d_prev = math.hypot(p_curr[0] - p_prev[0], p_curr[1] - p_prev[1])
        d_next = math.hypot(p_next[0] - p_curr[0], p_next[1] - p_curr[1])
        span = math.hypot(p_next[0] - p_prev[0], p_next[1] - p_prev[1])

        if span > 1e-4:
            ux = (p_next[0] - p_prev[0]) / span
            uy = (p_next[1] - p_prev[1]) / span
            len_in = min(span * tension, d_prev * 0.45)
            len_out = min(span * tension, d_next * 0.45)
            in_t.append([round(-ux * len_in, 1), round(-uy * len_in, 1)])
            out_t.append([round(ux * len_out, 1), round(uy * len_out, 1)])
        else:
            in_t.append([0, 0])
            out_t.append([0, 0])

    return in_t, out_t

def trace_pixel_contours(mask, gw, gh, cell_w, cell_h, off_x, off_y, smooth_mode=False, rdp_eps=0.95):
    edges = {}

    for y in range(gh):
        row = mask[y]
        row_up = mask[y - 1] if y > 0 else None
        row_dn = mask[y + 1] if y < gh - 1 else None
        for x in range(gw):
            if not row[x]:
                continue
            if row_up is None or not row_up[x]:
                edges.setdefault((x, y), []).append((x + 1, y))
            if x == gw - 1 or not row[x + 1]:
                edges.setdefault((x + 1, y), []).append((x + 1, y + 1))
            if row_dn is None or not row_dn[x]:
                edges.setdefault((x + 1, y + 1), []).append((x, y + 1))
            if x == 0 or not row[x - 1]:
                edges.setdefault((x, y + 1), []).append((x, y))

    polygons = []
    while edges:
        start = next(iter(edges))
        chain = [start]
        curr = start
        while True:
            nxt_list = edges.get(curr)
            if not nxt_list:
                break
            nxt = nxt_list.pop()
            if not nxt_list:
                del edges[curr]
            if nxt == start:
                break
            chain.append(nxt)
            curr = nxt
            if len(chain) > 30000:
                break

        # Отбрасываем микроскопические полигоны-шумы меньше 6 рёбер
        if len(chain) < 6:
            continue

        simplified = []
        n = len(chain)
        for i in range(n):
            prev_p = chain[(i - 1) % n]
            curr_p = chain[i]
            next_p = chain[(i + 1) % n]
            dx1, dy1 = curr_p[0] - prev_p[0], curr_p[1] - prev_p[1]
            dx2, dy2 = next_p[0] - curr_p[0], next_p[1] - curr_p[1]
            if dx1 * dy2 - dy1 * dx2 != 0:
                simplified.append(curr_p)

        if len(simplified) < 3:
            continue

        if smooth_mode:
            simplified = chaikin_smooth(simplified)
            simplified = simplify_rdp(simplified, eps=rdp_eps)

        coords = [
            [round(off_x + px * cell_w, 1), round(off_y + py * cell_h, 1)]
            for px, py in simplified
        ]
        if smooth_mode:
            in_t, out_t = build_bezier_tangents(coords, tension=0.24)
        else:
            in_t = [[0, 0]] * len(coords)
            out_t = [[0, 0]] * len(coords)

        polygons.append((coords, in_t, out_t))

    return polygons

def build_frame_shapes(mapped_grid, palette, gw, gh, cell_w, cell_h, off_x, off_y, smooth_mode=False, outline=False, rdp_eps=0.95):
    shapes = []

    if outline:
        sil_mask = [[1 if mapped_grid[y][x] is not None else 0 for x in range(gw)] for y in range(gh)]
        sil_polys = trace_pixel_contours(sil_mask, gw, gh, cell_w, cell_h, off_x, off_y, smooth_mode=smooth_mode, rdp_eps=rdp_eps)
        if sil_polys:
            stroke_w = round(max(cell_w, cell_h) * 0.75, 1)
            g_items = []
            for poly, in_t, out_t in sil_polys:
                g_items.append({
                    "ty": "sh",
                    "ks": {"a": 0, "k": {"c": True, "v": poly, "i": in_t, "o": out_t}}
                })
            g_items.append({
                "ty": "st",
                "c": {"a": 0, "k": [0.08, 0.08, 0.1, 1]},
                "o": {"a": 0, "k": 100},
                "w": {"a": 0, "k": stroke_w},
                "lc": 2,
                "lj": 2
            })
            g_items.append({
                "ty": "tr",
                "p": {"a": 0, "k": [0, 0]},
                "a": {"a": 0, "k": [0, 0]},
                "s": {"a": 0, "k": [100, 100]},
                "r": {"a": 0, "k": 0},
                "o": {"a": 0, "k": 100}
            })
            shapes.append({"ty": "gr", "it": g_items})

    area_map = {}
    for y in range(gh):
        for col in mapped_grid[y]:
            if col is not None:
                area_map[col] = area_map.get(col, 0) + 1

    color_areas = [(cnt, col) for col, cnt in area_map.items()]
    color_areas.sort(key=lambda item: item[0])

    # Без размывающих обводок на стыках: чистая векторная заливка 'fl' даёт максимально чёткую, резкую границу между цветами!
    for idx, (_, col) in enumerate(color_areas):
        is_largest_base = (idx == len(color_areas) - 1)
        if is_largest_base and len(color_areas) > 1:
            mask = [[1 if mapped_grid[y][x] is not None else 0 for x in range(gw)] for y in range(gh)]
        else:
            mask = [[1 if mapped_grid[y][x] == col else 0 for x in range(gw)] for y in range(gh)]

        polys = trace_pixel_contours(mask, gw, gh, cell_w, cell_h, off_x, off_y, smooth_mode=smooth_mode, rdp_eps=rdp_eps)
        if not polys:
            continue

        g_items = []
        for poly, in_t, out_t in polys:
            g_items.append({
                "ty": "sh",
                "ks": {"a": 0, "k": {"c": True, "v": poly, "i": in_t, "o": out_t}}
            })

        r, g, b = col
        col_norm = [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]

        g_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": col_norm},
            "o": {"a": 0, "k": 100},
            "r": 1
        })
        g_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100}
        })
        shapes.append({"ty": "gr", "it": g_items})

    return shapes

# ==========================================
# 5. ПОЛНОЕ УДАЛЕНИЕ ФОНА И АВТО-ОБРЕЗКА
# ==========================================
def detect_solid_bg_color(rgba_img):
    w, h = rgba_img.size
    if w < 2 or h < 2:
        return None
    px = rgba_img.load()
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    if any(c[3] < 240 for c in corners):
        return None
    base = corners[0][:3]
    for c in corners[1:]:
        if abs(c[0] - base[0]) + abs(c[1] - base[1]) + abs(c[2] - base[2]) > 35:
            return None
    return base

def strip_solid_background(frames, bg_rgb, tol=48):
    cleaned = []
    br, bg, bb = bg_rgb
    for fr in frames:
        w, h = fr.size
        out = fr.copy()
        px = out.load()
        visited = [[False] * w for _ in range(h)]
        stack = []
        for x in range(w):
            stack.append((x, 0))
            stack.append((x, h - 1))
        for y in range(h):
            stack.append((0, y))
            stack.append((w - 1, y))

        while stack:
            cx, cy = stack.pop()
            if cx < 0 or cx >= w or cy < 0 or cy >= h or visited[cy][cx]:
                continue
            visited[cy][cx] = True
            r, g, b, a = px[cx, cy]
            if a == 0 or (abs(r - br) + abs(g - bg) + abs(b - bb) <= tol):
                px[cx, cy] = (r, g, b, 0)
                stack.append((cx + 1, cy))
                stack.append((cx - 1, cy))
                stack.append((cx, cy + 1))
                stack.append((cx, cy - 1))
        cleaned.append(out)
    return cleaned

def compute_motion_union_bbox(raw_frames, alpha_cutoff=185):
    union_bbox = None
    for fr in raw_frames:
        alpha = fr.getchannel("A").point(lambda a: 255 if a > alpha_cutoff else 0)
        bb = alpha.getbbox()
        if bb:
            if union_bbox is None:
                union_bbox = bb
            else:
                union_bbox = (
                    min(union_bbox[0], bb[0]),
                    min(union_bbox[1], bb[1]),
                    max(union_bbox[2], bb[2]),
                    max(union_bbox[3], bb[3]),
                )
    return union_bbox

def trim_empty_grid_borders(mapped_grids):
    if not mapped_grids or not mapped_grids[0]:
        return mapped_grids
    gh = len(mapped_grids[0])
    gw = len(mapped_grids[0][0])

    min_x, min_y = gw, gh
    max_x, max_y = -1, -1

    for grid in mapped_grids:
        for y in range(gh):
            for x in range(gw):
                if grid[y][x] is not None:
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y

    if max_x < min_x or max_y < min_y:
        return mapped_grids

    if min_x == 0 and min_y == 0 and max_x == gw - 1 and max_y == gh - 1:
        return mapped_grids

    trimmed = []
    for grid in mapped_grids:
        new_g = [row[min_x:max_x + 1] for row in grid[min_y:max_y + 1]]
        trimmed.append(new_g)
    return trimmed

def extract_frames_universal(file_bytes, orig_name="anim.gif"):
    raw_frames = []
    durations_ms = []

    try:
        im = Image.open(io.BytesIO(file_bytes))
        for frame in ImageSequence.Iterator(im):
            rgba = frame.convert("RGBA")
            raw_frames.append(rgba)
            dur = frame.info.get("duration", 100)
            if not dur or dur < 20:
                dur = 100
            durations_ms.append(dur)
        if raw_frames:
            return raw_frames, durations_ms
    except Exception:
        pass

    if not HAS_IMAGEIO:
        raise ValueError(
            "Telegram сжал крупный GIF в видео (MP4). Добавьте 'imageio[ffmpeg]' в requirements.txt на Render."
        )

    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in (".mp4", ".webm", ".mov", ".avi", ".mkv"):
        ext = ".mp4"

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        try:
            props = iio.improps(tmp_path)
            fps_val = getattr(props, "fps", None)
        except Exception:
            fps_val = None

        if not fps_val or fps_val <= 0 or fps_val > 120:
            fps_val = 24.0
        frame_dur = max(25, int(round(1000.0 / fps_val)))

        for idx, frame_arr in enumerate(iio.imiter(tmp_path)):
            if idx >= 180:
                break
            pil_img = Image.fromarray(frame_arr).convert("RGBA")
            if max(pil_img.size) > 512:
                pil_img.thumbnail((512, 512), Image.Resampling.BILINEAR)
            raw_frames.append(pil_img)
            durations_ms.append(frame_dur)

    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    if not raw_frames:
        raise ValueError("Не удалось извлечь кадры из файла")

    return raw_frames, durations_ms

def _render_tgs_from_raw(raw_frames, durations_ms, grid_size, mode, outline, max_frames=24, max_colors=None, hd=False, rdp_eps=0.95):
    frames = list(raw_frames)
    durs = list(durations_ms)

    if len(frames) > max_frames:
        step = len(frames) / float(max_frames)
        sampled_frames = []
        sampled_durs = []
        for i in range(max_frames):
            idx = int(i * step)
            sampled_frames.append(frames[idx])
            sampled_durs.append(int(durs[idx] * step))
        frames = sampled_frames
        durs = sampled_durs

    alpha_extrema = frames[0].getchannel("A").getextrema()
    if alpha_extrema == (255, 255):
        bg_col = detect_solid_bg_color(frames[0])
        if bg_col is not None:
            frames = strip_solid_background(frames, bg_col, tol=48)

    # Высокий порог прозрачности отсекает полупрозрачный ореол и лишние следы фона за краем предмета
    union_bbox = compute_motion_union_bbox(frames, alpha_cutoff=195)
    if union_bbox:
        frames = [fr.crop(union_bbox) for fr in frames]

    w, h = frames[0].size
    if w == 0 or h == 0:
        raise ValueError("Пустое изображение")

    if w >= h:
        gw = grid_size
        gh = max(4, int(round(grid_size * (h / w))))
    else:
        gh = grid_size
        gw = max(4, int(round(grid_size * (w / h))))

    if hd:
        resample_filter = Image.Resampling.BILINEAR
        alpha_thresh = 195
        min_dist_sq = 2500
        smooth_mode = True
    else:
        resample_filter = Image.Resampling.BILINEAR if mode == "soft" else Image.Resampling.NEAREST
        alpha_thresh = 165 if mode == "sharp" else 145
        min_dist_sq = 900
        smooth_mode = (mode == "soft")

    cleaned_grids = []
    for fr in frames:
        small = fr.resize((gw, gh), resample_filter)
        raw_bytes = small.tobytes()
        grid = [[None] * gw for _ in range(gh)]
        for y in range(gh):
            row_off = y * gw * 4
            out_row = grid[y]
            for x in range(gw):
                p_off = row_off + x * 4
                a = raw_bytes[p_off + 3]
                if a >= alpha_thresh:
                    out_row[x] = (raw_bytes[p_off], raw_bytes[p_off + 1], raw_bytes[p_off + 2], a)
        if hd:
            cleaned_grids.append(grid)
        else:
            cleaned_grids.append(suppress_chromatic_aberration(grid, gw, gh, mode=mode))

    if max_colors is None:
        max_colors = 12 if hd else (12 if mode == "soft" else (16 if mode == "ref" else 20))

    palette = build_clean_palette(
        cleaned_grids,
        max_colors=max_colors,
        min_dist_sq=min_dist_sq
    )
    if not palette:
        raise ValueError("Не найдены непрозрачные пиксели")

    mapped_grids = [map_grid_to_palette(g, palette) for g in cleaned_grids]
    if hd:
        mapped_grids = [sharpen_and_smooth_boundaries(g, passes=2) for g in mapped_grids]

    mapped_grids = trim_empty_grid_borders(mapped_grids)
    gh = len(mapped_grids[0])
    gw = len(mapped_grids[0][0])

    stroke_pad = (512.0 / max(gw, gh)) * 0.8 if outline else 0.0
    target_box = 512.0 - stroke_pad
    cell_size = min(target_box / gw, target_box / gh)

    final_w = gw * cell_size
    final_h = gh * cell_size
    off_x = (512.0 - final_w) / 2.0
    off_y = (512.0 - final_h) / 2.0

    fps = 30
    total_sec = sum(durs) / 1000.0
    if total_sec > 2.95:
        scale_t = 2.95 / total_sec
        durs = [max(33, int(round(d * scale_t))) for d in durs]
        total_sec = sum(durs) / 1000.0

    total_frames = max(1, int(round(total_sec * fps)))

    layers = []
    curr_f = 0
    num_f = len(mapped_grids)

    for idx, mgrid in enumerate(mapped_grids):
        if idx == num_f - 1:
            end_f = total_frames
        else:
            dur_f = max(1, int(round((durs[idx] / 1000.0) * fps)))
            end_f = min(total_frames, curr_f + dur_f)
        if end_f <= curr_f:
            end_f = curr_f + 1
            if end_f > total_frames:
                total_frames = end_f

        shapes = build_frame_shapes(
            mgrid, palette, gw, gh, cell_size, cell_size, off_x, off_y,
            smooth_mode=smooth_mode, outline=outline, rdp_eps=rdp_eps
        )

        layers.append({
            "ddd": 0,
            "ind": idx + 1,
            "ty": 4,
            "nm": f"f_{idx}",
            "sr": 1,
            "ks": {
                "o": {"a": 0, "k": 100},
                "r": {"a": 0, "k": 0},
                "p": {"a": 0, "k": [256, 256]},
                "a": {"a": 0, "k": [256, 256]},
                "s": {"a": 0, "k": [100, 100]}
            },
            "ao": 0,
            "shapes": shapes,
            "ip": curr_f,
            "op": end_f,
            "st": curr_f,
            "bm": 0
        })
        curr_f = end_f

    lottie = {
        "tgs": 1,
        "v": "5.7.4",
        "fr": fps,
        "ip": 0,
        "op": total_frames,
        "w": 512,
        "h": 512,
        "nm": "tgs_anim",
        "ddd": 0,
        "assets": [],
        "layers": layers
    }

    raw_json = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
    tgs_bytes = gzip.compress(raw_json, compresslevel=9)

    meta = {
        "grid": f"HD ({gw}x{gh})" if hd else f"{gw}x{gh}",
        "frames": num_f,
        "sec": round(total_frames / fps, 1),
        "kb": round(len(tgs_bytes) / 1024.0, 1)
    }
    return tgs_bytes, meta

def convert_gif_to_tgs(file_bytes, grid_size=24, mode="ref", outline=False, orig_name="anim.gif", hd=True):
    raw_frames, durations_ms = extract_frames_universal(file_bytes, orig_name=orig_name)
    MAX_TGS_BYTES = 63500

    if hd:
        # Высокое разрешение сетки 120px + плавная кривая Безье и строгий лимит 64 КБ
        hd_steps = [
            (18, 12, 120, 0.95, True),
            (15, 11, 104, 1.05, True),
            (12, 10, 88,  1.15, False),
            (10, 9,  74,  1.25, False),
            (8,  8,  60,  1.35, False),
            (6,  7,  48,  1.45, False),
            (5,  6,  38,  1.55, False),
        ]
        tgs_bytes = None
        meta = None
        for mf, mc, gs, eps, keep_out in hd_steps:
            tgs_bytes, meta = _render_tgs_from_raw(
                raw_frames, durations_ms,
                grid_size=gs,
                mode=mode,
                outline=(outline and keep_out),
                max_frames=mf,
                max_colors=mc,
                hd=True,
                rdp_eps=eps
            )
            if len(tgs_bytes) <= MAX_TGS_BYTES:
                return tgs_bytes, meta

        return tgs_bytes, meta

    tgs_bytes, meta = _render_tgs_from_raw(
        raw_frames, durations_ms, grid_size=grid_size, mode=mode, outline=outline, max_frames=24, hd=False, rdp_eps=0.35
    )

    if len(tgs_bytes) > MAX_TGS_BYTES:
        fallback_steps = [
            (18, 14, grid_size, False),
            (14, 12, min(grid_size, 24), False),
            (10, 10, min(grid_size, 20), False),
            (8,  8,  18, False),
            (6,  6,  16, False),
        ]
        for mf, mc, gs, sm_out in fallback_steps:
            tgs_bytes, meta = _render_tgs_from_raw(
                raw_frames, durations_ms,
                grid_size=gs,
                mode=("ref" if mode == "soft" else mode),
                outline=(outline and sm_out),
                max_frames=mf,
                max_colors=mc,
                hd=False,
                rdp_eps=0.35
            )
            if len(tgs_bytes) <= MAX_TGS_BYTES:
                break

    return tgs_bytes, meta

# ==========================================
# 6. КЛАВИАТУРА НАСТРОЕК
# ==========================================
def build_settings_keyboard(state):
    g = state["grid"]
    m = state["mode"]
    out = state["outline"]
    hd = state.get("hd", True)

    row_hd = [
        {
            "text": "✅ ✨ HD TGS (гладкий вектор)" if hd else "✨ HD TGS (без пикселизации)",
            "callback_data": f"cfg:hd:{0 if hd else 1}"
        }
    ]
    row_grid = [
        {"text": f"{'✅ ' if (not hd and g == 20) else ''}20x20", "callback_data": "cfg:grid:20"},
        {"text": f"{'✅ ' if (not hd and g == 24) else ''}24x24", "callback_data": "cfg:grid:24"},
        {"text": f"{'✅ ' if (not hd and g == 28) else ''}28x28", "callback_data": "cfg:grid:28"},
        {"text": f"{'✅ ' if (not hd and g == 32) else ''}32x32", "callback_data": "cfg:grid:32"},
    ]
    row_mode = [
        {"text": f"{'✅ ' if (not hd and m == 'soft') else ''}Мягче", "callback_data": "cfg:mode:soft"},
        {"text": f"{'✅ ' if (not hd and m == 'ref') else ''}Эталон деталей", "callback_data": "cfg:mode:ref"},
        {"text": f"{'✅ ' if (not hd and m == 'sharp') else ''}Чётче лицо", "callback_data": "cfg:mode:sharp"},
    ]
    row_outline = [
        {
            "text": "✅ Обводка" if out else "Без обводки",
            "callback_data": f"cfg:outline:{0 if out else 1}"
        }
    ]
    return {"inline_keyboard": [row_hd, row_grid, row_mode, row_outline]}

# ==========================================
# 7. ПАКЕТНАЯ ОБРАБОТКА ZIP-АРХИВА
# ==========================================
def process_zip_archive(chat_id, uid, zip_bytes, zip_filename):
    state = get_user_state(uid)
    status_msg = safe_tg_request("sendMessage", {
        "chat_id": chat_id,
        "text": "📦 Распаковываю ZIP-архив и конвертирую файлы в .TGS..."
    })
    status_mid = status_msg["result"]["message_id"]

    supported_ext = (".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm")
    converted_files = []
    errors = []

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin:
        entries = [
            info for info in zin.infolist()
            if not info.is_dir()
            and not os.path.basename(info.filename).startswith(".")
            and "__MACOSX" not in info.filename
            and info.filename.lower().endswith(supported_ext)
        ]

        if not entries:
            safe_tg_request("editMessageText", {
                "chat_id": chat_id,
                "message_id": status_mid,
                "text": "⚠️ В архиве не найдено подходящих изображений (GIF, PNG, WEBP, JPG, MP4)."
            })
            return

        total = len(entries)
        for idx, info in enumerate(entries, 1):
            base_name = os.path.splitext(os.path.basename(info.filename))[0]
            try:
                raw_item = zin.read(info.filename)
                tgs_data, _ = convert_gif_to_tgs(
                    raw_item,
                    grid_size=state["grid"],
                    mode=state["mode"],
                    outline=state["outline"],
                    orig_name=info.filename,
                    hd=state.get("hd", True)
                )
                converted_files.append((f"{base_name}.tgs", tgs_data))
            except Exception as e:
                errors.append(f"{os.path.basename(info.filename)}: {e}")

            if idx % 10 == 0 or idx == total:
                try:
                    safe_tg_request("editMessageText", {
                        "chat_id": chat_id,
                        "message_id": status_mid,
                        "text": f"⚙️ Обработано {idx} из {total} файлов..."
                    })
                except Exception:
                    pass

    if not converted_files:
        err_preview = "; ".join(errors[:5])
        safe_tg_request("editMessageText", {
            "chat_id": chat_id,
            "message_id": status_mid,
            "text": f"❌ Не удалось конвертировать ни один файл.\nОшибки: {err_preview}"
        })
        return

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        used_names = set()
        for fname, fbytes in converted_files:
            unique_name = fname
            counter = 2
            while unique_name in used_names:
                stem, ext = os.path.splitext(fname)
                unique_name = f"{stem}_{counter}{ext}"
                counter += 1
            used_names.add(unique_name)
            zout.writestr(unique_name, fbytes)

    out_zip_bytes = out_buf.getvalue()
    out_zip_name = f"{os.path.splitext(zip_filename)[0]}_tgs.zip"

    mode_label = "HD TGS (гладкий)" if state.get("hd", True) else f"Сетка {state['grid']}x{state['grid']}"
    out_label = "ВКЛ" if state["outline"] else "ВЫКЛ"
    caption = (
        f"✅ Готово! Сконвертировано: {len(converted_files)} из {len(entries)} файлов.\n"
        f"📐 Режим: {mode_label} | Обводка: {out_label}"
    )
    if errors:
        caption += f"\n⚠️ Пропущено с ошибкой: {len(errors)}"

    safe_tg_request(
        "sendDocument",
        data={"chat_id": chat_id, "caption": caption},
        files={"document": (out_zip_name, out_zip_bytes, "application/zip")}
    )
    try:
        safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
    except Exception:
        pass

# ==========================================
# 8. ОБРАБОТКА ОДИНОЧНЫХ ФАЙЛОВ В ОТДЕЛЬНОМ ПОТОКЕ
# ==========================================
def send_single_tgs_result(chat_id, uid, file_bytes, orig_name="sticker.gif"):
    try:
        state = get_user_state(uid)
        if len(file_bytes) <= 4 * 1024 * 1024:
            state["last_gif"] = file_bytes
            state["last_name"] = orig_name

        tgs_bytes, meta = convert_gif_to_tgs(
            file_bytes,
            grid_size=state["grid"],
            mode=state["mode"],
            outline=state["outline"],
            orig_name=orig_name,
            hd=state.get("hd", True)
        )

        safe_tg_request(
            "sendSticker",
            data={"chat_id": chat_id},
            files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")}
        )
        safe_tg_request("sendMessage", {
            "chat_id": chat_id,
            "text": f"Готово! Режим: {meta['grid']} | {meta['frames']} кадр. ({meta['sec']} сек) | {meta['kb']} КБ",
            "reply_markup": build_settings_keyboard(state)
        })
    except Exception as e:
        print(f"[ConvertError] {orig_name}: {e}", flush=True)
        try:
            safe_tg_request("sendMessage", {
                "chat_id": chat_id,
                "text": f"❌ Ошибка обработки ({orig_name}): {e}"
            })
        except Exception:
            pass

def handle_incoming_file(chat_id, uid, file_id, file_name, is_zip, file_size=0):
    with WORKER_SEMAPHORE:
        status_mid = None
        try:
            if file_size and file_size > 20 * 1024 * 1024:
                safe_tg_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": "⚠️ Файл больше 20 МБ — Telegram Bot API не даёт скачивать такие крупные файлы. Сожмите GIF или отправьте в архиве поменьше."
                })
                return

            if not is_zip and file_size and file_size > 300 * 1024:
                st = safe_tg_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": "⏳ Обрабатываю крупный файл, секунду..."
                })
                status_mid = st["result"]["message_id"]

            raw_bytes, _ = download_tg_file(file_id)
            if is_zip:
                process_zip_archive(chat_id, uid, raw_bytes, file_name)
            else:
                send_single_tgs_result(chat_id, uid, raw_bytes, file_name)
        except Exception as e:
            print(f"[DownloadError] {file_name}: {e}", flush=True)
            try:
                safe_tg_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"❌ Ошибка загрузки файла ({file_name}): {e}"
                })
            except Exception:
                pass
        finally:
            if status_mid:
                try:
                    safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
                except Exception:
                    pass

# ==========================================
# 9. ОСНОВНОЙ ЦИКЛ ПОЛЛИНГА
# ==========================================
def extract_media_from_message(msg):
    file_id = None
    file_name = "sticker.gif"
    file_size = 0
    is_zip = False

    if "animation" in msg:
        anim = msg["animation"]
        file_id = anim["file_id"]
        file_name = anim.get("file_name") or "anim.mp4"
        file_size = anim.get("file_size", 0)
    elif "document" in msg:
        doc = msg["document"]
        mime = (doc.get("mime_type") or "").lower()
        fname = doc.get("file_name") or "file"
        file_size = doc.get("file_size", 0)
        if fname.lower().endswith(".zip") or "zip" in mime:
            file_id = doc["file_id"]
            file_name = fname
            is_zip = True
        elif (
            mime.startswith("image/")
            or mime.startswith("video/")
            or fname.lower().endswith((".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm", ".mov"))
        ):
            file_id = doc["file_id"]
            file_name = fname
    elif "video" in msg:
        vid = msg["video"]
        file_id = vid["file_id"]
        file_name = vid.get("file_name") or "video.mp4"
        file_size = vid.get("file_size", 0)
    elif "video_note" in msg:
        vn = msg["video_note"]
        file_id = vn["file_id"]
        file_name = "videonote.mp4"
        file_size = vn.get("file_size", 0)
    elif "photo" in msg:
        ph = msg["photo"][-1]
        file_id = ph["file_id"]
        file_name = "photo.png"
        file_size = ph.get("file_size", 0)
    elif "sticker" in msg:
        stk = msg["sticker"]
        if not stk.get("is_animated") and not stk.get("is_video"):
            file_id = stk["file_id"]
            file_name = "sticker.webp"
            file_size = stk.get("file_size", 0)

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

    print("Bot started successfully!", flush=True)
    offset = 0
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
                    text = msg.get("text", "")

                    if text.startswith("/start"):
                        start_text = (
                            "👋 Отправьте мне любые GIF (мелкие и крупные), MP4, PNG/WEBP или целый <b>.ZIP-архив</b> — "
                            "я превращу их в плавные векторные <b>.TGS</b> стикеры.\n\n"
                            "✨ По умолчанию включён <b>HD TGS</b> (гладкий вектор без пикселизации). При необходимости можно переключить на пиксельную сетку ниже:"
                        )
                        safe_tg_request("sendMessage", {
                            "chat_id": chat_id,
                            "text": start_text,
                            "parse_mode": "HTML",
                            "reply_markup": build_settings_keyboard(state)
                        })
                        continue

                    file_id, file_name, file_size, is_zip = extract_media_from_message(msg)

                    if file_id:
                        threading.Thread(
                            target=handle_incoming_file,
                            args=(chat_id, uid, file_id, file_name, is_zip, file_size),
                            daemon=True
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
                        safe_tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "⛔ Нет доступа", "show_alert": True})
                        continue

                    if data.startswith("cfg:"):
                        _, param, val = data.split(":", 2)
                        state = get_user_state(uid)

                        if param == "hd":
                            state["hd"] = (val == "1")
                        elif param == "grid":
                            state["grid"] = int(val)
                            state["hd"] = False
                        elif param == "mode":
                            state["mode"] = val
                            state["hd"] = False
                        elif param == "outline":
                            state["outline"] = (val == "1")

                        safe_tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "🔄 Пересобираю..."})

                        try:
                            safe_tg_request("editMessageReplyMarkup", {
                                "chat_id": chat_id,
                                "message_id": msg_id,
                                "reply_markup": build_settings_keyboard(state)
                            })
                        except Exception:
                            pass

                        if state.get("last_gif"):
                            threading.Thread(
                                target=send_single_tgs_result,
                                args=(chat_id, uid, state["last_gif"], state["last_name"]),
                                daemon=True
                            ).start()

        except Exception as e:
            err_str = str(e)
            print("Loop error:", err_str, flush=True)
            if "409" in err_str:
                time.sleep(10)
            else:
                time.sleep(2)

if __name__ == "__main__":
    run_bot()
