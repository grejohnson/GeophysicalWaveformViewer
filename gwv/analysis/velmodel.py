# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/velmodel.py — local 1-D velocity models for takeoff angles (Qt-free).

Every input format is converted to ONE internal form — a layer list of
(top_km, vp, vs_or_None) — then written as a TauP .tvel with the iasp91
mantle and core spliced underneath (local crustal models stop at ~40 km;
TauP needs a whole Earth) and built to .npz in MODEL_DIR.

Readers (auto-detected from the file contents):
  tvel / nd     TauP                        depth vp vs [rho]
  model96       Herrmann CPS                thickness vp vs …
  nlloc         NonLinLoc LAYER lines       top vp vpgrad vs vsgrad …
  velest        VELEST .mod                 P block then S block (vp top)
  vel_top       HYPOINVERSE .crh, HYPO71, SEISAN STATION0.HYP model block
                — any block of "velocity  depth-to-top" lines
Anything else: read_numeric_table() + layers_from_table() with the column
meaning chosen by the analyst (depth to top / depth to base / thickness).
"""

import json
import os
import re

import numpy as np

MODEL_DIR = os.path.expanduser("~/.config/gwv/velmodels")
BUILTIN   = ("iasp91", "ak135", "prem")
DEFAULT_VPVS = 1.73

_NUM = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'


def _floats(line):
    return [float(x) for x in re.findall(_NUM, line)]


def _is_numeric_line(line):
    t = line.strip()
    if not t:
        return False
    toks = t.replace(',', ' ').split()
    try:
        [float(x) for x in toks]
        return True
    except ValueError:
        return False


# ── Readers — each returns (layers, bottom_km or None) or None ───────────────

def _read_model96(text):
    if 'H(KM)' not in text.upper() and 'MODEL.' not in text.upper():
        return None
    layers, top = [], 0.0
    started = False
    for ln in text.splitlines():
        if 'H(KM)' in ln.upper():
            started = True
            continue
        if not started or not _is_numeric_line(ln):
            continue
        v = _floats(ln)
        if len(v) < 3:
            continue
        h, vp, vs = v[0], v[1], v[2]
        layers.append((top, vp, vs if vs > 0 else None))
        if h <= 0:            # model96 half-space has H = 0
            return layers, None
        top += h
    return (layers, top) if layers else None


def _read_nlloc(text):
    rows = []
    for ln in text.splitlines():
        if ln.strip().upper().startswith('LAYER'):
            v = _floats(ln)
            if len(v) >= 4:
                rows.append((v[0], v[1], v[3] if v[3] > 0 else None))
    return (sorted(rows), None) if rows else None


def _read_tvel(text):
    """TauP .tvel (2 header lines) or .nd (named discontinuities)."""
    lines = text.splitlines()
    is_nd = any(ln.strip().lower() in ('mantle', 'outer-core', 'inner-core', 'moho', 'cmb', 'icocb')
                for ln in lines)
    body = lines if is_nd else lines[2:]
    pts = [_floats(ln) for ln in body if _is_numeric_line(ln)]
    pts = [p for p in pts if len(p) >= 3]
    if len(pts) < 2 or not is_nd and lines and _is_numeric_line(lines[0]):
        return None
    depths = [p[0] for p in pts]
    if any(b < a for a, b in zip(depths, depths[1:])):
        return None
    if depths[-1] < 1000 and not is_nd:
        return None           # short numeric tables go to the vel_top / table readers
    return {'points': [(p[0], p[1], p[2]) for p in pts]}


def _read_velest(text):
    lines = text.splitlines()
    if len(lines) < 4:
        return None
    m = re.match(r'\s*(\d+)\s+\D', lines[1])
    if not m:
        return None
    n = int(m.group(1))
    p = [_floats(ln) for ln in lines[2:2 + n]]
    if len(p) != n or any(len(x) < 2 for x in p):
        return None
    vs = {}
    if len(lines) > 2 + n:
        m2 = re.match(r'\s*(\d+)', lines[2 + n])
        if m2:
            ns = int(m2.group(1))
            for x in (_floats(ln) for ln in lines[3 + n:3 + n + ns]):
                if len(x) >= 2:
                    vs[round(x[1], 3)] = x[0]
    return [(x[1], x[0], vs.get(round(x[1], 3))) for x in p], None


def _read_vel_top(text):
    """First contiguous block of 'velocity depth-to-top [vs]' lines with
    plausible crustal velocities and non-decreasing depths (HYPOINVERSE
    .crh, HYPO71, SEISAN STATION0.HYP)."""
    block, best = [], []
    for ln in text.splitlines() + ['']:
        s = ln.strip().rstrip('Nn').strip()
        v = _floats(s) if s and _is_numeric_line(s) else []
        ok = 2 <= len(v) <= 3 and 0.1 < v[0] < 12.0 and v[1] >= 0
        if ok and block and v[1] < block[-1][1]:
            ok = False
        if ok:
            block.append(v)
            continue
        if len(block) >= 2 and not best:
            best = block
        block = []
    if not best:
        return None
    return [(v[1], v[0], v[2] if len(v) == 3 and 0.1 < v[2] < v[0] else None)
            for v in best], None


_READERS = (("model96", _read_model96), ("nlloc", _read_nlloc),
            ("tvel/nd", _read_tvel), ("velest", _read_velest),
            ("velocity / depth-to-top", _read_vel_top))


def read_model_file(path):
    """Auto-detect and read *path*.  Returns dict(format, layers, bottom)
    or dict(format, points) for whole-Earth TauP files; None if no reader
    recognizes it (use read_numeric_table + layers_from_table)."""
    with open(path, errors='replace') as f:
        text = f.read()
    for name, fn in _READERS:
        try:
            out = fn(text)
        except Exception:
            out = None
        if out is None:
            continue
        if isinstance(out, dict):
            return dict(format=name, **out)
        layers, bottom = out
        if layers:
            return dict(format=name, layers=sorted(layers, key=lambda x: x[0]),
                        bottom=bottom)
    return None


def read_numeric_table(path):
    """All-numeric lines of *path* as a ragged list of float rows."""
    with open(path, errors='replace') as f:
        return [_floats(ln) for ln in f if _is_numeric_line(ln)]


def layers_from_table(rows, depth_col, depth_kind, vp_col, vs_col=None):
    """Build layers from a numeric table.  depth_kind: 'top' | 'base' |
    'thickness'.  Returns (layers, bottom_km or None)."""
    layers, top = [], 0.0
    for r in rows:
        need = max(c for c in (depth_col, vp_col, vs_col) if c is not None)
        if len(r) <= need:
            continue
        d, vp = r[depth_col], r[vp_col]
        vs = r[vs_col] if vs_col is not None else None
        vs = vs if vs and vs > 0 else None
        if depth_kind == 'top':
            layers.append((d, vp, vs))
        else:
            layers.append((top, vp, vs))
            top = d if depth_kind == 'base' else top + d
    if depth_kind == 'top':
        return sorted(layers), None
    return layers, top


# ── Validation, splice, build ────────────────────────────────────────────────

def check_layers(layers):
    """List of human-readable problems (empty = fine)."""
    msgs = []
    if not layers:
        return ["No layers."]
    if layers[0][0] > 0.0:
        msgs.append(f"First layer starts at {layers[0][0]:g} km — the top "
                    "layer is extended to the surface.")
    for (t, vp, vs) in layers:
        if not (0.1 < vp < 15):
            msgs.append(f"Vp {vp:g} km/s at {t:g} km looks wrong (units?).")
        if vs is not None and vs >= vp:
            msgs.append(f"Vs ≥ Vp at {t:g} km.")
    tops = [l[0] for l in layers]
    if len(set(tops)) != len(tops):
        msgs.append("Two layers share the same top depth.")
    return msgs


def _iasp91_points():
    import obspy.taup
    p = os.path.join(os.path.dirname(obspy.taup.__file__), 'data', 'iasp91.tvel')
    return np.loadtxt(p, skiprows=2)


def tvel_points(layers, bottom=None, vpvs=DEFAULT_VPVS):
    """Layers → whole-Earth (depth, vp, vs, rho) points with iasp91 below."""
    layers = sorted(layers, key=lambda x: x[0])
    if bottom is None:          # last layer is a half-space
        bottom = max(layers[-1][0] + 10.0, 60.0)
    pts = []
    for k, (top, vp, vs) in enumerate(layers):
        base = layers[k + 1][0] if k + 1 < len(layers) else bottom
        top = 0.0 if k == 0 else top
        vs = vs if vs else vp / vpvs
        rho = 1.74 * vp ** 0.25          # Gardner et al. (1974); travel times ignore it
        pts += [(top, vp, vs, rho), (base, vp, vs, rho)]
    ia = _iasp91_points()
    below = ia[ia[:, 0] > bottom]
    pts.append((bottom, *[float(np.interp(bottom, ia[:, 0], ia[:, k])) for k in (1, 2, 3)]))
    pts += [tuple(r) for r in below]
    return pts


def _safe_name(name):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', name.strip()) or 'model'


def build_model(name, layers=None, bottom=None, vpvs=DEFAULT_VPVS, points=None,
                source=""):
    """Write MODEL_DIR/<name>.tvel (+ .json with the layers) and build the
    TauP .npz.  Returns the model name."""
    from obspy.taup.taup_create import build_taup_model
    os.makedirs(MODEL_DIR, exist_ok=True)
    name = _safe_name(name)
    if points is None:
        points = tvel_points(layers, bottom, vpvs)
    tvel = os.path.join(MODEL_DIR, name + '.tvel')
    with open(tvel, 'w') as f:
        f.write(f"{name} (GWV; local model over iasp91 mantle)\n#\n")
        for p in points:
            rho = p[3] if len(p) > 3 else 1.74 * p[1] ** 0.25
            f.write(f"{p[0]:10.3f} {p[1]:8.4f} {p[2]:8.4f} {rho:8.4f}\n")
    with open(os.path.join(MODEL_DIR, name + '.json'), 'w') as f:
        json.dump({'name': name, 'source': source, 'vpvs': vpvs,
                   'bottom': bottom, 'layers': layers}, f, indent=1)
    build_taup_model(tvel, output_folder=MODEL_DIR)
    _MODEL_CACHE.pop(name, None)
    for fn in list(_BUILD_LISTENERS):
        try:
            fn(name)
        except Exception as e:
            print(f"  velmodel: build listener failed for {name}: {e}")
    return name


def list_models():
    """Built-in TauP models followed by the analyst's saved local models."""
    local = []
    if os.path.isdir(MODEL_DIR):
        local = sorted(f[:-4] for f in os.listdir(MODEL_DIR)
                       if f.endswith('.npz') and not f.startswith('auto_'))
    return list(BUILTIN) + local


