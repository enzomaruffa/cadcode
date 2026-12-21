"""Linear-elastic static FEA on one solid — the structural half of CAD-as-TDD.

``simulate(part, fix=..., load=Force(...)|Displace(...), material=PETG)`` meshes
the solid with gmsh (quadratic tets, sizes follow local wall thickness), solves
with scikit-fem, and returns a ``SimResult`` whose numbers feed ``require``:

    sim = simulate(lid, fix=lid.faces().sort_by(Axis.X)[-1],
                   load=Displace(tip_faces, 1.35, Axis.Z), material=PETG)
    require(sim.max_strain_derated < 0.03, f"tongue strain {sim.max_strain_derated:.1%}")
    require(sim.reaction_force < 10, f"{sim.reaction_force:.1f} N to lift")

The heavy part (mesh + solve) always runs in a fresh subprocess with a hard
timeout: gmsh owns process-global state and signal handlers, and a bad mesh must
not take the backend down. Results are cached on disk by a hash of the BREP,
the load case and the material, so an unchanged scene re-runs in milliseconds.

Units: mm, N, MPa. FDM anisotropy: stress across layers (the part's print-up
axis, ``print_up``) is checked against ``material.layer_factor`` x yield, and the
governing direction is reported.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FEA_VERSION = "1"
DEFAULT_TIMEOUT_S = 90.0
DEFAULT_MAX_TETS = 24_000
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_MEM_CACHE: dict[str, dict[str, Any]] = {}
_STATS: dict[str, Any] = {}

_AXES = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}


# --- load-case DSL ---------------------------------------------------------------


def _direction(d: Any) -> tuple[float, float, float]:
    """Axis.Z, a Vector, a 3-tuple, or "X"/"-Z" → a unit vector."""
    if isinstance(d, str):
        s = d.strip().upper()
        sign = -1.0 if s.startswith("-") else 1.0
        v = _AXES.get(s.lstrip("+-"))
        if v is None:
            raise ValueError(f"direction must be X, Y, Z (optionally signed) or a vector, not {d!r}")
        return (sign * v[0], sign * v[1], sign * v[2])
    if hasattr(d, "direction"):  # build123d Axis
        d = d.direction
    if hasattr(d, "X"):  # build123d Vector
        x, y, z = float(d.X), float(d.Y), float(d.Z)
    else:
        x, y, z = (float(d[0]), float(d[1]), float(d[2]))
    n = math.sqrt(x * x + y * y + z * z)
    if n < 1e-12:
        raise ValueError("direction must not be zero")
    return (x / n, y / n, z / n)


def _faces(sel: Any) -> list[Any]:
    if sel is None:
        return []
    if hasattr(sel, "faces") and not hasattr(sel, "normal_at"):
        return list(sel.faces())  # a ShapeList of faces or a whole solid passed by mistake
    if hasattr(sel, "normal_at"):
        return [sel]
    out: list[Any] = []
    for s in sel:
        out.extend(_faces(s))
    return out


@dataclass
class Force:
    """A total force of ``newtons`` along ``direction`` spread over ``faces``.
    ``bearing=True`` models a pin or ring pulling in a hole: the force goes only
    onto the faces that look against the pull, weighted by how squarely they
    face it (cosine), always along ``direction``."""

    faces: Any
    newtons: float
    direction: Any = "Z"
    bearing: bool = False


@dataclass
class Displace:
    """Move ``faces`` by ``mm`` along ``direction``; ``reaction_force`` is the
    force it takes. By default it is force-controlled: a uniform force on the
    faces, sized so their mean displacement (or the displacement at ``at``, a
    point on the part, e.g. "push the lip until the hook rises 1.35 mm") is
    ``mm`` — a thumb or a catch, free to tilt. ``rigid=True`` clamps the faces
    to the move instead (an axis-aligned pusher, other components free)."""

    faces: Any
    mm: float
    direction: Any = "Z"
    at: Any = None
    rigid: bool = False


# --- result ----------------------------------------------------------------------


@dataclass
class SimResult:
    label: str
    ok: bool
    error: str | None = None
    reaction_force: float = math.nan  # N: the load's own reaction (Displace) or the fix reaction magnitude
    reaction: tuple[float, float, float] = (math.nan, math.nan, math.nan)  # N, at the fixed faces
    max_displacement: float = math.nan  # mm
    max_von_mises: float = math.nan  # MPa
    max_layer_stress: float = math.nan  # MPa, equivalent stress on the layer planes
    max_strain: float = math.nan  # max principal (tensile) strain
    max_strain_z: float = math.nan  # tensile strain across layers
    max_strain_derated: float = math.nan  # max(strain, layer stress / (E x layer_factor))
    safety_factor: float = math.nan  # min(sf_xy, sf_z)
    sf_xy: float = math.nan
    sf_z: float = math.nan
    governing: str = ""  # "XY" (in-layer) or "Z" (across layers)
    material: str = ""
    n_tets: int = 0
    n_dofs: int = 0
    elapsed_s: float = 0.0
    cached: bool = False
    mesh: dict[str, Any] = field(default_factory=dict, repr=False)

    def displacement_at(self, point: Any) -> tuple[float, float, float]:
        """Displacement (mm) of the surface node nearest ``point``."""
        verts = self.mesh.get("vertices") or []
        if not verts:
            return (math.nan, math.nan, math.nan)
        p = (
            (float(point[0]), float(point[1]), float(point[2]))
            if not hasattr(point, "X")
            else (point.X, point.Y, point.Z)
        )
        best = min(range(len(verts)), key=lambda i: sum((verts[i][k] - p[k]) ** 2 for k in range(3)))
        d = self.mesh["displacement"][best]
        return (float(d[0]), float(d[1]), float(d[2]))

    def summary(self) -> str:
        if not self.ok:
            return f"{self.label}: simulation failed: {self.error}"
        return (
            f"{self.label}: F={self.reaction_force:.2f} N, strain {self.max_strain_derated:.2%} "
            f"(derated), vM {self.max_von_mises:.1f} MPa, SF {self.safety_factor:.2f} ({self.governing}), "
            f"max disp {self.max_displacement:.3f} mm"
        )

    def record(self) -> dict[str, Any]:
        """JSON-safe record for the viewer (numbers + the surface field)."""

        def num(v: float) -> float | None:
            return None if (v is None or not math.isfinite(v)) else round(float(v), 6)

        return {
            "label": self.label,
            "ok": self.ok,
            "error": self.error,
            "reaction_force": num(self.reaction_force),
            "reaction": [num(v) for v in self.reaction],
            "max_displacement": num(self.max_displacement),
            "max_von_mises": num(self.max_von_mises),
            "max_layer_stress": num(self.max_layer_stress),
            "max_strain": num(self.max_strain),
            "max_strain_z": num(self.max_strain_z),
            "max_strain_derated": num(self.max_strain_derated),
            "safety_factor": num(self.safety_factor),
            "sf_xy": num(self.sf_xy),
            "sf_z": num(self.sf_z),
            "governing": self.governing,
            "material": self.material,
            "n_tets": self.n_tets,
            "n_dofs": self.n_dofs,
            "elapsed_s": round(self.elapsed_s, 3),
            "cached": self.cached,
            "mesh": self.mesh,
        }


# --- parent side: describe the case, hash, run the worker -------------------------


def _single_solid(part: Any) -> Any:
    solids = list(part.solids()) if hasattr(part, "solids") else []
    if not solids:
        raise ValueError("simulate needs a solid")
    if len(solids) == 1:
        return solids[0]
    fused = solids[0]
    for s in solids[1:]:
        fused = fused.fuse(s)
    out = list(fused.solids())
    if len(out) != 1:
        raise ValueError(f"simulate needs one connected solid, got {len(out)} disjoint solids")
    return out[0]


def _face_desc(f: Any) -> dict[str, Any]:
    from build123d import CenterOf

    c = f.center(CenterOf.MASS)
    return {"c": [round(c.X, 6), round(c.Y, 6), round(c.Z, 6)], "a": round(float(f.area), 6)}


def _material_dict(material: Any) -> dict[str, Any]:
    from lib.design import MATERIALS, PLA, Material

    m = material
    if isinstance(m, str):
        m = MATERIALS.get(m.upper())
        if m is None:
            raise ValueError(f"unknown material {material!r}")
    if m is None:
        m = PLA
    if not isinstance(m, Material):
        raise ValueError("material must be a lib.design Material (PLA, PETG, ...) or its name")
    return {
        "name": m.name,
        "E": m.youngs_modulus,
        "nu": m.poisson,
        "yield": m.yield_strength,
        "yield_strain": m.yield_strain,
        "layer_factor": m.layer_factor,
    }


def _surface_samples(solid: Any) -> tuple[list[list[float]], list[list[int]]]:
    verts, tris = solid.tessellate(0.05, 0.3)
    return [[v.X, v.Y, v.Z] for v in verts], [list(t) for t in tris]


_FLOAT = re.compile(rb"-?\d+(?:\.\d*)?[eE][-+]?\d+|-?\d+\.\d*")


def _round_float(m: re.Match) -> bytes:
    v = float(m.group(0))
    return b"0" if abs(v) < 1e-9 else b"%.7g" % v


def _canonical(brep: bytes) -> bytes:
    """BREP text with every float cut to 7 significant digits: OCC writes the
    same solid with last-digit noise from run to run (parallel booleans,
    fillets), which would otherwise defeat the cache."""
    return _FLOAT.sub(_round_float, brep)


def _cache_dir() -> Path:
    base = os.environ.get("CAD_FEA_CACHE")
    if base:
        return Path(base)
    ws = os.environ.get("CAD_WORKSPACE")
    if ws:
        return Path(ws) / ".fea_cache"
    return Path.home() / ".cache" / "cadcode" / "fea"


def simulate(
    part: Any,
    fix: Any,
    load: Any,
    material: Any = None,
    *,
    print_up: Any = (0.0, 0.0, 1.0),
    label: str = "",
    max_tets: int = DEFAULT_MAX_TETS,
    min_size: float = 0.25,
    max_size: float | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> SimResult:
    """Run one static load case on ``part``. ``fix`` and each load's faces are
    face selections on ``part`` (a Face, a ShapeList, or a list of them). ``load``
    is a ``Force``/``Displace`` or a list of them. Never raises: a failed run
    comes back with ``ok=False`` and NaN numbers, so specs on it fail."""
    t0 = time.monotonic()
    label = label or "simulation"
    try:
        case, brep = _build_case(part, fix, load, material, print_up, max_tets, min_size, max_size)
    except Exception as exc:  # noqa: BLE001 — a bad load case is a failed sim, not a crashed render
        return SimResult(label=label, ok=False, error=f"{type(exc).__name__}: {exc}")

    h = hashlib.sha256()
    h.update(FEA_VERSION.encode())
    h.update(Path(__file__).read_bytes())  # solver changes invalidate old results
    h.update(_canonical(brep))
    h.update(json.dumps({k: v for k, v in case.items() if k != "samples"}, sort_keys=True).encode())
    key = h.hexdigest()

    out = _MEM_CACHE.get(key)
    cached = out is not None
    cache_file = _cache_dir() / f"{key}.json"
    if out is None and cache_file.is_file():
        try:
            out = json.loads(cache_file.read_text())
            cached = True
        except (OSError, ValueError):
            out = None
    if out is None:
        out = _run_worker(case, brep, timeout)
        if out.get("ok"):
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(out))
                tmp.replace(cache_file)
            except OSError:
                pass
    if out.get("ok"):
        _MEM_CACHE[key] = out
        if len(_MEM_CACHE) > 64:
            _MEM_CACHE.pop(next(iter(_MEM_CACHE)))
    return _to_result(label, out, case["material"]["name"], cached, time.monotonic() - t0)


def _build_case(part, fix, load, material, print_up, max_tets, min_size, max_size) -> tuple[dict[str, Any], bytes]:
    from build123d import export_brep

    solid = _single_solid(part)
    fixed = _faces(fix)
    if not fixed:
        raise ValueError("fix= selects no faces (a free body has no static solution)")
    loads = load if isinstance(load, (list, tuple)) else [load]
    if not loads:
        raise ValueError("load= is empty")
    load_recs: list[dict[str, Any]] = []
    for ld in loads:
        faces = _faces(ld.faces)
        if not faces:
            raise ValueError(f"{type(ld).__name__} selects no faces")
        d = _direction(ld.direction)
        if isinstance(ld, Force):
            load_recs.append(
                {"kind": "force", "faces": [_face_desc(f) for f in faces], "value": float(ld.newtons), "dir": d}
                | {"bearing": bool(ld.bearing)}
            )
        elif isinstance(ld, Displace):
            axis = max(range(3), key=lambda i: abs(d[i]))
            if ld.rigid and abs(abs(d[axis]) - 1.0) > 1e-6:
                raise ValueError("a rigid Displace must be axis-aligned (X, Y or Z, optionally negative)")
            at = None
            if ld.at is not None:
                at = [ld.at.X, ld.at.Y, ld.at.Z] if hasattr(ld.at, "X") else [float(v) for v in ld.at]
            load_recs.append(
                {"kind": "displace", "faces": [_face_desc(f) for f in faces], "value": float(ld.mm), "dir": d}
                | {"rigid": bool(ld.rigid), "at": at}
            )
        else:
            raise ValueError(f"load must be Force or Displace, not {type(ld).__name__}")

    with tempfile.TemporaryDirectory(prefix="fea_brep_") as td:
        p = Path(td) / "part.brep"
        export_brep(solid, str(p))
        brep = p.read_bytes()

    bb = solid.bounding_box()
    verts, tris = _surface_samples(solid)
    case = {
        "fix": [_face_desc(f) for f in fixed],
        "loads": load_recs,
        "material": _material_dict(material),
        "print_up": list(_direction(print_up)),
        "max_tets": int(max_tets),
        "min_size": float(min_size),
        "max_size": float(max_size) if max_size else None,
        "diag": round(float(bb.diagonal), 6),
        "volume": round(float(solid.volume), 4),
        "samples": {"verts": verts, "tris": tris},
    }
    return case, brep


def _run_worker(case: dict[str, Any], brep: bytes, timeout: float) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fea_") as td:
        d = Path(td)
        (d / "part.brep").write_bytes(brep)
        (d / "case.json").write_text(json.dumps(case))
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_BACKEND_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        env.setdefault("OMP_NUM_THREADS", "2")
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "app.kernel.fea", str(d)],
                cwd=str(_BACKEND_DIR),
                env=env,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"timed out after {timeout:.0f} s (lower max_tets or simplify the part)"}
        res = d / "result.json"
        if res.is_file():
            return json.loads(res.read_text())
        tail = (proc.stderr or b"").decode(errors="replace").strip().splitlines()[-3:]
        return {"ok": False, "error": f"worker exited {proc.returncode}: {' | '.join(tail)}"}


def _to_result(label: str, out: dict[str, Any], material: str, cached: bool, elapsed: float) -> SimResult:
    if not out.get("ok"):
        return SimResult(label=label, ok=False, error=str(out.get("error")), material=material, elapsed_s=elapsed)
    r = out["results"]
    return SimResult(
        label=label,
        ok=True,
        reaction_force=r["reaction_force"],
        reaction=tuple(r["reaction"]),
        max_displacement=r["max_displacement"],
        max_von_mises=r["max_von_mises"],
        max_layer_stress=r["max_layer_stress"],
        max_strain=r["max_strain"],
        max_strain_z=r["max_strain_z"],
        max_strain_derated=r["max_strain_derated"],
        safety_factor=r["safety_factor"],
        sf_xy=r["sf_xy"],
        sf_z=r["sf_z"],
        governing=r["governing"],
        material=material,
        n_tets=out["n_tets"],
        n_dofs=out["n_dofs"],
        elapsed_s=elapsed if cached else out.get("elapsed_s", elapsed),
        cached=cached,
        mesh=out.get("mesh", {}),
    )


# --- worker side: mesh + solve (runs as `python -m app.kernel.fea <dir>`) --------


def _thickness_field(verts, tris, n_rays: int = 3000, seed: int = 7):
    """Local wall thickness at sample points on the surface: a ray from each
    point along the inward normal to the first surface hit (Moller-Trumbore)."""
    import numpy as np

    v = np.asarray(verts, float)
    t = np.asarray(tris, int)
    a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
    n = np.cross(b - a, c - a)
    area2 = np.linalg.norm(n, axis=1)
    keep = area2 > 1e-12
    a, b, c, n, area2 = a[keep], b[keep], c[keep], n[keep], area2[keep]
    nrm = n / area2[:, None]
    rng = np.random.default_rng(seed)
    idx = rng.choice(len(a), size=min(n_rays, max(len(a) * 4, 1)), p=area2 / area2.sum())
    r1 = np.sqrt(rng.random(len(idx)))
    r2 = rng.random(len(idx))
    pts = (1 - r1)[:, None] * a[idx] + (r1 * (1 - r2))[:, None] * b[idx] + (r1 * r2)[:, None] * c[idx]
    dirs = -nrm[idx]
    orig = pts + dirs * 1e-4
    e1, e2 = b - a, c - a
    thick = np.full(len(idx), np.inf)
    for s in range(0, len(idx), 256):
        o = orig[s : s + 256, None, :]
        dvec = dirs[s : s + 256, None, :]
        p = np.cross(dvec, e2[None])
        det = np.einsum("ijk,jk->ij", p, e1)
        ok = np.abs(det) > 1e-12
        inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
        tv = o - a[None]
        u = np.einsum("ijk,ijk->ij", tv, p) * inv
        q = np.cross(tv, e1[None])
        w = np.einsum("ijk,ijk->ij", dvec, q) * inv
        tt = np.einsum("ijk,jk->ij", q, e2) * inv
        hit = ok & (u >= 0) & (w >= 0) & (u + w <= 1) & (tt > 1e-5)
        tt = np.where(hit, tt, np.inf)
        thick[s : s + 256] = tt.min(axis=1)
    return pts, thick


def _inside_fraction_sizes(verts, tris, h_of, n: int = 3000, seed: int = 11):
    """Monte Carlo over the bounding box: the points inside the solid (ray
    parity) and the mesh size there, to predict the tet count before meshing."""
    import numpy as np

    v = np.asarray(verts, float)
    t = np.asarray(tris, int)
    a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
    lo, hi = v.min(axis=0), v.max(axis=0)
    rng = np.random.default_rng(seed)
    pts = lo + rng.random((n, 3)) * (hi - lo)
    d = np.array([0.5773, 0.5779, 0.5768])
    d /= np.linalg.norm(d)
    e1, e2 = b - a, c - a
    p = np.cross(d, e2)
    det = np.einsum("jk,jk->j", p, e1)
    ok = np.abs(det) > 1e-12
    inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
    hits = np.zeros(n, dtype=int)
    for s0 in range(0, n, 256):
        tv = pts[s0 : s0 + 256, None, :] - a[None]
        u = np.einsum("ijk,jk->ij", tv, p) * inv
        q = np.cross(tv, e1[None])
        w = np.einsum("k,ijk->ij", d, q) * inv
        tt = np.einsum("ijk,jk->ij", q, e2) * inv
        hits[s0 : s0 + 256] = (ok & (u >= 0) & (w >= 0) & (u + w <= 1) & (tt > 0)).sum(axis=1)
    inside = pts[hits % 2 == 1]
    box = float(np.prod(hi - lo))
    return box * len(inside) / n, np.array([h_of(x) for x in inside]) if len(inside) else np.zeros(0)


def _match_surfaces(gmsh, descs, diag):
    """Map face descriptors (centroid + area) to gmsh surface tags."""
    import numpy as np

    surfs = [t for _d, t in gmsh.model.getEntities(2)]
    info = []
    for s in surfs:
        c = gmsh.model.occ.getCenterOfMass(2, s)
        a = gmsh.model.occ.getMass(2, s)
        info.append((s, np.array(c), a))
    tags = []
    tol = 1e-3 * diag + 1e-3
    for dsc in descs:
        c = np.array(dsc["c"])
        best, berr = None, math.inf
        for s, sc, sa in info:
            err = np.linalg.norm(sc - c)
            if err < tol and abs(sa - dsc["a"]) <= 0.02 * max(dsc["a"], 1e-9) and err < berr:
                best, berr = s, err
        if best is None:
            raise ValueError(f"no face of the part at {np.round(c, 3).tolist()} (area {dsc['a']:.3f})")
        tags.append(best)
    return tags


def _mesh(case: dict[str, Any], brep_path: str):
    import gmsh
    import numpy as np
    from scipy.spatial import KDTree

    pts, thick = _thickness_field(case["samples"]["verts"], case["samples"]["tris"])
    finite = np.isfinite(thick)
    diag = case["diag"]
    hmax = case["max_size"] or max(diag / 12.0, 1.0)
    hmin = case["min_size"]
    thick = np.where(finite, thick, hmax * 2)
    tree = KDTree(pts)

    gmsh.initialize(["-noenv"], readConfigFiles=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.option.setNumber("General.NumThreads", 2)
        gmsh.model.occ.importShapes(brep_path)
        gmsh.model.occ.synchronize()
        gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 16)
        gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 1)
        gmsh.option.setNumber("Mesh.MeshSizeMin", hmin)
        gmsh.option.setNumber("Mesh.Algorithm3D", 10)  # HXT: fast, parallel
        gmsh.option.setNumber("Mesh.Optimize", 1)

        fix_tags = _match_surfaces(gmsh, case["fix"], diag)
        load_tags = [_match_surfaces(gmsh, ld["faces"], diag) for ld in case["loads"]]

        # Two quadratic elements through each wall; the factor grows if the
        # tet budget is blown.
        scale = [1.0]

        def size_cb(_dim, _tag, x, y, z, _lc):
            d, i = tree.query((x, y, z), k=6)
            local = float(np.min(thick[i]))
            return float(min(hmax, max(hmin, scale[0] * local / 2.0)))

        # Predict the tet count (~0.06 h^3 per tet: gmsh grades and refines curved
        # faces below the requested size on thin parts) and pre-scale
        # so one meshing pass usually lands inside the budget.
        def local_h(x):
            _d, i = tree.query(x, k=6)
            return float(np.min(thick[i])) / 2.0

        vol, h_in = _inside_fraction_sizes(case["samples"]["verts"], case["samples"]["tris"], local_h)
        h_in = np.clip(h_in, hmin, hmax)

        def predicted(sc):
            if not len(h_in):
                return 0.0
            h = np.clip(sc * h_in, hmin, hmax * sc)
            return vol * float(np.mean(1.0 / (0.06 * h**3))) * fudge[0]

        fudge = [1.0]

        def fit_scale():
            lo_s, hi_s = 1.0, 1.0
            while predicted(hi_s) > case["max_tets"] * 0.9 and hi_s < 64:
                hi_s *= 1.5
            for _ in range(12):
                if hi_s - lo_s < 0.01:
                    break
                mid = (lo_s + hi_s) / 2
                lo_s, hi_s = (mid, hi_s) if predicted(mid) > case["max_tets"] * 0.9 else (lo_s, mid)
            return hi_s

        scale[0] = fit_scale()

        gmsh.model.mesh.setSizeCallback(size_cb)
        n_tets = 0
        attempts = 0
        for _attempt in range(4):
            attempts += 1
            gmsh.model.mesh.clear()
            gmsh.option.setNumber("Mesh.MeshSizeMax", hmax * scale[0])
            gmsh.model.mesh.generate(3)
            types, _tags, _nodes = gmsh.model.mesh.getElements(3)
            n_tets = sum(len(tg) for ty, tg in zip(types, _tags, strict=True) if ty == 4)
            pred = predicted(scale[0])
            if n_tets <= case["max_tets"]:
                # Far under budget on a pre-scaled mesh: refine once with the
                # learned ratio (resolution is what the budget is for).
                if attempts > 1 or scale[0] <= 1.0 or n_tets >= 0.5 * case["max_tets"] or pred <= 0:
                    break
                fudge[0] *= n_tets / pred
                finer = fit_scale()
                if finer >= scale[0] * 0.95:
                    break
                scale[0] = finer
                continue
            # Learn this part's actual/predicted ratio and refit the scale.
            fudge[0] *= n_tets / pred if pred > 0 else 2.0
            scale[0] = max(fit_scale(), scale[0] * 1.05)
        _STATS["mesh_attempts"] = attempts
        _STATS["predicted_tets"] = round(predicted(scale[0]))
        node_tags, coords, _ = gmsh.model.mesh.getNodes()
        coords = coords.reshape(-1, 3)
        order = np.argsort(node_tags)
        lookup = np.zeros(int(node_tags.max()) + 1, dtype=np.int64)
        lookup[node_tags[order]] = np.arange(len(order))
        p = coords[order]
        tets = None
        for ty, _tg, nd in zip(*gmsh.model.mesh.getElements(3), strict=True):
            if ty == 4:
                tets = lookup[nd.reshape(-1, 4)]
        if tets is None:
            raise RuntimeError("gmsh produced no tetrahedra")

        def tris_of(tags):
            out = []
            for s in tags:
                for ty, _tg, nd in zip(*gmsh.model.mesh.getElements(2, s), strict=True):
                    if ty == 2:
                        out.append(lookup[nd.reshape(-1, 3)])
            return np.vstack(out) if out else np.zeros((0, 3), dtype=np.int64)

        fix_tris = tris_of(fix_tags)
        load_tris = [tris_of(t) for t in load_tags]
        return p, tets, fix_tris, load_tris, scale[0], (pts, thick)
    finally:
        gmsh.finalize()


def _facet_ids(mesh, tris):
    """Indices into ``mesh.facets`` for these node triples."""
    import numpy as np

    n = mesh.p.shape[1]
    f = np.sort(mesh.facets, axis=0).astype(np.int64)
    keys = (f[0] * n + f[1]) * n + f[2]
    order = np.argsort(keys)
    t = np.sort(tris, axis=1).astype(np.int64)
    q = (t[:, 0] * n + t[:, 1]) * n + t[:, 2]
    pos = np.searchsorted(keys[order], q)
    pos = np.clip(pos, 0, len(order) - 1)
    hit = keys[order][pos] == q
    if not hit.all():
        raise RuntimeError(f"{int((~hit).sum())} boundary triangles not found among mesh facets")
    return np.unique(order[pos])


def _solver(K, D, basis):
    """Condensed solver for a fixed constraint set: smoothed-aggregation AMG
    (rigid-body near-nullspace) preconditioned CG, falling back to a direct
    solve if it stalls. Returns ``solve(f, x) -> u`` (x = prescribed values)."""
    import numpy as np
    import pyamg
    from scipy.sparse.linalg import cg, spsolve

    free = np.setdiff1d(np.arange(K.shape[0]), D)
    Kff = K[free][:, free].tocsr()
    Kff.sort_indices()
    Kfd = K[free][:, D]
    xy = basis.doflocs[:, free]
    comp = np.zeros(K.shape[0], dtype=int)
    for k in range(3):
        comp[basis.nodal_dofs[k]] = k
        if basis.edge_dofs.size:
            comp[basis.edge_dofs[k]] = k
    c = comp[free]
    B = np.zeros((len(free), 6))
    for k in range(3):
        B[c == k, k] = 1.0
    X, Y, Z = xy - xy.mean(axis=1, keepdims=True)
    # rotations: about z (-y, x, 0), about x (0, -z, y), about y (z, 0, -x)
    B[c == 0, 3], B[c == 1, 3] = -Y[c == 0], X[c == 1]
    B[c == 1, 4], B[c == 2, 4] = -Z[c == 1], Y[c == 2]
    B[c == 2, 5], B[c == 0, 5] = -X[c == 2], Z[c == 0]
    t = time.monotonic()
    try:
        prec = pyamg.smoothed_aggregation_solver(Kff, B=B, max_coarse=2000, coarse_solver="splu").aspreconditioner()
    except Exception:  # noqa: BLE001
        prec = None
    _STATS["t_setup"] = time.monotonic() - t

    def solve(f, x):
        rhs = f[free] - Kfd @ x[D]
        sol, info = None, 1
        t1 = time.monotonic()
        its = [0]

        def count(_xk):
            its[0] += 1

        if prec is not None:
            sol, info = cg(Kff, rhs, rtol=1e-7, maxiter=800, M=prec, callback=count)
        if info != 0 or sol is None:
            _STATS["direct_fallbacks"] = _STATS.get("direct_fallbacks", 0) + 1
            sol = spsolve(Kff.tocsc(), rhs)
        _STATS.setdefault("cg", []).append([its[0], round(time.monotonic() - t1, 2)])
        u = x.copy()
        u[free] = sol
        return u

    return solve


def solve_case(case: dict[str, Any], brep_path: str) -> dict[str, Any]:
    import numpy as np
    from scipy.sparse.linalg import splu
    from skfem import (
        Basis,
        ElementTetP1,
        ElementTetP2,
        ElementVector,
        FacetBasis,
        Functional,
        LinearForm,
        MeshTet,
        asm,
    )
    from skfem.element import DiscreteField
    from skfem.models.elasticity import lame_parameters, linear_elasticity

    t0 = time.monotonic()
    p, tets, fix_tris, load_tris, scale, (th_pts, th_val) = _mesh(case, brep_path)
    t_mesh = time.monotonic() - t0

    # Positive orientation for every tet.
    a, b, c, d = (p[tets[:, i]] for i in range(4))
    neg = np.einsum("ij,ij->i", np.cross(b - a, c - a), d - a) < 0
    tets[neg, 0], tets[neg, 1] = tets[neg, 1].copy(), tets[neg, 0].copy()
    used = np.unique(tets)
    remap = -np.ones(len(p), dtype=np.int64)
    remap[used] = np.arange(len(used))
    p = p[used]
    tets = remap[tets]
    fix_tris = remap[fix_tris]
    load_tris = [remap[t] for t in load_tris]

    mat = case["material"]
    lam, mu = lame_parameters(mat["E"], mat["nu"])
    mesh = MeshTet(p.T.copy(), tets.T.copy())
    elem = ElementVector(ElementTetP2())
    basis = Basis(mesh, elem, intorder=2)
    K = asm(linear_elasticity(lam, mu), basis)
    t_asm = time.monotonic() - t0 - t_mesh
    f = np.zeros(basis.N)
    x = np.zeros(basis.N)

    fix_facets = _facet_ids(mesh, fix_tris)
    D = [basis.get_dofs(facets=fix_facets).all()]
    rigid_dofs: list[np.ndarray] = []
    soft: list[dict[str, Any]] = []  # force-controlled displacements, solved by superposition

    def traction(facets, dvec, value, bearing):
        fb = FacetBasis(mesh, elem, facets=facets, intorder=3)
        if bearing:

            @Functional
            def wsum(w):
                s = -(w.n[0] * dvec[0] + w.n[1] * dvec[1] + w.n[2] * dvec[2])
                return np.maximum(s, 0.0)

            denom = wsum.assemble(fb)
            if denom <= 1e-12:
                raise ValueError("bearing load: no face looks against the pull direction")
            cpress = value / denom

            @LinearForm
            def trac(v, w):
                s = -(w.n[0] * dvec[0] + w.n[1] * dvec[1] + w.n[2] * dvec[2])
                k = cpress * np.maximum(s, 0.0)
                return k * (dvec[0] * v[0] + dvec[1] * v[1] + dvec[2] * v[2])

            return asm(trac, fb)

        @Functional
        def area(w):
            return 1.0 + 0.0 * w.x[0]

        tvec = dvec * value / area.assemble(fb)

        @LinearForm
        def trac_u(v, w):
            return tvec[0] * v[0] + tvec[1] * v[1] + tvec[2] * v[2]

        return asm(trac_u, fb)

    for ld, tris in zip(case["loads"], load_tris, strict=True):
        facets = _facet_ids(mesh, tris)
        dvec = np.asarray(ld["dir"], float)
        if ld["kind"] == "displace" and ld.get("rigid"):
            axis = int(np.argmax(np.abs(dvec)))
            dofs = basis.get_dofs(facets=facets).all(f"u^{axis + 1}")
            x[dofs] = ld["value"] * np.sign(dvec[axis])
            D.append(dofs)
            rigid_dofs.append(dofs)
        elif ld["kind"] == "displace":
            if ld.get("at") is not None:
                at = np.asarray(ld["at"], float)
                nodes = np.array([int(np.argmin(np.linalg.norm(mesh.p.T - at, axis=1)))])
            else:
                nodes = np.unique(mesh.facets[:, facets].ravel())
            soft.append({"f": traction(facets, dvec, 1.0, False), "nodes": nodes, "dir": dvec, "mm": ld["value"]})
        else:
            f += traction(facets, dvec, ld["value"], ld["bearing"])

    D_all = np.unique(np.concatenate(D))
    run = _solver(K, D_all, basis)
    u = run(f, x)
    if soft:

        def meas(uu, sd):
            comp = np.stack([uu[basis.nodal_dofs[k][sd["nodes"]]] for k in range(3)], axis=1)
            return float(np.mean(comp @ sd["dir"]))

        units = [run(sd["f"], np.zeros_like(x)) for sd in soft]
        M = np.array([[meas(uj, si) for uj in units] for si in soft])
        rhs_m = np.array([si["mm"] - meas(u, si) for si in soft])
        alpha = np.linalg.solve(M, rhs_m)
        for aj, uj, sj in zip(alpha, units, soft, strict=True):
            u = u + aj * uj
            f = f + aj * sj["f"]
    t_solve = time.monotonic() - t0 - t_mesh

    # Reactions: internal force minus applied at the constrained dofs.
    r = K @ u - f
    fix_d = D[0]
    reaction = np.zeros(3)
    for k in range(3):
        comp = basis.get_dofs(facets=fix_facets).all(f"u^{k + 1}")
        reaction[k] = r[comp].sum()
    if soft:
        reaction_force = float(abs(alpha[0]))
    elif rigid_dofs:
        reaction_force = float(abs(sum(r[dd].sum() for dd in rigid_dofs)))
    else:
        reaction_force = float(np.linalg.norm(reaction))

    # Stress/strain at quadrature points, L2-projected onto vertex values.
    ui = basis.interpolate(u)
    assert isinstance(ui, DiscreteField)
    g = np.asarray(ui.grad)  # (3, 3, nel, nqp)
    eps = 0.5 * (g + np.transpose(g, (1, 0, 2, 3)))
    tr = eps[0, 0] + eps[1, 1] + eps[2, 2]
    sig = 2 * mu * eps
    for i in range(3):
        sig[i, i] = sig[i, i] + lam * tr
    b1 = basis.with_element(ElementTetP1())
    from skfem import BilinearForm

    @BilinearForm
    def mass(uu, vv, _w):
        return uu * vv

    M = splu(asm(mass, b1).tocsc())

    def project(qvals):
        @LinearForm
        def rhs(vv, w):
            return w.q * vv

        return M.solve(asm(rhs, b1, q=qvals))

    comps = [(0, 0), (1, 1), (2, 2), (0, 1), (0, 2), (1, 2)]
    nv = mesh.p.shape[1]
    S = np.zeros((nv, 3, 3))
    E = np.zeros((nv, 3, 3))
    for i, j in comps:
        S[:, i, j] = S[:, j, i] = project(sig[i, j])
        E[:, i, j] = E[:, j, i] = project(eps[i, j])

    vm = np.sqrt(
        0.5 * ((S[:, 0, 0] - S[:, 1, 1]) ** 2 + (S[:, 1, 1] - S[:, 2, 2]) ** 2 + (S[:, 2, 2] - S[:, 0, 0]) ** 2)
        + 3 * (S[:, 0, 1] ** 2 + S[:, 0, 2] ** 2 + S[:, 1, 2] ** 2)
    )
    up = np.asarray(case["print_up"], float)
    traction = S @ up
    sn = traction @ up
    tau = np.linalg.norm(traction - sn[:, None] * up[None, :], axis=1)
    layer = np.sqrt(np.maximum(sn, 0.0) ** 2 + 3 * tau**2)
    e1 = np.linalg.eigvalsh(E)[:, -1]
    ez = np.einsum("i,nij,j->n", up, E, up)
    lf = mat["layer_factor"]
    # Across layers the bond fails on stress, not on Poisson strain: express the
    # layer-plane stress as the in-layer strain it is worth, derated.
    eff = np.maximum(np.maximum(e1, 0.0), layer / (mat["E"] * lf))

    # Peaks skip prescribed-displacement artifacts (St-Venant): the nodes on
    # fixed faces, and everything within one local wall thickness of a pushed
    # face (a rigid pusher on a face is not how a thumb or a catch loads it).
    from scipy.spatial import KDTree

    mask = np.ones(nv, dtype=bool)
    mask[np.unique(mesh.facets[:, _facet_ids(mesh, fix_tris)].ravel())] = False
    vtree = KDTree(mesh.p.T)
    ttree = KDTree(th_pts)
    exclude_r = 0.0
    for ld, t in zip(case["loads"], load_tris, strict=True):
        if ld["kind"] != "displace" or not ld.get("rigid"):
            continue
        nodes = np.unique(mesh.facets[:, _facet_ids(mesh, t)].ravel())
        _d, near = ttree.query(mesh.p[:, nodes].T, k=4)
        r = float(np.median(np.min(th_val[near], axis=1)))
        r = min(r, 0.25 * case["diag"])
        exclude_r = max(exclude_r, r)
        for hit in vtree.query_ball_point(mesh.p[:, nodes].T, r):
            mask[hit] = False
    if not mask.any():
        mask[:] = True

    disp = np.stack([u[basis.nodal_dofs[k]] for k in range(3)], axis=1)
    dmag = np.linalg.norm(disp, axis=1)
    vm_max = float(vm[mask].max())
    layer_max = float(layer[mask].max())
    sf_xy = mat["yield"] / vm_max if vm_max > 0 else math.inf
    sf_z = mat["yield"] * lf / layer_max if layer_max > 0 else math.inf

    # Boundary surface for display, outward-oriented.
    bf = mesh.boundary_facets()
    tri = mesh.facets[:, bf].T.copy()
    el = mesh.f2t[0, bf]
    opp = mesh.t[:, el].T
    other = np.array([[k for k in row_t if k not in row_f][0] for row_t, row_f in zip(opp, tri, strict=True)])
    pa, pb, pc = (mesh.p[:, tri[:, i]].T for i in range(3))
    nrm = np.cross(pb - pa, pc - pa)
    flip = np.einsum("ij,ij->i", nrm, mesh.p[:, other].T - pa) > 0
    tri[flip, 1], tri[flip, 2] = tri[flip, 2].copy(), tri[flip, 1].copy()
    sv = np.unique(tri)
    sm = -np.ones(nv, dtype=np.int64)
    sm[sv] = np.arange(len(sv))

    def rnd(arr, k=4):
        return np.round(arr, k).tolist()

    return {
        "ok": True,
        "n_tets": int(mesh.t.shape[1]),
        "n_dofs": int(basis.N),
        "size_scale": scale,
        "elapsed_s": time.monotonic() - t0,
        "t_mesh": t_mesh,
        "t_solve": t_solve,
        "t_asm": t_asm,
        "solver": dict(_STATS),
        "t_post": time.monotonic() - t0 - t_mesh - t_solve,
        "results": {
            "reaction_force": reaction_force,
            "reaction": reaction.tolist(),
            "max_displacement": float(dmag.max()),
            "max_von_mises": vm_max,
            "max_layer_stress": layer_max,
            "max_strain": float(np.maximum(e1, 0)[mask].max()),
            "max_strain_z": float(np.maximum(ez, 0)[mask].max()),
            "max_strain_derated": float(eff[mask].max()),
            "safety_factor": float(min(sf_xy, sf_z)),
            "sf_xy": float(sf_xy),
            "sf_z": float(sf_z),
            "governing": "XY" if sf_xy <= sf_z else "Z",
            "fix_dofs": int(len(fix_d)),
            "peak_exclusion_mm": exclude_r,
        },
        "mesh": {
            "vertices": rnd(mesh.p[:, sv].T, 4),
            "triangles": sm[tri].tolist(),
            "displacement": rnd(disp[sv], 5),
            "von_mises": rnd(vm[sv], 3),
            "strain": rnd(eff[sv], 6),
            "excluded": np.nonzero(~mask[sv])[0].tolist(),  # surface vertices left out of the peaks
        },
    }


def _main(workdir: str) -> None:
    d = Path(workdir)
    case = json.loads((d / "case.json").read_text())
    try:
        out = solve_case(case, str(d / "part.brep"))
    except Exception as exc:  # noqa: BLE001 — report every failure to the parent
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    (d / "result.json").write_text(json.dumps(out))


if __name__ == "__main__":
    _main(sys.argv[1])
