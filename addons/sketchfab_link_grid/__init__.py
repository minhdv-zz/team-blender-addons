bl_info = {
    "name": "Sketchfab Link to Grid (Dang)",
    "author": "Dang",
    "version": (1, 9, 2),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar (N) > Sketchfab Grid",
    "description": "Paste Sketchfab links, generate each model with SketchDump and import them "
                   "straight into Blender, laid out on a grid so they never overlap.",
    "category": "Import-Export",
}

import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import bmesh
import bpy
import numpy as np
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)
from bpy.types import AddonPreferences, Operator, Panel, PropertyGroup
from mathutils import Matrix, Vector

LINK_RE = re.compile(r"https?://.+?(?=https?://|\s|,|;|$)")
UID_RE = re.compile(r"^[0-9a-f]{32}$")

_job = {"cancel": False, "running": False}


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def _default_sketchdump_dir():
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sketchdump")
    for c in (here, "~/Downloads/Workflow AI/SketchDump", "~/.local/share/sketchdump"):
        p = os.path.expanduser(c)
        if os.path.isfile(os.path.join(p, "sketchdump.py")):
            return p
    return here


def split_links(text):
    """Split pasted text (newlines, spaces, glued URLs) into separate links."""
    out = []
    for token in re.split(r"[\s,;]+", text.strip()):
        if not token:
            continue
        found = LINK_RE.findall(token)
        out.extend(found if found else [token])
    return out


WINE_URL = ("https://github.com/Kron4ek/Wine-Builds/releases/download/proton-11.0-3/"
            "wine-proton-11.0-3-amd64.tar.xz")
_helpers = {"checked": False, "missing": []}


def data_dir():
    d = os.path.join(bpy.utils.user_resource('CONFIG'), "sketchfab_grid")
    os.makedirs(d, exist_ok=True)
    return d


def libs_dir():
    return os.path.join(data_dir(), "libs")


def python_exe():
    """Blender's own Python (it already has numpy; Pillow is added by the first-time setup)."""
    exe = sys.executable or ""
    if exe and os.path.isfile(exe) and "python" in os.path.basename(exe).lower():
        return exe
    return shutil.which("python3") or "python3"


def find_wine():
    for name in ("wine", "wine64"):
        w = shutil.which(name)
        if w:
            return w
    portable = os.path.join(data_dir(), "wine", "bin", "wine")
    return portable if os.path.isfile(portable) else None


def helper_env():
    env = dict(os.environ)
    libs = libs_dir()
    env["PYTHONPATH"] = libs + os.pathsep + env.get("PYTHONPATH", "") if os.path.isdir(libs) else env.get("PYTHONPATH", "")
    env.setdefault("WINEDEBUG", "-all")
    w = find_wine()
    if w:
        env["SD_WINE"] = w
    return env


def python_for(sd_dir):
    for rel in (".venv/bin/python", ".venv/Scripts/python.exe"):
        p = os.path.join(sd_dir, rel)
        if os.path.isfile(p):
            return p
    return python_exe()


def helpers_missing(force=False):
    """What the add-on still needs on this computer (empty list = ready to use)."""
    if _helpers["checked"] and not force:
        return _helpers["missing"]
    missing = []
    try:
        r = subprocess.run([python_exe(), "-c", "import numpy, PIL"], env=helper_env(),
                           capture_output=True, timeout=60)
        if r.returncode != 0:
            missing.append("Pillow (image library)")
    except Exception:
        missing.append("Pillow (image library)")
    if not find_wine():
        missing.append("Wine (runs the model converter)")
    if sys.platform != "linux":
        missing.append("a Linux computer (Windows/macOS are not supported yet)")
    _helpers.update(checked=True, missing=missing)
    return missing


def run_setup(state):
    """Install Pillow and a portable Wine. Runs in a thread; reports through the state dict."""
    try:
        state["msg"] = "Installing Pillow ..."
        py = python_exe()
        if subprocess.run([py, "-c", "import PIL"], env=helper_env(), capture_output=True).returncode != 0:
            subprocess.run([py, "-m", "ensurepip", "--upgrade"], capture_output=True)
            r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check", "--target",
                                libs_dir(), "pillow"], capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError("Pillow install failed: " + (r.stderr or r.stdout)[-300:])
        if not find_wine():
            import urllib.request
            import tarfile
            dest = os.path.join(data_dir(), "wine")
            tmp = os.path.join(data_dir(), "wine.tar.xz")
            state["msg"] = "Downloading Wine (about 80 MB) ..."
            with urllib.request.urlopen(WINE_URL, timeout=60) as resp, open(tmp, "wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    got += len(chunk)
                    if total:
                        state["msg"] = f"Downloading Wine ... {got * 100 // total}%"
            state["msg"] = "Unpacking Wine ..."
            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(dest, exist_ok=True)
            with tarfile.open(tmp, "r:xz") as tf:
                for member in tf.getmembers():
                    parts = member.name.split("/", 1)
                    if len(parts) < 2 or not parts[1]:
                        continue
                    member.name = parts[1]
                    tf.extract(member, dest)
            os.remove(tmp)
        state["msg"] = "Checking ..."
        _helpers["checked"] = False
        left = helpers_missing(force=True)
        if left:
            raise RuntimeError("Still missing: " + ", ".join(left))
        state["msg"] = "Setup finished - ready to generate models."
    except Exception as exc:       # reported to the user by the operator
        state["error"] = str(exc)
    finally:
        state["done"] = True


def sketchdump_command(sd_dir, url, storage, save_fbx=False, save_blend=False):
    cmd = [python_for(sd_dir), "sketchdump.py", "--textures", "--gltf",
           "--fbx" if save_fbx else "--no-fbx", "--blend" if save_blend else "--no-blend",
           "--blender", bpy.app.binary_path, "-o", storage]
    w = find_wine()
    if w:
        cmd += ["--wine", w]
    return cmd + [url]


def world_bounds(objs):
    """World-space (min, max) of the deformed geometry (armatures/modifiers included)."""
    dg = bpy.context.evaluated_depsgraph_get()
    pts = []
    for o in objs:
        if o.type == 'EMPTY':
            pts.append(o.matrix_world.translation.copy())
        elif o.type in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META', 'CURVES', 'POINTCLOUD', 'VOLUME'}:
            ev = o.evaluated_get(dg)
            if any(any(c) for c in ev.bound_box):
                mw = ev.matrix_world
                pts.extend(mw @ Vector(c) for c in ev.bound_box)
            else:
                pts.append(ev.matrix_world.translation.copy())
    if not pts:
        return None
    mn = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    mx = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return mn, mx


def layout_grid(infos, spacing_x, spacing_y, columns, uniform=True, cell=None):
    """Same grid logic as Multi Import + Grid: cells sized by bounds, so no overlap."""
    items = [i for i in infos if i["bounds"]]
    n = len(items)
    if not n:
        return
    cols = columns if columns > 0 else math.ceil(math.sqrt(n))
    cols = min(cols, n)
    rows = math.ceil(n / cols)
    w = [i["bounds"][1].x - i["bounds"][0].x for i in items]
    d = [i["bounds"][1].y - i["bounds"][0].y for i in items]
    if cell is not None:   # fixed invisible box = fixed cell: perfectly regular grid
        w = [cell[0]] * n
        d = [cell[1]] * n
    elif uniform:   # grow each footprint by the empty's offset from the bounding-box centre
        for k, i in enumerate(items):
            o = i["root"].location
            cx_, cy_ = (i["bounds"][0].x + i["bounds"][1].x) / 2, (i["bounds"][0].y + i["bounds"][1].y) / 2
            w[k] += 2 * abs(cx_ - o.x)
            d[k] += 2 * abs(cy_ - o.y)
    if uniform:  # every cell the same size -> perfectly straight rows and columns
        col_w = [max(w)] * cols
        row_d = [max(d)] * rows
    else:
        col_w = [max((w[k] for k in range(c, n, cols)), default=0) for c in range(cols)]
        row_d = [max((d[k] for k in range(r * cols, min(n, (r + 1) * cols))), default=0) for r in range(rows)]
    x_off = [0.0]
    for c in range(cols - 1):
        x_off.append(x_off[-1] + col_w[c] + spacing_x)
    y_off = [0.0]
    for r in range(rows - 1):
        y_off.append(y_off[-1] - row_d[r] - spacing_y)
    x_off = [x - col_w[0] / 2 for x in x_off]
    y_off = [y + row_d[0] / 2 for y in y_off]
    for k, info in enumerate(items):
        r, c = divmod(k, cols)
        mn, mx = info["bounds"]
        tx = x_off[c] + col_w[c] / 2
        ty = y_off[r] - row_d[r] / 2
        if uniform:      # the EMPTY (footprint centre) sits exactly on the grid point -> straight rows of empties
            o = info["root"].location
            delta = Vector((tx - o.x, ty - o.y, -mn.z))
        else:
            delta = Vector((tx - (mn.x + mx.x) / 2, ty - (mn.y + mx.y) / 2, -mn.z))  # drop onto the ground (z=0)
        if delta.length_squared > 1e-18:
            info["root"].location = info["root"].location + delta
        info["bounds"] = (mn + delta, mx + delta)



# ----------------------------------------------------------------------------
# automatic "which way is up" detection
# ----------------------------------------------------------------------------
def _model_points(meshes, max_pts=24000):
    dg = bpy.context.evaluated_depsgraph_get()
    chunks = []
    for o in meshes:
        if o.type != 'MESH':
            continue
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        n = len(me.vertices)
        if n:
            co = np.empty(n * 3, dtype=np.float32)
            me.vertices.foreach_get("co", co)
            M = np.array(ev.matrix_world, dtype=np.float64)
            chunks.append(co.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3])
        ev.to_mesh_clear()
    if not chunks:
        return None
    P = np.concatenate(chunks)
    if len(P) > max_pts:
        P = P[np.random.default_rng(1).choice(len(P), max_pts, replace=False)]
    return P