def model_info(name):
    """Saved layers/metadata for a local model, or None."""
    p = os.path.join(MODEL_DIR, _safe_name(name) + '.json')
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


# ONE TauPyModel cache for the whole app (Locate, Predictions, AutoPick,
# First Motion).  build_model() drops a rebuilt name from it and notifies
# _BUILD_LISTENERS so caches derived from a model (predicted arrivals) can
# refresh; Geiger's travel-time curves key on model_version() instead.
_MODEL_CACHE = {}
_BUILD_LISTENERS = []


def add_build_listener(fn):
    """fn(name) is called after build_model() (re)builds a model."""
    if fn not in _BUILD_LISTENERS:
        _BUILD_LISTENERS.append(fn)


def model_version(name):
    """Changes whenever a saved model is rebuilt (its .npz mtime); 0 for the
    built-in TauP models."""
    if name in BUILTIN:
        return 0
    try:
        return os.path.getmtime(os.path.join(MODEL_DIR, _safe_name(name) + '.npz'))
    except OSError:
        return 0


def taup_model(name):
    from obspy.taup import TauPyModel
    if name not in _MODEL_CACHE:
        path = os.path.join(MODEL_DIR, _safe_name(name) + '.npz')
        _MODEL_CACHE[name] = TauPyModel(path if (name not in BUILTIN
                                                 and os.path.exists(path)) else name)
    return _MODEL_CACHE[name]


