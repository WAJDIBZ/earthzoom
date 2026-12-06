#!/usr/bin/env python3
"""
earthzoom - render a "zoom from space" video that ends on a photo of a place.

Pipeline
  1. Globe:   an orthographic 3D Earth spins toward the target and grows.
  2. Map:     it hands over (crossfade, same scale) to a flat satellite map
              that keeps zooming in, smoothly, down to street level.
  3. Photo:   the satellite view crossfades into the photo you supplied.

Imagery comes from a slippy-map tile server (default: Esri World Imagery,
no key needed). Tiles are cached in ~/.cache/earthzoom.

Example
  python3 earthzoom.py --image bab_el_bhar.jpg --lat 36.79945 --lon 10.18011 \
      --out earthzoom.mp4 --label "Bab el Bhar, Tunis"

Requires: python3, numpy, Pillow, ffmpeg on PATH.
"""
import argparse
import hashlib
import math
import os
import subprocess
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

TILE = 256
MAX_LAT = 85.05112878
DEFAULT_URL = ("https://server.arcgisonline.com/ArcGIS/rest/services/"
               "World_Imagery/MapServer/tile/{z}/{y}/{x}")
DEFAULT_CREDIT = "Imagery: Esri, Maxar, Earthstar Geographics"
UA = "earthzoom/1.0 (video renderer)"
GLOBAL_LEVEL = 4          # whole-world texture is fetched at this tile level
UPSCALE_TOL = 1.6         # globe may upscale its texture this much before going up a level


# ----------------------------------------------------------------- helpers
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def smoothstep(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def merc_x(lon):
    return (np.asarray(lon) + 180.0) / 360.0


def merc_y(lat):
    lat = np.clip(np.asarray(lat, dtype=np.float64), -MAX_LAT, MAX_LAT)
    s = np.sin(np.radians(lat))
    return 0.5 - np.log((1 + s) / (1 - s)) / (4 * math.pi)


def scale_to_zoom(s, lat):
    """Globe scale (px per radian of arc) -> equivalent web-mercator zoom."""
    return math.log2(2 * math.pi * s * math.cos(math.radians(lat)) / TILE)


def zoom_to_scale(z, lat):
    return TILE * 2 ** z / (2 * math.pi * math.cos(math.radians(lat)))


def latlon_vec(lat, lon):
    la, lo = math.radians(lat), math.radians(lon)
    return np.array([math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)])


def vec_latlon(v):
    v = v / np.linalg.norm(v)
    return math.degrees(math.asin(max(-1, min(1, v[2])))), math.degrees(math.atan2(v[1], v[0]))


def slerp(a, b, t):
    om = math.acos(max(-1.0, min(1.0, float(np.dot(a, b)))))
    if om < 1e-6:
        return b
    return (math.sin((1 - t) * om) * a + math.sin(t * om) * b) / math.sin(om)


def hermite(x, m0, m1):
    """Cubic on [0,1] with h(0)=0, h(1)=1, h'(0)=m0, h'(1)=m1."""
    x = min(1.0, max(0.0, x))
    return (x**3 - 2 * x**2 + x) * m0 + (-2 * x**3 + 3 * x**2) + (x**3 - x**2) * m1


def bilinear(arr, x, y, wrap_x):
    h, w = arr.shape[:2]
    x0 = np.floor(x)
    y0 = np.floor(y)
    fx = (x - x0).astype(np.float32)[:, None]
    fy = (y - y0).astype(np.float32)[:, None]
    x0 = x0.astype(np.int64)
    y0 = y0.astype(np.int64)
    x1 = x0 + 1
    y1 = y0 + 1
    if wrap_x:
        x0 %= w
        x1 %= w
    else:
        np.clip(x0, 0, w - 1, out=x0)
        np.clip(x1, 0, w - 1, out=x1)
    np.clip(y0, 0, h - 1, out=y0)
    np.clip(y1, 0, h - 1, out=y1)
    a = arr[y0, x0].astype(np.float32)
    b = arr[y0, x1].astype(np.float32)
    c = arr[y1, x0].astype(np.float32)
    d = arr[y1, x1].astype(np.float32)
    top = a + (b - a) * fx
    bot = c + (d - c) * fx
    return top + (bot - top) * fy


def load_font(size):
    for f in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf",
              "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/Library/Fonts/Arial Bold.ttf", "C:/Windows/Fonts/arialbd.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