_HULL_DIRS = np.array([[math.cos(t), math.sin(t)] for t in np.linspace(0, math.pi, 90, endpoint=False)])


def _hull2d(pts):
    """Convex hull of 2D points. Big clouds are first reduced to their extreme points in 90 directions
    (vectorised), then the exact hull of those few points is built."""
    pts = np.asarray(pts, dtype=float)
    if len(pts) > 300:
        proj = pts @ _HULL_DIRS.T
        keep = np.unique(np.concatenate([proj.argmax(0), proj.argmin(0)]))
        pts = pts[keep]
    pts = np.unique(np.round(pts, 6), axis=0)
    if len(pts) < 3:
        return pts
    pts = pts[np.lexsort((pts[:, 1], pts[:, 0]))]

    def half(seq):
        h = []
        for p in seq:
            while len(h) >= 2 and ((h[-1][0] - h[-2][0]) * (p[1] - h[-2][1])
                                   - (h[-1][1] - h[-2][1]) * (p[0] - h[-2][0])) <= 0:
                h.pop()
            h.append(p)
        return h
    lo, up = half(pts), half(pts[::-1])
    return np.array(lo[:-1] + up[:-1])


def stands_ok(P):
    """Cheap check: is the centre of mass over the support polygon of the model's lowest 20 %?
    (Centre of mass from a coarse occupancy grid, like detect_upright - not the point average, which
    over-weights dense heads/hands.)"""
    mn, mx = P.min(0), P.max(0)
    ext = np.maximum(mx - mn, 1e-9)
    N = 40
    idx = np.clip(((P - mn) / ext * N).astype(int), 0, N - 1)
    occ = np.zeros((N, N, N), bool)
    occ[idx[:, 0], idx[:, 1], idx[:, 2]] = True
    com = ((np.argwhere(occ) + 0.5) / N * ext + mn).mean(0)
    h = P[:, 2]
    slab = P[h <= mn[2] + max(0.2 * ext[2], 1e-9)]
    margin = _inside_margin(com[:2], _hull2d(slab[:, :2])) / max(float(ext[:2].max()), 1e-9)
    return margin > -0.01


def _poly_area(hull):
    if len(hull) < 3:
        return 0.0
    x, y = hull[:, 0], hull[:, 1]
    return 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))


def detect_facing(P, eyes=None):
    """After uprighting (+Z up, symmetry plane normal = X): does the model face +Y (returns 1) or -Y (-1)?

    Head cue: the highest slab (head, neck, ears, hat) sits ahead of the centre of mass.  Back-packs,
    tails and bags pull the centre of mass backwards, so this works for characters and animals alike.
    Returns 0 when the cue is too weak to trust - the model then keeps its authored facing."""
    ext = P.max(0) - P.min(0)
    com = P.mean(0)
    if eyes is not None and len(eyes) >= 3:      # eye meshes sit on the front of the face: strongest cue
        cue_eye = (eyes[:, 1].mean() - com[1]) / max(ext[1], 1e-9)
        if abs(cue_eye) >= 0.02:
            return 1 if cue_eye > 0 else -1
    hmax = P[:, 2].max()
    head = P[P[:, 2] >= hmax - max(0.12 * ext[2], 1e-9)]
    cue = (head[:, 1].mean() - com[1]) / max(ext[1], 1e-9)
    if abs(cue) < 0.06:
        return 0
    return 1 if cue > 0 else -1


def _inside_margin(pt, hull):
    """Signed distance from pt to the hull outline: >0 inside, <0 outside (works for points/lines)."""
    if len(hull) < 3:
        d = np.min(np.linalg.norm(hull - pt, axis=1)) if len(hull) else 1e9
        return -d
    inside, dmin = True, 1e18
    for i in range(len(hull)):
        a, b = hull[i], hull[(i + 1) % len(hull)]
        ab = b - a
        cross = ab[0] * (pt[1] - a[1]) - ab[1] * (pt[0] - a[0])
        if cross < 0:
            inside = False
        t = np.clip(np.dot(pt - a, ab) / max(np.dot(ab, ab), 1e-18), 0, 1)
        dmin = min(dmin, np.linalg.norm(pt - (a + t * ab)))
    return dmin if inside else -dmin


def detect_upright(P, standing_prior=False):
    """Return (rotation 3x3 mapping old->new coords, info) or (None, info) if already fine.

    1. Find the left/right mirror-symmetry axis (characters/animals/guns are symmetric).
    2. The 'up' axis must lie in that mirror plane -> two axes x two signs remain.
    3. Keep the authored pose if it is physically stable (centre of mass over the support
       polygon of its lowest points); otherwise pick the stable pose with the tallest extent and
       the centre of mass highest (feet down, head up).
    """
    mn, mx = P.min(0), P.max(0)
    ext = np.maximum(mx - mn, 1e-9)
    N = 40
    idx = np.clip(((P - mn) / ext * N).astype(int), 0, N - 1)
    occ = np.zeros((N, N, N), bool)
    occ[idx[:, 0], idx[:, 1], idx[:, 2]] = True
    ious = []
    for k in range(3):
        f = np.flip(occ, axis=k)
        ious.append((occ & f).sum() / max((occ | f).sum(), 1))
    order = np.argsort(ious)[::-1]
    lateral = int(order[0]) if ious[order[0]] - ious[order[1]] > 0.03 else None
    centres = (np.argwhere(occ) + 0.5) / N * ext + mn
    com = centres.mean(0)

    def evaluate(axis, sign):
        h = sign * P[:, axis]
        hmin, hext = h.min(), max(h.max() - h.min(), 1e-9)
        slab = P[h <= hmin + max(0.20 * hext, 1e-9)]
        hz = [a for a in range(3) if a != axis]
        hull = _hull2d(slab[:, hz])
        margin = _inside_margin(com[hz], hull) / max(ext[hz].max(), 1e-9)
        top = P[h >= h.max() - max(0.20 * hext, 1e-9)]
        a_bot = _poly_area(hull)
        a_top = _poly_area(_hull2d(top[:, hz]))
        return dict(axis=axis, sign=sign, margin=margin, ext=hext, a_bot=a_bot, a_top=a_top,
                    comfrac=(sign * com[axis] - hmin) / hext, stable=margin > -0.01)

    cand_axes = [a for a in range(3) if a != lateral]
    cands = [evaluate(a, s) for a in cand_axes for s in (1, -1)]
    cur = evaluate(2, 1)
    if standing_prior and lateral is not None:
        # rigged characters: stand on the taller of the two non-sideways axes, heavier (head/torso) side up
        a1, a2 = [a for a in range(3) if a != lateral]
        ax = a1 if ext[a1] >= ext[a2] else a2
        pair = [evaluate(ax, 1), evaluate(ax, -1)]
        pick = max(pair, key=lambda c: c["comfrac"])
        x = np.zeros(3); x[lateral] = 1.0
        z = np.zeros(3); z[ax] = pick["sign"]
        R = np.array([x, np.cross(z, x), z])
        info = dict(lateral=lateral, ious=[round(float(i), 3) for i in ious], current_stable=bool(cur["stable"]),
                    current_margin=round(float(cur["margin"]), 3), action=f"rig: up=axis{ax}{'+' if pick['sign'] > 0 else '-'}")
        return (None if np.allclose(R, np.eye(3)) else R), info
    info = dict(lateral=lateral, ious=[round(float(i), 3) for i in ious], current_stable=bool(cur["stable"]),
                current_margin=round(float(cur["margin"]), 3))

    def upright_score(c):   # wide base under a narrow top (wheels/hooves/feet down, antenna/head up)
        return (c["a_bot"] + 1e-9) / (max(c["a_top"], 0.02 * c["a_bot"]) + 1e-9)

    stable = [c for c in cands if c["stable"]]
    if cur["stable"] and (lateral is None or lateral != 2):
        pick = cur                         # authored pose can stand -> keep it
        info["action"] = "keep"
    else:
        if not stable:
            stable = [max(cands, key=lambda c: c["margin"])]
        best_ext = max(c["ext"] for c in stable)
        tall = [c for c in stable if c["ext"] >= 0.85 * best_ext]
        pick = max(tall, key=upright_score)
        info["action"] = f"up=axis{pick['axis']}{'+' if pick['sign'] > 0 else '-'}"
    up_axis, up_sign = pick["axis"], pick["sign"]
    # lateral -> X (so a character faces +-Y); otherwise keep the horizontal axis closest to X
    horiz = [a for a in range(3) if a != up_axis]
    lat = lateral if (lateral is not None and lateral in horiz) else horiz[0]
    z = np.zeros(3); z[up_axis] = up_sign
    x = np.zeros(3); x[lat] = 1.0
    y = np.cross(z, x)
    R = np.array([x, y, z])          # rows = new axes expressed in old coords
    if np.allclose(R, np.eye(3)):
        return None, info
    return R, info