def model_choices(lat=None, lon=None):
    """[(label, name)] for a model dropdown: models tagged for the Flinn-
    Engdahl region of (lat, lon) first, marked ★, then the rest (built-ins
    first, then saved models).  No CRUST1/LITHO1 auto choices here."""
    names = list_models()
    grn, gname = -1, ""
    if lat is not None and lon is not None:
        try:
            from .feregion import fe_region
            grn, gname = fe_region(lat, lon)
        except Exception:
            grn, gname = -1, ""
    tagged = [m for m in names if grn > 0 and grn in model_regions(m)]
    pretty_name = gname
    if tagged:
        try:
            from .feregion import pretty
            pretty_name = pretty(gname)
        except Exception:
            pass
    return ([(f"{m}   \u2605 {pretty_name}", m) for m in tagged]
            + [(m, m) for m in names if m not in tagged])


# Picked phase → the TauP ray whose takeoff belongs to it.  Pg / Pn / Sg / Sn
# are named crustal rays (beyond ~150 km Pn arrives first, but a polarity read
# at a Pg pick is Pg's); anything else uses the first P (or S) arrival.
_NAMED_RAYS = {'PG': ['Pg'], 'PN': ['Pn'], 'SG': ['Sg'], 'SN': ['Sn']}


def takeoff_azimuth(evlat, evlon, evdep_km, stlat, stlon, model='iasp91', wave='P',
                    phase=None):
    """(azimuth°, takeoff° [0 = down], distance_km) of the ray for the picked
    *phase* (Pg, Pn, Sg, Sn), else of the first P (or S) arrival; takeoff is
    None if TauP finds no ray."""
    from obspy.geodetics import gps2dist_azimuth, kilometer2degrees
    d_m, az, _ = gps2dist_azimuth(evlat, evlon, stlat, stlon)
    deg = kilometer2degrees(d_m / 1000.0)
    generic = ['p', 'P'] if wave == 'P' else ['s', 'S']
    named = _NAMED_RAYS.get((phase or '').strip().upper()[:2])
    arr = []
    for phases in ([named] if named else []) + [generic]:
        try:
            arr = taup_model(model).get_travel_times(max(evdep_km, 0.0), deg,
                                                     phase_list=phases)
        except Exception:
            arr = []
        if arr:
            break
    toa = min(arr, key=lambda a: a.time).takeoff_angle if arr else None
    return float(az), (float(toa) if toa is not None else None), d_m / 1000.0