# ------------------------------------------------------------- tile store
class TileStore:
    def __init__(self, url, cache_dir, workers=12, mem_tiles=900):
        self.url = url
        key = hashlib.sha1(url.encode()).hexdigest()[:12]
        self.dir = os.path.join(cache_dir, key)
        self.workers = workers
        self.mem = OrderedDict()
        self.mem_tiles = mem_tiles
        self.failed = set()
        self.lock = threading.Lock()

    def _path(self, z, x, y):
        return os.path.join(self.dir, str(z), str(x), f"{y}.img")

    def _download(self, key):
        z, x, y = key
        p = self._path(z, x, y)
        if os.path.exists(p):
            return True
        url = self.url.format(z=z, x=x, y=y)
        for attempt in range(4):
            try:
                if url.startswith("file://"):
                    with open(url[7:], "rb") as f:
                        data = f.read()
                else:
                    req = urllib.request.Request(url, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=30) as r:
                        data = r.read()
                if len(data) < 100:
                    raise ValueError("tile too small")
                os.makedirs(os.path.dirname(p), exist_ok=True)
                tmp = p + f".{threading.get_ident()}.tmp"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, p)
                return True
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(0.5 * (attempt + 1))
        with self.lock:
            self.failed.add(key)
        log(f"  ! tile {z}/{x}/{y} failed: {last}")
        return False

    def prefetch(self, keys):
        keys = sorted(set(keys))
        todo = [k for k in keys if not os.path.exists(self._path(*k))]
        log(f"Tiles: {len(keys)} needed, {len(keys) - len(todo)} cached, downloading {len(todo)}")
        if not todo:
            return
        done = 0
        t0 = time.time()
        with ThreadPoolExecutor(self.workers) as ex:
            for _ in ex.map(self._download, todo):
                done += 1
                if done % 100 == 0 or done == len(todo):
                    log(f"  {done}/{len(todo)} tiles  ({time.time() - t0:.0f}s)")
        if len(self.failed) > 0.2 * len(todo):
            log("WARNING: many tiles failed to download - check network / tile URL.")

    def get(self, z, x, y):
        n = 2 ** z
        if y < 0 or y >= n:
            return None
        x %= n
        key = (z, x, y)
        im = self.mem.get(key)
        if im is not None:
            self.mem.move_to_end(key)
            return im
        im = None
        p = self._path(z, x, y)
        if os.path.exists(p):
            try:
                im = Image.open(p).convert("RGB")
                if im.size != (TILE, TILE):
                    im = im.resize((TILE, TILE), Image.LANCZOS)
            except Exception:  # noqa: BLE001
                im = None
        if im is None and z > 0:
            # fall back to the (upscaled) quarter of the parent tile
            parent = self.get(z - 1, x // 2, y // 2)
            if parent is not None:
                ox, oy = (x % 2) * 128, (y % 2) * 128
                im = parent.crop((ox, oy, ox + 128, oy + 128)).resize((TILE, TILE), Image.BICUBIC)
        if im is None:
            im = Image.new("RGB", (TILE, TILE), (12, 24, 48))
        self.mem[key] = im
        if len(self.mem) > self.mem_tiles:
            self.mem.popitem(last=False)
        return im


def tile_range_for_view(lat, lon, z, L, w, h):
    """Tile index range and source box at level L for a w x h view at zoom z."""
    k = 2 ** (L - z)
    n = TILE * 2 ** L
    cx = float(merc_x(lon)) * n
    cy = float(merc_y(lat)) * n
    hw, hh = w * k / 2, h * k / 2
    x0, y0, x1, y1 = cx - hw, cy - hh, cx + hw, cy + hh
    tx0, ty0 = math.floor(x0 / TILE), math.floor(y0 / TILE)
    tx1, ty1 = math.floor((x1 - 1e-6) / TILE), math.floor((y1 - 1e-6) / TILE)
    return (tx0, ty0, tx1, ty1), (x0, y0, x1, y1)


def map_tiles(lat, lon, z, L, w, h):
    (tx0, ty0, tx1, ty1), _ = tile_range_for_view(lat, lon, z, L, w, h)
    n = 2 ** L
    return [(L, tx % n, ty) for tx in range(tx0, tx1 + 1)
            for ty in range(max(0, ty0), min(n - 1, ty1) + 1)]


def render_map_level(store, lat, lon, z, L, w, h):
    (tx0, ty0, tx1, ty1), (x0, y0, x1, y1) = tile_range_for_view(lat, lon, z, L, w, h)
    mosaic = Image.new("RGB", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE), (12, 24, 48))
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            t = store.get(L, tx, ty)
            if t is not None:
                mosaic.paste(t, ((tx - tx0) * TILE, (ty - ty0) * TILE))
    box = (x0 - tx0 * TILE, y0 - ty0 * TILE, x1 - tx0 * TILE, y1 - ty0 * TILE)
    return mosaic.resize((w, h), Image.LANCZOS, box=box)


def map_plan(z, maxz):
    """Which tile levels to draw at fractional zoom z, with blend weight.

    Main level L1 = floor(z)+1 (drawn downsampled 1-2x -> sharp). Just after a
    level switch the previous level is blended in so imagery never pops."""
    fl = math.floor(z)
    frac = z - fl
    L1 = fl + 1
    if L1 > maxz:
        return maxz, None, 0.0
    if frac < 0.35 and L1 - 1 >= 1:
        return L1, L1 - 1, 1 - smoothstep(frac / 0.35)
    return L1, None, 0.0


def render_map(store, lat, lon, z, maxz, w, h):
    L1, L0, w0 = map_plan(z, maxz)
    img = render_map_level(store, lat, lon, z, L1, w, h)
    if L0 is not None and w0 > 0.001:
        old = render_map_level(store, lat, lon, z, L0, w, h)
        img = Image.blend(img, old, w0)
    return img


# ------------------------------------------------------------------ globe
class Texture:
    """Web-mercator mosaic at tile level L covering a tile range (may wrap)."""

    def __init__(self, store, L, tx0, ty0, tx1, ty1):
        self.L = L
        self.N = TILE * 2 ** L
        self.full = (tx1 - tx0 + 1) >= 2 ** L
        if self.full:
            tx0, tx1 = 0, 2 ** L - 1
        self.ox, self.oy = tx0 * TILE, ty0 * TILE
        im = Image.new("RGB", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE))
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                t = store.get(L, tx, ty)
                if t is not None:
                    im.paste(t, ((tx - tx0) * TILE, (ty - ty0) * TILE))
        self.arr = np.asarray(im)
        self.h, self.w = self.arr.shape[:2]

    @classmethod
    def from_array(cls, arr, L):
        t = cls.__new__(cls)
        t.L, t.N, t.full, t.ox, t.oy = L, TILE * 2 ** L, True, 0, 0
        t.arr = arr
        t.h, t.w = arr.shape[:2]
        return t

    def sample(self, mx, my):
        """Returns (colors, weight) - weight is 0 outside, feathered at edges."""
        y = my * self.N - self.oy - 0.5
        x = np.mod(mx * self.N - self.ox, self.N) - 0.5
        if self.full and self.h >= self.N:
            return bilinear(self.arr, x, y, True), None
        feather = 48.0
        edges = [y, self.h - 1 - y] if self.full else [x, self.w - 1 - x, y, self.h - 1 - y]
        wgt = np.clip(np.minimum.reduce(edges) / feather, 0, 1).astype(np.float32)
        return bilinear(self.arr, x, y, self.full), wgt