MEMORY_FILE = os.path.join(os.path.expanduser("~"), ".config", "sketchfab_grid", "orientations.json")


def _load_memory():
    try:
        import json
        with open(MEMORY_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def remember_orientation(name, R3):
    import json
    mem = _load_memory()
    mem[name] = [[int(round(v)) for v in row] for row in R3]
    os.makedirs(os.path.dirname(MEMORY_FILE), exist_ok=True)
    with open(MEMORY_FILE, "w") as fh:
        json.dump(mem, fh, indent=1)


def root_rotation3(root):
    """Pure rotation of the model root relative to how it was authored (scale removed, snapped)."""
    m3 = root.matrix_world.to_3x3().normalized()
    return np.array([[round(m3[r][c]) for c in range(3)] for r in range(3)], dtype=float)


def rotate_model(context, root, R3):
    """Rotate the model's root empty about its own origin by the 3x3 matrix R3 (old->new)."""
    from mathutils import Matrix
    R4 = Matrix(R3.tolist()).to_4x4()
    mw = root.matrix_world.copy()
    loc = mw.translation.copy()
    mw.translation = (0, 0, 0)
    new = R4 @ mw
    new.translation = loc
    root.matrix_world = new
    context.view_layer.update()


def ground_model(context, info):
    b = world_bounds(info["objs"])
    if b:
        info["root"].matrix_world.translation.z -= b[0].z
        context.view_layer.update()


def health_check(context, info):
    """Return a list of human-readable problems found with an arranged model."""
    warns = []
    meshes = [o for o in info["objs"] if o.type == 'MESH']
    if not meshes:
        return ["no geometry"]
    if any(o.type == 'ARMATURE' for o in info["objs"]) or any(o.animation_data and o.animation_data.action for o in info["objs"]):
        warns.append("still has a skeleton or animation")
    pe, pi = info.get("parts_expected"), info.get("parts_imported")
    if pe is not None and pi is not None and pi < pe:
        warns.append(f"only {pi} of {pe} parts imported - model may be missing pieces")
    b = world_bounds(meshes)
    root = info["root"]
    if b:
        h = max(b[1].z - b[0].z, 1e-6)
        if abs(b[0].z) > 0.01 * h:
            warns.append("not standing on the ground")
        o = root.matrix_world.translation
        if abs(o.z - b[0].z) > 0.01 * h:
            warns.append("empty is not on the ground")
    P = _model_points(meshes, max_pts=8000)
    if P is not None and len(P) > 10:
        try:
            if not stands_ok(P):
                warns.append("pose may not be able to stand (check it is upright)")
        except Exception:
            pass
    return warns


def recenter_origin(context, info):
    """Put the model's empty at the middle of its bounding box, on the ground (geometry stays put)."""
    meshes = [o for o in info["objs"] if o.type == 'MESH']
    bb = world_bounds(meshes)
    if not bb:
        return
    cx, cy, z0 = (bb[0].x + bb[1].x) / 2, (bb[0].y + bb[1].y) / 2, bb[0].z
    root = info["root"]
    kids = [(c, c.matrix_world.copy()) for c in root.children]
    mw = root.matrix_world.copy()
    mw.translation = (cx, cy, z0)
    root.matrix_world = mw
    for c, m in kids:
        c.matrix_world = m
    context.view_layer.update()


def box_dims(props):
    if props.box_cube:
        return (props.box_x, props.box_x, props.box_x)
    return (props.box_x, props.box_y, props.box_z)


def model_aabb(root, force=False):
    """Bounding box of the model in the empty's own frame (unscaled, unrotated), cached on the empty.
    Everything that follows (fit, layout, rotate) is plain arithmetic on these 6 numbers - no scene evaluation."""
    if not force and "sfg_aabb" in root:
        v = root["sfg_aabb"]
        return np.array(v[:3], dtype=float), np.array(v[3:], dtype=float)
    bpy.context.view_layer.update()
    inv = root.matrix_world.inverted()
    dg = bpy.context.evaluated_depsgraph_get()
    mn = np.full(3, 1e30)
    mx = np.full(3, -1e30)
    for o in root.children_recursive:
        if o.type != 'MESH':
            continue
        ev = o.evaluated_get(dg)
        for c in ev.bound_box:
            q = np.array(inv @ (ev.matrix_world @ Vector(c)))
            mn = np.minimum(mn, q)
            mx = np.maximum(mx, q)
    if mn[0] > mx[0]:
        mn = mx = np.zeros(3)
    root["sfg_aabb"] = [float(x) for x in (*mn, *mx)]
    return mn, mx


def _aabb_corners(mn, mx):
    return np.array([[x, y, z] for x in (mn[0], mx[0]) for y in (mn[1], mx[1]) for z in (mn[2], mx[2])])


def _root_rot(root):
    return np.array(root.rotation_euler.to_matrix())


def world_aabb_fast(root):
    """World-space (min, max) of a model from its cached box, current rotation, scale and location."""
    mn, mx = model_aabb(root)
    W = (_aabb_corners(mn, mx) * root.scale.x) @ _root_rot(root).T + np.array(root.location)
    return W.min(0), W.max(0)


def pose_height(root):
    """Height of the model in its CURRENT pose, in unscaled units (relative to the empty)."""
    mn, mx = model_aabb(root)
    Rc = _aabb_corners(mn, mx) @ _root_rot(root).T
    return max(float(Rc[:, 2].max() - Rc[:, 2].min()), 1e-9)


def fit_fast(root, props):
    """Uniform scale so the model fills the invisible box as much as possible (never distorted)."""
    mn, mx = model_aabb(root)
    Rc = _aabb_corners(mn, mx) @ _root_rot(root).T            # scale 1, relative to the empty
    zmin = float(Rc[:, 2].min())
    h = max(float(Rc[:, 2].max()) - zmin, 1e-9)
    if props.size_mode == 'BOX':
        bx, by, bz = box_dims(props)
        hx = max(float(np.abs(Rc[:, 0]).max()), 1e-9)          # empty = box centre, so measure from it
        hy = max(float(np.abs(Rc[:, 1]).max()), 1e-9)
        f = min(bx / (2 * hx), by / (2 * hy), bz / h)
    elif props.normalize > 0:
        if props.size_mode == 'HEIGHT':
            if "sfg_h" not in root:
                root["sfg_h"] = h                     # remember the standing height
            size = float(root["sfg_h"])               # a model turned onto its side keeps its standing height
        else:
            size = float((Rc.max(0) - Rc.min(0)).max())
        f = props.normalize / size if size > 0 else 1.0
    else:
        return 1.0
    if abs(root.scale.x - f) > 1e-9 * max(1.0, abs(f)) or abs(root.scale.y - f) > 1e-9 or abs(root.scale.z - f) > 1e-9:
        root.scale = (f, f, f)
    return f


def fit_scale(context, info, props):
    root = info["root"]
    root.scale = (1.0, 1.0, 1.0)
    model_aabb(root)
    fit_fast(root, props)


def layout_fast(infos, props):
    """Straight grid for all models using only cached boxes; also gives every empty the same visible size."""
    for info in infos:
        mn, mx = world_aabb_fast(info["root"])
        info["bounds"] = (Vector(mn), Vector(mx))
    cell = box_dims(props)[:2] if props.size_mode == 'BOX' else None
    layout_grid(infos, props.spacing_x, props.spacing_y, props.columns, props.uniform_cells or cell is not None, cell)
    for info in infos:
        r = info["root"]
        if r.empty_display_type != 'PLAIN_AXES':
            r.empty_display_type = 'PLAIN_AXES'
        want = props.empty_size / max(r.scale.x, 1e-9)                      # same size on screen for every empty
        if abs(r.empty_display_size - want) > 1e-6 * max(1.0, want):
            r.empty_display_size = want


def prepare_model(context, info, props, upright=True, rescale=True, use_memory=True):
    """Everything that happens to ONE model, once: upright -> facing -> same size -> origin at the feet."""
    context.view_layer.update()
    meshes = [o for o in info["objs"] if o.type == 'MESH']
    remembered = _load_memory().get(info["name"]) if (use_memory and upright) else None
    if remembered:
        R = np.array(remembered, dtype=float)
        if not np.allclose(R, np.eye(3)):
            rotate_model(context, info["root"], R)
        info["upright"] = {"action": "remembered"}
        info["fixed_facing"] = True
        print(f"[Sketchfab Grid] {info['name']}: using remembered orientation")
    elif upright and props.auto_upright:
        P = _model_points(meshes)
        if P is not None and len(P) > 10:
            R, why = detect_upright(P, standing_prior=bool(info.get("rigged")))
            info["upright"] = why
            if R is not None:
                rotate_model(context, info["root"], R)
            if props.face_front and why.get("lateral") is not None:
                context.view_layer.update()
                P2 = _model_points(meshes)
                eye_objs = [o for o in meshes if "eye" in o.name.lower()
                            or any(sl.material and "eye" in sl.material.name.lower() for sl in o.material_slots)]
                eyes = _model_points(eye_objs) if eye_objs and len(eye_objs) < len(meshes) else None
                if P2 is not None and detect_facing(P2, eyes) > 0:
                    info["root"].rotation_euler.z += math.pi   # turn to face the front (-Y)
                    context.view_layer.update()
                    why["facing"] = "turned 180"
                info["fixed_facing"] = True
            print(f"[Sketchfab Grid] {info['name']}: {why}")
    if props.align_x and upright and not info.get("fixed_facing"):
        b = world_bounds(info["objs"])
        if b and (b[1].z - b[0].z) < max(b[1].x - b[0].x, b[1].y - b[0].y) * 0.9 \
                and (b[1].y - b[0].y) > (b[1].x - b[0].x) * 1.05:
            info["root"].rotation_euler.z += math.pi / 2       # long, low things (guns, cars) lie along X
            context.view_layer.update()
    info["root"].scale = (1.0, 1.0, 1.0)
    context.view_layer.update()
    recenter_origin(context, info)                              # origin = middle-down of the whole model
    model_aabb(info["root"], force=True)                         # cache the box once
    if upright or "sfg_h" not in info["root"]:
        info["root"]["sfg_h"] = pose_height(info["root"])         # standing height (kept when models are turned later)
    if rescale:
        fit_fast(info["root"], props)                           # uniform scale (scales about the origin)


def layout_all(context, infos, props):
    """Straight grid on the ground for every prepared model (arithmetic only - safe after each import)."""
    layout_fast(infos, props)
    context.view_layer.update()


def arrange(context, infos, props, upright=True, rescale=True, use_memory=True, progress=None):
    """Prepare every model, then lay them out (used by Tidy / Re-grid)."""
    for k, info in enumerate(infos):
        prepare_model(context, info, props, upright, rescale, use_memory)
        if progress:
            progress(k + 1)
    layout_all(context, infos, props)


def _layer_collection(layer_coll, coll):
    if layer_coll.collection == coll:
        return layer_coll
    for child in layer_coll.children:
        found = _layer_collection(child, coll)
        if found:
            return found
    return None


def _has_shear(mw):
    m3 = mw.to_3x3()
    c = [m3.col[i].normalized() for i in range(3)]
    return max(abs(c[0].dot(c[1])), abs(c[0].dot(c[2])), abs(c[1].dot(c[2]))) > 1e-3


def detach_keep_world(o, mw):
    """Unparent while keeping the exact world placement.

    Nested non-uniform scales (common in 3ds Max exports) combine into a shear that a single
    location/rotation/scale cannot hold, so for those the matrix is baked into the mesh itself."""
    from mathutils import Matrix
    o.parent = None
    if o.type == 'MESH' and _has_shear(mw) and not any(md.type == 'ARMATURE' for md in o.modifiers):
        if o.data.users > 1:
            o.data = o.data.copy()
        o.data.transform(mw)
        o.matrix_world = Matrix.Identity(4)
    else:
        o.matrix_world = mw


def import_gltf_model(context, gltf_path, name, normalize, clean_grey=True, clean_normals=True):
    """Import one glTF into its own collection under one empty; return layout info."""
    scene = context.scene
    coll = bpy.data.collections.new(name)
    scene.collection.children.link(coll)
    lc = _layer_collection(context.view_layer.layer_collection, coll)
    prev = context.view_layer.active_layer_collection
    if lc:
        context.view_layer.active_layer_collection = lc
    before = set(bpy.data.objects)
    try:
        bpy.ops.import_scene.gltf(filepath=gltf_path)
    finally:
        context.view_layer.active_layer_collection = prev
    new = [o for o in bpy.data.objects if o not in before]
    if not new:
        raise RuntimeError("glTF import produced no objects")
    try:
        import json
        with open(gltf_path, encoding="utf-8") as fh:
            parts_expected = sum(1 for nd in json.load(fh).get("nodes", []) if "mesh" in nd)
    except Exception:
        parts_expected = None
    parts_imported = sum(1 for o in new if o.type == 'MESH')
    context.view_layer.update()
    # drop the importer's inner empties (RootNode etc.); meshes keep their world transform
    inner = [o for o in new if o.type == 'EMPTY']
    if inner:
        keep = [o for o in new if o.type != 'EMPTY']
        mats = {o: o.matrix_world.copy() for o in keep}
        inner_set = set(inner)
        for o in keep:
            if o.parent in inner_set:
                detach_keep_world(o, mats[o])
        for e in inner:
            bpy.data.objects.remove(e, do_unlink=True)
        new = keep
        context.view_layer.update()
    if not new:
        raise RuntimeError("glTF contained no geometry")
    info = finalize_model(context, coll, name, new, normalize, clean_grey, clean_normals)
    info["parts_expected"], info["parts_imported"] = parts_expected, parts_imported
    try:
        import json
        with open(os.path.join(os.path.dirname(gltf_path), "model_hint.json"), encoding="utf-8") as fh:
            info["rigged"] = bool(json.load(fh).get("rigged"))
    except Exception:
        info["rigged"] = False
    info["root"]["sfg_rigged"] = bool(info["rigged"])
    return info


def count_bad_orientation(me):
    """Edges shared by two faces whose winding disagrees (= flipped faces)."""
    bm = bmesh.new(); bm.from_mesh(me)
    bad = 0
    for e in bm.edges:
        if len(e.link_loops) == 2:
            l0, l1 = e.link_loops
            if l0.vert == l1.vert:
                bad += 1
    bm.free()
    return bad


def fix_normals(context, o, sharp_angle=math.radians(40)):
    """Weld seams, drop junk faces, make every face point outward, smooth shading, no custom normals.
    Skips meshes the add-on already cleaned; no Python loops over faces/edges."""
    me = o.data
    if o.type != 'MESH' or not len(me.polygons) or me.get("sfg_clean"):
        return
    ov = dict(object=o, active_object=o, selected_objects=[o], selected_editable_objects=[o])
    if me.has_custom_normals:        # imported custom normals can disagree with the repaired faces
        try:
            with context.temp_override(**ov):
                bpy.ops.mesh.customdata_custom_splitnormals_clear()
        except Exception:
            pass
    bm = bmesh.new()
    bm.from_mesh(me)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)
    bmesh.ops.dissolve_degenerate(bm, dist=1e-6, edges=bm.edges)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(me)
    bm.free()
    me.update()
    # junk (zero-area faces, loose edges / vertices) found with numpy; the slow bmesh pass only runs if needed
    n_f = len(me.polygons)
    area = np.empty(n_f, dtype=np.float32)
    me.polygons.foreach_get("area", area)
    bad_f = np.nonzero(area < 1e-12)[0]
    n_l = len(me.loops)
    le = np.empty(n_l, dtype=np.int32)
    me.loops.foreach_get("edge_index", le)
    used_e = np.zeros(len(me.edges), dtype=bool)
    used_e[le] = True
    lv = np.empty(n_l, dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)
    used_v = np.zeros(len(me.vertices), dtype=bool)
    used_v[lv] = True
    if len(bad_f) or not used_e.all() or not used_v.all():
        bm = bmesh.new()
        bm.from_mesh(me)
        bm.faces.ensure_lookup_table()
        if len(bad_f):
            bmesh.ops.delete(bm, geom=[bm.faces[i] for i in bad_f], context='FACES_ONLY')
        bmesh.ops.delete(bm, geom=[e for e in bm.edges if not e.link_faces], context='EDGES')
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context='VERTS')
        bm.to_mesh(me)
        bm.free()
        me.update()
    try:                              # smooth shading with crisp hard edges, done in C
        with context.temp_override(**ov):
            bpy.ops.object.shade_smooth_by_angle(angle=sharp_angle)
    except Exception:
        me.polygons.foreach_set("use_smooth", np.ones(len(me.polygons), dtype=bool))
        me.update()
    me["sfg_clean"] = True