# ── Global crustal models at the origin: CRUST1.0 and LITHO1.0 ───────────────
# Downloaded once to ~/.cache/gwv (not shipped with GWV); a model is built per
# 1° cell / node and cached in MODEL_DIR with an 'auto_' name (kept out of the
# model list).  Crustal phases (Pg, Sg/Lg, P, S) take their takeoff angles from
# CRUST1.0; mantle head waves (Pn, Sn) from LITHO1.0, whose improvement over
# CRUST1.0 is the lithospheric mantle just below the Moho.

CACHE_DIR = os.path.expanduser("~/.cache/gwv")
CRUST1_URL = "https://igppweb.ucsd.edu/~gabi/crust1/crust1.0.tar.gz"
LITHO1_URL = "http://igppweb.ucsd.edu/~gabi/litho1/litho1.0.tar.gz"
AUTO_BOTH   = "CRUST1.0 (crustal phases) + LITHO1.0 (Pn/Sn)"
AUTO_CRUST1 = "CRUST1.0 at origin"
AUTO_LITHO1 = "LITHO1.0 at origin"
AUTO_CHOICES = (AUTO_BOTH, AUTO_CRUST1, AUTO_LITHO1)
CITATIONS = {
    'CRUST1.0': "Laske, G., Masters, G., Ma, Z. & Pasyanos, M. (2013). Update on CRUST1.0 — "
                "a 1-degree global model of Earth's crust. EGU General Assembly 15, EGU2013-2658.",
    'LITHO1.0': "Pasyanos, M.E., Masters, T.G., Laske, G. & Ma, Z. (2014). LITHO1.0: An updated "
                "crust and lithospheric model of the Earth. J. Geophys. Res. 119, 2153–2173, "
                "doi:10.1002/2013JB010626.",
}
_MANTLE_HEAD = ('PN', 'SN')


def _download(url, sub, fname):
    import urllib.request
    d = os.path.join(CACHE_DIR, sub)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, fname)
    if not os.path.exists(path):
        tmp = path + ".part"
        with urllib.request.urlopen(url, timeout=180) as r, open(tmp, 'wb') as f:
            f.write(r.read())
        os.replace(tmp, path)
    return path


_CRUST1 = {}


