import os
import io
import json
import gzip
import tempfile
from PIL import Image, ImageSequence

try:
    import imageio.v3 as iio
    HAS_IMAGEIO = True
except Exception:
    HAS_IMAGEIO = False

try:
    import resvg_py
    HAS_RESVG = True
except Exception:
    HAS_RESVG = False

try:
    from rlottie_python import LottieAnimation
    HAS_RLOTTIE = True
except Exception:
    HAS_RLOTTIE = False

PRESET_PALETTES = {
    "orig": None,
    "retro_red": [
        (16, 36, 54),
        (196, 26, 22),
        (106, 136, 146),
        (236, 224, 190),
    ],
    "sepia": [
        (20, 14, 10),
        (86, 52, 16),
        (172, 152, 96),
        (252, 248, 200),
    ],
    "newsprint": [
        (36, 32, 28),
        (108, 104, 96),
        (178, 174, 162),
        (236, 232, 218),
    ],
    "gb": [
        (15, 56, 15),
        (48, 98, 48),
        (139, 172, 15),
        (155, 188, 15),
    ],
    "pico8": [
        (0, 0, 0), (29, 43, 83), (126, 37, 83), (0, 135, 81),
        (171, 82, 54), (95, 87, 79), (194, 195, 199), (255, 241, 232),
        (255, 0, 77), (255, 163, 0), (255, 236, 39), (0, 228, 54),
        (41, 173, 255), (131, 118, 156), (255, 119, 168), (255, 204, 170),
    ],
    "nes": [
        (0, 0, 0), (252, 252, 252), (188, 188, 188), (124, 124, 124),
        (228, 0, 88), (248, 56, 0), (248, 120, 88), (248, 184, 0),
        (172, 124, 0), (0, 184, 0), (0, 168, 68), (0, 136, 136),
        (0, 120, 248), (60, 188, 252), (104, 68, 252), (216, 0, 204),
    ],
    "1bit": [
        (16, 16, 20),
        (245, 245, 245),
    ],
}

BAYER_2X2 = (
    (-0.25, 0.25),
    (0.125, -0.125),
)


def _color_dist_sq(c1, c2):
    rmean = (c1[0] + c2[0]) >> 1
    dr = c1[0] - c2[0]
    dg = c1[1] - c2[1]
    db = c1[2] - c2[2]
    return (((512 + rmean) * dr * dr) >> 8) + 4 * dg * dg + (((767 - rmean) * db * db) >> 8)


def _render_svg_to_pil(svg_bytes, size=512):
    if not HAS_RESVG:
        raise ValueError("Библиотека resvg-py не установлена для рендера SVG.")
    svg_str = svg_bytes.decode("utf-8", errors="replace")
    png_bytes = resvg_py.svg_to_bytes(svg_string=svg_str, width=size, height=size)
    return Image.open(io.BytesIO(png_bytes)).convert("RGBA")


def _render_lottie_json_to_frames(json_bytes, size=512):
    if not HAS_RLOTTIE:
        raise ValueError("Библиотека rlottie-python не установлена для рендера JSON/TGS.")
    raw_str = json_bytes.decode("utf-8", errors="replace")
    data = json.loads(raw_str)
    fps = float(data.get("fr") or 60.0)
    if fps <= 0 or fps > 120:
        fps = 60.0
    ip = int(data.get("ip") or 0)
    op = int(data.get("op") or 60)
    total_f = max(1, op - ip)

    anim = LottieAnimation.from_data(raw_str)
    frames = []
    durations_ms = []

    step = max(1, total_f // 48)
    frame_dur = max(17, int(round((1000.0 / fps) * step)))

    for f_idx in range(0, total_f, step):
        im = anim.render_pillow_frame(frame_num=f_idx, width=size, height=size)
        frames.append(im.convert("RGBA"))
        durations_ms.append(frame_dur)

    if not frames:
        raise ValueError("В Lottie JSON не найдено кадров.")
    return frames, durations_ms


def _clean_alpha_and_edge_fringe(img, alpha_cutoff=245):
    """
    1) Отсекает все полупрозрачные пиксели (alpha < 245) — даже едва заметный антиалиасинг на белом ореоле.
    2) Полностью удаляет внешнюю белую/светлую обводку стикера (обычно 4-8 пикселей на холсте 512x512)
       снаружи тёмного контура с помощью послойного flood-fill от границы прозрачности.
    """
    rgba = img.convert("RGBA")
    w, h = rgba.size
    raw = bytearray(rgba.tobytes())

    for i in range(0, len(raw), 4):
        if raw[i + 3] < alpha_cutoff:
            raw[i] = 0
            raw[i + 1] = 0
            raw[i + 2] = 0
            raw[i + 3] = 0
        else:
            raw[i + 3] = 255

    # До 10 проходов эрозии внешней белой/серой обводки (съедает любую декоративную белую рамку стикера на 512x512,
    # останавливаясь строго на чёрном контуре, не проникая внутрь персонажа)
    curr = raw
    for _ in range(10):
        nxt = bytearray(curr)
        changed = False
        for y in range(h):
            roff = y * w * 4
            for x in range(w):
                poff = roff + x * 4
                if curr[poff + 3] == 0:
                    continue
                r, g, b = curr[poff], curr[poff + 1], curr[poff + 2]
                # Любой светлый/серый пиксель (ореол или белая обводка стикера)
                if r > 140 and g > 140 and b > 140:
                    touches_empty = False
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, 1), (1, -1), (-1, -1)):
                        nx, ny = x + dx, y + dy
                        if nx < 0 or nx >= w or ny < 0 or ny >= h:
                            touches_empty = True
                            break
                        noff = (ny * w + nx) * 4
                        if curr[noff + 3] == 0:
                            touches_empty = True
                            break
                    if touches_empty:
                        nxt[poff] = 0
                        nxt[poff + 1] = 0
                        nxt[poff + 2] = 0
                        nxt[poff + 3] = 0
                        changed = True
        curr = nxt
        if not changed:
            break

    return Image.frombytes("RGBA", (w, h), bytes(curr))


