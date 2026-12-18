import io
import json
import gzip
import math
from PIL import Image, ImageFilter

try:
    import imageio.v3 as iio
except Exception:
    iio = None

from effects import build_keyframes


def _rgb_sat(rgb):
    r, g, b = rgb
    mx = max(r, g, b)
    mn = min(r, g, b)
    return 0.0 if mx == 0 else (mx - mn) / float(mx)


def _rgb_lum(rgb):
    return rgb[0] * 0.299 + rgb[1] * 0.587 + rgb[2] * 0.114


def extract_clean_palette(color_counts, dist_sq_thresh=1400, max_colors=12):
    if not color_counts:
        return [(28, 28, 32)]

    # Объединяем пиксели контура (lum < 105) в единый тёмный угольный цвет
    dark_pixels = [(rgb, cnt) for rgb, cnt in color_counts.items() if _rgb_lum(rgb) < 105]
    if dark_pixels:
        tot_d = sum(cnt for _, cnt in dark_pixels)
        avg_lum = sum(_rgb_lum(rgb) * cnt for rgb, cnt in dark_pixels) / float(tot_d)
        c_val = max(24, min(42, int(round(avg_lum * 0.58))))
        unified_dark = (c_val, c_val, c_val + 2)
    else:
        unified_dark = None

    # Выделяем чистый белый цвет
    white_pixels = [(rgb, cnt) for rgb, cnt in color_counts.items() if _rgb_lum(rgb) > 232 and _rgb_sat(rgb) < 0.22]
    unified_white = (255, 255, 255) if white_pixels else None

    accent_candidates = []
    for rgb, cnt in color_counts.items():
        lum = _rgb_lum(rgb)
        if lum < 105:
            continue
        sat = _rgb_sat(rgb)
        if lum > 232 and sat < 0.22:
            continue
        if sat > 0.45 and cnt >= 2:
            accent_candidates.append((rgb, cnt * (1.0 + sat * 4.0)))

    accent_candidates.sort(key=lambda x: x[1], reverse=True)
    accents = []
    if unified_dark is not None:
        accents.append(unified_dark)
    if unified_white is not None:
        accents.append(unified_white)

    for rgb, _ in accent_candidates:
        if all((rgb[0] - ar) ** 2 + (rgb[1] - ag) ** 2 + (rgb[2] - ab) ** 2 > 1800 for ar, ag, ab in accents):
            accents.append(rgb)
        if len(accents) >= max(4, max_colors // 2):
            break

    clusters = [{"rgb": rgb, "count": 999999, "locked": True} for rgb in accents]

    for rgb, cnt in sorted(color_counts.items(), key=lambda x: x[1], reverse=True):
        lum = _rgb_lum(rgb)
        if lum < 105 or (lum > 232 and _rgb_sat(rgb) < 0.22):
            continue
        placed = False
        for cl in clusters:
            cr, cg, cb = cl["rgb"]
            if (rgb[0] - cr) ** 2 + (rgb[1] - cg) ** 2 + (rgb[2] - cb) ** 2 <= dist_sq_thresh:
                if not cl.get("locked"):
                    tot = cl["count"] + cnt
                    cl["rgb"] = (
                        int(round((cr * cl["count"] + rgb[0] * cnt) / tot)),
                        int(round((cg * cl["count"] + rgb[1] * cnt) / tot)),
                        int(round((cb * cl["count"] + rgb[2] * cnt) / tot)),
                    )
                    cl["count"] = tot
                placed = True
                break
        if not placed:
            clusters.append({"rgb": rgb, "count": cnt, "locked": False})

    sorted_cl = sorted(clusters, key=lambda x: x["count"], reverse=True)
    res = [cl["rgb"] for cl in sorted_cl[:max_colors]]
    return res if res else [(28, 28, 32)]


def build_shared_palette(frames, max_colors=11, dist_sq_thresh=1400):
    all_counts = {}
    sample_step = max(1, len(frames) // 6)
    for frm in frames[::sample_step]:
        rgba = frm.convert("RGBA")
        w, h = rgba.size
        if w == 0 or h == 0:
            continue
        scale = min(1.0, 160.0 / max(w, h))
        sw, sh = max(16, int(round(w * scale))), max(16, int(round(h * scale)))
        small = rgba.resize((sw, sh), Image.Resampling.BILINEAR)
        _, _, _, sa = small.split()
        rgb_img = small.convert("RGB")
        q = rgb_img.quantize(colors=max(24, max_colors * 3), method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        pal_raw = q.getpalette()
        q_px = list(q.getdata())
        a_px = list(sa.getdata())
        for idx, a in enumerate(a_px):
            if a < 215:
                continue
            c_idx = q_px[idx]
            rgb = (pal_raw[c_idx * 3], pal_raw[c_idx * 3 + 1], pal_raw[c_idx * 3 + 2])
            all_counts[rgb] = all_counts.get(rgb, 0) + 1
    if not all_counts:
        return [(28, 28, 32)]
    return extract_clean_palette(all_counts, dist_sq_thresh=dist_sq_thresh, max_colors=max_colors)


def clean_grid_majority(grid, gw, gh, protected_indices=None, passes=2):
    if protected_indices is None:
        protected_indices = set()
    cur = grid
    for _ in range(passes):
        nxt = [row[:] for row in cur]
        for y in range(1, gh - 1):
            r_prev = cur[y - 1]
            r_curr = cur[y]
            r_next = cur[y + 1]
            nxt_row = nxt[y]
            for x in range(1, gw - 1):
                c = r_curr[x]
                if c is None or c in protected_indices:
                    continue
                n0 = r_prev[x - 1]
                n1 = r_prev[x]
                n2 = r_prev[x + 1]
                n3 = r_curr[x - 1]
                n4 = r_curr[x + 1]
                n5 = r_next[x - 1]
                n6 = r_next[x]
                n7 = r_next[x + 1]
                same = (
                    (n0 == c) + (n1 == c) + (n2 == c) +
                    (n3 == c) + (n4 == c) +
                    (n5 == c) + (n6 == c) + (n7 == c)
                )
                if same <= 2:
                    counts = {}
                    for nc in (n0, n1, n2, n3, n4, n5, n6, n7):
                        if nc is not None:
                            counts[nc] = counts.get(nc, 0) + 1
                    if counts:
                        best_c, best_w = max(counts.items(), key=lambda item: item[1])
                        if best_w >= 5:
                            nxt_row[x] = best_c
        cur = nxt
    return cur


def dilate_mask_4(mask, w, h):
    out = [row[:] for row in mask]
    for y in range(h):
        row_m = mask[y]
        for x in range(w):
            if row_m[x]:
                if y > 0:
                    out[y - 1][x] = 1
                if y + 1 < h:
                    out[y + 1][x] = 1
                if x > 0:
                    out[y][x - 1] = 1
                if x + 1 < w:
                    out[y][x + 1] = 1
    return out


def thicken_dark_lines_in_grid(grid, gw, gh, dark_indices, base_dark_idx):
    if not dark_indices:
        return grid
    out = [row[:] for row in grid]
    for y in range(1, gh - 1):
        r_curr = grid[y]
        out_row = out[y]
        for x in range(1, gw - 1):
            c = r_curr[x]
            if c is None or c in dark_indices:
                continue
            has_solid_dark_neighbor = False
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if grid[ny][nx] in dark_indices:
                    d_cnt = (
                        (grid[ny - 1][nx] in dark_indices if ny > 0 else False) +
                        (grid[ny + 1][nx] in dark_indices if ny + 1 < gh else False) +
                        (grid[ny][nx - 1] in dark_indices if nx > 0 else False) +
                        (grid[ny][nx + 1] in dark_indices if nx + 1 < gw else False)
                    )
                    if d_cnt >= 1:
                        has_solid_dark_neighbor = True
                        break
            if has_solid_dark_neighbor:
                out_row[x] = base_dark_idx
    return out


def rdp_simplify(points, epsilon):
    n = len(points)
    if n < 3:
        return points
    stack = [(0, n - 1)]
    keep = [False] * n
    keep[0] = True
    keep[n - 1] = True
    hypot = math.hypot
    while stack:
        s_idx, e_idx = stack.pop()
        if e_idx - s_idx < 2:
            continue
        sx, sy = points[s_idx]
        ex, ey = points[e_idx]
        dx = ex - sx
        dy = ey - sy
        norm = hypot(dx, dy)
        max_dist = -1.0
        index = -1
        if norm == 0.0:
            for i in range(s_idx + 1, e_idx):
                px, py = points[i]
                dist = hypot(px - sx, py - sy)
                if dist > max_dist:
                    max_dist = dist
                    index = i
        else:
            inv_norm = 1.0 / norm
            c_term = ex * sy - ey * sx
            for i in range(s_idx + 1, e_idx):
                px, py = points[i]
                dist = abs(dy * px - dx * py + c_term) * inv_norm
                if dist > max_dist:
                    max_dist = dist
                    index = i
        if max_dist > epsilon and index != -1:
            keep[index] = True
            stack.append((s_idx, index))
            stack.append((index, e_idx))
    return [points[i] for i in range(n) if keep[i]]


def simplify_closed_polygon(poly, epsilon):
    n = len(poly)
    if n < 4:
        return poly
    p0x, p0y = poly[0]
    split_idx = 0
    max_d2 = -1.0
    for i in range(1, n):
        dx = poly[i][0] - p0x
        dy = poly[i][1] - p0y
        d2 = dx * dx + dy * dy
        if d2 > max_d2:
            max_d2 = d2
            split_idx = i
    if split_idx == 0:
        return poly
    p1 = rdp_simplify(poly[:split_idx + 1], epsilon)
    p2 = rdp_simplify(poly[split_idx:] + [poly[0]], epsilon)
    res = p1[:-1] + p2[:-1]
    return res if len(res) >= 3 else poly


def smooth_diagonal_stairs(pts, iterations=12, alpha=0.48):
    res = list(pts)
    one_minus = 1.0 - alpha
    half_alpha = 0.5 * alpha
    hypot = math.hypot
    for _ in range(iterations):
        n = len(res)
        if n < 4:
            break
        nxt = [None] * n
        for i in range(n):
            p_prev = res[i - 1]
            p0 = res[i]
            p_next = res[i + 1 if i + 1 < n else 0]
            v1x = p0[0] - p_prev[0]
            v1y = p0[1] - p_prev[1]
            v2x = p_next[0] - p0[0]
            v2y = p_next[1] - p0[1]
            l1 = hypot(v1x, v1y)
            l2 = hypot(v2x, v2y)
            if l1 > 0.0 and l2 > 0.0 and ((v1x * v2x + v1y * v2y) / (l1 * l2)) < -0.78:
                nxt[i] = p0
            else:
                nxt[i] = (
                    p0[0] * one_minus + (p_prev[0] + p_next[0]) * half_alpha,
                    p0[1] * one_minus + (p_prev[1] + p_next[1]) * half_alpha
                )
        res = nxt
    return res


def extract_contours(mask, w, h, scale_x, scale_y, off_x, off_y, epsilon=0.30, smooth_iters=12, round_digits=1):
    segments = {}

    for y in range(h + 1):
        row_above = mask[y - 1] if y > 0 else None
        row_below = mask[y] if y < h else None
        y2 = 2 * y
        for x in range(w + 1):
            tl = 1 if (row_above is not None and x > 0 and row_above[x - 1]) else 0
            tr = 1 if (row_above is not None and x < w and row_above[x]) else 0
            br = 1 if (row_below is not None and x < w and row_below[x]) else 0
            bl = 1 if (row_below is not None and x > 0 and row_below[x - 1]) else 0
            idx = (tl << 3) | (tr << 2) | (br << 1) | bl
            if idx == 0 or idx == 15:
                continue
            x2 = 2 * x
            top = (x2 + 1, y2)
            right = (x2 + 2, y2 + 1)
            bottom = (x2 + 1, y2 + 2)
            left = (x2, y2 + 1)
            if idx == 1:
                segments.setdefault(left, []).append(bottom)
            elif idx == 2:
                segments.setdefault(bottom, []).append(right)
            elif idx == 3:
                segments.setdefault(left, []).append(right)
            elif idx == 4:
                segments.setdefault(right, []).append(top)
            elif idx == 5:
                segments.setdefault(left, []).append(top)
                segments.setdefault(right, []).append(bottom)
            elif idx == 6:
                segments.setdefault(bottom, []).append(top)
            elif idx == 7:
                segments.setdefault(left, []).append(top)
            elif idx == 8:
                segments.setdefault(top, []).append(left)
            elif idx == 9:
                segments.setdefault(top, []).append(bottom)
            elif idx == 10:
                segments.setdefault(top, []).append(right)
                segments.setdefault(bottom, []).append(left)
            elif idx == 11:
                segments.setdefault(top, []).append(right)
            elif idx == 12:
                segments.setdefault(right, []).append(left)
            elif idx == 13:
                segments.setdefault(right, []).append(bottom)
            elif idx == 14:
                segments.setdefault(bottom, []).append(left)

    polygons = []
    while segments:
        start = next(iter(segments))
        chain = [start]
        curr = start
        while True:
            nxt_list = segments.get(curr)
            if not nxt_list:
                break
            nxt = nxt_list.pop()
            if not nxt_list:
                del segments[curr]
            if nxt == start:
                break
            chain.append(nxt)
            curr = nxt
            if len(chain) > 25000:
                break
        if len(chain) >= 5:
            pts = [((p[0] - 1) * 0.5, (p[1] - 1) * 0.5) for p in chain]
            if smooth_iters > 0:
                pts = smooth_diagonal_stairs(pts, iterations=smooth_iters, alpha=0.48)
            pts = simplify_closed_polygon(pts, epsilon)
            if len(pts) >= 3:
                if round_digits == 0:
                    scaled = [[int(round(off_x + px * scale_x)), int(round(off_y + py * scale_y))] for px, py in pts]
                else:
                    scaled = [[round(off_x + px * scale_x, round_digits), round(off_y + py * scale_y, round_digits)] for px, py in pts]
                polygons.append(scaled)
    return polygons


def vectorize_pil_image(
    im,
    grid_size=380,
    max_colors=11,
    epsilon=0.30,
    target_max=488.0,
    fixed_box=None,
    smooth_iters=12,
    passes=2,
    round_digits=1,
    fixed_palette=None,
    median_clean=False
):
    im = im.convert("RGBA")
    w0, h0 = im.size
    if w0 == 0 or h0 == 0:
        return []

    if fixed_box is None:
        up_scale = max(1.0, 512.0 / max(w0, h0))
        if up_scale > 1.05:
            im = im.resize((int(w0 * up_scale), int(h0 * up_scale)), Image.Resampling.BICUBIC)
        r_ch, g_ch, b_ch, a_ch = im.split()
        a_ch = a_ch.point(lambda p: 255 if p >= 210 else 0)
        im = Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))
        bbox = im.getbbox()
        if bbox:
            im = im.crop(bbox)
    else:
        im = im.crop(fixed_box)

    orig_w, orig_h = im.size
    if orig_w == 0 or orig_h == 0:
        return []

    fit_scale = min(target_max / orig_w, target_max / orig_h)
    final_w, final_h = orig_w * fit_scale, orig_h * fit_scale
    off_x, off_y = (512.0 - final_w) / 2.0, (512.0 - final_h) / 2.0

    g_scale = min(grid_size / orig_w, grid_size / orig_h)
    gw, gh = max(24, int(round(orig_w * g_scale))), max(24, int(round(orig_h * g_scale)))

    small = im.resize((gw, gh), Image.Resampling.BILINEAR)
    _, _, _, sa = small.split()
    rgb_img = small.convert("RGB")
    if median_clean:
        rgb_img = rgb_img.filter(ImageFilter.MedianFilter(size=3))

    a_pixels = list(sa.getdata())
    rgb_pixels = list(rgb_img.getdata())

    if fixed_palette is not None:
        palette = fixed_palette
    else:
        quantized = rgb_img.quantize(colors=max(20, max_colors * 3), method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        pal_raw = quantized.getpalette()
        q_pixels = list(quantized.getdata())
        all_counts = {}
        for idx_p, a_val in enumerate(a_pixels):
            if a_val < 215:
                continue
            c_idx = q_pixels[idx_p]
            rgb = (pal_raw[c_idx * 3], pal_raw[c_idx * 3 + 1], pal_raw[c_idx * 3 + 2])
            all_counts[rgb] = all_counts.get(rgb, 0) + 1
        if not all_counts:
            return []
        palette = extract_clean_palette(all_counts, dist_sq_thresh=1400, max_colors=max_colors)

    pal_cache = {}
    dark_pal_indices = {i for i, rgb in enumerate(palette) if _rgb_lum(rgb) < 105}
    white_pal_indices = {i for i, rgb in enumerate(palette) if _rgb_lum(rgb) > 235 and _rgb_sat(rgb) < 0.22}

    def nearest_pal_idx(r, g, b):
        key = (r >> 2, g >> 2, b >> 2)
        cached = pal_cache.get(key)
        if cached is not None:
            return cached
        best_i, best_d = 0, 9999999
        for i, (pr, pg, pb) in enumerate(palette):
            d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
            if d < best_d:
                best_d, best_i = d, i
        pal_cache[key] = best_i
        return best_i

    grid = [[None] * gw for _ in range(gh)]
    for y in range(gh):
        row_off = y * gw
        row_g = grid[y]
        for x in range(gw):
            idx_p = row_off + x
            a_val = a_pixels[idx_p]
            if a_val >= 175:
                r, g, b = rgb_pixels[idx_p]
                lum = r * 0.299 + g * 0.587 + b * 0.114
                if a_val < 210 and lum > 220:
                    continue
                row_g[x] = nearest_pal_idx(r, g, b)

    if passes > 0:
        grid = clean_grid_majority(grid, gw, gh, protected_indices=(dark_pal_indices | white_pal_indices), passes=passes)

    if dark_pal_indices:
        main_dark_idx = min(dark_pal_indices, key=lambda c: _rgb_lum(palette[c]))
        grid = thicken_dark_lines_in_grid(grid, gw, gh, dark_pal_indices, main_dark_idx)

    used_indices = {}
    for y in range(gh):
        for c_idx in grid[y]:
            if c_idx is not None:
                used_indices[c_idx] = used_indices.get(c_idx, 0) + 1
    if not used_indices:
        return []

    min_area = max(3, int(gw * gh * 0.0004))
    sorted_colors = sorted(
        [(c, cnt) for c, cnt in used_indices.items() if cnt >= min_area or c in dark_pal_indices or c in white_pal_indices],
        key=lambda item: item[1],
        reverse=True
    )
    if not sorted_colors:
        sorted_colors = sorted(used_indices.items(), key=lambda item: item[1], reverse=True)[:1]

    darkest_idx = min(
        [c for c, _ in sorted_colors],
        key=lambda c: _rgb_lum(palette[c])
    )
    dark_lum = _rgb_lum(palette[darkest_idx])
    has_dark_outline = dark_lum < 110

    scale_x = final_w / gw
    scale_y = final_h / gh
    shapes_items = []

    if has_dark_outline:
        base_idx = darkest_idx
        all_foreground_mask = [[1 if c is not None else 0 for c in row] for row in grid]
        layers_to_build = [(base_idx, all_foreground_mask)]

        non_dark = [(c, cnt) for c, cnt in sorted_colors if c != base_idx]
        non_dark.sort(key=lambda item: item[1], reverse=True)

        for idx_nd, (c_idx, _) in enumerate(non_dark):
            raw_mask = [[1 if c == c_idx else 0 for c in row] for row in grid]
            if (idx_nd < 2 or c_idx in white_pal_indices) and len(non_dark) > 1:
                dil = dilate_mask_4(raw_mask, gw, gh)
                merged_mask = [
                    [
                        1 if (raw_mask[y][x] or (dil[y][x] and grid[y][x] is not None and grid[y][x] not in dark_pal_indices and grid[y][x] != c_idx)) else 0
                        for x in range(gw)
                    ]
                    for y in range(gh)
                ]
                layers_to_build.append((c_idx, merged_mask))
            else:
                layers_to_build.append((c_idx, raw_mask))
    else:
        base_idx = sorted_colors[0][0]
        all_foreground_mask = [[1 if c is not None else 0 for c in row] for row in grid]
        layers_to_build = [(base_idx, all_foreground_mask)]
        for c_idx, _ in sorted_colors:
            if c_idx == base_idx:
                continue
            raw_mask = [[1 if c == c_idx else 0 for c in row] for row in grid]
            layers_to_build.append((c_idx, raw_mask))

    for c_idx, mask in reversed(layers_to_build):
        polys = extract_contours(mask, gw, gh, scale_x, scale_y, off_x, off_y, epsilon=epsilon, smooth_iters=smooth_iters, round_digits=round_digits)
        if not polys:
            continue
        group_items = []
        for poly in polys:
            n = len(poly)
            if n < 3:
                continue
            group_items.append({"ty": "sh", "ks": {"a": 0, "k": {"c": True, "v": poly, "i": [[0, 0]] * n, "o": [[0, 0]] * n}}})
        if group_items:
            r, g, b = palette[c_idx]
            color_norm = [round(r / 255.0, 3), round(g / 255.0, 3), round(b / 255.0, 3), 1]
            group_items.append({"ty": "fl", "c": {"a": 0, "k": color_norm}, "o": {"a": 0, "k": 100}, "r": 1})
            group_items.append({"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}})
            shapes_items.append({"ty": "gr", "it": group_items})
    return shapes_items


def vectorize_high_quality(img_bytes, grid_size=420, max_colors=12, epsilon=0.30, target_max=488.0, round_digits=1):
    im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    return vectorize_pil_image(im, grid_size=grid_size, max_colors=max_colors, epsilon=epsilon, target_max=target_max, smooth_iters=12, passes=2, round_digits=round_digits, median_clean=False)


def remove_solid_bg_if_opaque(frames):
    if not frames:
        return frames
    first = frames[0].convert("RGBA")
    alpha_extrema = first.split()[3].getextrema()
    if alpha_extrema[0] < 250:
        return [f.convert("RGBA") for f in frames]

    w, h = first.size
    px = first.load()
    corners = [px[0, 0][:3], px[w - 1, 0][:3], px[0, h - 1][:3], px[w - 1, h - 1][:3]]
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4
    max_diff = max((c[0] - bg_r) ** 2 + (c[1] - bg_g) ** 2 + (c[2] - bg_b) ** 2 for c in corners)
    if max_diff > 900:
        return [f.convert("RGBA") for f in frames]

    cleaned = []
    for f in frames:
        rgba = f.convert("RGBA")
        data = rgba.getdata()
        new_data = []
        for r, g, b, a in data:
            diff2 = (r - bg_r) ** 2 + (g - bg_g) ** 2 + (b - bg_b) ** 2
            if diff2 < 1800:
                new_data.append((r, g, b, 0))
            elif diff2 < 3600:
                new_data.append((r, g, b, 60))
            else:
                new_data.append((r, g, b, a))
        rgba.putdata(new_data)
        cleaned.append(rgba)
    return cleaned


def extract_animation_frames(raw_bytes, is_video=False, max_frames=24):
    frames = []
    durations_ms = []

    if is_video:
        if iio is None:
            raise RuntimeError("imageio не установлен для чтения MP4/WebM анимаций")
        meta = iio.immeta(raw_bytes, plugin="pyav")
        fps = float(meta.get("fps") or 30.0)
        # Используем 100% реальный FPS видео без искажения длительности цикла!
        step_ms = 1000.0 / max(1.0, fps)
        for idx, arr in enumerate(iio.imiter(raw_bytes, plugin="pyav")):
            if idx >= 120:
                break
            frames.append(Image.fromarray(arr).convert("RGBA"))
            durations_ms.append(step_ms)
    else:
        im = Image.open(io.BytesIO(raw_bytes))
        n_frames = min(120, getattr(im, "n_frames", 1))
        for idx in range(n_frames):
            im.seek(idx)
            frames.append(im.convert("RGBA").copy())
            raw_dur = float(im.info.get("duration", 40) or 40)
            if raw_dur < 15:
                raw_dur = 33.3
            durations_ms.append(raw_dur)

    if not frames:
        return [], 60

    total_ms = sum(durations_ms)
    total_ms = max(200.0, min(3000.0, total_ms))
    total_lottie_frames = max(14, min(180, int(round((total_ms / 1000.0) * 60.0))))

    if len(frames) > max_frames:
        n_src = len(frames)
        picked = [frames[min(n_src - 1, int(((i + 0.5) * n_src) / float(max_frames)))] for i in range(max_frames)]
        frames = picked

    frames = remove_solid_bg_if_opaque(frames)
    return frames, total_lottie_frames


def _collect_lottie_bounds(base_lottie):
    xs, ys = [], []

    def walk_shapes(items):
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            ty = it.get("ty")
            if ty == "gr":
                walk_shapes(it.get("it"))
            elif ty == "sh":
                k = it.get("ks", {}).get("k")
                if isinstance(k, dict):
                    verts = k.get("v", [])
                    for pt in verts:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            xs.append(float(pt[0]))
                            ys.append(float(pt[1]))
                elif isinstance(k, list):
                    for kf in k:
                        s_val = kf.get("s")
                        if isinstance(s_val, list) and s_val and isinstance(s_val[0], dict):
                            for pt in s_val[0].get("v", []):
                                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                                    xs.append(float(pt[0]))
                                    ys.append(float(pt[1]))

    for lyr in base_lottie.get("layers", []):
        if isinstance(lyr, dict):
            walk_shapes(lyr.get("shapes"))
    for asset in base_lottie.get("assets", []):
        if isinstance(asset, dict):
            for lyr in asset.get("layers", []):
                if isinstance(lyr, dict):
                    walk_shapes(lyr.get("shapes"))

    if len(xs) < 3 or len(ys) < 3:
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    if max_x - min_x < 4 or max_y - min_y < 4:
        return None
    return min_x, min_y, max_x, max_y


def wrap_lottie_with_effect(base_lottie, effect_id):
    orig_op = int(base_lottie.get("op", 120) or 120)
    orig_ip = int(base_lottie.get("ip", 0) or 0)
    orig_fr = float(base_lottie.get("fr", 60) or 60)
    dur_sec = max(0.3, min(3.0, (orig_op - orig_ip) / orig_fr))
    total_frames = max(18, min(180, int(round(dur_sec * 60.0))))

    pos_kf, scale_kf, rot_kf, op_kf = build_keyframes(effect_id, total_frames)
    orig_w = float(base_lottie.get("w", 512) or 512)
    orig_h = float(base_lottie.get("h", 512) or 512)
    fit_box = 512.0 if effect_id == "none" else 488.0

    bounds = _collect_lottie_bounds(base_lottie)
    if bounds is not None:
        min_x, min_y, max_x, max_y = bounds
        bw = max(1.0, max_x - min_x)
        bh = max(1.0, max_y - min_y)
        anchor_x = (min_x + max_x) / 2.0
        anchor_y = (min_y + max_y) / 2.0
        fit_scale = min(fit_box / bw, fit_box / bh) * 100.0
    else:
        anchor_x = orig_w / 2.0
        anchor_y = orig_h / 2.0
        fit_scale = min(fit_box / orig_w, fit_box / orig_h) * 100.0

    orig_layers = json.loads(json.dumps(base_lottie.get("layers", [])))
    used_inds = {lyr.get("ind") for lyr in orig_layers if isinstance(lyr.get("ind"), int)}
    ctrl_ind = (max(used_inds) + 1) if used_inds else 99999

    time_ratio = total_frames / float(max(1, orig_op - orig_ip))

    for lyr in orig_layers:
        if "parent" not in lyr or lyr["parent"] is None:
            lyr["parent"] = ctrl_ind
        lyr_ip = lyr.get("ip", orig_ip)
        lyr_op = lyr.get("op", orig_op)
        lyr["ip"] = int(round((lyr_ip - orig_ip) * time_ratio))
        lyr["op"] = max(lyr["ip"] + 1, int(round((lyr_op - orig_ip) * time_ratio)))
        lyr["st"] = int(round((lyr.get("st", orig_ip) - orig_ip) * time_ratio))

    ctrl_layer = {
        "ddd": 0, "ind": ctrl_ind, "ty": 3, "nm": "anim_controller", "sr": 1,
        "ks": {
            "o": {"a": 1, "k": op_kf},
            "r": {"a": 1, "k": rot_kf},
            "p": {"a": 1, "k": pos_kf},
            "a": {"a": 0, "k": [round(anchor_x, 1), round(anchor_y, 1)]},
            "s": {"a": 1, "k": [{**kf, "s": [round(kf["s"][0] * fit_scale / 100.0, 1), round(kf["s"][1] * fit_scale / 100.0, 1)]} for kf in scale_kf]}
        },
        "ao": 0, "ip": 0, "op": total_frames, "st": 0, "bm": 0
    }

    out_lottie = {
        "tgs": 1, "v": "5.7.4", "fr": 60, "ip": 0, "op": total_frames,
        "w": 512, "h": 512, "nm": "sticker", "ddd": 0,
        "assets": base_lottie.get("assets", []),
        "layers": [ctrl_layer] + orig_layers
    }
    return gzip.compress(json.dumps(out_lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)


def build_animated_gif_tgs(frames, total_frames, effect_id):
    target_max = 512.0 if effect_id == "none" else 488.0

    union_box = None
    for f in frames:
        b = f.getbbox()
        if b:
            if union_box is None:
                union_box = list(b)
            else:
                union_box[0] = min(union_box[0], b[0])
                union_box[1] = min(union_box[1], b[1])
                union_box[2] = max(union_box[2], b[2])
                union_box[3] = max(union_box[3], b[3])
    fixed_box = tuple(union_box) if union_box else None

    shared_pal_11 = build_shared_palette(frames, max_colors=11, dist_sq_thresh=1400)
    shared_pal_9 = build_shared_palette(frames, max_colors=9, dist_sq_thresh=1750)

    # Возвращаем пресет с высокой сеткой (230 -> 210), который давал 50.3 КБ на видео,
    # и плавным шагом кадров по реальной длительности (без искажения)
    presets = [
        (min(len(frames), 14), 225, shared_pal_11, 0.30, 1),
        (min(len(frames), 12), 210, shared_pal_11, 0.33, 0),
        (min(len(frames), 10), 195, shared_pal_11, 0.36, 0),
        (min(len(frames), 9), 180, shared_pal_9, 0.40, 0),
    ]

    best_tgs = None
    for max_f, grid_sz, pal_use, eps, r_digits in presets:
        n_src = len(frames)
        if n_src > max_f:
            sub_frames = [frames[min(n_src - 1, int(((i + 0.5) * n_src) / float(max_f)))] for i in range(max_f)]
        else:
            sub_frames = frames

        n_f = len(sub_frames)
        ticks_per_frame = max(2, int(round(total_frames / float(max(1, n_f)))))
        aligned_total = ticks_per_frame * n_f
        pos_kf_use, scale_kf_use, rot_kf_use, op_kf_use = build_keyframes(effect_id, aligned_total)

        ctrl_layer = {
            "ddd": 0, "ind": 9999, "ty": 3, "nm": "anim_controller", "sr": 1,
            "ks": {
                "o": {"a": 1, "k": op_kf_use},
                "r": {"a": 1, "k": rot_kf_use},
                "p": {"a": 1, "k": pos_kf_use},
                "a": {"a": 0, "k": [256, 256]},
                "s": {"a": 1, "k": scale_kf_use}
            },
            "ao": 0, "ip": 0, "op": aligned_total, "st": 0, "bm": 0
        }

        layers = [ctrl_layer]
        for idx, frm in enumerate(sub_frames):
            shapes = vectorize_pil_image(
                frm,
                grid_size=grid_sz,
                max_colors=len(pal_use),
                epsilon=eps,
                target_max=target_max,
                fixed_box=fixed_box,
                smooth_iters=12,
                passes=2,
                round_digits=r_digits,
                fixed_palette=pal_use,
                median_clean=False
            )
            if not shapes:
                shapes = [{
                    "ty": "gr",
                    "it": [
                        {"ty": "rc", "p": {"a": 0, "k": [256, 256]}, "s": {"a": 0, "k": [2, 2]}, "r": {"a": 0, "k": 0}},
                        {"ty": "fl", "c": {"a": 0, "k": [0, 0, 0, 1]}, "o": {"a": 0, "k": 0}},
                        {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 0}}
                    ]
                }]

            ip_f = idx * ticks_per_frame
            op_f = (idx + 1) * ticks_per_frame

            layers.append({
                "ddd": 0, "ind": idx + 1, "parent": 9999, "ty": 4,
                "nm": f"f_{idx}", "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [256, 256]},
                    "a": {"a": 0, "k": [256, 256]},
                    "s": {"a": 0, "k": [100, 100]}
                },
                "ao": 0, "shapes": shapes, "ip": ip_f, "op": op_f, "st": 0, "bm": 0
            })

        lottie = {
            "tgs": 1, "v": "5.7.4", "fr": 60, "ip": 0, "op": aligned_total,
            "w": 512, "h": 512, "nm": "sticker", "ddd": 0, "assets": [],
            "layers": layers
        }
        gz = gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)
        best_tgs = gz
        if len(gz) <= 62 * 1024:
            break
    return best_tgs


def generate_tgs(source_entry, effect_id):
    src_type, payload = source_entry
    if src_type == "lottie":
        return wrap_lottie_with_effect(payload, effect_id)
    if src_type == "gif_frames":
        frames, total_frames = payload
        return build_animated_gif_tgs(frames, total_frames, effect_id)

    total_frames = 120
    pos_kf, scale_kf, rot_kf, op_kf = build_keyframes(effect_id, total_frames)
    presets = [
        (420, 12, 0.30, 1),
        (360, 10, 0.36, 1),
        (310, 9, 0.44, 1),
        (260, 8, 0.52, 0),
    ]
    target_max = 512.0 if effect_id == "none" else 488.0

    best_tgs = None
    for grid_sz, max_c, eps, r_digits in presets:
        shapes = vectorize_high_quality(payload, grid_size=grid_sz, max_colors=max_c, epsilon=eps, target_max=target_max, round_digits=r_digits)
        lottie = {
            "tgs": 1, "v": "5.7.4", "fr": 60, "ip": 0, "op": total_frames,
            "w": 512, "h": 512, "nm": "sticker", "ddd": 0, "assets": [],
            "layers": [{
                "ddd": 0, "ind": 1, "ty": 4, "nm": "vector_layer", "sr": 1,
                "ks": {"o": {"a": 1, "k": op_kf}, "r": {"a": 1, "k": rot_kf}, "p": {"a": 1, "k": pos_kf}, "a": {"a": 0, "k": [256, 256]}, "s": {"a": 1, "k": scale_kf}},
                "ao": 0, "shapes": shapes, "ip": 0, "op": total_frames, "st": 0, "bm": 0
            }]
        }
        gz = gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)
        best_tgs = gz
        if len(gz) <= 62 * 1024:
            break
    return best_tgs