def _crust1_arrays():
    if not _CRUST1:
        d = os.path.join(CACHE_DIR, 'crust1')
        if not os.path.exists(os.path.join(d, 'crust1.bnds')):
            import tarfile
            tgz = _download(CRUST1_URL, 'crust1', 'crust1.0.tar.gz')
            with tarfile.open(tgz, 'r:gz') as t:
                for m in t.getmembers():
                    if os.path.basename(m.name) in ('crust1.bnds', 'crust1.vp', 'crust1.vs', 'crust1.rho'):
                        m.name = os.path.basename(m.name)
                        t.extract(m, d)
        for k in ('bnds', 'vp', 'vs', 'rho'):
            _CRUST1[k] = np.loadtxt(os.path.join(d, f'crust1.{k}'))
    return _CRUST1


def crust1_profile(lat, lon):
    """CRUST1.0 cell under (lat, lon): (layers [(top_km, vp, vs)], moho_km,
    pn, sn, (cell_lat, cell_lon)).  Water and ice are dropped; depths are below
    the top of the solid surface."""
    a = _crust1_arrays()
    ilat = min(179, max(0, int(np.floor(90.0 - lat))))
    ilon = int(np.floor(((lon + 180.0) % 360.0))) % 360
    i = ilat * 360 + ilon
    b, vp, vs = a['bnds'][i], a['vp'][i], a['vs'][i]
    top0 = b[2]                                   # top of sediments / crust (solid surface)
    layers = []
    for k in range(2, 8):                         # upper/middle/lower sediments, upper/middle/lower crust
        th = b[k] - b[k + 1]
        if th > 0.005 and vp[k] > 0:
            layers.append((round(top0 - b[k], 3), float(vp[k]), float(vs[k]) if vs[k] > 0 else None))
    if layers:
        layers[0] = (0.0,) + layers[0][1:]
    moho = float(top0 - b[8])
    return layers, moho, float(vp[8]), float(vs[8]), (89.5 - ilat, -179.5 + ilon)


def crust1_model(lat, lon):
    """Name of the TauP model for the CRUST1.0 cell under (lat, lon) (built on first use)."""
    layers, moho, pn, sn, (clat, clon) = crust1_profile(lat, lon)
    name = f"auto_CRUST1.0_{clat:+.1f}_{clon:+.1f}"
    if not os.path.exists(os.path.join(MODEL_DIR, name + '.npz')):
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            build_model(name, layers + [(moho, pn, sn)], moho + 20.0,
                        source=f"CRUST1.0 cell {clat:.1f}, {clon:.1f}")
    return name


_LITHO = {}


def _litho_nodes():
    if 'lat' not in _LITHO:
        import tarfile
        tgz = _download(LITHO1_URL, 'litho1', 'litho1.0.tar.gz')
        grid = os.path.join(CACHE_DIR, 'litho1', 'nodes_latlon.txt')
        if not os.path.exists(grid):
            with tarfile.open(tgz, 'r:gz') as t:
                m = next(m for m in t if m.name.endswith('Icosahedron_Level7_LatLon_mod.txt'))
                with open(grid, 'wb') as f:
                    f.write(t.extractfile(m).read())
        g = np.loadtxt(grid)
        _LITHO['lat'], _LITHO['lon'] = g[:, 1], g[:, 2]       # geographic latitude, longitude
    return _LITHO


def litho1_node(lat, lon):
    """1-based LITHO1.0 node nearest (lat, lon) — the nearest node is used
    directly (the authors' interpolator can return non-physical values)."""
    n = _litho_nodes()
    la, lo = np.radians(n['lat']), np.radians(n['lon'])
    a, b = np.radians(lat), np.radians(lon)
    cosd = np.sin(a) * np.sin(la) + np.cos(a) * np.cos(la) * np.cos(lo - b)
    k = int(np.argmax(cosd))
    return k + 1, float(n['lat'][k]), float(n['lon'][k])


