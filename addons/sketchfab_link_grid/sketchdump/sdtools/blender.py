"""glTF -> .blend conversion without the bundled Windows ``gltf2blend.exe``.

The original tool simply launched Blender with a small Python script.  We do
the same thing natively: locate Blender, import the glTF (images packed) and
save a ``.blend`` next to it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

__all__ = ["find_blender", "gltf_to_blend"]


_SCRIPT = r'''
import bpy

gltf_file = {gltf!r}
blend_file = {blend!r}

# Remove the default startup objects so the .blend only holds the model.
bpy.ops.object.select_all(action="DESELECT")
for name in ("Cube", "Camera", "Light"):
    obj = bpy.data.objects.get(name)
    if obj is not None:
        obj.select_set(True)
bpy.ops.object.delete()


def _import_gltf(path):
    common = dict(
        filepath=path,
        filter_glob="*.glb;*.gltf",
        import_pack_images=True,
        merge_vertices=True,
        import_shading="NORMALS",
        guess_original_bind_pose=False,
        bone_heuristic="FORTUNE",
    )
    if bpy.app.version_string.startswith("3.6"):
        common["loglevel"] = 0
        common["export_import_convert_lighting_mode"] = "SPEC"
    else:
        common["import_webp_texture"] = False
        common["export_import_convert_lighting_mode"] = "COMPAT"
    try:
        bpy.ops.import_scene.gltf(**common)
    except TypeError:
        # Newer/older Blender builds may have dropped some keywords.
        bpy.ops.import_scene.gltf(
            filepath=path,
            import_pack_images=True,
            merge_vertices=True,
            import_shading="NORMALS",
        )


_import_gltf(gltf_file)
bpy.ops.wm.save_as_mainfile(filepath=blend_file)
print("Saved blend file:", blend_file)
'''


def find_blender(config: dict | None = None, explicit: str | None = None) -> str | None:
    """Return a usable Blender executable path, or ``None``."""
    candidates: list[str] = []

    for value in (explicit, (config or {}).get("blender_location")):
        if not value:
            continue
        value = os.path.expanduser(os.path.expandvars(str(value).strip().strip("'\"")))
        p = Path(value)
        if p.is_file():
            candidates.append(str(p))
            continue
        candidates.extend(
            str(x)
            for x in (
                p / "blender",
                p / "blender.exe",
                p / "Blender.app" / "Contents" / "MacOS" / "blender",
            )
            if x.is_file()
        )

    which = shutil.which("blender")
    if which:
        candidates.append(which)

    for base in ("/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender", "/opt/blender/blender"):
        if os.path.isfile(base) and os.access(base, os.X_OK):
            candidates.append(base)

    for base in sorted(Path("/opt").glob("blender*/blender")) + sorted(Path.home().glob("blender*/blender")):
        if base.is_file() and os.access(base, os.X_OK):
            candidates.append(str(base))

    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def gltf_to_blend(gltf_path: str | Path, blender: str) -> str:
    """Import ``gltf_path`` into Blender and save ``<stem>.blend``."""
    gltf = Path(gltf_path).resolve()
    if not gltf.is_file():
        raise FileNotFoundError(gltf)
    blend = gltf.with_suffix(".blend")

    with tempfile.NamedTemporaryFile("w", suffix="_gltf2blend.py", delete=False) as fh:
        fh.write(_SCRIPT.format(gltf=str(gltf), blend=str(blend)))
        script = fh.name

    try:
        cmd = [blender, "--background", "--factory-startup", "--python", script]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0 or not blend.is_file():
            tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-12:])
            raise RuntimeError(f"Blender could not import the glTF.\n{tail}")
        return str(blend)
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Automatic clean-up: remove Sketchfab wireframe junk, fix materials, re-export
# ---------------------------------------------------------------------------
_CLEAN_SCRIPT = r'''
import bpy, bmesh, os, shutil

gltf_file = {gltf!r}
fbx_file = {fbx!r}
blend_file = {blend!r}
tex_dir = {texdir!r}
raw_dir = {rawdir!r}

bpy.ops.object.select_all(action="DESELECT")
for name in ("Cube", "Camera", "Light"):
    obj = bpy.data.objects.get(name)
    if obj is not None:
        obj.select_set(True)
bpy.ops.object.delete()

bpy.ops.import_scene.gltf(filepath=gltf_file, import_pack_images=False, merge_vertices=True)

# 1) loose wireframe edges / stray verts, duplicate verts, normals
for o in list(bpy.data.objects):
    if o.type != "MESH":
        continue
    me = o.data
    bm = bmesh.new(); bm.from_mesh(me)
    bmesh.ops.delete(bm, geom=[e for e in bm.edges if not e.link_faces], context="EDGES")
    bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context="VERTS")
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-4)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(me); bm.free(); me.update()
    if not me.polygons:
        bpy.data.objects.remove(o)

# 1b) tiny leftover marker geometry (a few vertices, ~1 mm) skews size/position -> delete
from mathutils import Vector
def _diag(o):
    pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
    return (Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))) -
            Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))).length
_meshes = [o for o in bpy.data.objects if o.type == "MESH" and not o.children]
if len(_meshes) > 1:
    _d = {{o: _diag(o) for o in _meshes}}
    _big = max(_d.values())
    _dead = [o for o in _meshes if _d[o] < 0.005 * _big]
    if _big > 0 and len(_dead) < len(_meshes):
        for o in _dead:
            bpy.data.objects.remove(o, do_unlink=True)

# 2) blank "X.001" duplicate materials -> use the textured original
for o in bpy.data.objects:
    if o.type != "MESH":
        continue
    for s in o.material_slots:
        m = s.material
        if m and m.name[-4:-3] == "." and m.name[-3:].isdigit():
            base = bpy.data.materials.get(m.name[:-4])
            if base and base is not m:
                s.material = base
for m in list(bpy.data.materials):
    if m.users == 0:
        bpy.data.materials.remove(m)

# 3) keep the raw osgconv output, then write clean versions over it
os.makedirs(raw_dir, exist_ok=True)
for f in (gltf_file, fbx_file):
    if f and os.path.isfile(f):
        dst = os.path.join(raw_dir, os.path.basename(f))
        if not os.path.exists(dst):
            shutil.copy2(f, dst)

if blend_file:
    bpy.ops.wm.save_as_mainfile(filepath=blend_file)
    print("Saved blend file:", blend_file)

try:
    bpy.ops.export_scene.gltf(filepath=gltf_file, export_format="GLTF_SEPARATE",
                              export_texture_dir=tex_dir)
except TypeError:
    bpy.ops.export_scene.gltf(filepath=gltf_file, export_format="GLTF_SEPARATE")
if fbx_file:
    bpy.ops.export_scene.fbx(filepath=fbx_file, path_mode="COPY", embed_textures=True)
print("CLEAN_DONE")
'''


def clean_model(gltf_path, blender: str, fbx_path=None, want_blend: bool = True) -> dict:
    """Clean the osgconv output with Blender and rewrite glTF / FBX / .blend."""
    gltf = Path(gltf_path).resolve()
    if not gltf.is_file():
        raise FileNotFoundError(gltf)
    fbx = Path(fbx_path).resolve() if fbx_path else None
    blend = gltf.with_suffix(".blend") if want_blend else None
    texdir = "textures"
    script_text = _CLEAN_SCRIPT.format(
        gltf=str(gltf), fbx=str(fbx) if fbx else "", blend=str(blend) if blend else "",
        texdir=texdir, rawdir=str(gltf.parent / "raw"))
    with tempfile.NamedTemporaryFile("w", suffix="_sdclean.py", delete=False) as fh:
        fh.write(script_text)
        script = fh.name
    try:
        proc = subprocess.run([blender, "--background", "--factory-startup", "--python", script],
                              capture_output=True, text=True, cwd=str(gltf.parent))
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 or "CLEAN_DONE" not in out:
            tail = "\n".join(out.splitlines()[-12:])
            raise RuntimeError(f"Blender clean-up failed.\n{tail}")
        return {"gltf": str(gltf), "fbx": str(fbx) if fbx else None,
                "blend": str(blend) if blend else None}
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass
