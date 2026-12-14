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
from PIL import Image, ImageSequence

try:
    import imageio.v3 as iio
    HAS_IMAGEIO = True
except Exception:
    HAS_IMAGEIO = False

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
# УДАЛЕНИЕ ФОНА ТОЛЬКО ПО РЕАЛЬНЫМ КОМПОНЕНТАМ ФОНА (БЕЗ СЪЕДАНИЯ ПЕРСОНАЖА!)
# ==========================================
def detect_and_strip_outer_bg(frames, tol=28):
    """
    Находит цвет фона только по реальным краям кадра, если фон однотонный (например, чёрный/белый квадрат вокруг кота).
    НЕ трогает цвета персонажа, даже если у персонажа чёрный нос/глаза/контур!
    """
    if not frames:
        return frames

    # Проверяем, есть ли уже реальная прозрачность
    alpha_ext = frames[0].getchannel("A").getextrema()
    if alpha_ext[0] < 200:
        return frames

    w, h = frames[0].size
    if w < 4 or h < 4:
        return frames

    px0 = frames[0].load()
    border_samples = []
    for x in range(0, w, max(1, w // 16)):
        border_samples.append(px0[x, 0][:3])
        border_samples.append(px0[x, h - 1][:3])
    for y in range(0, h, max(1, h // 16)):
        border_samples.append(px0[0, y][:3])
        border_samples.append(px0[w - 1, y][:3])

    # Ищем доминирующий цвет на внешней рамке (должен занимать >= 60% периметра)
    bins = {}
    sums = {}
    for r, g, b in border_samples:
        k = (r >> 4, g >> 4, b >> 4)
        bins[k] = bins.get(k, 0) + 1
        sr, sg, sb = sums.get(k, (0, 0, 0))
        sums[k] = (sr + r, sg + g, sb + b)

    best_k, best_cnt = max(bins.items(), key=lambda it: it[1])
    if best_cnt < len(border_samples) * 0.55:
        return frames

    sr, sg, sb = sums[best_k]
    br, bg, bb = int(round(sr / best_cnt)), int(round(sg / best_cnt)), int(round(sb / best_cnt))

    cleaned = []
    for fr in frames:
        fw, fh = fr.size
        out = fr.copy()
        px = out.load()
        visited = [[False] * fw for _ in range(fh)]
        stack = []

        for x in range(fw):
            for y in (0, fh - 1):
                r, g, b, a = px[x, y]
                if a == 0 or (abs(r - br) + abs(g - bg) + abs(b - bb) <= tol):
                    visited[y][x] = True
                    px[x, y] = (r, g, b, 0)
                    stack.append((x, y))
        for y in range(fh):
            for x in (0, fw - 1):
                if not visited[y][x]:
                    r, g, b, a = px[x, y]
                    if a == 0 or (abs(r - br) + abs(g - bg) + abs(b - bb) <= tol):
                        visited[y][x] = True
                        px[x, y] = (r, g, b, 0)
                        stack.append((x, y))

        while stack:
            cx, cy = stack.pop()
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < fw and 0 <= ny < fh and not visited[ny][nx]:
                    visited[ny][nx] = True
                    r, g, b, a = px[nx, ny]
                    if a == 0 or (abs(r - br) + abs(g - bg) + abs(b - bb) <= tol):
                        px[nx, ny] = (r, g, b, 0)
                        stack.append((nx, ny))

        cleaned.append(out)
    return cleaned

def compute_motion_union_bbox(raw_frames, alpha_cutoff=90):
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
                    max(union_bbox[3], bb[3])
                )
    return union_bbox

# ==========================================
# ПАЛИТРА И ОЧИСТКА КАДРА (БЕЗ УНИЧТОЖЕНИЯ КОНТУРОВ И ЧАСТЕЙ ТЕЛА)
# ==========================================
def build_exact_palette(frames_grids, max_colors=18, min_dist_sq=650):
    bin_counts = {}
    bin_sums = {}
    step = 2 if len(frames_grids) > 18 else 1

    for grid in frames_grids[::step]:
        for row in grid:
            for cell in row:
                if cell is None:
                    continue
                r, g, b, _ = cell
                key = (r >> 3, g >> 3, b >> 3)
                bin_counts[key] = bin_counts.get(key, 0) + 1
                if key in bin_sums:
                    sr, sg, sb = bin_sums[key]
                    bin_sums[key] = (sr + r, sg + g, sb + b)
                else:
                    bin_sums[key] = (r, g, b)

    if not bin_counts:
        return []

    clusters = []
    for key, cnt in bin_counts.items():
        sr, sg, sb = bin_sums[key]
        avg_col = (int(round(sr / cnt)), int(round(sg / cnt)), int(round(sb / cnt)))
        mx, mn = max(avg_col), min(avg_col)
        sat = (mx - mn) / 255.0
        lum = (avg_col[0] + avg_col[1] + avg_col[2]) / 3.0

        dark_bonus = 20.0 if lum < 75 else (6.0 if lum < 120 else 0.0)
        sat_bonus = sat * 14.0
        score = cnt * (1.0 + dark_bonus + sat_bonus)
        clusters.append((score, cnt, avg_col))

    clusters.sort(key=lambda it: it[0], reverse=True)

    palette = []
    for _, _, col in clusters:
        if len(palette) >= max_colors:
            break
        if any((col[0] - p[0]) ** 2 + (col[1] - p[1]) ** 2 + (col[2] - p[2]) ** 2 < min_dist_sq for p in palette):
            continue
        if col[0] < 45 and col[1] < 45 and col[2] < 45:
            col = (0, 0, 0)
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

def downsample_preserving_dark_lines(rgba_img, gw, gh, alpha_thresh=110):
    src_w, src_h = rgba_img.size
    if src_w == gw and src_h == gh:
        raw = rgba_img.tobytes()
        grid = [[None] * gw for _ in range(gh)]
        for y in range(gh):
            roff = y * gw * 4
            for x in range(gw):
                poff = roff + x * 4
                if raw[poff + 3] >= alpha_thresh:
                    grid[y][x] = (raw[poff], raw[poff + 1], raw[poff + 2], raw[poff + 3])
        return grid

    raw = rgba_img.tobytes()
    grid = [[None] * gw for _ in range(gh)]
    scale_x = src_w / float(gw)
    scale_y = src_h / float(gh)

    for gy in range(gh):
        y0 = int(gy * scale_y)
        y1 = max(y0 + 1, min(src_h, int((gy + 1) * scale_y)))
        cy = min(src_h - 1, (y0 + y1) // 2)
        out_row = grid[gy]

        for gx in range(gw):
            x0 = int(gx * scale_x)
            x1 = max(x0 + 1, min(src_w, int((gx + 1) * scale_x)))
            cx = min(src_w - 1, (x0 + x1) // 2)

            opaque_cnt = 0
            total_cnt = 0
            darkest_lum = 999
            darkest_px = None

            for sy in range(y0, y1):
                roff = sy * src_w * 4
                for sx in range(x0, x1):
                    total_cnt += 1
                    poff = roff + sx * 4
                    a = raw[poff + 3]
                    if a >= alpha_thresh:
                        opaque_cnt += 1
                        r, g, b = raw[poff], raw[poff + 1], raw[poff + 2]
                        lum = r + g + b
                        if lum < darkest_lum:
                            darkest_lum = lum
                            darkest_px = (r, g, b, a)

            if opaque_cnt == 0 or (opaque_cnt * 3 < total_cnt and darkest_lum > 240):
                continue

            if darkest_px is not None and darkest_lum < 255:
                out_row[gx] = darkest_px
            else:
                c_off = (cy * src_w + cx) * 4
                ca = raw[c_off + 3]
                if ca >= alpha_thresh:
                    out_row[gx] = (raw[c_off], raw[c_off + 1], raw[c_off + 2], ca)
                elif darkest_px is not None:
                    out_row[gx] = darkest_px

    return grid

def fill_internal_holes_and_clean_edges(grid):
    gh = len(grid)
    gw = len(grid[0])
    cur = [row[:] for row in grid]

    ext_bg = [[False] * gw for _ in range(gh)]
    stack = []
    for x in range(gw):
        if cur[0][x] is None:
            ext_bg[0][x] = True
            stack.append((x, 0))
        if cur[gh - 1][x] is None:
            ext_bg[gh - 1][x] = True
            stack.append((x, gh - 1))
    for y in range(gh):
        if cur[y][0] is None:
            ext_bg[y][0] = True
            stack.append((0, y))
        if cur[y][gw - 1] is None:
            ext_bg[y][gw - 1] = True
            stack.append((gw - 1, y))

    while stack:
        cx, cy = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < gw and 0 <= ny < gh and not ext_bg[ny][nx] and cur[ny][nx] is None:
                ext_bg[ny][nx] = True
                stack.append((nx, ny))

    holes = [(x, y) for y in range(gh) for x in range(gw) if cur[y][x] is None and not ext_bg[y][x]]
    for _ in range(15):
        if not holes:
            break
        rem = []
        for x, y in holes:
            counts = {}
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < gw and 0 <= ny < gh and cur[ny][nx] is not None:
                    c = cur[ny][nx]
                    counts[c] = counts.get(c, 0) + 1
            if counts:
                cur[y][x] = max(counts.items(), key=lambda it: it[1])[0]
            else:
                rem.append((x, y))
        holes = rem

    for y in range(gh - 1):
        for x in range(gw - 1):
            c00 = cur[y][x]
            c11 = cur[y + 1][x + 1]
            c10 = cur[y][x + 1]
            c01 = cur[y + 1][x]
            if c00 is not None and c00 == c11 and (c00[0] + c00[1] + c00[2]) < 210:
                if c10 is not None and c10 != c00 and c01 is not None and c01 != c00:
                    cur[y][x + 1] = c00
            elif c10 is not None and c10 == c01 and (c10[0] + c10[1] + c10[2]) < 210:
                if c00 is not None and c00 != c10 and c11 is not None and c11 != c10:
                    cur[y][x] = c10

    visited = [[False] * gw for _ in range(gh)]
    for y in range(gh):
        for x in range(gw):
            if cur[y][x] is not None and not visited[y][x]:
                comp = []
                st = [(x, y)]
                visited[y][x] = True
                while st:
                    cx, cy = st.pop()
                    comp.append((cx, cy))
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, 1), (1, -1), (-1, -1)):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < gw and 0 <= ny < gh and not visited[ny][nx] and cur[ny][nx] is not None:
                            visited[ny][nx] = True
                            st.append((nx, ny))
                if len(comp) < 3:
                    for cx, cy in comp:
                        cur[cy][cx] = None

    return cur

# ==========================================
# ГЛАДКАЯ ВЕКТОРИЗАЦИЯ (МОРЧ-СКВЕРС + ЧАЙКИН + БЕЗЬЕ)
# ==========================================
def simplify_rdp(pts, eps):
    if len(pts) < 4:
        return pts

    def perp_dist(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        if dx == 0 and dy == 0:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)))
        return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))

    def rdp_open(seq):
        if len(seq) <= 2:
            return seq
        max_d, idx, a, b = -1.0, 0, seq[0], seq[-1]
        for i in range(1, len(seq) - 1):
            d = perp_dist(seq[i], a, b)
            if d > max_d:
                max_d, idx = d, i
        if max_d > eps:
            return rdp_open(seq[:idx + 1])[:-1] + rdp_open(seq[idx:])
        return [a, b]

    max_pair_d, split_i, p0 = -1.0, 0, pts[0]
    for i in range(1, len(pts)):
        d = math.hypot(pts[i][0] - p0[0], pts[i][1] - p0[1])
        if d > max_pair_d:
            max_pair_d, split_i = d, i

    if split_i == 0:
        return pts
    res = rdp_open(pts[:split_i + 1])[:-1] + rdp_open(pts[split_i:] + [p0])[:-1]
    return res if len(res) >= 3 else pts