def litho1_points(node):
    """Whole-Earth (depth_km, vp, vs, rho) points for a LITHO1.0 node with
    water and ice removed and depth measured from the solid surface."""
    path = os.path.join(CACHE_DIR, 'litho1', 'nodes', f'node{node}.model')
    if not os.path.exists(path):
        import tarfile
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tgz = _download(LITHO1_URL, 'litho1', 'litho1.0.tar.gz')
        want = f'litho_model/node{node}.model'
        with tarfile.open(tgz, 'r:gz') as t:
            for m in t:
                if m.name.endswith(want):
                    with open(path, 'wb') as f:
                        f.write(t.extractfile(m).read())
                    break
    rows = []
    with open(path) as f:
        for ln in f:
            p = ln.split()
            if len(p) < 10 or not _is_numeric_line(' '.join(p[:9])):
                continue
            if p[9].upper().startswith(('WATER', 'ICE')):
                continue
            rows.append((float(p[0]) / 1000.0, float(p[2]) / 1000.0,
                         float(p[3]) / 1000.0, float(p[1]) / 1000.0))
    rows.reverse()      # file runs centre → surface; reversing (not sorting) keeps each
                        # discontinuity's two values in top-side-first order
    top = rows[0][0]
    pts = []
    for d, vp, vs, rho in rows:
        pt = (round(d - top, 4), vp, vs, rho)
        if not pts or pt != pts[-1]:
            pts.append(pt)
    return pts


def litho1_model(lat, lon):
    """Name of the TauP model for the LITHO1.0 node nearest (lat, lon)."""
    node, nlat, nlon = litho1_node(lat, lon)
    name = f"auto_LITHO1.0_node{node}"
    if not os.path.exists(os.path.join(MODEL_DIR, name + '.npz')):
        import io, contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            build_model(name, points=litho1_points(node),
                        source=f"LITHO1.0 node {node} ({nlat:.2f}, {nlon:.2f})")
    return name


def model_for(choice, lat, lon, phase=None):
    """Concrete TauP model name for a velocity-model choice at an origin:
    the CRUST1.0 / LITHO1.0 automatic choices resolve per location (and, for
    the combined choice, per phase); anything else is returned unchanged."""
    if choice == AUTO_CRUST1:
        return crust1_model(lat, lon)
    if choice == AUTO_LITHO1:
        return litho1_model(lat, lon)
    if choice == AUTO_BOTH:
        mantle = (phase or '').strip().upper()[:2] in _MANTLE_HEAD
        return litho1_model(lat, lon) if mantle else crust1_model(lat, lon)
    return choice


def velocity_profile(name, max_depth=200.0):
    """(depth_km, vp, vs) step points for a TauP model down to *max_depth*,
    plus its Moho depth (None if unknown)."""
    vmod = taup_model(name).model.s_mod.v_mod
    L = vmod.layers
    pts = []
    for k in range(len(L)):
        top, bot = float(L['top_depth'][k]), float(L['bot_depth'][k])
        if top > max_depth:
            break
        pts.append((top, float(L['top_p_velocity'][k]), float(L['top_s_velocity'][k])))
        pts.append((min(bot, max_depth), float(L['bot_p_velocity'][k]), float(L['bot_s_velocity'][k])))
    # Moho = first depth where Vp reaches mantle speed (TauP's own moho guess
    # can land on an internal crustal step, e.g. 32 km in LITHO1.0 at Shawville)
    moho = next((d for d, vp, vs in pts if vp >= 7.6), None)
    return pts, moho


def short_citation_for(choice):
    """'Laske et al. 2013; Pasyanos et al. 2014' style reference ('' for others)."""
    return {AUTO_CRUST1: "Laske et al. 2013", AUTO_LITHO1: "Pasyanos et al. 2014",
            AUTO_BOTH: "Laske et al. 2013; Pasyanos et al. 2014"}.get(choice, "")


def citation_for(choice):
    """Reference text for an automatic model choice ('' for others)."""
    if choice == AUTO_CRUST1:
        return CITATIONS['CRUST1.0']
    if choice == AUTO_LITHO1:
        return CITATIONS['LITHO1.0']
    if choice == AUTO_BOTH:
        return CITATIONS['CRUST1.0'] + "  " + CITATIONS['LITHO1.0']
    return ""


def model_regions(name):
    """Flinn-Engdahl region numbers a saved model is tagged for."""
    info = model_info(name) or {}
    return [int(g) for g in info.get('fe_regions') or []]


def tag_model_regions(name, grns):
    """Add Flinn-Engdahl region numbers to a saved model's metadata."""
    p = os.path.join(MODEL_DIR, _safe_name(name) + '.json')
    if not os.path.exists(p):
        return
    with open(p) as f:
        info = json.load(f)
    have = set(int(g) for g in info.get('fe_regions') or [])
    info['fe_regions'] = sorted(have | {int(g) for g in grns if int(g) > 0})
    with open(p, 'w') as f:
        json.dump(info, f, indent=1)