def extract_frames_universal(file_bytes, orig_name="anim.gif"):
    ext = os.path.splitext(orig_name)[1].lower()

    if ext == ".tgs" or (len(file_bytes) >= 2 and file_bytes[:2] == b"\x1f\x8b"):
        try:
            unzipped = gzip.decompress(file_bytes)
            return _render_lottie_json_to_frames(unzipped, size=512)
        except Exception as e:
            raise ValueError(f"Ошибка распаковки TGS: {e}")

    if ext == ".json" or file_bytes.lstrip()[:1] == b"{":
        return _render_lottie_json_to_frames(file_bytes, size=512)

    if ext == ".svg" or b"<svg" in file_bytes[:512].lower():
        img = _render_svg_to_pil(file_bytes, size=512)
        return [img], [1000]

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
        raise ValueError("Не установлен imageio[ffmpeg] для обработки видео/MP4.")

    vid_ext = ext if ext in (".mp4", ".webm", ".mov", ".avi", ".mkv") else ".mp4"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=vid_ext) as tmp:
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
                pil_img.thumbnail((512, 512), Image.Resampling.NEAREST)
            raw_frames.append(pil_img)
            durations_ms.append(frame_dur)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    if not raw_frames:
        raise ValueError("Не удалось извлечь кадры из файла.")
    return raw_frames, durations_ms