def chaikin_smooth(pts):
    if len(pts) < 3:
        return pts
    nxt = []
    m = len(pts)
    for i in range(m):
        p0, p1 = pts[i], pts[(i + 1) % m]
        nxt.append((0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]))
        nxt.append((0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]))
    return nxt

def build_bezier_tangents(pts, tension=0.25):
    n = len(pts)
    in_t, out_t = [], []
    for i in range(n):
        p_prev, p_curr, p_next = pts[(i - 1) % n], pts[i], pts[(i + 1) % n]
        d_prev = math.hypot(p_curr[0] - p_prev[0], p_curr[1] - p_prev[1])
        d_next = math.hypot(p_next[0] - p_curr[0], p_next[1] - p_curr[1])
        span = math.hypot(p_next[0] - p_prev[0], p_next[1] - p_prev[1])
        if span > 1e-4:
            ux, uy = (p_next[0] - p_prev[0]) / span, (p_next[1] - p_prev[1]) / span
            len_in, len_out = min(span * tension, d_prev * 0.45), min(span * tension, d_next * 0.45)
            in_t.append([-ux * len_in, -uy * len_in])
            out_t.append([ux * len_out, uy * len_out])
        else:
            in_t.append([0.0, 0.0])
            out_t.append([0.0, 0.0])
    return in_t, out_t