def strip_rig(context, objs):
    """Default pose only: delete every animation, put skeletons in REST pose, bake that pose into the
    meshes and delete the skeletons (and their bone gizmos). Returns the remaining (non-armature) objects."""
    def alive(o):
        try:
            return bool(o) and o.name in bpy.data.objects
        except ReferenceError:
            return False

    objs = [o for o in objs if alive(o)]
    arms = [o for o in objs if o.type == 'ARMATURE']
    # the glTF importer draws bones with a helper "Icosphere" mesh object - remove it with the skeleton
    gizmos = set()
    for a in arms:
        for pb in a.pose.bones:
            if pb.custom_shape is not None:
                gizmos.add(pb.custom_shape)
    survivors = [o for o in objs if o.type != 'ARMATURE' and o not in gizmos]
    actions = set()

    def grab(idb):
        ad = getattr(idb, "animation_data", None)
        if ad:
            if ad.action:
                actions.add(ad.action)
            for t in ad.nla_tracks:
                for st in t.strips:
                    if st.action:
                        actions.add(st.action)

    for o in objs:
        grab(o)
        if o.data is not None:
            grab(o.data)
        if o.type == 'MESH' and o.data.shape_keys:
            grab(o.data.shape_keys)
    for o in objs:
        o.animation_data_clear()
        if o.data is not None and hasattr(o.data, "animation_data_clear"):
            o.data.animation_data_clear()
        if o.type == 'MESH' and o.data.shape_keys:
            o.data.shape_keys.animation_data_clear()
    for a in arms:
        a.data.pose_position = 'REST'
        for pb in a.pose.bones:
            pb.location = (0, 0, 0)
            pb.rotation_quaternion = (1, 0, 0, 0)
            pb.rotation_euler = (0, 0, 0)
            pb.scale = (1, 1, 1)
    context.view_layer.update()
    dg = context.evaluated_depsgraph_get()
    for o in objs:
        if o.type == 'MESH' and any(md.type == 'ARMATURE' for md in o.modifiers):
            ev = o.evaluated_get(dg)
            new = bpy.data.meshes.new_from_object(ev, preserve_all_data_layers=True, depsgraph=dg)
            old = o.data
            o.data = new
            for md in list(o.modifiers):
                if md.type == 'ARMATURE':
                    o.modifiers.remove(md)
            o.vertex_groups.clear()
            if old.users == 0:
                bpy.data.meshes.remove(old)
    for a in arms:
        data = a.data
        bpy.data.objects.remove(a, do_unlink=True)
        if data.users == 0:
            bpy.data.armatures.remove(data)
    for g in gizmos:
        try:
            gdata = g.data
            bpy.data.objects.remove(g, do_unlink=True)
            if gdata is not None and gdata.users == 0:
                bpy.data.meshes.remove(gdata)
        except Exception:
            pass
    for c in list(bpy.data.collections):
        if c.name.startswith("glTF_not_exported") and not c.objects:
            bpy.data.collections.remove(c)
    for act in actions:
        try:
            bpy.data.actions.remove(act)
        except Exception:
            pass
    context.view_layer.update()
    return survivors