def cap_tile_range(lat, lon, theta, L):
    """Tile range at level L covering a spherical cap of radius theta (deg)."""
    n = 2 ** L
    la0, la1 = max(-MAX_LAT, lat - theta), min(MAX_LAT, lat + theta)
    if theta >= 90 - abs(lat):
        dlon = 180.0
        if lat >= 0:
            la1 = MAX_LAT
        else:
            la0 = -MAX_LAT
    else:
        dlon = math.degrees(math.asin(min(1.0, math.sin(math.radians(theta)) / math.cos(math.radians(lat)))))
    if dlon >= 180:
        tx0, tx1 = 0, n - 1
    else:
        tx0 = math.floor(float(merc_x(lon - dlon)) * n)
        tx1 = math.floor(float(merc_x(lon + dlon)) * n)
        if tx1 - tx0 + 1 >= n:
            tx0, tx1 = 0, n - 1
    ty0 = max(0, math.floor(float(merc_y(la1)) * n))
    ty1 = min(n - 1, math.floor(float(merc_y(la0)) * n))
    return tx0, ty0, tx1, ty1


def tiles_in_range(L, r):
    tx0, ty0, tx1, ty1 = r
    n = 2 ** L
    return [(L, tx % n, ty) for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)]


def globe_level(s, lat):
    return max(0, math.ceil(scale_to_zoom(s, lat) - math.log2(UPSCALE_TOL)))


class Globe:
    def __init__(self, w, h, lat, lon, s_rot_end, s_max, store):
        self.w, self.h, self.lat, self.lon = w, h, lat, lon
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        self.px = (xx + 0.5 - w / 2).ravel()
        self.py = (h / 2 - (yy + 0.5)).ravel()
        self.store = store
        # regional (sharper) patches around the target for big globe scales
        self.max_level = max(GLOBAL_LEVEL, globe_level(s_max, lat))
        self.half_diag = math.hypot(w, h) / 2
        self.regions = {}
        self.region_ranges = {}
        for L in range(GLOBAL_LEVEL + 1, self.max_level + 1):
            s_first = max(s_rot_end, zoom_to_scale(L - 1 + math.log2(UPSCALE_TOL), lat))
            theta = math.degrees(math.asin(min(1.0, self.half_diag / s_first))) * 1.12 + 1
            theta = min(theta, 50.0)
            self.region_ranges[L] = cap_tile_range(lat, lon, theta, L)
        self.stars = self._stars()

    def needed_tiles(self):
        n = 2 ** GLOBAL_LEVEL
        keys = [(GLOBAL_LEVEL, x, y) for x in range(n) for y in range(n)]
        for L, r in self.region_ranges.items():
            keys += tiles_in_range(L, r)
        return keys

    def build(self):
        log("Building globe textures...")
        g = Texture(self.store, GLOBAL_LEVEL, 0, 0, 2 ** GLOBAL_LEVEL - 1, 2 ** GLOBAL_LEVEL - 1)
        self.globals = {GLOBAL_LEVEL: g}
        im = Image.fromarray(g.arr)
        for L in range(GLOBAL_LEVEL - 1, -1, -1):
            im = im.resize((im.width // 2, im.height // 2), Image.LANCZOS)
            self.globals[L] = Texture.from_array(np.asarray(im), L)
        for L, r in self.region_ranges.items():
            self.regions[L] = Texture(self.store, L, *r)

    def _stars(self):
        rng = np.random.default_rng(7)
        img = np.zeros((self.h, self.w, 3), np.float32)
        img[:] = (2, 3, 8)
        n = int(self.w * self.h / 900)
        ys = rng.integers(0, self.h, n)
        xs = rng.integers(0, self.w, n)
        b = rng.random(n) ** 3 * 230 + 25
        img[ys, xs] = b[:, None] * np.array([0.9, 0.95, 1.0])
        big = rng.random(n) > 0.93
        for dy, dx in ((0, 1), (1, 0), (0, -1), (-1, 0)):
            yy = np.clip(ys[big] + dy, 0, self.h - 1)
            xx = np.clip(xs[big] + dx, 0, self.w - 1)
            img[yy, xx] = np.maximum(img[yy, xx], b[big, None] * 0.35)
        return img.reshape(-1, 3)

    def render(self, clat, clon, s, level, fx=1.0):
        """fx: strength of shading/atmosphere (fade to 0 as the globe fills the frame)."""
        u = self.px / s
        v = self.py / s
        r2 = u * u + v * v
        r = np.sqrt(r2)
        out = self.stars.copy()
        # atmosphere glow outside the limb
        g = (r > 1.0) & (r < 1.12)
        if g.any():
            t = np.exp(-(r[g] - 1.0) / 0.022)[:, None]
            out[g] = out[g] * (1 - t * 0.8) + np.array([95, 160, 255], np.float32) * t * 0.85
        inside = r2 < 1.0
        idx = np.nonzero(inside)[0]
        if idx.size:
            uu, vv = u[idx], v[idx]
            ww = np.sqrt(np.maximum(0.0, 1.0 - r2[idx]))
            la, lo = math.radians(clat), math.radians(clon)
            d = np.array([math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)], np.float32)
            e = np.array([-math.sin(lo), math.cos(lo), 0.0], np.float32)
            nn = np.array([-math.sin(la) * math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la)], np.float32)
            P = ww[:, None] * d + uu[:, None] * e + vv[:, None] * nn
            lat = np.degrees(np.arcsin(np.clip(P[:, 2], -1, 1)))
            lon = np.degrees(np.arctan2(P[:, 1], P[:, 0]))
            mx = merc_x(lon)
            my = merc_y(lat)
            gl = self.globals[min(level, GLOBAL_LEVEL)]
            col, _ = gl.sample(mx, my)
            if level > GLOBAL_LEVEL:
                reg = self.regions.get(min(level, self.max_level))
                if reg is not None:
                    rc, wgt = reg.sample(mx, my)
                    col += (rc - col) * wgt[:, None]
            # shading + atmospheric rim
            shade = (1 - fx * 0.45 * (1 - np.sqrt(ww)))[:, None]
            col *= shade
            rim = ((1 - ww) ** 2.5 * 0.55 * fx)[:, None]
            col = col * (1 - rim) + np.array([110, 170, 255], np.float32) * rim
            # anti-aliased edge
            a = np.clip((1.0 - r[idx]) * s, 0, 1)[:, None]
            out[idx] = col * a + out[idx] * (1 - a)
        return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8).reshape(self.h, self.w, 3))