def trace_pixel_contours(mask, gw, gh, smooth_mode=False, rdp_eps=0.42):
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
        chain, curr = [start], start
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
            if len(chain) > 40000:
                break

        if len(chain) < 4:
            continue

        simplified = []
        n = len(chain)
        for i in range(n):
            prev_p, curr_p, next_p = chain[(i - 1) % n], chain[i], chain[(i + 1) % n]
            if (curr_p[0] - prev_p[0]) * (next_p[1] - curr_p[1]) - (curr_p[1] - prev_p[1]) * (next_p[0] - curr_p[0]) != 0:
                simplified.append((float(curr_p[0]), float(curr_p[1])))

        if len(simplified) < 3:
            continue

        if smooth_mode:
            simplified = simplify_rdp(chaikin_smooth(chaikin_smooth(simplified)), eps=rdp_eps)
            in_t, out_t = build_bezier_tangents(simplified, tension=0.25)
        else:
            in_t = [[0.0, 0.0]] * len(simplified)
            out_t = [[0.0, 0.0]] * len(simplified)

        polygons.append((simplified, in_t, out_t))
    return polygons

def extract_frame_vector_groups(mapped_grid, gw, gh, smooth_mode=False, outline=False, rdp_eps=0.42):
    groups = []
    if outline:
        sil_mask = [[1 if mapped_grid[y][x] is not None else 0 for x in range(gw)] for y in range(gh)]
        sil_polys = trace_pixel_contours(sil_mask, gw, gh, smooth_mode=smooth_mode, rdp_eps=rdp_eps)
        if sil_polys:
            groups.append(("outline", (0, 0, 0), sil_polys))

    area_map = {}
    for y in range(gh):
        for col in mapped_grid[y]:
            if col is not None:
                area_map[col] = area_map.get(col, 0) + 1

    color_areas = sorted([(cnt, col) for col, cnt in area_map.items()], key=lambda item: item[0], reverse=True)

    for idx, (_, col) in enumerate(color_areas):
        if idx == 0 and len(color_areas) > 1:
            mask = [[1 if mapped_grid[y][x] is not None else 0 for x in range(gw)] for y in range(gh)]
        else:
            mask = [[1 if mapped_grid[y][x] == col else 0 for x in range(gw)] for y in range(gh)]

        polys = trace_pixel_contours(mask, gw, gh, smooth_mode=smooth_mode, rdp_eps=rdp_eps)
        if polys:
            groups.append(("fill", col, polys))

    return groups