def prune_specks(context, meshes, ratio=0.005):
    """Delete tiny leftover marker geometry (a few vertices, ~1 mm) that skews size and position."""
    ms = [o for o in meshes if o.type == 'MESH' and not o.children]
    if len(meshes) < 2:
        return meshes
    context.view_layer.update()
    diag = {}
    for o in meshes:
        if o.type == 'MESH':
            b = world_bounds([o])
            diag[o] = (b[1] - b[0]).length if b else 0.0
    biggest = max(diag.values(), default=0.0)
    if biggest <= 0:
        return meshes
    dead = [o for o in ms if diag.get(o, 1.0) < ratio * biggest]
    if not dead or len(dead) >= len(ms):
        return meshes
    for o in dead:
        bpy.data.objects.remove(o, do_unlink=True)
    return [o for o in meshes if o not in dead]


def finalize_model(context, coll, name, meshes, normalize, clean_grey, clean_normals=True):
    """Group meshes under ONE empty at their bottom-centre, scale to size, grey colour."""
    meshes = strip_rig(context, meshes)
    meshes = prune_specks(context, meshes)
    if clean_normals:
        for o in meshes:
            if o.type == 'MESH':
                fix_normals(context, o)
    context.view_layer.update()
    if clean_grey:  # neutral clay colour in Solid view; textures stay for Material/Rendered view
        for o in meshes:
            for slot in o.material_slots:
                if slot.material:
                    slot.material.diffuse_color = (0.72, 0.72, 0.72, 1.0)
    s = set(meshes)
    roots = [o for o in meshes if o.parent not in s]
    b = world_bounds(meshes)
    empty = bpy.data.objects.new(name, None)
    empty["sfg_model"] = True
    empty.empty_display_type = 'PLAIN_AXES'
    if b:
        mn, mx = b
        empty.location = Vector(((mn.x + mx.x) / 2, (mn.y + mx.y) / 2, mn.z))
        empty.empty_display_size = max(0.05, max(b[1] - b[0]) * 0.08)
    coll.objects.link(empty)
    context.view_layer.update()
    inv = empty.matrix_world.inverted()
    for o in roots:
        mw = o.matrix_world.copy()
        o.parent = empty
        o.matrix_parent_inverse = inv
        o.matrix_world = mw
    context.view_layer.update()
    return {"name": name, "root": empty, "objs": list(meshes) + [empty]}


def _descendants(o):
    out = []
    for c in o.children:
        out.append(c)
        out.extend(_descendants(c))
    return out


def tidy_scene_models(context, normalize, clean_grey, clean_normals=True, progress=None):
    """Rebuild every model already in the scene: one empty each, same size, on the ground."""
    scene = context.scene
    tops = [o for o in scene.objects if o.parent is None and o.type == 'EMPTY'
            and any(d.type != 'EMPTY' for d in _descendants(o))]
    infos = []
    for top in tops:
        name = top.name
        coll = top.users_collection[0] if top.users_collection else scene.collection
        desc = _descendants(top)
        meshes = [d for d in desc if d.type != 'EMPTY']
        empties = [d for d in desc if d.type == 'EMPTY'] + [top]
        context.view_layer.update()
        mats = {o: o.matrix_world.copy() for o in meshes}
        mset = set(meshes)
        for o in meshes:
            if o.parent not in mset:
                detach_keep_world(o, mats[o])
        for e in empties:
            bpy.data.objects.remove(e, do_unlink=True)
        context.view_layer.update()
        infos.append(finalize_model(context, coll, name, meshes, normalize, clean_grey, clean_normals))
        if progress:
            progress(len(infos))
    context.view_layer.update()
    for info in infos:
        info["bounds"] = world_bounds(info["objs"])
    return infos


def fit_viewport_clip(context, force=False):
    """Keep the 3D viewport's near/far planes sane. A huge far/near ratio (e.g. 0.01 m .. 1,000,000 m)
    leaves no depth precision and surfaces flicker black while zooming."""
    meshes = [o for o in context.scene.objects if o.type == 'MESH']
    b = world_bounds(meshes) if meshes else None
    diag = (b[1] - b[0]).length if b else 100.0
    end = max(1000.0, diag * 3)
    start = max(0.01, end / 100000)
    for w in context.window_manager.windows:
        for a in w.screen.areas:
            if a.type != 'VIEW_3D':
                continue
            sp = a.spaces.active
            if force or sp.clip_end / max(sp.clip_start, 1e-9) > 200000 or sp.clip_end < diag * 1.5:
                sp.clip_start, sp.clip_end = start, end


