# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/magnitudes.py — body-wave magnitude (mb) computation.

Station mb — each method declares which amplitude measurement it
consumes ("amptype") and how the amplitude term is formed ("measure"):

    measure = "A_over_T"   (default, short-period mb):
        mb = log10(A / T) + unit_offset + Q(Δ, h)
        A — zero-to-peak displacement amplitude in nanometres
            (A5/2 = half the max peak-to-trough swing, i.e. zero-to-peak
            equivalent, measured on the 0.8–4.5 Hz displacement trace)
        T — period in seconds (A5/2: per = 2 × swing duration)

    measure = "V_over_2pi"   (broadband mB, IASPEI mB_BB convention):
        mB = log10(Vmax / 2π) + unit_offset + Q(Δ, h)
        Vmax — peak broadband ground velocity in nm/s (amptype 'Vmax',
            MB_BB measurement, periods 0.2–30 s); Vmax/2π ≡ (A/T) at
            the time of maximum velocity, so the same Q tables apply.
            T is not required.

    Q — distance/depth magnitude correction from the selected method
    unit_offset — converts GWV's nm (or nm/s) amplitude to the units the
        original formula expects (0 for nm-based Veith–Clawson, −3 for
        the micron-based Gutenberg–Richter scale)

Correction methods are JSON files in gwv/data/magnitudes/ — one file per
method, keyed by file stem.  Adding a new teleseismic mb scale requires
only a new JSON file; no code changes.  Schema:

    {
      "name":              display name, e.g. "Veith-Clawson (1972)",
      "magtype":           magtype written to netmag/stamag (e.g. "mb"),
      "citation":          full reference,
      "formula":           human-readable formula string,
      "amptype":           amplitude measurement consumed, e.g. "A5/2"
                           (default) or "Vmax" — rows in the magnitude
                           dialog are filtered on this,
      "measure":           "A_over_T" (default) or "V_over_2pi",
      "input_units":       units GWV stores for that amptype, "nm"
                           (default) or "nm/s",
      "amp_units":         amplitude units the original formula expects,
      "amp_convention":    e.g. "zero-to-peak",
      "unit_offset":       added to the log10 amplitude term,
      "default_delta_min": suggested lower Δ gate in degrees,
      "valid_depth_km":    [min, max] — outside this the method refuses,
      "notes":             free text,
      "correction": {
        "type": "table",
        "delta_deg": [...],       # n_delta, ascending
        "depth_km":  [...],       # n_depth; a single entry = Δ-only table
        "q": [[...], ...]         # n_delta rows × n_depth cols, null = gap
      }
    }

Interpolation is bilinear in (Δ, h), or linear in Δ alone when the table
has a single depth column (depth is then only checked against
valid_depth_km).  Missing cells (null) make the correction None.