def fit_vectors_to_512_square(all_frames_groups, outline_pad_px=0.0):
    """
    КРИТИЧЕСКИ ВАЖНО:
    Считаем общий bounding box только по вершинам полигонов (vx, vy) по всем кадрам,
    а пропорции (aspect ratio) строго сохраняем за счёт единого коэффициента scale = min(...)!
    """
    min_x, min_y = float("inf"), float("inf")
    max_x, max_y = float("-inf"), float("-inf")

    for frame_groups in all_frames_groups:
        for _, _, polys in frame_groups:
            for pts, _, _ in polys:
                for vx, vy in pts:
                    if vx < min_x: min_x = vx
                    if vx > max_x: max_x = vx
                    if vy < min_y: min_y = vy
                    if vy > max_y: max_y = vy

    if min_x == float("inf") or max_x <= min_x or max_y <= min_y:
        return 1.0, 0.0, 0.0

    span_w = max_x - min_x
    span_h = max_y - min_y
    target_size = 512.0 - outline_pad_px
    scale = min(target_size / span_w, target_size / span_h)

    off_x = (512.0 - span_w * scale) / 2.0 - min_x * scale
    off_y = (512.0 - span_h * scale) / 2.0 - min_y * scale
    return scale, off_x, off_y

def build_lottie_shapes_from_groups(frame_groups, scale, off_x, off_y, outline_width=4.0):
    shapes = []
    ordered_groups = list(reversed(frame_groups))

    for kind, col, polys in ordered_groups:
        g_items = []
        for pts, in_t, out_t in polys:
            v_scaled = [[round(off_x + vx * scale, 1), round(off_y + vy * scale, 1)] for vx, vy in pts]
            i_scaled = [[round(ix * scale, 1), round(iy * scale, 1)] for ix, iy in in_t]
            o_scaled = [[round(ox * scale, 1), round(oy * scale, 1)] for ox, oy in out_t]
            g_items.append({"ty": "sh", "ks": {"a": 0, "k": {"c": True, "v": v_scaled, "i": i_scaled, "o": o_scaled}}})

        r, g, b = col
        col_norm = [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]

        if kind == "outline":
            g_items.append({"ty": "st", "c": {"a": 0, "k": col_norm}, "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": round(outline_width, 1)}, "lc": 2, "lj": 2})
        else:
            g_items.append({"ty": "fl", "c": {"a": 0, "k": col_norm}, "o": {"a": 0, "k": 100}, "r": 1})

        g_items.append({"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}})
        shapes.append({"ty": "gr", "it": g_items})

    return shapes

def trim_empty_grid_borders(mapped_grids):
    if not mapped_grids or not mapped_grids[0]:
        return mapped_grids
    gh, gw = len(mapped_grids[0]), len(mapped_grids[0][0])
    min_x, min_y, max_x, max_y = gw, gh, -1, -1

    for grid in mapped_grids:
        for y in range(gh):
            for x in range(gw):
                if grid[y][x] is not None:
                    if x < min_x: min_x = x
                    if x > max_x: max_x = x
                    if y < min_y: min_y = y
                    if y > max_y: max_y = y

    if max_x < min_x or max_y < min_y or (min_x == 0 and min_y == 0 and max_x == gw - 1 and max_y == gh - 1):
        return mapped_grids
    return [[row[min_x:max_x + 1] for row in grid[min_y:max_y + 1]] for grid in mapped_grids]

def extract_frames_universal(file_bytes, orig_name="anim.gif"):
    raw_frames, durations_ms = [], []
    try:
        im = Image.open(io.BytesIO(file_bytes))
        for frame in ImageSequence.Iterator(im):
            raw_frames.append(frame.convert("RGBA"))
            dur = frame.info.get("duration", 0)
            if not dur or dur <= 0:
                dur = 40
            durations_ms.append(dur)
        if raw_frames:
            return raw_frames, durations_ms
    except Exception:
        pass

    if not HAS_IMAGEIO:
        raise ValueError("Telegram сжал крупный GIF в MP4. Добавьте 'imageio[ffmpeg]' в requirements.txt.")

    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in (".mp4", ".webm", ".mov", ".avi", ".mkv"):
        ext = ".mp4"

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        try:
            fps_val = getattr(iio.improps(tmp_path), "fps", None)
        except Exception:
            fps_val = None

        if not fps_val or fps_val <= 0 or fps_val > 60:
            fps_val = 25.0
        frame_dur = max(20, int(round(1000.0 / fps_val)))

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

def _render_tgs_from_raw(raw_frames, durations_ms, grid_size, mode, outline, max_frames=36, max_colors=None, hd=False, rdp_eps=0.45):
    frames, durs = list(raw_frames), list(durations_ms)
    if len(frames) > max_frames:
        step = len(frames) / float(max_frames)
        sampled_frames, sampled_durs = [], []
        for i in range(max_frames):
            s_idx = int(round(i * step))
            e_idx = max(s_idx + 1, min(len(frames), int(round((i + 1) * step))))
            sampled_frames.append(frames[s_idx])
            sampled_durs.append(sum(durs[s_idx:e_idx]))
        frames, durs = sampled_frames, sampled_durs

    frames = detect_and_strip_outer_bg(frames, tol=28)

    union_bbox = compute_motion_union_bbox(frames, alpha_cutoff=90)
    if union_bbox:
        frames = [fr.crop(union_bbox) for fr in frames]

    w, h = frames[0].size
    if w == 0 or h == 0:
        raise ValueError("Пустое изображение")

    if w >= h:
        gw, gh = grid_size, max(4, int(round(grid_size * (h / w))))
    else:
        gh, gw = grid_size, max(4, int(round(grid_size * (w / h))))

    alpha_thresh = 110 if hd else (130 if mode == "sharp" else 110)
    min_dist_sq = 650 if hd else 550
    smooth_mode = True if hd else (mode == "soft")

    cleaned_grids = [downsample_preserving_dark_lines(fr, gw, gh, alpha_thresh=alpha_thresh) for fr in frames]

    if max_colors is None:
        max_colors = 16 if hd else (14 if mode == "soft" else (18 if mode == "ref" else 22))

    palette = build_exact_palette(cleaned_grids, max_colors=max_colors, min_dist_sq=min_dist_sq)
    if not palette:
        raise ValueError("Не найдены непрозрачные пиксели")

    mapped_grids = [map_grid_to_palette(g, palette) for g in cleaned_grids]
    mapped_grids = [fill_internal_holes_and_clean_edges(g) for g in mapped_grids]

    mapped_grids = trim_empty_grid_borders(mapped_grids)
    gh, gw = len(mapped_grids[0]), len(mapped_grids[0][0])

    dedup_grids, dedup_durs = [], []
    for mgrid, dur in zip(mapped_grids, durs):
        if dedup_grids and mgrid == dedup_grids[-1]:
            dedup_durs[-1] += dur
        else:
            dedup_grids.append(mgrid)
            dedup_durs.append(dur)

    all_frames_groups = [
        extract_frame_vector_groups(mgrid, gw, gh, smooth_mode=smooth_mode, outline=outline, rdp_eps=rdp_eps)
        for mgrid in dedup_grids
    ]

    outline_w = round((512.0 / max(gw, gh)) * 0.85, 1) if outline else 0.0
    scale, off_x, off_y = fit_vectors_to_512_square(all_frames_groups, outline_pad_px=outline_w)

    fps = 60
    total_sec = sum(dedup_durs) / 1000.0
    if total_sec > 2.98:
        scale_t = 2.98 / total_sec
        dedup_durs = [max(17, int(round(d * scale_t))) for d in dedup_durs]
        total_sec = sum(dedup_durs) / 1000.0

    total_frames = min(180, max(1, int(round(total_sec * fps))))
    layers, curr_f, num_f = [], 0, len(dedup_grids)

    for idx, f_groups in enumerate(all_frames_groups):
        end_f = total_frames if idx == num_f - 1 else min(total_frames, curr_f + max(1, int(round((dedup_durs[idx] / 1000.0) * fps))))
        if end_f <= curr_f:
            end_f = curr_f + 1
            if end_f > total_frames:
                total_frames = end_f

        shapes = build_lottie_shapes_from_groups(f_groups, scale, off_x, off_y, outline_width=outline_w)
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
            "ip": curr_f,
            "op": end_f,
            "st": 0,
            "bm": 0
        })
        curr_f = end_f

    if total_frames > 180:
        total_frames = 180
        for lyr in layers:
            if lyr["op"] > 180:
                lyr["op"] = 180
            if lyr["ip"] >= 180:
                lyr["ip"] = 179

    lottie = {
        "tgs": 1,
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": total_frames,
        "w": 512,
        "h": 512,
        "nm": "tgs_anim",
        "ddd": 0,
        "layers": layers
    }
    tgs_bytes = gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)
    meta = {"grid": f"HD ({gw}x{gh})" if hd else f"{gw}x{gh}", "frames": num_f, "sec": round(total_frames / fps, 2), "kb": round(len(tgs_bytes) / 1024.0, 1)}
    return tgs_bytes, meta