def show_result(context, infos, clean_grey):
    fit_viewport_clip(context, force=True)
    for w in context.window_manager.windows:
        for a in w.screen.areas:
            if a.type != 'VIEW_3D':
                continue
            sp = a.spaces.active
            if clean_grey:
                sp.shading.type = 'SOLID'
                sp.shading.color_type = 'MATERIAL'
            else:
                sp.shading.type = 'MATERIAL'      # Material Preview: textures and colours visible
            sp.overlay.show_relationship_lines = False   # no dashed parent lines cluttering the view
            region = next((r for r in a.regions if r.type == 'WINDOW'), None)
            if region:
                try:
                    for o in context.view_layer.objects:
                        o.select_set(False)
                    for info in infos:
                        info["root"].select_set(True)
                    with context.temp_override(window=w, area=a, region=region):
                        bpy.ops.view3d.view_selected()
                except Exception:
                    pass


# ----------------------------------------------------------------------------
# data
# ----------------------------------------------------------------------------
_live = {"last": 0.0, "timer": False, "dirty": False, "fit": False}


def scene_roots(scene):
    """The add-on's models in a scene (flagged empties; older scenes fall back to top-level empties with meshes)."""
    roots = [o for o in scene.objects if o.parent is None and o.type == 'EMPTY' and o.get("sfg_model")]
    if not roots:
        roots = [o for o in scene.objects if o.parent is None and o.type == 'EMPTY'
                 and any(d.type == 'MESH' for d in _descendants(o))]
        for r in roots:
            r["sfg_model"] = True
    return roots


def scene_models(scene):
    return [{"name": r.name, "root": r, "objs": [r] + list(r.children_recursive)} for r in scene_roots(scene)]


def _apply_now(fit, force=False):
    try:
        scene = bpy.context.scene
        props = scene.sfg
        if _job["running"] or (not props.live_layout and not force):
            return
        roots = scene_roots(scene)
        if not roots:
            return
        infos = [{"name": r.name, "root": r} for r in roots]
        if fit:
            for info in infos:
                fit_fast(info["root"], props)
        layout_fast(infos, props)
    except Exception as exc:           # never break the UI over a layout refresh
        print("[Sketchfab Grid] live layout failed:", exc)


def _schedule(fit):
    """Apply a slider change right away. The update is plain arithmetic (well under 1 ms), so there is nothing
    to gain from delaying or batching it - Blender already merges mouse events itself."""
    _apply_now(fit)


def _live_layout(self, context):
    _schedule(False)


def _live_refit(self, context):
    _schedule(True)


def _url_update(self, context):
    """Pasting several links into one field spreads them over separate rows."""
    value = self.url
    links = split_links(value) if value else []
    if len(links) <= 1:
        if links and links[0] != value:
            self.url = links[0]
        return
    props = context.scene.sfg
    idx = next((i for i, l in enumerate(props.links) if l.as_pointer() == self.as_pointer()), None)
    self["url"] = links[0]
    for k, link in enumerate(links[1:], 1):
        pos = (idx + k) if idx is not None else len(props.links)
        if pos < len(props.links) and not props.links[pos].url.strip():
            props.links[pos]["url"] = link
        else:
            item = props.links.add()
            item["url"] = link
            if idx is not None:
                props.links.move(len(props.links) - 1, min(pos, len(props.links) - 1))


class SFG_Link(PropertyGroup):
    url: StringProperty(name="Link", description="Sketchfab model link", update=_url_update)
    state: StringProperty(default="")
    warn: StringProperty(default="")


class SFG_Props(PropertyGroup):
    links: CollectionProperty(type=SFG_Link)
    storage: StringProperty(name="Storage Folder", subtype='DIR_PATH',
                            default="~/Downloads/Amodel",
                            description="Every model gets its own sub-folder in here")
    spacing_x: FloatProperty(name="Horizontal Spacing", default=2.0, min=0.0, unit='LENGTH', update=_live_layout)
    spacing_y: FloatProperty(name="Vertical Spacing", default=2.0, min=0.0, unit='LENGTH', update=_live_layout)
    empty_size: FloatProperty(name="Empty Size", default=1.0, min=0.01, unit='LENGTH', update=_live_layout,
                              description="Visible size of every model's empty (the same for all models)")
    rotate_axis: EnumProperty(name="Rotate around", default='Z',
                              items=[('X', "X", "Rotate around the red X axis"),
                                     ('Y', "Y", "Rotate around the green Y axis"),
                                     ('Z', "Z", "Rotate around the blue Z axis (turn on the spot)")])
    live_layout: BoolProperty(name="Apply to models in the scene", default=True,
                              description="Changing spacing, columns or box size re-arranges the models already imported")
    columns: IntProperty(name="Columns", default=0, min=0, update=_live_layout,
                         description="Models per row (0 = automatic square-ish grid)")
    normalize: FloatProperty(name="Model Size", default=10.0, min=0.0, unit='LENGTH', update=_live_refit,
                             description="Scale every model so its largest side is this long "
                                         "(0 = keep the downloaded size; Sketchfab models are often huge)")
    uniform_cells: BoolProperty(name="Equal-size cells", default=True, update=_live_layout,
                                description="Every model gets a cell of the same size, so rows and columns line up")
    align_x: BoolProperty(name="Align long side to X", default=True,
                          description="Turn each model so its longest horizontal side runs along X (same facing)")
    auto_upright: BoolProperty(name="Auto upright", default=True,
                               description="Detect each model's up direction and stand it on its feet")
    face_front: BoolProperty(name="Face the same way", default=True,
                             description="Turn every model to face the front (-Y)")
    size_mode: EnumProperty(name="Size by", update=_live_refit,
                            items=[('BOX', "Fit in box", "Scale every model (uniformly, never distorted) to fill an invisible box"),
                                   ('HEIGHT', "Height", "Every model gets the same height"),
                                   ('LARGEST', "Largest side", "Largest dimension is the same")],
                            default='BOX')
    box_cube: BoolProperty(name="Cube", default=True, update=_live_refit,
                           description="Use one size for width, depth and height of the box")
    box_x: FloatProperty(name="Box Width (X)", default=10.0, min=0.001, unit='LENGTH', update=_live_refit,
                         description="Invisible box every model must fit inside (cube: this size for all sides)")
    box_y: FloatProperty(name="Box Depth (Y)", default=10.0, min=0.001, unit='LENGTH', update=_live_refit)
    box_z: FloatProperty(name="Box Height (Z)", default=10.0, min=0.001, unit='LENGTH', update=_live_refit)
    clean_normals: BoolProperty(name="Clean normals", default=True,
                                description="Weld seams, remove junk faces, fix flipped faces and shade smooth")
    clean_grey: BoolProperty(name="Clean grey Solid view", default=False,
                             description="Show models as neutral grey in Solid view (textures are kept for "
                                         "Material Preview / Rendered)")
    save_fbx: BoolProperty(name="Also save FBX", default=False)
    save_blend: BoolProperty(name="Also save .blend", default=False)
    status: StringProperty(default="")


class SFG_Prefs(AddonPreferences):
    bl_idname = __name__

    sketchdump_dir: StringProperty(name="SketchDump folder", subtype='DIR_PATH',
                                   default=_default_sketchdump_dir())

    def draw(self, context):
        self.layout.prop(self, "sketchdump_dir")
        self.layout.label(text="Folder that contains sketchdump.py (the add-on ships its own copy)")
        miss = helpers_missing()
        self.layout.label(text="Ready to use" if not miss else "Missing: " + ", ".join(miss),
                          icon='CHECKMARK' if not miss else 'ERROR')
        if miss:
            self.layout.operator("sfg.setup", icon='IMPORT')


def _prefs(context):
    ad = context.preferences.addons.get(__name__)
    return ad.preferences.sketchdump_dir if ad else _default_sketchdump_dir()


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------
class SFG_OT_add(Operator):
    bl_idname = "sfg.add_link"
    bl_label = "Add link"
    bl_description = "Add one more link row"

    def execute(self, context):
        context.scene.sfg.links.add()
        return {'FINISHED'}


class SFG_OT_remove(Operator):
    bl_idname = "sfg.remove_link"
    bl_label = "Remove link"
    index: IntProperty()

    def execute(self, context):
        links = context.scene.sfg.links
        if 0 <= self.index < len(links) and not _job["running"]:
            links.remove(self.index)
        return {'FINISHED'}


class SFG_OT_paste(Operator):
    bl_idname = "sfg.paste_links"
    bl_label = "Paste links"
    bl_description = "Paste every link from the clipboard, one per row"

    def execute(self, context):
        links = split_links(context.window_manager.clipboard or "")
        if not links:
            self.report({'WARNING'}, "Clipboard has no links")
            return {'CANCELLED'}
        props = context.scene.sfg
        for link in links:
            empty = next((l for l in props.links if not l.url.strip()), None)
            item = empty if empty is not None else props.links.add()
            item["url"] = link
        return {'FINISHED'}


