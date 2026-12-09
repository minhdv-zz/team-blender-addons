"""Native texture unscrambler for Sketchfab "pk"-protected textures.

The Windows tool bundled with sketchDump (``Rennervate.exe``) unscrambles the
textures on the GPU with an OpenGL fragment shader.  That cannot run on a
headless Linux box, so this module re-implements the *exact same* permutation
in plain NumPy and produces byte-identical pixels.

The permutation is an 8x8 tile scramble: every 64-pixel tile of the image is
placed on a diagonal (serpentine) path and rotated by ``tile % 4`` quarter
turns.  ``pk`` only adds a circular shift of ``-(pk * 64) % (w * h)`` pixels.

Pixels are fetched from the source image through pre-computed index tables,
which makes the whole thing O(w*h) with vectorised numpy work and keeps memory
flat by processing the image in horizontal chunks.
"""

from __future__ import annotations

import math
from typing import Tuple

import numpy as np
from PIL import Image

__all__ = ["unscramble_image", "unscramble_file", "is_scrambled"]


def is_scrambled(image_info: dict) -> bool:
    """True when a Sketchfab ``images[]`` entry carries a scramble key."""
    return image_info.get("pk") is not None


# ---------------------------------------------------------------------------
# Scalar reference implementation (a 1:1 port of the Rennervate shader).
# Only used to build small lookup tables and by ``selftest()``.
# ---------------------------------------------------------------------------