def convert_gif_to_tgs(file_bytes, grid_size=24, mode="ref", outline=False, orig_name="anim.gif", hd=True):
    raw_frames, durations_ms = extract_frames_universal(file_bytes, orig_name=orig_name)
    MAX_TGS_BYTES = 62000

    if hd:
        hd_steps = [
            (36, 15, 112, 0.45, True),
            (36, 14, 104, 0.55, True),
            (32, 13, 96,  0.65, True),
            (28, 12, 92,  0.75, False),
            (24, 11, 86,  0.85, False),
            (20, 10, 80,  0.95, False),
            (18, 9,  74,  1.05, False),
            (15, 8,  68,  1.15, False),
            (12, 7,  58,  1.25, False),
            (10, 6,  48,  1.35, False),
        ]
        tgs_bytes, meta = None, None
        for mf, mc, gs, eps, keep_out in hd_steps:
            tgs_bytes, meta = _render_tgs_from_raw(
                raw_frames, durations_ms, grid_size=gs, mode=mode,
                outline=(outline and keep_out), max_frames=mf, max_colors=mc, hd=True, rdp_eps=eps
            )
            if len(tgs_bytes) <= MAX_TGS_BYTES:
                return tgs_bytes, meta
        return tgs_bytes, meta

    tgs_bytes, meta = _render_tgs_from_raw(
        raw_frames, durations_ms, grid_size=grid_size, mode=mode, outline=outline, max_frames=32, hd=False, rdp_eps=0.35
    )

    if len(tgs_bytes) > MAX_TGS_BYTES:
        fallback_steps = [
            (26, 14, grid_size, False),
            (20, 12, min(grid_size, 24), False),
            (16, 10, min(grid_size, 20), False),
            (12, 9,  18, False),
            (8,  7,  16, False),
        ]
        for mf, mc, gs, sm_out in fallback_steps:
            tgs_bytes, meta = _render_tgs_from_raw(
                raw_frames, durations_ms, grid_size=gs, mode=("ref" if mode == "soft" else mode),
                outline=(outline and sm_out), max_frames=mf, max_colors=mc, hd=False, rdp_eps=0.35
            )
            if len(tgs_bytes) <= MAX_TGS_BYTES:
                break
    return tgs_bytes, meta