def strip_outer_background(frames, bg_mode="auto"):
    if not frames or bg_mode == "off":
        return frames

    for fr in frames:
        min_a, _ = fr.getchannel("A").getextrema()
        if min_a < 235:
            return frames

    w, h = frames[0].size
    if w < 4 or h < 4:
        return frames

    tol = 22 if bg_mode == "auto" else 48
    px0 = frames[0].load()

    corners = [px0[0, 0][:3], px0[w - 1, 0][:3], px0[0, h - 1][:3], px0[w - 1, h - 1][:3]]
    c0 = corners[0]
    if any(abs(c[0] - c0[0]) + abs(c[1] - c0[1]) + abs(c[2] - c0[2]) > tol for c in corners[1:]):
        return frames

    border_samples = []
    for x in range(0, w, max(1, w // 16)):
        border_samples.append(px0[x, 0][:3])
        border_samples.append(px0[x, h - 1][:3])
    for y in range(0, h, max(1, h // 16)):
        border_samples.append(px0[0, y][:3])
        border_samples.append(px0[w - 1, y][:3])

    bins, sums = {}, {}
    for r, g, b in border_samples:
        k = (r >> 4, g >> 4, b >> 4)
        bins[k] = bins.get(k, 0) + 1
        sr, sg, sb = sums.get(k, (0, 0, 0))
        sums[k] = (sr + r, sg + g, sb + b)

    best_k, best_cnt = max(bins.items(), key=lambda it: it[1])
    if best_cnt < len(border_samples) * 0.85:
        return frames

    sr, sg, sb = sums[best_k]
    br = int(round(sr / best_cnt))
    bg = int(round(sg / best_cnt))
    bb = int(round(sb / best_cnt))

    cleaned = []
    for fr in frames:
        fw, fh = fr.size
        out = fr.copy()
        px = out.load()
        visited = [[False] * fw for _ in range(fh)]
        stack = []

        for x in range(fw):
            r, g, b, a = px[x, 0]
            if a == 0 or (abs(r - br) + abs(g - bg) + abs(b - bb) <= tol):
                visited[0][x] = True
                px[x, 0] = (r, g, b, 0)
                stack.append((x, 0))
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


def fill_enclosed_white_body_if_missing(grid, body_color=(255, 255, 255)):
    """
    Заполняет только строго замкнутые со всех 4 сторон (включая нижнюю границу сетки!)
    прозрачные полости внутри контура, не трогая пространство под ногами персонажа.
    """
    gh = len(grid)
    gw = len(grid[0])
    if gh < 4 or gw < 4:
        return grid

    visited = [[False] * gw for _ in range(gh)]
    stack = []

    # Стартуем со всех 4 границ сетки (верх, низ, лево, право)
    for x in range(gw):
        for y in (0, gh - 1):
            if grid[y][x] is None and not visited[y][x]:
                visited[y][x] = True
                stack.append((x, y))
    for y in range(gh):
        for x in (0, gw - 1):
            if grid[y][x] is None and not visited[y][x]:
                visited[y][x] = True
                stack.append((x, y))

    while stack:
        cx, cy = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < gw and 0 <= ny < gh and not visited[ny][nx] and grid[ny][nx] is None:
                visited[ny][nx] = True
                stack.append((nx, ny))

    out = [row[:] for row in grid]
    for y in range(gh):
        for x in range(gw):
            if out[y][x] is None and not visited[y][x]:
                out[y][x] = body_color
    return out


def strip_external_white_fringe_on_grid(grid):
    """
    Полностью удаляет любые светлые/белые/серые пиксели по внешнему периметру (связанные с фоном None),
    пока не упрётся в тёмный контур или цветную заливку.
    """
    gh = len(grid)
    gw = len(grid[0])
    curr = [row[:] for row in grid]

    for _ in range(4):
        nxt = [row[:] for row in curr]
        changed = False
        for y in range(gh):
            for x in range(gw):
                col = curr[y][x]
                if col is None:
                    continue
                r, g, b = col
                if r >= 150 and g >= 150 and b >= 150:
                    touches_empty = False
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            if dx == 0 and dy == 0:
                                continue
                            nx, ny = x + dx, y + dy
                            if nx < 0 or nx >= gw or ny < 0 or ny >= gh or curr[ny][nx] is None:
                                touches_empty = True
                                break
                        if touches_empty:
                            break
                    if touches_empty:
                        nxt[y][x] = None
                        changed = True
        curr = nxt
        if not changed:
            break
    return curr


def compute_motion_union_bbox(raw_frames, alpha_cutoff=128):
    union_bbox = None
    for fr in raw_frames:
        alpha = fr.getchannel("A").point(lambda a: 255 if a >= alpha_cutoff else 0)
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


def pixelate_frame_strict_nearest(rgba_img, gw, gh):
    resized = rgba_img.resize((gw, gh), Image.Resampling.NEAREST)
    raw = resized.tobytes()
    grid = [[None] * gw for _ in range(gh)]
    for y in range(gh):
        roff = y * gw * 4
        out_row = grid[y]
        for x in range(gw):
            poff = roff + x * 4
            if raw[poff + 3] >= 128:
                out_row[x] = (raw[poff], raw[poff + 1], raw[poff + 2])
    return grid


def build_adaptive_palette(grids, max_colors=20, min_dist_sq=900):
    bin_counts = {}
    bin_sums = {}
    step = 2 if len(grids) > 16 else 1

    for grid in grids[::step]:
        for row in grid:
            for cell in row:
                if cell is None:
                    continue
                r, g, b = cell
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
        sat_bonus = sat * 8.0
        score = cnt * (1.0 + sat_bonus)
        clusters.append((score, avg_col))

    clusters.sort(key=lambda it: it[0], reverse=True)

    palette = []
    for _, col in clusters:
        if len(palette) >= max_colors:
            break
        if any(_color_dist_sq(col, p) < min_dist_sq for p in palette):
            continue
        palette.append(col)

    return palette


def quantize_grid_with_dither(grid, palette, dither=False):
    gh = len(grid)
    gw = len(grid[0])
    mapped = [[None] * gw for _ in range(gh)]
    cache = {}
    dither_amp = 42.0 if len(palette) <= 6 else 24.0

    for y in range(gh):
        row = grid[y]
        out_row = mapped[y]
        b_row = BAYER_2X2[y & 1]
        for x in range(gw):
            cell = row[x]
            if cell is None:
                continue
            r, g, b = cell
            if dither:
                shift = b_row[x & 1] * dither_amp
                r = max(0, min(255, int(r + shift)))
                g = max(0, min(255, int(g + shift)))
                b = max(0, min(255, int(b + shift)))

            rgb = (r, g, b)
            res = cache.get(rgb)
            if res is None:
                best = palette[0]
                best_d = 999999999
                for pcol in palette:
                    d = _color_dist_sq(rgb, pcol)
                    if d < best_d:
                        best_d = d
                        best = pcol
                cache[rgb] = best
                res = best
            out_row[x] = res
    return mapped


def add_pixel_outline_1px(grid, outline_color=(14, 14, 18)):
    gh = len(grid)
    gw = len(grid[0])
    out = [row[:] for row in grid]
    for y in range(gh):
        for x in range(gw):
            if grid[y][x] is not None:
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < gw and 0 <= ny < gh and grid[ny][nx] is not None:
                    out[y][x] = outline_color
                    break
    return out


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


def merge_grid_into_rectangles(grid):
    gh = len(grid)
    gw = len(grid[0])
    visited = [[False] * gw for _ in range(gh)]
    color_rects = {}

    for y in range(gh):
        for x in range(gw):
            col = grid[y][x]
            if col is None or visited[y][x]:
                continue

            w = 1
            while x + w < gw and not visited[y][x + w] and grid[y][x + w] == col:
                w += 1

            h = 1
            while y + h < gh:
                ok = True
                for dx in range(w):
                    if visited[y + h][x + dx] or grid[y + h][x + dx] != col:
                        ok = False
                        break
                if not ok:
                    break
                h += 1

            for dy in range(h):
                for dx in range(w):
                    visited[y + dy][x + dx] = True

            color_rects.setdefault(col, []).append((x, y, w, h))

    return color_rects


def _fmt_num(val):
    r = round(val, 1)
    return int(r) if r == int(r) else r


def build_pixel_lottie_shapes(color_rects, cell_size, off_x, off_y):
    shapes = []
    sorted_items = sorted(color_rects.items(), key=lambda it: sum(w * h for _, _, w, h in it[1]), reverse=True)
    bleed = 0.45

    for col, rects in sorted_items:
        g_items = []
        for gx, gy, rw, rh in rects:
            pw = _fmt_num(rw * cell_size + bleed)
            ph = _fmt_num(rh * cell_size + bleed)
            cx = _fmt_num(off_x + (gx + rw * 0.5) * cell_size)
            cy = _fmt_num(off_y + (gy + rh * 0.5) * cell_size)
            g_items.append({
                "ty": "rc",
                "p": {"a": 0, "k": [cx, cy]},
                "s": {"a": 0, "k": [pw, ph]},
                "r": {"a": 0, "k": 0},
            })

        r, g, b = col
        col_norm = [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]
        g_items.append({
            "ty": "fl",
            "c": {"a": 0, "k": col_norm},
            "o": {"a": 0, "k": 100},
            "r": 1,
        })
        g_items.append({
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]},
            "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]},
            "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100},
        })
        shapes.append({"ty": "gr", "it": g_items})

    return shapes


def _render_pixel_tgs_core(
    raw_frames,
    durations_ms,
    grid_size=32,
    palette_id="orig",
    dither=False,
    outline=False,
    speed=1.0,
    bg_mode="auto",
    max_frames=36,
    max_colors=20,
):
    frames, durs = list(raw_frames), list(durations_ms)

    if speed != 1.0 and speed > 0:
        durs = [max(17, int(round(d / speed))) for d in durs]

    if len(frames) > max_frames:
        step = len(frames) / float(max_frames)
        sampled_frames, sampled_durs = [], []
        for i in range(max_frames):
            s_idx = int(round(i * step))
            e_idx = max(s_idx + 1, min(len(frames), int(round((i + 1) * step))))
            sampled_frames.append(frames[s_idx])
            sampled_durs.append(sum(durs[s_idx:e_idx]))
        frames, durs = sampled_frames, sampled_durs

    frames = strip_outer_background(frames, bg_mode=bg_mode)
    frames = [_clean_alpha_and_edge_fringe(fr, alpha_cutoff=245) for fr in frames]

    union_bbox = compute_motion_union_bbox(frames, alpha_cutoff=128)
    if union_bbox:
        frames = [fr.crop(union_bbox) for fr in frames]

    w, h = frames[0].size
    if w == 0 or h == 0:
        raise ValueError("Пустое изображение после обрезки фона.")

    if w >= h:
        gw = grid_size
        gh = max(4, int(round(grid_size * (h / float(w)))))
    else:
        gh = grid_size
        gw = max(4, int(round(grid_size * (w / float(h)))))

    raw_grids = [pixelate_frame_strict_nearest(fr, gw, gh) for fr in frames]

    # Зачищаем белые/светлые пиксели внешней обводки на сетке
    raw_grids = [strip_external_white_fringe_on_grid(g) for g in raw_grids]

    if bg_mode != "off":
        raw_grids = [fill_enclosed_white_body_if_missing(g, body_color=(255, 255, 255)) for g in raw_grids]

    preset = PRESET_PALETTES.get(palette_id)
    if preset is not None:
        palette = preset
    else:
        dist_sq = 750 if max_colors >= 16 else (1200 if max_colors >= 10 else 1800)
        palette = build_adaptive_palette(raw_grids, max_colors=max_colors, min_dist_sq=dist_sq)

    if not palette:
        raise ValueError("Не найдены непрозрачные пиксели.")

    mapped_grids = [quantize_grid_with_dither(g, palette, dither=dither) for g in raw_grids]

    if outline:
        outline_col = palette[0] if preset is not None else (14, 14, 18)
        mapped_grids = [add_pixel_outline_1px(g, outline_color=outline_col) for g in mapped_grids]

    mapped_grids = trim_empty_grid_borders(mapped_grids)
    gh, gw = len(mapped_grids[0]), len(mapped_grids[0][0])

    dedup_grids, dedup_durs = [], []
    for mgrid, dur in zip(mapped_grids, durs):
        if dedup_grids and mgrid == dedup_grids[-1]:
            dedup_durs[-1] += dur
        else:
            dedup_grids.append(mgrid)
            dedup_durs.append(dur)

    pad = 8.0
    avail = 512.0 - pad * 2.0
    cell_size = min(avail / float(gw), avail / float(gh))
    off_x = (512.0 - gw * cell_size) / 2.0
    off_y = (512.0 - gh * cell_size) / 2.0

    fps = 60
    total_sec = sum(dedup_durs) / 1000.0
    if total_sec > 2.98:
        scale_t = 2.98 / total_sec
        dedup_durs = [max(17, int(round(d * scale_t))) for d in dedup_durs]
        total_sec = sum(dedup_durs) / 1000.0

    total_frames = min(180, max(1, int(round(total_sec * fps))))
    layers, curr_f, num_f = [], 0, len(dedup_grids)

    for idx, mgrid in enumerate(dedup_grids):
        end_f = total_frames if idx == num_f - 1 else min(total_frames, curr_f + max(1, int(round((dedup_durs[idx] / 1000.0) * fps))))
        if end_f <= curr_f:
            end_f = curr_f + 1
            if end_f > total_frames:
                total_frames = end_f

        color_rects = merge_grid_into_rectangles(mgrid)
        shapes = build_pixel_lottie_shapes(color_rects, cell_size, off_x, off_y)

        layers.append({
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
            "ip": curr_f,
            "op": end_f,
            "st": 0,
            "bm": 0,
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
        "nm": "px",
        "ddd": 0,
        "layers": layers,
    }
    tgs_bytes = gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)
    meta = {
        "grid": f"{gw}×{gh}",
        "frames": num_f,
        "sec": round(total_frames / float(fps), 2),
        "kb": round(len(tgs_bytes) / 1024.0, 1),
        "colors": len(palette),
    }
    return tgs_bytes, meta


def convert_any_to_pixel_tgs(
    file_bytes,
    grid_size=32,
    palette_id="orig",
    dither=False,
    outline=False,
    speed=1.0,
    bg_mode="auto",
    orig_name="sticker.gif",
):
    raw_frames, durations_ms = extract_frames_universal(file_bytes, orig_name=orig_name)
    MAX_TGS_BYTES = 63000

    compression_steps = [
        (20, 36),
        (16, 36),
        (12, 36),
        (10, 32),
        (8,  28),
        (6,  24),
        (5,  20),
        (4,  15),
    ]

    tgs_bytes, meta = None, None
    for max_c, max_f in compression_steps:
        tgs_bytes, meta = _render_pixel_tgs_core(
            raw_frames=raw_frames,
            durations_ms=durations_ms,
            grid_size=grid_size,
            palette_id=palette_id,
            dither=dither,
            outline=outline,
            speed=speed,
            bg_mode=bg_mode,
            max_frames=max_f,
            max_colors=max_c,
        )
        if len(tgs_bytes) <= MAX_TGS_BYTES:
            return tgs_bytes, meta

    return tgs_bytes, meta
