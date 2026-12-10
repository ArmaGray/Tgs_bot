import os, io, json, gzip, math, time, tempfile, threading, urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image, ImageFilter, ImageEnhance
import numpy as np

try:
    import cv2
except Exception:
    cv2 = None

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *a): pass

threading.Thread(
    target=lambda: HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Health).serve_forever(),
    daemon=True
).start()

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
USERS = {473133388, 6829293240} | {int(x) for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip().isdigit()}
IMGS, ANIMS = {}, {}

EFFS = [
    ("static", "🖼 Статика (без анимации)"),
    ("pulse", "💓 Пульс"), ("bounce", "🏀 Прыжок"), ("spin", "🌀 Вращение"), ("shake", "🫨 Тряска"),
    ("float", "🎈 Парение"), ("jelly", "🍮 Желе"), ("pendulum", "🔔 Маятник"), ("heartbeat", "❤️ Сердце"),
    ("wobble", "🥴 Покачивание"), ("zoom_in", "🔍 Наезд"), ("swing", "🪢 Качели"), ("tada", "🎉 Та-дам"),
    ("rubber", "🧶 Резинка"), ("dance", "💃 Танец"), ("vibrate", "📳 Вибрация"), ("glitch", "👾 Глитч"),
    ("blink", "✨ Мерцание"), ("breathe", "🧘 Дыхание"), ("nod", "🙂 Кивок"), ("headshake", "🙅 Нет-нет"),
    ("hop", "🐇 Подскок"), ("roll", "🛞 Перекат"), ("orbit", "🪐 Орбита"), ("figure8", "♾ Восьмёрка"),
    ("spiral", "🐚 Спираль"), ("spring", "🌀 Пружина"), ("squash", "🥞 Сплющивание"), ("stretch", "🦒 Вытягивание"),
    ("drunk", "🍻 Шатание"), ("alarm", "⏰ Будильник"), ("rocket", "🚀 Ракета"), ("ufo", "🛸 НЛО"),
    ("emo_anger", "😡 Злость"), ("emo_fear", "😱 Страх"), ("emo_joy", "😄 Радость"), ("emo_sadness", "😢 Грусть"),
    ("emo_surprise", "😲 Удивление"), ("emo_shyness", "😳 Смущение"), ("emo_pride", "😎 Гордость"), ("emo_panic", "🤯 Паника")
]

def clean_bg(arr, tol=36):
    h, w, _ = arr.shape
    al = arr[:, :, 3].copy()
    if np.min(al) < 128:
        return arr
    rgb = arr[:, :, :3].astype(np.int16)
    bg = np.median(np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]]), axis=0)
    msk = np.max(np.abs(rgb - bg), axis=2) <= tol
    vis = np.zeros((h, w), dtype=bool)
    st = (
        [(0, x) for x in range(w) if msk[0, x]] +
        [(h - 1, x) for x in range(w) if msk[h - 1, x]] +
        [(y, 0) for y in range(h) if msk[y, 0]] +
        [(y, w - 1) for y in range(h) if msk[y, w - 1]]
    )
    while st:
        y, x = st.pop()
        if vis[y, x]:
            continue
        vis[y, x], al[y, x] = True, 0
        for ny in range(max(0, y - 1), min(h, y + 2)):
            for nx in range(max(0, x - 1), min(w, x + 2)):
                if not vis[ny, nx] and msk[ny, nx]:
                    st.append((ny, nx))
    out = arr.copy()
    out[:, :, 3] = al
    return out

def prep_image(raw, auto_bg=True, soft=False, outline=False):
    im = Image.open(io.BytesIO(raw)).convert("RGBA")
    if auto_bg:
        im = Image.fromarray(clean_bg(np.array(im)))
    if im.getbbox():
        im = im.crop(im.getbbox())
    if soft:
        im = im.filter(ImageFilter.SMOOTH_MORE)
        im = ImageEnhance.Color(im).enhance(1.08)
    if outline:
        a = np.array(im.split()[3])
        dil = np.array(Image.fromarray(a).filter(ImageFilter.MaxFilter(5)))
        edge = (dil > 128) & (a <= 128)
        out_arr = np.array(im)
        out_arr[edge] = [255, 255, 255, 255]
        im = Image.fromarray(out_arr)
    return im