Network mb: statistics over the accepted station magnitudes.
Note on the MLE: a true maximum-likelihood network mb (Ringdal, 1976)
differs from the mean only when censored (non-detecting) stations are
included via their noise thresholds.  With measured amplitudes only, the
MLE reduces to the plain mean — both are reported for transparency.
"""

from __future__ import annotations

import json
import os
import numpy as np

DEFAULT_METHOD = "veith_clawson_1972"

_MAG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "magnitudes")

# Module-level cache: {key: method dict with parsed numpy grid}
_METHODS = None


class MagMethodError(Exception):
    """Raised when a magnitude-method file is missing or malformed."""


def _parse_method(path: str) -> dict:
    with open(path) as f:
        m = json.load(f)
    corr = m.get("correction") or {}
    if corr.get("type") != "table":
        raise MagMethodError(
            f"{path}: unsupported correction type "
            f"{corr.get('type')!r} (only 'table')")
    try:
        deltas = np.asarray(corr["delta_deg"], dtype=float)
        depths = np.asarray(corr["depth_km"], dtype=float)
        grid = np.asarray(
            [[np.nan if v is None else float(v) for v in row]
             for row in corr["q"]], dtype=float)
    except (KeyError, TypeError, ValueError) as e:
        raise MagMethodError(f"{path}: bad correction table ({e})")
    if grid.shape != (len(deltas), len(depths)):
        raise MagMethodError(
            f"{path}: q shape {grid.shape} != "
            f"({len(deltas)} deltas, {len(depths)} depths)")
    order = np.argsort(deltas)
    m["_deltas"], m["_depths"], m["_grid"] = \
        deltas[order], depths, grid[order]
    m.setdefault("name", os.path.splitext(os.path.basename(path))[0])
    m.setdefault("magtype", "mb")
    m.setdefault("unit_offset", 0.0)
    m.setdefault("amptype", "A5/2")
    m.setdefault("measure", "A_over_T")
    m.setdefault("input_units", "nm")
    if m["measure"] not in ("A_over_T", "V_over_2pi"):
        raise MagMethodError(
            f"{path}: unsupported measure {m['measure']!r} "
            f"(only 'A_over_T' or 'V_over_2pi')")
    for _pk in ("phases", "fallback_phases"):
        _pv = m.get(_pk)
        if _pv is not None and not (
                isinstance(_pv, list)
                and all(isinstance(p, str) for p in _pv)):
            raise MagMethodError(
                f"{path}: {_pk} must be a list of phase glob strings, "
                f"got {_pv!r}")
    m.setdefault("valid_depth_km", [float(depths.min()),
                                    float(depths.max())])
    return m


def load_methods(force: bool = False) -> dict:
    """
    Scan gwv/data/magnitudes/*.json → {key: method dict}, cached.

    Malformed files are skipped with a console warning so one bad file
    cannot take down the dialog.  Raises MagMethodError only when no
    usable method exists at all.
    """
    global _METHODS
    if _METHODS is not None and not force:
        return _METHODS
    if not os.path.isdir(_MAG_DIR):
        raise MagMethodError(f"Magnitude method directory not found: {_MAG_DIR}")
    methods = {}
    for fn in sorted(os.listdir(_MAG_DIR)):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(_MAG_DIR, fn)
        try:
            methods[os.path.splitext(fn)[0]] = _parse_method(path)
        except (MagMethodError, json.JSONDecodeError, OSError) as e:
            print(f"  [MAG] skipping method file {fn}: {e}")
    if not methods:
        raise MagMethodError(f"No usable magnitude method files in {_MAG_DIR}")
    _METHODS = methods
    return _METHODS


def get_method(key: str = None) -> dict:
    """Method dict for *key* (default: Veith–Clawson, else first found)."""
    methods = load_methods()
    if key is None:
        key = DEFAULT_METHOD if DEFAULT_METHOD in methods \
            else next(iter(methods))
    if key not in methods:
        raise MagMethodError(f"Unknown magnitude method: {key!r}")
    return methods[key]


def method_correction(method: dict, delta_deg: float, depth_km: float):
    """
    Q(Δ, h) for *method* — bilinear interpolation in the table, linear
    in Δ alone for single-depth tables.

    Returns None outside the method's Δ/depth validity or when any
    surrounding cell is missing.
    """
    deltas, depths, grid = method["_deltas"], method["_depths"], method["_grid"]
    d, h = float(delta_deg), float(depth_km)
    h_lo, h_hi = method["valid_depth_km"]
    if d < deltas[0] or d > deltas[-1] or h < h_lo or h > h_hi:
        return None
    i = int(np.searchsorted(deltas, d, side='right')) - 1
    i = min(max(i, 0), len(deltas) - 2) if len(deltas) > 1 else 0
    i1 = min(i + 1, len(deltas) - 1)
    fd = 0.0 if i1 == i else (d - deltas[i]) / (deltas[i1] - deltas[i])
    if len(depths) == 1:
        q0, q1 = grid[i, 0], grid[i1, 0]
        if np.isnan([q0, q1]).any():
            return None
        return float(q0 * (1 - fd) + q1 * fd)
    if h < depths[0] or h > depths[-1]:
        return None
    j = int(np.searchsorted(depths, h, side='right')) - 1
    j = min(max(j, 0), len(depths) - 2)
    j1 = min(j + 1, len(depths) - 1)
    fh = 0.0 if j1 == j else (h - depths[j]) / (depths[j1] - depths[j])
    q00, q01 = grid[i, j], grid[i, j1]
    q10, q11 = grid[i1, j], grid[i1, j1]
    if np.isnan([q00, q01, q10, q11]).any():
        return None
    return float((q00 * (1 - fd) * (1 - fh) + q10 * fd * (1 - fh)
                  + q01 * (1 - fd) * fh + q11 * fd * fh))


def station_mb(amp_nm: float, per_s: float,
               delta_deg: float, depth_km: float,
               method: dict = None):
    """
    Station magnitude for *method* (default Veith–Clawson):

        measure "A_over_T":   log10(A/T)      + unit_offset + Q(Δ,h)
        measure "V_over_2pi": log10(Vmax/2π)  + unit_offset + Q(Δ,h)

    *amp_nm* is in the method's input_units (nm for A_over_T methods,
    nm/s for V_over_2pi).  *per_s* is ignored for V_over_2pi.

    Returns (mb, Q) or (None, reason_str) when not computable.
    """
    if amp_nm is None or amp_nm <= 0:
        return None, "amp ≤ 0"
    try:
        if method is None:
            method = get_method()
        Q = method_correction(method, delta_deg, depth_km)
    except MagMethodError as e:
        return None, str(e).split('\n')[0]
    if method.get("measure", "A_over_T") != "V_over_2pi" \
            and (per_s is None or per_s <= 0):
        return None, "per ≤ 0"
    if Q is None:
        h_lo, h_hi = method["valid_depth_km"]
        if not (h_lo <= depth_km <= h_hi):
            return None, (f"h={depth_km:.0f} km outside "
                          f"{method['name']} range ({h_lo:g}-{h_hi:g} km)")
        return None, (f"Δ={delta_deg:.1f}° h={depth_km:.0f} km outside "
                      f"{method['name']} table")
    if method.get("measure", "A_over_T") == "V_over_2pi":
        term = float(np.log10(amp_nm / (2.0 * np.pi)))
    else:
        term = float(np.log10(amp_nm / per_s))
    return term + float(method["unit_offset"]) + Q, Q


def network_mb(values) -> dict:
    """
    Network statistics over station mb values.

    Returns dict(n, mean, median, std, mle).  std is the sample standard
    deviation (ddof=1, 0.0 for n=1).  mle equals the mean for uncensored
    data (see module docstring); kept separate so censored-station support
    can slot in later without touching callers.
    """
    v = np.asarray([x for x in values if x is not None], dtype=float)
    n = len(v)
    if n == 0:
        return dict(n=0, mean=None, median=None, std=None, mle=None)
    std = float(np.std(v, ddof=1)) if n > 1 else 0.0
    mean = float(np.mean(v))
    return dict(n=n, mean=mean, median=float(np.median(v)),
                std=std, mle=mean)
