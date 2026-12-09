"""Expand shared-node references in Sketchfab ``file.osgjs`` files.

Sketchfab reuses a mesh several times by writing the node once and then referencing it by
``UniqueID`` (e.g. four wheels sharing one wheel mesh).  The bundled ``osgconv.exe`` silently
drops those references, so instanced parts (wheels, saddles, repeated props...) go missing.
We replace each reference by a real copy before converting.
"""

from __future__ import annotations

import copy
import itertools
import json
from pathlib import Path

__all__ = ["expand_references"]

_NODE_TYPES = ("osg.Node", "osg.MatrixTransform", "osg.Geometry", "osg.Group")


def expand_references(src: str | Path, dst: str | Path) -> int:
    """Write ``dst`` with node references expanded. Returns how many were expanded."""
    data = json.loads(Path(src).read_text(encoding="utf-8"))

    full: dict[int, dict] = {}

    def collect(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.startswith("osg.") and isinstance(v, dict) and "UniqueID" in v and len(v) > 1:
                    full.setdefault(v["UniqueID"], v)
                collect(v)
        elif isinstance(o, list):
            for x in o:
                collect(x)

    collect(data)
    if not full:
        return 0
    counter = itertools.count(max(full) + 1000)

    def renumber(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.startswith("osg.") and isinstance(v, dict) and "UniqueID" in v and len(v) > 1:
                    v["UniqueID"] = next(counter)
                renumber(v)
        elif isinstance(o, list):
            for x in o:
                renumber(x)

    count = 0

    def expand(o):
        nonlocal count
        if isinstance(o, dict):
            for k in list(o.keys()):
                v = o[k]
                if k in _NODE_TYPES and isinstance(v, dict) and set(v.keys()) == {"UniqueID"} \
                        and v["UniqueID"] in full:
                    cp = copy.deepcopy(full[v["UniqueID"]])
                    renumber(cp)
                    cp["UniqueID"] = next(counter)
                    o[k] = cp
                    count += 1
                    expand(cp)
                else:
                    expand(v)
        elif isinstance(o, list):
            for x in o:
                expand(x)

    expand(data)
    if count:
        Path(dst).write_text(json.dumps(data), encoding="utf-8")
    return count


# ---------------------------------------------------------------------------
# osgconv sometimes writes a wrong rotation/scale for a node (e.g. permutation-type rotations such as
# a saddle turned 120 degrees about a diagonal axis).  The .osgjs file holds the exact matrices, so
# we copy them back into the glTF.
# ---------------------------------------------------------------------------
def _quat_matrix(q):
    import numpy as np
    x, y, z, w = q
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def fix_gltf_transforms(osgjs_path: str | Path, gltf_path: str | Path) -> tuple[int, int]:
    """Return (nodes fixed, transform nodes checked). Leaves the file alone if the trees don't match."""
    import numpy as np
    osg = json.loads(Path(osgjs_path).read_text(encoding="utf-8"))
    mts: list[dict] = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "osg.MatrixTransform" and isinstance(v, dict) and "Matrix" in v:
                    mts.append(v)
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(osg)
    gp = Path(gltf_path)
    gl = json.loads(gp.read_text(encoding="utf-8"))
    nodes = gl.get("nodes", [])
    kids = {c for n in nodes for c in n.get("children", [])}
    order: list[int] = []

    def dfs(i):
        if "mesh" not in nodes[i]:
            order.append(i)
        for c in nodes[i].get("children", []):
            dfs(c)

    for r in [i for i in range(len(nodes)) if i not in kids]:
        dfs(r)
    if len(order) != len(mts):
        return 0, len(order)           # structure differs: do not guess
    fixed = 0
    G_of: dict[int, "np.ndarray"] = {}
    for mt, i in zip(mts, order):
        flat = [float(v) for v in mt["Matrix"]]
        G = np.array(flat).reshape(4, 4).T          # same flat layout, column-major
        G_of[i] = G
        n = nodes[i]
        H = _quat_matrix(n.get("rotation", [0, 0, 0, 1])) * np.array(n.get("scale", [1, 1, 1]))[None, :]
        t = np.array(n.get("translation", [0, 0, 0]))
        if np.abs(G[:3, :3] - H).max() > 0.01 or np.abs(G[:3, 3] - t).max() > 0.01:
            for key in ("translation", "rotation", "scale"):
                n.pop(key, None)
            n["matrix"] = flat
            fixed += 1

    baked = _bake_sheared_trees(gl, nodes, kids, G_of)
    if fixed or baked:
        gp.write_text(json.dumps(gl), encoding="utf-8")
    return fixed + baked, len(order)


def _has_shear(G) -> bool:
    import numpy as np
    c = [G[:3, k] for k in range(3)]
    ln = [np.linalg.norm(v) for v in c]
    if min(ln) < 1e-9:
        return False
    return max(abs(np.dot(c[a], c[b])) / (ln[a] * ln[b]) for a, b in ((0, 1), (0, 2), (1, 2))) > 1e-3


def _bake_sheared_trees(gl, nodes, kids, G_of) -> int:
    """glTF cannot store a shear in a node.  For every scene tree containing one, multiply the final
    matrix into the vertex data (POSITION / NORMAL) and reset the transforms of that tree."""
    import base64
    import numpy as np

    def local(i):
        if i in G_of:
            return G_of[i]
        n = nodes[i]
        if "matrix" in n:
            return np.array(n["matrix"], dtype=float).reshape(4, 4).T
        M = np.eye(4)
        M[:3, :3] = _quat_matrix(n.get("rotation", [0, 0, 0, 1])) * np.array(n.get("scale", [1, 1, 1]))[None, :]
        M[:3, 3] = n.get("translation", [0, 0, 0])
        return M

    def tree(i, acc):
        acc.append(i)
        for c in nodes[i].get("children", []):
            tree(c, acc)
        return acc

    buffers = gl.get("buffers", [])
    views = gl.get("bufferViews", [])
    accessors = gl.get("accessors", [])
    raw_cache: dict[int, bytearray] = {}

    def buf(bi):
        if bi not in raw_cache:
            uri = buffers[bi].get("uri", "")
            if not uri.startswith("data:"):
                return None
            raw_cache[bi] = bytearray(base64.b64decode(uri.split(",", 1)[1]))
        return raw_cache[bi]

    def float_view(ai, comps):
        a = accessors[ai]
        if a.get("componentType") != 5126 or "bufferView" not in a:
            return None
        v = views[a["bufferView"]]
        if v.get("byteStride", 0) not in (0, comps * 4):
            return None
        b = buf(v["buffer"])
        if b is None:
            return None
        off = v.get("byteOffset", 0) + a.get("byteOffset", 0)
        return b, off, a["count"]

    done_acc: set = set()
    baked_minmax: dict = {}
    count = 0
    for root in [i for i in range(len(nodes)) if i not in kids]:
        members = tree(root, [])
        if not any(_has_shear(local(i)) for i in members):
            continue
        # world matrix of every mesh node in this tree
        def walk(i, parent_M):
            nonlocal count
            M = parent_M @ local(i)
            n = nodes[i]
            if "mesh" in n:
                N3 = np.linalg.inv(M[:3, :3]).T
                for prim in gl["meshes"][n["mesh"]].get("primitives", []):
                    for attr, kind in (("POSITION", "p"), ("NORMAL", "n")):
                        ai = prim.get("attributes", {}).get(attr)
                        if ai is None:
                            continue
                        fv = float_view(ai, 3)
                        if fv is None:
                            continue
                        b, off, cnt = fv
                        key = (views[accessors[ai]["bufferView"]]["buffer"], off, cnt, kind)   # views/accessors may share bytes
                        if key in done_acc:
                            if kind == "p" and key in baked_minmax:
                                accessors[ai]["min"], accessors[ai]["max"] = baked_minmax[key]
                            continue
                        arr = np.frombuffer(bytes(b[off:off + cnt * 12]), dtype="<f4").reshape(-1, 3).astype(np.float64)
                        if kind == "p":
                            arr = arr @ M[:3, :3].T + M[:3, 3]
                            accessors[ai]["min"] = [float(x) for x in arr.min(0)]
                            accessors[ai]["max"] = [float(x) for x in arr.max(0)]
                            baked_minmax[key] = (accessors[ai]["min"], accessors[ai]["max"])
                        else:
                            arr = arr @ N3.T
                            ln = np.linalg.norm(arr, axis=1, keepdims=True)
                            arr = arr / np.maximum(ln, 1e-12)
                        b[off:off + cnt * 12] = arr.astype("<f4").tobytes()
                        done_acc.add(key)
                count += 1
            for c in n.get("children", []):
                walk(c, M)
        walk(root, np.eye(4))
        for i in members:
            for key in ("translation", "rotation", "scale", "matrix"):
                nodes[i].pop(key, None)
    for bi, data in raw_cache.items():
        buffers[bi]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(bytes(data)).decode("ascii")
    return count


def count_expected_parts(osgjs_path: str | Path) -> int:
    """Number of solid geometries (those carrying a StateSet; wireframe duplicates have none)."""
    data = json.loads(Path(osgjs_path).read_text(encoding="utf-8"))
    n = 0

    def walk(o):
        nonlocal n
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "osg.Geometry" and isinstance(v, dict) and len(v) > 1 and "StateSet" in v:
                    n += 1
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return n


def count_gltf_parts(gltf_path: str | Path) -> int:
    gl = json.loads(Path(gltf_path).read_text(encoding="utf-8"))
    return sum(1 for nd in gl.get("nodes", []) if "mesh" in nd)


# ---------------------------------------------------------------------------
# Rigged models: bake the DEFAULT pose into the vertices and drop skeleton + animation.
# osgconv's skin data does not survive in other tools (the mesh collapses), but the .osgjs file
# holds everything needed:  world_vertex = v * InvBind_bone * BoneMatrixInSkeletonSpace * SkeletonWorld.
# ---------------------------------------------------------------------------
def bake_default_pose(osgjs_path: str | Path, gltf_path: str | Path) -> int:
    """Return how many skinned meshes were baked (0 = nothing to do / file untouched)."""
    import base64
    import numpy as np

    gp = Path(gltf_path)
    gl = json.loads(gp.read_text(encoding="utf-8"))
    if not gl.get("skins"):
        if gl.pop("animations", None) is not None:
            gp.write_text(json.dumps(gl), encoding="utf-8")
        return 0
    osg = json.loads(Path(osgjs_path).read_text(encoding="utf-8"))

    bones: list[dict] = []
    sk_world: list = []

    def walk(o, acc):
        """acc = accumulated row-vector world matrix of the parents."""
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "osgAnimation.Skeleton" and isinstance(v, dict):
                    M = np.array(v.get("Matrix", np.eye(4).ravel().tolist()), dtype=float).reshape(4, 4)
                    world = M @ acc
                    sk_world.append(world)
                    for c in v.get("Children", []):
                        bone(c, -1)
                    return
                if k == "osg.MatrixTransform" and isinstance(v, dict) and "Matrix" in v:
                    walk(v.get("Children", []), np.array(v["Matrix"], dtype=float).reshape(4, 4) @ acc)
                    continue
                walk(v, acc)
        elif isinstance(o, list):
            for x in o:
                walk(x, acc)

    def bone(o, parent):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "osgAnimation.Bone" and isinstance(v, dict):
                    i = len(bones)
                    bones.append({"name": v.get("Name"), "parent": parent,
                                  "M": np.array(v["Matrix"], dtype=float).reshape(4, 4),
                                  "IBM": np.array(v["InvBindMatrixInSkeletonSpace"], dtype=float).reshape(4, 4)})
                    for c in v.get("Children", []):
                        bone(c, i)
                    return
                bone(v, parent)
        elif isinstance(o, list):
            for x in o:
                bone(x, parent)

    walk(osg, np.eye(4))
    if not bones or not sk_world:
        return 0
    ms: list = [None] * len(bones)
    for i, b in enumerate(bones):
        ms[i] = b["M"] if b["parent"] < 0 else b["M"] @ ms[b["parent"]]
    by_name = {b["name"]: i for i, b in enumerate(bones)}
    SW = sk_world[0]

    nodes = gl["nodes"]
    buffers, views, accessors = gl.get("buffers", []), gl.get("bufferViews", []), gl.get("accessors", [])
    cache: dict[int, bytearray] = {}

    def buf(bi):
        if bi not in cache:
            uri = buffers[bi].get("uri", "")
            if not uri.startswith("data:"):
                return None
            cache[bi] = bytearray(base64.b64decode(uri.split(",", 1)[1]))
        return cache[bi]

    def read(ai, comps, dtype):
        a = accessors[ai]
        v = views[a["bufferView"]]
        b = buf(v["buffer"])
        off = v.get("byteOffset", 0) + a.get("byteOffset", 0)
        return b, off, np.frombuffer(bytes(b[off:off + a["count"] * comps * np.dtype(dtype).itemsize]),
                                     dtype=dtype).reshape(a["count"], comps)

    ctype = {5126: "<f4", 5123: "<u2", 5121: "u1", 5125: "<u4"}
    done: set = set()
    baked = 0
    for node in nodes:
        if "skin" not in node or "mesh" not in node:
            continue
        skin = gl["skins"][node["skin"]]
        names = [nodes[j].get("name") for j in skin["joints"]]
        if any(n not in by_name for n in names):
            continue
        SKIN = np.array([bones[by_name[n]]["IBM"] @ ms[by_name[n]] for n in names])   # (J,4,4) row-vector
        for prim in gl["meshes"][node["mesh"]].get("primitives", []):
            at = prim["attributes"]
            if not all(k in at for k in ("POSITION", "JOINTS_0", "WEIGHTS_0")):
                continue
            pa = accessors[at["POSITION"]]
            key = (views[pa["bufferView"]]["buffer"], views[pa["bufferView"]].get("byteOffset", 0) + pa.get("byteOffset", 0))
            ja, wa = accessors[at["JOINTS_0"]], accessors[at["WEIGHTS_0"]]
            _, _, J = read(at["JOINTS_0"], 4, ctype[ja["componentType"]])
            _, _, W = read(at["WEIGHTS_0"], 4, ctype[wa["componentType"]])
            J = J.astype(int)
            W = W.astype(float)
            if wa["componentType"] != 5126:
                W = W / float({5121: 255.0, 5123: 65535.0}[wa["componentType"]])
            ws = W.sum(1, keepdims=True)
            W = np.where(ws > 1e-9, W / np.maximum(ws, 1e-9), W)
            for attr, comps in (("POSITION", 3), ("NORMAL", 3)):
                if attr not in at:
                    continue
                ai = at[attr]
                a = accessors[ai]
                v = views[a["bufferView"]]
                k2 = (v["buffer"], v.get("byteOffset", 0) + a.get("byteOffset", 0), attr)
                if k2 in done:
                    continue
                b, off, X = read(ai, 3, "<f4")
                X = X.astype(float)
                if attr == "POSITION":
                    Xh = np.c_[X, np.ones(len(X))]
                    out = np.zeros((len(X), 3))
                    for c in range(4):
                        out += W[:, c:c + 1] * np.einsum("ni,nij->nj", Xh, SKIN[J[:, c]])[:, :3]
                    out = (np.c_[out, np.ones(len(out))] @ SW)[:, :3]
                    a["min"] = [float(x) for x in out.min(0)]
                    a["max"] = [float(x) for x in out.max(0)]
                else:
                    out = np.zeros((len(X), 3))
                    for c in range(4):
                        R = SKIN[J[:, c]][:, :3, :3]
                        out += W[:, c:c + 1] * np.einsum("ni,nij->nj", X, R)
                    out = out @ SW[:3, :3]
                    out /= np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-12)
                b[off:off + len(out) * 12] = out.astype("<f4").tobytes()
                done.add(k2)
                if attr == "POSITION":
                    done.add(key + ("POSITION",))
            for dropped in ("JOINTS_0", "WEIGHTS_0"):
                at.pop(dropped, None)
        node.pop("skin", None)
        for kk in ("translation", "rotation", "scale", "matrix"):
            node.pop(kk, None)
        baked += 1
    if not baked:
        return 0
    # delete the skeleton: joint nodes (and any now-empty parents), skins and animations
    joints = {j for sk in gl["skins"] for j in sk["joints"]}
    drop = set(joints)
    parent_of = {c: i for i, n in enumerate(nodes) for c in n.get("children", [])}
    changed = True
    while changed:
        changed = False
        for i, n in enumerate(nodes):
            if i in drop or "mesh" in n:
                continue
            ch = n.get("children", [])
            if ch and all(c in drop for c in ch) and not any(kk in n for kk in ("camera",)):
                drop.add(i)
                changed = True
    keep = [i for i in range(len(nodes)) if i not in drop]
    remap = {old: new for new, old in enumerate(keep)}
    new_nodes = []
    for i in keep:
        n = dict(nodes[i])
        if "children" in n:
            ch = [remap[c] for c in n["children"] if c in remap]
            if ch:
                n["children"] = ch
            else:
                n.pop("children")
        new_nodes.append(n)
    gl["nodes"] = new_nodes
    for sc in gl.get("scenes", []):
        sc["nodes"] = [remap[c] for c in sc.get("nodes", []) if c in remap]
    kids = {c for n in new_nodes for c in n.get("children", [])}
    if gl.get("scenes"):
        gl["scenes"][0]["nodes"] = [i for i in range(len(new_nodes)) if i not in kids]
    gl.pop("skins", None)
    gl.pop("animations", None)
    for bi, data in cache.items():
        buffers[bi]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(bytes(data)).decode("ascii")
    gp.write_text(json.dumps(gl), encoding="utf-8")
    return baked