class SFG_OT_clear(Operator):
    bl_idname = "sfg.clear_links"
    bl_label = "Clear"

    def execute(self, context):
        if not _job["running"]:
            context.scene.sfg.links.clear()
            context.scene.sfg.links.add()
        return {'FINISHED'}


class SFG_OT_tidy(Operator):
    bl_idname = "sfg.tidy"
    bl_label = "Repair & stand up all"
    bl_description = ("Fix models already in the scene: one empty each, same size, standing on the "
                      "ground, laid out on the grid without overlap")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.sfg
        if context.object and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        wm = context.window_manager
        total = max(1, len(scene_roots(context.scene)))
        wm.progress_begin(0, total * 2)
        try:
            infos = tidy_scene_models(context, props.normalize, props.clean_grey, props.clean_normals,
                                      progress=lambda k: wm.progress_update(k))
            if not infos:
                self.report({'WARNING'}, "No models found in the scene")
                return {'CANCELLED'}
            arrange(context, infos, props, use_memory=False,
                    progress=lambda k: wm.progress_update(total + k))
        finally:
            wm.progress_end()
        show_result(context, infos, props.clean_grey)
        bad = []
        for info in infos:
            for w in health_check(context, info):
                bad.append(f"{info['name']}: {w}")
        for line in bad:
            print(f"[Sketchfab Grid] {line}")
        self.report({'WARNING' if bad else 'INFO'},
                    f"Tidied {len(infos)} model(s)" + (f" - {len(bad)} warning(s), see the system console" if bad else " - all checks passed"))
        return {'FINISHED'}


def _selected_model_roots(context):
    roots = []
    for o in context.selected_objects or ([context.object] if context.object else []):
        r = o
        while r.parent:
            r = r.parent
        if r not in roots:
            roots.append(r)
    return roots


def _model_info(root):
    objs = [root] + list(root.children_recursive)
    return {"name": root.name, "root": root, "objs": objs}


def _selected_models(context):
    """Model roots (empties with parts) the current selection belongs to."""
    roots = []
    for o in context.selected_objects or []:
        r = o
        while r.parent:
            r = r.parent
        if r.type == 'EMPTY' and r.children and r not in roots:
            roots.append(r)
    return roots


class SFG_OT_rotate(Operator):
    bl_idname = "sfg.rotate_model"
    bl_label = "Rotate model"
    bl_description = "Rotate the selected model(s) around the chosen axis; they are then put back on the ground and refitted"
    bl_options = {'REGISTER', 'UNDO'}
    degrees: FloatProperty(default=90.0)

    @classmethod
    def description(cls, context, properties):
        d = properties.degrees
        axis = context.scene.sfg.rotate_axis if context and hasattr(context.scene, "sfg") else "Z"
        if abs(abs(d) - 180) < 1e-6:
            return f"Turn the selected model 180 degrees around the {axis} axis, then put it back on the ground"
        return (f"Turn only the selected model {d:+.0f} degrees around the {axis} axis; its size and the other models stay as they are "
                f"({'Left = minus' if d < 0 else 'Right = plus'}; press the other button to go back)")

    def execute(self, context):
        roots = _selected_models(context)
        if not roots:
            self.report({'WARNING'}, "Click a model first")
            return {'CANCELLED'}
        props = context.scene.sfg
        R = np.array(Matrix.Rotation(math.radians(self.degrees), 3, props.rotate_axis))
        for r in roots:
            spot = (r.location.x, r.location.y)          # keep the model in its own grid spot
            keep = r.scale.copy()                        # a turn must not change the size
            if "sfg_h" not in r:
                r["sfg_h"] = pose_height(r)              # remember its standing height before turning it
            rotate_model(context, r, R)                  # about the model's own origin
            recenter_origin(context, _model_info(r))     # empty back to the middle-down of the new pose
            model_aabb(r, force=True)
            r.scale = keep
            r.location = (spot[0], spot[1], 0.0)         # standing on the ground, same place as before
            want = props.empty_size / max(r.scale.x, 1e-9)
            if abs(r.empty_display_size - want) > 1e-6 * max(1.0, want):
                r.empty_display_size = want
        # Deliberately NO re-layout and NO re-fit: turning one model must not move or resize anything.
        # ("Re-arrange grid" re-fits and re-spaces everything when you ask for it.)
        return {'FINISHED'}


class SFG_OT_regrid(Operator):
    bl_idname = "sfg.regrid"
    bl_label = "Re-arrange grid"
    bl_description = "Keep every model's rotation; only re-apply size, ground and grid layout"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.sfg
        roots = [o for o in context.scene.objects if o.parent is None and o.type == 'EMPTY' and o.children]
        infos = [_model_info(r) for r in roots]
        if not infos:
            return {'CANCELLED'}
        for r in roots:
            r["sfg_model"] = True
            if "sfg_aabb" in r:
                del r["sfg_aabb"]
        arrange(context, infos, props, upright=False)
        show_result(context, infos, props.clean_grey)
        return {'FINISHED'}