def build_settings_keyboard(state):
    g, m, out, hd = state["grid"], state["mode"], state["outline"], state.get("hd", True)
    row_hd = [{"text": "✅ ✨ HD TGS (60 FPS гладкий вектор)" if hd else "✨ HD TGS (без пикселизации)", "callback_data": f"cfg:hd:{0 if hd else 1}"}]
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
    row_outline = [{"text": "✅ Обводка" if out else "Без обводки", "callback_data": f"cfg:outline:{0 if out else 1}"}]
    return {"inline_keyboard": [row_hd, row_grid, row_mode, row_outline]}

def process_zip_archive(chat_id, uid, zip_bytes, zip_filename):
    state = get_user_state(uid)
    status_msg = safe_tg_request("sendMessage", {"chat_id": chat_id, "text": "📦 Распаковываю ZIP-архив и конвертирую файлы в .TGS..."})
    status_mid = status_msg["result"]["message_id"]

    supported_ext = (".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm")
    converted_files, errors = [], []

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zin:
        entries = [
            info for info in zin.infolist()
            if not info.is_dir() and not os.path.basename(info.filename).startswith(".")
            and "__MACOSX" not in info.filename and info.filename.lower().endswith(supported_ext)
        ]
        if not entries:
            safe_tg_request("editMessageText", {"chat_id": chat_id, "message_id": status_mid, "text": "⚠️ В архиве не найдено подходящих изображений (GIF, PNG, WEBP, JPG, MP4)."})
            return

        total = len(entries)
        for idx, info in enumerate(entries, 1):
            base_name = os.path.splitext(os.path.basename(info.filename))[0]
            try:
                tgs_data, _ = convert_gif_to_tgs(zin.read(info.filename), grid_size=state["grid"], mode=state["mode"], outline=state["outline"], orig_name=info.filename, hd=state.get("hd", True))
                converted_files.append((f"{base_name}.tgs", tgs_data))
            except Exception as e:
                errors.append(f"{os.path.basename(info.filename)}: {e}")

            if idx % 10 == 0 or idx == total:
                try:
                    safe_tg_request("editMessageText", {"chat_id": chat_id, "message_id": status_mid, "text": f"⚙️ Обработано {idx} из {total} файлов..."})
                except Exception:
                    pass

    if not converted_files:
        safe_tg_request("editMessageText", {"chat_id": chat_id, "message_id": status_mid, "text": f"❌ Не удалось конвертировать ни один файл.\nОшибки: {'; '.join(errors[:5])}"})
        return

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        used_names = set()
        for fname, fbytes in converted_files:
            unique_name, counter = fname, 2
            while unique_name in used_names:
                stem, ext = os.path.splitext(fname)
                unique_name = f"{stem}_{counter}{ext}"
                counter += 1
            used_names.add(unique_name)
            zout.writestr(unique_name, fbytes)

    mode_label = "HD TGS (60 FPS)" if state.get("hd", True) else f"Сетка {state['grid']}x{state['grid']}"
    caption = f"✅ Готово! Сконвертировано: {len(converted_files)} из {len(entries)} файлов.\n📐 Режим: {mode_label} | Обводка: {'ВКЛ' if state['outline'] else 'ВЫКЛ'}"
    if errors:
        caption += f"\n⚠️ Пропущено с ошибкой: {len(errors)}"

    safe_tg_request("sendDocument", data={"chat_id": chat_id, "caption": caption}, files={"document": (f"{os.path.splitext(zip_filename)[0]}_tgs.zip", out_buf.getvalue(), "application/zip")})
    try:
        safe_tg_request("deleteMessage", {"chat_id": chat_id, "message_id": status_mid})
    except Exception:
        pass