def make_static_webp(raw, size=512, auto_bg=True, soft=False, outline=False):
    im = prep_image(raw, auto_bg=auto_bg, soft=soft, outline=outline)
    ow, oh = im.size
    if not ow or not oh:
        return b""
    pad = round(size * 0.04)
    target = size - pad * 2
    scale = min(target / ow, target / oh)
    nw, nh = max(1, round(ow * scale)), max(1, round(oh * scale))
    resample = Image.Resampling.LANCZOS if soft else Image.Resampling.NEAREST
    resized = im.resize((nw, nh), resample)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(resized, ((size - nw) // 2, (size - nh) // 2), resized)
    buf = io.BytesIO()
    canvas.save(buf, format="WEBP", lossless=True, quality=100, method=6)
    return buf.getvalue()

def vectorize(raw, gsz=180, mc=9, auto_bg=True, soft=False, outline=False):
    im = prep_image(raw, auto_bg=auto_bg, soft=soft, outline=outline)
    ow, oh = im.size
    if not ow or not oh:
        return []
    fs = min(468.0 / ow, 468.0 / oh)
    fw, fh = ow * fs, oh * fs
    ox, oy = (512.0 - fw) / 2.0, (512.0 - fh) / 2.0
    gs = min(gsz / ow, gsz / oh)
    gw, gh = max(14, round(ow * gs)), max(14, round(oh * gs))
    resample = Image.Resampling.LANCZOS if soft else Image.Resampling.NEAREST
    pxs = list(im.resize((gw, gh), resample).getdata())
    cnt, qg = {}, [[None] * gw for _ in range(gh)]
    qstep = 16 if soft else 24
    for y in range(gh):
        for x in range(gw):
            r, g, b, a = pxs[y * gw + x]
            if a >= 105:
                c = (
                    min(255, round(r / qstep) * qstep),
                    min(255, round(g / qstep) * qstep),
                    min(255, round(b / qstep) * qstep)
                )
                qg[y][x] = c
                cnt[c] = cnt.get(c, 0) + 1
    if not cnt:
        return []
    pal = [c for c, _ in sorted(cnt.items(), key=lambda i: i[1], reverse=True)[:mc]]
    mg = [
        [min(pal, key=lambda p: sum((qg[y][x][k] - p[k]) ** 2 for k in range(3))) if qg[y][x] else None for x in range(gw)]
        for y in range(gh)
    ]
    sx, sy, shapes = fw / gw, fh / gh, []
    for col in pal:
        items = []
        for y in range(gh):
            x = 0
            while x < gw:
                if mg[y][x] == col:
                    x0 = x
                    while x < gw and mg[y][x] == col:
                        x += 1
                    p0 = [round(ox + x0 * sx, 1), round(oy + y * sy, 1)]
                    p1 = [round(ox + x * sx + 0.4, 1), round(oy + (y + 1) * sy + 0.4, 1)]
                    items.append({
                        "ty": "sh",
                        "ks": {"a": 0, "k": {"c": True, "v": [p0, [p1[0], p0[1]], p1, [p0[0], p1[1]]], "i": [[0, 0]] * 4, "o": [[0, 0]] * 4}}
                    })
                else:
                    x += 1
        if items:
            items.append({"ty": "fl", "c": {"a": 0, "k": [round(col[0] / 255, 3), round(col[1] / 255, 3), round(col[2] / 255, 3), 1]}, "o": {"a": 0, "k": 100}, "r": 1})
            items.append({"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}})
            shapes.append({"ty": "gr", "it": items})
    return shapes

def make_tgs(raw, eff, auto_bg=True, gsz=180, soft=False, outline=False):
    pk, sk, rk, ok = [], [], [], []
    for i in range(49):
        t, p, ang = int(round(i * 120 / 48)), i / 48.0, 2.0 * math.pi * (i / 48.0)
        px, py, sx, sy, rot, op = 256.0, 256.0, 100.0, 100.0, 0.0, 100.0
        if eff == "static": pass
        elif eff == "pulse": sx = sy = 100.0 + 14.0 * math.sin(ang * 2)
        elif eff == "bounce": py = 256.0 - 42.0 * abs(math.sin(ang * 2)); sx, sy = 100.0 + 11.0 * math.cos(ang * 4), 100.0 - 11.0 * math.cos(ang * 4)
        elif eff == "spin": rot, sx, sy = 360.0 * p, 88.0, 88.0
        elif eff == "shake": px, rot = 256.0 + 24.0 * math.sin(ang * 8), 7.0 * math.sin(ang * 8)
        elif eff == "float": py, rot = 256.0 + 26.0 * math.sin(ang), 6.0 * math.cos(ang)
        elif eff == "jelly": sx, sy = 100.0 + 18.0 * math.sin(ang * 3), 100.0 - 18.0 * math.sin(ang * 3)
        elif eff == "pendulum": rot, px = 24.0 * math.sin(ang * 2), 256.0 + 16.0 * math.sin(ang * 2)
        elif eff == "heartbeat": sx = sy = 96.0 + 18.0 * (math.exp(-((p * 2 % 1 - 0.25) ** 2) / 0.01) + 0.65 * math.exp(-((p * 2 % 1 - 0.45) ** 2) / 0.01))
        elif eff == "wobble": px, rot = 256.0 + 28.0 * math.sin(ang * 2), 16.0 * math.sin(ang * 2)
        elif eff == "zoom_in": sx = sy = 78.0 + 28.0 * (0.5 - 0.5 * math.cos(ang))
        elif eff == "swing": rot, px = 22.0 * math.sin(ang), 256.0 + 24.0 * math.sin(ang)
        elif eff == "tada": sx = sy = 98.0 + 14.0 * math.sin(ang * 2); rot = 15.0 * math.sin(ang * 6)
        elif eff == "rubber": sx, sy = 100.0 + 24.0 * math.sin(ang * 2), 100.0 - 20.0 * math.sin(ang * 2)
        elif eff == "dance": px, py, rot = 256.0 + 26.0 * math.sin(ang * 2), 256.0 - 22.0 * abs(math.cos(ang * 2)), 16.0 * math.sin(ang * 2)
        elif eff == "vibrate": px, py = 256.0 + 14.0 * math.sin(ang * 12), 256.0 + 14.0 * math.cos(ang * 12)
        elif eff == "glitch": px, sx = 256.0 + (28.0 if i % 4 == 1 else (-24.0 if i % 6 == 2 else 0.0)), (112.0 if i % 5 == 0 else 96.0)
        elif eff == "blink": op = 45.0 + 55.0 * math.cos(ang * 3)
        elif eff == "breathe": sx = sy = 92.0 + 14.0 * (0.5 - 0.5 * math.cos(ang))
        elif eff == "nod": py, sy = 256.0 + 28.0 * math.sin(ang * 3), 100.0 - 12.0 * math.sin(ang * 3)
        elif eff == "headshake": px, rot = 256.0 + 28.0 * math.sin(ang * 4), 8.0 * math.sin(ang * 4)
        elif eff == "hop": py, px = 256.0 - 40.0 * abs(math.sin(ang * 3)), 256.0 + 24.0 * math.sin(ang)
        elif eff == "roll": px, rot = 256.0 + 40.0 * math.sin(ang), 45.0 * math.sin(ang)
        elif eff == "orbit": px, py = 256.0 + 30.0 * math.cos(ang), 256.0 + 30.0 * math.sin(ang)
        elif eff == "figure8": px, py = 256.0 + 36.0 * math.sin(ang), 256.0 + 24.0 * math.sin(ang * 2)
        elif eff == "spiral": r = 32.0 * math.sin(ang); px, py = 256.0 + r * math.cos(ang * 2), 256.0 + r * math.sin(ang * 2)
        elif eff == "spring": py, sy = 256.0 + 38.0 * math.sin(ang * 3) * (1.0 - 0.35 * p), 100.0 + 18.0 * math.cos(ang * 3)
        elif eff == "squash": sx, sy = 100.0 + 24.0 * (0.5 - 0.5 * math.cos(ang * 2)), 100.0 - 22.0 * (0.5 - 0.5 * math.cos(ang * 2))
        elif eff == "stretch": sx, sy = 100.0 - 20.0 * (0.5 - 0.5 * math.cos(ang * 2)), 100.0 + 24.0 * (0.5 - 0.5 * math.cos(ang * 2))
        elif eff == "drunk": px, py, rot = 256.0 + 30.0 * math.sin(ang), 256.0 + 18.0 * math.cos(ang * 2), 20.0 * math.sin(ang + 0.5)
        elif eff == "alarm": rot, py = 20.0 * math.sin(ang * 10), 256.0 - 18.0 * abs(math.sin(ang * 5))
        elif eff == "rocket": py, px = 256.0 - 46.0 * (0.5 - 0.5 * math.cos(ang)), 256.0 + 10.0 * math.sin(ang * 10)
        elif eff == "ufo": px, py, rot = 256.0 + 38.0 * math.sin(ang), 256.0 + 18.0 * math.sin(ang * 3), 14.0 * math.cos(ang)
        elif eff == "emo_anger": sw = 0.5 - 0.5 * math.cos(ang); px, sx, sy, rot = 256.0 + 22.0 * sw * math.sin(ang * 16), 100.0 + 14.0 * sw, 100.0 + 11.0 * sw, 6.0 * math.sin(ang * 16)
        elif eff == "emo_fear": cr = 0.5 - 0.5 * math.cos(ang); py, sx, sy, px = 256.0 + 30.0 * cr, 100.0 + 14.0 * cr, 100.0 - 20.0 * cr, 256.0 + 6.0 * math.sin(ang * 20)
        elif eff == "emo_joy": py, sx, sy, rot = 256.0 - 42.0 * abs(math.sin(ang * 3)), 100.0 + 12.0 * math.cos(ang * 6), 100.0 - 12.0 * math.cos(ang * 6), 11.0 * math.sin(ang * 3)
        elif eff == "emo_sadness": d = 0.5 - 0.5 * math.cos(ang); py, sx, sy, rot = 256.0 + 34.0 * d, 100.0 + 16.0 * d, 100.0 - 20.0 * d, -12.0 * d
        elif eff == "emo_surprise": j = max(0.0, math.sin(ang)); py, sx, sy = 256.0 - 46.0 * j, 100.0 - 14.0 * j, 100.0 + 18.0 * j
        elif eff == "emo_shyness": sh = 0.5 - 0.5 * math.cos(ang); sx = sy = 100.0 - 20.0 * sh; px, py, rot = 256.0 - 22.0 * sh, 256.0 + 24.0 * sh, -15.0 * sh
        elif eff == "emo_pride": pf = 0.5 - 0.5 * math.cos(ang); py, sx, sy, rot = 256.0 - 28.0 * pf, 100.0 - 7.0 * pf, 100.0 + 16.0 * pf, -11.0 * pf
        elif eff == "emo_panic": px, py, rot = 256.0 + 36.0 * math.sin(ang * 3), 256.0 - 22.0 * abs(math.sin(ang * 6)), 22.0 * math.cos(ang * 3)
        ease = {"i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}}
        pk.append({"t": t, "s": [round(px, 1), round(py, 1)], **ease})
        sk.append({"t": t, "s": [round(sx * 0.92, 1), round(sy * 0.92, 1)], **ease})
        rk.append({"t": t, "s": [round(rot, 1)], **ease})
        ok.append({"t": t, "s": [round(op, 1)], **ease})
    pk[-1] = {"t": 120, "s": pk[0]["s"]}
    sk[-1] = {"t": 120, "s": sk[0]["s"]}
    rk[-1] = {"t": 120, "s": rk[0]["s"]}
    ok[-1] = {"t": 120, "s": ok[0]["s"]}
    best = None
    presets = [(24, 16), (24, 12)] if gsz == 24 else [(180, 12), (140, 9), (110, 7), (80, 5)]
    for cur_g, mc in presets:
        lottie = {
            "v": "5.7.4", "fr": 60, "ip": 0, "op": 120, "w": 512, "h": 512, "nm": "tgs", "ddd": 0, "assets": [],
            "layers": [{
                "ddd": 0, "ind": 1, "ty": 4, "nm": "v", "sr": 1,
                "ks": {"o": {"a": 1, "k": ok}, "r": {"a": 1, "k": rk}, "p": {"a": 1, "k": pk}, "a": {"a": 0, "k": [256, 256]}, "s": {"a": 1, "k": sk}},
                "ao": 0, "shapes": vectorize(raw, cur_g, mc, auto_bg, soft, outline), "ip": 0, "op": 120, "st": 0, "bm": 0
            }]
        }
        best = gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8"), compresslevel=9)
        if len(best) <= 58 * 1024:
            break
    return best

def extract_frames(raw, is_gif=True):
    frames, durs = [], []
    if is_gif:
        im = Image.open(io.BytesIO(raw))
        n = getattr(im, "n_frames", 1)
        step = max(1, math.ceil(n / 32))
        for i in range(0, n, step):
            im.seek(i)
            durs.append((im.info.get("duration", 60) or 60) * step)
            frames.append(im.convert("RGBA"))
    elif cv2:
        with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
            tmp.write(raw)
            tmp.flush()
            cap = cv2.VideoCapture(tmp.name)
            step = max(1, math.ceil((cap.get(cv2.CAP_PROP_FRAME_COUNT) or 30) / 32))
            sfps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            i = 0
            while True:
                ret, fr = cap.read()
                if not ret:
                    break
                if i % step == 0:
                    frames.append(Image.fromarray(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB)).convert("RGBA"))
                    durs.append((1000.0 / sfps) * step)
                i += 1
            cap.release()
    if not frames:
        return [], 20
    return frames, max(8, min(60, round(1000.0 / max(20.0, min(200.0, sum(durs) / len(durs))))))

def make_pixel_tgs(frames, fps=20, gn=24, rbg=True, soft=False, outline=False):
    cleaned = []
    for f in frames:
        arr = clean_bg(np.array(f)) if rbg else np.array(f)
        im = Image.fromarray(arr)
        if soft:
            im = im.filter(ImageFilter.SMOOTH_MORE)
        if outline:
            a = np.array(im.split()[3])
            dil = np.array(Image.fromarray(a).filter(ImageFilter.MaxFilter(5)))
            edge = (dil > 128) & (a <= 128)
            out_arr = np.array(im)
            out_arr[edge] = [255, 255, 255, 255]
            im = Image.fromarray(out_arr)
        cleaned.append(np.array(im))
    best = None
    resample = Image.Resampling.LANCZOS if soft else Image.Resampling.NEAREST
    for mc in (12, 8, 5):
        layers, csz = [], 464.0 / gn
        for idx, arr in enumerate(cleaned):
            im = Image.fromarray(arr).resize((gn, gn), resample)
            a = np.array(im)
            ys, xs = np.where(a[:, :, 3] >= 128)
            cnt = {}
            for y, x in zip(ys, xs):
                c = tuple(int(round(a[y, x, k] / 24) * 24) for k in range(3))
                cnt[c] = cnt.get(c, 0) + 1
            if not cnt:
                continue
            pal = [c for c, _ in sorted(cnt.items(), key=lambda i: i[1], reverse=True)[:mc]]
            shapes = []
            for r, g, b in pal:
                items = []
                for y, x in zip(ys, xs):
                    if min(pal, key=lambda p: sum((a[y, x, k] - p[k]) ** 2 for k in range(3))) == (r, g, b):
                        x0, y0 = round(24 + x * csz, 1), round(24 + y * csz, 1)
                        x1, y1 = round(24 + (x + 1) * csz + 0.3, 1), round(24 + (y + 1) * csz + 0.3, 1)
                        items.append({
                            "ty": "sh",
                            "ks": {"a": 0, "k": {"c": True, "v": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "i": [[0, 0]] * 4, "o": [[0, 0]] * 4}}
                        })
                if items:
                    items.append({"ty": "fl", "c": {"a": 0, "k": [round(r / 255, 3), round(g / 255, 3), round(b / 255, 3), 1]}, "o": {"a": 0, "k": 100}, "r": 1})
                    items.append({"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}})
                    shapes.append({"ty": "gr", "it": items})
            layers.append({
                "ddd": 0, "ind": idx + 1, "ty": 4, "nm": f"f{idx}", "sr": 1,
                "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0}, "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}},
                "ao": 0, "shapes": shapes, "ip": idx, "op": idx + 1, "st": 0, "bm": 0
            })
        best = gzip.compress(json.dumps({
            "v": "5.7.4", "fr": fps, "ip": 0, "op": max(1, len(cleaned)), "w": 512, "h": 512, "nm": "px", "ddd": 0, "assets": [], "layers": layers
        }, separators=(",", ":")).encode("utf-8"), compresslevel=9)
        if len(best) <= 58 * 1024:
            break
    return best

def make_gif_from_frames(frames, fps=15, size=256, rbg=True, soft=False, outline=False):
    out_frames = []
    resample = Image.Resampling.LANCZOS if soft else Image.Resampling.NEAREST
    for f in frames:
        arr = clean_bg(np.array(f)) if rbg else np.array(f)
        im = Image.fromarray(arr)
        if soft:
            im = im.filter(ImageFilter.SMOOTH_MORE)
        if outline:
            a = np.array(im.split()[3])
            dil = np.array(Image.fromarray(a).filter(ImageFilter.MaxFilter(5)))
            edge = (dil > 128) & (a <= 128)
            out_arr = np.array(im)
            out_arr[edge] = [255, 255, 255, 255]
            im = Image.fromarray(out_arr)
        ow, oh = im.size
        if ow and oh:
            sc = min((size - 8) / ow, (size - 8) / oh)
            nw, nh = max(1, round(ow * sc)), max(1, round(oh * sc))
            rz = im.resize((nw, nh), resample)
            cv = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            cv.paste(rz, ((size - nw) // 2, (size - nh) // 2), rz)
            out_frames.append(cv.convert("P", palette=Image.Palette.ADAPTIVE, colors=255))
    if not out_frames:
        return b""
    buf = io.BytesIO()
    dur = max(20, round(1000 / max(1, fps)))
    out_frames[0].save(
        buf, format="GIF", save_all=True, append_images=out_frames[1:],
        duration=dur, loop=0, disposal=2, optimize=True
    )
    return buf.getvalue()

def tg(method, data=None, files=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if files:
        b = f"----B{int(time.time() * 1000)}"
        body = bytearray()
        for k, v in (data or {}).items():
            body.extend(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        for k, (fn, c, m) in files.items():
            body.extend(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fn}\"\r\nContent-Type: {m}\r\n\r\n".encode() + c + b"\r\n")
        body.extend(f"--{b}--\r\n".encode())
        req = urllib.request.Request(url, data=bytes(body), headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        req = urllib.request.Request(url, data=json.dumps(data or {}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode())

def img_kb(st, page=0):
    bg, g24, soft, outl = st.get("bg", True), st.get("g24", False), st.get("soft", False), st.get("outl", False)
    rows = [
        [
            {"text": "✂️ Фон: ВКЛ" if bg else "🖼 Фон: ВЫКЛ", "callback_data": f"ib:{page}"},
            {"text": "🟦 Сетка 24×24" if g24 else "🔷 Детализация", "callback_data": f"ig:{page}"}
        ],
        [
            {"text": "✨ Мягче: ВКЛ" if soft else "✨ Мягче: ВЫКЛ", "callback_data": f"is:{page}"},
            {"text": "🤍 Обводка: ВКЛ" if outl else "🤍 Обводка: ВЫКЛ", "callback_data": f"io:{page}"}
        ],
        [
            {"text": "🖼 WEBP 512 (Стикер)", "callback_data": "st:512"},
            {"text": "😀 WEBP 100 (Эмодзи)", "callback_data": "st:100"}
        ]
    ]
    ch = EFFS[page * 10:(page + 1) * 10]
    for i in range(0, len(ch), 2):
        rows.append([{"text": l, "callback_data": f"e:{e}"} for e, l in ch[i:i + 2]])
    nav = []
    if page > 0:
        nav.append({"text": "◀️", "callback_data": f"p:{page - 1}"})
    nav.append({"text": f"{page + 1}/5", "callback_data": "no"})
    if page < 4:
        nav.append({"text": "▶️", "callback_data": f"p:{page + 1}"})
    rows.append(nav)
    return {"inline_keyboard": rows}

def anim_kb(st):
    gn, bg, soft, outl = st.get("gn", 24), st.get("bg", True), st.get("soft", False), st.get("outl", False)
    return {"inline_keyboard": [
        [{"text": f"{'✅ ' if gn == g else ''}{g}×{g}", "callback_data": f"g:{g}"} for g in (20, 24, 28)],
        [
            {"text": "✂️ Фон: ВКЛ" if bg else "🖼 Фон: ВЫКЛ", "callback_data": "abg"},
            {"text": "✨ Мягче" if soft else "▫️ Чётко", "callback_data": "asoft"},
            {"text": "🤍 Обводка" if outl else "➖ Без обводки", "callback_data": "aoutl"}
        ],
        [
            {"text": "🎬 Пересобрать .TGS", "callback_data": "atgs"},
            {"text": "🎞 Сделать GIF", "callback_data": "agif"}
        ]
    ]}

def main():
    if not TOKEN:
        return
    try:
        tg("deleteWebhook", {"drop_pending_updates": False})
    except Exception:
        pass
    off = 0
    while True:
        try:
            for u in tg("getUpdates", {"offset": off, "timeout": 25}).get("result", []):
                off = u["update_id"] + 1
                if "message" in u:
                    m = u["message"]
                    uid, cid = m.get("from", {}).get("id"), m["chat"]["id"]
                    if uid not in USERS:
                        continue
                    if (m.get("text") or "").startswith("/start"):
                        tg("sendMessage", {
                            "chat_id": cid,
                            "text": "👋 Отправьте картинку (PNG/WEBP/JPG) для создания статики (512/100 WEBP) или анимации (.TGS), либо GIF/видео для конвертации в .TGS и GIF!"
                        })
                        continue
                    fid, mode = None, None
                    if "animation" in m:
                        fid, mode = m["animation"]["file_id"], "gif"
                    elif "video" in m:
                        fid, mode = m["video"]["file_id"], "vid"
                    elif "sticker" in m:
                        s = m["sticker"]
                        fid, mode = s["file_id"], ("vid" if s.get("is_video") else ("img" if not s.get("is_animated") else None))
                    elif "document" in m:
                        d = m["document"]
                        mt, fn = d.get("mime_type", ""), d.get("file_name", "").lower()
                        if mt == "image/gif" or fn.endswith(".gif"):
                            fid, mode = d["file_id"], "gif"
                        elif mt.startswith("video/") or fn.endswith((".mp4", ".webm")):
                            fid, mode = d["file_id"], "vid"
                        elif mt.startswith("image/"):
                            fid, mode = d["file_id"], "img"
                    elif "photo" in m:
                        fid, mode = m["photo"][-1]["file_id"], "img"

                    if fid and mode == "img":
                        fp = tg("getFile", {"file_id": fid})["result"]["file_path"]
                        raw = urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{fp}").read()
                        IMGS[uid] = {"raw": raw, "bg": True, "g24": False, "soft": False, "outl": False}
                        tg("sendMessage", {"chat_id": cid, "text": "🎨 Настройте параметры и выберите статику или анимацию:", "reply_markup": img_kb(IMGS[uid], 0)})
                    elif fid and mode in ("gif", "vid"):
                        wm = tg("sendMessage", {"chat_id": cid, "text": "⏳ Обрабатываю кадры..."})
                        fp = tg("getFile", {"file_id": fid})["result"]["file_path"]
                        raw = urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{fp}").read()
                        fr, fps = extract_frames(raw, mode == "gif" or fp.endswith(".gif"))
                        if fr:
                            ANIMS[uid] = {"fr": fr, "fps": fps, "gn": 24, "bg": True, "soft": False, "outl": False}
                            tgs = make_pixel_tgs(fr, fps, 24, True, False, False)
                            tg("deleteMessage", {"chat_id": cid, "message_id": wm["result"]["message_id"]})
                            tg("sendSticker", {"chat_id": cid}, {"sticker": ("a.tgs", tgs, "application/x-tgsticker")})
                            tg("sendMessage", {"chat_id": cid, "text": "⚙️ Настройки .TGS / GIF:", "reply_markup": anim_kb(ANIMS[uid])})

                elif "callback_query" in u:
                    c = u["callback_query"]
                    uid, cid, mid, d = c["from"]["id"], c["message"]["chat"]["id"], c["message"]["message_id"], c.get("data", "")
                    if uid not in USERS:
                        continue
                    if d.startswith("p:") and uid in IMGS:
                        tg("editMessageReplyMarkup", {"chat_id": cid, "message_id": mid, "reply_markup": img_kb(IMGS[uid], int(d[2:]))})
                    elif d.startswith(("ib:", "ig:", "is:", "io:")) and uid in IMGS:
                        st = IMGS[uid]
                        key = {"ib": "bg", "ig": "g24", "is": "soft", "io": "outl"}[d[:2]]
                        st[key] = not st[key]
                        tg("editMessageReplyMarkup", {"chat_id": cid, "message_id": mid, "reply_markup": img_kb(st, int(d[3:]))})
                    elif d.startswith("st:") and uid in IMGS:
                        st = IMGS[uid]
                        sz = int(d[3:])
                        tg("answerCallbackQuery", {"callback_query_id": c["id"], "text": f"🖼 Собираю WEBP {sz}×{sz}..."})
                        wp = make_static_webp(st["raw"], sz, st["bg"], st["soft"], st["outl"])
                        if wp:
                            tg("sendDocument", {"chat_id": cid}, {"document": (f"sticker_{sz}.webp", wp, "image/webp")})
                        continue
                    elif d.startswith("e:") and uid in IMGS:
                        st = IMGS[uid]
                        tg("answerCallbackQuery", {"callback_query_id": c["id"], "text": "⏳ Генерирую .TGS..."})
                        gsz = 24 if st["g24"] else 180
                        tgs = make_tgs(st["raw"], d[2:], st["bg"], gsz, st["soft"], st["outl"])
                        tg("sendSticker", {"chat_id": cid}, {"sticker": ("s.tgs", tgs, "application/x-tgsticker")})
                        continue
                    elif d in ("abg", "asoft", "aoutl", "atgs", "agif") or d.startswith("g:"):
                        if uid in ANIMS:
                            st = ANIMS[uid]
                            if d.startswith("g:"):
                                st["gn"] = int(d[2:])
                                tg("editMessageReplyMarkup", {"chat_id": cid, "message_id": mid, "reply_markup": anim_kb(st)})
                            elif d in ("abg", "asoft", "aoutl"):
                                k = {"abg": "bg", "asoft": "soft", "aoutl": "outl"}[d]
                                st[k] = not st[k]
                                tg("editMessageReplyMarkup", {"chat_id": cid, "message_id": mid, "reply_markup": anim_kb(st)})
                            elif d == "atgs":
                                tg("answerCallbackQuery", {"callback_query_id": c["id"], "text": "🔄 Собираю .TGS..."})
                                tgs = make_pixel_tgs(st["fr"], st["fps"], st["gn"], st["bg"], st["soft"], st["outl"])
                                tg("sendSticker", {"chat_id": cid}, {"sticker": ("a.tgs", tgs, "application/x-tgsticker")})
                                continue
                            elif d == "agif":
                                tg("answerCallbackQuery", {"callback_query_id": c["id"], "text": "🎞 Собираю GIF..."})
                                gf = make_gif_from_frames(st["fr"], st["fps"], 256, st["bg"], st["soft"], st["outl"])
                                if gf:
                                    tg("sendDocument", {"chat_id": cid}, {"document": ("anim.gif", gf, "image/gif")})
                                continue
                    tg("answerCallbackQuery", {"callback_query_id": c["id"]})
        except Exception as e:
            print("Err:", e)
            time.sleep(2)

if __name__ == "__main__":
    main()