class SFG_OT_setup(Operator):
    bl_idname = "sfg.setup"
    bl_label = "First-time setup"
    bl_description = "One-time download of what the add-on needs (Pillow and a portable Wine, about 80 MB)"

    _timer = None

    def invoke(self, context, event):
        if _job["running"]:
            return {'CANCELLED'}
        _job["running"] = True
        self.state = {"msg": "Starting ...", "done": False, "error": ""}
        threading.Thread(target=run_setup, args=(self.state,), daemon=True).start()
        self._timer = context.window_manager.event_timer_add(0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        props = context.scene.sfg
        props.status = self.state["msg"]
        for w in context.window_manager.windows:
            for a in w.screen.areas:
                a.tag_redraw()
        if self.state["done"]:
            context.window_manager.event_timer_remove(self._timer)
            _job["running"] = False
            if self.state["error"]:
                props.status = "Setup failed: " + self.state["error"][:120]
                self.report({'ERROR'}, self.state["error"])
                return {'CANCELLED'}
            self.report({'INFO'}, props.status)
            return {'FINISHED'}
        return {'PASS_THROUGH'}


class SFG_OT_cancel(Operator):
    bl_idname = "sfg.cancel"
    bl_label = "Cancel"

    def execute(self, context):
        _job["cancel"] = True
        return {'FINISHED'}


class SFG_OT_generate(Operator):
    bl_idname = "sfg.generate"
    bl_label = "Generate models"
    bl_description = "Download every link with SketchDump, import the models and arrange them on a grid"

    _timer = None

    def invoke(self, context, event):
        if _job["running"]:
            return {'CANCELLED'}
        props = context.scene.sfg
        self.sd_dir = os.path.expanduser(_prefs(context))
        if not os.path.isfile(os.path.join(self.sd_dir, "sketchdump.py")):
            self.report({'ERROR'}, f"sketchdump.py not found in {self.sd_dir} (set it in the add-on preferences)")
            return {'CANCELLED'}
        miss = helpers_missing(force=True)
        if miss:
            self.report({'ERROR'}, "First-time setup needed: " + ", ".join(miss) + " - press 'First-time setup'")
            return {'CANCELLED'}
        self.jobs = [l for l in props.links if l.url.strip()]
        if not self.jobs:
            self.report({'ERROR'}, "Paste at least one Sketchfab link")
            return {'CANCELLED'}
        self.storage = os.path.abspath(os.path.expanduser(props.storage or "~/Downloads/Amodel"))
        os.makedirs(self.storage, exist_ok=True)
        for l in self.jobs:
            l.state = "queued"
            l.warn = ""
        self.pos = -1
        self.pre_warn = {}
        self.proc = None
        self.log = None
        self.infos = []
        _job.update(cancel=False, running=True)
        self._timer = context.window_manager.event_timer_add(0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        props.status = f"Starting {len(self.jobs)} model(s)…"
        self._redraw(context)
        return {'RUNNING_MODAL'}

    def _redraw(self, context):
        for w in context.window_manager.windows:
            for a in w.screen.areas:
                a.tag_redraw()

    def _start_next(self, context):
        self.pos += 1
        if self.pos >= len(self.jobs):
            return False
        props = context.scene.sfg
        link = self.jobs[self.pos]
        link.state = "working…"
        cmd = sketchdump_command(self.sd_dir, link.url.strip(), self.storage, props.save_fbx, props.save_blend)
        self.log = tempfile.NamedTemporaryFile("w+", suffix="_sfg.log", delete=False)
        self.proc = subprocess.Popen(cmd, cwd=self.sd_dir, stdout=self.log, env=helper_env(),
                                     stderr=subprocess.STDOUT, text=True)
        return True

    def _read_log(self):
        try:
            with open(self.log.name, "r", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def _finish_job(self, context):
        props = context.scene.sfg
        link = self.jobs[self.pos]
        text = self._read_log()
        rc = self.proc.returncode
        self.proc = None
        try:
            self.log.close()
            os.unlink(self.log.name)
        except OSError:
            pass
        if "clean-up skipped" in text or "clean-up failed" in text or "WARNING: only" in text:
            self.pre_warn[self.pos] = ("SketchDump clean-up failed - model may contain junk" if "clean-up" in text
                                       else "SketchDump reports missing parts")
        m = re.findall(r"gltf\s+->\s+(.+\.gltf)", text)
        gltf = m[-1].strip() if m else None
        if rc != 0 or not gltf or not os.path.isfile(gltf):
            link.state = "failed"
            tail = "\n".join(l for l in text.replace("\r", "\n").splitlines() if l.strip())[-600:]
            print(f"[Sketchfab Grid] {link.url} failed:\n{tail}")
            self.report({'WARNING'}, f"Model {self.pos + 1} failed — see the system console")
            return
        name = os.path.splitext(os.path.basename(gltf))[0]
        try:
            info = import_gltf_model(context, gltf, name, props.normalize, props.clean_grey, props.clean_normals)
            info["link"] = self.pos
            prepare_model(context, info, props)          # upright, size, facing, origin - once
            self.infos.append(info)
            layout_all(context, self.infos, props)       # the grid grows as models arrive
            link.state = "done"
        except Exception as exc:
            link.state = "failed"
            print(f"[Sketchfab Grid] import failed for {gltf}: {exc}")
            self.report({'WARNING'}, f"Model {self.pos + 1} import failed: {exc}")

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        props = context.scene.sfg
        if _job["cancel"]:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
            for l in self.jobs:
                if l.state in ("queued", "working…"):
                    l.state = "cancelled"
            return self._end(context, "Cancelled.")
        if self.proc is None:
            if not self._start_next(context):
                return self._end(context, None)
        elif self.proc.poll() is not None:
            self._finish_job(context)
            if not self._start_next(context):
                return self._end(context, None)
        if self.proc is not None:
            lines = [l.strip() for l in self._read_log().replace("\r", "\n").splitlines() if l.strip()]
            last = lines[-1][:60] if lines else ""
            props.status = f"Model {self.pos + 1} of {len(self.jobs)}: {last}"
        self._redraw(context)
        return {'PASS_THROUGH'}

    def _end(self, context, message):
        props = context.scene.sfg
        context.window_manager.event_timer_remove(self._timer)
        _job["running"] = False
        if self.infos:
            layout_all(context, self.infos, props)
            show_result(context, self.infos, props.clean_grey)
            for info in self.infos:
                warns = health_check(context, info)
                if info.get("link") in self.pre_warn:
                    warns.insert(0, self.pre_warn[info["link"]])
                info["warnings"] = warns
                if warns and info.get("link") is not None and info["link"] < len(self.jobs):
                    self.jobs[info["link"]].warn = " | ".join(warns)
                    print(f"[Sketchfab Grid] {info['name']}: " + "; ".join(warns))
        done = len(self.infos)
        props.status = message or f"Done — {done} of {len(self.jobs)} model(s) imported on a grid."
        self.report({'INFO'}, props.status)
        self._redraw(context)
        return {'FINISHED'}


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------
class VIEW3D_PT_sfg(Panel):
    bl_label = "Sketchfab Link → Grid"
    bl_idname = "VIEW3D_PT_sketchfab_grid"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Sketchfab Grid"

    def draw(self, context):
        props = context.scene.sfg
        lay = self.layout
        busy = _job["running"]
        missing = helpers_missing()
        if missing:
            sb = lay.box()
            sb.label(text="First-time setup needed", icon='ERROR')
            for m_ in missing:
                sb.label(text=m_, icon='DOT')
            row = sb.row()
            row.scale_y = 1.5
            row.enabled = not busy and sys.platform == "linux"
            row.operator("sfg.setup", text="First-time setup (one-time download)", icon='IMPORT')

        box = lay.box()
        box.label(text="1. Storage folder", icon='FILE_FOLDER')
        box.prop(props, "storage", text="")

        box = lay.box()
        head = box.row()
        head.label(text="2. Links", icon='LINKED')
        head.operator("sfg.paste_links", text="Paste", icon='PASTEDOWN')
        head.operator("sfg.add_link", text="Add", icon='ADD')
        if not len(props.links):
            box.label(text="Press Add, then paste a link")
        for i, item in enumerate(props.links):
            card = box.box()
            row = card.row(align=True)
            num = row.row(align=True)
            num.ui_units_x = 1.2                  # fixed narrow number column -> the link field gets the width
            num.label(text=f"{i + 1}")
            sub = row.row(align=True)
            sub.enabled = not busy
            sub.prop(item, "url", text="")
            if item.state:
                st = row.row(align=True)
                st.ui_units_x = 1.0                       # small fixed status icon on the same line
                icon = 'ERROR' if (item.warn or item.state == 'failed') else {'done': 'CHECKMARK'}.get(item.state, 'TIME')
                st.label(text="", icon=icon)
            rm = row.row(align=True)
            rm.enabled = not busy
            rm.operator("sfg.remove_link", text="", icon='X').index = i
            if item.state in ('queued', 'working…', 'cancelled'):
                card.label(text=item.state, icon='TIME')
            for line in (item.warn.split(" | ") if item.warn else []):
                card.label(text=line, icon='DOT')

        box = lay.box()
        box.label(text="3. Grid (no overlap)", icon='GRID')
        box.prop(props, "live_layout")
        col = box.column(align=True)
        col.prop(props, "spacing_x")
        col.prop(props, "spacing_y")
        col.prop(props, "columns")
        col.prop(props, "empty_size")
        col.prop(props, "size_mode")
        if props.size_mode == 'BOX':
            col.prop(props, "box_cube")
            if props.box_cube:
                col.prop(props, "box_x", text="Box Size")
            else:
                col.prop(props, "box_x")
                col.prop(props, "box_y")
                col.prop(props, "box_z")
        else:
            col.prop(props, "normalize")
        col.prop(props, "auto_upright")
        col.prop(props, "face_front")
        col.prop(props, "uniform_cells")
        col.prop(props, "align_x")
        col.prop(props, "clean_grey")
        col.prop(props, "clean_normals")
        row = box.row()
        row.prop(props, "save_fbx", text="Save FBX")
        row.prop(props, "save_blend", text="Save Blend")

        col = lay.column()
        col.scale_y = 1.6
        if busy:
            col.operator("sfg.cancel", text="Cancel", icon='CANCEL')
        else:
            col.enabled = not missing
            col.operator("sfg.generate", text="Generate models", icon='IMPORT')
        if not busy:
            # ---- models already in the scene ----------------------------------------------------
            sc_box = lay.box()
            sc_box.label(text="Models in the scene", icon='OUTLINER_COLLECTION')
            col = sc_box.column(align=True)
            col.operator("sfg.tidy", text="Repair & stand up all", icon='MODIFIER')
            col.operator("sfg.regrid", text="Re-arrange grid", icon='GRID')

            rot = lay.box()
            rot.label(text="Rotate selected model", icon='FILE_REFRESH')
            sel = bool(_selected_models(context))
            if not sel:
                rot.label(text="Click a model in the viewport first", icon='INFO')
            row = rot.row(align=True)
            row.label(text="Around")
            row.prop(props, "rotate_axis", expand=True)
            row = rot.row(align=True)
            row.enabled = sel
            row.scale_y = 1.3
            op = row.operator("sfg.rotate_model", text="Left 90°", icon='LOOP_BACK')
            op.degrees = -90
            op = row.operator("sfg.rotate_model", text="180°", icon='FILE_REFRESH')
            op.degrees = 180
            op = row.operator("sfg.rotate_model", text="Right 90°", icon='LOOP_FORWARDS')
            op.degrees = 90
        if props.status:
            lay.label(text=props.status)


CLASSES = (SFG_Link, SFG_Props, SFG_Prefs, SFG_OT_add, SFG_OT_remove, SFG_OT_paste,
           SFG_OT_clear, SFG_OT_setup, SFG_OT_tidy, SFG_OT_rotate, SFG_OT_regrid, SFG_OT_cancel, SFG_OT_generate,
           VIEW3D_PT_sfg)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.sfg = PointerProperty(type=SFG_Props)


def unregister():
    del bpy.types.Scene.sfg
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