# ------------------------------------------------------------------ photo
def prepare_photo(path, w, h, fit):
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    if fit == "contain":
        bg = ImageOps.fit(im, (w, h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(max(w, h) / 40))
        fg = ImageOps.contain(im, (w, h), Image.LANCZOS)
        bg.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
        return bg
    # oversize a little so the slow push-in never shows edges
    return ImageOps.fit(im, (w, h), Image.LANCZOS)


def photo_frame(photo, scale, w, h):
    if abs(scale - 1) < 1e-4:
        return photo
    cw, ch = w / scale, h / scale
    box = ((w - cw) / 2, (h - ch) / 2, (w + cw) / 2, (h + ch) / 2)
    return photo.resize((w, h), Image.BICUBIC, box=box)


# ---------------------------------------------------------------- overlay
class Overlay:
    def __init__(self, w, h, credit, label, sublabel):
        self.w, self.h = w, h
        self.credit, self.label, self.sublabel = credit, label, sublabel
        u = min(w, h)
        self.f_credit = load_font(max(10, u // 70))
        self.f_label = load_font(max(18, u // 16))
        self.f_sub = load_font(max(12, u // 34))

    def apply(self, img, credit_a, label_a):
        if (not self.credit or credit_a <= 0) and (not self.label or label_a <= 0):
            return img
        img = img.convert("RGBA")
        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        if self.credit and credit_a > 0:
            pad = max(6, self.w // 90)
            bb = d.textbbox((0, 0), self.credit, font=self.f_credit)
            d.text((self.w - pad - (bb[2] - bb[0]), self.h - pad - (bb[3] - bb[1]) - bb[1]),
                   self.credit, font=self.f_credit, fill=(255, 255, 255, int(170 * credit_a)))
        if self.label and label_a > 0:
            u = min(self.w, self.h)
            y = int(self.h * 0.80)
            bb = d.textbbox((0, 0), self.label, font=self.f_label)
            x = (self.w - (bb[2] - bb[0])) // 2
            sh = max(2, u // 300)
            d.text((x + sh, y + sh), self.label, font=self.f_label, fill=(0, 0, 0, int(150 * label_a)))
            d.text((x, y), self.label, font=self.f_label, fill=(255, 255, 255, int(255 * label_a)))
            if self.sublabel:
                y2 = y + (bb[3] - bb[1]) + u // 40
                bb2 = d.textbbox((0, 0), self.sublabel, font=self.f_sub)
                x2 = (self.w - (bb2[2] - bb2[0])) // 2
                d.text((x2 + sh, y2 + sh), self.sublabel, font=self.f_sub, fill=(0, 0, 0, int(140 * label_a)))
                d.text((x2, y2), self.sublabel, font=self.f_sub, fill=(255, 255, 255, int(225 * label_a)))
        return Image.alpha_composite(img, layer).convert("RGB")


# ------------------------------------------------------- 3D ground orbit
def ground_res(L, lat):
    """Metres per pixel of web-mercator level L at latitude lat."""
    return 2 * math.pi * 6378137.0 * math.cos(math.radians(lat)) / (TILE * 2 ** L)


class Ground3D:
    """Perspective camera over the satellite ground plane (local metres, x east, y north).

    The ground is a mip pyramid of real tile levels Lmax, Lmax-1, ... each covering
    +/-rpx pixels around the target, sampled trilinearly by per-pixel footprint."""

    def __init__(self, store, lat, lon, Lmax, w, h, vfov=50.0, levels=7, rpx=1280):
        self.store, self.lat, self.lon, self.Lmax = store, lat, lon, Lmax
        self.w, self.h = w, h
        self.f = (h / 2) / math.tan(math.radians(vfov / 2))
        self.K = min(levels, Lmax + 1)
        self.rpx = rpx
        self.res0 = ground_res(Lmax, lat)
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        self.a = ((xx + 0.5 - w / 2) / self.f).ravel()
        self.b = ((h / 2 - (yy + 0.5)) / self.f).ravel()
        self.ranges = []
        for k in range(self.K):
            L = Lmax - k
            n = TILE * 2 ** L
            cx, cy = float(merc_x(lon)) * n, float(merc_y(lat)) * n
            r = (math.floor((cx - rpx) / TILE), max(0, math.floor((cy - rpx) / TILE)),
                 math.floor((cx + rpx) / TILE), min(2 ** L - 1, math.floor((cy + rpx) / TILE)))
            self.ranges.append((L, r, cx, cy))
        self.tex = None

    def dist_for_zoom(self, z):
        """Camera distance that matches a top-down map at zoom z."""
        return self.f * ground_res(z, self.lat)

    def needed_tiles(self):
        keys = []
        for L, r, _, _ in self.ranges:
            keys += tiles_in_range(L, r)
        return keys

    def build(self):
        self.tex = []
        for L, (tx0, ty0, tx1, ty1), cx, cy in self.ranges:
            t = Texture(self.store, L, tx0, ty0, tx1, ty1)
            self.tex.append((t.arr, cx - tx0 * TILE, cy - ty0 * TILE))

    def _sample(self, k, X, Y):
        arr, cx, cy = self.tex[k]
        sc = 1.0 / (self.res0 * 2 ** k)
        return bilinear(arr, cx + X * sc - 0.5, cy - Y * sc - 0.5, False)

    def camera(self, heading, pitch, dist):
        hr, pr = math.radians(heading), math.radians(pitch)
        F = np.array([math.sin(pr) * math.sin(hr), math.sin(pr) * math.cos(hr), -math.cos(pr)])
        R = np.array([math.cos(hr), -math.sin(hr), 0.0])
        return F, R, np.cross(R, F), -dist * F

    def project(self, pts, heading, pitch, dist):
        F, R, U, C = self.camera(heading, pitch, dist)
        v = np.asarray(pts, float) - C
        zc = np.maximum(v @ F, 1e-3)
        return np.stack([self.w / 2 + self.f * (v @ R) / zc, self.h / 2 - self.f * (v @ U) / zc], 1)

    def render(self, heading, pitch, dist):
        hr, pr = math.radians(heading), math.radians(pitch)
        F = np.array([math.sin(pr) * math.sin(hr), math.sin(pr) * math.cos(hr), -math.cos(pr)], np.float32)
        R = np.array([math.cos(hr), -math.sin(hr), 0.0], np.float32)
        U = np.cross(R, F)
        C = -dist * F
        dx = F[0] + self.a * R[0] + self.b * U[0]
        dy = F[1] + self.a * R[1] + self.b * U[1]
        dz = F[2] + self.a * R[2] + self.b * U[2]
        out = np.empty((self.a.size, 3), np.float32)
        # sky (only visible when looking near the horizon)
        sky_t = np.clip(dz * 3, 0, 1)[:, None]
        out[:] = np.array([200, 215, 235], np.float32) * (1 - sky_t) + np.array([95, 140, 205], np.float32) * sky_t
        hit = np.nonzero(dz < -1e-4)[0]
        if hit.size:
            dzh = dz[hit]
            t = -C[2] / dzh
            X = C[0] + t * dx[hit]
            Y = C[1] + t * dy[hit]
            dn = np.sqrt(dx[hit] ** 2 + dy[hit] ** 2 + dzh ** 2)
            slant = t * dn
            cos_inc = -dzh / dn
            fp = slant / (self.f * np.sqrt(cos_inc))
            lv = np.log2(np.maximum(fp / self.res0, 1e-6))
            cover = np.log2(np.maximum(np.maximum(np.abs(X), np.abs(Y)) / self.res0, 1.0) / (self.rpx - 24))
            lv = np.clip(np.maximum(lv, cover), 0, self.K - 1 - 1e-4)
            k0 = np.floor(lv).astype(np.int32)
            fr = (lv - k0)[:, None]
            col = np.empty((hit.size, 3), np.float32)
            for k in range(self.K - 1):
                m = np.nonzero(k0 == k)[0]
                if m.size == 0:
                    continue
                c0 = self._sample(k, X[m], Y[m])
                c1 = self._sample(k + 1, X[m], Y[m])
                col[m] = c0 + (c1 - c0) * fr[m]
            # aerial haze grows with distance beyond the target and with tilt
            hz = (1 - np.exp(-np.maximum(slant - dist, 0) / (dist * 5)))[:, None] * smoothstep(pitch / 35) * 0.6
            haze = np.array([205, 218, 235], np.float32)
            col = col * (1 - hz) + haze * hz
            # soft horizon blend into the sky
            hb = np.clip((dzh / dn + 0.06) / 0.06, 0, 1)[:, None]
            out[hit] = col * (1 - hb) + out[hit] * hb
        return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8).reshape(self.h, self.w, 3))


def detect_max_zoom(url, lat, lon, fallback):
    """Deepest tile level with real imagery at the target (Esri tilemap), else fallback."""
    if "arcgisonline.com" not in url or "World_Imagery" not in url:
        return fallback
    import json
    base = url.split("/tile/")[0]
    for z in range(min(fallback, 21), 11, -1):
        n = 2 ** z
        x = int(float(merc_x(lon)) * n)
        y = int(float(merc_y(lat)) * n)
        try:
            req = urllib.request.Request(f"{base}/tilemap/{z}/{y}/{x}/1/1", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                if json.loads(r.read().decode()).get("data", [0])[0] == 1:
                    return z
        except Exception as e:  # noqa: BLE001
            log(f"  (imagery depth check failed: {e}; using zoom {fallback})")
            return fallback
    return 12


def persp_coeffs(dst, src):
    """PIL PERSPECTIVE coefficients mapping output points dst -> input points src."""
    A, B = [], []
    for (x, y), (X, Y) in zip(dst, src):
        A.append([x, y, 1, 0, 0, 0, -X * x, -X * y])
        B.append(X)
        A.append([0, 0, 0, x, y, 1, -Y * x, -Y * y])
        B.append(Y)
    return np.linalg.solve(np.array(A, float), np.array(B, float))


def photo_card(frame, photo, ground, st, final_heading, tau):
    """Composite the photo as a card in the 3D scene.

    The card's bottom edge sits on the place, facing the photo's viewing direction.
    It starts lying flat on the map, rotates up to standing, then grows to fill the frame."""
    w, h = frame.size
    hr = math.radians(final_heading)
    Fh = np.array([math.sin(hr), math.cos(hr), 0.0])      # direction the photo looks
    Rw = np.array([math.cos(hr), -math.sin(hr), 0.0])
    Z = np.array([0.0, 0.0, 1.0])
    ground_w = w * st["dist"] / ground.f                     # metres across the frame at the target
    cw = 0.42 * ground_w
    chh = cw * h / w
    phi = math.radians(90 * smootherstep(tau / 0.6))
    up = math.cos(phi) * Fh + math.sin(phi) * Z
    b0 = -0.5 * chh * Fh * math.cos(phi)                   # keep the card centred on the place while flat
    pts = [b0 - cw / 2 * Rw + chh * up, b0 + cw / 2 * Rw + chh * up, b0 + cw / 2 * Rw, b0 - cw / 2 * Rw]
    q = ground.project(pts, st["heading"], st["pitch"], st["dist"])
    e = smootherstep((tau - 0.45) / 0.55)
    full = np.array([[0, 0], [w, 0], [w, h], [0, h]], float)
    q = q * (1 - e) + full * e
    coeffs = persp_coeffs(q, full)
    warped = photo.transform((w, h), Image.PERSPECTIVE, tuple(coeffs), Image.BICUBIC)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).polygon([tuple(p) for p in q], fill=int(255 * smoothstep(tau / 0.12)))
    bg = Image.eval(frame, lambda v: int(v * (1 - 0.3 * smoothstep(tau / 0.5))))
    # soft shadow under the card
    sh = Image.new("L", (w, h), 0)
    off = max(4, w // 160) * (1 - e)
    ImageDraw.Draw(sh).polygon([(p[0] + off, p[1] + off) for p in q], fill=int(120 * (1 - e)))
    sh = sh.filter(ImageFilter.GaussianBlur(max(3, w // 200)))
    bg = Image.composite(Image.new("RGB", (w, h), 0), bg, sh)
    out = Image.composite(warped, bg, mask)
    bw = int(max(2, w // 240) * (1 - e))
    if bw >= 1:
        ImageDraw.Draw(out).line([tuple(p) for p in q] + [tuple(q[0])], fill=(255, 255, 255), width=bw)
    return out


def smootherstep(x):
    x = min(1.0, max(0.0, x))
    return x * x * x * (x * (6 * x - 15) + 10)


# --------------------------------------------------------------- timeline
class Timeline:
    """A: globe (log-scale ease-in)  B: top-down satellite dive  C: 3D tilt + orbit,
    photo crossfades in over the end of C  D: hold on the photo."""

    def __init__(self, a, ground):
        self.fps = a.fps
        self.lat, self.lon = a.lat, a.lon
        w, h = a.w, a.h
        self.s0 = 0.43 * min(w, h)                       # whole globe visible
        self.s_h0 = 0.95 * max(w, h)                     # start globe->map crossfade
        self.s_h1 = 1.55 * max(w, h)                     # crossfade finished
        self.s_end = zoom_to_scale(a.end_zoom, a.lat)
        if self.s_end <= self.s_h1 * 1.5:
            sys.exit("end zoom too low for this video size - raise --end-zoom")
        self.Ga, self.Gb, self.Gc = a.globe_seconds, a.zoom_seconds, a.orbit_seconds
        self.fade, self.hold = min(a.fade, self.Gc), a.hold
        self.total = self.Ga + self.Gb + self.Gc + self.hold
        self.uA0, self.uA1, self.uB1 = math.log(self.s0), math.log(self.s_h0), math.log(self.s_end)
        dA, dB = self.uA1 - self.uA0, self.uB1 - self.uA1
        slope = 1.7 * dA / self.Ga                         # du/dt at end of A
        self.m0 = min(2.9, slope * self.Gb / dB)
        # C: camera distance shrinks by `closer`; its start speed matches the end of the dive
        self.D0 = ground.dist_for_zoom(a.end_zoom)
        self.A = -math.log(a.closer)
        self.mC0 = 1.2 if self.Gc > 0 else 0.0
        self.m1 = (self.mC0 * self.A / self.Gc) * self.Gb / dB if self.Gc > 0 else 0.0
        self.pitch = a.pitch
        self.orbit = a.orbit_deg
        # rotation: from offset start to target over the first part of A
        start_lat = max(-60.0, min(60.0, a.lat * 0.4 + a.tilt))
        self.v_start = latlon_vec(start_lat, a.lon + a.spin)
        self.v_end = latlon_vec(a.lat, a.lon)
        self.rot_frac = 0.6
        self.s_rot_end = math.exp(self.uA0 + (0.3 * self.rot_frac + 0.7 * self.rot_frac**2) * dA)

    def n_frames(self):
        return int(round(self.total * self.fps))

    def at(self, t):
        st = dict(mode="map", photo_a=0.0, t_photo=-1.0, rotating=False, map_a=1.0)
        tB1 = self.Ga + self.Gb
        tC1 = tB1 + self.Gc
        if t <= tB1:
            if t <= self.Ga:
                x = t / self.Ga
                u = self.uA0 + (0.3 * x + 0.7 * x * x) * (self.uA1 - self.uA0)
            else:
                x = (t - self.Ga) / self.Gb
                u = self.uA1 + hermite(x, self.m0, self.m1) * (self.uB1 - self.uA1)
            s = math.exp(u)
            p = smoothstep(t / (self.Ga * self.rot_frac)) if self.Ga > 0 else 1.0
            clat, clon = vec_latlon(slerp(self.v_start, self.v_end, p))
            if p >= 1:
                clat, clon = self.lat, self.lon
            st.update(s=s, clat=clat, clon=clon, rotating=p < 1)
            st["map_a"] = 0.0 if s <= self.s_h0 else smoothstep(
                (math.log(s) - math.log(self.s_h0)) / (math.log(self.s_h1) - math.log(self.s_h0)))
        else:
            x = min(1.0, (t - tB1) / self.Gc) if self.Gc > 0 else 1.0
            dist = self.D0 * math.exp(-self.A * hermite(x, self.mC0, 0.0))
            st.update(mode="ground", dist=dist,
                      pitch=self.pitch * smootherstep(min(1.0, x / 0.75)),
                      heading=self.orbit * smootherstep(x))
        t_fade0 = tC1 - self.fade
        if self.fade > 0:
            st["photo_a"] = smoothstep((t - t_fade0) / self.fade)
        else:
            st["photo_a"] = float(t >= tC1)
        st["tau"] = min(1.0, max(0.0, (t - t_fade0) / self.fade)) if self.fade > 0 else float(t >= tC1)
        st["t_photo"] = t - tC1          # time since the photo filled the screen
        return st


def auto_closer(end_zoom):
    """How far the orbit moves in, from how detailed the deepest imagery is.

    Moving in stretches the imagery; coarser imagery shows the stretch sooner."""
    if end_zoom >= 19:
        return 0.40
    if end_zoom >= 18:
        return 0.55
    return 0.70


def orbit_degrees(bearing, prefer):
    """Heading change from north-up to `bearing`, choosing the turn closest to `prefer` degrees."""
    if bearing is None:
        return prefer
    d = ((bearing + 180) % 360) - 180
    cands = [d, d - 360, d + 360]
    return min(cands, key=lambda c: (abs(abs(c) - abs(prefer)), -abs(c)))


# ------------------------------------------------------------------- main
def parse_size(s):
    w, h = s.lower().split("x")
    return int(w) // 2 * 2, int(h) // 2 * 2


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", help="photo of the place (shown at the end)")
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--lon", type=float, required=True)
    ap.add_argument("--out", default="earthzoom.mp4")
    ap.add_argument("--size", help="WxH, default from photo orientation (1080x1920 portrait / 1920x1080 landscape)")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--globe-seconds", type=float, default=3.0, help="time on the 3D globe")
    ap.add_argument("--zoom-seconds", type=float, default=5.0, help="time zooming the satellite map")
    ap.add_argument("--orbit-seconds", type=float, default=5.5, help="time for the 3D tilt + orbit (0 = off)")
    ap.add_argument("--fade", type=float, default=1.8,
                    help="seconds for the photo transition (3D postcard at the end of the orbit)")
    ap.add_argument("--hold", type=float, default=2.5, help="seconds to hold on the photo")
    ap.add_argument("--end-zoom", default="auto",
                    help="final top-down zoom; 'auto' = deepest real imagery at the place (usually 18-19)")
    ap.add_argument("--max-tile-zoom", type=int, default=20, help="never use tile levels above this")
    ap.add_argument("--photo-bearing", type=float,
                    help="compass direction the photo looks (0=N, 90=E, 180=S, 270=W); the orbit ends facing it")
    ap.add_argument("--orbit-deg", type=float, default=200.0,
                    help="preferred amount of turn in the orbit (sign = direction)")
    ap.add_argument("--pitch", type=float, default=46.0, help="final camera tilt from straight down, degrees")
    ap.add_argument("--closer", default="auto",
                    help="the orbit ends at this fraction of the starting camera distance; "
                         "'auto' = as close as the imagery stays sharp (0.40 at zoom 19+, 0.55 at 18, 0.70 below)")
    ap.add_argument("--spin", type=float, default=70.0, help="degrees of longitude the globe rotates through")
    ap.add_argument("--tilt", type=float, default=8.0, help="latitude offset of the starting view")
    ap.add_argument("--fit", choices=["cover", "contain"], default="cover",
                    help="cover = crop photo to fill; contain = whole photo on blurred background")
    ap.add_argument("--label", help="place name shown over the photo, e.g. 'Bab el Bhar'")
    ap.add_argument("--sublabel", help="smaller second line: the location, e.g. 'Tunis, Tunisia'")
    ap.add_argument("--tile-url", default=DEFAULT_URL, help="tile URL template with {z} {x} {y}")
    ap.add_argument("--credit", default=None, help="imagery credit text ('' to hide)")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/earthzoom"))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preview", action="store_true", help="half size, 24 fps - for a quick look")
    ap.add_argument("--frames-dir", help="also save every Nth frame as PNG here (debug)")
    a = ap.parse_args()

    if not -MAX_LAT < a.lat < MAX_LAT:
        sys.exit("latitude must be within +/-85")
    a.lon = ((a.lon + 180) % 360) - 180

    photo_src = None
    if a.image:
        photo_src = ImageOps.exif_transpose(Image.open(a.image))
    if a.size:
        a.w, a.h = parse_size(a.size)
    elif photo_src is not None:
        pw, ph = photo_src.size
        r = pw / ph
        a.w, a.h = (1080, 1920) if r < 0.85 else ((1920, 1080) if r > 1.15 else (1080, 1080))
    else:
        a.w, a.h = 1080, 1920
    if a.preview:
        a.w, a.h, a.fps = a.w // 4 * 2, a.h // 4 * 2, 24
    if a.credit is None:
        a.credit = DEFAULT_CREDIT if a.tile_url == DEFAULT_URL else ""
    if not a.image:
        a.hold, a.fade = 0.0, 0.0

    maxz = detect_max_zoom(a.tile_url, a.lat, a.lon, a.max_tile_zoom)
    a.max_tile_zoom = min(a.max_tile_zoom, maxz)
    a.end_zoom = float(maxz) if str(a.end_zoom) == "auto" else min(float(a.end_zoom), maxz + 0.5)
    a.orbit_deg = orbit_degrees(a.photo_bearing, a.orbit_deg)
    if str(a.closer) == "auto":
        a.closer = auto_closer(a.end_zoom)
    a.closer = min(1.0, max(0.15, float(a.closer)))

    store = TileStore(a.tile_url, a.cache_dir, a.workers)
    ground = Ground3D(store, a.lat, a.lon, a.max_tile_zoom, a.w, a.h)
    tl = Timeline(a, ground)
    globe = Globe(a.w, a.h, a.lat, a.lon, tl.s_rot_end, tl.s_h1, store)
    log(f"Video {a.w}x{a.h} @ {a.fps}fps, {tl.total:.1f}s, target {a.lat:.5f},{a.lon:.5f}, "
        f"deepest imagery z{maxz}, end zoom {a.end_zoom}, orbit {a.orbit_deg:+.0f} deg, closer {a.closer:.2f}")

    # ---- plan + prefetch every tile we will need
    n = tl.n_frames()
    keys = globe.needed_tiles()
    states = []
    for i in range(n):
        st = tl.at(i / a.fps)
        states.append(st)
        if st["mode"] == "map" and st["map_a"] > 0 and st["photo_a"] < 1:
            z = scale_to_zoom(st["s"], a.lat)
            L1, L0, _ = map_plan(z, a.max_tile_zoom)
            keys += map_tiles(a.lat, a.lon, z, L1, a.w, a.h)
            if L0 is not None:
                keys += map_tiles(a.lat, a.lon, z, L0, a.w, a.h)
    if tl.Gc > 0:
        keys += ground.needed_tiles()
    store.prefetch(keys)
    globe.build()
    if tl.Gc > 0:
        ground.build()

    photo = prepare_photo(a.image, a.w, a.h, a.fit) if a.image else None
    overlay = Overlay(a.w, a.h, a.credit, a.label, a.sublabel)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{a.w}x{a.h}", "-r", str(a.fps), "-i", "-",
           "-c:v", "libx264", "-preset", "medium", "-crf", str(a.crf),
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", a.out]
    ff = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    if a.frames_dir:
        os.makedirs(a.frames_dir, exist_ok=True)

    log(f"Rendering {n} frames...")
    t0 = time.time()
    last_map = None
    for i, st in enumerate(states):
        frame = None
        if st["mode"] == "ground":
            if st["photo_a"] < 1:
                frame = ground.render(st["heading"], st["pitch"], st["dist"])
                last_map = frame
        elif st["photo_a"] < 1:
            s = st["s"]
            if st["map_a"] < 1:
                lvl = globe_level(s, st["clat"])
                if st["rotating"]:
                    lvl = min(lvl, GLOBAL_LEVEL)
                fx = 1 - smoothstep((math.log(s) - math.log(tl.s0 * 1.6)) / math.log(tl.s_h0 / (tl.s0 * 1.6)))
                frame = globe.render(st["clat"], st["clon"], s, lvl, fx)
            if st["map_a"] > 0:
                z = scale_to_zoom(s, a.lat)
                m = render_map(store, a.lat, a.lon, z, a.max_tile_zoom, a.w, a.h)
                last_map = m
                frame = m if frame is None or st["map_a"] >= 1 else Image.blend(frame, m, st["map_a"])
        if photo is not None and st["mode"] == "ground" and 0 < st["tau"] < 1:
            # 3D postcard: the photo lies on the map at the place, swings upright, fills the screen
            frame = photo_card(frame, photo, ground, st, tl.orbit, st["tau"])
        elif photo is not None and st["photo_a"] > 0:
            # slow push-in on the photo continues the motion
            tp = max(0.0, st["t_photo"])
            scale = 1.0 + 0.09 * (1 - math.exp(-tp / 2.5)) + 0.01 * tp
            pf = photo_frame(photo, min(scale, 1.2), a.w, a.h)
            base = frame if frame is not None else last_map
            frame = pf if base is None or st["photo_a"] >= 1 else Image.blend(base, pf, st["photo_a"])
        credit_a = 1.0 - st["photo_a"]
        label_a = smoothstep((st["t_photo"] + 0.1) / 0.8) if photo is not None else 0.0
        frame = overlay.apply(frame, credit_a, label_a)
        ff.stdin.write(frame.tobytes())
        if a.frames_dir and i % 10 == 0:
            frame.save(os.path.join(a.frames_dir, f"f{i:04d}.jpg"), quality=88)
        if i % 30 == 0 or i == n - 1:
            el = time.time() - t0
            log(f"  frame {i + 1}/{n}  ({el:.0f}s, ~{el / (i + 1) * (n - i - 1):.0f}s left)")
    ff.stdin.close()
    if ff.wait() != 0:
        sys.exit("ffmpeg failed")
    log(f"Done: {os.path.abspath(a.out)}")
    print(os.path.abspath(a.out))


if __name__ == "__main__":
    main()