def send_single_tgs_result(chat_id, uid, file_bytes, orig_name="sticker.gif"):
    try:
        state = get_user_state(uid)
        if len(file_bytes) <= 4 * 1024 * 1024:
            state["last_gif"] = file_bytes
            state["last_name"] = orig_name

        tgs_bytes, meta = convert_gif_to_tgs(
            file_bytes, grid_size=state["grid"], mode=state["mode"],
            outline=state["outline"], orig_name=orig_name, hd=state.get("hd", True)
        )
        safe_tg_request("sendSticker", data={"chat_id": chat_id}, files={"sticker": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")})
        safe_tg_request("sendMessage", {
            "chat_id": chat_id,
            "text": f"Готово! Режим: {meta['grid']} | {meta['frames']} кадр. ({meta['sec']} сек) | {meta['kb']} КБ",
            "reply_markup": build_settings_keyboard(state)
        })
    except Exception as e:
        print(f"[ConvertError] {orig_name}: {e}", flush=True)
        try:
            safe_tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка обработки ({orig_name}): {e}"})
        except Exception:
            pass

def handle_incoming_file(chat_id, uid, file_id, file_name, is_zip, file_size=0):
    with WORKER_SEMAPHORE:
        status_mid = None
        try:
            if file_size and file_size > 20 * 1024 * 1024:
                safe_tg_request("sendMessage", {"chat_id": chat_id, "text": "⚠️ Файл больше 20 МБ — Telegram Bot API не даёт скачивать такие крупные файлы."})
                return

            if not is_zip and file_size and file_size > 300 * 1024:
                st = safe_tg_request("sendMessage", {"chat_id": chat_id, "text": "⏳ Обрабатываю крупный файл, секунду..."})
                status_mid = st["result"]["message_id"]

            raw_bytes, _ = download_tg_file(file_id)
            if is_zip:
                process_zip_archive(chat_id, uid, raw_bytes, file_name)
            else:
                send_single_tgs_result(chat_id, uid, raw_bytes, file_name)
        except Exception as e:
            print(f"[DownloadError] {file_name}: {e}", flush=True)
            try:
                safe_tg_request("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка загрузки файла ({file_name}): {e}"})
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
        mime, fname, file_size = (doc.get("mime_type") or "").lower(), doc.get("file_name") or "file", doc.get("file_size", 0)
        if fname.lower().endswith(".zip") or "zip" in mime:
            file_id, file_name, is_zip = doc["file_id"], fname, True
        elif mime.startswith(("image/", "video/")) or fname.lower().endswith((".gif", ".png", ".webp", ".jpg", ".jpeg", ".mp4", ".webm", ".mov")):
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
        if not stk.get("is_animated") and not stk.get("is_video"):
            file_id, file_name, file_size = stk["file_id"], "sticker.webp", stk.get("file_size", 0)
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
                    uid, chat_id = msg.get("from", {}).get("id"), msg["chat"]["id"]
                    if uid not in ALLOWED_USERS:
                        continue
                    state = get_user_state(uid)
                    if msg.get("text", "").startswith("/start"):
                        start_text = (
                            "👋 Отправьте мне любые GIF (мелкие и крупные), MP4, PNG/WEBP или целый <b>.ZIP-архив</b> — "
                            "я превращу их в плавные векторные <b>.TGS</b> стикеры на <b>60 FPS</b>.\n\n"
                            "✨ По умолчанию включён <b>HD TGS</b> (гладкий вектор, точные цвета и авто-вписывание в 512×512):"
                        )
                        safe_tg_request("sendMessage", {"chat_id": chat_id, "text": start_text, "parse_mode": "HTML", "reply_markup": build_settings_keyboard(state)})
                        continue

                    file_id, file_name, file_size, is_zip = extract_media_from_message(msg)
                    if file_id:
                        threading.Thread(target=handle_incoming_file, args=(chat_id, uid, file_id, file_name, is_zip, file_size), daemon=True).start()

                elif "callback_query" in upd:
                    cq = upd["callback_query"]
                    uid, cq_id, data = cq["from"]["id"], cq["id"], cq.get("data", "")
                    msg = cq.get("message", {})
                    chat_id, msg_id = msg.get("chat", {}).get("id"), msg.get("message_id")
                    if uid not in ALLOWED_USERS:
                        safe_tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "⛔ Нет доступа", "show_alert": True})
                        continue
                    if data.startswith("cfg:"):
                        _, param, val = data.split(":", 2)
                        state = get_user_state(uid)
                        if param == "hd": state["hd"] = (val == "1")
                        elif param == "grid": state["grid"], state["hd"] = int(val), False
                        elif param == "mode": state["mode"], state["hd"] = val, False
                        elif param == "outline": state["outline"] = (val == "1")
                        safe_tg_request("answerCallbackQuery", {"callback_query_id": cq_id, "text": "🔄 Пересобираю..."})
                        try:
                            safe_tg_request("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": build_settings_keyboard(state)})
                        except Exception:
                            pass
                        if state.get("last_gif"):
                            threading.Thread(target=send_single_tgs_result, args=(chat_id, uid, state["last_gif"], state["last_name"]), daemon=True).start()
        except Exception as e:
            print("Loop error:", e, flush=True)
            time.sleep(10 if "409" in str(e) else 2)

if __name__ == "__main__":
    run_bot()