def _mod(i: int, u: int) -> int:
    return i - (i // u) * u


def _min(a: int, b: int) -> int:
    return a if a < b else b


def _max(a: int, b: int) -> int:
    return b if a < b else a


def _tri(y: int, t: int, f: int) -> int:
    x, n = _min(y, t), _max(y, t)
    if f < x:
        return f * (f + 1) // 2
    if f < n:
        return x * (x + 1) // 2 + x * (f - x)
    r = f - n
    return x * (x + 1) // 2 + x * (n - x) + (x - 1) * r - (r - 1) * r // 2


def _tile_index(y: int, t: int, xx: int, xy: int) -> int:
    """2D tile coordinate -> diagonal tile index (shader ``i(int,int,ivec2)``).

    Mirrors the shader call ``i(uS.x / 8, uS.y / 8, ivec2(tx, ty))``, i.e. the
    first argument is the number of tile columns and the second the number of
    tile rows.
    """
    r, n = _min(y, t), _max(y, t)
    v = xx + xy
    even = _mod(v, 2) == 0
    if v < r:
        return _tri(y, t, v) + v - xy if even else _tri(y, t, v) + xy
    if v < n:
        s = t - xy - 1
        if y < t:
            s = r - (y - xx)
        return _tri(y, t, v) + s if even else _tri(y, t, v) + r - s - 1
    s = t - xy - 1
    e = r + n - v - 1
    return _tri(y, t, v) + s if even else _tri(y, t, v) + e - s - 1


def _tile_coord(y: int, t: int, x: int) -> Tuple[int, int]:
    """Diagonal tile index -> 2D tile coordinate (shader ``u(int,int,int)``)."""
    v, r = _min(y, t), _max(y, t)
    if x < v * (v + 1) // 2:
        n = (-1 + int(1e-6 + math.sqrt(float(8 * x + 1)))) // 2
        h = x - _tri(y, t, n)
        return (h, n - h) if _mod(n, 2) == 0 else (n - h, h)
    if x < v * (v + 1) // 2 + v * (r - v):
        x -= v * (v + 1) // 2
        n = v + x // v
        s = _mod(x, v)
        even = _mod(n, 2) == 0
        g, e = n - v + s + 1, v - s - 1
        s2, t2 = n - s, s
        if y > t:
            return (g, e) if even else (s2, t2)
        return (t2, s2) if even else (e, g)
    n = v * (v - 1) // 2 - (x - (v * (v + 1) // 2 + v * (r - v))) - 1
    s = (-1 + int(math.sqrt(float(8 * n + 1)))) // 2
    n = r + v - s - 2
    h = x - _tri(y, t, n)
    e = v + r - n - 1
    if _mod(n, 2) == 0:
        h = e - h - 1
    ss = n + h - y + 1
    return n - ss, ss


# ---------------------------------------------------------------------------
# Lookup tables (cached: a given tile grid is reused by every texture of a
# model, and textures of one model usually share their dimensions).
# ---------------------------------------------------------------------------

_TABLE_CACHE: dict = {}


def _tables(tiles_x: int, tiles_y: int):
    key = (tiles_x, tiles_y)
    cached = _TABLE_CACHE.get(key)
    if cached is not None:
        return cached

    tile_map = np.empty((tiles_y, tiles_x), dtype=np.int64)
    for j in range(tiles_y):
        for i in range(tiles_x):
            tile_map[j, i] = _tile_index(tiles_x, tiles_y, i, j)

    coords = np.empty((tiles_x * tiles_y, 2), dtype=np.int64)
    for k in range(tiles_x * tiles_y):
        coords[k, 0], coords[k, 1] = _tile_coord(tiles_x, tiles_y, k)

    _TABLE_CACHE[key] = (tile_map, coords)
    return tile_map, coords


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def unscramble_image(
    image: Image.Image,
    pk: int,
    *,
    chunk_rows: int = 0,
) -> Image.Image:
    """Return ``image`` with the Sketchfab ``pk`` scramble undone.

    ``flip_y`` is intentionally *not* applied: this matches the PNG files the
    original Windows tool (Rennervate) wrote, which is what the existing
    glTF/FBX assets of this project were built against.
    """
    src_img = image.convert("RGBA")
    w, h = src_img.size
    if w < 8 or h < 8:
        return src_img

    src = np.asarray(src_img)
    out = np.empty_like(src)

    tiles_x, tiles_y = max(1, w // 8), max(1, h // 8)
    tile_map, coords = _tables(tiles_x, tiles_y)
    # Pixels that fall outside a whole 8px tile (rare: sizes not divisible by
    # 8) reuse the last tile.  Real Sketchfab textures are multiples of 8.
    need_y, need_x = (h + 7) // 8, (w + 7) // 8
    if tile_map.shape[0] < need_y:
        tile_map = np.vstack([tile_map, np.repeat(tile_map[-1:], need_y - tile_map.shape[0], axis=0)])
    if tile_map.shape[1] < need_x:
        tile_map = np.hstack([tile_map, np.repeat(tile_map[:, -1:], need_x - tile_map.shape[1], axis=1)])

    total = w * h
    offset = -((int(pk) * 64) % total)
    xs = np.arange(w, dtype=np.int64)

    if chunk_rows <= 0:
        chunk_rows = max(8, (1 << 20) // max(w, 1))  # ~1 Mpx per chunk

    for y0 in range(0, h, chunk_rows):
        y1 = min(h, y0 + chunk_rows)
        ys = np.arange(y0, y1, dtype=np.int64)[:, None]

        vx = xs[None, :] & 7
        vy = ys & 7
        tile = tile_map[ys >> 3, xs >> 3]
        rot = tile & 3

        rx = np.where(rot == 0, vx, np.where(rot == 1, 7 - vx, np.where(rot == 2, vy, 7 - vy)))
        ry = np.where(rot <= 1, vy, vx)

        lin = (tile << 6) + rx + (ry << 3)
        n = (lin + offset) % total

        t = n >> 6
        r = n & 63
        s = r >> 3
        sub = r & 7
        rot2 = t & 3

        gx = coords[t, 0] << 3
        gy = coords[t, 1] << 3
        sx = gx + np.where(rot2 == 0, sub, np.where(rot2 == 1, 7 - sub, s))
        sy = gy + np.where(rot2 == 0, s, np.where(rot2 == 1, s, np.where(rot2 == 2, sub, 7 - sub)))

        np.clip(sx, 0, w - 1, out=sx)
        np.clip(sy, 0, h - 1, out=sy)
        out[y0:y1] = src[sy, sx]

    return Image.fromarray(out)


def unscramble_file(
    path: str,
    pk: int,
    dest: str | None = None,
) -> str:
    """Unscramble ``path`` and write a PNG next to it (or to ``dest``)."""
    from pathlib import Path

    p = Path(path)
    img = Image.open(p)
    out = unscramble_image(img, pk)
    if dest is None:
        dest = str(p.with_suffix(".png"))
    out.save(dest, format="PNG", compress_level=6)
    return dest


def selftest(rounds: int = 3) -> bool:
    """Compare the vectorised path against the scalar shader port."""
    rng = np.random.default_rng(1234)
    sizes = [(64, 64), (128, 64), (96, 64), (72, 96)][:rounds]
    pks = [12345, 999, 7, 1][:rounds]

    for (w, h), pk in zip(sizes, pks):
        data = rng.integers(0, 255, (h, w, 4), dtype=np.uint8)
        img = Image.fromarray(data, "RGBA")
        fast = np.asarray(unscramble_image(img, pk))

        # scalar reference
        total = w * h
        off = -((pk * 64) % total)
        ref = np.empty_like(data)
        for y in range(h):
            for x in range(w):
                lin = _pix_to_linear(w, h, x, y)
                n = (lin + off) % total
                sx, sy = _linear_to_pix(w, h, n)
                ref[y, x] = data[sy, sx]
        if not np.array_equal(fast, ref):
            return False
    return True


def _pix_to_linear(w: int, h: int, px: int, py: int) -> int:
    tx, ty = w // 8, h // 8
    tile = _tile_index(tx, ty, px // 8, py // 8)
    rot = _mod(tile, 4)
    vx, vy = _mod(px, 8), _mod(py, 8)
    rx, ry = vx, vy
    if rot == 1:
        rx = 7 - vx
    elif rot == 2:
        rx, ry = vy, vx
    elif rot == 3:
        rx, ry = 7 - vy, vx
    return tile * 64 + rx + ry * 8


def _linear_to_pix(w: int, h: int, i: int) -> Tuple[int, int]:
    total = w * h
    if i < 0:
        i += total
    i = _mod(i, total)
    tx, ty = w // 8, h // 8
    tile = i // 64
    r = i - tile * 64
    s, sub = r // 8, r - (r // 8) * 8
    rot = _mod(tile, 4)
    gx, gy = _tile_coord(tx, ty, tile)
    x, y = gx * 8, gy * 8
    if rot == 0:
        x += sub
        y += s
    elif rot == 1:
        x += 7 - sub
        y += s
    elif rot == 2:
        x += s
        y += sub
    else:
        x += s
        y += 7 - sub
    return x, y
